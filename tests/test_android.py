"""The Android backend, run against fakes of Chaquopy's `java` module and the
Android classes the backend uses.

The fakes run on any OS, without a phone or a peripheral. They call the
static proxies in `android_proxies.py` by their Java method names, from
threads standing in for Android's Binder threads and its main thread, each
running callbacks one at a time, in order.
"""

import asyncio
import importlib
import logging
import queue
import re
import sys
import threading
import types
import uuid

import pytest

import caerulea.backends
from caerulea import (
    AdapterUnavailable,
    Advertisement,
    BondLost,
    Central,
    ConnectionFailed,
    NotConnected,
    PairingFailed,
    PermissionDenied,
    Properties,
    normalize_uuid,
)
from caerulea.uuids import CCCD

ADDRESS = "AA:BB:CC:DD:EE:FF"
SERVICE = uuid.UUID("6e400001-b5a3-f393-e0a9-e50e24dcca9e")
RX = uuid.UUID("6e400002-b5a3-f393-e0a9-e50e24dcca9e")
TX = uuid.UUID("6e400003-b5a3-f393-e0a9-e50e24dcca9e")
BATTERY = normalize_uuid(0x180F)
LEVEL = normalize_uuid(0x2A19)
USER_DESCRIPTION = normalize_uuid(0x2901)

# From the Android SDK.
GATT_SUCCESS = 0
STATE_DISCONNECTED, STATE_CONNECTED = 0, 2
BOND_NONE, BOND_BONDING, BOND_BONDED = 10, 11, 12
STATE_OFF, STATE_TURNING_OFF = 10, 13  # BluetoothAdapter's.
RECEIVER_EXPORTED, RECEIVER_NOT_EXPORTED = 2, 4
WRITE_TYPE_NO_RESPONSE, WRITE_TYPE_DEFAULT = 1, 2
PERMISSION_GRANTED, PERMISSION_DENIED = 0, -1
SCAN_MODE_LOW_POWER, SCAN_MODE_LOW_LATENCY = 0, 2
PHY_LE_ALL_SUPPORTED = 255
GATT_PROFILE = 7  # BluetoothProfile.GATT
NO_TX_POWER = -(2**31)  # ScanRecord's Integer.MIN_VALUE.
SCAN = "android.permission.BLUETOOTH_SCAN"
CONNECT = "android.permission.BLUETOOTH_CONNECT"
FINE_LOCATION = "android.permission.ACCESS_FINE_LOCATION"

DEVICES = {}
#: The API level, application context, Bluetooth adapter, and the threads
#: standing in for Binder threads and the main thread.
PHONE = types.SimpleNamespace()
ns = types.SimpleNamespace


class CallbackThread:
    """A thread that runs callbacks one at a time, in order. An exception in
    a callback fails the test when the thread stops."""

    def __init__(self):
        self.errors = []
        self._callbacks = queue.SimpleQueue()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def dispatch(self, callback):
        self._callbacks.put(callback)

    def _run(self):
        while (callback := self._callbacks.get()) is not None:
            try:
                callback()
            except Exception as exc:  # noqa: BLE001
                self.errors.append(exc)

    def stop(self):
        self._callbacks.put(None)
        self._thread.join()
        if self.errors:
            raise self.errors[0]


# java.util and android.os. A Java byte[] is a bytearray.


class JavaList:
    """java.util.List and ArrayList, with the methods the backend calls."""

    def __init__(self, items=()):
        self._items = list(items)

    def add(self, item):
        self._items.append(item)
        return True

    def size(self):
        return len(self._items)

    def get(self, index):
        return self._items[index]

    def toArray(self):
        return list(self._items)


class JavaMap:
    def __init__(self, items):
        self._items = dict(items)

    def keySet(self):
        return JavaList(self._items)

    def get(self, key):
        return self._items.get(key)


