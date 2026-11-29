"""The BlueZ backend against a small fake bluetoothd at the D-Bus boundary.

The fake marshals every message the backend sends, which catches signature
mistakes, and round-trips every reply and signal through dbus-fast's wire
format, so the backend sees the same types it would from a real bus.
"""

import asyncio
import io
import socket

import pytest

pytest.importorskip("dbus_fast")

from dbus_fast import Message, Variant, unpack_variants
from dbus_fast._private.unmarshaller import Unmarshaller

from caerulea import (
    Central,
    ConnectionFailed,
    DeviceNotFound,
    Properties,
    normalize_uuid,
)
from caerulea.backends import bluez

ADDRESS = "AA:BB:CC:DD:EE:FF"
DEV = "/org/bluez/hci0/dev_AA_BB_CC_DD_EE_FF"
SERVICE = DEV + "/service000a"
RX = SERVICE + "/char000b"
TX = SERVICE + "/char000d"
CCCD = TX + "/desc000f"
NUS_UUID = "6e400001-b5a3-f393-e0a9-e50e24dcca9e"
RX_UUID = "6e400002-b5a3-f393-e0a9-e50e24dcca9e"
TX_UUID = "6e400003-b5a3-f393-e0a9-e50e24dcca9e"


def wire(msg: Message) -> Message:
    """`msg` as dbus-fast would hand it over after it crossed the bus."""
    return Unmarshaller(
        io.BytesIO(bytes(msg._marshall(False))), negotiate_unix_fd=False
    ).unmarshall()


