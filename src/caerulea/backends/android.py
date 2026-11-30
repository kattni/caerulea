"""Android backend, for apps packaged with Briefcase (which uses Chaquopy).

An app needs two things in its Briefcase configuration:

* `permission.bluetooth = "<why the app uses Bluetooth>"`, which declares
  BLUETOOTH_SCAN and BLUETOOTH_CONNECT (and location on Android 11 and older).
* The static proxies described in `android_proxies.py`.

`open()` asks the user for the runtime permissions if they haven't been
granted. Only the Activity hears the user's answer, so in a Toga app the
request goes through Toga; anywhere else, pass `request_permissions=`.

Peripherals are identified by MAC address.

Pairing shows Android's own pairing dialog when the peripheral needs the
user. Android has no public call to remove a pairing, so `unpair()` isn't
supported; the user can remove it in Bluetooth settings.
"""

from __future__ import annotations

import asyncio
import functools
import logging
from collections.abc import Awaitable, Callable, Sequence
from uuid import UUID

from android.bluetooth import (
    BluetoothAdapter,
    BluetoothDevice,
    BluetoothGattService,
    BluetoothManager,
    BluetoothProfile,
)
from android.bluetooth.le import ScanFilter, ScanSettings
from android.content import Context, IntentFilter
from android.content.pm import PackageManager
from android.os import Build, ParcelUuid
from java import cast
from java.util import UUID as JavaUUID
from java.util import ArrayList

from ..errors import (
    AdapterUnavailable,
    BluetoothError,
    BondLost,
    ConnectionFailed,
    DeviceNotFound,
    GattError,
    NotConnected,
    PairingFailed,
    PermissionDenied,
)
from ..model import Advertisement, Characteristic, Descriptor, Properties, Service
from ..uuids import CCCD, GENERIC_ATTRIBUTE, normalize_uuid
from .base import Backend, BackendConnection, ConnectionEvents

log = logging.getLogger("caerulea.android")

SDK = Build.VERSION.SDK_INT

GATT_SUCCESS = 0
GATT_ERROR = 133
STATE_DISCONNECTED, STATE_CONNECTED = 0, 2
BOND_NONE, BOND_BONDING, BOND_BONDED = 10, 11, 12
ADAPTER_ON = 12  # BluetoothAdapter.STATE_ON
#: GATT_INSUFFICIENT_AUTHENTICATION, GATT_INSUFFICIENT_ENCRYPTION and
#: GATT_AUTH_FAIL. From a peripheral this device was paired with when it
#: connected, they mean the peripheral no longer has the pairing.
PAIRING_STATUSES = frozenset({5, 15, 137})
WRITE_TYPE_NO_RESPONSE, WRITE_TYPE_DEFAULT = 1, 2
NO_TX_POWER = -2147483648  # ScanRecord's Integer.MIN_VALUE for "absent".
#: Seconds `connected_peripherals()` spends looking up one peripheral's services.
SERVICE_LOOKUP_TIMEOUT = 10.0

DISCONNECT_REASONS = {
    8: "the connection timed out",
    19: "the peripheral closed the connection",
    22: "this device closed the connection",
    62: "the connection couldn't be established",
    GATT_ERROR: "GATT_ERROR (133), usually a transient Android failure",
}
SCAN_ERRORS = {
    1: "a scan is already running",
    2: "the app couldn't register for scanning",
    3: "an internal error occurred",
    4: "this device can't scan for Bluetooth LE",
    5: "the Bluetooth hardware is out of resources",
    6: "the app is scanning too often (Android allows 5 scan starts per 30 seconds)",
}

PermissionRequester = Callable[[list[str]], Awaitable[dict[str, bool]]]


def _bytes(value) -> bytes:
    """Copy a Java byte[] (or null) into bytes."""
    if value is None:
        return b""
    try:
        return bytes(value)
    except (TypeError, ValueError):
        return bytes(b & 0xFF for b in value)


def _uuid(java_uuid) -> UUID:
    return normalize_uuid(str(java_uuid.toString()))


def _items(collection) -> list:
    """The elements of a java.util.Collection (or null). Chaquopy doesn't make
    Java collections iterable, but it does make Java arrays iterable."""
    return [] if collection is None else list(collection.toArray())


def _cached_uuids(device) -> set[UUID]:
    """The service UUIDs Android has cached for a `BluetoothDevice`, which it
    only does for a few well-known profiles."""
    uuids = device.getUuids()
    return set() if uuids is None else {_uuid(p.getUuid()) for p in uuids}


