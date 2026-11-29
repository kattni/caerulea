"""The WinRT backend, run against a small fake of the pywinrt modules."""

import asyncio
import enum
import importlib
import sys
import threading
import types
import uuid

import pytest

from caerulea import Central, Properties, normalize_uuid
from caerulea.uuids import CCCD

SERVICE = uuid.UUID("6e400001-b5a3-f393-e0a9-e50e24dcca9e")
TX = uuid.UUID("6e400003-b5a3-f393-e0a9-e50e24dcca9e")
ADDRESS = 0xAABBCCDDEEFF
ns = types.SimpleNamespace

CommunicationStatus = enum.IntEnum(
    "GattCommunicationStatus",
    {"SUCCESS": 0, "UNREACHABLE": 1, "PROTOCOL_ERROR": 2, "ACCESS_DENIED": 3},
)
SessionStatus = enum.IntEnum("GattSessionStatus", {"CLOSED": 0, "ACTIVE": 1})
CCCDValue = enum.IntEnum(
    "GattClientCharacteristicConfigurationDescriptorValue",
    {"NONE": 0, "NOTIFY": 1, "INDICATE": 2},
)
ScanningMode = enum.IntEnum("BluetoothLEScanningMode", {"PASSIVE": 0, "ACTIVE": 1})
PairingKinds = enum.IntFlag("DevicePairingKinds", {"NONE": 0, "CONFIRM_ONLY": 1})
ProtectionLevel = enum.IntEnum(
    "DevicePairingProtectionLevel",
    {"DEFAULT": 0, "NONE": 1, "ENCRYPTION": 2, "ENCRYPTION_AND_AUTHENTICATION": 3},
)
PairingStatus = enum.IntEnum(
    "DevicePairingResultStatus",
    {"PAIRED": 0, "ALREADY_PAIRED": 2, "PROTECTION_LEVEL_COULD_NOT_BE_MET": 7},
)
UnpairingStatus = enum.IntEnum(
    "DeviceUnpairingResultStatus", {"UNPAIRED": 0, "ALREADY_UNPAIRED": 1}
)

DEVICES = {}
WATCHERS = []


class Op:
    """An IAsyncOperation that has already completed."""

    def __init__(self, result):
        self.result = result

    def __await__(self):
        return asyncio.sleep(0, self.result).__await__()

    def cancel(self):
        pass


def ok(**fields):
    return ns(status=CommunicationStatus.SUCCESS, protocol_error=None, **fields)


class WinRTObject:
    """Events as pywinrt projects them: add_<event>(handler) returns a token for
    remove_<event>()."""

    def __getattr__(self, name):
        action, _, event = name.partition("_")
        handlers = self.__dict__.setdefault("_handlers", {}).setdefault(event, {})
        if action == "add":

            def add(handler):
                token = object()
                handlers[token] = handler
                return token

            return add
        if action == "remove":
            return handlers.pop
        raise AttributeError(name)

    def fire(self, event, args=None):
        """Raise an event on another thread, as WinRT does."""
        for handler in list(self.__dict__.get("_handlers", {}).get(event, {}).values()):
            thread = threading.Thread(target=handler, args=(self, args))
            thread.start()
            thread.join()


class Watcher(WinRTObject):
    def __init__(self):
        self.scanning_mode = ScanningMode.PASSIVE
        self.running = False
        WATCHERS.append(self)

    def start(self):
        self.running = True

    def stop(self):
        self.running = False


class Characteristic(WinRTObject):
    def __init__(self, uuid, handle, properties):
        self.uuid, self.attribute_handle, self.characteristic_properties = (
            uuid,
            handle,
            properties,
        )
        self.cccd_writes = []

    def get_descriptors_async(self, mode):
        return Op(
            ok(descriptors=[ns(uuid=CCCD, attribute_handle=self.attribute_handle + 1)])
        )

    def write_client_characteristic_configuration_descriptor_with_result_async(
        self, value
    ):
        self.cccd_writes.append(value)
        return Op(ok())


class Session(WinRTObject):
    session_status = SessionStatus.CLOSED
    can_maintain_connection = True
    max_pdu_size = 247
    closed = False

    @property
    def maintain_connection(self):
        return self.session_status == SessionStatus.ACTIVE

    @maintain_connection.setter
    def maintain_connection(self, value):  # Windows connects.
        self.session_status = SessionStatus.ACTIVE
        self.fire("session_status_changed", ns(status=self.session_status, error=0))

    def close(self):
        self.closed = True


class CustomPairing(WinRTObject):
    """A "Just Works" peripheral, which can't meet authenticated protection."""

    def __init__(self, pairing):
        self.pairing = pairing
        self.accepted = False

    def pair_with_protection_level_async(self, kind, level):
        if level == ProtectionLevel.ENCRYPTION_AND_AUTHENTICATION:
            return Op(ns(status=PairingStatus.PROTECTION_LEVEL_COULD_NOT_BE_MET))
        accept = lambda: setattr(self, "accepted", True)  # noqa: E731
        self.fire("pairing_requested", ns(pairing_kind=kind, accept=accept))
        self.pairing.is_paired = self.accepted
        return Op(ns(status=PairingStatus.PAIRED))


