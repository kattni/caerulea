"""CoreBluetooth backend for macOS. It should also work on iOS, but that is untested.

CoreBluetooth calls its delegates on a private dispatch queue created here, so
callbacks arrive on a GCD worker thread whatever event loop is running. The
delegates convert Objective-C values to Python ones on that thread and
`post()` the results to the event loop.

Apple platforms hide MAC addresses: `Advertisement.identifier` is a UUID that
CoreBluetooth assigns per host.

CoreBluetooth only connects to a peripheral this host has seen, so `connect()`
raises `UnknownDevice` for any other and the core scans for it.

CoreBluetooth reports read results and notifications through the same delegate
method, `peripheral:didUpdateValueForCharacteristic:error:`, so a notification
that arrives while a read of the same characteristic is in flight looks just
like the read's result. Such a value ends the read unless a subscriber's
`is_notification` function (see `Connection.subscribe()`) says it is a
notification. A value that comes with an error always ends the read, since
notifications can't fail.

CoreBluetooth has no pairing call. The OS pairs on demand, the first time an
encrypted characteristic is read or written, so `connect(pair=True)` changes
nothing and `pair()` and `unpair()` aren't supported.

CoreBluetooth always scans actively, so a passive scan raises `BluetoothError`
rather than quietly sending the scan requests it asked not to send.
"""

from __future__ import annotations

import asyncio
import ctypes
import itertools
import logging
from collections.abc import Callable, Sequence
from uuid import UUID

from rubicon.objc import (
    NSObject,
    ObjCClass,
    ObjCInstance,
    ns_from_py,
    objc_const,
    objc_method,
    objc_property,
    py_from_ns,
)
from rubicon.objc.runtime import load_library, objc_id

from ..errors import (
    AdapterUnavailable,
    AttErrorCode,
    BluetoothError,
    BondLost,
    ConnectionFailed,
    DeviceNotFound,
    GattError,
    NotConnected,
    PermissionDenied,
)
from ..model import Advertisement, Characteristic, Descriptor, Properties, Service
from ..uuids import CCCD, describe_uuid, normalize_uuid
from .base import Backend, BackendConnection, ConnectionEvents, UnknownDevice

log = logging.getLogger("caerulea.corebluetooth")

_corebluetooth = load_library("CoreBluetooth")
_libsystem = ctypes.CDLL(None)
_dispatch_queue_create = _libsystem.dispatch_queue_create
_dispatch_queue_create.restype = ctypes.c_void_p
_dispatch_queue_create.argtypes = [ctypes.c_char_p, ctypes.c_void_p]

CBCentralManager = ObjCClass("CBCentralManager")
NSUUID = ObjCClass("NSUUID")

ADV_LOCAL_NAME = objc_const(_corebluetooth, "CBAdvertisementDataLocalNameKey")
ADV_MANUFACTURER_DATA = objc_const(
    _corebluetooth, "CBAdvertisementDataManufacturerDataKey"
)
ADV_SERVICE_UUIDS = objc_const(_corebluetooth, "CBAdvertisementDataServiceUUIDsKey")
ADV_OVERFLOW_UUIDS = objc_const(
    _corebluetooth, "CBAdvertisementDataOverflowServiceUUIDsKey"
)
ADV_SERVICE_DATA = objc_const(_corebluetooth, "CBAdvertisementDataServiceDataKey")
ADV_TX_POWER = objc_const(_corebluetooth, "CBAdvertisementDataTxPowerLevelKey")
ADV_CONNECTABLE = objc_const(_corebluetooth, "CBAdvertisementDataIsConnectable")
SCAN_ALLOW_DUPLICATES = objc_const(
    _corebluetooth, "CBCentralManagerScanOptionAllowDuplicatesKey"
)

# CBManagerState
UNKNOWN, RESETTING, UNSUPPORTED, UNAUTHORIZED, POWERED_OFF, POWERED_ON = range(6)
# CBCharacteristicWriteType
WITH_RESPONSE, WITHOUT_RESPONSE = 0, 1
# CBError.peerRemovedPairingInformation
PEER_REMOVED_PAIRING_INFORMATION = 14