class SparseArray:
    def __init__(self, items):
        self._items = sorted(items.items())

    def size(self):
        return len(self._items)

    def keyAt(self, index):
        return self._items[index][0]

    def valueAt(self, index):
        return bytearray(self._items[index][1])


class JavaUUID:
    """java.util.UUID, which compares by value."""

    def __init__(self, value):
        self.value = uuid.UUID(str(value))

    @staticmethod
    def fromString(text):
        return JavaUUID(text)

    def toString(self):
        return str(self.value)

    def __eq__(self, other):
        return isinstance(other, JavaUUID) and other.value == self.value

    def __hash__(self):
        return hash(self.value)


class ParcelUuid:
    def __init__(self, value):
        self.uuid = JavaUUID(value)

    @staticmethod
    def fromString(text):
        return ParcelUuid(text)

    def getUuid(self):
        return self.uuid


# android.content.


class Context:
    """android.content.Context, and the application context."""

    BLUETOOTH_SERVICE = "bluetooth"
    RECEIVER_EXPORTED = RECEIVER_EXPORTED
    RECEIVER_NOT_EXPORTED = RECEIVER_NOT_EXPORTED

    def __init__(self, adapter, granted):
        self.adapter = adapter
        self.granted = set(granted)
        self.receivers = {}  # Each one's action, and whether it's exported.

    def registerReceiver(self, receiver, intent_filter, flags=0):
        # Apps targeting Android 14 must say whether a receiver is exported.
        if PHONE.sdk >= 34 and not flags & (RECEIVER_EXPORTED | RECEIVER_NOT_EXPORTED):
            raise RuntimeError("SecurityException: say whether it's exported")
        exported = not flags & RECEIVER_NOT_EXPORTED
        self.receivers[receiver] = (intent_filter.action, exported)

    def unregisterReceiver(self, receiver):
        del self.receivers[receiver]

    def broadcast(self, intent):
        """Another app broadcasts `intent`. Exported receivers registered for
        it hear it on the main thread, unless unregistered by then."""
        for receiver, (action, exported) in list(self.receivers.items()):
            if action == intent.getAction() and exported:
                PHONE.main.dispatch(lambda r=receiver: self._receive(r, intent))

    def _receive(self, receiver, intent):
        if receiver in self.receivers:
            receiver.onReceive(self, intent)

    def getSystemService(self, name):
        if name == Context.BLUETOOTH_SERVICE:
            return ns(getAdapter=lambda: self.adapter)  # A BluetoothManager.
        return None

    def checkSelfPermission(self, permission):
        return PERMISSION_GRANTED if permission in self.granted else PERMISSION_DENIED


class IntentFilter:
    def __init__(self, action):
        self.action = action


class Intent:
    def __init__(self, action, extras):
        self.action = action
        self.extras = extras

    def getAction(self):
        return self.action

    def getParcelableExtra(self, name):
        return self.extras.get(name)

    def getIntExtra(self, name, default):
        return self.extras.get(name, default)


# android.bluetooth.le.


class ScanFilter:
    class Builder:
        def setServiceUuid(self, parcel_uuid):
            self.service_uuid = uuid.UUID(parcel_uuid.getUuid().toString())
            return self

        def build(self):
            return ns(service_uuid=self.service_uuid)


class ScanSettings:
    SCAN_MODE_LOW_LATENCY = SCAN_MODE_LOW_LATENCY
    PHY_LE_ALL_SUPPORTED = PHY_LE_ALL_SUPPORTED

    class Builder:
        def __init__(self):
            self.settings = ns(
                scan_mode=SCAN_MODE_LOW_POWER, legacy=True, phy=PHY_LE_ALL_SUPPORTED
            )

        def setScanMode(self, mode):
            self.settings.scan_mode = mode
            return self

        def setLegacy(self, legacy):
            self.settings.legacy = legacy
            return self

        def setPhy(self, phy):
            self.settings.phy = phy
            return self

        def build(self):
            return self.settings


