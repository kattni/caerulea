"""The public API: `Central`, `Scanner`, `Connection` and `Subscription`."""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Awaitable, Callable, Iterable, Sequence
from typing import Generic, NamedTuple, Self, TypeVar
from uuid import UUID

from .backends import Backend, BackendConnection, UnknownDevice, default_backend
from .errors import AttributeNotFound, BluetoothError, DeviceNotFound, NotConnected
from .model import Advertisement, Characteristic, Descriptor, Properties, Service, _find
from .uuids import GENERIC_ATTRIBUTE, UUIDLike, describe_uuid, normalize_uuid

log = logging.getLogger("caerulea")

T = TypeVar("T")
_CLOSED = object()


class _Mailbox(Generic[T]):
    """A bounded queue that drops its oldest item when full and can be closed."""

    def __init__(self, maxlen: int):
        self._items: deque[T] = deque(maxlen=maxlen)
        self._event = asyncio.Event()
        self.closed = False
        self.dropped = 0

    def push(self, item: T) -> None:
        if self.closed:
            return
        if len(self._items) == self._items.maxlen:
            self.dropped += 1
        self._items.append(item)
        self._event.set()

    def close(self) -> None:
        self.closed = True
        self._event.set()

    async def get(self) -> T | object:
        """The next item, or `_CLOSED` once closed and drained."""
        while not self._items:
            if self.closed:
                return _CLOSED
            self._event.clear()
            await self._event.wait()
        return self._items.popleft()


def _by_handle(items: Iterable[T], handle: int, kind: str) -> T:
    for item in items:
        if item.handle == handle:
            return item
    raise AttributeNotFound(f"No {kind} has handle {handle:#06x} on this peripheral")


def _consume(task: asyncio.Future) -> None:
    """Mark a finished task's exception as retrieved."""
    if not task.cancelled():
        task.exception()


class _ScanOptions(NamedTuple):
    """What a backend scan was started with."""

    #: Empty means every peripheral.
    service_uuids: frozenset[UUID]
    passive: bool

    @classmethod
    def union(cls, scanners: Sequence[Scanner]) -> _ScanOptions | None:
        """Options that serve every scanner: no service filter if any scanner
        has none, and passive only if every scanner is."""
        if not scanners:
            return None
        if all(s._wanted for s in scanners):
            uuids = frozenset().union(*(s._wanted for s in scanners))
        else:
            uuids = frozenset()
        return cls(uuids, all(s.passive for s in scanners))

    def covers(self, other: _ScanOptions) -> bool:
        """Whether a scan with these options reports everything `other` asks
        for, in the same mode. A scan wider than needed is kept rather than
        restarted, since Android allows only 5 scan starts per 30 seconds."""
        if self.passive != other.passive:
            return False
        if not self.service_uuids:
            return True
        return bool(other.service_uuids) and self.service_uuids >= other.service_uuids


