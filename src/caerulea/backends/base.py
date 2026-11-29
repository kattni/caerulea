"""The contract between the platform-independent core and each platform backend.

What the core guarantees to a backend:

* Every coroutine method is awaited on the event loop that opened the backend.
* At most one GATT operation (`read`, `write`, `read_descriptor`,
  `write_descriptor`, `set_notify`, `pair`) is in flight per connection.
  Android requires this, and it lets every backend keep a single "pending"
  slot.
* No GATT operation is started on a connection after it has reported
  `disconnected`.
* An operation that times out or is cancelled is cancelled with
  `CancelledError`. The backend must clear its pending slot when that happens.
* At most one scan runs at a time. The core runs every `Scanner` on it,
  stopping and restarting it with the union of their options as they come and
  go, and filters advertisements for each scanner itself. So a backend may
  report more than it was asked for, and `stop_scan()` is called before each
  restart.

What a backend must do:

* Bring every platform callback onto the event loop with `post()`, which is
  safe to call from any thread, before touching core objects or futures.
* Copy platform-owned buffers into `bytes` on the callback thread, before
  posting, since platforms reuse them.
* Report each received notification with `ConnectionEvents.notification()`,
  and every disconnection, expected or not, exactly once with
  `ConnectionEvents.disconnected()`.
* Where the platform reports read results and notifications the same way, as
  CoreBluetooth does, ask `ConnectionEvents.is_notification()` about each
  value that arrives while a read of that characteristic is in flight.
"""

from __future__ import annotations

import abc
import asyncio
import logging
from collections.abc import Callable, Sequence
from typing import Protocol
from uuid import UUID

from ..errors import DeviceNotFound
from ..model import Advertisement, Characteristic, Descriptor, Service

log = logging.getLogger("caerulea")


class UnknownDevice(DeviceNotFound):
    """Raised by `Backend.connect()` when the identifier is valid but the OS
    can't connect to the peripheral until a scan has seen it. The core then
    scans for it and tries once more."""


class ConnectionEvents(Protocol):
    """Implemented by the core; called by backends on the event loop thread."""

    def notification(self, characteristic: Characteristic, data: bytes) -> None: ...

    def is_notification(self, characteristic: Characteristic, data: bytes) -> bool:
        """Whether `data`, which arrived while a read of `characteristic` was
        in flight, is a notification rather than the read's result. False
        means no subscriber knows, and the value should end the read."""
        ...

    def disconnected(self, error: BaseException | None) -> None: ...


