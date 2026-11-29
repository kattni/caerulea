"""WinRT backend for Windows 10 and 11, using pywinrt 4.

Peripherals are identified by MAC address, formatted `AA:BB:CC:DD:EE:FF`.

Threads: WinRT raises its events (advertisements, notifications, session
changes) on thread-pool threads. The handlers here copy what they need into
plain Python values on that thread and `post()` them to the event loop.

Cancellation: WinRT async operations are awaited on the loop. Each GATT
operation is awaited where it starts, so there is no pending-operation slot to
clear. When the core cancels one (on a timeout, say), this backend cancels the
WinRT operation and returns at once. pywinrt on its own would hold the
cancellation until Windows had wound the operation down, which takes about
7 seconds for an uncached request and may never happen for a connection
attempt.

COM apartments: pywinrt doesn't initialize COM. If nothing else has, the
first WinRT call puts the thread in the multithreaded apartment (MTA), which
needs nothing more. A thread that a GUI toolkit (or `pythoncom`/`comtypes`)
already made a single-threaded apartment (STA) only works if it pumps Windows
messages, because that is how completions get back to it. Toga's Winforms
backend runs its asyncio loop on an STA thread inside the Winforms message
loop, which pumps, so it should work. An STA thread running a plain asyncio
loop would hang; `open()` gives up after `OPEN_TIMEOUT` seconds with a message
saying so. None of this has been tried on Windows yet, in Toga or otherwise.

Scan responses: Windows reports a peripheral's advertising packet and its scan
response as separate events, and peripherals often put their name in the scan
response. So each report is merged with the latest packet of the other kind
from the same address: every report after the first exchange carries the name,
service UUIDs and data from both. Service-UUID filtering happens on the merged
report, not in the watcher, which would drop the scan responses. Bluetooth 5
extended advertisements are reported too, on Windows 10 2004 and later.

Unknown peripherals: Windows can only make an object for a peripheral it
knows, usually from a scan, so `connect()` raises `UnknownDevice` for any
other and the core scans for it.

Connecting: Windows has no connect or disconnect call. A `GattSession` with
`maintain_connection = True` asks Windows to connect and stay connected, but
Windows may not connect until there is a GATT request, so service discovery
starts straight away and is retried while the peripheral is unreachable, until
the core's timeout cancels it. The session's status reports disconnection
(bleak found it more dependable than `BluetoothLEDevice.ConnectionStatusChanged`).
`disconnect()` releases every WinRT object, which makes Windows drop the link
unless another app holds it, and reports the disconnection at once: Windows'
own confirmation can take over a minute, or never come if another app is
connected.

Pairing: only pairing that needs no input ("Just Works") is supported, through
custom pairing that accepts the confirmation itself. Each protection level is
tried from strongest to weakest, as bleak does, since Windows refuses a level
the peripheral can't meet rather than falling back.
"""

from __future__ import annotations

import asyncio
import dataclasses
import functools
import logging
import re
from collections.abc import Callable, Sequence
from typing import Any, Literal
from uuid import UUID

from winrt.system import unbox_string
from winrt.windows.devices.bluetooth import (
    BluetoothAdapter,
    BluetoothAddressType,
    BluetoothCacheMode,
    BluetoothConnectionStatus,
    BluetoothDeviceId,
    BluetoothLEDevice,
)
from winrt.windows.devices.bluetooth.advertisement import (
    BluetoothLEAdvertisementWatcher,
    BluetoothLEScanningMode,
)
from winrt.windows.devices.bluetooth.genericattributeprofile import (
    GattClientCharacteristicConfigurationDescriptorValue as CCCDValue,
)
from winrt.windows.devices.bluetooth.genericattributeprofile import (
    GattCommunicationStatus,
    GattDeviceService,
    GattSession,
    GattSessionStatus,
    GattWriteOption,
)
from winrt.windows.devices.enumeration import (
    DeviceInformation,
    DevicePairingKinds,
    DevicePairingProtectionLevel,
    DevicePairingResultStatus,
    DeviceUnpairingResultStatus,
)
from winrt.windows.devices.radios import RadioState
from winrt.windows.storage.streams import Buffer