class BluetoothLeScanner:
    def __init__(self):
        self.callback = self.filters = self.settings = None

    def startScan(self, filters, settings, callback):
        if filters is not None:
            self.filters = [f.service_uuid for f in filters.toArray()]
        self.settings = settings
        self.callback = callback

    def stopScan(self, callback):
        if callback is self.callback:
            self.callback = None

    def report(self, result):
        callback = self.callback  # CALLBACK_TYPE_ALL_MATCHES is 1.
        PHONE.binder.dispatch(lambda: callback.onScanResult(1, result))


def scan_result(
    rssi, *, name=None, services=(), manufacturer=None, service_data=None, tx_power=None
):
    """A ScanResult from the wand, with a ScanRecord of these fields."""
    record = ns(
        getDeviceName=lambda: name,
        getServiceUuids=lambda: (
            JavaList(map(ParcelUuid, services)) if services else None
        ),
        getManufacturerSpecificData=lambda: SparseArray(manufacturer or {}),
        getServiceData=lambda: JavaMap(
            {ParcelUuid(u): bytearray(d) for u, d in (service_data or {}).items()}
        ),
        getTxPowerLevel=lambda: NO_TX_POWER if tx_power is None else tx_power,
    )
    return ns(
        getDevice=lambda: ns(getAddress=lambda: ADDRESS),
        getScanRecord=lambda: record,
        getRssi=lambda: rssi,
        isConnectable=lambda: True,
    )


# android.bluetooth.


class BluetoothAdapter:
    ACTION_STATE_CHANGED = "android.bluetooth.adapter.action.STATE_CHANGED"
    EXTRA_STATE = "android.bluetooth.adapter.extra.STATE"

    def __init__(self):
        self.scanner = BluetoothLeScanner()
        self.enabled = True

    @staticmethod
    def checkBluetoothAddress(address):
        return re.fullmatch(r"[0-9A-F]{2}(:[0-9A-F]{2}){5}", address) is not None

    def isEnabled(self):
        return self.enabled

    def turn_off(self):
        """The user turns Bluetooth off. Scans stop without a word to their
        callbacks, and Bluetooth broadcasts each new state."""
        self.enabled = False
        self.scanner.callback = None
        for state in (STATE_TURNING_OFF, STATE_OFF):
            extras = {self.EXTRA_STATE: state}
            PHONE.context.broadcast(Intent(self.ACTION_STATE_CHANGED, extras))

    def isLeExtendedAdvertisingSupported(self):
        return True

    def getBluetoothLeScanner(self):
        return self.scanner

    def getRemoteDevice(self, address):
        return DEVICES[address]


class BluetoothGattService:
    SERVICE_TYPE_PRIMARY, SERVICE_TYPE_SECONDARY = 0, 1

    def __init__(self, uuid, instance_id, characteristics, primary=True):
        self.uuid = uuid
        self.instance_id = instance_id
        self.characteristics = characteristics
        self.type = 0 if primary else 1

    def getUuid(self):
        return JavaUUID(self.uuid)

    def getInstanceId(self):
        return self.instance_id

    def getType(self):
        return self.type

    def getCharacteristics(self):
        return JavaList(self.characteristics)


class BluetoothGattCharacteristic:
    def __init__(self, uuid, instance_id, properties, value=b"", descriptors=()):
        self.uuid = uuid
        self.instance_id = instance_id
        self.properties = int(properties)
        self.remote_value = value  # The value on the peripheral.
        self.value = None  # What getValue() returns.
        self.write_type = WRITE_TYPE_DEFAULT
        self.descriptors = list(descriptors)
        for descriptor in self.descriptors:
            descriptor.characteristic = self
        self.notifying = False
        self.writes = []

    def getUuid(self):
        return JavaUUID(self.uuid)

    def getInstanceId(self):
        return self.instance_id

    def getProperties(self):
        return self.properties

    def getDescriptors(self):
        return JavaList(self.descriptors)

    def getDescriptor(self, java_uuid):
        return next((d for d in self.descriptors if d.getUuid() == java_uuid), None)

    def getValue(self):
        return self.value

    def setValue(self, value):
        self.value = bytearray(value)
        return True

    def setWriteType(self, write_type):
        self.write_type = write_type