ErrorInfo = tuple[str, int, str]


def _error_info(error) -> ErrorInfo | None:
    if error is None:
        return None
    return str(error.domain), int(error.code), str(error.localizedDescription)


def _bond_lost(info: ErrorInfo | None) -> bool:
    """Whether CoreBluetooth says the peripheral has forgotten its pairing."""
    return info is not None and info[:2] == (
        "CBErrorDomain",
        PEER_REMOVED_PAIRING_INFORMATION,
    )


def _gatt_error(info: ErrorInfo, what: str) -> BluetoothError:
    domain, code, message = info
    if _bond_lost(info):
        return BondLost(f"{what}: {message}")
    if domain == "CBATTErrorDomain":
        return GattError(f"{what}: {message}", AttErrorCode(code))
    return BluetoothError(f"{what}: {message} ({domain} {code})")


def _key(obj) -> int:
    return obj.ptr.value


def _uuid(cbuuid) -> UUID:
    return normalize_uuid(str(cbuuid.UUIDString))


def _identifier(peripheral) -> str:
    return str(peripheral.identifier.UUIDString)


def _cbuuids(uuids: Sequence[UUID]):
    """An NSArray of CBUUIDs."""
    CBUUID = ObjCClass("CBUUID")
    return ns_from_py([CBUUID.UUIDWithString(str(u)) for u in uuids])


def _advertisement(peripheral, data, rssi) -> Advertisement:
    def get(key):
        return data.objectForKey(key)

    name = get(ADV_LOCAL_NAME)
    if name is None:
        name = peripheral.name
    manufacturer = {}
    if (raw := get(ADV_MANUFACTURER_DATA)) is not None:
        raw = py_from_ns(raw)
        if len(raw) >= 2:
            manufacturer[int.from_bytes(raw[:2], "little")] = raw[2:]
    uuids: list[UUID] = []
    for key in (ADV_SERVICE_UUIDS, ADV_OVERFLOW_UUIDS):
        if (array := get(key)) is not None:
            uuids.extend(_uuid(u) for u in array)
    service_data = {}
    if (sd := get(ADV_SERVICE_DATA)) is not None:
        service_data = {_uuid(k): py_from_ns(v) for k, v in sd.items()}
    tx_power = get(ADV_TX_POWER)
    connectable = get(ADV_CONNECTABLE)
    rssi_value = int(rssi.intValue) if rssi is not None else None
    return Advertisement(
        identifier=_identifier(peripheral),
        name=str(name) if name is not None else None,
        rssi=None if rssi_value == 127 else rssi_value,  # 127 means "not available".
        service_uuids=tuple(dict.fromkeys(uuids)),
        manufacturer_data=manufacturer,
        service_data=service_data,
        tx_power=int(tx_power.intValue) if tx_power is not None else None,
        connectable=bool(connectable.boolValue) if connectable is not None else None,
        native=(peripheral, data),
    )


def _descriptor_bytes(descriptor) -> bytes:
    """CoreBluetooth hands descriptor values over as NSData, NSString or NSNumber."""
    value = descriptor.value
    if value is None:
        return b""
    value = py_from_ns(value)
    if isinstance(value, bytes):
        return value
    if isinstance(value, str):
        return value.encode()
    if isinstance(value, bool):
        return bytes([value])
    if isinstance(value, int):
        return value.to_bytes(2, "little")  # CCCD and extended properties are uint16.
    return str(value).encode()