class FakeBlueZ:
    """Stands in for a `dbus_fast.aio.MessageBus` connected to a bluetoothd
    with one adapter and a Nordic UART peripheral, like a WAND Blue."""

    def __init__(self):
        self.handlers = []
        self.serial = 0
        self.discovery_filter = None
        self.monitors = []
        self.exported = {}
        self.values = {RX: b"\x00", TX: b""}
        self.cached = {}  # Each Value property: the last value read or notified.
        #: bluetoothd's ends of AcquireNotify sockets, by characteristic path.
        self.notify_sockets = {}
        self.device = {
            "Address": Variant("s", ADDRESS),
            "Name": Variant("s", "TW_WANDBLUE"),
            "RSSI": Variant("n", -60),
            "ManufacturerData": Variant("a{qv}", {0x0059: Variant("ay", b"\x01")}),
            "Connected": Variant("b", False),
            "ServicesResolved": Variant("b", False),
        }

        def char(uuid, handle, flags):
            props = {
                "UUID": Variant("s", uuid),
                "Service": Variant("o", SERVICE),
                "Handle": Variant("q", handle),
                "Flags": Variant("as", flags),
                "MTU": Variant("q", 247),
            }
            if "notify" in flags:
                props["NotifyAcquired"] = Variant("b", False)
            return {bluez.GATT_CHARACTERISTIC: props}

        self.objects = {
            "/org/bluez/hci0": {bluez.ADAPTER: {"Powered": Variant("b", True)}},
            SERVICE: {
                bluez.GATT_SERVICE: {
                    "UUID": Variant("s", NUS_UUID),
                    "Primary": Variant("b", True),
                    "Handle": Variant("q", 0x0A),
                }
            },
            RX: char(RX_UUID, 0x0B, ["read", "write"]),
            TX: char(TX_UUID, 0x0D, ["read", "notify"]),
            CCCD: {
                bluez.GATT_DESCRIPTOR: {
                    "UUID": Variant("s", "00002902-0000-1000-8000-00805f9b34fb"),
                    "Characteristic": Variant("o", TX),
                    "Handle": Variant("q", 0x0F),
                }
            },
        }

    # The parts of MessageBus the backend uses.

    def bus(self, bus_type, negotiate_unix_fd=False):
        """Stands in for the MessageBus constructor."""
        self.negotiate_unix_fd = negotiate_unix_fd
        return self

    async def connect(self):
        self.loop = asyncio.get_running_loop()
        self.closed = self.loop.create_future()
        return self

    def add_message_handler(self, handler):
        self.handlers.append(handler)

    async def wait_for_disconnect(self):
        await self.closed

    def disconnect(self):
        if not self.closed.done():
            self.closed.set_result(None)

    def export(self, path, interface):
        self.exported[path] = interface
        if path in self.monitors:  # BlueZ activates it, and it matches.
            self.found()

    def unexport(self, path, interface=None):
        del self.exported[path]

    async def call(self, msg):
        msg.serial = self._next_serial()
        msg._marshall(False)  # Raises if the body doesn't match the signature.
        method = getattr(self, "do_" + msg.member, None)
        if method is None:
            reply = Message.new_error(
                msg, "org.freedesktop.DBus.Error.UnknownMethod", msg.member
            )
        else:
            reply = Message.new_method_return(msg, *(method(msg) or ("", [])))
        reply.serial = self._next_serial()
        received = wire(reply)
        # File descriptors travel beside the message, if the bus allows them.
        if self.negotiate_unix_fd:
            received.unix_fds = reply.unix_fds
        # Signals emitted by `method` are already queued, so, as with
        # bluetoothd, they're handled before the caller sees the reply.
        future = self.loop.create_future()
        self.loop.call_soon(future.set_result, received)
        return await future

    # bluetoothd.

    def _next_serial(self):
        self.serial += 1
        return self.serial

    def emit(self, path, interface, member, signature, body):
        msg = Message.new_signal(path, interface, member, signature, body)
        msg.serial = self._next_serial()
        msg = wire(msg)
        self.loop.call_soon(lambda: [handler(msg) for handler in self.handlers])

    def changed(self, path, interface, **props):
        self.emit(
            path,
            bluez.PROPERTIES,
            "PropertiesChanged",
            "sa{sv}as",
            [interface, props, []],
        )

    def notify(self, path, value):
        self.cached[path] = value
        self.changed(path, bluez.GATT_CHARACTERISTIC, Value=Variant("ay", value))

    def drop(
        self,
        reason="org.bluez.Reason.Remote",
        message="Connection terminated by remote host",
    ):
        self.device["Connected"] = self.device["ServicesResolved"] = Variant("b", False)
        self.emit(DEV, bluez.DEVICE, "Disconnected", "ss", [reason, message])
        self.changed(
            DEV,
            bluez.DEVICE,
            ServicesResolved=Variant("b", False),
            Connected=Variant("b", False),
        )

    def do_AddMatch(self, msg):
        pass

    def do_Get(self, msg):
        return "v", [Variant("ay", self.cached.get(msg.path, b""))]

    def do_GetManagedObjects(self, msg):
        return "a{oa{sa{sv}}}", [self.objects]

    def do_SetDiscoveryFilter(self, msg):
        self.discovery_filter = unpack_variants(msg.body[0])

    def do_StartDiscovery(self, msg):
        self.found()

    def do_RegisterMonitor(self, msg):
        self.monitors.append(msg.body[0])

    def do_UnregisterMonitor(self, msg):
        self.monitors.remove(msg.body[0])

    def found(self):
        self.objects[DEV] = {bluez.DEVICE: self.device}
        self.emit(
            "/",
            bluez.OBJECT_MANAGER,
            "InterfacesAdded",
            "oa{sa{sv}}",
            [DEV, {bluez.DEVICE: self.device}],
        )

    def do_StopDiscovery(self, msg):
        pass

    def do_Connect(self, msg):
        self.device["Connected"] = Variant("b", True)
        self.changed(DEV, bluez.DEVICE, Connected=Variant("b", True))

        def resolved():  # Service discovery takes a while.
            self.device["ServicesResolved"] = Variant("b", True)
            self.changed(DEV, bluez.DEVICE, ServicesResolved=Variant("b", True))

        self.loop.call_later(0.01, resolved)

    def do_Disconnect(self, msg):
        self.drop("org.bluez.Reason.Local", "Connection terminated by local host")

    def do_Pair(self, msg):
        self.device["Paired"] = Variant("b", True)
        self.changed(DEV, bluez.DEVICE, Paired=Variant("b", True))

    def do_RemoveDevice(self, msg):
        [path] = msg.body
        del self.objects[path]
        self.emit(
            "/",
            bluez.OBJECT_MANAGER,
            "InterfacesRemoved",
            "oas",
            [path, [bluez.DEVICE]],
        )

    def do_ReadValue(self, msg):
        value = self.values[msg.path]
        self.notify(msg.path, value)  # BlueZ updates the cached Value before replying.
        return "ay", [value]

    def do_StartNotify(self, msg):
        pass

    def do_StopNotify(self, msg):
        pass

    def do_AcquireNotify(self, msg):
        # BlueZ uses SOCK_SEQPACKET, which macOS lacks. SOCK_DGRAM also keeps
        # each notification separate.
        ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.notify_sockets[msg.path] = ours
        return "hq", [0, 247], [theirs.detach()]


@pytest.fixture
def fake(monkeypatch):
    fake = FakeBlueZ()
    monkeypatch.setattr(bluez, "MessageBus", fake.bus)
    yield fake
    for sock in fake.notify_sockets.values():
        sock.close()