class BluetoothGattDescriptor:
    def __init__(self, uuid, value=b""):
        self.uuid = uuid
        self.remote_value = value
        self.value = None
        self.characteristic = None
        self.writes = []

    def getUuid(self):
        return JavaUUID(self.uuid)

    def getCharacteristic(self):
        return self.characteristic

    def getValue(self):
        return self.value

    def setValue(self, value):
        self.value = bytearray(value)
        return True


class BluetoothDevice:
    """A peripheral in range. Connection attempts get `connect_statuses` in
    turn, then succeed. Asked to pair, the user accepts if `accepts_pairing`."""

    TRANSPORT_LE = 2
    ACTION_BOND_STATE_CHANGED = "android.bluetooth.device.action.BOND_STATE_CHANGED"
    EXTRA_DEVICE = "android.bluetooth.device.extra.DEVICE"
    EXTRA_BOND_STATE = "android.bluetooth.device.extra.BOND_STATE"
    EXTRA_PREVIOUS_BOND_STATE = "android.bluetooth.device.extra.PREVIOUS_BOND_STATE"

    def __init__(self, address, services, mtu=247):
        self.address = address
        self.services = services
        self.mtu = mtu
        self.connect_statuses = []
        self.gatts = []
        self.bond_state = BOND_NONE
        self.bond_requests = 0
        self.accepts_pairing = True
        DEVICES[address] = self

    def getAddress(self):
        return self.address

    def getBondState(self):
        return self.bond_state

    def createBond(self):
        self.bond_requests += 1
        # Bluetooth pairs, asking the user, and broadcasts each new bond state.
        outcome = BOND_BONDED if self.accepts_pairing else BOND_NONE
        for state in (BOND_BONDING, outcome):
            PHONE.binder.dispatch(lambda state=state: self._bond_state_changed(state))
        return True

    def _bond_state_changed(self, state):
        previous, self.bond_state = self.bond_state, state
        extras = {
            self.EXTRA_DEVICE: self,
            self.EXTRA_BOND_STATE: state,
            self.EXTRA_PREVIOUS_BOND_STATE: previous,
        }
        PHONE.context.broadcast(Intent(self.ACTION_BOND_STATE_CHANGED, extras))

    def find(self, uuid):
        """The fake characteristic or descriptor with this UUID."""
        for service in self.services:
            for c in service.characteristics:
                if c.uuid == uuid:
                    return c
                for d in c.descriptors:
                    if d.uuid == uuid:
                        return d
        raise KeyError(uuid)

    def connectGatt(self, context, auto_connect, callback, transport):
        gatt = BluetoothGatt(self, callback)
        self.gatts.append(gatt)
        status = self.connect_statuses.pop(0) if self.connect_statuses else GATT_SUCCESS
        state = STATE_CONNECTED if status == GATT_SUCCESS else STATE_DISCONNECTED
        gatt._call("onConnectionStateChange", status, state)
        return gatt