class CaeruleaCentralDelegate(NSObject):
    backend = objc_property(object)

    @objc_method
    def centralManagerDidUpdateState_(self, central) -> None:
        if (backend := self.backend) is not None:
            backend.post(backend._state_changed, int(central.state))

    @objc_method
    def centralManager_didDiscoverPeripheral_advertisementData_RSSI_(
        self, central, peripheral, data, rssi
    ) -> None:
        if (backend := self.backend) is None:
            return
        try:
            adv = _advertisement(peripheral, data, rssi)
        except Exception:
            log.exception("Couldn't decode an advertisement")
            return
        backend.post(backend._discovered, adv, peripheral)

    @objc_method
    def centralManager_didConnectPeripheral_(self, central, peripheral) -> None:
        if (backend := self.backend) is not None:
            backend.post(backend._connected, _identifier(peripheral))

    @objc_method
    def centralManager_didFailToConnectPeripheral_error_(
        self, central, peripheral, error
    ) -> None:
        if (backend := self.backend) is not None:
            backend.post(
                backend._connect_failed, _identifier(peripheral), _error_info(error)
            )

    @objc_method
    def centralManager_didDisconnectPeripheral_error_(
        self, central, peripheral, error
    ) -> None:
        if (backend := self.backend) is not None:
            backend.post(
                backend._disconnected, _identifier(peripheral), _error_info(error)
            )


def _report(delegate, kind: str, obj, error, value=None) -> None:
    """Post an operation's completion to the loop. A module-level function
    because rubicon only exposes `@objc_method`s on Objective-C subclasses."""
    if (conn := delegate.connection) is not None:
        conn.backend.post(
            conn._done,
            kind,
            None if obj is None else _key(obj),
            _error_info(error),
            value,
        )


class CaeruleaPeripheralDelegate(NSObject):
    connection = objc_property(object)

    @objc_method
    def peripheral_didDiscoverServices_(self, peripheral, error) -> None:
        _report(self, "services", None, error)

    @objc_method
    def peripheral_didDiscoverCharacteristicsForService_error_(
        self, peripheral, service, error
    ) -> None:
        _report(self, "characteristics", service, error)

    @objc_method
    def peripheral_didDiscoverDescriptorsForCharacteristic_error_(
        self, peripheral, characteristic, error
    ) -> None:
        _report(self, "descriptors", characteristic, error)

    @objc_method
    def peripheral_didUpdateValueForCharacteristic_error_(
        self, peripheral, characteristic, error
    ) -> None:
        if (conn := self.connection) is not None:
            value = characteristic.value
            data = py_from_ns(value) if value is not None else b""
            conn.backend.post(
                conn._value_updated, _key(characteristic), data, _error_info(error)
            )

    @objc_method
    def peripheral_didWriteValueForCharacteristic_error_(
        self, peripheral, characteristic, error
    ) -> None:
        _report(self, "write", characteristic, error)

    @objc_method
    def peripheral_didUpdateNotificationStateForCharacteristic_error_(
        self, peripheral, characteristic, error
    ) -> None:
        _report(self, "notify", characteristic, error)

    @objc_method
    def peripheral_didUpdateValueForDescriptor_error_(
        self, peripheral, descriptor, error
    ) -> None:
        _report(
            self, "read_descriptor", descriptor, error, _descriptor_bytes(descriptor)
        )

    @objc_method
    def peripheral_didWriteValueForDescriptor_error_(
        self, peripheral, descriptor, error
    ) -> None:
        _report(self, "write_descriptor", descriptor, error)

    @objc_method
    def peripheralIsReadyToSendWriteWithoutResponse_(self, peripheral) -> None:
        if (conn := self.connection) is not None:
            conn.backend.post(conn._ready_to_send.set)

    @objc_method
    def peripheral_didModifyServices_(self, peripheral, invalidated) -> None:
        log.warning(
            "%s changed its services; reconnect to see them", _identifier(peripheral)
        )


