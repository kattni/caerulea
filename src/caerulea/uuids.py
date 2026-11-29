"""Bluetooth UUID helpers.

Every UUID that crosses the public API is a full 128-bit `uuid.UUID`. Anywhere a
UUID is accepted you may also pass a 16- or 32-bit SIG-assigned number (`0x2902`)
or a string in short (`"2902"`, `"0x2902"`) or full form.
"""

from __future__ import annotations

import uuid
from typing import TypeAlias

UUIDLike: TypeAlias = "uuid.UUID | str | int"

BASE_UUID = uuid.UUID("00000000-0000-1000-8000-00805f9b34fb")
_BASE_MASK = (1 << 96) - 1


def normalize_uuid(value: UUIDLike) -> uuid.UUID:
    """Return `value` as a full 128-bit UUID."""
    if isinstance(value, uuid.UUID):
        return value
    if isinstance(value, bool):
        raise TypeError(f"Not a UUID: {value!r}")
    if isinstance(value, int):
        if not 0 <= value <= 0xFFFFFFFF:
            raise ValueError(f"Short UUIDs are 16 or 32 bits, got {value:#x}")
        return uuid.UUID(int=(value << 96) | BASE_UUID.int)
    if isinstance(value, str):
        text = value.strip().lower()
        text = text.removeprefix("0x")
        if len(text) in (4, 8):
            try:
                return normalize_uuid(int(text, 16))
            except ValueError:
                pass
        return uuid.UUID(text)
    raise TypeError(f"Not a UUID: {value!r}")


def short_uuid(value: UUIDLike) -> int | None:
    """Return the 16/32-bit number of a SIG-based UUID, or None for vendor UUIDs."""
    full = normalize_uuid(value)
    if full.int & _BASE_MASK != BASE_UUID.int:
        return None
    return full.int >> 96


def format_uuid(value: UUIDLike) -> str:
    """A compact display form: `0x2902` for SIG UUIDs, the full string otherwise."""
    short = short_uuid(value)
    if short is None:
        return str(normalize_uuid(value))
    return f"0x{short:04x}" if short <= 0xFFFF else f"0x{short:08x}"


# A few well-known names, for display only.
KNOWN = {
    normalize_uuid(k): v
    for k, v in {
        0x1800: "Generic Access",
        0x1801: "Generic Attribute",
        0x180A: "Device Information",
        0x180F: "Battery",
        0x1809: "Health Thermometer",
        0x2A00: "Device Name",
        0x2A01: "Appearance",
        0x2A05: "Service Changed",
        0x2A19: "Battery Level",
        0x2A1C: "Temperature Measurement",
        0x2A23: "System ID",
        0x2A24: "Model Number",
        0x2A25: "Serial Number",
        0x2A26: "Firmware Revision",
        0x2A27: "Hardware Revision",
        0x2A28: "Software Revision",
        0x2A29: "Manufacturer Name",
        0x2900: "Characteristic Extended Properties",
        0x2901: "Characteristic User Description",
        0x2902: "Client Characteristic Configuration",
        0x2904: "Characteristic Presentation Format",
        "6e400001-b5a3-f393-e0a9-e50e24dcca9e": "Nordic UART Service",
        "6e400002-b5a3-f393-e0a9-e50e24dcca9e": "Nordic UART RX (write)",
        "6e400003-b5a3-f393-e0a9-e50e24dcca9e": "Nordic UART TX (notify)",
    }.items()
}

CCCD = normalize_uuid(0x2902)
GENERIC_ATTRIBUTE = normalize_uuid(0x1801)


def describe_uuid(value: UUIDLike) -> str:
    """`format_uuid()` plus a well-known name when there is one."""
    full = normalize_uuid(value)
    name = KNOWN.get(full)
    return f"{format_uuid(full)} ({name})" if name else format_uuid(full)