class Central:
    """The local adapter, acting as a BLE central.

    ```python
    async with Central() as central:
        wand = await central.find(name="TW_WANDBLUE")
        async with await central.connect(wand) as conn:
            async with conn.subscribe(TEMPERATURE) as readings:
                async for data in readings:
                    ...
    ```

    Pass `backend=` to choose a backend, for example a `FakeBackend` in tests.
    """

    def __init__(self, backend: Backend | None = None):
        self._backend = backend
        self._opened = False
        self._open_lock = asyncio.Lock()
        #: Every scanner entered and not yet stopped, including failed ones.
        self._scanners: list[Scanner] = []
        #: Held while the backend scan is started, stopped or restarted.
        self._scan_lock = asyncio.Lock()
        #: What the backend scan is running with, or None if it isn't.
        self._scan_options: _ScanOptions | None = None
        #: The backend scan failed, and still needs `stop_scan()` to clean up.
        self._scan_dead = False
        self._connections: set[Connection] = set()

    @property
    def backend(self) -> Backend:
        if self._backend is None:
            self._backend = default_backend()
        return self._backend

    @property
    def connections(self) -> frozenset[Connection]:
        return frozenset(self._connections)

    async def open(self) -> None:
        """Wait for the adapter, asking for permission if needed. `scan()`,
        `find()` and `connect()` call this for you."""
        async with self._open_lock:
            if self._opened:
                return
            backend = self.backend
            backend.loop = asyncio.get_running_loop()
            await backend.open()
            self._opened = True
            log.debug("Opened %s backend", backend.name)

    async def close(self) -> None:
        """Stop scanning, disconnect everything, and release the adapter."""
        if not self._opened:
            return
        async with self._scan_lock:
            for scanner in self._scanners:
                scanner._close()
            self._scanners.clear()
            await self._settle_scan()
        for conn in list(self._connections):
            try:
                await conn.disconnect()
            except BluetoothError as exc:
                log.warning("Error disconnecting %s: %s", conn.identifier, exc)
        await self.backend.close()
        self._opened = False

    async def __aenter__(self) -> Self:
        await self.open()
        return self

    async def __aexit__(self, *exc_info) -> None:
        await self.close()

    def scan(
        self,
        *,
        service_uuids: Iterable[UUIDLike] = (),
        passive: bool = False,
        timeout: float | None = None,
        max_queued: int = 1024,
    ) -> Scanner:
        """Scan for advertisements. Use the result as an async context manager,
        which guarantees the scan stops:

        ```python
        async with central.scan(timeout=10) as scanner:
            async for advertisement in scanner:
                ...
        ```

        Every advertising packet is reported, so expect repeats. Iteration ends
        when `timeout` passes. `service_uuids` limits the scan to peripherals
        that advertise one of them.

        Several scans can run at once, each with its own options. The adapter
        runs one scan that covers them all, restarting it with new options
        when it no longer does, and each scanner sees only what it asked for.

        `passive=True` listens without sending scan requests. Peripherals can't
        tell they've been seen, and their scan responses, which often carry
        the name, don't arrive. The adapter scans passively only while every
        running scan asks to; otherwise it scans actively for all of them.
        Platforms differ:

        * CoreBluetooth can't scan passively, and raises `BluetoothError`.
        * BlueZ needs `BlueZBackend(or_patterns=...)`, and reports only
          advertisements that match one of them.
        * Android 16 QPR2 (API 36.1) and later scan passively. Earlier
          versions use `SCAN_MODE_OPPORTUNISTIC`, which starts no scan of its
          own and reports only what other apps' scans find.
        """
        return Scanner(
            self,
            [normalize_uuid(u) for u in service_uuids],
            timeout,
            max_queued,
            passive=passive,
        )

    async def discover(
        self,
        timeout: float = 5.0,
        *,
        service_uuids: Iterable[UUIDLike] = (),
        passive: bool = False,
    ) -> dict[str, Advertisement]:
        """Scan for `timeout` seconds and return the latest advertisement from
        each peripheral seen, keyed by `identifier`. The other arguments are
        as for `scan()`."""
        seen: dict[str, Advertisement] = {}
        async with self.scan(
            service_uuids=service_uuids, passive=passive, timeout=timeout
        ) as scanner:
            async for adv in scanner:
                seen[adv.identifier] = adv
        return seen

    async def find(
        self,
        *,
        name: str | None = None,
        identifier: str | None = None,
        service_uuid: UUIDLike | None = None,
        match: Callable[[Advertisement], bool] | None = None,
        passive: bool = False,
        timeout: float | None = 10.0,
    ) -> Advertisement:
        """Scan until an advertisement matches every criterion given.
        `passive` is as for `scan()`."""
        if (
            name is None
            and identifier is None
            and service_uuid is None
            and match is None
        ):
            raise ValueError(
                "Give at least one of name, identifier, service_uuid or match"
            )
        services = [service_uuid] if service_uuid is not None else []

        def matches(adv: Advertisement) -> bool:
            return (
                (name is None or adv.name == name)
                and (identifier is None or adv.identifier.lower() == identifier.lower())
                and (match is None or match(adv))
            )

        async with self.scan(
            service_uuids=services, passive=passive, timeout=timeout
        ) as scanner:
            async for adv in scanner:
                if matches(adv):
                    return adv
        criteria = (
            ", ".join(
                f"{k}={v!r}"
                for k, v in {
                    "name": name,
                    "identifier": identifier,
                    "service_uuid": service_uuid,
                }.items()
                if v is not None
            )
            or "match()"
        )
        raise DeviceNotFound(f"Nothing matching {criteria} was seen within {timeout}s")

    async def connected_peripherals(
        self, *, service_uuids: Iterable[UUIDLike] = (GENERIC_ATTRIBUTE,)
    ) -> list[Advertisement]:
        """The peripherals the OS already has connected, through this app or
        any other, that have at least one of `service_uuids`. Pass one to
        `connect()` to use it here without scanning. (`connections` lists only
        this `Central`'s own connections.)

        Each is an `Advertisement` with only `identifier` and `name` filled
        in, since nothing was heard over the air. The default, the Generic
        Attribute service (0x1801), is one nearly every peripheral has, so it
        matches them all. Other services can be slow to check on Windows and
        Android, which may have to look up each peripheral's services; on
        Android that means connecting to it."""
        wanted = list(dict.fromkeys(normalize_uuid(u) for u in service_uuids))
        if not wanted:
            raise ValueError("Give at least one service UUID")
        await self.open()
        return await self.backend.connected_peripherals(wanted)

    async def connect(
        self,
        target: Advertisement | str,
        *,
        timeout: float | None = 15.0,
        pair: bool = False,
        services: Iterable[UUIDLike] | None = None,
    ) -> Connection:
        """Connect to a peripheral and discover its services.

        `target` is an `Advertisement` or its `identifier`. BlueZ, Windows and
        Apple platforms can only connect to a peripheral they have seen
        advertising, so if the OS doesn't know it yet, this scans for it
        first. The scan counts towards `timeout`.

        `pair=True` pairs before discovering services, unless already paired,
        for peripherals that hide or refuse them until then. `timeout` covers
        pairing too. Apple platforms ignore it, since they pair on demand: see
        `Connection.pair()`.

        `services` limits discovery to the services named, which is quicker
        on Windows and Apple platforms. `Connection.services` then holds only
        those of them that the peripheral has."""
        wanted = None
        if services is not None:
            wanted = list(dict.fromkeys(normalize_uuid(u) for u in services))
            if not wanted:
                raise ValueError("Give at least one service, or None for all of them")
        await self.open()
        if isinstance(target, Advertisement):
            identifier, name = target.identifier, target.name
        else:
            identifier, name = target, None
        conn = Connection(self, identifier, name)
        loop = asyncio.get_running_loop()
        deadline = None if timeout is None else loop.time() + timeout

        def remaining() -> float | None:
            return None if deadline is None else max(0.0, deadline - loop.time())

        async def attempt() -> BackendConnection:
            try:
                return await asyncio.wait_for(
                    self.backend.connect(
                        identifier, conn._events, pair=pair, services=wanted
                    ),
                    remaining(),
                )
            except TimeoutError:
                raise TimeoutError(
                    f"Connecting to {identifier} timed out after {timeout}s"
                ) from None

        try:
            backend_conn = await attempt()
        except UnknownDevice as exc:
            adv = await self._scan_for(identifier, exc, remaining(), timeout)
            conn.name = conn.name or adv.name
            backend_conn = await attempt()
        conn._attach(backend_conn)
        if conn.is_connected:
            self._connections.add(conn)
        log.debug("Connected to %s", identifier)
        return conn

    async def _scan_for(
        self,
        identifier: str,
        unknown: UnknownDevice,
        timeout: float | None,
        connect_timeout: float | None,
    ) -> Advertisement:
        """Scan for a peripheral the OS doesn't know yet, so `connect()` can
        try again."""
        log.debug("%s; scanning for it", unknown)
        try:
            return await self.find(identifier=identifier, timeout=timeout)
        except DeviceNotFound:
            raise DeviceNotFound(
                f"{unknown}, and a scan didn't see it within the "
                f"{connect_timeout}s connection timeout"
            ) from None

    # Called by Scanner.

    async def _start_scan(self, scanner: Scanner) -> None:
        await self.open()
        self.backend.check_scan(passive=scanner.passive)
        async with self._scan_lock:
            self._scanners.append(scanner)
            try:
                await self._update_scan()
            except BaseException:
                self._scanners.remove(scanner)
                await self._settle_scan()  # Back to what the others need.
                raise

    async def _stop_scan(self, scanner: Scanner) -> None:
        async with self._scan_lock:
            if scanner in self._scanners:
                self._scanners.remove(scanner)
            await self._settle_scan()

    async def _update_scan(self) -> None:
        """Start, restart or stop the backend scan so it covers every scanner
        still running. Call with `_scan_lock` held."""
        wanted = _ScanOptions.union([s for s in self._scanners if s._error is None])
        current = self._scan_options
        if wanted is not None and current is not None and current.covers(wanted):
            return
        backend = self.backend
        if current is not None or self._scan_dead:
            self._scan_options = None
            self._scan_dead = True  # Until stop_scan() succeeds.
            await backend.stop_scan()
            self._scan_dead = False
        if wanted is None:
            backend.on_advertisement = backend.on_scan_error = None
            return
        backend.on_advertisement = self._advertisement
        backend.on_scan_error = self._scan_failed
        self._scan_options = wanted
        log.debug(
            "Starting a %s scan for %s",
            "passive" if wanted.passive else "active",
            ", ".join(describe_uuid(u) for u in sorted(wanted.service_uuids))
            or "everything",
        )
        try:
            await backend.start_scan(
                sorted(wanted.service_uuids), passive=wanted.passive
            )
        except BaseException:
            self._scan_options = None
            self._scan_dead = True
            raise

    async def _settle_scan(self) -> None:
        """`_update_scan()`, failing every running scanner if that fails."""
        try:
            await self._update_scan()
        except Exception as exc:  # noqa: BLE001 - It reaches the scanners.
            log.debug("Couldn't restart scanning: %s", exc)
            self._scan_failed(exc)

    # Called by the backend, on the loop thread.

    def _advertisement(self, advertisement: Advertisement) -> None:
        for scanner in self._scanners:
            scanner._offer(advertisement)

    def _scan_failed(self, error: BaseException) -> None:
        """The backend scan stopped: fail every scanner running on it."""
        self._scan_options = None
        self._scan_dead = True
        for scanner in self._scanners:
            if scanner._error is None:
                scanner._fail(error)


