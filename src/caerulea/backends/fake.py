"""An in-memory backend with scriptable peripherals.

Use it to test code that talks to a peripheral, or to develop an app with no
hardware nearby:

```python
wand = FakePeripheral("AA:BB:CC:DD:EE:FF", name="TW_WANDBLUE")
uart = wand.add_service("6e400001-b5a3-f393-e0a9-e50e24dcca9e")
tx = uart.add_characteristic("6e400003-b5a3-f393-e0a9-e50e24dcca9e", Properties.NOTIFY)
central = Central(backend=FakeBackend([wand]))
...
wand.notify(tx, b"\\x01\\x02")
```

Like Android, a fake connection fails any GATT operation that starts while
another is in flight, so code that relies on the core's queueing is exercised.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
from collections.abc import Callable, Iterable, Mapping, Sequence
from uuid import UUID

from ..errors import (
    AdapterUnavailable,
    AttErrorCode,
    ConnectionFailed,
    DeviceNotFound,
    GattError,
    PairingFailed,
    PermissionDenied,
)
from ..model import Advertisement, Characteristic, Descriptor, Properties, Service
from ..uuids import CCCD, GENERIC_ATTRIBUTE, UUIDLike, normalize_uuid
from .base import Backend, BackendConnection, ConnectionEvents


class FakeDescriptor:
    def __init__(self, uuid: UUIDLike, value: bytes = b""):
        self.uuid = normalize_uuid(uuid)
        self.value = bytes(value)


class FakeCharacteristic:
    def __init__(
        self,
        uuid: UUIDLike,
        properties: Properties,
        value: bytes = b"",
        *,
        on_read: Callable[[], bytes] | None = None,
        on_write: Callable[[bytes], None] | None = None,
        descriptors: Mapping[UUIDLike, bytes] | None = None,
    ):
        self.uuid = normalize_uuid(uuid)
        self.properties = Properties(properties)
        self.value = bytes(value)
        self.on_read = on_read
        #: Called with each value written. It may call `FakePeripheral.notify()`
        #: to answer, as a command/response protocol would.
        self.on_write = on_write
        self.writes: list[bytes] = []
        self.descriptors = [
            FakeDescriptor(u, v) for u, v in (descriptors or {}).items()
        ]
        if self.properties & (Properties.NOTIFY | Properties.INDICATE) and not any(
            d.uuid == CCCD for d in self.descriptors
        ):
            self.descriptors.append(FakeDescriptor(CCCD, b"\x00\x00"))


class FakeService:
    def __init__(self, uuid: UUIDLike, primary: bool = True):
        self.uuid = normalize_uuid(uuid)
        self.primary = primary
        self.characteristics: list[FakeCharacteristic] = []

    def add_characteristic(
        self, uuid: UUIDLike, properties: Properties, value: bytes = b"", **kwargs
    ) -> FakeCharacteristic:
        ch = FakeCharacteristic(uuid, properties, value, **kwargs)
        self.characteristics.append(ch)
        return ch


class FakePeripheral:
    def __init__(
        self,
        identifier: str,
        name: str | None = None,
        *,
        rssi: int = -60,
        service_uuids: Iterable[UUIDLike] = (),
        manufacturer_data: Mapping[int, bytes] | None = None,
        service_data: Mapping[UUIDLike, bytes] | None = None,
        connectable: bool = True,
        advertise_interval: float = 0.02,
        mtu: int = 23,
        pairable: bool = True,
    ):
        self.identifier = identifier
        self.name = name
        self.rssi = rssi
        self.service_uuids = tuple(normalize_uuid(u) for u in service_uuids)
        self.manufacturer_data = dict(manufacturer_data or {})
        self.service_data = {
            normalize_uuid(k): bytes(v) for k, v in (service_data or {}).items()
        }
        self.connectable = connectable
        self.advertise_interval = advertise_interval
        self.mtu = mtu
        #: Whether pairing succeeds. Set False to make it fail.
        self.pairable = pairable
        self.paired = False
        #: Set to False to stop advertising, as a sleeping device would.
        self.advertising = True
        self.services: list[FakeService] = []
        self._connections: list[_FakeConnection] = []

    @property
    def connected(self) -> bool:
        return bool(self._connections)

    def add_service(self, uuid: UUIDLike, primary: bool = True) -> FakeService:
        svc = FakeService(uuid, primary)
        self.services.append(svc)
        return svc

    def characteristic(self, uuid: UUIDLike) -> FakeCharacteristic:
        wanted = normalize_uuid(uuid)
        return next(
            c for s in self.services for c in s.characteristics if c.uuid == wanted
        )

    def advertisement(self) -> Advertisement:
        return Advertisement(
            identifier=self.identifier,
            name=self.name,
            rssi=self.rssi,
            service_uuids=self.service_uuids,
            manufacturer_data=dict(self.manufacturer_data),
            service_data=dict(self.service_data),
            connectable=self.connectable,
            native=self,
        )

    def notify(
        self, characteristic: FakeCharacteristic | UUIDLike, data: bytes
    ) -> None:
        """Send a notification to every connection subscribed to it."""
        fc = (
            characteristic
            if isinstance(characteristic, FakeCharacteristic)
            else self.characteristic(characteristic)
        )
        for conn in self._connections:
            conn._notify(fc, bytes(data))

    def disconnect(self, error: BaseException | None = None) -> None:
        """Drop every connection from the peripheral's side."""
        error = error or ConnectionFailed(f"{self.identifier} closed the connection")
        for conn in list(self._connections):
            conn._backend.post(conn._closed, error)