class _NoEvents:
    """`ConnectionEvents` for a connection nobody listens to."""

    def notification(self, characteristic: Characteristic, data: bytes) -> None:
        pass

    def disconnected(self, error: BaseException | None) -> None:
        pass


def _required_permissions() -> list[str]:
    if SDK >= 31:
        return [
            "android.permission.BLUETOOTH_SCAN",
            "android.permission.BLUETOOTH_CONNECT",
        ]
    return ["android.permission.ACCESS_FINE_LOCATION"]


def _default_context():
    from com.chaquo.python import Python
    from com.chaquo.python.android import AndroidPlatform

    return cast(AndroidPlatform, Python.getPlatform()).getApplication()


def _register_receiver(context, receiver, action: str) -> None:
    """Have `receiver` hear Bluetooth's `action` broadcasts."""
    intents = IntentFilter(action)
    if SDK >= 33:
        # Some of Bluetooth's broadcasts don't come from the system's own
        # process, so only an exported receiver hears them.
        context.registerReceiver(receiver, intents, Context.RECEIVER_EXPORTED)
    else:
        context.registerReceiver(receiver, intents)


def _toga_permission_requester() -> PermissionRequester | None:
    """Request permissions through the running Toga app, if there is one."""
    try:
        import toga
    except ImportError:
        return None
    impl = getattr(getattr(toga.App, "app", None), "_impl", None)
    if impl is None or not hasattr(impl, "request_permissions"):
        return None

    async def request(permissions: list[str]) -> dict[str, bool]:
        loop = asyncio.get_running_loop()
        future = loop.create_future()

        def on_complete(names, results):
            outcome = {
                str(n): r == PackageManager.PERMISSION_GRANTED
                for n, r in zip(names, results, strict=False)
            }
            loop.call_soon_threadsafe(
                lambda: future.done() or future.set_result(outcome)
            )

        impl.request_permissions(permissions, on_complete)
        return await future

    return request


def _guarded(method):
    """Platform callbacks must never raise into Java: log instead."""

    @functools.wraps(method)
    def wrapper(*args):
        try:
            method(*args)
        except Exception:
            log.exception("Error in %s", method.__name__)

    return wrapper


def _advertisement(result) -> Advertisement:
    device = result.getDevice()
    record = result.getScanRecord()
    name = None
    uuids: tuple[UUID, ...] = ()
    manufacturer: dict[int, bytes] = {}
    service_data: dict[UUID, bytes] = {}
    tx_power = None
    if record is not None:
        name = record.getDeviceName()
        uuids = tuple(_uuid(p.getUuid()) for p in _items(record.getServiceUuids()))
        if (mfr := record.getManufacturerSpecificData()) is not None:
            for i in range(mfr.size()):
                manufacturer[mfr.keyAt(i)] = _bytes(mfr.valueAt(i))
        if (data := record.getServiceData()) is not None:
            for key in _items(data.keySet()):
                service_data[_uuid(key.getUuid())] = _bytes(data.get(key))
        level = record.getTxPowerLevel()
        tx_power = None if level == NO_TX_POWER else level
    return Advertisement(
        identifier=str(device.getAddress()),
        name=str(name) if name else None,
        rssi=result.getRssi(),
        service_uuids=uuids,
        manufacturer_data=manufacturer,
        service_data=service_data,
        tx_power=tx_power,
        connectable=bool(result.isConnectable()) if SDK >= 26 else None,
        native=result,
    )


class _ScanHandler:
    """Receives `ScanCallback` events on a Binder thread, and
    `ACTION_STATE_CHANGED` broadcasts on the main thread."""

    def __init__(self, backend: AndroidBackend):
        self.backend = backend

    @_guarded
    def scan_result(self, result) -> None:
        self.backend.post(self.backend.emit_advertisement, _advertisement(result))

    @_guarded
    def scan_failed(self, code: int) -> None:
        reason = SCAN_ERRORS.get(code, f"error {code}")
        self.backend.post(
            self.backend.emit_scan_error, BluetoothError(f"Scanning failed: {reason}")
        )

    @_guarded
    def adapter_state_changed(self, intent) -> None:
        if intent.getIntExtra(BluetoothAdapter.EXTRA_STATE, ADAPTER_ON) != ADAPTER_ON:
            self.backend.post(
                self.backend.emit_scan_error,
                AdapterUnavailable("Bluetooth was turned off"),
            )


