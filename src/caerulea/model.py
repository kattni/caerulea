"""Plain data describing advertisements and a connected peripheral's GATT table."""

from __future__ import annotations

import enum
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from .errors import AttributeNotFound
from .uuids import UUIDLike, describe_uuid, normalize_uuid


class Properties(enum.IntFlag):
    """Characteristic properties. The values are the ones in the Bluetooth spec,
    which CoreBluetooth, Android, BlueZ and WinRT all use."""

    BROADCAST = 0x01
    READ = 0x02
    WRITE_WITHOUT_RESPONSE = 0x04
    WRITE = 0x08
    NOTIFY = 0x10
    INDICATE = 0x20
    AUTHENTICATED_SIGNED_WRITES = 0x40
    EXTENDED_PROPERTIES = 0x80

    def describe(self) -> str:
        return ", ".join(
            p.name.lower().replace("_", "-") for p in Properties if p in self
        )


@dataclass(frozen=True)
class Advertisement:
    """One advertising report from a peripheral.

    `identifier` is what the platform uses to address the peripheral: a MAC
    address on Android, Linux and Windows, and a per-host UUID on Apple
    platforms, where MAC addresses are hidden.

    `native` is what the platform reported, for anything caerulea doesn't
    decode. It isn't part of equality or the repr. Its type depends on the
    backend, and may change between releases:

    * BlueZ: a `(path, properties)` tuple: the D-Bus object path of the
      `org.bluez.Device1`, and a copy of its properties when this was reported.
    * WinRT: the `BluetoothLEAdvertisementReceivedEventArgs` of this packet.
      Scan responses are merged with the advertisement they answer, so some
      fields may have come from the other packet.
    * CoreBluetooth: a `(CBPeripheral, NSDictionary)` tuple: the peripheral and
      its advertisement data.
    * Android: the `android.bluetooth.le.ScanResult`.
    * The fake backend: the `FakePeripheral`.
    """

    identifier: str
    name: str | None = None
    rssi: int | None = None
    service_uuids: tuple[UUID, ...] = ()
    manufacturer_data: dict[int, bytes] = field(default_factory=dict)
    service_data: dict[UUID, bytes] = field(default_factory=dict)
    tx_power: int | None = None
    connectable: bool | None = None
    native: Any = field(default=None, repr=False, compare=False)


def _find(items, uuid: UUIDLike, kind: str, where: str):
    wanted = normalize_uuid(uuid)
    matches = [item for item in items if item.uuid == wanted]
    if not matches:
        raise AttributeNotFound(f"No {kind} {describe_uuid(wanted)} {where}")
    if len(matches) > 1:
        raise AttributeNotFound(
            f"{len(matches)} {kind}s are {describe_uuid(wanted)} {where}; pass the "
            f"{kind} object instead of its UUID"
        )
    return matches[0]


# GATT objects compare by identity: a peripheral may legitimately expose two
# characteristics with the same UUID. `native` is the backend's own object.
#
# `handle` is unique among a connection's services, characteristics or
# descriptors. On BlueZ and WinRT it is the ATT handle. CoreBluetooth hides
# ATT handles, so the CoreBluetooth backend numbers attributes in discovery
# order. Android exposes instance IDs for services and characteristics, which
# aren't documented to be ATT handles, and the Android backend numbers each
# characteristic's descriptors after it. On those two platforms, don't expect a
# handle to match the peripheral's ATT handle.


@dataclass(eq=False)
class Descriptor:
    uuid: UUID
    handle: int
    characteristic: Characteristic = field(repr=False)
    native: Any = field(default=None, repr=False)


@dataclass(eq=False)
class Characteristic:
    uuid: UUID
    handle: int
    properties: Properties
    service: Service = field(repr=False)
    descriptors: list[Descriptor] = field(default_factory=list, repr=False)
    native: Any = field(default=None, repr=False)

    def descriptor(self, uuid: UUIDLike) -> Descriptor:
        return _find(
            self.descriptors, uuid, "descriptor", f"on {describe_uuid(self.uuid)}"
        )


@dataclass(eq=False)
class Service:
    uuid: UUID
    handle: int
    primary: bool = True
    characteristics: list[Characteristic] = field(default_factory=list, repr=False)
    native: Any = field(default=None, repr=False)

    def characteristic(self, uuid: UUIDLike) -> Characteristic:
        return _find(
            self.characteristics,
            uuid,
            "characteristic",
            f"in {describe_uuid(self.uuid)}",
        )