class FakeBackend(Backend):
    name = "fake"

    def __init__(
        self,
        peripherals: Iterable[FakePeripheral] = (),
        *,
        latency: float = 0.0,
        unavailable: str | None = None,
        permission_denied: bool = False,
    ):
        super().__init__()
        self.peripherals = list(peripherals)
        #: Seconds each GATT operation and connection attempt takes.
        self.latency = latency
        self.unavailable = unavailable
        self.permission_denied = permission_denied
        self.scanning = False
        #: The service UUIDs the latest scan was started with; empty means all.
        self.scan_uuids: frozenset[UUID] = frozenset()
        #: Whether the latest scan was started passive.
        self.passive = False
        self._scan_task: asyncio.Task | None = None

    async def open(self) -> None:
        if self.permission_denied:
            raise PermissionDenied("Bluetooth permission denied (fake)")
        if self.unavailable:
            raise AdapterUnavailable(self.unavailable)

    async def start_scan(
        self, service_uuids: Sequence[UUID], *, passive: bool = False
    ) -> None:
        self.scanning = True
        self.scan_uuids = frozenset(service_uuids)
        self.passive = passive
        self._scan_task = asyncio.get_running_loop().create_task(
            self._advertise(set(service_uuids))
        )

    async def stop_scan(self) -> None:
        self.scanning = False
        if self._scan_task is not None:
            self._scan_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._scan_task
            self._scan_task = None

    async def _advertise(self, wanted: set[UUID]) -> None:
        interval = min((p.advertise_interval for p in self.peripherals), default=0.05)
        while True:
            for p in self.peripherals:
                if p.advertising and (not wanted or wanted & set(p.service_uuids)):
                    self.post(self.emit_advertisement, p.advertisement())
            await asyncio.sleep(interval)

    async def connected_peripherals(
        self, service_uuids: Sequence[UUID]
    ) -> list[Advertisement]:
        """The peripherals connected through this backend. Fake peripherals
        don't list the Generic Attribute service, so it matches them all."""
        wanted = set(service_uuids)
        return [
            Advertisement(identifier=p.identifier, name=p.name)
            for p in self.peripherals
            if p.connected
            and (
                GENERIC_ATTRIBUTE in wanted
                or not wanted.isdisjoint(s.uuid for s in p.services)
            )
        ]

    async def connect(
        self,
        identifier: str,
        events: ConnectionEvents,
        pair: bool = False,
        services: Sequence[UUID] | None = None,
    ) -> BackendConnection:
        peripheral = next(
            (p for p in self.peripherals if p.identifier.lower() == identifier.lower()),
            None,
        )
        if peripheral is None:
            raise DeviceNotFound(f"No fake peripheral {identifier}")
        await asyncio.sleep(self.latency)
        if not peripheral.connectable or not peripheral.advertising:
            raise ConnectionFailed(f"{identifier} is not accepting connections")
        conn = _FakeConnection(self, peripheral, events, services)
        peripheral._connections.append(conn)
        if pair:
            try:
                await conn.pair()
            except BaseException:
                peripheral._connections.remove(conn)
                raise
        return conn