from ..errors import (
    AdapterUnavailable,
    AttErrorCode,
    BluetoothError,
    ConnectionFailed,
    DeviceNotFound,
    GattError,
    NotConnected,
    PairingFailed,
    PermissionDenied,
)
from ..model import Advertisement, Characteristic, Descriptor, Properties, Service
from ..uuids import CCCD, GENERIC_ATTRIBUTE, describe_uuid, normalize_uuid
from .base import Backend, BackendConnection, ConnectionEvents, UnknownDevice

log = logging.getLogger("caerulea.winrt")

#: Seconds `open()` waits for Windows to find the adapter.
OPEN_TIMEOUT = 10.0
#: Seconds between attempts to discover services on an unreachable peripheral.
RETRY_INTERVAL = 1.0

# HRESULT_FROM_WIN32(ERROR_CANCELLED): Windows cancelled the operation, as it
# does to every pending GATT operation when the link drops.
_ERROR_CANCELLED = -2147023673

# BluetoothLEAdvertisementType
_SCAN_RESPONSE = 4
_EXTENDED = 5  # The event's is_scan_response and is_connectable say what it is.
_CONNECTABLE = {0: True, 1: True, 2: False, 3: False}

# Windows.Devices.Bluetooth.BluetoothError, as reported when a scan stops.
_SCAN_STOPPED = {
    1: (AdapterUnavailable, "Bluetooth is turned off or unavailable"),
    2: (BluetoothError, "the Bluetooth adapter is busy"),
    5: (PermissionDenied, "Bluetooth is disabled by policy"),
    6: (AdapterUnavailable, "this adapter can't scan for Bluetooth LE"),
    7: (PermissionDenied, "Bluetooth access is turned off in Windows privacy settings"),
    8: (PermissionDenied, "Windows needs the user's consent to use Bluetooth"),
}

_ADDRESS = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$", re.IGNORECASE)
_ADDRESS_PROPERTY = "System.Devices.Aep.DeviceAddress"

#: Pairing attempts, strongest first. None means Windows' default level.
_PROTECTION_LEVELS = (
    DevicePairingProtectionLevel.ENCRYPTION_AND_AUTHENTICATION,
    DevicePairingProtectionLevel.ENCRYPTION,
    None,
)


def _bytes(buffer) -> bytes:
    """Copy an IBuffer (or None) into bytes. pywinrt's IBuffer supports the
    buffer protocol."""
    return b"" if buffer is None else bytes(buffer)


def _buffer(data: bytes):
    # pywinrt before 4.2.1 accepts `bytes` here but the Bluetooth service
    # can't read it, so copy into a WinRT Buffer.
    buffer = Buffer(len(data))
    buffer.length = buffer.capacity
    with memoryview(buffer) as view:
        view[:] = data
    return buffer


def _uuid(guid) -> UUID:
    return normalize_uuid(str(guid))


def _format_address(address: int) -> str:
    return ":".join(f"{b:02X}" for b in address.to_bytes(6, "big"))


def _parse_address(identifier: str) -> int:
    if not _ADDRESS.match(identifier):
        raise DeviceNotFound(f"{identifier} isn't a Bluetooth address")
    return int(identifier.replace(":", ""), 16)


def _guarded(handler):
    """WinRT event handlers must never raise into WinRT: log instead."""

    @functools.wraps(handler)
    def wrapper(*args):
        try:
            handler(*args)
        except (
            OSError
        ) as exc:  # Usually the object closed while the event was on its way.
            log.debug("Ignoring %s in %s", exc, handler.__name__)
        except Exception:
            log.exception("Error in %s", handler.__name__)

    return wrapper


def _quietly(function: Callable, *args) -> None:
    """Call a WinRT teardown method, which raises if the object is already closed."""
    try:
        function(*args)
    except Exception as exc:  # noqa: BLE001
        log.debug(
            "Ignoring %s failure while releasing: %s",
            getattr(function, "__name__", function),
            exc,
        )


async def _resolve(operation):
    return await operation


def _consume(task: asyncio.Future) -> None:
    if not task.cancelled() and (exc := task.exception()) is not None:
        log.debug("A cancelled WinRT operation ended with %s", exc)