class Backend(abc.ABC):
    """One Bluetooth adapter on one platform."""

    #: Short name, for logs and error messages.
    name: str = "unknown"

    def __init__(self) -> None:
        self.loop: asyncio.AbstractEventLoop | None = None
        #: Set by the core while a scan is running. Call it on the loop thread.
        self.on_advertisement: Callable[[Advertisement], None] | None = None
        #: Set by the core while a scan is running; ends the scan with an error.
        self.on_scan_error: Callable[[BaseException], None] | None = None

    def post(self, callback: Callable[..., object], *args: object) -> None:
        """Run `callback(*args)` on the event loop. Safe from any thread."""
        loop = self.loop
        if loop is None or loop.is_closed():
            log.debug("Dropping %s: no running event loop", callback)
            return
        try:
            loop.call_soon_threadsafe(callback, *args)
        except RuntimeError:  # The loop closed between the check and the call.
            log.debug("Dropping %s: event loop closed", callback)

    def emit_advertisement(self, advertisement: Advertisement) -> None:
        """Deliver an advertisement to the running scan, if any. Loop thread only."""
        if self.on_advertisement is not None:
            self.on_advertisement(advertisement)

    def emit_scan_error(self, error: BaseException) -> None:
        """Fail the running scan, if any, with `error`. Loop thread only."""
        if self.on_scan_error is not None:
            self.on_scan_error(error)

    @abc.abstractmethod
    async def open(self) -> None:
        """Wait until the adapter is ready, asking the user for permission if
        the platform needs it. Raise `AdapterUnavailable` or `PermissionDenied`."""

    async def close(self) -> None:  # noqa: B027
        """Release the adapter. Connections are already closed when this runs."""

    def check_scan(self, *, passive: bool) -> None:  # noqa: B027
        """Raise `BluetoothError` if this backend can't run a scan with these
        options. The core calls it for every scan, before `start_scan()`, even
        one that joins a scan already running with other options, so the same
        request fails the same way whatever else is scanning."""

    @abc.abstractmethod
    async def start_scan(
        self, service_uuids: Sequence[UUID], *, passive: bool = False
    ) -> None:
        """Start reporting advertisements through `emit_advertisement()`.

        An empty `service_uuids` means every peripheral. Report every
        advertising packet, not just the first per peripheral.

        `passive` means listen without sending scan requests, so no scan
        responses arrive. It is only true if `check_scan(passive=True)`
        passed."""

    @abc.abstractmethod
    async def stop_scan(self) -> None: ...

    @abc.abstractmethod
    async def connect(
        self,
        identifier: str,
        events: ConnectionEvents,
        pair: bool = False,
        services: Sequence[UUID] | None = None,
    ) -> BackendConnection:
        """Connect and discover the GATT table before returning.

        If `services` isn't None, discover only those services. A platform
        that can't discover selectively discovers them all and leaves out the
        rest.

        Raise `DeviceNotFound` at once if `identifier` isn't valid on this
        platform, and `UnknownDevice` if it is but the OS can't connect to the
        peripheral before a scan has seen it.

        If `pair` is true, pair first, unless already paired, as
        `BackendConnection.pair()` does; a platform that pairs on demand
        ignores it.

        If cancelled, abandon the attempt so the peripheral is not left
        connected."""

    async def connected_peripherals(
        self, service_uuids: Sequence[UUID]
    ) -> list[Advertisement]:
        """The peripherals the OS has connected, through any app, that have at
        least one of `service_uuids`, which is never empty. Return each as an
        `Advertisement` with `identifier` and `name`, which `connect()` must
        accept. The Generic Attribute service (0x1801) should match every
        peripheral, since nearly all have it."""
        raise NotImplementedError(
            f"The {self.name} backend can't list connected peripherals"
        )


class BackendConnection(abc.ABC):
    """One open connection, with its GATT table already discovered."""

    services: list[Service]
    #: The ATT MTU. Writes without response carry at most `mtu - 3` bytes.
    mtu: int = 23

    @abc.abstractmethod
    async def read(self, characteristic: Characteristic, cached: bool = False) -> bytes:
        """Read a value. If `cached`, return the OS's own copy of it instead,
        without asking the peripheral, unless the OS has none."""

    @abc.abstractmethod
    async def write(
        self, characteristic: Characteristic, data: bytes, with_response: bool
    ) -> None: ...

    @abc.abstractmethod
    async def read_descriptor(
        self, descriptor: Descriptor, cached: bool = False
    ) -> bytes:
        """Read a value, or with `cached`, the OS's copy, as `read()` does."""

    @abc.abstractmethod
    async def write_descriptor(self, descriptor: Descriptor, data: bytes) -> None: ...

    @abc.abstractmethod
    async def set_notify(self, characteristic: Characteristic, enabled: bool) -> None:
        """Turn notifications (or indications, if that is all the
        characteristic supports) on or off, including the CCCD write."""

    async def pair(self) -> None:
        """Pair, unless already paired, and return once paired. Raise
        `PairingFailed` if pairing fails or is refused."""
        raise NotImplementedError("This backend can't pair")

    async def unpair(self) -> None:
        """Remove the pairing, which ends the connection. Report the
        disconnection through `ConnectionEvents.disconnected(None)`, as for
        `disconnect()`, by the time this returns."""
        raise NotImplementedError("This backend can't unpair")

    @abc.abstractmethod
    async def disconnect(self) -> None:
        """Start disconnecting. Completion is reported through
        `ConnectionEvents.disconnected()`, as for any other disconnection."""
