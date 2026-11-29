"""BlueZ backend for Linux. It talks to bluetoothd over the D-Bus system bus
with dbus-fast.

dbus-fast reads the bus on the event loop and runs message handlers there, so
BlueZ's signals already arrive on the loop thread and nothing needs `post()`.
A handler runs as soon as its message is read, before the coroutine awaiting
a later reply resumes. bluetoothd sends its messages in order, so signals and
replies are seen here in the order BlueZ sent them.

BlueZ doesn't pass advertising packets on. It keeps an `org.bluez.Device1`
object for each peripheral and updates its properties, so each advertisement
here is built from those properties whenever an advertising one changes. The
discovery filter turns on `DuplicateData`, and its RSSI floor of -127 dBm
turns off BlueZ's 8 dBm RSSI change threshold (see `device_found_cb()` in
BlueZ's `src/adapter.c`). Even so, the controller's own duplicate filtering
may hide some repeated packets. `BlueZBackend(discovery_filter=...)` adds
BlueZ's other filters.

A passive scan registers an `org.bluez.AdvertisementMonitor1` instead of
starting discovery, as bleak does. BlueZ's monitors match advertisements
against "or-patterns" and can't match everything, so passive scanning needs
`BlueZBackend(or_patterns=...)`. BlueZ reports what a monitor matches through
the same `Device1` properties, but without `DuplicateData`, so expect a report
when what a peripheral advertises changes rather than for every packet.

Notifications and read results both arrive as changes to a characteristic's
`Value` property, and BlueZ emits the change for a read just before it replies
(see `chrc_read_cb()` in `src/gatt-client.c`). While a read of a
characteristic is in flight, its `Value` changes are held back. When the read
returns, one held value equal to the result is dropped as the read's echo and
the rest are delivered as notifications.

With `acquire_notify=True`, subscribing uses `AcquireNotify` instead of
`StartNotify`. BlueZ then sends that characteristic's notifications down a
socket of its own, one per packet, and leaves `Value` alone (see
`notify_io_cb()` in `src/gatt-client.c`), so only reads change it. Closing the
socket unsubscribes, and BlueZ closes its end when the peripheral disconnects.

Peripherals are identified by MAC address. BlueZ only connects to a
peripheral it knows, which in practice means one it has seen in a scan, so
`connect()` raises `UnknownDevice` for any other and the core scans for it.

The user needs permission to talk to `org.bluez` on the system bus. Most
distributions allow it by default; some limit it to the `bluetooth` group.

Pairing uses whatever pairing agent is registered with BlueZ, such as the
desktop's, to ask the user for a passkey or confirmation. With none, BlueZ can
only pair in ways that need no input ("Just Works"). Unpairing removes the
device from BlueZ, which then forgets it until a scan finds it again.
"""

from __future__ import annotations

import asyncio
import functools
import itertools
import logging
import os
import re
import select
import socket
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass
from typing import Annotated, NamedTuple
from uuid import UUID

from dbus_fast import (
    BusType,
    Message,
    MessageType,
    PropertyAccess,
    Variant,
    unpack_variants,
)
from dbus_fast.aio import MessageBus
from dbus_fast.annotations import DBusObjectPath, DBusSignature, DBusStr
from dbus_fast.service import ServiceInterface, dbus_method, dbus_property

from ..errors import (
    AdapterUnavailable,
    AttErrorCode,
    BluetoothError,
    ConnectionFailed,
    DeviceNotFound,
    GattError,
    NotConnected,
    PairingFailed,
    PermissionDenied,
)
from ..model import Advertisement, Characteristic, Descriptor, Properties, Service
from ..uuids import CCCD, describe_uuid, normalize_uuid
from .base import Backend, BackendConnection, ConnectionEvents, UnknownDevice

log = logging.getLogger("caerulea.bluez")

BLUEZ = "org.bluez"
ADAPTER = "org.bluez.Adapter1"
DEVICE = "org.bluez.Device1"
GATT_SERVICE = "org.bluez.GattService1"
GATT_CHARACTERISTIC = "org.bluez.GattCharacteristic1"
GATT_DESCRIPTOR = "org.bluez.GattDescriptor1"
ADVERTISEMENT_MONITOR = "org.bluez.AdvertisementMonitor1"
ADVERTISEMENT_MONITOR_MANAGER = "org.bluez.AdvertisementMonitorManager1"
DBUS = "org.freedesktop.DBus"
OBJECT_MANAGER = "org.freedesktop.DBus.ObjectManager"
PROPERTIES = "org.freedesktop.DBus.Properties"

MATCH_RULES = [
    f"type='signal',sender='{BLUEZ}',interface='{OBJECT_MANAGER}',path='/'",
    (
        f"type='signal',sender='{BLUEZ}',interface='{PROPERTIES}',"
        "member='PropertiesChanged',path_namespace='/org/bluez'"
    ),
    f"type='signal',sender='{BLUEZ}',interface='{DEVICE}',member='Disconnected'",
    f"type='signal',sender='{DBUS}',interface='{DBUS}',member='NameOwnerChanged',arg0='{BLUEZ}'",
]

NOT_CONNECTED = frozenset({"org.bluez.Error.NotConnected"})