class BluetoothGatt:
    """A GATT client connection. Callbacks stop once it's closed."""

    def __init__(self, device, callback):
        self.device = device
        self.callback = callback
        self.closed = False
        self.mtu_requests = []

    def _call(self, method, *args, setting=None):
        """On the Binder thread, make `setting` (object, attribute, value),
        then call the callback's method."""

        def callback():
            if self.closed:
                return
            if setting is not None:
                setattr(*setting)
            getattr(self.callback, method)(self, *args)

        PHONE.binder.dispatch(callback)

    def _hand_over(self, method, attribute, value, *args):
        """Deliver a new value. The next update replaces it, so the callback
        must copy it before returning; here it's replaced straight away."""
        self._call(method, attribute, *args, setting=(attribute, "value", value))
        PHONE.binder.dispatch(lambda: setattr(attribute, "value", bytearray(b"stale")))

    @staticmethod
    def _require_api(level):
        if PHONE.sdk < level:
            raise TypeError(f"This overload needs API level {level}")

    def discoverServices(self):
        self._call("onServicesDiscovered", GATT_SUCCESS)
        return True

    def getServices(self):
        return JavaList(self.device.services)

    def requestMtu(self, mtu):
        self.mtu_requests.append(mtu)
        self._call("onMtuChanged", min(mtu, self.device.mtu), GATT_SUCCESS)
        return True

    def readCharacteristic(self, characteristic):
        self._hand_over(
            "onCharacteristicRead",
            characteristic,
            bytearray(characteristic.remote_value),
            GATT_SUCCESS,
        )
        return True

    def writeCharacteristic(self, characteristic, *args):
        if args:
            self._require_api(33)
            value, write_type = args
        else:
            value, write_type = characteristic.value, characteristic.write_type
        characteristic.writes.append((bytes(value), write_type))
        self._call("onCharacteristicWrite", characteristic, GATT_SUCCESS)
        return 0 if args else True  # BluetoothStatusCodes.SUCCESS, from API 33.

    def readDescriptor(self, descriptor):
        self._hand_over(
            "onDescriptorRead",
            descriptor,
            bytearray(descriptor.remote_value),
            GATT_SUCCESS,
        )
        return True

    def writeDescriptor(self, descriptor, *args):
        if args:
            self._require_api(33)
            [value] = args
        else:
            value = descriptor.value
        descriptor.writes.append(bytes(value))
        self._call("onDescriptorWrite", descriptor, GATT_SUCCESS)
        return 0 if args else True

    def setCharacteristicNotification(self, characteristic, enable):
        characteristic.notifying = enable
        return True

    def disconnect(self):
        self._call("onConnectionStateChange", GATT_SUCCESS, STATE_DISCONNECTED)

    def close(self):
        self.closed = True

    # What the peripheral does by itself.

    def notify(self, characteristic, data):
        self._hand_over("onCharacteristicChanged", characteristic, bytearray(data))

    def drop(self, status):
        self._call("onConnectionStateChange", status, STATE_DISCONNECTED)


