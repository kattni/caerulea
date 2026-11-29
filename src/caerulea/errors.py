"""Exceptions raised by caerulea.

Timeouts raise the built-in `TimeoutError`, never a subclass of `BluetoothError`.
"""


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


class NotConnected(BluetoothError):
    """The connection is closed. `__cause__` holds the disconnect reason, if any."""


class GattError(BluetoothError):
    """The peripheral or the OS stack rejected a GATT operation."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(
            message if status is None else f"{message} (status {status:#04x})"
        )
        self.status = status


class AttributeNotFound(BluetoothError, LookupError):
    """No service, characteristic or descriptor matched, or more than one did."""