ADDRESS = re.compile(r"^([0-9A-F]{2}:){5}[0-9A-F]{2}$")

FLAGS = {
    "broadcast": Properties.BROADCAST,
    "read": Properties.READ,
    "write-without-response": Properties.WRITE_WITHOUT_RESPONSE,
    "write": Properties.WRITE,
    "notify": Properties.NOTIFY,
    "indicate": Properties.INDICATE,
    "authenticated-signed-writes": Properties.AUTHENTICATED_SIGNED_WRITES,
    "extended-properties": Properties.EXTENDED_PROPERTIES,
}

#: Device1 properties that change when an advertising packet arrives.
ADVERTISING = frozenset(
    {"RSSI", "TxPower", "Name", "UUIDs", "ManufacturerData", "ServiceData"}
)

#: Bytes read per notification from an `AcquireNotify` socket: more than the
#: largest ATT MTU allows.
NOTIFICATION_BUFFER = 1024


def _att_status(text: str) -> AttErrorCode | None:
    """The ATT error code in a BlueZ error message, where there is one. See
    `create_gatt_dbus_error()` in BlueZ's `src/gatt-client.c`."""
    if match := re.search(r"ATT error: 0x([0-9a-f]{2})", text, re.IGNORECASE):
        return AttErrorCode(int(match[1], 16))
    return {
        "Read not permitted": AttErrorCode.READ_NOT_PERMITTED,
        "Write not permitted": AttErrorCode.WRITE_NOT_PERMITTED,
    }.get(text)


def _translate(
    name: str, text: str, what: str, error: type[BluetoothError]
) -> BluetoothError:
    """Turn a D-Bus error reply into a caerulea exception."""
    if name == "org.freedesktop.DBus.Error.AccessDenied":
        return PermissionDenied(
            f"{what}: D-Bus refused access to BlueZ ({text}). On some distributions "
            "the user must be in the 'bluetooth' group."
        )
    if name in (
        "org.freedesktop.DBus.Error.ServiceUnknown",
        "org.freedesktop.DBus.Error.NameHasNoOwner",
    ):
        return AdapterUnavailable(f"{what}: bluetoothd isn't running")
    if name == "org.bluez.Error.NotReady":
        return AdapterUnavailable(f"{what}: the Bluetooth adapter isn't ready ({text})")
    if error is GattError:
        return GattError(f"{what}: {text}", _att_status(text))
    return error(f"{what}: {text}")


def _properties(flags: Collection[str]) -> Properties:
    result = Properties(0)
    for flag in flags:
        result |= FLAGS.get(flag, 0)
    return result


def _handle(path: str, props: dict) -> int:
    """The ATT handle: BlueZ's `Handle` property, or where that is missing, the
    hex suffix BlueZ puts on each object path (`service000a`, `char000b`)."""
    return props.get("Handle") or int(path[-4:], 16)


def _hung_up(sock: socket.socket) -> bool:
    poll = select.poll()
    poll.register(sock, select.POLLHUP)
    return bool(poll.poll(0))


def _close_fds(call: asyncio.Future) -> None:
    """Close the file descriptors from an abandoned `_call(fds=True)`."""
    if not call.cancelled() and call.exception() is None:
        for fd in call.result():
            os.close(fd)


def _advertisement(path: str, props: dict) -> Advertisement:
    return Advertisement(
        identifier=props["Address"],
        name=props.get("Name"),
        rssi=props.get("RSSI"),
        service_uuids=tuple(normalize_uuid(u) for u in props.get("UUIDs", ())),
        manufacturer_data={
            k: bytes(v) for k, v in props.get("ManufacturerData", {}).items()
        },
        service_data={
            normalize_uuid(k): bytes(v) for k, v in props.get("ServiceData", {}).items()
        },
        tx_power=props.get("TxPower"),
        connectable=props.get("Connectable"),
        native=(path, dict(props)),
    )


class OrPattern(NamedTuple):
    """A pattern for BlueZ's advertisement monitors, which passive scans use.
    An advertisement matches if it has an AD structure of type `ad_type`
    whose data holds `content` at `start_position`. For example,
    `OrPattern(0, 0xFF, b"\\x59\\x00")` matches manufacturer data from Nordic
    Semiconductor (company ID 0x0059, little-endian).

    See `Patterns` in BlueZ's `doc/org.bluez.AdvertisementMonitor.rst`."""

    start_position: int
    ad_type: int
    content: bytes


@dataclass(frozen=True)
class DiscoveryFilter:
    """BlueZ discovery filters for active scans, passed to
    `org.bluez.Adapter1.SetDiscoveryFilter`. Leave a field as None to leave
    the filter off. BlueZ merges the filters of every program that scans, so
    another program may widen what is reported.

    See `SetDiscoveryFilter` in BlueZ's `doc/org.bluez.Adapter.rst`."""

    #: Report only peripherals heard at this RSSI (dBm) or stronger.
    rssi: int | None = None
    #: Report only peripherals whose path loss (advertised TX power minus
    #: RSSI, in dB) is at most this. Peripherals that don't advertise their TX
    #: power aren't reported. BlueZ won't take both `rssi` and `pathloss`.
    pathloss: int | None = None
    #: Report only peripherals whose address or name starts with this.
    pattern: str | None = None
    #: Make the adapter discoverable while scanning.
    discoverable: bool | None = None

    def __post_init__(self) -> None:
        if self.rssi is not None and self.pathloss is not None:
            raise ValueError("BlueZ takes an rssi or a pathloss filter, not both")


