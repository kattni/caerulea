"""The CoreBluetooth backend, with fakes in place of CBCentralManager and
CBPeripheral.

The fake peripheral calls the backend's loop-side handlers directly, as the
real delegate methods do once they have converted CoreBluetooth's objects.
"""

import sys

import pytest

if sys.platform != "darwin":
    pytest.skip("CoreBluetooth is only on Apple platforms", allow_module_level=True)

from rubicon.objc import NSObject

from caerulea import Central, Characteristic, Properties, Service, normalize_uuid
from caerulea.backends import corebluetooth as cb

IDENTIFIER = "8F1D9C1E-5A4B-4C3D-9E2F-1A2B3C4D5E6F"
NUS_UUID = "6e400001-b5a3-f393-e0a9-e50e24dcca9e"
TX_UUID = "6e400003-b5a3-f393-e0a9-e50e24dcca9e"


class FakePeripheral:
    """Stands in for a CBPeripheral. After a read, its delegate hears about
    each value in `on_read`, in order."""

    def __init__(self):
        self.delegate = None
        self.on_read = []

    def _report(self, handler, *args):
        conn = self.delegate.connection
        conn.backend.post(getattr(conn, handler), *args)

    def setNotifyValue(self, enabled, forCharacteristic):
        self._report("_done", "notify", cb._key(forCharacteristic), None, None)

    def readValueForCharacteristic(self, characteristic):
        for value in self.on_read:
            self._report("_value_updated", cb._key(characteristic), value, None)


class FakeCentralManager:
    """Stands in for CBCentralManager, which reports the disconnection."""

    def __init__(self, backend):
        self.backend = backend

    def cancelPeripheralConnection(self, peripheral):
        self.backend.post(self.backend._disconnected, IDENTIFIER, None)

    def stopScan(self):
        pass


class FakeBackend(cb.CoreBluetoothBackend):
    """Connects to `peripheral`, with one notifying characteristic, without
    scanning or discovery."""

    def __init__(self, peripheral):
        super().__init__()
        self.peripheral = peripheral

    async def open(self):
        self._manager = FakeCentralManager(self)

    async def connect(self, identifier, events, **options):
        conn = cb._Connection(self, self.peripheral, identifier, events)
        service = Service(normalize_uuid(NUS_UUID), 1)
        tx = Characteristic(
            normalize_uuid(TX_UUID),
            2,
            Properties.READ | Properties.NOTIFY,
            service,
            native=NSObject.new(),
        )
        service.characteristics.append(tx)
        conn.services = [service]
        conn._characteristics[cb._key(tx.native)] = tx
        self._connections[identifier] = conn
        return conn


async def test_notification_during_read():
    peripheral = FakePeripheral()
    async with Central(FakeBackend(peripheral)) as central:
        conn = await central.connect(IDENTIFIER)
        # Notifications are one byte here, and read results longer.
        async with conn.subscribe(
            TX_UUID, is_notification=lambda data: len(data) == 1
        ) as updates:
            # CoreBluetooth reports both the same way, so without
            # is_notification the notification would be the read's result.
            peripheral.on_read = [b"\x01", b"98.6*F\r\n"]
            assert await conn.read(TX_UUID) == b"98.6*F\r\n"
            assert await updates.get(timeout=1) == b"\x01"


async def test_late_reply_to_abandoned_read():
    peripheral = FakePeripheral()
    async with Central(FakeBackend(peripheral)) as central:
        conn = await central.connect(IDENTIFIER)
        with pytest.raises(TimeoutError):
            await conn.read(TX_UUID, timeout=0.01)
        # The abandoned read's reply arrives late, just before the next read's.
        peripheral.on_read = [b"stale", b"fresh"]
        assert await conn.read(TX_UUID) == b"fresh"
