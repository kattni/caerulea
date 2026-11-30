"""The CoreBluetooth backend, run against fakes of rubicon-objc and CoreBluetooth.

The fakes run on any OS, without a Mac or a peripheral. Fake Objective-C
objects follow rubicon's calling convention: `p.writeValue(v, forDescriptor=d)`
sends `writeValue:forDescriptor:`, which the fake implements as
`writeValue_forDescriptor_`, so a wrong keyword fails here as it would on a
Mac. CoreBluetooth calls the delegates on the dispatch queue the backend
creates; here that queue is a thread that runs blocks one at a time, in order.
"""

import asyncio
import contextlib
import ctypes
import importlib
import logging
import queue
import sys
import threading
import types
import uuid

import pytest

from caerulea import (
    AdapterUnavailable,
    Advertisement,
    BluetoothError,
    BondLost,
    Central,
    ConnectionFailed,
    NotConnected,
    PermissionDenied,
    Properties,
    normalize_uuid,
)
from caerulea.uuids import CCCD

IDENTIFIER = "8F1D9C1E-5A4B-4C3D-9E2F-1A2B3C4D5E6F"
SERVICE = uuid.UUID("6e400001-b5a3-f393-e0a9-e50e24dcca9e")
RX = uuid.UUID("6e400002-b5a3-f393-e0a9-e50e24dcca9e")
TX = uuid.UUID("6e400003-b5a3-f393-e0a9-e50e24dcca9e")
BATTERY = normalize_uuid(0x180F)
LEVEL = normalize_uuid(0x2A19)
USER_DESCRIPTION = normalize_uuid(0x2901)
BASE_UUID = uuid.UUID("00000000-0000-1000-8000-00805f9b34fb")

# CBManagerState and CBCharacteristicWriteType, from Apple's headers.
UNKNOWN, RESETTING, UNSUPPORTED, UNAUTHORIZED, POWERED_OFF, POWERED_ON = range(6)
WITH_RESPONSE, WITHOUT_RESPONSE = 0, 1

QUEUES = []
MANAGERS = []
PERIPHERALS = {}  # The peripherals this computer knows, by identifier.


class DispatchQueue:
    """A serial dispatch queue: a thread that runs blocks one at a time, in
    order. An exception in a block fails the test when the queue stops."""

    def __init__(self, label):
        self.label = label
        self.errors = []
        self._blocks = queue.SimpleQueue()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        QUEUES.append(self)

    def dispatch(self, block):
        self._blocks.put(block)

    def _run(self):
        while (block := self._blocks.get()) is not None:
            try:
                block()
            except Exception as exc:  # noqa: BLE001
                self.errors.append(exc)

    def stop(self):
        self._blocks.put(None)
        self._thread.join()
        if self.errors:
            raise self.errors[0]


# Foundation and rubicon.


class ObjCObject:
    """An Objective-C object as rubicon presents it. `obj.name(a, kw=b)` sends
    the selector `name:kw:`, which a fake implements as the method `name_kw_`."""

    @classmethod
    def alloc(cls):
        return cls.__new__(cls)

    @property
    def ptr(self):
        return ctypes.c_void_p(id(self))

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)

        def send(*args, **kwargs):
            selector = "_".join([name, *kwargs]) + "_"
            method = getattr(type(self), selector, None)
            if method is None:
                raise AttributeError(
                    f"{type(self).__name__} doesn't respond to "
                    f"{selector.replace('_', ':')}"
                )
            return method(self, *args, *kwargs.values())

        return send


class NSObject:
    """The base of the backend's delegates, whose methods the fakes call."""

    @classmethod
    def alloc(cls):
        return cls()

    def init(self):
        return self


class NSString:
    def __init__(self, text):
        self.text = text

    def __str__(self):
        return self.text

    # Like rubicon's NSString wrappers (see start_scan()), not hashable.
    __hash__ = None


class NSNumber:
    def __init__(self, value):
        self.value = value

    @property
    def intValue(self):
        return int(self.value)

    @property
    def boolValue(self):
        return bool(self.value)