class _AdvertisementMonitor(ServiceInterface):
    """The `org.bluez.AdvertisementMonitor1` a passive scan exports. BlueZ
    reports matching advertisements through `Device1` properties, as in an
    active scan, so all this does besides describe the patterns is report
    when BlueZ drops it."""

    def __init__(
        self,
        patterns: Iterable[OrPattern],
        released: Callable[[_AdvertisementMonitor], None],
    ) -> None:
        super().__init__(ADVERTISEMENT_MONITOR)
        self._patterns = [
            (p.start_position, p.ad_type, bytes(p.content))
            for p in map(OrPattern._make, patterns)
        ]
        self._released = released

    # No `-> None` on these: under `from __future__ import annotations`,
    # dbus-fast reads the string "None" as the value None, not "no reply".

    @dbus_method()
    def Release(self):
        log.debug("BlueZ released the advertisement monitor")
        self._released(self)

    @dbus_method()
    def Activate(self):
        log.debug("BlueZ activated the advertisement monitor")

    @dbus_method()
    def DeviceFound(self, device: DBusObjectPath):
        pass

    @dbus_method()
    def DeviceLost(self, device: DBusObjectPath):
        pass

    @dbus_property(PropertyAccess.READ)
    def Type(self) -> DBusStr:
        return "or_patterns"  # The only type BlueZ has.

    @dbus_property(PropertyAccess.READ)
    def Patterns(
        self,
    ) -> Annotated[list[tuple[int, int, bytes]], DBusSignature("a(yyay)")]:
        return self._patterns