@pytest.fixture
def android(request, monkeypatch, caplog):
    """Import the backend against fake Chaquopy and Android modules, at API
    level 34 or the level a test passes through indirect parametrization."""
    DEVICES.clear()
    PHONE.sdk = getattr(request, "param", 34)
    PHONE.binder = CallbackThread()
    PHONE.main = CallbackThread()
    PHONE.adapter = BluetoothAdapter()
    PHONE.context = Context(PHONE.adapter, granted=[SCAN, CONNECT, FINE_LOCATION])
    # Classes the backend only names, in cast(), static_proxy() or @Override,
    # are `object`.
    modules = {
        "android": {},
        "android.bluetooth": {
            "BluetoothAdapter": BluetoothAdapter,
            "BluetoothDevice": BluetoothDevice,
            "BluetoothGatt": BluetoothGatt,
            "BluetoothGattCallback": object,
            "BluetoothGattCharacteristic": BluetoothGattCharacteristic,
            "BluetoothGattDescriptor": BluetoothGattDescriptor,
            "BluetoothGattService": BluetoothGattService,
            "BluetoothManager": object,
            "BluetoothProfile": ns(GATT=GATT_PROFILE),
        },
        "android.bluetooth.le": {
            "ScanCallback": object,
            "ScanFilter": ScanFilter,
            "ScanResult": object,
            "ScanSettings": ScanSettings,
        },
        "android.content": {
            "BroadcastReceiver": object,
            "Context": Context,
            "Intent": Intent,
            "IntentFilter": IntentFilter,
        },
        "android.content.pm": {
            "PackageManager": ns(PERMISSION_GRANTED=PERMISSION_GRANTED)
        },
        "android.os": {
            "Build": ns(VERSION=ns(SDK_INT=PHONE.sdk)),
            "ParcelUuid": ParcelUuid,
        },
        "java": {
            "Override": lambda *args, **kwargs: lambda method: method,
            "cast": lambda cls, obj: obj,
            "jint": int,
            "jvoid": None,
            "static_proxy": lambda base, *args, **kwargs: base,
        },
        "java.util": {"ArrayList": JavaList, "List": JavaList, "UUID": JavaUUID},
        "com": {},
        "com.chaquo": {},
        "com.chaquo.python": {
            "Python": ns(getPlatform=lambda: ns(getApplication=lambda: PHONE.context))
        },
        "com.chaquo.python.android": {"AndroidPlatform": object},
    }
    for name, attributes in modules.items():
        module = types.ModuleType(name)
        module.__dict__.update(attributes)
        monkeypatch.setitem(sys.modules, name, module)
    # open() imports android_proxies, which must also see this test's fakes.
    backend_modules = ("caerulea.backends.android", "caerulea.backends.android_proxies")
    for name in backend_modules:
        sys.modules.pop(name, None)
    monkeypatch.delattr(caerulea.backends, "android_proxies", raising=False)
    yield importlib.import_module("caerulea.backends.android")
    for name in backend_modules:
        sys.modules.pop(name, None)
    PHONE.binder.stop()
    PHONE.main.stop()
    errors = [
        r.getMessage()
        for r in caplog.get_records("call")
        if r.name.startswith("caerulea") and r.levelno >= logging.ERROR
    ]
    assert not errors


def make_wand():
    """The Nordic UART service, and a secondary battery service."""
    return BluetoothDevice(
        ADDRESS,
        [
            BluetoothGattService(
                SERVICE,
                16,
                [
                    BluetoothGattCharacteristic(
                        RX, 18, Properties.WRITE | Properties.WRITE_WITHOUT_RESPONSE
                    ),
                    BluetoothGattCharacteristic(
                        TX,
                        20,
                        Properties.NOTIFY,
                        descriptors=[BluetoothGattDescriptor(CCCD)],
                    ),
                ],
            ),
            BluetoothGattService(
                BATTERY,
                32,
                [
                    BluetoothGattCharacteristic(
                        LEVEL,
                        34,
                        Properties.READ,
                        b"\x64",
                        [BluetoothGattDescriptor(USER_DESCRIPTION, b"Battery")],
                    )
                ],
                primary=False,
            ),
        ],
    )


async def test_scan(android):
    scanner = PHONE.adapter.scanner
    async with Central(android.AndroidBackend()) as central:
        async with central.scan(service_uuids=[SERVICE], timeout=1) as scan:
            assert scanner.filters == [SERVICE]
            assert scanner.settings.scan_mode == SCAN_MODE_LOW_LATENCY
            # Extended advertisements too, since this adapter can receive them.
            assert not scanner.settings.legacy
            scanner.report(
                scan_result(
                    -60,
                    name="TW_WANDBLUE",
                    services=[SERVICE],
                    manufacturer={0x0059: b"\x01\x02"},
                    service_data={BATTERY: b"\x64"},
                    tx_power=4,
                )
            )
            scanner.report(scan_result(-70, services=[SERVICE]))
            first, second = await anext(scan), await anext(scan)
        assert scanner.callback is None
    assert first == Advertisement(
        identifier=ADDRESS,
        name="TW_WANDBLUE",
        rssi=-60,
        service_uuids=(SERVICE,),
        manufacturer_data={0x0059: b"\x01\x02"},
        service_data={BATTERY: b"\x64"},
        tx_power=4,
        connectable=True,
    )
    assert second == Advertisement(
        identifier=ADDRESS, rssi=-70, service_uuids=(SERVICE,), connectable=True
    )


