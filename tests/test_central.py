import asyncio
import dataclasses
import uuid

import pytest

from caerulea import (
    AttErrorCode,
    AttributeNotFound,
    Central,
    ConnectionFailed,
    DeviceNotFound,
    GattError,
    NotConnected,
    Properties,
    normalize_uuid,
)
from caerulea.backends.fake import FakeBackend, FakePeripheral

SERVICE = "6e400001-b5a3-f393-e0a9-e50e24dcca9e"
RX = "6e400002-b5a3-f393-e0a9-e50e24dcca9e"
TX = "6e400003-b5a3-f393-e0a9-e50e24dcca9e"


def make_wand():
    wand = FakePeripheral("AA:BB:CC:DD:EE:FF", name="TW_WANDBLUE")
    uart = wand.add_service(SERVICE)
    uart.add_characteristic(RX, Properties.WRITE | Properties.READ, b"\x00")
    uart.add_characteristic(TX, Properties.NOTIFY)
    return wand


@pytest.mark.parametrize(
    "value, expected",
    [
        (0x2902, "00002902-0000-1000-8000-00805f9b34fb"),
        ("2902", "00002902-0000-1000-8000-00805f9b34fb"),
        ("0x2A19", "00002a19-0000-1000-8000-00805f9b34fb"),
        (TX.upper(), TX),
    ],
)
def test_normalize_uuid(value, expected):
    assert normalize_uuid(value) == uuid.UUID(expected)


async def test_find_connect_read_write():
    wand = make_wand()
    async with Central(FakeBackend([wand])) as central:
        adv = await central.find(name="TW_WANDBLUE", timeout=1)
        async with await central.connect(adv) as conn:
            assert await conn.read(RX) == b"\x00"
            await conn.write(RX, b"\x01\x02")
        assert wand.characteristic(RX).writes == [b"\x01\x02"]
        assert not conn.is_connected


async def test_find_times_out_and_stops_scanning():
    backend = FakeBackend([make_wand()])
    async with Central(backend) as central:
        with pytest.raises(DeviceNotFound):
            await central.find(name="something else", timeout=0.1)
        assert not backend.scanning


async def test_concurrent_operations_are_queued():
    # The fake backend raises GattError if two operations overlap.
    async with Central(FakeBackend([make_wand()], latency=0.01)) as central:
        conn = await central.connect("AA:BB:CC:DD:EE:FF")
        results = await asyncio.gather(*(conn.read(RX) for _ in range(5)))
        assert results == [b"\x00"] * 5


async def test_subscription_ends_when_peripheral_disconnects():
    wand = make_wand()
    async with Central(FakeBackend([wand])) as central:
        conn = await central.connect("AA:BB:CC:DD:EE:FF")
        async with conn.subscribe(TX) as readings:
            wand.notify(TX, b"one")
            wand.notify(TX, b"two")
            assert await readings.get(timeout=1) == b"one"
            wand.disconnect()
            assert [data async for data in readings] == [b"two"]
        assert isinstance(conn.disconnect_error, ConnectionFailed)
        with pytest.raises(NotConnected):
            await conn.read(RX)


async def test_subscribe_timeout():
    async with Central(FakeBackend([make_wand()], latency=0.05)) as central:
        conn = await central.connect("AA:BB:CC:DD:EE:FF")
        with pytest.raises(TimeoutError):
            async with conn.subscribe(TX, timeout=0.01):
                pass


async def test_duplicate_uuid_needs_a_service():
    wand = make_wand()
    wand.add_service(0x180F).add_characteristic(RX, Properties.READ, b"other")
    async with Central(FakeBackend([wand])) as central:
        conn = await central.connect("AA:BB:CC:DD:EE:FF")
        with pytest.raises(AttributeNotFound):
            conn.characteristic(RX)
        assert await conn.read(conn.characteristic(RX, service=0x180F)) == b"other"


async def test_pair_and_unpair():
    wand = make_wand()
    async with Central(FakeBackend([wand])) as central:
        conn = await central.connect(wand.identifier, pair=True)
        assert wand.paired
        await conn.unpair()
        assert not wand.paired
        assert not conn.is_connected
        assert conn.disconnect_error is None


async def test_lookup_by_handle():
    async with Central(FakeBackend([make_wand()])) as central:
        conn = await central.connect("AA:BB:CC:DD:EE:FF")
        rx = conn.characteristic(RX)
        cccd = conn.characteristic(TX).descriptor(0x2902)
        assert conn.service_by_handle(rx.service.handle) is rx.service
        assert conn.characteristic_by_handle(rx.handle) is rx
        assert conn.descriptor_by_handle(cccd.handle) is cccd
        with pytest.raises(AttributeNotFound):
            conn.characteristic_by_handle(cccd.handle)


def test_att_error_code_accepts_unnamed_codes():
    error = GattError("Writing", AttErrorCode(0x80))
    assert error.status == 0x80
    assert str(error) == "Writing (ATT error 0x80, application error 0x80)"


def test_advertisement_native_is_not_compared_or_shown():
    wand = make_wand()
    adv = wand.advertisement()
    assert adv.native is wand
    assert adv == dataclasses.replace(adv, native=None)
    assert "native" not in repr(adv)


async def test_scans_share_one_backend_scan():
    uart = FakePeripheral("AA:BB:CC:DD:EE:FF", service_uuids=[SERVICE])
    battery = FakePeripheral("11:22:33:44:55:66", service_uuids=[0x180F])
    backend = FakeBackend([uart, battery])
    async with Central(backend) as central:
        async with central.scan(
            service_uuids=[SERVICE], passive=True, timeout=2
        ) as filtered:
            async with central.scan(timeout=2) as everything:
                # Restarted unfiltered, and active since one scan is.
                assert (backend.scan_uuids, backend.passive) == (frozenset(), False)
                seen = set()
                async for adv in everything:
                    seen.add(adv.identifier)
                    if len(seen) == 2:
                        break
            assert (backend.scan_uuids, backend.passive) == (
                {normalize_uuid(SERVICE)},
                True,
            )
            # Nothing from the unfiltered scan got through the filter.
            assert {(await anext(filtered)).identifier for _ in range(5)} == {
                uart.identifier
            }
        assert not backend.scanning


async def test_discover_returns_latest_advertisement_per_peripheral():
    uart = FakePeripheral("AA:BB:CC:DD:EE:FF", rssi=-70)
    battery = FakePeripheral("11:22:33:44:55:66")
    async with Central(FakeBackend([uart, battery])) as central:
        asyncio.get_running_loop().call_later(0.05, setattr, uart, "rssi", -40)
        found = await central.discover(timeout=0.2)
    assert sorted(found) == [battery.identifier, uart.identifier]
    assert found[uart.identifier].rssi == -40
