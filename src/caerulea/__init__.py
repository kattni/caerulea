"""caerulea: an asyncio Bluetooth Low Energy central library."""

from importlib.metadata import version as _version

from .central import Central, Connection, Scanner, Subscription
from .errors import (
    AdapterUnavailable,
    AttErrorCode,
    AttributeNotFound,
    BluetoothError,
    BondLost,
    ConnectionFailed,
    DeviceNotFound,
    GattError,
    NotConnected,
    PairingFailed,
    PermissionDenied,
)
from .model import Advertisement, Characteristic, Descriptor, Properties, Service
from .uuids import describe_uuid, format_uuid, normalize_uuid, short_uuid

__version__ = _version("caerulea")

__all__ = [
    "AdapterUnavailable",
    "Advertisement",
    "AttErrorCode",
    "AttributeNotFound",
    "BluetoothError",
    "BondLost",
    "Central",
    "Characteristic",
    "Connection",
    "ConnectionFailed",
    "Descriptor",
    "DeviceNotFound",
    "GattError",
    "NotConnected",
    "PairingFailed",
    "PermissionDenied",
    "Properties",
    "Scanner",
    "Service",
    "Subscription",
    "describe_uuid",
    "format_uuid",
    "normalize_uuid",
    "short_uuid",
]
