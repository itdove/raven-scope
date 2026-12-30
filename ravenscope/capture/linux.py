"""Linux WiFi RSSI capture via `nmcli` (multi-AP) or connection-only `iw link`."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from typing import Iterable, Mapping, Optional

from .base import (
    CaptureBackend, Sample, normalize_ap_allowlist, normalize_ap_locations,
    normalize_bssid,
    percent_to_pseudo_dbm,
)

_SOURCE_FRESHNESS_SECONDS = 3.0


def _frequency_mhz(value: str) -> Optional[int]:
    value = value or ""
    ghz = re.search(r"(?<![\d.])(\d+(?:\.\d+)?)\s*GHz\b", value, re.IGNORECASE)
    if ghz:
        return int(round(float(ghz.group(1)) * 1000))
    mhz = re.search(r"(?<!\d)(\d{4,5})(?!\d)", value)
    return int(mhz.group(1)) if mhz else None


def _radio_band(frequency_mhz: Optional[int]) -> Optional[str]:
    if frequency_mhz is None:
        return None
    if 2400 <= frequency_mhz < 2500:
        return "2.4 GHz"
    if 4900 <= frequency_mhz < 5925:
        return "5 GHz"
    return None


def _iw_scan_observations(text: str, wall_now: float,
                          boot_now: Optional[float]) -> dict:
    """Parse per-BSSID source timestamps from `iw ... scan dump`.

    The `last seen: ...s [boottime]` value is preferred because it identifies
    the kernel observation directly. Older/newer iw versions that only expose
    `last seen: ... ago` are supported as well.
    """
    blocks = []
    block = []
    for line in (text or "").splitlines():
        if re.match(r"^BSS\s+", line):
            if block:
                blocks.append(block)
            block = [line]
        elif block:
            block.append(line)
    if block:
        blocks.append(block)

    observations = {}
    for lines in blocks:
        match = re.match(r"^BSS\s+([0-9A-Fa-f:]{17})", lines[0])
        if not match:
            continue
        bssid = match.group(1).upper()
        boot_seen = None
        age_seconds = None
        for line in lines:
            seen = re.search(
                r"\blast seen:\s*([\d.]+)\s*s\s+\[boottime\]", line)
            if seen:
                boot_seen = float(seen.group(1))
                continue
            age = re.search(
                r"\blast seen:\s*([\d.]+)\s*(ns|us|ms|s)\s+ago\b",
                line, re.IGNORECASE)
            if age:
                amount = float(age.group(1))
                factor = {
                    "ns": 1e-9, "us": 1e-6, "ms": 1e-3, "s": 1.0,
                }[age.group(2).lower()]
                age_seconds = amount * factor
        if boot_seen is not None and boot_now is not None:
            source_age = max(0.0, boot_now - boot_seen)
            source_ts = wall_now - source_age
        elif age_seconds is not None:
            source_age = max(0.0, age_seconds)
            source_ts = wall_now - source_age
        else:
            continue
        observations[bssid] = (source_ts, source_age)
    return observations


def _run(cmd, timeout=4.0) -> str:
    try:
        out = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout
        )
        return out.stdout or ""
    except Exception:
        return ""


class LinuxBackend(CaptureBackend):
    name = "linux"
    quantity = "rssi"

    def __init__(self, iface: Optional[str] = None,
                 ignore_bssids: Optional[Iterable[str]] = None,
                 only_connected: bool = False,
                 allow_ssids: Optional[Iterable[str]] = None,
                 allow_bssids: Optional[Iterable[str]] = None,
                 strict_own_network: bool = False,
                  access_points: Optional[Mapping[str, Iterable[str]]] = None):
        self.iface = iface
        self._mode = None  # "nmcli" | "iw"
        self.ignore_bssids = {b.strip().upper() for b in (ignore_bssids or ()) if b.strip()}
        self.only_connected = only_connected
        allowed = set(allow_ssids or ())
        self.allow_ssids = allowed or None
        self.allow_bssids = {
            normalize_bssid(bssid) for bssid in (allow_bssids or ())
        } or None
        self.strict_own_network = strict_own_network
        self.set_access_point_inventory(access_points)
        self.physical_ap_mode = self._allow_ap_by_bssid is not None
        if self.physical_ap_mode and self.allow_ssids is not None:
            raise ValueError("configured access points cannot be combined with --allow-ssid")

    def set_access_point_inventory(self, access_points) -> None:
        """Atomically replace the authorized transmitter inventory."""
        try:
            by_bssid = normalize_ap_allowlist(access_points)
            locations = normalize_ap_locations(access_points)
        except ValueError:
            # An invalid explicit inventory is not permission to keep using
            # the unrestricted Linux capture mode.
            self._allow_ap_by_bssid = {}
            self._ap_location_by_bssid = {}
            self._rssi_bssids = set()
            self.physical_ap_mode = True
            raise
        self._allow_ap_by_bssid = by_bssid
        self._ap_location_by_bssid = locations
        self._rssi_bssids = set(by_bssid or ())
        self.physical_ap_mode = by_bssid is not None

    @property
    def description(self) -> str:
        if self.strict_own_network:
            return "Linux iw connection-only (strict allowlist)"
        if self.physical_ap_mode:
            return "Linux authorized physical AP/band RSSI"
        return "Linux nmcli/iw RSSI"

    def _bssid_allowed(self, bssid: str) -> bool:
        if bssid in self.ignore_bssids:
            return False
        if self.allow_bssids is not None and bssid not in self.allow_bssids:
            return False
        if (self._allow_ap_by_bssid is not None and
                bssid not in self._allow_ap_by_bssid):
            return False
        if self._allow_ap_by_bssid is not None and bssid not in self._rssi_bssids:
            return False
        return True

    def _ap_link(self, bssid: str, rssi: float, frequency_mhz: Optional[int],
                 primary: Optional[str] = None) -> Optional[Sample]:
        band = _radio_band(frequency_mhz)
        if band is None:
            return None
        return Sample(
            ts=time.time(),
            links={bssid: rssi},
            primary=primary,
            unit="dBm",
            physical_aps={bssid: self._allow_ap_by_bssid[bssid]},
            ap_locations={bssid: self._ap_location_by_bssid.get(bssid, "")},
            bands={bssid: band},
            frequencies_mhz={bssid: frequency_mhz},
        )

    def _ssid_allowed(self, ssid: str, hidden: bool = False) -> bool:
        # Missing/hidden SSIDs cannot be proven to belong to the allow-list.
        return (self.allow_ssids is None or
                (not hidden and bool(ssid) and ssid in self.allow_ssids))

    def available(self) -> bool:
        if self.strict_own_network:
            # Strict mode must not choose the nmcli multi-AP capture path.
            self._mode = "iw"
            return shutil.which("iw") is not None
        if shutil.which("nmcli"):
            self._mode = "nmcli"
            return True
        if shutil.which("iw"):
            self._mode = "iw"
            return True
        return False

    def _iface(self) -> Optional[str]:
        if self.iface:
            return self.iface
        # find first wifi device via nmcli
        if shutil.which("nmcli"):
            txt = _run(["nmcli", "-t", "-f", "DEVICE,TYPE,STATE", "dev"])
            for line in txt.splitlines():
                parts = line.split(":")
                if len(parts) >= 2 and parts[1] == "wifi":
                    self.iface = parts[0]
                    return self.iface
        # fallback: parse /sys/class/net for a wireless dir
        net_dir = "/sys/class/net"
        if os.path.isdir(net_dir):
            for dev in sorted(os.listdir(net_dir)):
                if os.path.isdir(os.path.join(net_dir, dev, "wireless")):
                    self.iface = dev
                    return self.iface
        return None

    def read(self) -> Optional[Sample]:
        # An explicitly empty physical-AP inventory is deny-all. Return before
        # invoking nmcli/iw capture commands; in particular, do not fall
        # through to the unrestricted neighbor-list path.
        if self.physical_ap_mode and not self._allow_ap_by_bssid:
            return None
        if self.strict_own_network:
            return self._read_iw_strict()
        if self._mode == "nmcli":
            return self._read_nmcli()
        return self._read_iw()

    def _read_iw_strict(self) -> Optional[Sample]:
        """Read only connection-specific telemetry; never scan for neighbors."""
        if not self.allow_bssids and not self._allow_ap_by_bssid:
            return None
        iface = self._iface()
        if not iface:
            return None
        txt = _run(["iw", "dev", iface, "link"])
        association = re.search(
            r"(?m)^Connected to (\S+)(?:\s+\(on [^)]+\))?\s*$", txt)
        signal = re.search(
            r"(?m)^\s*signal:\s*(-?\d+(?:\.\d+)?)\s*dBm\s*$", txt)
        if not association or not signal:
            return None
        try:
            bssid = normalize_bssid(association.group(1))
            rssi = float(signal.group(1))
        except (ValueError, OverflowError):
            return None
        if not self._bssid_allowed(bssid):
            return None

        if self.physical_ap_mode:
            frequency = re.search(r"(?m)^\s*freq:\s*(\d{4,5})\s*$", txt)
            frequency_mhz = int(frequency.group(1)) if frequency else None
            return self._ap_link(
                bssid, rssi, frequency_mhz, primary=bssid)

        ssid_match = re.search(r"(?m)^\s*SSID: ?(.*)$", txt)
        sample = Sample(ts=time.time(), primary=bssid, unit="dBm")
        sample.links[bssid] = rssi
        if ssid_match and ssid_match.group(1):
            sample.ssids[bssid] = ssid_match.group(1)
        return sample

    def _read_nmcli(self) -> Optional[Sample]:
        if self.physical_ap_mode:
            return self._read_nmcli_physical_aps()
        # IN-USE,SIGNAL(0-100),SSID,BSSID — gives every visible AP at once.
        cmd = [
            "nmcli", "-t", "-e", "no", "-f",
            "IN-USE,SIGNAL,SSID,BSSID", "dev", "wifi", "list",
            "--rescan", "no",
        ]
        if self.iface:
            cmd.extend(["ifname", self.iface])
        txt = _run(cmd)
        if not txt.strip():
            return self._read_iw()
        s = Sample(
            ts=time.time(), unit="pseudo-dBm (NetworkManager SIGNAL %)",
            source_age_required=True)
        for line in txt.splitlines():
            # `nmcli -t` emits a leading space (" ") for empty IN-USE fields on
            # unassociated rows; BSSID is always 17 hex/colon chars at the end,
            # so SSIDs containing colons still match cleanly via greedy (.*).
            m = re.match(r"^\s*(\*?):(\d+):(.*):([0-9A-Fa-f:]{17})\s*$", line)
            if not m:
                continue
            in_use, sig, ssid, bssid = m.groups()
            bssid = bssid.upper()
            if bssid in self.ignore_bssids:
                continue
            if self.allow_bssids is not None and bssid not in self.allow_bssids:
                continue
            # nmcli renders an unavailable/hidden SSID as "--".
            if not self._ssid_allowed(ssid, hidden=ssid == "--"):
                continue
            if self.only_connected and in_use != "*":
                continue
            try:
                pct = float(sig)
            except ValueError:
                continue
            # nmcli SIGNAL is 0-100; this remains a proxy, not physical dBm.
            s.links[bssid] = percent_to_pseudo_dbm(pct)
            s.ssids[bssid] = ssid
            if in_use == "*":
                s.primary = bssid
        return self._annotate_nmcli_source_ages(s) if s.links else self._read_iw()

    def _read_nmcli_physical_aps(self) -> Optional[Sample]:
        """Capture only allowlisted radio BSSIDs, without requesting SSIDs."""
        cmd = [
            "nmcli", "-t", "-e", "no", "-f",
            "IN-USE,SIGNAL,FREQ,BSSID", "dev", "wifi", "list",
            "--rescan", "no",
        ]
        if self.iface:
            cmd.extend(["ifname", self.iface])
        txt = _run(cmd)
        if not txt.strip():
            return self._read_iw()

        source_observations = self._iw_source_observations()
        # Keep only one strongest authorized BSSID per physical AP and band.
        selected = {}
        for line in txt.splitlines():
            match = re.match(
                r"^\s*(\*?):(\d+):([^:]*):([0-9A-Fa-f:]{17})\s*$", line)
            if not match:
                continue
            in_use, signal_pct, frequency_text, raw_bssid = match.groups()
            try:
                bssid = normalize_bssid(raw_bssid)
            except ValueError:
                continue
            if not self._bssid_allowed(bssid):
                continue
            if self.only_connected and in_use != "*":
                continue
            frequency_mhz = _frequency_mhz(frequency_text)
            band = _radio_band(frequency_mhz)
            if band is None:
                continue
            try:
                rssi = percent_to_pseudo_dbm(float(signal_pct))
            except ValueError:
                continue
            ap_name = self._allow_ap_by_bssid[bssid]
            group = (ap_name, band)
            previous = selected.get(group)
            observation = source_observations.get(bssid)
            recent = bool(
                observation and observation[1] <= _SOURCE_FRESHNESS_SECONDS)
            previous_observation = previous[4] if previous else None
            previous_recent = bool(
                previous_observation and
                previous_observation[1] <= _SOURCE_FRESHNESS_SECONDS)
            if (previous is None or
                    (recent and not previous_recent) or
                    (recent == previous_recent and rssi > previous[1])):
                selected[group] = (
                    bssid, rssi, frequency_mhz, in_use == "*", observation)

        if not selected:
            return self._read_iw()

        sample = Sample(
            ts=time.time(), unit="pseudo-dBm (NetworkManager SIGNAL %)",
            source_age_required=True)
        for (ap_name, band), (bssid, rssi, frequency, in_use, observation) in selected.items():
            sample.links[bssid] = rssi
            sample.physical_aps[bssid] = ap_name
            sample.ap_locations[bssid] = self._ap_location_by_bssid.get(bssid, "")
            sample.bands[bssid] = band
            sample.frequencies_mhz[bssid] = frequency
            if in_use:
                sample.primary = bssid
            if observation is not None:
                sample.link_timestamps[bssid] = observation[0]
                sample.link_ages[bssid] = observation[1]
        return sample

    def _annotate_nmcli_source_ages(self, sample: Sample) -> Sample:
        """Attach kernel scan-cache observation ages to NetworkManager values."""
        observations = self._iw_source_observations()
        for bssid in sample.links:
            observation = observations.get(bssid.upper())
            if observation is None:
                continue
            source_ts, source_age = observation
            sample.link_timestamps[bssid] = source_ts
            sample.link_ages[bssid] = source_age
        return sample

    def _iw_source_observations(self) -> dict:
        iface = self._iface()
        if not iface or not shutil.which("iw"):
            return {}
        text = _run(["iw", "dev", iface, "scan", "dump"])
        wall_now = time.time()
        try:
            boot_now = time.clock_gettime(time.CLOCK_BOOTTIME)
        except (AttributeError, OSError, ValueError):
            boot_now = None
        return _iw_scan_observations(text, wall_now, boot_now)

    def _read_iw(self) -> Optional[Sample]:
        iface = self._iface()
        if not iface:
            return None
        txt = _run(["iw", "dev", iface, "link"])
        m = re.search(r"signal:\s*(-?\d+)\s*dBm", txt)
        b = re.search(r"Connected to ([0-9a-fA-F:]{17})", txt)
        sm = (None if self.physical_ap_mode else
              re.search(r"SSID: ?(.*)", txt))
        if not m:
            return None
        if (self.allow_ssids is not None or self.physical_ap_mode) and not b:
            return None
        bssid = b.group(1).upper() if b else "connected"
        if not self._bssid_allowed(bssid):
            return None
        if self.physical_ap_mode:
            frequency = re.search(r"(?m)^\s*freq:\s*(\d{4,5})\s*$", txt)
            frequency_mhz = int(frequency.group(1)) if frequency else None
            return self._ap_link(bssid, float(m.group(1)), frequency_mhz,
                                 primary=bssid)
        ssid = sm.group(1) if sm else ""
        if not self._ssid_allowed(ssid):
            return None
        s = Sample(ts=time.time(), primary=bssid, unit="dBm")
        s.links[bssid] = float(m.group(1))
        if sm:
            s.ssids[bssid] = ssid
        return s
