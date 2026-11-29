"""Platform backends. `default_backend()` picks the one for this platform."""

from __future__ import annotations

import sys

from .base import Backend, BackendConnection, ConnectionEvents, UnknownDevice

__all__ = [
    "Backend",
    "BackendConnection",
    "ConnectionEvents",
    "UnknownDevice",
    "default_backend",
]


def default_backend() -> Backend:
    if sys.platform == "android" or hasattr(sys, "getandroidapilevel"):
        from .android import AndroidBackend

        return AndroidBackend()
    if sys.platform == "win32":
        from .winrt import WinRTBackend

        return WinRTBackend()
    if sys.platform in ("darwin", "ios"):
        from .corebluetooth import CoreBluetoothBackend

        return CoreBluetoothBackend()
    if sys.platform == "linux":
        from .bluez import BlueZBackend

        return BlueZBackend()
    raise NotImplementedError(
        f"caerulea has no backend for {sys.platform!r}; "
        "pass backend=FakeBackend(...) to test without hardware."
    )