class Scanner:
    """A running scan. See `Central.scan()`."""

    def __init__(
        self,
        central: Central,
        service_uuids: list[UUID],
        timeout: float | None,
        max_queued: int,
        *,
        passive: bool = False,
    ):
        self._central = central
        self.service_uuids = service_uuids
        self.passive = passive
        self.timeout = timeout
        self._wanted = frozenset(service_uuids)
        self._mailbox: _Mailbox[Advertisement] = _Mailbox(max_queued)
        self._deadline: float | None = None
        self._running = False
        self._error: BaseException | None = None

    @property
    def dropped(self) -> int:
        """Advertisements discarded because nobody was reading them fast enough."""
        return self._mailbox.dropped

    def _offer(self, adv: Advertisement) -> None:
        """Queue `adv` if this scan wants it. The backend scan may be wider."""
        if not self._wanted or not self._wanted.isdisjoint(
            (*adv.service_uuids, *adv.service_data)
        ):
            self._mailbox.push(adv)

    def _fail(self, error: BaseException) -> None:
        """The platform stopped the scan; iteration raises `error`."""
        self._error = error
        self._mailbox.close()

    def _close(self) -> None:
        self._running = False
        self._mailbox.close()

    async def __aenter__(self) -> Self:
        await self._central._start_scan(self)
        self._running = True
        if self.timeout is not None:
            self._deadline = asyncio.get_running_loop().time() + self.timeout
        return self

    async def __aexit__(self, *exc_info) -> None:
        await self.stop()

    async def stop(self) -> None:
        if self._running:
            self._close()
            await self._central._stop_scan(self)

    def __aiter__(self) -> Scanner:
        if not self._running and not self._mailbox.closed:
            raise RuntimeError(
                "Enter the scan first: 'async with central.scan() as scanner:'"
            )
        return self

    async def __anext__(self) -> Advertisement:
        remaining = None
        if self._deadline is not None:
            remaining = self._deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise StopAsyncIteration
        try:
            item = await asyncio.wait_for(self._mailbox.get(), remaining)
        except TimeoutError:
            raise StopAsyncIteration from None
        if item is _CLOSED:
            if self._error is not None:
                raise self._error
            raise StopAsyncIteration
        return item