class NSData:
    def __init__(self, data):
        self.data = bytes(data)


class NSArray(list):
    """rubicon makes an NSArray a Python sequence."""


class NSDictionary(ObjCObject):
    def __init__(self, items):
        self._items = list(items.items() if isinstance(items, dict) else items)

    def objectForKey_(self, key):
        return next((v for k, v in self._items if str(k) == str(key)), None)

    def items(self):
        return list(self._items)


class NSError:
    def __init__(self, domain, code, description):
        self.domain = NSString(domain)
        self.code = code
        self.localizedDescription = NSString(description)


class NSUUID(ObjCObject):
    def initWithUUIDString_(self, text):
        try:
            self.UUIDString = NSString(str(uuid.UUID(text)).upper())
        except ValueError:
            return None
        return self


class CBUUID(ObjCObject):
    """As in CoreBluetooth, `UUIDString` is short for a Bluetooth SIG UUID."""

    def __init__(self, value):
        self.uuid = uuid.UUID(str(value))
        short = self.uuid.int >> 96
        if self.uuid.int & ((1 << 96) - 1) == BASE_UUID.int:
            text = f"{short:04X}" if short <= 0xFFFF else f"{short:08X}"
        else:
            text = str(self.uuid).upper()
        self.UUIDString = NSString(text)

    # Class methods are plain Python: only instances get selector names.
    @classmethod
    def UUIDWithString(cls, text):
        return cls(text)


def ns_from_py(value):
    if isinstance(value, bytes):
        return NSData(value)
    if isinstance(value, str):
        return NSString(value)
    if isinstance(value, bool | int):
        return NSNumber(value)
    if isinstance(value, list):
        return NSArray(ns_from_py(v) for v in value)
    if isinstance(value, dict):
        return NSDictionary((ns_from_py(k), ns_from_py(v)) for k, v in value.items())
    return value  # Already an Objective-C object.


def py_from_ns(value):
    if isinstance(value, NSData):
        return value.data
    if isinstance(value, NSString):
        return str(value)
    if isinstance(value, NSNumber):
        return value.value
    return value


# CoreBluetooth.

STALE = NSData(b"stale")


class Delegating(ObjCObject):
    """An object that reports to its `delegate` on the manager's queue."""

    def _tell(self, method, *args, setting=None):
        """On the queue, make `setting` (object, attribute, value) as
        CoreBluetooth updates its objects, then call the delegate's method."""

        def block():
            if setting is not None:
                setattr(*setting)
            if (delegate := self.delegate) is not None:
                getattr(delegate, method)(self, *args)

        self.queue.dispatch(block)

    def _hand_over(self, method, attribute, value):
        """Deliver a new value. The next update replaces it, so the delegate
        must copy it before returning; here it's replaced straight away."""
        self._tell(method, attribute, None, setting=(attribute, "value", value))
        self.queue.dispatch(lambda: setattr(attribute, "value", STALE))


class CBCentralManager(Delegating):
    """Once created, reports each of `states` in turn."""

    states = (POWERED_ON,)

    def initWithDelegate_queue_options_(self, delegate, queue, options):
        self.delegate = delegate
        self.queue = queue
        self.state = UNKNOWN
        self.scanning = False
        MANAGERS.append(self)
        for state in self.states:
            self._tell("centralManagerDidUpdateState_", setting=(self, "state", state))
        return self

    def scanForPeripheralsWithServices_options_(self, services, options):
        self.scanning = True
        self.scan_services = None if services is None else [u.uuid for u in services]
        duplicates = options.objectForKey_(
            "CBCentralManagerScanOptionAllowDuplicatesKey"
        )
        self.allow_duplicates = duplicates is not None and duplicates.boolValue

    def stopScan(self):
        self.scanning = False

    def retrievePeripheralsWithIdentifiers_(self, identifiers):
        known = (PERIPHERALS.get(str(i.UUIDString)) for i in identifiers)
        return NSArray(p for p in known if p is not None)

    def connectPeripheral_options_(self, peripheral, options):
        peripheral.manager = self
        self._tell(
            "centralManager_didConnectPeripheral_",
            peripheral,
            setting=(peripheral, "connected", True),
        )

    def cancelPeripheralConnection_(self, peripheral):
        self.drop(peripheral, None)

    # What happens on the radio.

    def discover(self, peripheral, rssi, data):
        self._tell(
            "centralManager_didDiscoverPeripheral_advertisementData_RSSI_",
            peripheral,
            data,
            NSNumber(rssi),
        )

    def drop(self, peripheral, error):
        """The connection ends. `error` says why, unless the app cancelled it."""
        self._tell(
            "centralManager_didDisconnectPeripheral_error_",
            peripheral,
            error,
            setting=(peripheral, "connected", False),
        )

    def power_off(self):
        """The user turns Bluetooth off. The scan stops, and the delegate only
        hears that the state changed."""
        self.scanning = False
        self._tell(
            "centralManagerDidUpdateState_", setting=(self, "state", POWERED_OFF)
        )