async def _await(start: Callable[[], Any]):
    """Start a WinRT async operation and await it. If we're cancelled, cancel
    the operation and return at once instead of waiting for Windows to wind
    it down, as pywinrt would."""
    operation = start()
    task = asyncio.ensure_future(_resolve(operation))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        _quietly(operation.cancel)
        task.add_done_callback(_consume)
        raise


async def _has_service(device_id: str, service_uuids: Sequence[UUID]) -> bool:
    """Whether Windows' cache says a device has any of `service_uuids`."""
    bluetooth_id = BluetoothDeviceId.from_id(device_id)
    for uuid in service_uuids:
        # bleak found that a selector for a service UUID alone finds nothing,
        # so each device is checked for each service.
        selector = (
            GattDeviceService.get_device_selector_for_bluetooth_device_id_and_uuid(
                bluetooth_id, uuid, BluetoothCacheMode.CACHED
            )
        )
        found = await _await(
            lambda selector=selector: DeviceInformation.find_all_async_aqs_filter(
                selector
            )
        )
        if len(found):
            return True
    return False


def _failure(result, what: str, connecting: bool = False) -> BluetoothError | None:
    """The error for a GATT result's `GattCommunicationStatus`, or None on success."""
    status = result.status
    if status == GattCommunicationStatus.SUCCESS:
        return None
    if status == GattCommunicationStatus.ACCESS_DENIED:
        return PermissionDenied(f"{what}: Windows denied access to the peripheral")
    code = (
        AttErrorCode(result.protocol_error)
        if status == GattCommunicationStatus.PROTOCOL_ERROR
        and result.protocol_error is not None
        else None
    )
    if status == GattCommunicationStatus.UNREACHABLE:
        message = f"{what} failed: the peripheral is unreachable"
    elif code is not None:
        message = f"{what} failed"
    else:
        message = f"{what} failed (GattCommunicationStatus {int(status)})"
    if connecting:
        return ConnectionFailed(
            message if code is None else f"{message} with ATT error {code:#04x}"
        )
    return GattError(message, code)


def _check(result, what: str, connecting: bool = False):
    if (error := _failure(result, what, connecting)) is not None:
        raise error
    return result


def _packet(args) -> tuple[bool, Advertisement]:
    """Decode a `BluetoothLEAdvertisementReceivedEventArgs`, on the thread it
    arrived on."""
    adv = args.advertisement
    kind = int(args.advertisement_type)
    service_data: dict[UUID, bytes] = {}
    tx_power = None
    for section in adv.data_sections:
        data_type, data = section.data_type, _bytes(section.data)
        if data_type == 0x16 and len(data) >= 2:  # Service data, 16-bit UUID
            service_data[normalize_uuid(int.from_bytes(data[:2], "little"))] = data[2:]
        elif data_type == 0x20 and len(data) >= 4:  # Service data, 32-bit UUID
            service_data[normalize_uuid(int.from_bytes(data[:4], "little"))] = data[4:]
        elif data_type == 0x21 and len(data) >= 16:  # Service data, 128-bit UUID
            service_data[UUID(bytes=bytes(reversed(data[:16])))] = data[16:]
        elif data_type == 0x0A and data:  # TX power level
            tx_power = int.from_bytes(data[:1], "little", signed=True)
    if kind == _EXTENDED:
        scan_response, connectable = (
            bool(args.is_scan_response),
            bool(args.is_connectable),
        )
    else:
        scan_response, connectable = kind == _SCAN_RESPONSE, _CONNECTABLE.get(kind)
    return scan_response, Advertisement(
        identifier=_format_address(args.bluetooth_address),
        name=adv.local_name or None,
        rssi=int(args.raw_signal_strength_in_dbm),
        service_uuids=tuple(dict.fromkeys(_uuid(u) for u in adv.service_uuids)),
        manufacturer_data={m.company_id: _bytes(m.data) for m in adv.manufacturer_data},
        service_data=service_data,
        tx_power=tx_power,
        connectable=connectable,
        native=args,
    )


def _merge(packet: Advertisement, other: Advertisement | None) -> Advertisement:
    """Fill in what `packet` lacks from `other`, the latest packet of the other kind."""
    if other is None:
        return packet
    return dataclasses.replace(
        packet,
        name=packet.name or other.name,
        service_uuids=tuple(dict.fromkeys(packet.service_uuids + other.service_uuids)),
        manufacturer_data={**other.manufacturer_data, **packet.manufacturer_data},
        service_data={**other.service_data, **packet.service_data},
        tx_power=packet.tx_power if packet.tx_power is not None else other.tx_power,
        connectable=packet.connectable
        if packet.connectable is not None
        else other.connectable,
    )