class _Events:
    """The `ConnectionEvents` a backend reports into, kept off `Connection`'s API."""

    def __init__(self, connection: Connection):
        self._connection = connection

    def notification(self, characteristic: Characteristic, data: bytes) -> None:
        self._connection._deliver(characteristic, data)

    def is_notification(self, characteristic: Characteristic, data: bytes) -> bool:
        return self._connection._is_notification(characteristic, data)

    def disconnected(self, error: BaseException | None) -> None:
        self._connection._lost(error)


class Connection:
    """An open connection to one peripheral. Use it as an async context
    manager to disconnect on exit.

    GATT operations are queued and run one at a time, so it is safe to start
    several concurrently. Methods that take a characteristic accept either a
    `Characteristic` or a UUID; a UUID must be unique on the peripheral. An
    `int` there is always a 16- or 32-bit UUID, never an ATT handle: to address
    an attribute by handle, look it up with `characteristic_by_handle()` or
    `descriptor_by_handle()` and pass the result.
    """

    def __init__(self, central: Central, identifier: str, name: str | None = None):
        self._central = central
        self.identifier = identifier
        self.name = name
        self._backend: BackendConnection | None = None
        self._lock = asyncio.Lock()
        self._closed = asyncio.Event()
        self._error: BaseException | None = None
        self._subscribers: dict[Characteristic, list[Subscription]] = {}
        self._events = _Events(self)

    def __repr__(self) -> str:
        state = "connected" if self.is_connected else "disconnected"
        return f"<Connection {self.name or self.identifier} {state}>"

    def _attach(self, backend: BackendConnection) -> None:
        self._backend = backend

    # State.

    @property
    def is_connected(self) -> bool:
        return self._backend is not None and not self._closed.is_set()

    @property
    def disconnect_error(self) -> BaseException | None:
        """Why the peripheral disconnected, or None if it was asked to."""
        return self._error

    @property
    def mtu(self) -> int:
        return self._require().mtu

    async def wait_disconnected(self) -> None:
        await self._closed.wait()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc_info) -> None:
        await self.disconnect()

    # The GATT table.

    @property
    def services(self) -> list[Service]:
        return self._require(allow_closed=True).services

    def service(self, uuid: UUIDLike) -> Service:
        return _find(self.services, uuid, "service", "on this peripheral")

    def characteristic(
        self, uuid: UUIDLike, service: Service | UUIDLike | None = None
    ) -> Characteristic:
        if service is not None:
            svc = service if isinstance(service, Service) else self.service(service)
            return svc.characteristic(uuid)
        every = [c for s in self.services for c in s.characteristics]
        return _find(every, uuid, "characteristic", "on this peripheral")

    def service_by_handle(self, handle: int) -> Service:
        """The service whose `handle` is `handle`. See
        `characteristic_by_handle()` for what a handle means on each platform."""
        return _by_handle(self.services, handle, "service")

    def characteristic_by_handle(self, handle: int) -> Characteristic:
        """The characteristic whose `handle` is `handle`.

        On BlueZ and WinRT, `handle` is the peripheral's ATT handle. On
        CoreBluetooth, which hides ATT handles, and Android, which only
        exposes its own instance IDs, it is a number that is unique within
        this connection and may differ from the ATT handle. On those
        platforms, take handles from the objects in `services` instead of
        hard-coding them.
        """
        every = [c for s in self.services for c in s.characteristics]
        return _by_handle(every, handle, "characteristic")

    def descriptor_by_handle(self, handle: int) -> Descriptor:
        """The descriptor whose `handle` is `handle`. See
        `characteristic_by_handle()` for what a handle means on each platform."""
        every = [
            d for s in self.services for c in s.characteristics for d in c.descriptors
        ]
        return _by_handle(every, handle, "descriptor")

    def _char(self, characteristic: Characteristic | UUIDLike) -> Characteristic:
        if isinstance(characteristic, Characteristic):
            return characteristic
        return self.characteristic(characteristic)

    # GATT operations.

    async def read(
        self,
        characteristic: Characteristic | UUIDLike,
        *,
        cached: bool = False,
        timeout: float | None = 10.0,
    ) -> bytes:
        """Read a value from the peripheral.

        `cached=True` returns the OS's own copy of the value instead, without
        asking the peripheral: usually the last value read or notified,
        through any app. Where the OS has no copy, it reads from the
        peripheral after all. BlueZ's copy is empty until it has one, so on
        Linux an empty value is always read again."""
        ch = self._char(characteristic)
        backend = self._require()
        return await self._run(
            f"Reading {describe_uuid(ch.uuid)}",
            backend.read,
            ch,
            cached,
            timeout=timeout,
        )

    async def write(
        self,
        characteristic: Characteristic | UUIDLike,
        data: bytes | bytearray | memoryview,
        *,
        response: bool | None = None,
        timeout: float | None = 10.0,
    ) -> None:
        """Write a value. `response=None` uses a write request if the
        characteristic supports one, and a write command otherwise."""
        ch = self._char(characteristic)
        backend = self._require()
        data = bytes(data)
        if response is None:
            if Properties.WRITE in ch.properties:
                response = True
            elif Properties.WRITE_WITHOUT_RESPONSE in ch.properties:
                response = False
            else:
                raise BluetoothError(
                    f"{describe_uuid(ch.uuid)} is not writable "
                    f"({ch.properties.describe()})"
                )
        if not response and len(data) > backend.mtu - 3:
            raise ValueError(
                f"A write without response carries at most {backend.mtu - 3} bytes; "
                f"got {len(data)}"
            )
        await self._run(
            f"Writing {describe_uuid(ch.uuid)}",
            backend.write,
            ch,
            data,
            response,
            timeout=timeout,
        )

    async def read_descriptor(
        self,
        descriptor: Descriptor,
        *,
        cached: bool = False,
        timeout: float | None = 10.0,
    ) -> bytes:
        """Read a descriptor's value. `cached` works as it does for `read()`."""
        backend = self._require()
        return await self._run(
            f"Reading descriptor {describe_uuid(descriptor.uuid)}",
            backend.read_descriptor,
            descriptor,
            cached,
            timeout=timeout,
        )

    async def write_descriptor(
        self, descriptor: Descriptor, data: bytes, *, timeout: float | None = 10.0
    ) -> None:
        backend = self._require()
        await self._run(
            f"Writing descriptor {describe_uuid(descriptor.uuid)}",
            backend.write_descriptor,
            descriptor,
            bytes(data),
            timeout=timeout,
        )

    def subscribe(
        self,
        characteristic: Characteristic | UUIDLike,
        *,
        max_queued: int = 1024,
        is_notification: Callable[[bytes], bool] | None = None,
        timeout: float | None = 10.0,
    ) -> Subscription:
        """Receive notifications or indications. Use the result as an async
        context manager; it is an async iterator of `bytes` payloads that ends
        when the connection closes.

        Entering it turns notifications on, and raises `TimeoutError` if that
        takes longer than `timeout` seconds. `None` waits as long as it takes.
        On Apple platforms, a peripheral that needs pairing can make the OS
        ask the user to pair right then, so give them longer than the default.

        `is_notification` matters only on Apple platforms, where CoreBluetooth
        reports read results and notifications the same way. While a read of
        this characteristic is in flight, the first value to arrive is taken as
        its result, even if it was a notification. If the two can be told apart
        by their contents, pass a function that returns True for a
        notification, and those values come here instead of ending the read.
        If it returns True for the read's real result, the read times out.
        Other platforms tell the two apart themselves and never call it."""
        ch = self._char(characteristic)
        if not ch.properties & (Properties.NOTIFY | Properties.INDICATE):
            raise BluetoothError(
                f"{describe_uuid(ch.uuid)} cannot notify or indicate "
                f"({ch.properties.describe()})"
            )
        return Subscription(self, ch, max_queued, is_notification, timeout=timeout)

    async def pair(self, *, timeout: float | None = 60.0) -> None:
        """Pair (bond) with the peripheral, unless already paired.

        Where pairing needs the user, the OS asks: Android shows its own
        dialog, and on Linux the desktop's Bluetooth agent prompts for any
        passkey. On Windows only pairing that needs no input ("Just Works")
        is supported. Raises `PairingFailed` if pairing fails or is refused.

        Apple platforms have no pairing call, so this raises
        `NotImplementedError` there. They pair on demand instead, the first
        time an encrypted characteristic is read or written."""
        backend = self._require()
        await self._run("Pairing", backend.pair, timeout=timeout)

    async def unpair(self, *, timeout: float | None = 10.0) -> None:
        """Remove the pairing with the peripheral. This also disconnects, and
        any operation in flight fails with `NotConnected`.

        On Linux, BlueZ forgets the peripheral too, so scan for it again
        before reconnecting. Android lets only the user remove a pairing, in
        Bluetooth settings, and Apple platforms have no pairing call, so this
        raises `NotImplementedError` on both."""
        backend = self._require()
        try:
            await asyncio.wait_for(backend.unpair(), timeout)
        except TimeoutError:
            raise TimeoutError(
                f"Unpairing from {self.identifier} timed out after {timeout}s"
            ) from None
        await self.disconnect()  # In case the backend didn't report it.

    async def disconnect(self, *, timeout: float = 5.0) -> None:
        """Disconnect. Any operation in flight fails with `NotConnected`."""
        if self._backend is None or self._closed.is_set():
            return
        await self._backend.disconnect()
        try:
            await asyncio.wait_for(self._closed.wait(), timeout)
        except TimeoutError:
            log.warning(
                "%s did not confirm the disconnection; treating it as closed",
                self.identifier,
            )
            self._lost(None)

    # Internals.

    def _require(self, allow_closed: bool = False) -> BackendConnection:
        if self._backend is None:
            raise NotConnected(f"{self.identifier} is not connected")
        if self._closed.is_set() and not allow_closed:
            raise NotConnected(f"{self.identifier} is disconnected") from self._error
        return self._backend

    async def _run(
        self,
        what: str,
        operation: Callable[..., Awaitable[T]],
        *args,
        timeout: float | None,
    ) -> T:
        async with self._lock:
            self._require()
            log.debug("%s on %s", what, self.identifier)
            op = asyncio.ensure_future(operation(*args))
            closed = asyncio.ensure_future(self._closed.wait())
            try:
                done, _ = await asyncio.wait(
                    {op, closed}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED
                )
            except asyncio.CancelledError:
                await self._abandon(op)
                raise
            finally:
                closed.cancel()
            if op in done:
                return op.result()
            await self._abandon(op)
            if self._closed.is_set():
                raise NotConnected(
                    f"{what} failed: {self.identifier} disconnected"
                ) from self._error
            raise TimeoutError(f"{what} timed out after {timeout}s")

    @staticmethod
    async def _abandon(op: asyncio.Future) -> None:
        """Cancel `op` and let the backend clear its pending slot before the
        next operation takes the lock."""
        op.cancel()
        await asyncio.wait({op})
        _consume(op)

    async def _add_subscriber(self, sub: Subscription, timeout: float | None) -> None:
        subs = self._subscribers.setdefault(sub.characteristic, [])
        subs.append(sub)  # Before enabling, so nothing sent straight away is lost.
        if len(subs) > 1:
            return
        backend = self._require()
        try:
            await self._run(
                f"Subscribing to {describe_uuid(sub.characteristic.uuid)}",
                backend.set_notify,
                sub.characteristic,
                True,
                timeout=timeout,
            )
        except BaseException:
            subs.remove(sub)
            if not subs:
                del self._subscribers[sub.characteristic]
            raise

    async def _remove_subscriber(
        self, sub: Subscription, timeout: float | None
    ) -> None:
        sub._mailbox.close()
        subs = self._subscribers.get(sub.characteristic, [])
        if sub in subs:
            subs.remove(sub)
        if subs:
            return
        self._subscribers.pop(sub.characteristic, None)
        if self.is_connected:
            try:
                await self._run(
                    f"Unsubscribing from {describe_uuid(sub.characteristic.uuid)}",
                    self._require().set_notify,
                    sub.characteristic,
                    False,
                    timeout=timeout,
                )
            except (BluetoothError, TimeoutError) as exc:
                log.debug("Ignoring failure to unsubscribe: %s", exc)

    def _deliver(self, characteristic: Characteristic, data: bytes) -> None:
        subs = self._subscribers.get(characteristic)
        if not subs:
            log.debug(
                "Unsolicited notification from %s: %s",
                describe_uuid(characteristic.uuid),
                data.hex(" "),
            )
            return
        log.debug(
            "Notification from %s: %s",
            describe_uuid(characteristic.uuid),
            data.hex(" "),
        )
        for sub in subs:
            sub._mailbox.push(data)

    def _is_notification(self, characteristic: Characteristic, data: bytes) -> bool:
        for sub in self._subscribers.get(characteristic, ()):
            if sub._is_notification is None:
                continue
            try:
                if sub._is_notification(data):
                    return True
            except Exception:
                log.exception(
                    "is_notification() failed on %s; taking it as the read's result",
                    data.hex(" "),
                )
        return False

    def _lost(self, error: BaseException | None) -> None:
        if self._closed.is_set():
            return
        self._error = error
        self._closed.set()
        for subs in self._subscribers.values():
            for sub in subs:
                sub._mailbox.close()
        self._central._connections.discard(self)
        if error is None:
            log.debug("Disconnected from %s", self.identifier)
        else:
            log.info("Lost connection to %s: %s", self.identifier, error)