class CBService(ObjCObject):
    def __init__(self, uuid, characteristics, primary=True):
        self.UUID = CBUUID(uuid)
        self.isPrimary = primary
        self._characteristics = characteristics
        self.characteristics = None  # Until discovered.


class CBCharacteristic(ObjCObject):
    def __init__(self, uuid, properties, value=b"", descriptors=()):
        self.UUID = CBUUID(uuid)
        self.properties = int(properties)
        self.remote_value = value  # The value on the peripheral.
        # The values the delegate hears after a read request, if not the one
        # above: a notification may arrive first, or the reply never come.
        self.on_read = None
        self.value = None
        self.isNotifying = False
        self._descriptors = list(descriptors)
        self.descriptors = None  # Until discovered.
        self.writes = []


class CBDescriptor(ObjCObject):
    """`value` is an NSData, NSString or NSNumber, as CoreBluetooth gives it."""

    def __init__(self, uuid, value):
        self.UUID = CBUUID(uuid)
        self.remote_value = value
        self.value = None
        self.writes = []


class CBPeripheral(Delegating):
    def __init__(self, identifier, name, services):
        self.identifier = NSUUID.alloc().initWithUUIDString(identifier)
        self.name = NSString(name)
        self._services = services
        self.services = None  # Until discovered.
        self.delegate = None
        self.manager = None
        self.connected = False
        self.canSendWriteWithoutResponse = True
        PERIPHERALS[identifier] = self

    @property
    def queue(self):
        return self.manager.queue

    def find(self, uuid):
        """The fake characteristic or descriptor with this UUID."""
        for service in self._services:
            for c in service._characteristics:
                if c.UUID.uuid == uuid:
                    return c
                for d in c._descriptors:
                    if d.UUID.uuid == uuid:
                        return d
        raise KeyError(uuid)

    def discoverServices_(self, uuids):
        self._tell(
            "peripheral_didDiscoverServices_",
            None,
            setting=(self, "services", NSArray(self._services)),
        )

    def discoverCharacteristics_forService_(self, uuids, service):
        self._tell(
            "peripheral_didDiscoverCharacteristicsForService_error_",
            service,
            None,
            setting=(service, "characteristics", NSArray(service._characteristics)),
        )

    def discoverDescriptorsForCharacteristic_(self, characteristic):
        self._tell(
            "peripheral_didDiscoverDescriptorsForCharacteristic_error_",
            characteristic,
            None,
            setting=(
                characteristic,
                "descriptors",
                NSArray(characteristic._descriptors),
            ),
        )

    def maximumWriteValueLengthForType_(self, write_type):
        return 182 if write_type == WITHOUT_RESPONSE else 512

    def readValueForCharacteristic_(self, characteristic):
        replies = characteristic.on_read
        if replies is None:
            replies = [characteristic.remote_value]
        # A read's reply comes the way a notification does.
        for value in replies:
            self.notify(characteristic, value)

    def writeValue_forCharacteristic_type_(self, value, characteristic, write_type):
        if write_type == WITH_RESPONSE:
            characteristic.writes.append((value.data, write_type))
            self._tell(
                "peripheral_didWriteValueForCharacteristic_error_", characteristic, None
            )
        elif self.canSendWriteWithoutResponse:  # If not, CoreBluetooth drops it.
            characteristic.writes.append((value.data, write_type))

    def readValueForDescriptor_(self, descriptor):
        self._hand_over(
            "peripheral_didUpdateValueForDescriptor_error_",
            descriptor,
            descriptor.remote_value,
        )

    def writeValue_forDescriptor_(self, value, descriptor):
        descriptor.writes.append(value.data)
        self._tell("peripheral_didWriteValueForDescriptor_error_", descriptor, None)

    def setNotifyValue_forCharacteristic_(self, enabled, characteristic):
        self._tell(
            "peripheral_didUpdateNotificationStateForCharacteristic_error_",
            characteristic,
            None,
            setting=(characteristic, "isNotifying", enabled),
        )

    # What the peripheral does by itself.

    def notify(self, characteristic, data):
        self._hand_over(
            "peripheral_didUpdateValueForCharacteristic_error_",
            characteristic,
            NSData(data),
        )

    def ready_to_send(self):
        self._tell(
            "peripheralIsReadyToSendWriteWithoutResponse_",
            setting=(self, "canSendWriteWithoutResponse", True),
        )


