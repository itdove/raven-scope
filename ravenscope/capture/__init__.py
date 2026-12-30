"""Capture backends + autodetection."""

from __future__ import annotations

import sys
from typing import Iterable, Optional

from .base import (
    CaptureBackend, Sample, normalize_ap_allowlist, normalize_ap_locations,
    normalize_bssid,
)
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
    """Wrap any CaptureBackend to enforce the CLI link filters uniformly."""

    def __init__(self, inner: CaptureBackend,
                 ignore_bssids: Iterable[str] = (),
                 only_connected: bool = False,
                 allow_ssids: Optional[Iterable[str]] = None,
                 allow_bssids: Optional[Iterable[str]] = None,
                 access_points: Optional[dict] = None):
        self._inner = inner
        self.name = inner.name
        self.quantity = inner.quantity
        self._ignore = {b.strip().upper() for b in ignore_bssids if b and b.strip()}
        self._only_connected = only_connected
        allowed = set(allow_ssids or ())
        self._allow_ssids = allowed or None
        self._allow_bssids = {
            normalize_bssid(bssid) for bssid in (allow_bssids or ())
        } or None
        self._physical_ap_by_bssid = normalize_ap_allowlist(access_points)
        self._ap_location_by_bssid = normalize_ap_locations(access_points)
        self.physical_ap_mode = self._physical_ap_by_bssid is not None
        if self.physical_ap_mode and self._allow_ssids is not None:
            raise ValueError("configured access points cannot be combined with --allow-ssid")
        self.strict_own_network = getattr(inner, "strict_own_network", False)

    def set_access_point_inventory(self, access_points) -> None:
        """Replace the authorized transmitter inventory without rebuilding."""
        try:
            by_bssid = normalize_ap_allowlist(access_points)
            locations = normalize_ap_locations(access_points)
        except ValueError:
            # Keep a Linux inner backend in its explicit deny-all state if a
            # live inventory update is malformed.
            setter = getattr(self._inner, "set_access_point_inventory", None)
            if setter:
                try:
                    setter({})
                except (OSError, RuntimeError, ValueError):
                    pass
            self._physical_ap_by_bssid = {}
            self._ap_location_by_bssid = {}
            self.physical_ap_mode = True
            raise
        setter = getattr(self._inner, "set_access_point_inventory", None)
        if setter:
            setter(access_points)
        self._physical_ap_by_bssid = by_bssid
        self._ap_location_by_bssid = locations
        self.physical_ap_mode = by_bssid is not None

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
        physical_aps = {}
        ap_locations = {}
        bands = {}
        frequencies_mhz = {}
        selected_groups = {}
        connected = s.primary
        connected_upper = connected.upper() if connected else None
        for k, v in s.links.items():
            ku = k.upper()
            if ku in self._ignore:
                continue
            if self._allow_bssids is not None and ku not in self._allow_bssids:
                continue
            ap_name = None
            band = s.bands.get(k, "")
            if self.physical_ap_mode:
                ap_name = self._physical_ap_by_bssid.get(ku)
                if ap_name is None or band not in ("2.4 GHz", "5 GHz"):
                    continue
            ssid = s.ssids.get(k, "")
            if not self.physical_ap_mode and self._allow_ssids is not None and (
                    not ssid or ssid not in self._allow_ssids):
                continue
            if self._only_connected and connected_upper and ku != connected_upper:
                continue
            if self.physical_ap_mode:
                group = (ap_name, band)
                previous = selected_groups.get(group)
                if previous is not None and previous[1] >= v:
                    continue
                selected_groups[group] = (k, v)
            links[k] = v
            if not self.physical_ap_mode and k in s.ssids:
                ssids[k] = s.ssids[k]
            if self.physical_ap_mode:
                physical_aps[k] = ap_name
                ap_locations[k] = self._ap_location_by_bssid.get(ku, "")
                bands[k] = band
                if k in s.frequencies_mhz:
                    frequencies_mhz[k] = s.frequencies_mhz[k]
        if self.physical_ap_mode and selected_groups:
            chosen = {key for key, _value in selected_groups.values()}
            links = {k: v for k, v in links.items() if k in chosen}
            physical_aps = {k: v for k, v in physical_aps.items() if k in chosen}
            ap_locations = {k: v for k, v in ap_locations.items() if k in chosen}
            bands = {k: v for k, v in bands.items() if k in chosen}
            frequencies_mhz = {
                k: v for k, v in frequencies_mhz.items() if k in chosen
            }
        if not links:
            return None
        primary = next(
            (k for k in links if connected_upper and k.upper() == connected_upper),
            None,
        )
        return Sample(ts=s.ts, links=links, ssids=ssids,
                       primary=primary, unit=s.unit,
                       physical_aps=physical_aps, ap_locations=ap_locations,
                       bands=bands,
                       frequencies_mhz=frequencies_mhz)

    def close(self) -> None:
        self._inner.close()


def _wrap_filters(backend: CaptureBackend,
                  ignore_bssids: Optional[Iterable[str]],
                  only_connected: bool,
                  allow_ssids: Optional[Iterable[str]] = None,
                  allow_bssids: Optional[Iterable[str]] = None,
                  access_points: Optional[dict] = None) -> CaptureBackend:
    ig = [b for b in (ignore_bssids or ()) if b and b.strip()]
    allowed = list(allow_ssids or ())
    allowed_bssids = list(allow_bssids or ())
    physical_ap_by_bssid = normalize_ap_allowlist(access_points)
    if (not ig and not only_connected and not allowed and not allowed_bssids
            and not physical_ap_by_bssid):
        return backend
    return _FilteredBackend(backend, ignore_bssids=ig,
                            only_connected=only_connected,
                            allow_ssids=allowed,
                            allow_bssids=allowed_bssids,
                             access_points=access_points)