class CoreBluetoothBackend(Backend):
    name = "corebluetooth"

    def __init__(self) -> None:
        super().__init__()
        self._manager = None
        self._delegate = None
        self._state = UNKNOWN
        self._state_event: asyncio.Event | None = None
        self._peripherals: dict[str, ObjCInstance] = {}
        self._connecting: dict[str, asyncio.Future] = {}
        self._connections: dict[str, _Connection] = {}

    async def open(self) -> None:
        self._state_event = asyncio.Event()
        queue = ObjCInstance(
            objc_id(_dispatch_queue_create(b"org.beeware.caerulea", None))
        )
        self._delegate = CaeruleaCentralDelegate.alloc().init()
        self._delegate.backend = self
        # Creating the manager is what makes macOS ask the user for permission.
        self._manager = CBCentralManager.alloc().initWithDelegate(
            self._delegate, queue=queue, options=None
        )
        while self._state in (UNKNOWN, RESETTING):
            self._state_event.clear()
            await self._state_event.wait()
        self._check_state()

    async def close(self) -> None:
        if self._manager is not None:
            self._manager.stopScan()
            self._manager.delegate = None
        if self._delegate is not None:
            self._delegate.backend = None
        self._manager = self._delegate = None

    def _check_state(self) -> None:
        state = self._state
        if state == POWERED_ON:
            return
        if state == UNAUTHORIZED:
            raise PermissionDenied(
                "This app isn't allowed to use Bluetooth. Allow it in System "
                "Settings → Privacy & Security → Bluetooth."
            )
        if state == POWERED_OFF:
            raise AdapterUnavailable("Bluetooth is turned off")
        if state == UNSUPPORTED:
            raise AdapterUnavailable(
                "This computer doesn't support Bluetooth Low Energy"
            )
        raise AdapterUnavailable(f"Bluetooth isn't ready (CBManagerState {state})")

    # Called on the loop by the central delegate.

    def _state_changed(self, state: int) -> None:
        log.debug("CBManagerState is now %d", state)
        self._state = state
        if self._state_event is not None:
            self._state_event.set()
        if state != POWERED_ON:
            reason = AdapterUnavailable(
                f"Bluetooth became unavailable (CBManagerState {state})"
            )
            # CoreBluetooth stops the scan without saying so, and doesn't
            # resume it, so end it here and let the caller scan again.
            self.emit_scan_error(reason)
            for waiter in self._connecting.values():
                if not waiter.done():
                    waiter.set_exception(reason)
            for conn in list(self._connections.values()):
                conn._lost(reason)
            self._connections.clear()

    def _discovered(self, adv: Advertisement, peripheral) -> None:
        self._peripherals[adv.identifier] = peripheral
        self.emit_advertisement(adv)

    def _connected(self, identifier: str) -> None:
        if (waiter := self._connecting.get(identifier)) and not waiter.done():
            waiter.set_result(None)

    def _connect_failed(self, identifier: str, info: ErrorInfo | None) -> None:
        if (waiter := self._connecting.get(identifier)) and not waiter.done():
            message = info[2] if info else "no reason given"
            error = BondLost if _bond_lost(info) else ConnectionFailed
            waiter.set_exception(error(f"Couldn't connect to {identifier}: {message}"))

    def _disconnected(self, identifier: str, info: ErrorInfo | None) -> None:
        reason = None
        if info is not None:
            error = BondLost if _bond_lost(info) else ConnectionFailed
            reason = error(f"{identifier} disconnected: {info[2]}")
        if (waiter := self._connecting.get(identifier)) and not waiter.done():
            waiter.set_exception(
                reason or ConnectionFailed(f"{identifier} disconnected")
            )
        if (conn := self._connections.pop(identifier, None)) is not None:
            conn._lost(reason)

    # Scanning and connecting.

    def check_scan(self, *, passive: bool) -> None:
        if passive:
            raise BluetoothError("CoreBluetooth can't scan passively")

    async def start_scan(
        self, service_uuids: Sequence[UUID], *, passive: bool = False
    ) -> None:
        self._check_state()
        uuids = None
        if service_uuids:
            CBUUID = ObjCClass("CBUUID")
            uuids = ns_from_py([CBUUID.UUIDWithString(str(u)) for u in service_uuids])
        # rubicon's NSString wrappers aren't hashable, so key the dict by str.
        options = ns_from_py({str(SCAN_ALLOW_DUPLICATES): True})
        self._manager.scanForPeripheralsWithServices(uuids, options=options)

    async def stop_scan(self) -> None:
        if self._manager is not None:
            self._manager.stopScan()

    async def connected_peripherals(
        self, service_uuids: Sequence[UUID]
    ) -> list[Advertisement]:
        self._check_state()
        found = []
        for peripheral in self._manager.retrieveConnectedPeripheralsWithServices(
            _cbuuids(service_uuids)
        ):
            identifier = _identifier(peripheral)
            self._peripherals[identifier] = peripheral
            name = peripheral.name
            found.append(
                Advertisement(
                    identifier=identifier, name=None if name is None else str(name)
                )
            )
        return found

    def _retrieve(self, identifier: str):
        nsuuid = NSUUID.alloc().initWithUUIDString(identifier)
        if nsuuid is None:
            raise DeviceNotFound(
                f"{identifier} isn't a peripheral identifier, which on Apple "
                "platforms is a UUID"
            )
        for peripheral in self._manager.retrievePeripheralsWithIdentifiers(
            ns_from_py([nsuuid])
        ):
            return peripheral
        raise UnknownDevice(f"This computer hasn't seen {identifier}")

    async def connect(
        self,
        identifier: str,
        events: ConnectionEvents,
        pair: bool = False,
        services: Sequence[UUID] | None = None,
    ) -> BackendConnection:
        self._check_state()
        peripheral = self._peripherals.get(identifier) or self._retrieve(identifier)
        # The delegates report the identifier in CoreBluetooth's own case.
        identifier = _identifier(peripheral)
        if identifier in self._connecting or identifier in self._connections:
            raise ConnectionFailed(f"Already connected or connecting to {identifier}")
        conn = _Connection(self, peripheral, identifier, events)
        waiter = self.loop.create_future()
        self._connecting[identifier] = waiter
        self._manager.connectPeripheral(peripheral, options=None)
        try:
            await waiter
            self._connections[identifier] = conn
            await conn.discover(services)
        except BaseException:
            self._connections.pop(identifier, None)
            conn._detach()
            self._manager.cancelPeripheralConnection(peripheral)
            raise
        finally:
            self._connecting.pop(identifier, None)
        return conn