async def test_scan_fails_when_bluetooth_turns_off(android):
    async with (
        Central(android.AndroidBackend()) as central,
        central.scan() as scanner,
    ):
        PHONE.adapter.turn_off()
        with pytest.raises(AdapterUnavailable):
            await asyncio.wait_for(anext(scanner), 1)
    assert not PHONE.context.receivers


async def test_connect_discovers_gatt_table_and_requests_mtu(android):
    wand = make_wand()
    async with Central(android.AndroidBackend()) as central:
        conn = await central.connect(ADDRESS)
        assert [(s.uuid, s.handle, s.primary) for s in conn.services] == [
            (SERVICE, 16, True),
            (BATTERY, 32, False),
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
            (RX, 18, Properties.WRITE | Properties.WRITE_WITHOUT_RESPONSE, []),
            (TX, 20, Properties.NOTIFY, [(CCCD, 21)]),
            (LEVEL, 34, Properties.READ, [(USER_DESCRIPTION, 35)]),
        ]
        assert wand.gatts[0].mtu_requests == [517]
        assert conn.mtu == 247


async def test_connect_fails_when_bluetooth_is_off(android):
    make_wand()
    async with Central(android.AndroidBackend()) as central:
        PHONE.adapter.turn_off()
        with pytest.raises(AdapterUnavailable, match="turned off"):
            await central.connect(ADDRESS)


async def test_connect_retries_status_133(android):
    wand = make_wand()
    wand.connect_statuses = [133]
    async with Central(android.AndroidBackend()) as central:
        conn = await central.connect(ADDRESS)
        first, second = wand.gatts
        assert first.closed and not second.closed
        assert conn.is_connected


# API 33 added write methods that take the value.
@pytest.mark.parametrize("android", [34, 30], indirect=True)
async def test_read_write_and_descriptors(android):
    wand = make_wand()
    rx, description = wand.find(RX), wand.find(USER_DESCRIPTION)
    async with Central(android.AndroidBackend()) as central:
        conn = await central.connect(ADDRESS)
        assert await conn.read(LEVEL) == b"\x64"
        await conn.write(RX, b"\x01")
        await conn.write(RX, b"\x02", response=False)
        assert rx.writes == [
            (b"\x01", WRITE_TYPE_DEFAULT),
            (b"\x02", WRITE_TYPE_NO_RESPONSE),
        ]
        user_description = conn.characteristic(LEVEL).descriptor(USER_DESCRIPTION)
        assert await conn.read_descriptor(user_description) == b"Battery"
        await conn.write_descriptor(user_description, b"Cell")
        assert description.writes == [b"Cell"]


async def test_subscribe(android):
    wand = make_wand()
    tx, cccd = wand.find(TX), wand.find(CCCD)
    async with Central(android.AndroidBackend()) as central:
        conn = await central.connect(ADDRESS)
        [gatt] = wand.gatts
        async with conn.subscribe(TX) as readings:
            assert tx.notifying
            gatt.notify(tx, b"one")
            gatt.notify(tx, b"two")
            assert await readings.get(timeout=1) == b"one"
            assert await readings.get(timeout=1) == b"two"
        assert not tx.notifying
        assert cccd.writes == [b"\x01\x00", b"\x00\x00"]


async def test_disconnect(android):
    wand = make_wand()
    async with Central(android.AndroidBackend()) as central:
        conn = await central.connect(ADDRESS)
        await conn.disconnect()
        assert not conn.is_connected and conn.disconnect_error is None
        assert wand.gatts[0].closed