class _FakeConnection(BackendConnection):
    def __init__(
        self,
        backend: FakeBackend,
        peripheral: FakePeripheral,
        events: ConnectionEvents,
        services: Sequence[UUID] | None,
    ):
        self._backend = backend
        self._peripheral = peripheral
        self._events = events
        self._busy = False
        self._notifying: set[FakeCharacteristic] = set()
        #: The "OS's" copy of each value, from the last read or notification.
        self._cache: dict[FakeCharacteristic | FakeDescriptor, bytes] = {}
        self._model: dict[FakeCharacteristic, Characteristic] = {}
        self.mtu = peripheral.mtu
        self.services = []
        handles = itertools.count(1)
        for fs in peripheral.services:
            if services is not None and fs.uuid not in services:
                continue
            svc = Service(fs.uuid, next(handles), fs.primary, native=fs)
            for fc in fs.characteristics:
                ch = Characteristic(
                    fc.uuid, next(handles), fc.properties, svc, native=fc
                )
                ch.descriptors = [
                    Descriptor(fd.uuid, next(handles), ch, native=fd)
                    for fd in fc.descriptors
                ]
                svc.characteristics.append(ch)
                self._model[fc] = ch
            self.services.append(svc)

    @contextlib.asynccontextmanager
    async def _gatt(self):
        if self._busy:
            raise GattError(
                "GATT busy: an operation started before the previous one finished"
            )
        if self not in self._peripheral._connections:
            raise GattError("Not connected")
        self._busy = True
        try:
            await asyncio.sleep(self._backend.latency)
            yield
        finally:
            self._busy = False

    async def read(self, characteristic: Characteristic, cached: bool = False) -> bytes:
        fc: FakeCharacteristic = characteristic.native
        if cached and fc in self._cache:
            return self._cache[fc]
        async with self._gatt():
            if Properties.READ not in fc.properties:
                raise GattError("Read not permitted", AttErrorCode.READ_NOT_PERMITTED)
            value = fc.on_read() if fc.on_read else fc.value
            self._cache[fc] = value
            return value

    async def write(
        self, characteristic: Characteristic, data: bytes, with_response: bool
    ) -> None:
        fc: FakeCharacteristic = characteristic.native
        needed = (
            Properties.WRITE if with_response else Properties.WRITE_WITHOUT_RESPONSE
        )
        async with self._gatt():
            if needed not in fc.properties:
                raise GattError("Write not permitted", AttErrorCode.WRITE_NOT_PERMITTED)
            fc.value = data
            fc.writes.append(data)
            if fc.on_write:
                fc.on_write(data)

    async def read_descriptor(
        self, descriptor: Descriptor, cached: bool = False
    ) -> bytes:
        fd: FakeDescriptor = descriptor.native
        if cached and fd in self._cache:
            return self._cache[fd]
        async with self._gatt():
            self._cache[fd] = fd.value
            return fd.value

    async def write_descriptor(self, descriptor: Descriptor, data: bytes) -> None:
        async with self._gatt():
            descriptor.native.value = data

    async def set_notify(self, characteristic: Characteristic, enabled: bool) -> None:
        fc: FakeCharacteristic = characteristic.native
        async with self._gatt():
            if enabled:
                self._notifying.add(fc)
            else:
                self._notifying.discard(fc)
            use_indicate = Properties.NOTIFY not in fc.properties
            cccd = (
                b"\x00\x00"
                if not enabled
                else (b"\x02\x00" if use_indicate else b"\x01\x00")
            )
            for fd in fc.descriptors:
                if fd.uuid == CCCD:
                    fd.value = cccd

    async def pair(self) -> None:
        async with self._gatt():
            if not self._peripheral.pairable:
                raise PairingFailed(f"{self._peripheral.identifier} refused to pair")
            self._peripheral.paired = True

    async def unpair(self) -> None:
        self._peripheral.paired = False
        self._closed(None)

    async def disconnect(self) -> None:
        self._backend.post(self._closed, None)

    def _notify(self, fc: FakeCharacteristic, data: bytes) -> None:
        if fc in self._notifying:
            self._cache[fc] = data
            self._backend.post(self._events.notification, self._model[fc], data)

    def _closed(self, error: BaseException | None) -> None:
        if self in self._peripheral._connections:
            self._peripheral._connections.remove(self)
            self._events.disconnected(error)