class WinRTBackend(Backend):
    name = "winrt"

    def __init__(
        self,
        *,
        cached_services: bool = False,
        address_type: Literal["public", "random"] | None = None,
    ) -> None:
        """`cached_services=True` lets Windows answer service discovery from
        its cache instead of asking the peripheral, which is much quicker for
        one it has connected to before. Leave it off for a peripheral whose
        services can change, such as one under development.

        `address_type` is the kind of address the peripheral uses, `"public"`
        or `"random"`, for one that Windows can't connect to without being
        told. By default Windows works it out."""
        super().__init__()
        kinds = {
            "public": BluetoothAddressType.PUBLIC,
            "random": BluetoothAddressType.RANDOM,
        }
        if address_type is not None and address_type not in kinds:
            raise ValueError(
                f"address_type must be 'public' or 'random', not {address_type!r}"
            )
        self._address_type = None if address_type is None else kinds[address_type]
        self._cache_mode = (
            BluetoothCacheMode.CACHED
            if cached_services
            else BluetoothCacheMode.UNCACHED
        )
        self._radio = None
        self._watcher = None
        self._watcher_tokens: list[tuple[Callable, object]] = []
        self._wanted: frozenset[UUID] = frozenset()
        #: The latest [advertising packet, scan response] from each address in this
        #: scan.
        self._seen: dict[str, list[Advertisement | None]] = {}
        self._connections: set[_Connection] = set()

    async def open(self) -> None:
        # Desktop apps need no permission to use Bluetooth.
        # (`Radio.RequestAccessAsync()` is only about turning the radio on and off,
        # so it isn't asked.)
        try:
            adapter = await asyncio.wait_for(
                _await(BluetoothAdapter.get_default_async), OPEN_TIMEOUT
            )
        except OSError as exc:
            raise AdapterUnavailable(
                f"Windows couldn't find the Bluetooth adapter: {exc}"
            ) from exc
        except TimeoutError:
            raise AdapterUnavailable(
                f"Windows didn't report a Bluetooth adapter within {OPEN_TIMEOUT}s. "
                "If this thread is a COM single-threaded apartment (STA), it must "
                "pump Windows messages for WinRT to work."
            ) from None
        if adapter is None:
            raise AdapterUnavailable("This computer has no Bluetooth adapter")
        if not adapter.is_low_energy_supported:
            raise AdapterUnavailable(
                "This computer's Bluetooth adapter doesn't support Bluetooth Low Energy"
            )
        self._radio = await _await(adapter.get_radio_async)
        self._check_radio()

    async def close(self) -> None:
        await self.stop_scan()
        for conn in list(self._connections):
            conn._lost(None)
        self._radio = None

    def _check_radio(self) -> None:
        if self._radio is not None and self._radio.state != RadioState.ON:
            raise AdapterUnavailable("Bluetooth is turned off")

    # Scanning.

    async def start_scan(
        self, service_uuids: Sequence[UUID], *, passive: bool = False
    ) -> None:
        self._check_radio()
        watcher = BluetoothLEAdvertisementWatcher()
        # Active scanning asks for scan responses.
        watcher.scanning_mode = (
            BluetoothLEScanningMode.PASSIVE
            if passive
            else BluetoothLEScanningMode.ACTIVE
        )
        # Report Bluetooth 5 extended advertisements, as BlueZ, CoreBluetooth
        # and (where supported) the Android backend do. Windows 10 2004 added it.
        try:
            watcher.allow_extended_advertisements = True
        except (AttributeError, OSError) as exc:
            log.debug("This Windows can't report extended advertisements: %s", exc)
        self._watcher_tokens = [
            (
                watcher.remove_received,
                watcher.add_received(functools.partial(self._on_received, watcher)),
            ),
            (
                watcher.remove_stopped,
                watcher.add_stopped(functools.partial(self._on_stopped, watcher)),
            ),
        ]
        self._wanted = frozenset(service_uuids)
        self._seen.clear()
        self._watcher = watcher
        try:
            watcher.start()
        except OSError as exc:
            await self.stop_scan()
            raise BluetoothError(f"Windows couldn't start scanning: {exc}") from exc

    async def stop_scan(self) -> None:
        watcher, self._watcher = self._watcher, None
        if watcher is None:
            return
        _quietly(watcher.stop)
        for remove, token in self._watcher_tokens:
            _quietly(remove, token)
        self._watcher_tokens = []
        self._seen.clear()

    # Watcher events, on a thread-pool thread. `watcher` identifies the scan,
    # since pywinrt wraps the sender in a new Python object each time.

    @_guarded
    def _on_received(self, watcher, sender, args) -> None:
        self.post(self._received, watcher, *_packet(args))

    @_guarded
    def _on_stopped(self, watcher, sender, args) -> None:
        self.post(self._stopped, watcher, int(args.error))

    # Watcher events, on the loop.

    def _received(self, watcher, scan_response: bool, packet: Advertisement) -> None:
        if watcher is not self._watcher:
            return
        latest = self._seen.setdefault(packet.identifier, [None, None])
        latest[scan_response] = packet
        merged = _merge(packet, latest[not scan_response])
        if self._wanted and self._wanted.isdisjoint(merged.service_uuids):
            return
        self.emit_advertisement(merged)

    def _stopped(self, watcher, error: int) -> None:
        if watcher is not self._watcher:
            return  # stop_scan() stopped it, or it's from an earlier scan.
        log.debug("The advertisement watcher stopped (BluetoothError %d)", error)
        error_class, reason = _SCAN_STOPPED.get(
            error,
            (BluetoothError, f"Windows stopped the scan (BluetoothError {error})"),
        )
        self.emit_scan_error(error_class(f"Scanning stopped: {reason}"))

    # Connecting.

    async def connected_peripherals(
        self, service_uuids: Sequence[UUID]
    ) -> list[Advertisement]:
        self._check_radio()
        # This selector already leaves out Bluetooth Classic devices.
        selector = BluetoothLEDevice.get_device_selector_from_connection_status(
            BluetoothConnectionStatus.CONNECTED
        )
        devices = await _await(
            lambda: DeviceInformation.find_all_async(selector, [_ADDRESS_PROPERTY])
        )
        found = []
        for info in devices:
            # Nearly every peripheral has Generic Attribute, so take it as a match.
            if set(service_uuids) != {GENERIC_ATTRIBUTE} and not await _has_service(
                info.id, service_uuids
            ):
                continue
            address = unbox_string(info.properties[_ADDRESS_PROPERTY]).upper()
            found.append(Advertisement(identifier=address, name=info.name or None))
        return found

    async def connect(
        self,
        identifier: str,
        events: ConnectionEvents,
        pair: bool = False,
        services: Sequence[UUID] | None = None,
    ) -> BackendConnection:
        self._check_radio()
        conn = _Connection(self, _parse_address(identifier), identifier.upper(), events)
        self._connections.add(conn)
        try:
            await conn.open(pair, services)
        except BaseException:
            self._connections.discard(conn)
            raise
        return conn