async def test_peripheral_disconnects(android):
    wand = make_wand()
    async with Central(android.AndroidBackend()) as central:
        conn = await central.connect(ADDRESS)
        [gatt] = wand.gatts
        async with conn.subscribe(TX) as readings:
            gatt.drop(8)  # The connection timed out.
            assert [data async for data in readings] == []
        assert isinstance(conn.disconnect_error, ConnectionFailed)
        assert "timed out" in str(conn.disconnect_error)
        assert gatt.closed
        with pytest.raises(NotConnected):
            await conn.read(LEVEL)


async def test_connect_fails_when_link_drops_during_mtu_request(android, monkeypatch):
    make_wand()
    monkeypatch.setattr(BluetoothGatt, "requestMtu", lambda gatt, mtu: gatt.drop(8))
    async with Central(android.AndroidBackend()) as central:
        with pytest.raises(ConnectionFailed, match="timed out"):
            await central.connect(ADDRESS)


# API 33 changed how the receiver for bond state broadcasts is registered.
@pytest.mark.parametrize("android", [34, 30], indirect=True)
async def test_connect_and_pair(android):
    wand = make_wand()
    async with Central(android.AndroidBackend()) as central:
        conn = await central.connect(ADDRESS, pair=True, timeout=5)
        assert wand.bond_state == BOND_BONDED
        # Already paired, so there's nothing to do.
        await conn.pair(timeout=5)
        assert wand.bond_requests == 1
    assert not PHONE.context.receivers


async def test_pairing_refused(android):
    wand = make_wand()
    wand.accepts_pairing = False
    async with Central(android.AndroidBackend()) as central:
        conn = await central.connect(ADDRESS)
        with pytest.raises(PairingFailed):
            await conn.pair(timeout=5)
        assert conn.is_connected
    assert not PHONE.context.receivers


async def test_refused_pairing_is_bond_lost(android):
    wand = make_wand()
    wand.bond_state = BOND_BONDED
    async with Central(android.AndroidBackend()) as central:
        conn = await central.connect(ADDRESS)
        [gatt] = wand.gatts

        def refuse(characteristic):  # GATT_INSUFFICIENT_AUTHENTICATION
            gatt._call("onCharacteristicRead", characteristic, 5)
            return True

        gatt.readCharacteristic = refuse
        with pytest.raises(BondLost):
            await conn.read(LEVEL)


async def test_removed_pairing_is_bond_lost(android):
    wand = make_wand()
    wand.bond_state = BOND_BONDED
    async with Central(android.AndroidBackend()) as central:
        conn = await central.connect(ADDRESS)
        [gatt] = wand.gatts
        wand._bond_state_changed(BOND_NONE)
        # After the broadcast, which goes out on the main thread.
        PHONE.main.dispatch(lambda: gatt.drop(19))
        await asyncio.wait_for(conn.wait_disconnected(), 1)
        assert isinstance(conn.disconnect_error, BondLost)


async def test_open_asks_toga_for_missing_permissions(android, monkeypatch):
    PHONE.context.granted.clear()
    asked = []

    def request_permissions(permissions, on_complete):
        asked.append(permissions)
        # Android answers on the main thread, where Toga runs the event loop.
        results = [PERMISSION_GRANTED] * len(permissions)
        asyncio.get_running_loop().call_soon(on_complete, permissions, results)

    toga = types.ModuleType("toga")
    toga.App = ns(app=ns(_impl=ns(request_permissions=request_permissions)))
    monkeypatch.setitem(sys.modules, "toga", toga)
    async with Central(android.AndroidBackend()):
        pass
    assert asked == [[SCAN, CONNECT]]


@pytest.mark.parametrize("android", [30], indirect=True)
async def test_open_fails_when_permission_refused(android):
    PHONE.context.granted.clear()
    asked = []

    async def refuse(permissions):
        asked.append(permissions)
        return dict.fromkeys(permissions, False)

    with pytest.raises(PermissionDenied):
        async with Central(android.AndroidBackend(request_permissions=refuse)):
            pass
    assert asked == [[FINE_LOCATION]]