class Pairing:
    def __init__(self, session):
        self.session = session
        self.is_paired = False
        self.can_pair = True
        self.custom = CustomPairing(self)

    def unpair_async(self):
        self.is_paired = False
        self.session.session_status = SessionStatus.CLOSED  # Windows drops the link.
        self.session.fire(
            "session_status_changed", ns(status=SessionStatus.CLOSED, error=0)
        )
        return Op(ns(status=UnpairingStatus.UNPAIRED))


class Device(WinRTObject):
    closed = False

    def __init__(self, address, services):
        self.bluetooth_device_id = self.device_id = address
        self.services = services
        self.session = Session()
        self.pairing = Pairing(self.session)
        DEVICES[address] = self

    def get_gatt_services_async(self, mode):
        return Op(ok(services=self.services))

    def get_gatt_services_for_uuid_async(self, uuid, mode):
        return Op(ok(services=[s for s in self.services if s.uuid == uuid]))

    def close(self):
        self.closed = True


@pytest.fixture
def winrt(monkeypatch):
    """Import the backend against fake pywinrt modules."""
    DEVICES.clear()
    WATCHERS.clear()
    radio = ns(state=1)
    adapter = ns(is_low_energy_supported=True, get_radio_async=lambda: Op(radio))
    modules = {
        "winrt": {},
        "winrt.windows": {},
        "winrt.windows.devices": {},
        "winrt.windows.storage": {},
        "winrt.system": {"unbox_string": str},
        "winrt.windows.devices.bluetooth": {
            "BluetoothAdapter": ns(get_default_async=lambda: Op(adapter)),
            "BluetoothAddressType": enum.IntEnum(
                "BluetoothAddressType", {"PUBLIC": 0, "RANDOM": 1, "UNSPECIFIED": 2}
            ),
            "BluetoothCacheMode": enum.IntEnum(
                "BluetoothCacheMode", {"CACHED": 0, "UNCACHED": 1}
            ),
            "BluetoothConnectionStatus": enum.IntEnum(
                "BluetoothConnectionStatus", {"DISCONNECTED": 0, "CONNECTED": 1}
            ),
            "BluetoothDeviceId": None,
            "BluetoothLEDevice": ns(
                from_bluetooth_address_async=lambda address: Op(DEVICES.get(address))
            ),
        },
        "winrt.windows.devices.bluetooth.advertisement": {
            "BluetoothLEAdvertisementWatcher": Watcher,
            "BluetoothLEScanningMode": ScanningMode,
        },
        "winrt.windows.devices.bluetooth.genericattributeprofile": {
            "GattClientCharacteristicConfigurationDescriptorValue": CCCDValue,
            "GattCommunicationStatus": CommunicationStatus,
            "GattDeviceService": None,
            "GattSession": ns(
                from_device_id_async=lambda device_id: Op(DEVICES[device_id].session)
            ),
            "GattSessionStatus": SessionStatus,
            "GattWriteOption": enum.IntEnum(
                "GattWriteOption",
                {"WRITE_WITH_RESPONSE": 0, "WRITE_WITHOUT_RESPONSE": 1},
            ),
        },
        "winrt.windows.devices.enumeration": {
            "DeviceInformation": ns(
                create_from_id_async=lambda device_id: Op(
                    ns(pairing=DEVICES[device_id].pairing)
                )
            ),
            "DevicePairingKinds": PairingKinds,
            "DevicePairingProtectionLevel": ProtectionLevel,
            "DevicePairingResultStatus": PairingStatus,
            "DeviceUnpairingResultStatus": UnpairingStatus,
        },
        "winrt.windows.devices.radios": {
            "RadioState": enum.IntEnum("RadioState", {"UNKNOWN": 0, "ON": 1, "OFF": 2})
        },
        "winrt.windows.storage.streams": {"Buffer": None},
    }
    for name, attributes in modules.items():
        module = types.ModuleType(name)
        module.__dict__.update(attributes)
        monkeypatch.setitem(sys.modules, name, module)
    sys.modules.pop("caerulea.backends.winrt", None)
    yield importlib.import_module("caerulea.backends.winrt")
    sys.modules.pop("caerulea.backends.winrt", None)


def received(
    kind, name="", service_uuids=(), manufacturer_data=(), data_sections=(), **fields
):
    """BluetoothLEAdvertisementReceivedEventArgs. `kind` 0 is an advertising
    packet, 4 a scan response, 5 an extended advertisement."""
    return ns(
        **fields,
        bluetooth_address=ADDRESS,
        raw_signal_strength_in_dbm=-60,
        advertisement_type=kind,
        advertisement=ns(
            local_name=name,
            service_uuids=list(service_uuids),
            manufacturer_data=[ns(company_id=c, data=d) for c, d in manufacturer_data],
            data_sections=[ns(data_type=t, data=d) for t, d in data_sections],
        ),
    )