class Subscription:
    """Notifications from one characteristic. See `Connection.subscribe()`."""

    def __init__(
        self,
        connection: Connection,
        characteristic: Characteristic,
        max_queued: int,
        is_notification: Callable[[bytes], bool] | None = None,
        *,
        timeout: float | None = 10.0,
    ):
        self.connection = connection
        self.characteristic = characteristic
        #: How long entering waits for notifications to be turned on.
        self.timeout = timeout
        self._mailbox: _Mailbox[bytes] = _Mailbox(max_queued)
        self._is_notification = is_notification

    @property
    def dropped(self) -> int:
        """Payloads discarded because nobody was reading them fast enough."""
        return self._mailbox.dropped

    async def __aenter__(self) -> Self:
        await self.connection._add_subscriber(self, timeout=self.timeout)
        return self

    async def __aexit__(self, *exc_info) -> None:
        await self.connection._remove_subscriber(self, timeout=10.0)

    def __aiter__(self) -> Subscription:
        return self

    async def __anext__(self) -> bytes:
        item = await self._mailbox.get()
        if item is _CLOSED:
            raise StopAsyncIteration
        return item

    async def get(self, timeout: float | None = None) -> bytes:
        """The next payload. Raises `TimeoutError`, or `NotConnected` once the
        connection has closed and every queued payload has been read."""
        item = await asyncio.wait_for(self._mailbox.get(), timeout)
        if item is _CLOSED:
            raise NotConnected(
                f"{self.connection.identifier} disconnected"
            ) from self.connection.disconnect_error
        return item