class AndroidBackend(Backend):
    name = "android"

    def __init__(
        self, context=None, request_permissions: PermissionRequester | None = None
    ):
        """`context` defaults to the application context. `request_permissions`
        is an async callable taking permission names and returning which were
        granted; by default the running Toga app is used."""
        super().__init__()
        self._context = context
        self._request_permissions = request_permissions
        self._manager = None
        self._adapter = None
        self._scanner = None
        self._scan_callback = None
        self._adapter_receiver = None
        self._proxies = None
        self._connections: set[_Connection] = set()

    async def open(self) -> None:
        try:
            from . import android_proxies
        except Exception as exc:
            raise BluetoothError(
                "caerulea's Java classes aren't in this app. Add this to the app's "
                "pyproject.toml and rebuild:\n"
                "build_gradle_extra_content = 'chaquopy.defaultConfig.staticProxy("
                '"caerulea.backends.android_proxies")\''
            ) from exc
        self._proxies = android_proxies
        if self._context is None:
            self._context = _default_context()
        await self._ensure_permissions()
        manager = cast(
            BluetoothManager, self._context.getSystemService(Context.BLUETOOTH_SERVICE)
        )
        adapter = manager.getAdapter() if manager is not None else None
        if adapter is None:
            raise AdapterUnavailable("This device has no Bluetooth adapter")
        if not adapter.isEnabled():
            raise AdapterUnavailable("Bluetooth is turned off")
        self._manager = manager
        self._adapter = adapter

    async def _ensure_permissions(self) -> None:
        missing = [
            p
            for p in _required_permissions()
            if self._context.checkSelfPermission(p) != PackageManager.PERMISSION_GRANTED
        ]
        if not missing:
            return
        request = self._request_permissions or _toga_permission_requester()
        if request is None:
            raise PermissionDenied(
                f"This app needs {', '.join(missing)}. Grant them first, or pass "
                "request_permissions= to AndroidBackend."
            )
        granted = await request(missing)
        refused = [p for p in missing if not granted.get(p)]
        if refused:
            raise PermissionDenied(
                f"Bluetooth permission refused ({', '.join(refused)}). If the user "
                "wasn't asked, check the app declares permission.bluetooth in "
                "pyproject.toml."
            )

    async def close(self) -> None:
        for conn in list(self._connections):
            conn._close_gatt()
        self._connections.clear()

    # Scanning.

    async def start_scan(
        self, service_uuids: Sequence[UUID], *, passive: bool = False
    ) -> None:
        scanner = self._adapter.getBluetoothLeScanner()
        if scanner is None:
            raise AdapterUnavailable("Bluetooth is turned off")
        filters = None
        if service_uuids:
            filters = ArrayList()
            for u in service_uuids:
                filters.add(
                    ScanFilter.Builder()
                    .setServiceUuid(ParcelUuid.fromString(str(u)))
                    .build()
                )
        builder = ScanSettings.Builder().setScanMode(ScanSettings.SCAN_MODE_LOW_LATENCY)
        if passive:
            # Android 16 QPR2 (API 36.1) added passive scanning. Before that,
            # the nearest thing is an opportunistic scan, which sends nothing
            # because it starts no scan at all: it reports what other apps'
            # scans find. bleak makes the same choice.
            if hasattr(ScanSettings, "SCAN_TYPE_PASSIVE"):
                builder.setScanType(ScanSettings.SCAN_TYPE_PASSIVE)
            else:
                log.debug(
                    "No passive scanning on this Android; scanning opportunistically"
                )
                builder.setScanMode(ScanSettings.SCAN_MODE_OPPORTUNISTIC)
        # Android reports only legacy advertisements unless told otherwise.
        # A controller without LE extended advertising can't receive extended
        # ones anyway, so leave its settings alone rather than find out what
        # setLegacy(False) does there.
        if SDK >= 26 and self._adapter.isLeExtendedAdvertisingSupported():
            builder.setLegacy(False).setPhy(ScanSettings.PHY_LE_ALL_SUPPORTED)
        settings = builder.build()
        handler = _ScanHandler(self)
        self._scanner = scanner
        self._scan_callback = self._proxies.CaeruleaScanCallback(handler)
        # Android stops scans when Bluetooth turns off without telling them,
        # so listen for that, from before the scan starts.
        receiver = self._proxies.CaeruleaAdapterStateReceiver(handler)
        _register_receiver(
            self._context, receiver, BluetoothAdapter.ACTION_STATE_CHANGED
        )
        self._adapter_receiver = receiver
        scanner.startScan(filters, settings, self._scan_callback)

    async def stop_scan(self) -> None:
        if self._adapter_receiver is not None:
            self._context.unregisterReceiver(self._adapter_receiver)
            self._adapter_receiver = None
        if self._scanner is not None and self._scan_callback is not None:
            # stopScan() throws if Bluetooth was turned off meanwhile.
            try:
                self._scanner.stopScan(self._scan_callback)
            except Exception as exc:  # noqa: BLE001
                log.debug("stopScan failed: %s", exc)
        self._scanner = self._scan_callback = None

    # Connecting.

    async def connected_peripherals(
        self, service_uuids: Sequence[UUID]
    ) -> list[Advertisement]:
        if not self._adapter.isEnabled():
            raise AdapterUnavailable("Bluetooth is turned off")
        wanted = set(service_uuids)
        found = []
        for device in _items(self._manager.getConnectedDevices(BluetoothProfile.GATT)):
            address = str(device.getAddress())
            # Nearly every peripheral has Generic Attribute, so take it as a match.
            if (
                wanted != {GENERIC_ATTRIBUTE}
                and wanted.isdisjoint(_cached_uuids(device))
                and wanted.isdisjoint(await self._service_uuids(address))
            ):
                log.debug("Leaving out %s, which has none of %s", address, wanted)
                continue
            name = device.getName()
            found.append(
                Advertisement(identifier=address, name=str(name) if name else None)
            )
        return found

    async def _service_uuids(self, address: str) -> set[UUID]:
        """A connected peripheral's services, found by connecting to it too.
        Android answers from its cache if they've been discovered on this link."""
        try:
            conn = await asyncio.wait_for(
                self.connect(address, _NoEvents()), SERVICE_LOOKUP_TIMEOUT
            )
        except (BluetoothError, TimeoutError) as exc:
            log.debug("Couldn't look up the services of %s: %s", address, exc)
            return set()
        try:
            return {s.uuid for s in conn.services}
        finally:
            # Only this app's client goes; the link stays up for the others.
            await conn.disconnect()
            conn._lost(None)

    async def connect(
        self,
        identifier: str,
        events: ConnectionEvents,
        pair: bool = False,
        services: Sequence[UUID] | None = None,
    ) -> BackendConnection:
        if not self._adapter.isEnabled():
            raise AdapterUnavailable("Bluetooth is turned off")
        address = identifier.upper()
        if not BluetoothAdapter.checkBluetoothAddress(address):
            raise DeviceNotFound(f"{identifier} isn't a Bluetooth address")
        device = self._adapter.getRemoteDevice(address)
        for attempt in (1, 2):
            conn = _Connection(self, device, address, events, services)
            self._connections.add(conn)
            try:
                await conn.open(pair)
                return conn
            except ConnectionFailed as exc:
                self._connections.discard(conn)
                # 133 is Android's catch-all, and often succeeds on a second try.
                if getattr(exc, "status", None) != GATT_ERROR or attempt == 2:
                    raise
                log.info("Connecting to %s failed with status 133; retrying", address)
                await asyncio.sleep(0.5)
            except BaseException:
                self._connections.discard(conn)
                raise
        raise AssertionError("unreachable")