async def test_scan_merges_scan_response(winrt):
    async with Central(winrt.WinRTBackend()) as central:
        async with central.scan(service_uuids=[SERVICE], timeout=1) as scanner:
            watcher = WATCHERS[-1]
            assert watcher.running and watcher.scanning_mode == ScanningMode.ACTIVE
            # The name only arrives in the scan response, which lacks the service UUID.
            watcher.fire(
                "received",
                received(0, service_uuids=[SERVICE], data_sections=[(0x0A, b"\xfc")]),
            )
            watcher.fire(
                "received",
                received(4, name="TW_WANDBLUE", manufacturer_data=[(0x0059, b"\x01")]),
            )
            first, second = await anext(scanner), await anext(scanner)
        assert not watcher.running
    assert (first.identifier, first.name, first.tx_power, first.connectable) == (
        "AA:BB:CC:DD:EE:FF",
        None,
        -4,
        True,
    )
    assert second.name == "TW_WANDBLUE"
    assert second.service_uuids == (SERVICE,)
    assert second.manufacturer_data == {0x0059: b"\x01"}
    assert (second.tx_power, second.connectable, second.rssi) == (-4, True, -60)


async def test_passive_scan_reports_extended_advertisements(winrt):
    async with (
        Central(winrt.WinRTBackend()) as central,
        central.scan(passive=True, timeout=1) as scanner,
    ):
        watcher = WATCHERS[-1]
        assert watcher.scanning_mode == ScanningMode.PASSIVE
        assert watcher.allow_extended_advertisements
        watcher.fire(
            "received",
            received(
                5, name="TW_WANDBLUE", is_scan_response=False, is_connectable=True
            ),
        )
        adv = await anext(scanner)
    assert (adv.name, adv.connectable) == ("TW_WANDBLUE", True)


async def test_connect_notify_disconnect(winrt):
    tx = Characteristic(TX, 12, int(Properties.NOTIFY))
    service = ns(
        uuid=SERVICE,
        attribute_handle=10,
        get_characteristics_async=lambda mode: Op(ok(characteristics=[tx])),
    )
    service.close = lambda: setattr(service, "closed", True)
    device = Device(ADDRESS, [service])
    async with Central(winrt.WinRTBackend()) as central:
        conn = await central.connect("aa:bb:cc:dd:ee:ff")
        assert conn.mtu == 247
        ch = conn.characteristic(TX, service=SERVICE)
        assert (ch.handle, ch.properties, ch.descriptors[0].uuid) == (
            12,
            Properties.NOTIFY,
            CCCD,
        )
        async with conn.subscribe(TX) as readings:
            tx.fire("value_changed", ns(characteristic_value=b"98.6*F\r\n"))
            assert await readings.get(timeout=1) == b"98.6*F\r\n"
        assert tx.cccd_writes == [CCCDValue.NOTIFY, CCCDValue.NONE]
        await conn.disconnect()
        assert not conn.is_connected and conn.disconnect_error is None
        assert device.closed and service.closed and device.session.closed


async def test_pair_and_unpair(winrt):
    device = Device(ADDRESS, [])
    async with Central(winrt.WinRTBackend()) as central:
        conn = await central.connect("AA:BB:CC:DD:EE:FF", pair=True)
        assert device.pairing.custom.accepted
        assert device.pairing.is_paired
        await conn.unpair()
        assert not device.pairing.is_paired
        assert device.closed
        assert conn.disconnect_error is None


async def test_connect_discovers_only_the_services_asked_for(winrt):
    Device(
        ADDRESS,
        [
            ns(
                uuid=uuid,
                attribute_handle=handle,
                get_characteristics_async=lambda mode: Op(ok(characteristics=[])),
                close=lambda: None,
            )
            for uuid, handle in ((normalize_uuid(0x180F), 1), (SERVICE, 10))
        ],
    )
    async with Central(winrt.WinRTBackend()) as central:
        conn = await central.connect("AA:BB:CC:DD:EE:FF", services=[SERVICE])
        assert [s.uuid for s in conn.services] == [SERVICE]


async def test_cached_services_and_address_type(winrt, monkeypatch):
    device, requests, modes = Device(ADDRESS, []), [], []
    device.get_gatt_services_async = lambda mode: (
        modes.append(mode) or Op(ok(services=[]))
    )
    monkeypatch.setattr(
        winrt.BluetoothLEDevice,
        "from_bluetooth_address_async",
        lambda *args: requests.append(args) or Op(device),
    )
    backend = winrt.WinRTBackend(cached_services=True, address_type="random")
    async with Central(backend) as central:
        await central.connect("AA:BB:CC:DD:EE:FF")
    assert requests == [(ADDRESS, winrt.BluetoothAddressType.RANDOM)]
    assert modes == [winrt.BluetoothCacheMode.CACHED]
