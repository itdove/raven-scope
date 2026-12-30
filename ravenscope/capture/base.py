"""Capture backend interface.

A backend's only job: every time `read()` is called, return a `Sample` holding
the current RSSI (or RSSI-proxy) for every access point it can currently see.
The engine takes care of timing, DSP, and state.
"""

from __future__ import annotations

import re
import time
import math
from dataclasses import dataclass, field
from typing import Dict, Iterable, Mapping, Optional

_BSSID_RE = re.compile(r"^[0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5}$")


def normalize_bssid(value: str) -> str:
    """Validate and normalize a colon-separated six-octet BSSID."""
    if not isinstance(value, str) or not _BSSID_RE.fullmatch(value):
        raise ValueError("BSSID must be six hexadecimal octets separated by colons")
    return value.upper()


def normalize_ap_allowlist(
        access_points: Optional[Mapping[str, Iterable[str]]]
        ) -> Optional[Dict[str, str]]:
    """Normalize AP definitions into an authorized BSSID-to-name map.

    Values are access-point inventory records with ``bssids`` and optional
    installation ``location`` metadata. ``None`` means that no explicit
    inventory was supplied; an empty mapping is an explicit deny-all
    inventory.
    """
    if access_points is None:
        return None
    if not isinstance(access_points, Mapping):
        raise ValueError("physical AP inventory must be a mapping")
    by_bssid = {}
    names = set()
    for raw_name, raw_bssids in access_points.items():
        name = raw_name.strip() if isinstance(raw_name, str) else ""
        if not name:
            raise ValueError("physical AP names must not be empty")
        if name in names:
            raise ValueError(f"duplicate physical AP name: {name}")
        names.add(name)
        if isinstance(raw_bssids, Mapping):
            raw_bssids = raw_bssids.get("bssids")
        if isinstance(raw_bssids, str):
            raise ValueError(f"physical AP {name!r} needs a BSSID list")
        try:
            bssids = list(raw_bssids)
        except TypeError as exc:
            raise ValueError(f"physical AP {name!r} needs a BSSID list") from exc
        if not bssids:
            raise ValueError(f"physical AP {name!r} needs at least one BSSID")
        for raw_bssid in bssids:
            bssid = normalize_bssid(raw_bssid)
            if bssid in by_bssid:
                if by_bssid[bssid] == name:
                    raise ValueError(
                        f"BSSID {bssid} is duplicated in physical AP {name!r}")
                raise ValueError(
                    f"BSSID {bssid} is assigned to more than one physical AP")
            by_bssid[bssid] = name
    return by_bssid


def normalize_ap_locations(
        access_points: Optional[Mapping[str, Iterable[str]]]
        ) -> Dict[str, str]:
    """Return authorized BSSID -> installation-location labels."""
    locations = {}
    for raw_name, raw_definition in (access_points or {}).items():
        name = raw_name.strip() if isinstance(raw_name, str) else ""
        location = (raw_definition.get("location", "")
                    if isinstance(raw_definition, Mapping) else "")
        if location is not None and not isinstance(location, str):
            raise ValueError(f"physical AP {name!r} location must be a string")
        location = location.strip() if location else ""
        raw_bssids = (raw_definition.get("bssids")
                      if isinstance(raw_definition, Mapping) else raw_definition)
        if isinstance(raw_bssids, str):
            continue
        try:
            for raw_bssid in raw_bssids:
                bssid = normalize_bssid(raw_bssid)
                if location:
                    locations[bssid] = location
        except TypeError:
            continue
    return locations


@dataclass
class Sample:
    ts: float
    # bssid -> rssi in dBm (negative; closer to 0 = stronger).
    # For percent-only platforms we convert to a pseudo-dBm so the DSP sees a
    # consistent scale: dBm ≈ percent/2 - 100.
    links: Dict[str, float] = field(default_factory=dict)
    ssids: Dict[str, str] = field(default_factory=dict)
    primary: Optional[str] = None      # the connected AP's bssid, if known
    unit: str = "dBm"                  # Physical or explicitly labeled proxy unit.
    physical_aps: Dict[str, str] = field(default_factory=dict)  # BSSID -> configured AP
    ap_locations: Dict[str, str] = field(default_factory=dict)  # BSSID -> installation location
    bands: Dict[str, str] = field(default_factory=dict)         # BSSID -> radio band
    frequencies_mhz: Dict[str, int] = field(default_factory=dict)
    # Source observation time and age, keyed by BSSID. These differ from `ts`
    # when a backend returns a cached scan result instead of a live reading.
    link_timestamps: Dict[str, float] = field(default_factory=dict)
    link_ages: Dict[str, float] = field(default_factory=dict)
    # Some backends (notably NetworkManager's scan list) cannot establish a
    # source timestamp without matching kernel scan-cache metadata. In that
    # case, missing per-link metadata is unavailable, not implicitly fresh.
    source_age_required: bool = False

    @property
    def n(self) -> int:
        return len(self.links)