class _GattHandler:
    """Receives `BluetoothGattCallback` events on a Binder thread, copies what
    it needs, and posts it to the event loop."""

    def __init__(self, conn: _Connection):
        self.conn = conn

    def _post(self, *args) -> None:
        self.conn.backend.post(*args)

    @_guarded
    def connection_state_changed(self, status: int, new_state: int) -> None:
        self._post(self.conn._state_changed, status, new_state)

    @_guarded
    def services_discovered(self, status: int) -> None:
        self._post(self.conn._done, "services", None, status, None)

    @_guarded
    def characteristic_read(self, characteristic, status: int) -> None:
        value = _bytes(characteristic.getValue())
        self._post(
            self.conn._done, "read", characteristic.getInstanceId(), status, value
        )

    @_guarded
    def characteristic_written(self, characteristic, status: int) -> None:
        self._post(
            self.conn._done, "write", characteristic.getInstanceId(), status, None
        )

    @_guarded
    def characteristic_changed(self, characteristic) -> None:
        value = _bytes(characteristic.getValue())
        self._post(self.conn._notified, characteristic.getInstanceId(), value)

    @_guarded
    def descriptor_read(self, descriptor, status: int) -> None:
        value = _bytes(descriptor.getValue())
        self._post(
            self.conn._done,
            "read_descriptor",
            _descriptor_key(descriptor),
            status,
            value,
        )

    @_guarded
    def descriptor_written(self, descriptor, status: int) -> None:
        self._post(
            self.conn._done,
            "write_descriptor",
            _descriptor_key(descriptor),
            status,
            None,
        )

    @_guarded
    def mtu_changed(self, mtu: int, status: int) -> None:
        self._post(self.conn._done, "mtu", None, status, mtu)