def _native_backend(iface: Optional[str], allow_sudo: bool,
                    ignore_bssids: Optional[Iterable[str]] = None,
                    only_connected: bool = False,
                    allow_ssids: Optional[Iterable[str]] = None,
                    allow_bssids: Optional[Iterable[str]] = None
                    ) -> Optional[CaptureBackend]:
    plat = sys.platform
    if plat.startswith("linux"):
        b: CaptureBackend = LinuxBackend(
            iface=iface, ignore_bssids=ignore_bssids,
            only_connected=only_connected, allow_ssids=allow_ssids,
            allow_bssids=allow_bssids,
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
                   only_connected: bool = False,
                   allow_ssids: Optional[Iterable[str]] = None,
                   allow_bssids: Optional[Iterable[str]] = None,
                   strict_own_network: bool = False,
                    access_points: Optional[dict] = None
                   ) -> CaptureBackend:
    """Pick a capture backend.

    kind: auto | linux | macos | windows | ping | simulate
    'auto' tries the OS-native RSSI backend, then falls back to the universal
    ping-jitter proxy so SOMETHING always works.
    """
    kind = (kind or "auto").lower()
    try:
        normalized_allow_bssids = [
            normalize_bssid(bssid) for bssid in (allow_bssids or ())
        ]
        ap_by_bssid = normalize_ap_allowlist(access_points)
    except ValueError as exc:
        raise RuntimeError(f"Invalid AP/BSSID allowlist: {exc}") from exc

    normalized_access_points = access_points
    if ap_by_bssid is not None and allow_ssids:
        raise RuntimeError("configured access points cannot be combined with --allow-ssid")

    has_ap_inventory = access_points is not None
    if strict_own_network:
        if not normalized_allow_bssids and not has_ap_inventory:
            raise RuntimeError(
                "--strict-own-network requires --allow-bssid or --config")
        if not sys.platform.startswith("linux"):
            raise RuntimeError("--strict-own-network is available only on Linux")
        if kind not in ("auto", "linux"):
            raise RuntimeError(
                "--strict-own-network requires the Linux backend; no fallback was used")
        backend = LinuxBackend(
            iface=iface, ignore_bssids=ignore_bssids,
            only_connected=True, allow_ssids=allow_ssids,
            allow_bssids=normalized_allow_bssids, strict_own_network=True,
            access_points=normalized_access_points,
        )
        if not backend.available():
            raise RuntimeError(
                "--strict-own-network requires the Linux `iw` connection telemetry tool")
        return _wrap_filters(
            backend, ignore_bssids, only_connected=True,
            allow_ssids=allow_ssids, allow_bssids=normalized_allow_bssids,
            access_points=normalized_access_points)

    if has_ap_inventory:
        if not sys.platform.startswith("linux") or kind not in ("auto", "linux"):
            raise RuntimeError("configured access points are supported only by Linux")
        backend = LinuxBackend(
            iface=iface, ignore_bssids=ignore_bssids,
            only_connected=only_connected, allow_bssids=normalized_allow_bssids,
            access_points=normalized_access_points,
        )
        if not backend.available():
            raise RuntimeError(
                "configured access points require the Linux nmcli or iw capture backend")
        return _wrap_filters(
            backend, ignore_bssids, only_connected,
            allow_bssids=normalized_allow_bssids,
            access_points=normalized_access_points)

    if kind == "simulate":
        return _wrap_filters(SimulateBackend(), ignore_bssids, only_connected,
                             allow_ssids, normalized_allow_bssids)
    if kind == "ping":
        b: CaptureBackend = PingBackend(host=ping_host)
        if not b.available():
            raise RuntimeError("ping backend unavailable: no default gateway")
        return _wrap_filters(b, ignore_bssids, only_connected, allow_ssids,
                             normalized_allow_bssids)
    if kind in ("linux", "macos", "windows"):
        if kind == "linux":
            b = LinuxBackend(iface=iface, ignore_bssids=ignore_bssids,
                             only_connected=only_connected,
                             allow_ssids=allow_ssids,
                             allow_bssids=normalized_allow_bssids)
        elif kind == "macos":
            b = MacOSBackend(iface=iface, allow_sudo=allow_sudo)
        else:
            b = WindowsBackend(iface=iface)
        if not b.available():
            raise RuntimeError(f"{kind} backend unavailable on this machine")
        return _wrap_filters(b, ignore_bssids, only_connected, allow_ssids,
                             normalized_allow_bssids)

    # auto
    native = _native_backend(iface, allow_sudo, ignore_bssids, only_connected,
                             allow_ssids, normalized_allow_bssids)
    if native is not None:
        return _wrap_filters(native, ignore_bssids, only_connected, allow_ssids,
                             normalized_allow_bssids)
    ping = PingBackend(host=ping_host)
    if ping.available():
        return _wrap_filters(ping, ignore_bssids, only_connected, allow_ssids,
                             normalized_allow_bssids)
    raise RuntimeError(
        "No capture backend available. Try --backend ping, or --simulate to "
        "preview the dashboard.")