@dataclass(frozen=True)
class ReceiverMeasurement:
    """Transport-independent measurement from one authorized sensing path."""

    receiver_id: str
    transmitter_bssid: Optional[str]
    measurement_type: str
    timestamp: float
    features: Dict[str, float]
    connected: bool = True
    fresh: bool = True
    frequency_mhz: Optional[int] = None

    def __post_init__(self):
        if not self.receiver_id:
            raise ValueError("measurement receiver_id must not be empty")
        object.__setattr__(
            self, "transmitter_bssid",
            normalize_bssid(self.transmitter_bssid)
            if self.transmitter_bssid else None)
        if self.measurement_type not in ("rssi", "csi"):
            raise ValueError("measurement_type must be rssi or csi")
        timestamp = float(self.timestamp)
        if not math.isfinite(timestamp):
            raise ValueError("measurement timestamp must be finite")
        object.__setattr__(self, "timestamp", timestamp)
        normalized = {}
        for name, value in self.features.items():
            value = float(value)
            if name and math.isfinite(value):
                normalized[str(name)] = value
        object.__setattr__(self, "features", normalized)
        frequency = self.frequency_mhz
        if frequency is not None:
            try:
                frequency_value = (
                    float("nan") if isinstance(frequency, bool)
                    else float(frequency))
            except (TypeError, ValueError, OverflowError):
                frequency_value = float("nan")
            if math.isfinite(frequency_value) and frequency_value > 0:
                object.__setattr__(
                    self, "frequency_mhz", int(round(frequency_value)))
            else:
                object.__setattr__(self, "frequency_mhz", None)

    @classmethod
    def from_mapping(cls, row: Mapping):
        signal_type = str(row.get("signal_type", ""))
        features = {}
        value = None
        try:
            value = float(row["value"])
        except (KeyError, TypeError, ValueError, OverflowError):
            if (row.get("frequency_mhz") is None and
                    not (signal_type == "rssi" and
                         row.get("rssi_dbm") is not None)):
                raise ValueError(
                    "measurement requires a numeric value or radio frequency")
        if signal_type == "rssi":
            raw_rssi = row.get("rssi_dbm")
            if raw_rssi is None:
                raw_rssi = value
            if raw_rssi is not None:
                features["rssi_dbm"] = raw_rssi
            score = row.get("motion_score")
            if score is None and row.get("metric") == "motion_score":
                score = value
            if score is not None:
                features["motion_score"] = score
        elif value is not None:
            features["motion_score"] = value
        quality = row.get("quality")
        if quality is not None:
            features["signal_quality"] = quality
        if signal_type == "rssi":
            baseline = row.get("rssi_baseline_dbm")
            if baseline is None:
                baseline = row.get("baseline")
            if baseline is not None:
                features["rssi_baseline"] = baseline
            deviation = row.get("rssi_deviation_db")
            if deviation is None and baseline is not None:
                raw_rssi = features.get("rssi_dbm")
                if raw_rssi is not None:
                    deviation = float(raw_rssi) - float(baseline)
            if deviation is not None:
                features["rssi_deviation_db"] = deviation
        return cls(
            receiver_id=str(row.get("receiver_id", "")),
            transmitter_bssid=(
                row.get("transmitter_bssid") or row.get("bssid") or None),
            measurement_type=signal_type,
            timestamp=row.get("timestamp", row.get("ts")),
            features=features,
            connected=row.get("connected", True) is not False,
            fresh=row.get("fresh", True) is not False,
            frequency_mhz=row.get("frequency_mhz"),
        )


class CaptureBackend:
    name = "base"
    #: human description shown in the capability report / dashboard
    description = "abstract backend"
    #: what physical quantity this backend yields
    quantity = "rssi"

    def available(self) -> bool:
        """Cheap check: can this backend run on this machine right now?"""
        return False

    def read(self) -> Optional[Sample]:
        """Return a fresh Sample, or None if nothing could be read."""
        raise NotImplementedError

    def close(self) -> None:
        pass


class NoRssiBackend(CaptureBackend):
    """Placeholder capture backend for a topology that uses CSI only."""

    name = "no-rssi"
    description = "No Linux Wi-Fi receiver configured"
    quantity = "rssi"

    def available(self) -> bool:
        return True

    def read(self) -> Optional[Sample]:
        return None

    def set_access_point_inventory(self, _access_points) -> None:
        """Accept topology reloads when this process has no RSSI receiver."""
        return None


def percent_to_pseudo_dbm(pct: float) -> float:
    """Map a 0-100 link-quality percentage to a pseudo-dBm scale so the DSP
    can treat every platform uniformly. -100 dBm (0%) .. -50 dBm (100%)."""
    pct = max(0.0, min(100.0, pct))
    return pct / 2.0 - 100.0