class BlueZBackend(Backend):
    name = "bluez"

    def __init__(
        self,
        adapter: str | None = None,
        *,
        acquire_notify: bool = False,
        discovery_filter: DiscoveryFilter | None = None,
        or_patterns: Iterable[OrPattern] = (),
    ):
        """`adapter` names the adapter to use, such as `"hci1"`. By default
        the first one BlueZ lists is used.

        `acquire_notify=True` subscribes with BlueZ's `AcquireNotify`, which
        sends each characteristic's notifications down a socket of its own,
        rather than `StartNotify`, which sends each one as a D-Bus signal.
        That costs less at high notification rates, and notifications that
        arrive during a read aren't held back until it ends. Some devices have
        trouble with it, though, so it's off by default. Characteristics that
        can only indicate, and BlueZ versions without `AcquireNotify`, use
        `StartNotify` regardless.

        `discovery_filter` adds BlueZ's discovery filters to active scans.
        `or_patterns` are what passive scans report: advertisements matching
        any one of them. Passive scans need at least one. Changes to either
        attribute apply from the next scan start."""
        super().__init__()
        self.adapter = adapter
        self.acquire_notify = acquire_notify
        self.discovery_filter = discovery_filter
        self.or_patterns = list(or_patterns)
        self._bus: MessageBus | None = None
        self._adapter_path: str | None = None
        #: Whether the adapter offers advertisement monitors.
        self._monitors = False
        self._monitor: _AdvertisementMonitor | None = None
        self._monitor_path = ""
        self._monitor_ids = itertools.count(1)
        #: Why the adapter can't be used right now, or None if it can.
        self._unavailable: str | None = "The BlueZ backend isn't open"
        #: Device1 properties by object path, kept current from signals.
        self._devices: dict[str, dict] = {}
        self._connections: dict[str, _Connection] = {}
        self._scanning = False
        self._scan_uuids: set[UUID] = set()
        self._tasks: set[asyncio.Task] = set()

    async def open(self) -> None:
        try:
            # AcquireNotify replies with a file descriptor.
            bus = await MessageBus(
                bus_type=BusType.SYSTEM, negotiate_unix_fd=self.acquire_notify
            ).connect()
        except PermissionError as exc:
            raise PermissionDenied(
                f"Couldn't connect to the D-Bus system bus: {exc}"
            ) from exc
        except Exception as exc:
            raise AdapterUnavailable(
                f"Couldn't connect to the D-Bus system bus: {exc}"
            ) from exc
        self._bus = bus
        bus.add_message_handler(self._on_message)
        watch = asyncio.ensure_future(bus.wait_for_disconnect())
        watch.add_done_callback(functools.partial(self._bus_closed, bus))
        try:
            for rule in MATCH_RULES:
                await self._call(
                    "/org/freedesktop/DBus",
                    DBUS,
                    "AddMatch",
                    "s",
                    [rule],
                    destination=DBUS,
                    what="Couldn't subscribe to BlueZ signals",
                    error=AdapterUnavailable,
                )
            objects = await self._managed_objects(
                "Couldn't list Bluetooth adapters", AdapterUnavailable
            )
            adapters = sorted(
                p for p, interfaces in objects.items() if ADAPTER in interfaces
            )
            if self.adapter is not None:
                path = f"/org/bluez/{self.adapter}"
                if path not in adapters:
                    found = ", ".join(p.rsplit("/", 1)[1] for p in adapters) or "none"
                    raise AdapterUnavailable(
                        f"There's no Bluetooth adapter {self.adapter} (found: {found})"
                    )
            elif adapters:
                path = adapters[0]
            else:
                raise AdapterUnavailable("This computer has no Bluetooth adapter")
            self._adapter_path = path
            self._monitors = ADVERTISEMENT_MONITOR_MANAGER in objects[path]
            self._devices = {
                p: interfaces[DEVICE]
                for p, interfaces in objects.items()
                if DEVICE in interfaces and p.startswith(path + "/")
            }
            self._unavailable = (
                None
                if objects[path][ADAPTER].get("Powered")
                else "Bluetooth is turned off"
            )
            self._check_adapter()
        except BaseException:
            self._bus = None
            bus.disconnect()
            raise

    async def close(self) -> None:
        self._scanning = False
        self._monitor = None
        self._unavailable = "The BlueZ backend is closed"
        # Any left are ones the core gave up waiting for.
        for conn in list(self._connections.values()):
            conn._lost(None)
        if self._bus is not None:
            bus, self._bus = self._bus, None
            # bluetoothd ends this client's discovery and notify sessions.
            bus.disconnect()

    def _check_adapter(self) -> None:
        if self._unavailable is not None:
            raise AdapterUnavailable(self._unavailable)

    def _spawn(self, coro) -> None:
        """Run `coro` in the background. It must handle its own errors."""
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # D-Bus calls.

    async def _call(
        self,
        path: str,
        interface: str,
        member: str,
        signature: str = "",
        body: Sequence = (),
        *,
        what: str,
        error: type[BluetoothError] = BluetoothError,
        allow: Collection[str] = (),
        destination: str = BLUEZ,
        fds: bool = False,
    ) -> list:
        """Call a method and return the reply's body, or with `fds=True`, the
        Unix file descriptors that came with it. Error replies raise `error`,
        translated by `_translate()`, except those named in `allow`, which
        return an empty list."""
        bus = self._bus
        if bus is None:
            raise error(f"{what}: the BlueZ backend is closed")
        msg = Message(
            destination=destination,
            path=path,
            interface=interface,
            member=member,
            signature=signature,
            body=list(body),
        )
        try:
            reply = await bus.call(msg)
        except Exception as exc:  # Usually the bus connection closing.
            raise error(f"{what}: the D-Bus call failed ({exc!r})") from exc
        if reply is None:  # dbus-fast's answer when the bus closed cleanly.
            raise error(f"{what}: the D-Bus connection closed")
        if reply.message_type == MessageType.ERROR:
            if reply.error_name in allow:
                return []
            text = (
                reply.body[0]
                if reply.body and isinstance(reply.body[0], str)
                else reply.error_name
            )
            raise _translate(reply.error_name, text, what, error)
        return reply.unix_fds if fds else reply.body

    async def _managed_objects(
        self, what: str, error: type[BluetoothError]
    ) -> dict[str, dict[str, dict]]:
        body = await self._call(
            "/", OBJECT_MANAGER, "GetManagedObjects", what=what, error=error
        )
        return unpack_variants(body[0])

    # Signals, which dbus-fast delivers on the loop thread.

    def _on_message(self, msg: Message) -> None:
        # Return None so dbus-fast still passes replies to their callers.
        if msg.message_type != MessageType.SIGNAL:
            return
        try:
            self._on_signal(msg)
        except Exception:
            log.exception(
                "Error handling %s.%s on %s", msg.interface, msg.member, msg.path
            )
        return

    def _on_signal(self, msg: Message) -> None:
        interface, member, path = msg.interface, msg.member, msg.path
        if interface == PROPERTIES and member == "PropertiesChanged":
            target, changed, invalidated = msg.body
            changed = unpack_variants(changed)
            if target == GATT_CHARACTERISTIC:
                conn = self._connections.get(path.partition("/service")[0])
                if conn is not None:
                    conn._characteristic_changed(path, changed)
            elif target == DEVICE:
                self._device_changed(path, changed, invalidated)
            elif (
                target == ADAPTER
                and path == self._adapter_path
                and "Powered" in changed
            ):
                if changed["Powered"]:
                    self._unavailable = None
                else:
                    self._adapter_lost("Bluetooth was turned off")
        elif interface == OBJECT_MANAGER and member == "InterfacesAdded":
            path, interfaces = msg.body
            interfaces = unpack_variants(interfaces)
            if DEVICE in interfaces:
                self._device_changed(path, interfaces[DEVICE])
            elif ADAPTER in interfaces and path == self._adapter_path:
                self._monitors = ADVERTISEMENT_MONITOR_MANAGER in interfaces
                self._unavailable = (
                    None
                    if interfaces[ADAPTER].get("Powered")
                    else "Bluetooth is turned off"
                )
        elif interface == OBJECT_MANAGER and member == "InterfacesRemoved":
            path, interfaces = msg.body
            if ADAPTER in interfaces and path == self._adapter_path:
                self._adapter_lost("The Bluetooth adapter was removed")
            elif DEVICE in interfaces:
                self._devices.pop(path, None)
                if (conn := self._connections.get(path)) is not None:
                    conn._lost(
                        None
                        if conn._closing
                        else ConnectionFailed(
                            f"{conn.address} disconnected: BlueZ removed the device"
                        )
                    )
        elif interface == DEVICE and member == "Disconnected":
            # Sent just before Connected becomes false, with the reason.
            if (conn := self._connections.get(path)) is not None:
                conn._disconnect_reason = msg.body[1]
        elif interface == DBUS and member == "NameOwnerChanged":
            name, _, new_owner = msg.body
            if name == BLUEZ and not new_owner:
                self._devices.clear()
                self._adapter_lost("bluetoothd stopped")

    def _device_changed(
        self, path: str, changed: dict, invalidated: Collection[str] = ()
    ) -> None:
        prefix = self._adapter_path
        if prefix is None or not path.startswith(prefix + "/"):
            return
        props = self._devices.setdefault(path, {})
        props.update(changed)
        for name in invalidated:
            props.pop(name, None)
        if (conn := self._connections.get(path)) is not None:
            conn._device_changed(changed)
        # BlueZ drops RSSI when a scan ends, so a device without one hasn't
        # been heard in this scan.
        if (
            self._scanning
            and "RSSI" in props
            and "Address" in props
            and not ADVERTISING.isdisjoint(changed)
        ):
            adv = _advertisement(path, props)
            # Other clients' filters widen what BlueZ reports, so filter here too.
            if not self._scan_uuids or not self._scan_uuids.isdisjoint(
                (*adv.service_uuids, *adv.service_data)
            ):
                self.emit_advertisement(adv)

    def _adapter_lost(self, reason: str) -> None:
        self._unavailable = reason
        error = AdapterUnavailable(reason)
        self.emit_scan_error(error)
        for conn in list(self._connections.values()):
            conn._lost(error)

    def _bus_closed(self, bus: MessageBus, watch: asyncio.Future) -> None:
        if not watch.cancelled():
            watch.exception()  # Retrieve it, so asyncio doesn't warn.
        if self._bus is bus:  # Not closed by close().
            self._bus = None
            self._adapter_lost("Lost the connection to the D-Bus system bus")

    # Scanning.

    def check_scan(self, *, passive: bool) -> None:
        if passive and not self.or_patterns:
            raise BluetoothError(
                "Passive scanning with BlueZ needs at least one or-pattern: "
                "pass BlueZBackend(or_patterns=[...])"
            )
        if passive and not self._monitors:
            raise BluetoothError(
                "Passive scanning needs BlueZ's advertisement monitors, which "
                "this adapter doesn't offer. They need BlueZ 5.56 or later and "
                "Linux 5.10 or later, and some BlueZ versions only offer them "
                "when bluetoothd runs with --experimental."
            )

    async def start_scan(
        self, service_uuids: Sequence[UUID], *, passive: bool = False
    ) -> None:
        self._check_adapter()
        if passive:
            await self._start_monitor(service_uuids)
            return
        scan_filter = {
            "Transport": Variant("s", "le"),
            "DuplicateData": Variant("b", True),
            "RSSI": Variant("n", -127),
        }
        if service_uuids:
            scan_filter["UUIDs"] = Variant("as", [str(u) for u in service_uuids])
        if (extra := self.discovery_filter) is not None:
            if extra.rssi is not None:
                scan_filter["RSSI"] = Variant("n", extra.rssi)
            if extra.pathloss is not None:
                del scan_filter["RSSI"]  # BlueZ refuses both.
                scan_filter["Pathloss"] = Variant("q", extra.pathloss)
            if extra.pattern is not None:
                scan_filter["Pattern"] = Variant("s", extra.pattern)
            if extra.discoverable is not None:
                scan_filter["Discoverable"] = Variant("b", extra.discoverable)
        await self._call(
            self._adapter_path,
            ADAPTER,
            "SetDiscoveryFilter",
            "a{sv}",
            [scan_filter],
            what="Couldn't set the scan filter",
        )
        self._scan_uuids = set(service_uuids)
        self._scanning = (
            True  # Before starting, so nothing found straight away is missed.
        )
        try:
            await self._call(
                self._adapter_path,
                ADAPTER,
                "StartDiscovery",
                what="Couldn't start scanning",
            )
        except BaseException:
            self._scanning = False
            raise

    async def _start_monitor(self, service_uuids: Sequence[UUID]) -> None:
        monitor = _AdvertisementMonitor(self.or_patterns, self._monitor_released)
        path = f"/org/caerulea/monitor{next(self._monitor_ids)}"
        self._scan_uuids = set(service_uuids)
        self._monitor, self._monitor_path = monitor, path
        self._scanning = True
        try:
            # RegisterMonitor takes the root of an object tree. bleak found
            # BlueZ only notices a monitor exported after registering.
            await self._call(
                self._adapter_path,
                ADVERTISEMENT_MONITOR_MANAGER,
                "RegisterMonitor",
                "o",
                [path],
                what="Couldn't start a passive scan",
            )
            self._bus.export(path, monitor)
        except BaseException:
            self._scanning = False
            self._monitor = None
            raise

    def _monitor_released(self, monitor: _AdvertisementMonitor) -> None:
        """BlueZ dropped a monitor. If it's the running scan's, BlueZ wasn't
        asked to: the monitor couldn't be activated, or the adapter went away."""
        if monitor is self._monitor:
            self.emit_scan_error(
                BluetoothError("Scanning stopped: BlueZ dropped the passive scan")
            )

    async def stop_scan(self) -> None:
        if not self._scanning:
            return
        self._scanning = False
        monitor, self._monitor = self._monitor, None
        try:
            if monitor is None:
                await self._call(
                    self._adapter_path,
                    ADAPTER,
                    "StopDiscovery",
                    what="Couldn't stop scanning",
                )
            else:
                if self._bus is not None:
                    self._bus.unexport(self._monitor_path, monitor)
                await self._call(
                    self._adapter_path,
                    ADVERTISEMENT_MONITOR_MANAGER,
                    "UnregisterMonitor",
                    "o",
                    [self._monitor_path],
                    what="Couldn't stop the passive scan",
                )
        except BluetoothError as exc:  # The adapter may have gone away meanwhile.
            log.debug("%s", exc)

    # Connecting.

    async def connected_peripherals(
        self, service_uuids: Sequence[UUID]
    ) -> list[Advertisement]:
        # Once BlueZ has discovered a peripheral's services, its UUIDs include
        # them, so this matches what bleak and CoreBluetooth match.
        self._check_adapter()
        wanted = set(service_uuids)
        return [
            Advertisement(identifier=props["Address"], name=props.get("Name"))
            for props in self._devices.values()
            if "Address" in props
            and props.get("Connected")
            and props.get("ServicesResolved")
            and not wanted.isdisjoint(normalize_uuid(u) for u in props.get("UUIDs", ()))
        ]

    async def connect(
        self,
        identifier: str,
        events: ConnectionEvents,
        pair: bool = False,
        services: Sequence[UUID] | None = None,
    ) -> BackendConnection:
        self._check_adapter()
        address = identifier.upper()
        if not ADDRESS.match(address):
            raise DeviceNotFound(f"{identifier} isn't a Bluetooth address")
        path = f"{self._adapter_path}/dev_{address.replace(':', '_')}"
        if path not in self._devices:
            raise UnknownDevice(f"BlueZ doesn't know {identifier}")
        if path in self._connections:
            raise ConnectionFailed(f"Already connected or connecting to {identifier}")
        conn = _Connection(self, path, address, events, services)
        self._connections[path] = conn
        try:
            await conn.open(pair)
        except BaseException:
            conn._closed = True
            if self._connections.get(path) is conn:
                del self._connections[path]
            # Disconnect also cancels a Connect that BlueZ hasn't finished.
            self._spawn(self._abandon(conn))
            raise
        return conn

    async def _abandon(self, conn: _Connection) -> None:
        try:
            await self._call(
                conn.path,
                DEVICE,
                "Disconnect",
                what=f"Couldn't abandon the connection to {conn.address}",
                allow=NOT_CONNECTED,
            )
        except BluetoothError as exc:
            log.debug("%s", exc)