class _BondHandler:
    """Receives `ACTION_BOND_STATE_CHANGED` broadcasts, on the main thread."""

    def __init__(self, conn: _Connection):
        self.conn = conn

    @_guarded
    def bond_state_changed(self, intent) -> None:
        device = intent.getParcelableExtra(BluetoothDevice.EXTRA_DEVICE)
        if device is None:
            return
        if str(cast(BluetoothDevice, device).getAddress()).upper() != self.conn.address:
            return
        state = intent.getIntExtra(BluetoothDevice.EXTRA_BOND_STATE, BOND_NONE)
        previous = intent.getIntExtra(
            BluetoothDevice.EXTRA_PREVIOUS_BOND_STATE, BOND_NONE
        )
        self.conn.backend.post(self.conn._bond_state_changed, state, previous)


def _descriptor_key(descriptor) -> tuple[int, str]:
    # BluetoothGattDescriptor's instance ID isn't public API.
    return descriptor.getCharacteristic().getInstanceId(), str(
        descriptor.getUuid().toString()
    )


class _Connection(BackendConnection):
    def __init__(
        self,
        backend: AndroidBackend,
        device,
        address: str,
        events: ConnectionEvents,
        services: Sequence[UUID] | None = None,
    ):
        self.backend = backend
        self.device = device
        self.address = address
        self._events = events
        #: The services to keep. Android always discovers every service.
        self._wanted = None if services is None else set(services)
        self._gatt = None
        self._connected: asyncio.Future | None = None
        self._pending: tuple[str, object, asyncio.Future] | None = None
        self._characteristics: dict[int, Characteristic] = {}
        self._bond_receiver = None
        #: Whether this device was paired with the peripheral when it connected.
        self._bonded_at_connect = False
        #: Whether Android removed the pairing while connected.
        self._bond_lost = False
        self._closing = False
        self._closed = False
        self._lost_reason: BaseException | None = None
        # Until open() returns, failures surface as its exception, not as a
        # disconnection, so a retried attempt can't close the core's Connection.
        self._opened = False
        self.services = []
        self.mtu = 23

    async def open(self, pair: bool) -> None:
        loop = self.backend.loop
        self._connected = loop.create_future()
        self._bonded_at_connect = self.device.getBondState() == BOND_BONDED
        try:
            # Watched for as long as the connection lasts, for pair() and to
            # notice Android removing a pairing the peripheral refused.
            self._watch_bond()
            callback = self.backend._proxies.CaeruleaGattCallback(_GattHandler(self))
            self._gatt = self.device.connectGatt(
                self.backend._context, False, callback, BluetoothDevice.TRANSPORT_LE
            )
            if self._gatt is None:
                raise ConnectionFailed(f"Android refused to connect to {self.address}")
            await self._connected
            if pair:
                await self.pair()
            await self._wait("services", None, self._gatt.discoverServices)
            self._build_model()
            try:
                await asyncio.wait_for(
                    self._wait("mtu", None, lambda: self._gatt.requestMtu(517)), 3
                )
            except (BluetoothError, TimeoutError) as exc:
                log.debug("MTU request failed; staying at %d: %s", self.mtu, exc)
            if self._closed:
                # The link dropped, which _lost() didn't report, since this
                # hasn't returned yet.
                raise self._lost_reason or ConnectionFailed(
                    f"{self.address} disconnected"
                )
        except BaseException:
            self._closed = True
            self._close_gatt()
            raise
        self._opened = True

    def _build_model(self) -> None:
        services = []
        for s in _items(self._gatt.getServices()):
            uuid = _uuid(s.getUuid())
            if self._wanted is not None and uuid not in self._wanted:
                continue
            svc = Service(
                uuid,
                s.getInstanceId(),
                s.getType() == BluetoothGattService.SERVICE_TYPE_PRIMARY,
                native=s,
            )
            for c in _items(s.getCharacteristics()):
                handle = c.getInstanceId()
                ch = Characteristic(
                    _uuid(c.getUuid()),
                    handle,
                    Properties(c.getProperties() & 0xFF),
                    svc,
                    native=c,
                )
                ch.descriptors = [
                    Descriptor(_uuid(d.getUuid()), handle + 1 + i, ch, native=d)
                    for i, d in enumerate(_items(c.getDescriptors()))
                ]
                svc.characteristics.append(ch)
                self._characteristics[handle] = ch
            services.append(svc)
        self.services = services

    # Pending-operation bookkeeping. The core runs one operation at a time.

    async def _wait(self, kind: str, key, start: Callable[[], object]):
        if self._closed:
            raise NotConnected(f"{self.address} is disconnected")
        future = self.backend.loop.create_future()
        self._pending = (kind, key, future)
        try:
            started = start()
            # Older APIs return a boolean; API 33's write methods return a status code.
            if started is False or (
                not isinstance(started, bool)
                and isinstance(started, int)
                and started != 0
            ):
                raise GattError(
                    f"Android couldn't start the {kind.replace('_', ' ')}",
                    None if started is False else started,
                )
            return await future
        finally:
            if self._pending is not None and self._pending[2] is future:
                self._pending = None

    def _done(self, kind: str, key, status: int, value) -> None:
        pending = self._pending
        if pending is None or pending[0] != kind or pending[1] != key:
            log.debug("Ignoring unexpected %s callback", kind)
            return
        self._pending = None
        future = pending[2]
        if future.done():
            return
        if status != GATT_SUCCESS:
            future.set_exception(self._failure(kind, status))
        else:
            if kind == "mtu":
                self.mtu = value
            future.set_result(value)

    def _failure(self, kind: str, status: int) -> BluetoothError:
        what = f"{kind.replace('_', ' ').capitalize()} failed"
        if self._bond_lost:
            return BondLost(
                f"{what}: Android removed its pairing with {self.address} "
                f"(status {status})"
            )
        if self._bonded_at_connect and status in PAIRING_STATUSES:
            return BondLost(
                f"{what}: {self.address} refused the pairing this device kept "
                f"(status {status})"
            )
        return GattError(what, status)

    def _notified(self, key: int, data: bytes) -> None:
        if (ch := self._characteristics.get(key)) is not None:
            self._events.notification(ch, data)

    def _state_changed(self, status: int, new_state: int) -> None:
        if new_state == STATE_CONNECTED and status == GATT_SUCCESS:
            if self._connected is not None and not self._connected.done():
                self._connected.set_result(None)
            return
        if new_state == STATE_CONNECTED:
            return  # Connected with an error status; a disconnect follows.
        reason = None
        if not (self._closing and status in (GATT_SUCCESS, 22)):
            detail = DISCONNECT_REASONS.get(status, f"status {status}")
            if self._bond_lost:
                reason = BondLost(
                    f"{self.address} disconnected: Android removed its pairing "
                    f"with it ({detail})"
                )
            else:
                reason = ConnectionFailed(f"{self.address} disconnected: {detail}")
                reason.status = status
        if self._connected is not None and not self._connected.done():
            self._connected.set_exception(
                reason or ConnectionFailed(f"{self.address} disconnected")
            )
            # Retrieved by open(); stop asyncio warning if it isn't.
            self._connected.exception()
        self._lost(reason)

    def _close_gatt(self) -> None:
        if self._gatt is not None:
            try:
                self._gatt.close()
            except Exception as exc:  # noqa: BLE001
                log.debug("BluetoothGatt.close() failed: %s", exc)
            self._gatt = None
        if self._bond_receiver is not None:
            self.backend._context.unregisterReceiver(self._bond_receiver)
            self._bond_receiver = None
        self.backend._connections.discard(self)

    def _lost(self, reason: BaseException | None) -> None:
        if self._closed:
            return
        self._closed = True
        self._lost_reason = reason
        if self._pending is not None:
            future = self._pending[2]
            self._pending = None
            if not future.done():
                future.set_exception(
                    # The operation that ran into a lost pairing says so.
                    BondLost(str(reason))
                    if isinstance(reason, BondLost)
                    else NotConnected(f"{self.address} disconnected")
                )
        self._close_gatt()
        if self._opened:
            self._events.disconnected(reason)

    # GATT operations.

    async def read(self, characteristic: Characteristic, cached: bool = False) -> bytes:
        c = characteristic.native
        # Android keeps the last value read, written or notified on the object.
        if cached and (value := c.getValue()) is not None:
            return _bytes(value)
        return await self._wait(
            "read", c.getInstanceId(), lambda: self._gatt.readCharacteristic(c)
        )

    async def write(
        self, characteristic: Characteristic, data: bytes, with_response: bool
    ) -> None:
        c = characteristic.native
        write_type = WRITE_TYPE_DEFAULT if with_response else WRITE_TYPE_NO_RESPONSE

        def start():
            if SDK >= 33:
                return self._gatt.writeCharacteristic(c, data, write_type)
            c.setWriteType(write_type)
            c.setValue(data)
            return self._gatt.writeCharacteristic(c)

        # Android reports writes without response too, once they are queued.
        await self._wait("write", c.getInstanceId(), start)

    async def read_descriptor(
        self, descriptor: Descriptor, cached: bool = False
    ) -> bytes:
        d = descriptor.native
        if cached and (value := d.getValue()) is not None:
            return _bytes(value)
        return await self._wait(
            "read_descriptor", _descriptor_key(d), lambda: self._gatt.readDescriptor(d)
        )

    async def write_descriptor(self, descriptor: Descriptor, data: bytes) -> None:
        await self._write_descriptor(descriptor.native, data)

    async def _write_descriptor(self, d, data: bytes) -> None:
        def start():
            if SDK >= 33:
                return self._gatt.writeDescriptor(d, data)
            d.setValue(data)
            return self._gatt.writeDescriptor(d)

        await self._wait("write_descriptor", _descriptor_key(d), start)

    async def set_notify(self, characteristic: Characteristic, enabled: bool) -> None:
        c = characteristic.native
        if not self._gatt.setCharacteristicNotification(c, enabled):
            raise GattError("Android refused to change the notification state")
        cccd = c.getDescriptor(JavaUUID.fromString(str(CCCD)))
        if cccd is None:
            log.warning(
                "%s has no CCCD; relying on the peripheral to notify anyway",
                characteristic.uuid,
            )
            return
        if not enabled:
            value = b"\x00\x00"
        elif Properties.NOTIFY in characteristic.properties:
            value = b"\x01\x00"
        else:
            value = b"\x02\x00"
        await self._write_descriptor(cccd, value)

    # Pairing.

    def _watch_bond(self) -> None:
        receiver = self.backend._proxies.CaeruleaBondReceiver(_BondHandler(self))
        _register_receiver(
            self.backend._context, receiver, BluetoothDevice.ACTION_BOND_STATE_CHANGED
        )
        self._bond_receiver = receiver

    async def pair(self) -> None:
        if self._closed:
            raise NotConnected(f"{self.address} is disconnected")
        # Pairing takes the pending slot, so a disconnection fails it.
        future = self.backend.loop.create_future()
        self._pending = ("bond", None, future)
        try:
            # Checked after the pending slot is set, so a change in between
            # isn't missed.
            state = self.device.getBondState()
            if state == BOND_BONDED:
                return
            # If it's already BOND_BONDING, wait for that to finish.
            if state == BOND_NONE and not self.device.createBond():
                raise PairingFailed(
                    f"Android couldn't start pairing with {self.address}"
                )
            await future
        finally:
            if self._pending is not None and self._pending[2] is future:
                self._pending = None

    def _bond_state_changed(self, state: int, previous: int) -> None:
        if state == BOND_NONE and previous == BOND_BONDED and not self._closed:
            # Android removes a pairing the peripheral refuses. Whatever fails
            # next, the lost pairing is why.
            self._bond_lost = True
        pending = self._pending
        if pending is None or pending[0] != "bond" or pending[2].done():
            return
        if state == BOND_BONDED:
            pending[2].set_result(None)
        elif state == BOND_NONE:
            pending[2].set_exception(
                PairingFailed(f"Pairing with {self.address} failed or was refused")
            )

    async def unpair(self) -> None:
        raise NotImplementedError(
            "Android doesn't let apps remove a pairing; the user can remove it in "
            "Bluetooth settings"
        )

    async def disconnect(self) -> None:
        if self._gatt is None or self._closed:
            return
        self._closing = True
        self._gatt.disconnect()
