"""Capture backends + autodetection."""

from __future__ import annotations

import sys
from typing import Iterable, Optional

from .base import CaptureBackend, Sample
from .linux import LinuxBackend
from .macos import MacOSBackend
from .ping import PingBackend
from .simulate import SimulateBackend
from .windows import WindowsBackend

__all__ = [
    "CaptureBackend", "Sample", "select_backend",
    "LinuxBackend", "MacOSBackend", "WindowsBackend", "PingBackend",
    "SimulateBackend",
]


class _FilteredBackend(CaptureBackend):
    """Wraps any CaptureBackend to enforce --ignore-bssid / --only-connected
    uniformly across Linux, macOS, Windows, and simulator backends."""

    def __init__(self, inner: CaptureBackend,
                 ignore_bssids: Iterable[str] = (),
                 only_connected: bool = False):
        self._inner = inner
        self.name = inner.name
        self.quantity = inner.quantity
        self._ignore = {b.strip().upper() for b in ignore_bssids if b and b.strip()}
        self._only_connected = only_connected

    @property
    def description(self) -> str:
        return self._inner.description

    def available(self) -> bool:
        return self._inner.available()

    def read(self) -> Optional[Sample]:
        s = self._inner.read()
        if s is None or not s.links:
            return s
        links = {}
        ssids = {}
        primary = s.primary
        for k, v in s.links.items():
            ku = k.upper()
            if ku in self._ignore:
                if primary and primary.upper() == ku:
                    primary = None
                continue
            if self._only_connected and primary and k != primary:
                continue
            links[k] = v
            if k in s.ssids:
                ssids[k] = s.ssids[k]
        if not links:
            return None
        return Sample(ts=s.ts, links=links, ssids=ssids,
                      primary=primary, unit=s.unit)

    def close(self) -> None:
        self._inner.close()


def _wrap_filters(backend: CaptureBackend,
                  ignore_bssids: Optional[Iterable[str]],
                  only_connected: bool) -> CaptureBackend:
    ig = [b for b in (ignore_bssids or ()) if b and b.strip()]
    if not ig and not only_connected:
        return backend
    return _FilteredBackend(backend, ignore_bssids=ig,
                            only_connected=only_connected)


def _native_backend(iface: Optional[str], allow_sudo: bool,
                    ignore_bssids: Optional[Iterable[str]] = None,
                    only_connected: bool = False) -> Optional[CaptureBackend]:
    plat = sys.platform
    if plat.startswith("linux"):
        b: CaptureBackend = LinuxBackend(
            iface=iface, ignore_bssids=ignore_bssids,
            only_connected=only_connected,
        )
    elif plat == "darwin":
        b = MacOSBackend(iface=iface, allow_sudo=allow_sudo)
    elif plat == "win32":
        b = WindowsBackend(iface=iface)
    else:
        return None
    return b if b.available() else None


def select_backend(kind: str = "auto", iface: Optional[str] = None,
                   allow_sudo: bool = False, ping_host: Optional[str] = None,
                   ignore_bssids: Optional[Iterable[str]] = None,
                   only_connected: bool = False
                   ) -> CaptureBackend:
    """Pick a capture backend.

    kind: auto | linux | macos | windows | ping | simulate
    'auto' tries the OS-native RSSI backend, then falls back to the universal
    ping-jitter proxy so SOMETHING always works.
    """
    kind = (kind or "auto").lower()
    if kind == "simulate":
        return _wrap_filters(SimulateBackend(), ignore_bssids, only_connected)
    if kind == "ping":
        b: CaptureBackend = PingBackend(host=ping_host)
        if not b.available():
            raise RuntimeError("ping backend unavailable: no default gateway")
        return _wrap_filters(b, ignore_bssids, only_connected)
    if kind in ("linux", "macos", "windows"):
        if kind == "linux":
            b = LinuxBackend(iface=iface, ignore_bssids=ignore_bssids,
                             only_connected=only_connected)
        elif kind == "macos":
            b = MacOSBackend(iface=iface, allow_sudo=allow_sudo)
        else:
            b = WindowsBackend(iface=iface)
        if not b.available():
            raise RuntimeError(f"{kind} backend unavailable on this machine")
        return _wrap_filters(b, ignore_bssids, only_connected)

    # auto
    native = _native_backend(iface, allow_sudo, ignore_bssids, only_connected)
    if native is not None:
        return _wrap_filters(native, ignore_bssids, only_connected)
    ping = PingBackend(host=ping_host)
    if ping.available():
        return _wrap_filters(ping, ignore_bssids, only_connected)
    raise RuntimeError(
        "No capture backend available. Try --backend ping, or --simulate to "
        "preview the dashboard.")