class _Connection(BackendConnection):
    def __init__(
        self,
        backend: CoreBluetoothBackend,
        peripheral,
        identifier: str,
        events: ConnectionEvents,
    ):
        self.backend = backend
        self.peripheral = peripheral
        self.identifier = identifier
        self._events = events
        self._delegate = CaeruleaPeripheralDelegate.alloc().init()
        self._delegate.connection = self
        peripheral.delegate = self._delegate
        self._pending: tuple[str, int | None, asyncio.Future] | None = None
        self._ready_to_send = asyncio.Event()
        self._characteristics: dict[int, Characteristic] = {}
        self._closed = False
        self.services = []
        self.mtu = 23

    # Pending-operation bookkeeping. The core runs one operation at a time.

    async def _wait(self, kind: str, obj, start: Callable[[], None]):
        if self._closed:
            raise NotConnected(f"{self.identifier} is disconnected")
        future = self.backend.loop.create_future()
        self._pending = (kind, None if obj is None else _key(obj), future)
        start()
        try:
            return await future
        finally:
            if self._pending is not None and self._pending[2] is future:
                self._pending = None

    def _done(self, kind: str, key: int | None, info: ErrorInfo | None, value) -> None:
        pending = self._pending
        if pending is None or pending[0] != kind or pending[1] != key:
            log.debug("Ignoring unexpected %s callback", kind)
            return
        self._pending = None
        future = pending[2]
        if future.done():
            return
        if info is not None:
            future.set_exception(_gatt_error(info, kind.replace("_", " ").capitalize()))
        else:
            future.set_result(value)

    def _value_updated(self, key: int, data: bytes, info: ErrorInfo | None) -> None:
        # CoreBluetooth reports read results and notifications the same way;
        # see the module docstring.
        ch = self._characteristics.get(key)
        pending = self._pending
        if (
            pending is not None
            and pending[:2] == ("read", key)
            and (
                info is not None
                or ch is None
                or not self._events.is_notification(ch, data)
            )
        ):
            self._done("read", key, info, data)
        elif info is not None:
            log.warning("Notification error: %s", info[2])
        elif ch is not None:
            self._events.notification(ch, data)

    def _detach(self) -> None:
        self._closed = True
        self._delegate.connection = None
        self.peripheral.delegate = None

    def _lost(self, reason: BaseException | None) -> None:
        if self._closed:
            return
        if self._pending is not None:
            future = self._pending[2]
            self._pending = None
            if not future.done():
                future.set_exception(
                    # The operation that ran into a lost pairing says so.
                    BondLost(str(reason))
                    if isinstance(reason, BondLost)
                    else NotConnected(f"{self.identifier} disconnected")
                )
        self._detach()
        self._events.disconnected(reason)

    # Discovery.

    async def discover(self, services: Sequence[UUID] | None) -> None:
        p = self.peripheral
        wanted = None if services is None else _cbuuids(services)
        await self._wait("services", None, lambda: p.discoverServices(wanted))
        handles = itertools.count(1)
        services = []
        for s in p.services or []:
            svc = Service(_uuid(s.UUID), next(handles), bool(s.isPrimary), native=s)
            await self._wait(
                "characteristics",
                s,
                lambda s=s: p.discoverCharacteristics(None, forService=s),
            )
            for c in s.characteristics or []:
                ch = Characteristic(
                    _uuid(c.UUID),
                    next(handles),
                    Properties(int(c.properties) & 0xFF),
                    svc,
                    native=c,
                )
                await self._wait(
                    "descriptors",
                    c,
                    lambda c=c: p.discoverDescriptorsForCharacteristic(c),
                )
                ch.descriptors = [
                    Descriptor(_uuid(d.UUID), next(handles), ch, native=d)
                    for d in c.descriptors or []
                ]
                svc.characteristics.append(ch)
                self._characteristics[_key(c)] = ch
            services.append(svc)
        self.services = services
        self.mtu = int(p.maximumWriteValueLengthForType(WITHOUT_RESPONSE)) + 3

    # GATT operations.

    async def read(self, characteristic: Characteristic, cached: bool = False) -> bytes:
        c = characteristic.native
        if cached and (value := c.value) is not None:
            return py_from_ns(value)
        return await self._wait(
            "read", c, lambda: self.peripheral.readValueForCharacteristic(c)
        )

    async def write(
        self, characteristic: Characteristic, data: bytes, with_response: bool
    ) -> None:
        c = characteristic.native
        value = ns_from_py(data)
        if with_response:
            await self._wait(
                "write",
                c,
                lambda: self.peripheral.writeValue(
                    value, forCharacteristic=c, type=WITH_RESPONSE
                ),
            )
            return
        while not self.peripheral.canSendWriteWithoutResponse:
            self._ready_to_send.clear()
            await self._ready_to_send.wait()
        self.peripheral.writeValue(value, forCharacteristic=c, type=WITHOUT_RESPONSE)

    async def read_descriptor(
        self, descriptor: Descriptor, cached: bool = False
    ) -> bytes:
        d = descriptor.native
        if cached and d.value is not None:
            return _descriptor_bytes(d)
        return await self._wait(
            "read_descriptor", d, lambda: self.peripheral.readValueForDescriptor(d)
        )

    async def write_descriptor(self, descriptor: Descriptor, data: bytes) -> None:
        if descriptor.uuid == CCCD:
            raise BluetoothError(
                f"CoreBluetooth won't write {describe_uuid(CCCD)} directly; "
                "use Connection.subscribe()"
            )
        d = descriptor.native
        value = ns_from_py(data)
        await self._wait(
            "write_descriptor",
            d,
            lambda: self.peripheral.writeValue(value, forDescriptor=d),
        )

    async def set_notify(self, characteristic: Characteristic, enabled: bool) -> None:
        c = characteristic.native
        await self._wait(
            "notify",
            c,
            lambda: self.peripheral.setNotifyValue(enabled, forCharacteristic=c),
        )

    async def pair(self) -> None:
        raise NotImplementedError(
            "CoreBluetooth has no pairing call; it pairs on demand, the first time "
            "an encrypted characteristic is read or written"
        )

    async def unpair(self) -> None:
        raise NotImplementedError(
            "CoreBluetooth has no call to remove a pairing; the user can remove it "
            "in Bluetooth settings"
        )

    async def disconnect(self) -> None:
        if self.backend._manager is not None:
            self.backend._manager.cancelPeripheralConnection(self.peripheral)