@pytest.fixture
def corebluetooth(monkeypatch, caplog):
    """Import the backend against fake rubicon and CoreBluetooth modules."""
    QUEUES.clear()
    MANAGERS.clear()
    PERIPHERALS.clear()
    classes = {"CBCentralManager": CBCentralManager, "CBUUID": CBUUID, "NSUUID": NSUUID}
    modules = {
        "rubicon": {},
        "rubicon.objc": {
            "NSObject": NSObject,
            "ObjCClass": classes.__getitem__,
            "ObjCInstance": lambda ptr: ptr,
            "ns_from_py": ns_from_py,
            # Each constant's value is its name.
            "objc_const": lambda library, name: NSString(name),
            "objc_method": lambda method: method,
            "objc_property": lambda *args, **kwargs: None,
            "py_from_ns": py_from_ns,
        },
        "rubicon.objc.runtime": {
            "load_library": lambda name: name,
            "objc_id": lambda ptr: ptr,
        },
    }
    for name, attributes in modules.items():
        module = types.ModuleType(name)
        module.__dict__.update(attributes)
        monkeypatch.setitem(sys.modules, name, module)
    # The backend finds dispatch_queue_create in libSystem when it's imported.
    libsystem = types.SimpleNamespace(
        dispatch_queue_create=lambda label, attributes: DispatchQueue(label)
    )
    sys.modules.pop("caerulea.backends.corebluetooth", None)
    with monkeypatch.context() as patch:
        patch.setattr(ctypes, "CDLL", lambda name: libsystem)
        backend = importlib.import_module("caerulea.backends.corebluetooth")
    yield backend
    sys.modules.pop("caerulea.backends.corebluetooth", None)
    for dispatch_queue in QUEUES:
        dispatch_queue.stop()
    errors = [
        r.getMessage()
        for r in caplog.get_records("call")
        if r.name.startswith("caerulea") and r.levelno >= logging.ERROR
    ]
    assert not errors


def make_wand():
    """The Nordic UART service, and a secondary battery service."""
    return CBPeripheral(
        IDENTIFIER,
        "Wand",
        [
            CBService(
                SERVICE,
                [
                    CBCharacteristic(
                        RX, Properties.WRITE | Properties.WRITE_WITHOUT_RESPONSE
                    ),
                    CBCharacteristic(
                        TX,
                        Properties.READ | Properties.NOTIFY,
                        descriptors=[CBDescriptor(CCCD, NSNumber(0))],
                    ),
                ],
            ),
            CBService(
                BATTERY,
                [
                    CBCharacteristic(
                        LEVEL,
                        Properties.READ,
                        b"\x64",
                        [CBDescriptor(USER_DESCRIPTION, NSString("Battery"))],
                    )
                ],
                primary=False,
            ),
        ],
    )