async def test_scan_connect_notify_read_disconnect(fake):
    async with Central(bluez.BlueZBackend()) as central:
        adv = await central.find(name="TW_WANDBLUE", timeout=1)
        assert (adv.identifier, adv.rssi, adv.manufacturer_data) == (
            ADDRESS,
            -60,
            {0x0059: b"\x01"},
        )
        conn = await central.connect(adv)
        [service] = conn.services
        assert service.uuid == normalize_uuid(NUS_UUID)
        assert [(c.uuid, c.properties) for c in service.characteristics] == [
            (normalize_uuid(RX_UUID), Properties.READ | Properties.WRITE),
            (normalize_uuid(TX_UUID), Properties.READ | Properties.NOTIFY),
        ]
        assert [d.uuid for d in service.characteristics[1].descriptors] == [
            normalize_uuid(0x2902)
        ]
        assert conn.mtu == 247
        async with conn.subscribe(TX_UUID) as readings:
            fake.notify(TX, b"98.6*F\r\n")
            assert await readings.get(timeout=1) == b"98.6*F\r\n"
            fake.values[TX] = b"99.1*F\r\n"
            assert await conn.read(TX_UUID) == b"99.1*F\r\n"
            fake.notify(TX, b"100.2*F\r\n")
            # Not the read's Value change.
            assert await readings.get(timeout=1) == b"100.2*F\r\n"
        await conn.disconnect()
        assert not conn.is_connected
        assert conn.disconnect_error is None


async def test_connect_scans_for_an_unknown_address(fake):
    async with Central(bluez.BlueZBackend()) as central:
        with pytest.raises(DeviceNotFound):
            await central.connect("not an address", timeout=1)
        assert DEV not in fake.objects  # It didn't scan.
        conn = await central.connect(ADDRESS, timeout=1)
        assert conn.is_connected
        assert conn.name == "TW_WANDBLUE"


async def test_connected_peripherals(fake):
    fake.device.update(
        Connected=Variant("b", True),
        ServicesResolved=Variant("b", True),
        UUIDs=Variant("as", ["00001801-0000-1000-8000-00805f9b34fb", NUS_UUID]),
    )
    fake.objects[DEV] = {bluez.DEVICE: fake.device}
    async with Central(bluez.BlueZBackend()) as central:
        [adv] = await central.connected_peripherals()
        assert (adv.identifier, adv.name) == (ADDRESS, "TW_WANDBLUE")
        assert await central.connected_peripherals(service_uuids=[0x180F]) == []


async def test_cached_read(fake):
    async with Central(bluez.BlueZBackend()) as central:
        conn = await central.connect(await central.find(name="TW_WANDBLUE", timeout=1))
        # BlueZ has no copy yet, so this reads from the peripheral.
        assert await conn.read(RX_UUID, cached=True) == b"\x00"
        fake.values[RX] = b"\x01"
        assert await conn.read(RX_UUID, cached=True) == b"\x00"
        assert await conn.read(RX_UUID) == b"\x01"


async def test_peripheral_disconnects(fake):
    async with Central(bluez.BlueZBackend()) as central:
        conn = await central.connect(await central.find(name="TW_WANDBLUE", timeout=1))
        async with conn.subscribe(TX_UUID) as readings:
            fake.drop()
            assert [data async for data in readings] == []
        assert isinstance(conn.disconnect_error, ConnectionFailed)
        assert "terminated by remote host" in str(conn.disconnect_error)


async def test_acquire_notify(fake):
    async with Central(bluez.BlueZBackend(acquire_notify=True)) as central:
        conn = await central.connect(await central.find(name="TW_WANDBLUE", timeout=1))
        async with conn.subscribe(TX_UUID) as readings:
            fake.notify_sockets[TX].send(b"98.6*F\r\n")
            assert await readings.get(timeout=1) == b"98.6*F\r\n"


async def test_pair_and_unpair(fake):
    async with Central(bluez.BlueZBackend()) as central:
        adv = await central.find(name="TW_WANDBLUE", timeout=1)
        conn = await central.connect(adv, pair=True)
        assert fake.device["Paired"].value
        await conn.unpair()
        assert DEV not in fake.objects
        assert not conn.is_connected
        assert conn.disconnect_error is None


async def test_discovery_filter(fake):
    extra = bluez.DiscoveryFilter(pathloss=80, pattern="TW_", discoverable=False)
    async with Central(bluez.BlueZBackend(discovery_filter=extra)) as central:
        await central.find(name="TW_WANDBLUE", timeout=1)
    assert fake.discovery_filter == {
        "Transport": "le",
        "DuplicateData": True,
        "Pathloss": 80,
        "Pattern": "TW_",
        "Discoverable": False,
    }


async def test_passive_scan_uses_an_advertisement_monitor(fake):
    fake.objects["/org/bluez/hci0"][bluez.ADVERTISEMENT_MONITOR_MANAGER] = {}
    pattern = bluez.OrPattern(0, 0xFF, b"\x59\x00")
    async with Central(bluez.BlueZBackend(or_patterns=[pattern])) as central:
        async with central.scan(passive=True, timeout=1) as scanner:
            [path] = fake.monitors
            monitor = fake.exported[path]
            assert (monitor.Type, monitor.Patterns) == ("or_patterns", [pattern])
            assert (await anext(scanner)).name == "TW_WANDBLUE"
        assert fake.monitors == [] and fake.exported == {}