class _Connection(BackendConnection):
    def __init__(
        self,
        backend: WinRTBackend,
        address: int,
        identifier: str,
        events: ConnectionEvents,
    ):
        self.backend = backend
        self.address = address
        self.identifier = identifier
        self._events = events
        self._device = None
        self._session = None
        self._native_services: list = []
        #: (object, event name, token) for each WinRT event handler, to remove on
        #: release.
        self._tokens: list[tuple[Any, str, object]] = []
        self._active: asyncio.Future | None = None
        self._closing = False
        self._closed = False
        # Until open() returns, failures surface as its exception, not as a
        # disconnection.
        self._opened = False
        self.services = []
        self.mtu = 23

    def _watch(self, obj, event: str, handler: Callable) -> None:
        self._tokens.append((obj, event, getattr(obj, f"add_{event}")(handler)))

    def _unwatch(self, obj=None) -> None:
        """Remove the event handlers on `obj`, or on everything."""
        for entry in [t for t in self._tokens if obj is None or t[0] is obj]:
            self._tokens.remove(entry)
            _quietly(getattr(entry[0], f"remove_{entry[1]}"), entry[2])

    async def open(self, pair: bool, services: Sequence[UUID] | None) -> None:
        self._active = self.backend.loop.create_future()
        try:
            address_type = self.backend._address_type
            args = (
                (self.address,)
                if address_type is None
                else (self.address, address_type)
            )
            device = await self._call(
                lambda: BluetoothLEDevice.from_bluetooth_address_async(*args)
            )
            if device is None:
                raise UnknownDevice(f"Windows doesn't know {self.identifier}")
            self._device = device
            if pair:
                await self.pair()  # This connects, if need be.
            session = await self._call(
                lambda: GattSession.from_device_id_async(device.bluetooth_device_id)
            )
            if session is None or not session.can_maintain_connection:
                raise ConnectionFailed(
                    f"Windows can't keep a connection to {self.identifier}"
                )
            self._session = session
            self._watch(
                session, "session_status_changed", self._on_session_status_changed
            )
            self._watch(session, "max_pdu_size_changed", self._on_max_pdu_size_changed)
            session.maintain_connection = True
            await self._discover(services)
            # No event comes if the session was already active, say because
            # the peripheral is paired and connected.
            if (
                session.session_status == GattSessionStatus.ACTIVE
                and not self._active.done()
            ):
                self._active.set_result(None)
            await self._active
            self.mtu = int(session.max_pdu_size)
        except (NotConnected, GattError, OSError) as exc:
            self._lost(None)
            raise ConnectionFailed(
                f"Couldn't connect to {self.identifier}: {exc}"
            ) from exc
        except BaseException:
            self._lost(None)
            raise
        self._opened = True

    async def _discover(self, wanted: Sequence[UUID] | None) -> None:
        mode = self.backend._cache_mode
        device = self._device
        if wanted is None:
            requests = [lambda: device.get_gatt_services_async(mode)]
        else:
            requests = [
                lambda uuid=uuid: device.get_gatt_services_for_uuid_async(uuid, mode)
                for uuid in wanted
            ]
        for request in requests:
            # Hold every service until release: Windows keeps the link while
            # any is open.
            self._native_services.extend(await self._services(request))
        services = []
        for s in self._native_services:
            svc = Service(_uuid(s.uuid), s.attribute_handle, True, native=s)
            what = f"Discovering characteristics of {describe_uuid(svc.uuid)}"
            for c in await self._children(
                lambda s=s: s.get_characteristics_async(mode), "characteristics", what
            ):
                props = Properties(int(c.characteristic_properties) & 0xFF)
                ch = Characteristic(
                    _uuid(c.uuid), c.attribute_handle, props, svc, native=c
                )
                what = f"Discovering descriptors of {describe_uuid(ch.uuid)}"
                ch.descriptors = [
                    Descriptor(_uuid(d.uuid), d.attribute_handle, ch, native=d)
                    for d in await self._children(
                        lambda c=c: c.get_descriptors_async(mode), "descriptors", what
                    )
                ]
                svc.characteristics.append(ch)
            services.append(svc)
        self.services = services

    async def _services(self, start: Callable[[], Any]) -> list:
        while True:  # The first request is what makes Windows connect.
            result = await self._call(start)
            if result.status != GattCommunicationStatus.UNREACHABLE:
                break
            log.debug("%s is unreachable; retrying service discovery", self.identifier)
            await asyncio.sleep(RETRY_INTERVAL)
        return list(_check(result, "Discovering services", connecting=True).services)

    async def _children(self, start: Callable[[], Any], field: str, what: str) -> list:
        result = await self._call(start)
        # Windows keeps some services, such as HID, to itself.
        if result.status == GattCommunicationStatus.ACCESS_DENIED:
            log.debug("%s: Windows denied access; leaving them out", what)
            return []
        return list(getattr(_check(result, what, connecting=True), field))

    async def _call(self, start: Callable[[], Any]):
        """Run one WinRT async operation, failing if the connection closes meanwhile."""
        if self._closed:
            raise NotConnected(f"{self.identifier} is disconnected")
        try:
            result = await _await(start)
        except OSError as exc:
            if self._closed or getattr(exc, "winerror", None) == _ERROR_CANCELLED:
                raise NotConnected(f"{self.identifier} disconnected") from exc
            raise GattError(f"Windows reported an error: {exc}") from exc
        if self._closed:
            raise NotConnected(f"{self.identifier} disconnected")
        return result

    # WinRT events, on a thread-pool thread.

    @_guarded
    def _on_session_status_changed(self, sender, args) -> None:
        self.backend.post(
            self._session_status_changed, int(args.status), int(args.error)
        )

    @_guarded
    def _on_max_pdu_size_changed(self, sender, args) -> None:
        self.backend.post(self._max_pdu_size_changed, int(sender.max_pdu_size))

    def _on_value_changed(self, characteristic: Characteristic) -> Callable:
        @_guarded
        def handler(sender, args) -> None:
            self.backend.post(
                self._notified, characteristic, _bytes(args.characteristic_value)
            )

        return handler

    # WinRT events, on the loop.

    def _session_status_changed(self, status: int, error: int) -> None:
        log.debug(
            "%s: GattSessionStatus %d (BluetoothError %d)",
            self.identifier,
            status,
            error,
        )
        if status == GattSessionStatus.ACTIVE:
            if self._active is not None and not self._active.done():
                self._active.set_result(None)
        elif status == GattSessionStatus.CLOSED:
            detail = f" (BluetoothError {error})" if error else ""
            self._lost(
                None
                if self._closing
                else ConnectionFailed(f"{self.identifier} disconnected{detail}")
            )

    def _max_pdu_size_changed(self, size: int) -> None:
        log.debug("%s: MTU is now %d", self.identifier, size)
        if not self._closed:
            self.mtu = size

    def _notified(self, characteristic: Characteristic, data: bytes) -> None:
        if not self._closed:
            self._events.notification(characteristic, data)

    # Tearing down.

    def _lost(self, reason: BaseException | None) -> None:
        if self._closed:
            return
        self._closed = True
        if self._active is not None and not self._active.done():
            self._active.set_exception(
                reason or ConnectionFailed(f"{self.identifier} disconnected")
            )
            # Retrieved by open(); stop asyncio warning if it isn't.
            self._active.exception()
        # Drop every WinRT object, so Windows ends the link unless another app holds it.
        self._unwatch()
        for service in self._native_services:
            _quietly(service.close)
        self._native_services = []
        for obj in (self._session, self._device):
            if obj is not None:
                _quietly(obj.close)
        self._session = self._device = None
        self.backend._connections.discard(self)
        if self._opened:
            self._events.disconnected(reason)

    # GATT operations.

    async def read(self, characteristic: Characteristic, cached: bool = False) -> bytes:
        c = characteristic.native
        mode = BluetoothCacheMode.CACHED if cached else BluetoothCacheMode.UNCACHED
        result = await self._call(lambda: c.read_value_async(mode))
        return _bytes(
            _check(result, f"Reading {describe_uuid(characteristic.uuid)}").value
        )

    async def write(
        self, characteristic: Characteristic, data: bytes, with_response: bool
    ) -> None:
        c = characteristic.native
        option = (
            GattWriteOption.WRITE_WITH_RESPONSE
            if with_response
            else GattWriteOption.WRITE_WITHOUT_RESPONSE
        )
        result = await self._call(
            lambda: c.write_value_with_result_async(_buffer(data), option)
        )
        _check(result, f"Writing {describe_uuid(characteristic.uuid)}")

    async def read_descriptor(
        self, descriptor: Descriptor, cached: bool = False
    ) -> bytes:
        d = descriptor.native
        mode = BluetoothCacheMode.CACHED if cached else BluetoothCacheMode.UNCACHED
        result = await self._call(lambda: d.read_value_async(mode))
        return _bytes(
            _check(result, f"Reading descriptor {describe_uuid(descriptor.uuid)}").value
        )

    async def write_descriptor(self, descriptor: Descriptor, data: bytes) -> None:
        if descriptor.uuid == CCCD:
            raise BluetoothError(
                f"Write {describe_uuid(CCCD)} with Connection.subscribe(), which also "
                "registers for Windows' notification events"
            )
        d = descriptor.native
        result = await self._call(
            lambda: d.write_value_with_result_async(_buffer(data))
        )
        _check(result, f"Writing descriptor {describe_uuid(descriptor.uuid)}")

    async def set_notify(self, characteristic: Characteristic, enabled: bool) -> None:
        c = characteristic.native
        if not enabled:
            value = CCCDValue.NONE
        elif Properties.NOTIFY in characteristic.properties:
            value = CCCDValue.NOTIFY
        else:
            value = CCCDValue.INDICATE
        if enabled:  # Before writing the CCCD, so nothing sent straight away is lost.
            self._unwatch(c)
            self._watch(c, "value_changed", self._on_value_changed(characteristic))
        action = "Subscribing to" if enabled else "Unsubscribing from"
        what = f"{action} {describe_uuid(characteristic.uuid)}"
        succeeded = False
        try:
            _check(
                await self._call(
                    lambda: (
                        c.write_client_characteristic_configuration_descriptor_with_result_async(
                            value
                        )
                    )
                ),
                what,
            )
            succeeded = True
        finally:
            # Stop listening once notifications are off (even if the CCCD write
            # failed), or if turning them on failed.
            if not (enabled and succeeded):
                self._unwatch(c)

    # Pairing.

    async def _pairing(self, what: str):
        """The peripheral's `DeviceInformationPairing`, freshly fetched, since
        the one `BluetoothLEDevice` holds isn't kept up to date."""
        if self._closed:
            raise NotConnected(f"{self.identifier} is disconnected")
        try:
            info = await _await(
                lambda: DeviceInformation.create_from_id_async(self._device.device_id)
            )
        except OSError as exc:
            raise PairingFailed(f"{what}: {exc}") from exc
        return info.pairing

    async def pair(self) -> None:
        what = f"Couldn't pair with {self.identifier}"
        pairing = await self._pairing(what)
        if pairing.is_paired:
            return
        if not pairing.can_pair:
            raise PairingFailed(f"{what}: Windows says it can't be paired")
        custom = pairing.custom
        kind = DevicePairingKinds.CONFIRM_ONLY
        not_met = DevicePairingResultStatus.PROTECTION_LEVEL_COULD_NOT_BE_MET
        token = custom.add_pairing_requested(_accept_pairing)
        try:
            for level in _PROTECTION_LEVELS:
                if level is None:
                    start = functools.partial(custom.pair_async, kind)
                else:
                    start = functools.partial(
                        custom.pair_with_protection_level_async, kind, level
                    )
                status = (await self._call(start)).status
                if status != not_met:
                    break
                log.debug("%s: protection level %s not met", self.identifier, level)
        except GattError as exc:  # How _call() reports a WinRT error.
            raise PairingFailed(f"{what}: {exc}") from exc
        finally:
            _quietly(custom.remove_pairing_requested, token)
        if status not in (
            DevicePairingResultStatus.PAIRED,
            DevicePairingResultStatus.ALREADY_PAIRED,
        ):
            raise PairingFailed(f"{what}: Windows reported {_name(status)}")

    async def unpair(self) -> None:
        what = f"Couldn't unpair from {self.identifier}"
        if self._closed:
            raise NotConnected(f"{self.identifier} is disconnected")
        self._closing = True  # Unpairing drops the link.
        try:
            pairing = await self._pairing(what)
            try:
                result = await _await(pairing.unpair_async)
            except OSError as exc:
                raise PairingFailed(f"{what}: {exc}") from exc
            if result.status not in (
                DeviceUnpairingResultStatus.UNPAIRED,
                DeviceUnpairingResultStatus.ALREADY_UNPAIRED,
            ):
                raise PairingFailed(f"{what}: Windows reported {_name(result.status)}")
        except BaseException:
            self._closing = False
            raise
        await self._release()

    async def disconnect(self) -> None:
        if self._closed or self._closing:
            return
        self._closing = True
        await self._release()

    async def _release(self) -> None:
        self._unwatch()
        # bleak found that closing services straight after removing handlers
        # can hang, and gives handlers already running a moment to finish.
        await asyncio.sleep(0.1)
        self._lost(None)


@_guarded
def _accept_pairing(sender, args) -> None:
    """Accept Windows' request to confirm a "Just Works" pairing. Called on a
    thread-pool thread, and must answer before returning."""
    args.accept()


def _name(status) -> str:
    return getattr(status, "name", str(status))