@pytest.mark.parametrize(
    "state, error",
    [
        (POWERED_ON, None),
        (POWERED_OFF, AdapterUnavailable),
        (UNAUTHORIZED, PermissionDenied),
        (UNSUPPORTED, AdapterUnavailable),
    ],
)
async def test_open_waits_for_a_settled_state(corebluetooth, monkeypatch, state, error):
    # The manager starts out Unknown, and can pass through Resetting.
    monkeypatch.setattr(CBCentralManager, "states", (RESETTING, state))
    with pytest.raises(error) if error else contextlib.nullcontext():
        async with Central(corebluetooth.CoreBluetoothBackend()):
            pass


async def test_scan(corebluetooth):
    wand = make_wand()
    async with Central(corebluetooth.CoreBluetoothBackend()) as central:
        async with central.scan(service_uuids=[SERVICE], timeout=1) as scanner:
            [manager] = MANAGERS
            assert manager.scan_services == [SERVICE] and manager.allow_duplicates
            data = {
                "CBAdvertisementDataLocalNameKey": NSString("TW_WANDBLUE"),
                "CBAdvertisementDataManufacturerDataKey": NSData(b"\x59\x00\x01\x02"),
                "CBAdvertisementDataServiceUUIDsKey": NSArray([CBUUID(SERVICE)]),
                "CBAdvertisementDataOverflowServiceUUIDsKey": NSArray(
                    [CBUUID(BATTERY)]
                ),
                "CBAdvertisementDataServiceDataKey": NSDictionary(
                    {CBUUID(BATTERY): NSData(b"\x64")}
                ),
                "CBAdvertisementDataTxPowerLevelKey": NSNumber(4),
                "CBAdvertisementDataIsConnectable": NSNumber(True),
            }
            manager.discover(wand, -60, NSDictionary(data))
            # An RSSI of 127 means there isn't one.
            services = {
                "CBAdvertisementDataServiceUUIDsKey": NSArray([CBUUID(SERVICE)])
            }
            manager.discover(wand, 127, NSDictionary(services))
            first, second = await anext(scanner), await anext(scanner)
        assert not manager.scanning
    assert first == Advertisement(
        identifier=IDENTIFIER,
        name="TW_WANDBLUE",
        rssi=-60,
        service_uuids=(SERVICE, BATTERY),
        manufacturer_data={0x0059: b"\x01\x02"},
        service_data={BATTERY: b"\x64"},
        tx_power=4,
        connectable=True,
    )
    # Without a local name, the peripheral's GAP name is used.
    assert second == Advertisement(
        identifier=IDENTIFIER, name="Wand", service_uuids=(SERVICE,)
    )


async def test_scan_fails_when_bluetooth_turns_off(corebluetooth):
    async with (
        Central(corebluetooth.CoreBluetoothBackend()) as central,
        central.scan() as scanner,
    ):
        MANAGERS[0].power_off()
        with pytest.raises(AdapterUnavailable):
            await asyncio.wait_for(anext(scanner), 1)


async def test_connect_discovers_gatt_table(corebluetooth):
    make_wand()
    async with Central(corebluetooth.CoreBluetoothBackend()) as central:
        # Not scanned for, so the backend retrieves it as a known peripheral.
        conn = await central.connect(IDENTIFIER)
        assert [(s.uuid, s.handle, s.primary) for s in conn.services] == [
            (SERVICE, 1, True),
            (BATTERY, 5, False),
        ]
        assert [
            (
                c.uuid,
                c.handle,
                c.properties,
                [(d.uuid, d.handle) for d in c.descriptors],
            )
            for s in conn.services
            for c in s.characteristics
        ] == [
            (RX, 2, Properties.WRITE | Properties.WRITE_WITHOUT_RESPONSE, []),
            (TX, 3, Properties.READ | Properties.NOTIFY, [(CCCD, 4)]),
            (LEVEL, 6, Properties.READ, [(USER_DESCRIPTION, 7)]),
        ]
        assert conn.mtu == 185