class _ReadHold:
    """`Value` changes held back while reads of one characteristic are in flight."""

    __slots__ = ("reads", "values")

    def __init__(self) -> None:
        self.reads = 0
        self.values: list[bytes] = []


class _Connection(BackendConnection):
    def __init__(
        self,
        backend: BlueZBackend,
        path: str,
        address: str,
        events: ConnectionEvents,
        services: Sequence[UUID] | None,
    ):
        self.backend = backend
        self.path = path
        self.address = address
        self._events = events
        #: The services to keep. BlueZ always discovers every service.
        self._wanted = None if services is None else set(services)
        #: Resolved when BlueZ has discovered the GATT table; fails if the
        #: connection drops first.
        self._ready: asyncio.Future = backend.loop.create_future()
        self._characteristics: dict[str, Characteristic] = {}
        #: Characteristics that BlueZ offers `AcquireNotify` on.
        self._acquirable: set[str] = set()
        #: `AcquireNotify` sockets by characteristic path.
        self._acquired: dict[str, socket.socket] = {}
        self._holds: dict[str, _ReadHold] = {}
        self._disconnect_reason: str | None = None
        self._closing = False
        self._closed = False
        # Until open() returns, failures surface as its exception rather than
        # as a disconnection.
        self._opened = False
        self.services = []
        self.mtu = 23

    async def open(self, pair: bool) -> None:
        b = self.backend
        if pair:
            await self._pair()  # This connects, if need be.
        # For LE, BlueZ replies once the link is up, before discovering services.
        await b._call(
            self.path,
            DEVICE,
            "Connect",
            what=f"Couldn't connect to {self.address}",
            error=ConnectionFailed,
            allow={"org.bluez.Error.AlreadyConnected"},
        )
        what = f"Couldn't discover services on {self.address}"
        objects = await b._managed_objects(what, ConnectionFailed)
        resolved = bool(
            objects.get(self.path, {}).get(DEVICE, {}).get("ServicesResolved")
        )
        if resolved and not self._ready.done():
            self._ready.set_result(None)
        await self._ready
        if not resolved:
            objects = await b._managed_objects(what, ConnectionFailed)
        self._build(objects)
        if self._closed:
            raise ConnectionFailed(
                f"{self.address} disconnected during service discovery"
            )
        self._opened = True

    def _build(self, objects: dict[str, dict[str, dict]]) -> None:
        def mine(interface: str) -> list[tuple[str, dict]]:
            found = [
                (path, interfaces[interface])
                for path, interfaces in objects.items()
                if interface in interfaces and path.startswith(self.path + "/")
            ]
            return sorted(found, key=lambda item: _handle(*item))

        services: dict[str, Service] = {}
        for path, props in mine(GATT_SERVICE):
            uuid = normalize_uuid(props["UUID"])
            if self._wanted is not None and uuid not in self._wanted:
                continue
            services[path] = Service(
                uuid,
                _handle(path, props),
                bool(props.get("Primary", True)),
                native=path,
            )
        characteristics: dict[str, Characteristic] = {}
        for path, props in mine(GATT_CHARACTERISTIC):
            if "MTU" in props:
                self.mtu = props["MTU"]
            svc = services.get(props.get("Service", path.rpartition("/")[0]))
            if svc is None:
                continue
            ch = Characteristic(
                normalize_uuid(props["UUID"]),
                _handle(path, props),
                _properties(props.get("Flags", ())),
                svc,
                native=path,
            )
            svc.characteristics.append(ch)
            characteristics[path] = ch
            if "NotifyAcquired" in props:
                self._acquirable.add(path)
        for path, props in mine(GATT_DESCRIPTOR):
            ch = characteristics.get(
                props.get("Characteristic", path.rpartition("/")[0])
            )
            if ch is not None:
                ch.descriptors.append(
                    Descriptor(
                        normalize_uuid(props["UUID"]),
                        _handle(path, props),
                        ch,
                        native=path,
                    )
                )
        self.services = list(services.values())
        self._characteristics = characteristics

    # Signals, routed here by the backend.

    def _device_changed(self, changed: dict) -> None:
        if changed.get("ServicesResolved") and not self._ready.done():
            self._ready.set_result(None)
        if changed.get("Connected") is False:
            if self._closing:
                reason = None
            else:
                detail = self._disconnect_reason or "no reason given"
                reason = ConnectionFailed(f"{self.address} disconnected: {detail}")
            self._lost(reason)

    def _characteristic_changed(self, path: str, changed: dict) -> None:
        if "MTU" in changed:
            self.mtu = changed["MTU"]
        if "Value" not in changed or self._closed:
            return
        value = bytes(changed["Value"])
        if (hold := self._holds.get(path)) is not None:
            hold.values.append(value)
        elif (ch := self._characteristics.get(path)) is not None:
            self._events.notification(ch, value)

    def _lost(self, reason: BaseException | None) -> None:
        if self._closed:
            return
        self._closed = True
        self._holds.clear()
        for path in list(self._acquired):
            self._release(path)
        if self.backend._connections.get(self.path) is self:
            del self.backend._connections[self.path]
        if not self._ready.done():
            self._ready.set_exception(
                reason or ConnectionFailed(f"{self.address} disconnected")
            )
            # Retrieved by open(); stop asyncio warning if it isn't.
            self._ready.exception()
        if self._opened:
            self._events.disconnected(reason)

    # GATT operations.

    def _check_open(self) -> None:
        if self._closed:
            raise NotConnected(f"{self.address} is disconnected")

    async def _cached(self, path: str, interface: str) -> bytes:
        """BlueZ's copy of a value, from its `Value` property. It's empty
        until BlueZ has one."""
        body = await self.backend._call(
            path,
            PROPERTIES,
            "Get",
            "ss",
            [interface, "Value"],
            what="Reading the cached value failed",
            error=GattError,
        )
        return bytes(body[0].value)

    async def read(self, characteristic: Characteristic, cached: bool = False) -> bytes:
        self._check_open()
        path = characteristic.native
        if cached and (value := await self._cached(path, GATT_CHARACTERISTIC)):
            return value
        hold = self._holds.setdefault(path, _ReadHold())
        hold.reads += 1
        call = asyncio.ensure_future(
            self.backend._call(
                path,
                GATT_CHARACTERISTIC,
                "ReadValue",
                "a{sv}",
                [{}],
                what="Read failed",
                error=GattError,
            )
        )
        # The hold lasts until BlueZ replies, even if this read is cancelled,
        # since BlueZ still sends the read's Value change.
        call.add_done_callback(functools.partial(self._read_done, path, hold))
        body = await asyncio.shield(call)
        return bytes(body[0])

    def _read_done(self, path: str, hold: _ReadHold, call: asyncio.Future) -> None:
        result = None
        if not call.cancelled() and call.exception() is None:
            result = bytes(call.result()[0])
        hold.reads -= 1
        if result is not None and result in hold.values:
            hold.values.remove(result)  # The read's own Value change.
        if hold.reads:
            return
        if self._holds.get(path) is hold:
            del self._holds[path]
        ch = self._characteristics.get(path)
        if ch is not None and not self._closed:
            for value in hold.values:
                self._events.notification(ch, value)

    async def write(
        self, characteristic: Characteristic, data: bytes, with_response: bool
    ) -> None:
        self._check_open()
        options = {"type": Variant("s", "request" if with_response else "command")}
        await self.backend._call(
            characteristic.native,
            GATT_CHARACTERISTIC,
            "WriteValue",
            "aya{sv}",
            [data, options],
            what="Write failed",
            error=GattError,
        )

    async def read_descriptor(
        self, descriptor: Descriptor, cached: bool = False
    ) -> bytes:
        self._check_open()
        if cached and (value := await self._cached(descriptor.native, GATT_DESCRIPTOR)):
            return value
        body = await self.backend._call(
            descriptor.native,
            GATT_DESCRIPTOR,
            "ReadValue",
            "a{sv}",
            [{}],
            what="Descriptor read failed",
            error=GattError,
        )
        return bytes(body[0])

    async def write_descriptor(self, descriptor: Descriptor, data: bytes) -> None:
        if descriptor.uuid == CCCD:
            raise BluetoothError(
                f"BlueZ won't write {describe_uuid(CCCD)} directly; "
                "use Connection.subscribe()"
            )
        self._check_open()
        await self.backend._call(
            descriptor.native,
            GATT_DESCRIPTOR,
            "WriteValue",
            "aya{sv}",
            [data, {}],
            what="Descriptor write failed",
            error=GattError,
        )

    async def set_notify(self, characteristic: Characteristic, enabled: bool) -> None:
        self._check_open()
        path = characteristic.native
        if not enabled and path in self._acquired:
            self._release(path)
            return
        if enabled and self.backend.acquire_notify and path in self._acquirable:
            await self._acquire(path)
            return
        # BlueZ writes the CCCD, choosing indications if notifications aren't supported.
        await self.backend._call(
            path,
            GATT_CHARACTERISTIC,
            "StartNotify" if enabled else "StopNotify",
            what="Subscribing failed" if enabled else "Unsubscribing failed",
            error=GattError,
        )

    async def _acquire(self, path: str) -> None:
        # BlueZ replies once it has written the CCCD.
        call = asyncio.ensure_future(
            self.backend._call(
                path,
                GATT_CHARACTERISTIC,
                "AcquireNotify",
                "a{sv}",
                [{}],
                what="Subscribing failed",
                error=GattError,
                fds=True,
            )
        )
        try:
            [fd] = await asyncio.shield(call)
        except asyncio.CancelledError:
            # BlueZ subscribes regardless. Closing the socket once it arrives
            # unsubscribes, so that a later AcquireNotify can succeed.
            call.add_done_callback(_close_fds)
            raise
        sock = socket.socket(fileno=fd)
        if self._closed:
            sock.close()
            raise NotConnected(f"{self.address} is disconnected")
        sock.setblocking(False)
        self._acquired[path] = sock
        self.backend.loop.add_reader(sock, self._notification_ready, path, sock)

    def _release(self, path: str) -> None:
        """Close an `AcquireNotify` socket, which unsubscribes."""
        if (sock := self._acquired.pop(path, None)) is not None:
            self.backend.loop.remove_reader(sock)
            sock.close()

    def _notification_ready(self, path: str, sock: socket.socket) -> None:
        try:
            data = sock.recv(NOTIFICATION_BUFFER)
        except BlockingIOError:
            return
        except OSError as exc:
            log.debug("Couldn't read notifications from %s: %s", path, exc)
            data = None
        # An empty notification and the socket closing both read as b"".
        if data is None or (not data and _hung_up(sock)):
            # Usually because the peripheral disconnected.
            log.debug("BlueZ closed the notification socket for %s", path)
            self._release(path)
        elif (ch := self._characteristics.get(path)) is not None:
            self._events.notification(ch, data)

    async def pair(self) -> None:
        self._check_open()
        await self._pair()

    async def _pair(self) -> None:
        b = self.backend
        try:
            await b._call(
                self.path,
                DEVICE,
                "Pair",
                what=f"Couldn't pair with {self.address}",
                error=PairingFailed,
                allow={"org.bluez.Error.AlreadyExists"},  # Already paired.
            )
        except asyncio.CancelledError:
            # BlueZ carries on pairing unless told to stop.
            b._spawn(self._cancel_pairing())
            raise

    async def _cancel_pairing(self) -> None:
        try:
            await self.backend._call(
                self.path,
                DEVICE,
                "CancelPairing",
                what=f"Couldn't cancel pairing with {self.address}",
            )
        except BluetoothError as exc:  # Most likely it had already finished.
            log.debug("%s", exc)

    async def unpair(self) -> None:
        self._check_open()
        self._closing = True  # RemoveDevice disconnects.
        try:
            await self.backend._call(
                self.backend._adapter_path,
                ADAPTER,
                "RemoveDevice",
                "o",
                [self.path],
                what=f"Couldn't unpair from {self.address}",
                error=PairingFailed,
            )
        except BaseException:
            self._closing = False
            raise
        self._lost(None)

    async def disconnect(self) -> None:
        if self._closed or self._closing:
            return
        self._closing = True
        self.backend._spawn(self._disconnect())

    async def _disconnect(self) -> None:
        # BlueZ replies once the link is down, possibly before Connected changes.
        try:
            await self.backend._call(
                self.path,
                DEVICE,
                "Disconnect",
                what=f"Couldn't disconnect from {self.address}",
                allow=NOT_CONNECTED,
            )
        except BluetoothError as exc:
            log.warning("%s", exc)
            return
        self._lost(None)
