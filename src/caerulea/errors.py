"""Exceptions raised by caerulea.

Timeouts raise the built-in `TimeoutError`, never a subclass of `BluetoothError`.
"""

from __future__ import annotations

import enum


class BluetoothError(Exception):
    """Base class for every Bluetooth failure."""


class AdapterUnavailable(BluetoothError):
    """There is no usable adapter: none present, unsupported, or turned off."""


class PermissionDenied(BluetoothError):
    """The OS or the user refused this app access to Bluetooth."""


class DeviceNotFound(BluetoothError):
    """No peripheral matched before the scan ended."""


class ConnectionFailed(BluetoothError):
    """The connection attempt was refused or dropped before it was usable."""


class PairingFailed(BluetoothError):
    """Pairing was refused, cancelled, or failed."""


class BondLost(PairingFailed):
    """The peripheral no longer has the pairing this device kept for it, as
    after the peripheral is reset. Remove the pairing from this device, in
    Bluetooth settings, if it's still listed there, then pair again."""


class NotConnected(BluetoothError):
    """The connection is closed. `__cause__` holds the disconnect reason, if any."""


class AttErrorCode(enum.IntEnum):
    """The error codes a peripheral can send in an ATT Error Response.

    These are defined in the Bluetooth Core Specification, Vol 3, Part F,
    3.4.1.1, and the Core Specification Supplement, Part B. Codes without a
    name here, such as the application errors 0x80 to 0x9F, are still
    accepted: `AttErrorCode(0x80)` is a member named `APPLICATION_ERROR_0x80`.
    """

    INVALID_HANDLE = 0x01
    READ_NOT_PERMITTED = 0x02
    WRITE_NOT_PERMITTED = 0x03
    INVALID_PDU = 0x04
    INSUFFICIENT_AUTHENTICATION = 0x05
    REQUEST_NOT_SUPPORTED = 0x06
    INVALID_OFFSET = 0x07
    INSUFFICIENT_AUTHORIZATION = 0x08
    PREPARE_QUEUE_FULL = 0x09
    ATTRIBUTE_NOT_FOUND = 0x0A
    ATTRIBUTE_NOT_LONG = 0x0B
    INSUFFICIENT_ENCRYPTION_KEY_SIZE = 0x0C
    INVALID_ATTRIBUTE_VALUE_LENGTH = 0x0D
    UNLIKELY_ERROR = 0x0E
    INSUFFICIENT_ENCRYPTION = 0x0F
    UNSUPPORTED_GROUP_TYPE = 0x10
    INSUFFICIENT_RESOURCES = 0x11
    DATABASE_OUT_OF_SYNC = 0x12
    VALUE_NOT_ALLOWED = 0x13
    WRITE_REQUEST_REJECTED = 0xFC
    CCCD_IMPROPERLY_CONFIGURED = 0xFD
    PROCEDURE_ALREADY_IN_PROGRESS = 0xFE
    OUT_OF_RANGE = 0xFF

    @classmethod
    def _missing_(cls, value: object) -> AttErrorCode | None:
        # Any one-byte code is valid on the wire, so make a member for it.
        if not isinstance(value, int) or not 0 <= value <= 0xFF:
            return None
        kind = "APPLICATION_ERROR" if 0x80 <= value <= 0x9F else "RESERVED"
        member = int.__new__(cls, value)
        member._value_ = value
        member._name_ = f"{kind}_{value:#04x}"
        return member


class GattError(BluetoothError):
    """The peripheral or the OS stack rejected a GATT operation.

    `status` is the platform's reason code, or None if it gave none. When the
    platform says the peripheral answered with an ATT error, as BlueZ, WinRT
    and CoreBluetooth do, `status` is an `AttErrorCode`. Otherwise it is a
    plain `int` in the platform's own numbering. Android's GATT status codes
    are always left as `int`: they mix ATT errors with failures of Android's
    own stack, such as 133 (`GATT_ERROR`), which reuse numbers from the ATT
    application error range. `AttErrorCode` is an `IntEnum`, so `status` still
    compares equal to the plain number either way.
    """

    def __init__(self, message: str, status: int | None = None):
        if isinstance(status, AttErrorCode):
            reason = status.name.lower().replace("_", " ")
            message = f"{message} (ATT error {status:#04x}, {reason})"
        elif status is not None:
            message = f"{message} (status {status:#04x})"
        super().__init__(message)
        self.status = status


class AttributeNotFound(BluetoothError, LookupError):
    """No service, characteristic or descriptor matched, or more than one did."""