async def test_read_write_and_descriptors(corebluetooth):
    wand = make_wand()
    rx, description = wand.find(RX), wand.find(USER_DESCRIPTION)
    async with Central(corebluetooth.CoreBluetoothBackend()) as central:
        conn = await central.connect(IDENTIFIER)
        assert await conn.read(LEVEL) == b"\x64"
        await conn.write(RX, b"\x01")
        # A write without response waits until CoreBluetooth has room for it.
        wand.canSendWriteWithoutResponse = False
        write = asyncio.ensure_future(conn.write(RX, b"\x02", response=False))
        done, _ = await asyncio.wait({write}, timeout=0.05)
        assert not done
        wand.ready_to_send()
        await write
        assert rx.writes == [(b"\x01", WITH_RESPONSE), (b"\x02", WITHOUT_RESPONSE)]

        # Descriptor values arrive as NSString, NSNumber or NSData.
        user_description = conn.characteristic(LEVEL).descriptor(USER_DESCRIPTION)
        cccd = conn.characteristic(TX).descriptor(CCCD)
        assert await conn.read_descriptor(user_description) == b"Battery"
        assert await conn.read_descriptor(cccd) == b"\x00\x00"
        await conn.write_descriptor(user_description, b"Cell")
        assert description.writes == [b"Cell"]
        # CoreBluetooth writes the CCCD itself, when subscribing.
        with pytest.raises(BluetoothError, match="subscribe"):
            await conn.write_descriptor(cccd, b"\x01\x00")


async def test_subscribe(corebluetooth):
    wand = make_wand()
    tx = wand.find(TX)
    async with Central(corebluetooth.CoreBluetoothBackend()) as central:
        conn = await central.connect(IDENTIFIER)
        async with conn.subscribe(TX) as readings:
            assert tx.isNotifying
            wand.notify(tx, b"one")
            wand.notify(tx, b"two")
            assert await readings.get(timeout=1) == b"one"
            assert await readings.get(timeout=1) == b"two"
        assert not tx.isNotifying


async def test_notification_during_read(corebluetooth):
    wand = make_wand()
    tx = wand.find(TX)
    async with Central(corebluetooth.CoreBluetoothBackend()) as central:
        conn = await central.connect(IDENTIFIER)
        # Notifications are one byte here, and read results longer.
        async with conn.subscribe(
            TX, is_notification=lambda data: len(data) == 1
        ) as updates:
            # CoreBluetooth reports both the same way, so without
            # is_notification the notification would be the read's result.
            tx.on_read = [b"\x01", b"98.6*F\r\n"]
            assert await conn.read(TX) == b"98.6*F\r\n"
            assert await updates.get(timeout=1) == b"\x01"


async def test_disconnect(corebluetooth):
    wand = make_wand()
    async with Central(corebluetooth.CoreBluetoothBackend()) as central:
        conn = await central.connect(IDENTIFIER)
        await conn.disconnect()
        assert not conn.is_connected and conn.disconnect_error is None
        assert not wand.connected and wand.delegate is None


async def test_peripheral_disconnects(corebluetooth):
    wand = make_wand()
    async with Central(corebluetooth.CoreBluetoothBackend()) as central:
        conn = await central.connect(IDENTIFIER)
        async with conn.subscribe(TX) as readings:
            MANAGERS[0].drop(
                wand,
                NSError(
                    "CBErrorDomain", 6, "The connection has timed out unexpectedly."
                ),
            )
            assert [data async for data in readings] == []
        assert isinstance(conn.disconnect_error, ConnectionFailed)
        assert "timed out" in str(conn.disconnect_error)
        with pytest.raises(NotConnected):
            await conn.read(LEVEL)


async def test_peripheral_forgot_pairing(corebluetooth):
    wand = make_wand()
    async with Central(corebluetooth.CoreBluetoothBackend()) as central:
        conn = await central.connect(IDENTIFIER)
        MANAGERS[0].drop(
            wand, NSError("CBErrorDomain", 14, "Peer removed pairing information.")
        )
        await asyncio.wait_for(conn.wait_disconnected(), 1)
        assert isinstance(conn.disconnect_error, BondLost)
