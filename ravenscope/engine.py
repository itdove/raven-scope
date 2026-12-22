"""The sensing engine: the loop that turns WiFi readings into room state.

Runs in a background thread. Each tick it:
  1. reads a Sample from the capture backend,
  2. updates per-AP DSP (Hampel -> baseline -> motion energy -> coherence),
  3. fuses links into one room-energy value + coarse sector,
  4. drives the room state machine + anomaly detector,
  5. logs to SQLite and updates an atomic snapshot for the web UI.
"""

from __future__ import annotations

import math
import os
import threading
import time
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional

from .capture import CaptureBackend, Sample
from .capture.base import NoRssiBackend
from .capture.base import normalize_ap_allowlist, normalize_ap_locations
from .dsp import AnomalyZScore, LinkProcessor, LinkStats
from .fingerprint import FingerprintManager
from .fusion import dominant_sector, fuse_energy, sector_energies
from .state import RoomState, StateConfig
from .store import Store
from .topology import (
    enabled_sensing_links, load_topology, save_topology,
    topology_capture_allowlist,
)

_SECTOR_NAMES = ["left", "center", "right"]
_RSSI_RECONNECT_GRACE_SECONDS = 30.0
_RSSI_STALE_AFTER_SECONDS = 3.0
_RSSI_SOURCE_TIME_EPSILON = 0.0002


@dataclass
class Snapshot:
    ts: float = 0.0
    energy: float = 0.0
    z: float = 0.0
    state: str = "UNKNOWN"
    dwell: float = 0.0
    n_links: int = 0
    n_reliable: int = 0
    calibrating: bool = True
    calib_remaining: float = 0.0
    backend: str = ""
    backend_desc: str = ""
    unit: str = "dBm"
    sector: str = ""
    sector_conf: float = 0.0
    sectors: List[float] = field(default_factory=list)
    links: List[dict] = field(default_factory=list)
    activity_aps: List[dict] = field(default_factory=list)
    most_relevant_ap: Optional[dict] = None
    movement_location: Optional[str] = None
    movement_location_status: str = "not_estimated"
    topology_config_error: str = ""
    topology_config_reloaded_at: float = 0.0
    armed: bool = False
    alarm_active: bool = False
    arming_remaining: float = 0.0
    exit_delay_seconds: float = 60.0
    control_enabled: bool = False
    control_auth_required: bool = False
    ruview_note: str = ""
    ruview_installed: bool = False
    sensing_mode: str = "rssi"
    mode_status: str = "unknown"
    hybrid_fusion: str = "max"
    sensor_health: dict = field(default_factory=dict)
    access_points: List[dict] = field(default_factory=list)
    receivers: List[dict] = field(default_factory=list)
    sensing_links: List[dict] = field(default_factory=list)
    sensing_measurements: List[dict] = field(default_factory=list)
    topology_config_editable: bool = False
    fingerprint: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return self.__dict__.copy()


class SensingEngine:
    def __init__(self, backend: CaptureBackend, store: Optional[Store] = None,
                 interval: float = 0.4, calibrate_seconds: float = 30.0,
                 state_cfg: Optional[StateConfig] = None,
                 ruview_note: str = "", ruview_installed: bool = False,
                 topology_config_path: Optional[str] = None,
                 arm_state_store=None, exit_delay_seconds: float = 60.0,
                 control_enabled: bool = False,
                 control_auth_required: bool = False,
                  csi_backend=None,
                  rssi_backends=None,
                  rssi_backend_factory=None,
                  topology_config: Optional[dict] = None,
                 hybrid_fusion: str = "max",
                 hybrid_rssi_weight: float = 0.5):
        if hybrid_fusion not in ("max", "mean", "weighted"):
            raise ValueError("hybrid fusion must be max, mean, or weighted")
        if (not math.isfinite(hybrid_rssi_weight) or
                not 0.0 <= hybrid_rssi_weight <= 1.0):
            raise ValueError("hybrid RSSI weight must be between 0 and 1")
        if not math.isfinite(calibrate_seconds) or calibrate_seconds < 0:
            raise ValueError("calibration time must be finite and non-negative")
        if topology_config_path:
            topology_config_path = os.path.expanduser(topology_config_path)
        self.backend = backend
        self.csi_backend = csi_backend
        self._rssi_backend_factory = rssi_backend_factory
        self._rssi_backends = {}
        self._rssi_backend_interfaces = {}
        self.store = store
        self.interval = interval
        self.calibrate_seconds = calibrate_seconds
        self.procs: Dict[str, LinkProcessor] = {}
        self.order: List[str] = []
        self._snapshot_bssids: List[str] = []
        self._monitoring_radios: List[dict] = []
        self._monitoring_ap_by_bssid: Dict[str, str] = {}
        self._monitoring_location_by_bssid: Dict[str, str] = {}
        self._monitoring_allowlist = set()
        self._monitoring_has_explicit_allowlist = False
        self._initialize_monitoring_allowlist()
        if not math.isfinite(exit_delay_seconds) or exit_delay_seconds < 0:
            raise ValueError("exit delay must be a finite, non-negative number")
        self.exit_delay_seconds = float(exit_delay_seconds)
        self.arm_state_store = arm_state_store
        self.hybrid_fusion = hybrid_fusion
        self.hybrid_rssi_weight = float(hybrid_rssi_weight)
        self.topology_config_path = topology_config_path
        self.topology_config = (
            load_topology(topology_config_path)
            if topology_config_path else deepcopy(topology_config or {}))
        self._links_by_id = {}
        self._rssi_receiver_id = None
        self._rssi_receiver_ids = []
        self._csi_receiver_by_node = {}
        self._receiver_by_id = {
            receiver["id"]: receiver
            for receiver in self.topology_config.get("receivers", ())
        }
        self._last_csi_measurements = []
        self._last_rssi_measurements = []
        self._rssi_source_timestamps = {}
        self._rssi_fresh_bssids = set()
        self._rssi_path_status = {}
        self._calibration_generation = 0
        self._apply_topology_config(self.topology_config)
        supplied_rssi_backends = dict(rssi_backends or {})
        if self.topology_config:
            for receiver_id in self._rssi_receiver_ids:
                receiver = self._receiver_by_id[receiver_id]
                source = supplied_rssi_backends.pop(receiver_id, None)
                if source is None and not self._rssi_backends:
                    source = backend
                if source is None and self._rssi_backend_factory:
                    source = self._rssi_backend_factory(
                        receiver, topology_capture_allowlist(
                            self.topology_config))
                if source is not None:
                    self._rssi_backends[receiver_id] = source
                    self._rssi_backend_interfaces[receiver_id] = (
                        receiver["interface"])
            self.backend = self._rssi_backends.get(
                self._rssi_receiver_id, backend)
        elif backend is not None:
            self._rssi_backends[None] = backend
        self.control_enabled = bool(control_enabled)
        self.control_auth_required = bool(control_auth_required)
        self._lock = threading.Lock()
        self._control_lock = threading.Lock()
        self.armed, self.armed_at = (
            arm_state_store.load() if arm_state_store else (False, None))
        self.room = RoomState(state_cfg)
        self.anomaly = AnomalyZScore()
        self._rssi_calibration_started: Dict[str, float] = {}
        self._rssi_calibrated = set()
        self._rssi_retained_calibration: Dict[str, tuple] = {}
        self._rssi_last_valid_at: Optional[float] = None
        self._calibration_active = False
        self.snapshot = Snapshot(backend=backend.name,
                                 backend_desc=backend.description,
                                 armed=self.armed,
                                 arming_remaining=self._arming_remaining(
                                     self.armed, self.armed_at, time.time()),
                                 exit_delay_seconds=self.exit_delay_seconds,
                                 control_enabled=self.control_enabled,
                                 control_auth_required=self.control_auth_required,
                                 ruview_note=ruview_note,
                                 ruview_installed=ruview_installed,
                                 sensing_mode=self.sensing_mode,
                                 hybrid_fusion=self.hybrid_fusion,
                                 mode_status="unknown",
                                  sensor_health={
                                      "rssi": self._empty_sensor_health(),
                                      "csi": self._empty_sensor_health(),
                                  },
                                  access_points=self._configured_access_points(),
                                  receivers=self._configured_receivers(),
                                  sensing_links=self._configured_sensing_links(),
                                   topology_config_editable=bool(topology_config_path))
        self.fingerprint_manager = FingerprintManager(store)
        self.fingerprint_manager.update_topology(self.topology_config)
        self.snapshot.fingerprint = self.fingerprint_manager.snapshot()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._listeners: List[Callable[[dict], None]] = []
        self._config_signature = self._file_signature(topology_config_path)
        self._last_config_check = 0.0
        self._config_lock = threading.Lock()
        self._t_start = 0.0

    @staticmethod
    def _empty_sensor_health() -> dict:
        return {
            "connection": "disconnected",
            "connected": False,
            "freshness": "unavailable",
            "sample_age": None,
            "fresh_observations": 0,
            "active_links": 0,
            "signal_quality": None,
            "calibrated": False,
            "calibration_state": "unavailable",
            "calibration_remaining": 0.0,
            "motion_score": None,
        }

    def _apply_topology_config(self, config: dict) -> None:
        access_points = {
            ap["id"]: ap for ap in (config or {}).get("access_points", ())
        }
        receivers = {
            receiver["id"]: receiver
            for receiver in (config or {}).get("receivers", ())
        }
        self._receiver_by_id = receivers
        self._access_point_by_bssid = {}
        self._monitoring_ap_by_bssid = {}
        self._monitoring_location_by_bssid = {}
        self._monitoring_allowlist = set()
        for ap in access_points.values():
            for bssid in ap["bssids"]:
                self._access_point_by_bssid[bssid] = ap
                self._monitoring_allowlist.add(bssid)
                self._monitoring_ap_by_bssid[bssid] = ap["name"]
                self._monitoring_location_by_bssid[bssid] = ap["location"]
        self._monitoring_has_explicit_allowlist = bool(access_points)

        self._links_by_id = {
            link["id"]: dict(link)
            for link in (config or {}).get("sensing_links", ())
        }
        self._rssi_receiver_ids = []
        self._rssi_receiver_id = None
        self._csi_receiver_by_node = {}
        for link in enabled_sensing_links(config or {}):
            receiver = receivers[link["receiver"]]
            if link["measurement"] == "rssi":
                if receiver["id"] not in self._rssi_receiver_ids:
                    self._rssi_receiver_ids.append(receiver["id"])
            else:
                self._csi_receiver_by_node[receiver["node_id"]] = receiver["id"]
        self._rssi_receiver_id = (
            self._rssi_receiver_ids[0] if self._rssi_receiver_ids else None)
        self.sensing_mode = self._current_sensing_mode()

        if self.csi_backend:
            node_configurations = {}
            for node_id, receiver_id in self._csi_receiver_by_node.items():
                receiver = receivers[receiver_id]
                node_configurations[node_id] = {
                    "allowed_sources": receiver["allowed_sources"],
                    "calibration_seconds": receiver["calibration_seconds"],
                }
            setter = getattr(
                self.csi_backend, "set_node_configurations", None)
            if setter:
                setter(node_configurations, self._monitoring_allowlist)

    def _configured_sensing_links(self) -> List[dict]:
        if not self.topology_config:
            return []
        receivers = {
            receiver["id"]: receiver
            for receiver in self.topology_config["receivers"]
        }
        rows = []
        for link in self.topology_config["sensing_links"]:
            receiver = receivers[link["receiver"]]
            row = {
                "id": link["id"],
                "receiver": receiver["id"],
                "receiver_name": receiver["name"],
                "receiver_location": receiver["location"],
                "receiver_type": receiver["type"],
                "measurement": link["measurement"],
                "enabled": link["enabled"],
                "transmitter_count": len(self._monitoring_allowlist),
            }
            if receiver["type"] == "esp32_csi":
                row["node_id"] = receiver["node_id"]
            rows.append(row)
        return rows

    def _configured_access_points(self) -> List[dict]:
        return [
            {
                "id": ap["id"], "name": ap["name"],
                "location": ap["location"], "bssids": list(ap["bssids"]),
            }
            for ap in self.topology_config.get("access_points", ())
        ]

    def _configured_receivers(self) -> List[dict]:
        return [
            {
                "id": receiver["id"], "name": receiver["name"],
                "type": receiver["type"], "location": receiver["location"],
                **({"interface": receiver["interface"]}
                   if receiver["type"] == "linux_wifi" else
                   {"node_id": receiver["node_id"]}),
            }
            for receiver in self.topology_config.get("receivers", ())
        ]

    def _current_sensing_mode(self) -> str:
        if not self.topology_config:
            return "rssi"
        measurements = {
            link["measurement"] for link in self._links_by_id.values()
            if link["enabled"]
        }
        has_rssi = "rssi" in measurements
        has_csi = "csi" in measurements
        if has_rssi and has_csi:
            return "hybrid"
        if has_csi:
            return "csi"
        return "rssi" if has_rssi else "none"

    def set_sensing_link_enabled(self, link_id: str, enabled: bool) -> dict:
        """Enable or disable a configured measurement link atomically."""
        if not self.topology_config_path:
            raise PermissionError("sensing-link controls require --config")
        if type(enabled) is not bool:
            raise ValueError("enabled must be a boolean")
        with self._config_lock:
            config = load_topology(self.topology_config_path)
            found = next(
                (link for link in config["sensing_links"]
                 if link["id"] == link_id), None)
            if found is None:
                raise ValueError("sensing link is not present in the configuration")
            found["enabled"] = enabled
            save_topology(self.topology_config_path, config)
        if not self.reload_topology_config():
            raise ValueError("saved sensing-link setting could not be applied")
        return self.get_snapshot()

    def recalibrate(self, bssid: Optional[str] = None) -> dict:
        """Reset all baselines, or just one authorized RSSI transmitter."""
        with self._config_lock:
            mode = self._current_sensing_mode()
            if mode == "none":
                raise ValueError("enable a sensing link before recalibrating")
            if bssid is not None:
                return self._recalibrate_bssid_locked(bssid, mode)

            self._calibration_generation += 1
            self.procs.clear()
            self.order.clear()
            self._snapshot_bssids.clear()
            self._rssi_calibration_started.clear()
            self._rssi_calibrated.clear()
            self._rssi_retained_calibration.clear()
            self._rssi_last_valid_at = None
            self._monitoring_radios = []
            self._last_rssi_measurements = []
            self._last_csi_measurements = []

            durations = []
            if mode in ("rssi", "hybrid"):
                durations.append(self.calibrate_seconds)
            if mode in ("csi", "hybrid"):
                durations.extend(
                    self._receiver_by_id[receiver_id]["calibration_seconds"]
                    for receiver_id in self._csi_receiver_by_node.values())
                reset = getattr(self.csi_backend, "reset_calibration", None)
                if reset:
                    reset()

            self.room = RoomState(self.room.cfg)
            self.anomaly = AnomalyZScore()
            self._calibration_active = False
            now = time.time()
            self._record_calibration_status(True, now)
            with self._lock:
                self.snapshot.ts = now
                self.snapshot.energy = 0.0
                self.snapshot.z = 0.0
                self.snapshot.state = "CALIBRATING"
                self.snapshot.dwell = 0.0
                self.snapshot.n_links = 0
                self.snapshot.n_reliable = 0
                self.snapshot.calibrating = True
                self.snapshot.calib_remaining = max(durations, default=0.0)
                self.snapshot.links = []
                self.snapshot.activity_aps = []
                self.snapshot.most_relevant_ap = None
                self.snapshot.sensing_measurements = []
                self.snapshot.sector = ""
                self.snapshot.sector_conf = 0.0
                self.snapshot.sectors = [0.0, 0.0, 0.0]
                self.snapshot.alarm_active = False
                self.snapshot.sensing_mode = mode
                self.snapshot.mode_status = "calibrating"
                self.snapshot.sensor_health = {
                    "rssi": self._empty_sensor_health(),
                    "csi": self._empty_sensor_health(),
                }
                payload = self.snapshot.to_dict()
                listeners = list(self._listeners)

        for listener in listeners:
            try:
                listener(payload)
            except Exception:
                pass
        return payload

    def _recalibrate_bssid_locked(self, bssid: str, mode: str) -> dict:
        """Reset one transmitter's RSSI/CSI routes, preserving other baselines."""
        if not isinstance(bssid, str):
            raise ValueError("BSSID must be a configured transmitter")
        normalized = bssid.strip().upper()
        if normalized not in self._access_point_by_bssid:
            raise ValueError("BSSID is not configured")
        reset_rssi = (
            mode in ("rssi", "hybrid") and self._rssi_receiver_id is not None)
        csi_nodes = (
            list(self._csi_receiver_by_node)
            if mode in ("csi", "hybrid") and self.csi_backend is not None
            else [])
        if not reset_rssi and not csi_nodes:
            raise ValueError(
                "per-BSSID recalibration requires an enabled sensing link")

        self._calibration_generation += 1
        if reset_rssi:
            self._drop_rssi_processor(normalized)
            self.order = [item for item in self.order if item != normalized]
        reset_csi_measurement = getattr(
            self.csi_backend, "reset_measurement", None)
        if reset_csi_measurement:
            for node_id in csi_nodes:
                reset_csi_measurement(node_id, normalized)
        self._last_rssi_measurements = [
            row for row in self._last_rssi_measurements
            if str(row.get("bssid", "")).upper() != normalized
        ]
        self._last_csi_measurements = [
            row for row in self._last_csi_measurements
            if (str(row.get("bssid", "")).upper() != normalized or
                row.get("node_id") not in csi_nodes)
        ]
        self._monitoring_radios = [
            row for row in self._monitoring_radios
            if str(row.get("bssid", "")).upper() != normalized
        ]

        with self._lock:
            remaining = [
                (bssid_key, link)
                for bssid_key, link in zip(
                    self._snapshot_bssids, self.snapshot.links)
                if bssid_key != normalized
            ]
            self._snapshot_bssids = [item[0] for item in remaining]
            self.snapshot.links = [item[1] for item in remaining]
            self.snapshot.n_links = len(remaining)
            self.snapshot.n_reliable = sum(
                bool(link.get("reliable")) for _, link in remaining)
            activity_aps = self._activity_ap_summary({
                key: processor.stats
                for key, processor in self.procs.items()
            })
            self.snapshot.activity_aps = activity_aps
            self.snapshot.most_relevant_ap = self._most_relevant_ap(
                activity_aps)
            self.snapshot.sensing_measurements = (
                self._last_rssi_measurements + self._last_csi_measurements)
            payload = self.snapshot.to_dict()
            listeners = list(self._listeners)

        for listener in listeners:
            try:
                listener(payload)
            except Exception:
                pass
        return payload

    def set_armed(self, armed: bool) -> dict:
        """Persist and publish an authenticated caller's requested arm state."""
        if type(armed) is not bool:
            raise ValueError("armed must be a boolean")
        if not self.control_enabled:
            raise PermissionError("dashboard arm control is not configured")
        with self._control_lock:
            now = time.time()
            with self._lock:
                if armed == self.armed:
                    return self.snapshot.to_dict()
            armed_at = now if armed else None
            if self.arm_state_store:
                self.arm_state_store.save(armed, armed_at)
            with self._lock:
                previous_alarm_active = self.snapshot.alarm_active
                self.armed = armed
                self.armed_at = armed_at
                self.snapshot.armed = armed
                (self.snapshot.arming_remaining,
                 self.snapshot.alarm_active) = self._alarm_status(
                     self.snapshot.state, now)
                alarm_active = self.snapshot.alarm_active
                # Arming starts a fresh exit delay. Disarming always clears the
                # prior alarm immediately, but leaves sensing/state untouched.
                payload = self.snapshot.to_dict()
                listeners = list(self._listeners)
            if self.store:
                self.store.log_event(
                    now, "armed" if armed else "disarmed",
                    "Alarm armed" if armed else "Alarm disarmed")
                if previous_alarm_active and not alarm_active:
                    self.store.log_event(now, "alarm_clear", "Alarm cleared")
                elif not previous_alarm_active and alarm_active:
                    self.store.log_event(now, "alarm_trigger", "Alarm active")
            self._emit_event(
                "armed" if armed else "disarmed",
                "Alarm armed" if armed else "Alarm disarmed", now)
            if previous_alarm_active and not alarm_active:
                self._emit_event("alarm_clear", "Alarm cleared", now)
            elif not previous_alarm_active and alarm_active:
                self._emit_event("alarm_trigger", "Alarm active", now)
            for listener in listeners:
                try:
                    listener(payload)
                except Exception:
                    pass
            return payload

    def _alarm_status(self, state: str, now: float):
        remaining = self._arming_remaining(self.armed, self.armed_at, now)
        active = (
            self.armed and remaining <= 0 and state in ("MOTION", "ACTIVE"))
        return remaining, active

    def _refresh_alarm_snapshot(self, now: float) -> None:
        with self._lock:
            previous_active = self.snapshot.alarm_active
            remaining, active = self._alarm_status(self.snapshot.state, now)
            changed = (
                self.snapshot.alarm_active != active or
                (self.snapshot.arming_remaining > 0) != (remaining > 0))
            self.snapshot.arming_remaining = remaining
            self.snapshot.alarm_active = active
            if not changed:
                return
            payload = self.snapshot.to_dict()
            listeners = list(self._listeners)
        if self.store and previous_active != active:
            self.store.log_event(
                now, "alarm_trigger" if active else "alarm_clear",
                "Alarm active" if active else "Alarm cleared")
        if previous_active != active:
            self._emit_event(
                "alarm_trigger" if active else "alarm_clear",
                "Alarm active" if active else "Alarm cleared", now)
        for listener in listeners:
            try:
                listener(payload)
            except Exception:
                pass

    def _arming_remaining(self, armed, armed_at, now: float) -> float:
        if not armed or armed_at is None:
            return 0.0
        return max(0.0, float(armed_at) + self.exit_delay_seconds - now)

    def _initialize_monitoring_allowlist(self) -> None:
        """Reuse the capture backend's already-validated private allowlist."""
        candidates = [self.backend, getattr(self.backend, "_inner", None)]
        physical = {}
        locations = {}
        explicit = None
        for backend in candidates:
            if backend is None:
                continue
            physical = (getattr(backend, "_physical_ap_by_bssid", None) or
                        getattr(backend, "_allow_ap_by_bssid", None) or physical)
            locations = (getattr(backend, "_ap_location_by_bssid", None) or
                         locations)
            candidate = (getattr(backend, "_allow_bssids", None) or
                         getattr(backend, "allow_bssids", None))
            if candidate is not None:
                explicit = set(candidate)
        self._monitoring_ap_by_bssid = {
            bssid.upper(): name for bssid, name in (physical or {}).items()
        }
        self._monitoring_location_by_bssid = {
            bssid.upper(): location for bssid, location in (locations or {}).items()
        }
        self._monitoring_has_explicit_allowlist = (
            bool(self._monitoring_ap_by_bssid) or explicit is not None)
        if self._monitoring_ap_by_bssid:
            self._monitoring_allowlist = set(self._monitoring_ap_by_bssid)
            if explicit is not None:
                self._monitoring_allowlist.intersection_update(
                    bssid.upper() for bssid in explicit)
        else:
            self._monitoring_allowlist = {
                bssid.upper() for bssid in (explicit or ())
            }

    def get_monitoring(self) -> dict:
        """Return monitoring status with authorized, AP-grouped attribution."""
        with self._lock:
            state = self.snapshot.state
            score = self.snapshot.energy
            armed = self.snapshot.armed
            alarm_active = self.snapshot.alarm_active
            arming_remaining = self.snapshot.arming_remaining
            sensing_mode = self.snapshot.sensing_mode
            mode_status = self.snapshot.mode_status
            sensor_health = deepcopy(self.snapshot.sensor_health)
            access_points = deepcopy(self.snapshot.access_points)
            receivers = deepcopy(self.snapshot.receivers)
            sensing_links = deepcopy(self.snapshot.sensing_links)
            has_allowlist = self._monitoring_has_explicit_allowlist
            allowlist = set(self._monitoring_allowlist)
            radios = deepcopy(self._monitoring_radios)
        if has_allowlist:
            radios = [
                radio for radio in radios
                if radio.get("bssid") in allowlist
            ]
        else:
            radios = [dict(radio, bssid=None) for radio in radios]
        unknown = state in ("UNKNOWN", "DEGRADED", "CALIBRATING")
        raw_motion = state in ("MOTION", "ACTIVE")
        if unknown:
            motion = False if self.control_enabled and not armed else None
        else:
            motion = raw_motion and (armed or not self.control_enabled)
        aps = self._group_monitoring_radios(radios)
        if sensing_mode == "hybrid":
            for ap in aps:
                ap["evidence_sensor"] = "rssi"
        attributed = (
            sensing_mode == "rssi" and bool(aps) and
            all(ap["source_determined"] for ap in aps))
        summary = "No motion-related signal detected"
        if state == "UNKNOWN":
            summary = "Selected sensor unavailable — motion status unknown"
        elif state == "DEGRADED":
            summary = "Hybrid sensing degraded — motion status unknown"
        elif state == "CALIBRATING":
            summary = "Selected sensor calibration in progress — motion status unknown"
        elif raw_motion and self.control_enabled and not armed:
            summary = "Motion-related signal variation — alarm disarmed"
        elif motion:
            if sensing_mode == "hybrid":
                summary = (
                    "Hybrid motion-related signal variation — source cannot be determined")
            elif not attributed:
                summary = (
                    "Motion-related signal variation — source cannot be determined")
            else:
                names = [ap["name"] for ap in aps]
                summary = "Motion-related signal variation — " + ", ".join(names)
        location = None
        if sensing_mode == "rssi" and len(aps) == 1 and aps[0]["source_determined"]:
            location = aps[0]["location"]
        return {
            "armed": armed,
            "alarm_active": alarm_active,
            "arming_remaining": arming_remaining,
            "sensing_mode": sensing_mode,
            "mode_status": mode_status,
            "sensor_health": sensor_health,
            "access_points": access_points,
            "receivers": receivers,
            "sensing_links": sensing_links,
            "detection": {
                "motion": motion,
                "alarm_active": alarm_active,
                "armed": armed,
                "state": state,
                "sensing_mode": sensing_mode,
                "mode_status": mode_status,
                "score": score,
                "motion_score": score,
                "summary": summary,
                "source_determined": attributed,
                "source_status": "attributed" if attributed else "undetermined",
                "location": location,
                "location_type": "ap_installation",
                "movement_location": None,
                "contributing_aps": aps,
                "contributing_links": [
                    link for link in sensing_links
                    if link["enabled"] and
                    (sensing_mode == "hybrid" or
                     link["measurement"] == sensing_mode)
                ],
            },
        }

    @staticmethod
    def _group_monitoring_radios(radios: List[dict]) -> List[dict]:
        grouped = {}
        for radio in radios:
            name = radio.get("name")
            bssid = radio.get("bssid")
            wifi_name = radio.get("wifi_name")
            if radio.get("source_determined") and name:
                key = ("ap", name)
            elif bssid:
                key = ("bssid", bssid)
            elif wifi_name:
                key = ("wifi", wifi_name)
            else:
                key = ("unknown",)
            ap = grouped.setdefault(key, {
                "name": name,
                "wifi_name": wifi_name,
                "location": (radio.get("location")
                             if radio.get("source_determined") else None),
                "location_type": "ap_installation",
                "source_determined": bool(radio.get("source_determined")),
                "score": 0.0,
                "motion_score": 0.0,
                "radios": [],
            })
            ap["score"] = max(ap["score"], radio["score"])
            ap["radios"].append({
                "bssid": bssid,
                "band": radio.get("band"),
                "score": radio["score"],
                "motion_score": radio["score"],
                "sensing_link_id": radio.get("sensing_link_id"),
                "receiver_id": radio.get("receiver_id"),
                "receiver_name": radio.get("receiver_name"),
                "receiver_location": radio.get("receiver_location"),
            })
        result = []
        for ap in grouped.values():
            if ap["name"] is None and ap["wifi_name"]:
                ap["name"] = ap["wifi_name"]
            ap["score"] = round(ap["score"], 3)
            ap["motion_score"] = ap["score"]
            ap["radios"].sort(key=lambda radio: (
                radio["band"] or "", radio["bssid"] or ""))
            result.append(ap)
        return sorted(result, key=lambda ap: ap["score"], reverse=True)

    def _monitoring_radios_for_sample(self, sample,
                                      bssids=None) -> List[dict]:
        radios = []
        for bssid in (sample.links if bssids is None else bssids):
            stats = self.procs.get(bssid)
            if not stats or stats.stats.samples < 5 or stats.stats.energy <= 0:
                continue
            normalized = bssid.upper()
            is_allowed = normalized in self._monitoring_allowlist
            if self._monitoring_has_explicit_allowlist and not is_allowed:
                continue
            ap_name = self._monitoring_ap_by_bssid.get(normalized)
            wifi_name = sample.ssids.get(bssid, "") or stats.stats.ssid
            radio = {
                # With no explicit BSSID/AP allowlist, use SSID only. The raw
                # BSSID is absent rather than treating every captured neighbor
                # as authorized for disclosure.
                "bssid": normalized if is_allowed else None,
                "name": ap_name or (wifi_name or (normalized if is_allowed else None)),
                "wifi_name": wifi_name or None,
                "location": self._monitoring_location_by_bssid.get(normalized),
                "source_determined": bool(ap_name),
                "band": (sample.bands.get(bssid) or stats.stats.band or None),
                "score": round(stats.stats.energy, 3),
            }
            if self._rssi_receiver_id:
                radio.update({
                    "sensing_link_id": self._measurement_link_id(
                        self._rssi_receiver_id, normalized, "rssi"),
                    "receiver_id": self._rssi_receiver_id,
                    "receiver_name": self._receiver_by_id[
                        self._rssi_receiver_id]["name"],
                    "receiver_location": self._receiver_by_id[
                        self._rssi_receiver_id]["location"],
                })
            radios.append(radio)
        return radios

    def _classify_rssi_sample(self, sample, receiver_id: Optional[str] = None,
                              now: Optional[float] = None):
        """Return only new, sufficiently recent observations for DSP updates."""
        if not sample or not sample.links:
            return None, {}
        receiver_id = receiver_id or self._rssi_receiver_id
        now = time.time() if now is None else float(now)
        fresh_links = {}
        statuses = {}
        for bssid, value in sample.links.items():
            normalized = bssid.upper()
            source_ts = sample.link_timestamps.get(
                bssid, sample.link_timestamps.get(normalized))
            if source_ts is None:
                age = sample.link_ages.get(
                    bssid, sample.link_ages.get(normalized))
                if age is not None and not sample.source_age_required:
                    source_ts = sample.ts - max(0.0, float(age))
                elif sample.source_age_required:
                    status = {
                        "freshness": "unavailable", "fresh": False,
                        "connected": False, "sample_age": None,
                        "timestamp": None,
                    }
                    statuses[bssid] = status
                    self._rssi_path_status[(receiver_id, normalized)] = status
                    continue
                else:
                    source_ts = sample.ts
            try:
                source_ts = float(source_ts)
            except (TypeError, ValueError, OverflowError):
                source_ts = float("nan")
            if not math.isfinite(source_ts):
                status = {
                    "freshness": "unavailable", "fresh": False,
                    "connected": False, "sample_age": None,
                    "timestamp": None,
                }
                statuses[bssid] = status
                self._rssi_path_status[(receiver_id, normalized)] = status
                continue

            age = max(0.0, now - source_ts)
            path = (receiver_id, normalized)
            previous_ts = self._rssi_source_timestamps.get(path)
            new_observation = (
                previous_ts is None or
                source_ts > previous_ts + _RSSI_SOURCE_TIME_EPSILON)
            if age > _RSSI_STALE_AFTER_SECONDS:
                freshness = "stale"
                is_fresh = False
            elif new_observation:
                freshness = "fresh"
                is_fresh = True
                fresh_links[bssid] = value
                self._rssi_source_timestamps[path] = source_ts
            else:
                freshness = "cached"
                is_fresh = False
            status = {
                "freshness": freshness, "fresh": is_fresh,
                "connected": True, "sample_age": age,
                "timestamp": source_ts,
            }
            statuses[bssid] = status
            self._rssi_path_status[path] = status

        if not fresh_links:
            return None, statuses
        keys = set(fresh_links)
        fresh_sample = Sample(
            ts=sample.ts, links=fresh_links,
            ssids={key: value for key, value in sample.ssids.items()
                   if key in keys},
            primary=sample.primary if sample.primary in keys else None,
            unit=sample.unit,
            physical_aps={key: value for key, value in sample.physical_aps.items()
                          if key in keys},
            ap_locations={key: value for key, value in sample.ap_locations.items()
                          if key in keys},
            bands={key: value for key, value in sample.bands.items()
                   if key in keys},
            frequencies_mhz={
                key: value for key, value in sample.frequencies_mhz.items()
                if key in keys},
            link_timestamps={
                key: value for key, value in sample.link_timestamps.items()
                if key in keys},
            link_ages={
                key: value for key, value in sample.link_ages.items()
                if key in keys},
            source_age_required=sample.source_age_required)
        return fresh_sample, statuses

    def _persist_rssi_signals(self, sample,
                              receiver_id: Optional[str] = None,
                              statuses=None) -> List[dict]:
        receiver_id = receiver_id or self._rssi_receiver_id
        if (not sample or not sample.links or
                receiver_id not in self._rssi_receiver_ids):
            return []
        statuses = statuses or {}
        measurements = []
        receiver = self._receiver_by_id[receiver_id]
        for bssid, rssi in sample.links.items():
            normalized = bssid.upper()
            ap = self._access_point_by_bssid.get(normalized)
            if not ap:
                continue
            processor = (
                self.procs.get(bssid)
                if receiver_id == self._rssi_receiver_id else None)
            stats = processor.stats if processor else None
            status = statuses.get(bssid, {})
            source_ts = status.get("timestamp")
            if source_ts is None:
                source_ts = sample.ts
            measurements.append({
                "ts": source_ts,
                "link_id": self._measurement_link_id(
                    receiver_id, normalized, "rssi"),
                "access_point_id": ap["id"],
                "access_point_name": ap["name"],
                "access_point_location": ap["location"],
                "bssid": normalized,
                "receiver_id": receiver_id,
                "receiver_name": receiver["name"],
                "receiver_location": receiver["location"],
                "signal_type": "rssi",
                "value": rssi,
                "baseline": stats.baseline if stats else None,
                "quality": max(0.0, min(1.0, (rssi + 100.0) / 50.0)),
                "metric": "rssi",
                "unit": sample.unit,
                "band": sample.bands.get(bssid),
                "connected": status.get("connected", True),
                "fresh": status.get("fresh", True),
                "freshness": status.get("freshness", "fresh"),
                "sample_age": status.get("sample_age"),
                "calibrated": (
                    bssid in self._rssi_calibrated
                    if receiver_id == self._rssi_receiver_id else False),
            })
        if self.store:
            self.store.log_signal_measurements(
                [row for row in measurements if row["fresh"]],
                self._authorized_measurement_routes())
        return measurements

    def _persist_csi_signals(self, observation, wall_now: float) -> List[dict]:
        if not observation:
            return []
        monotonic_now = time.monotonic()
        measurements = []
        for health in getattr(observation, "measurements", ()) or ():
            node_id = health.get("node_id")
            receiver_id = self._csi_receiver_by_node.get(node_id)
            bssid = health.get("transmitter_mac")
            ap = self._access_point_by_bssid.get(bssid)
            if not receiver_id or not ap:
                continue
            if not health.get("connected"):
                continue
            score = health.get("motion_score") if health.get("calibrated") else None
            sample_time = health.get("sample_time")
            if sample_time is not None:
                ts = wall_now - max(0.0, monotonic_now - sample_time)
            else:
                age = health.get("sample_age")
                if age is None:
                    continue
                ts = wall_now - max(0.0, age)
            receiver = self._receiver_by_id[receiver_id]
            row = {
                "ts": ts,
                "link_id": self._measurement_link_id(
                    receiver_id, bssid, "csi"),
                "access_point_id": ap["id"],
                "access_point_name": ap["name"],
                "access_point_location": ap["location"],
                "bssid": bssid,
                "receiver_id": receiver_id,
                "receiver_name": receiver["name"],
                "receiver_location": receiver["location"],
                "node_id": node_id,
                "signal_type": "csi",
                "value": score,
                "baseline": None,
                "quality": health.get("signal_quality"),
                "metric": "motion_score",
                "unit": "score (0–1)",
                "connected": True,
                "fresh": bool(health.get("fresh")),
                "calibrated": bool(health.get("calibrated")),
            }
            measurements.append(row)
        persisted = [
            row for row in measurements
            if row["fresh"] and row["calibrated"] and row["value"] is not None
        ]
        if self.store:
            self.store.log_signal_measurements(
                persisted, self._authorized_measurement_routes())
        return measurements

    @staticmethod
    def _measurement_link_id(receiver_id: str, bssid: str,
                             signal_type: str) -> str:
        return f"{receiver_id}|{bssid.upper()}|{signal_type}"

    def _authorized_measurement_routes(self):
        return {
            (receiver_id, bssid, measurement)
            for measurement, receiver_ids in (
                ("rssi", set(self._rssi_receiver_ids)),
                ("csi", set(self._csi_receiver_by_node.values())),
            )
            for receiver_id in receiver_ids
            for bssid in self._monitoring_allowlist
        }

    def _record_calibration_status(self, active: bool, ts: float) -> None:
        active = bool(active)
        if active == self._calibration_active:
            return
        self._calibration_active = active
        if self.store:
            self.store.log_event(
                ts, "calibration_start" if active else "calibration_end",
                "Sensor calibration started" if active
                else "Sensor calibration completed")
        self._emit_event(
            "calibration_start" if active else "calibration_end",
            "Sensor calibration started" if active
            else "Sensor calibration completed", ts)

    def _route_rssi_sample(self, sample, receiver_id=None):
        if sample is None:
            return sample
        if not self.topology_config:
            return sample
        receiver_id = receiver_id or self._rssi_receiver_id
        if receiver_id not in self._rssi_receiver_ids:
            return None
        selected = set(self._monitoring_allowlist)
        links = {
            bssid: value for bssid, value in sample.links.items()
            if bssid.upper() in selected
        }
        if not links:
            return None
        keys = set(links)
        return Sample(
            ts=sample.ts, links=links,
            ssids={key: value for key, value in sample.ssids.items() if key in keys},
            primary=sample.primary if sample.primary in keys else None,
            unit=sample.unit,
            physical_aps={key: value for key, value in sample.physical_aps.items()
                          if key in keys},
            ap_locations={key: value for key, value in sample.ap_locations.items()
                          if key in keys},
            bands={key: value for key, value in sample.bands.items() if key in keys},
            frequencies_mhz={
                key: value for key, value in sample.frequencies_mhz.items()
                if key in keys},
            link_timestamps={
                key: value for key, value in sample.link_timestamps.items()
                if key in keys},
            link_ages={
                key: value for key, value in sample.link_ages.items()
                if key in keys},
            source_age_required=sample.source_age_required)

    def _calibrated_rssi_bssids(self, sample) -> set:
        """Return currently observed RSSI links with completed baselines."""
        if sample is None:
            return set()
        return set(sample.links).intersection(self._rssi_calibrated)

    @staticmethod
    def _file_signature(path: Optional[str]):
        if not path:
            return None
        try:
            stat = os.stat(path)
            return stat.st_ino, stat.st_mtime_ns, stat.st_size
        except OSError:
            return None

    def _prepare_rssi_backends(self, config: dict, access_points: dict):
        receivers = {
            receiver["id"]: receiver for receiver in config.get("receivers", ())
        }
        wanted = []
        for link in enabled_sensing_links(config):
            receiver_id = link["receiver"]
            receiver = receivers[receiver_id]
            if link["measurement"] == "rssi" and receiver_id not in wanted:
                wanted.append(receiver_id)

        prepared = {}
        interfaces = {}
        created = []
        try:
            for receiver_id in wanted:
                receiver = receivers[receiver_id]
                interface = receiver["interface"]
                source = self._rssi_backends.get(receiver_id)
                if (source is not None and
                        self._rssi_backend_interfaces.get(receiver_id) == interface):
                    pass
                else:
                    # A receiver ID may change while retaining the same physical
                    # interface; keep the source but fingerprint a new path ID.
                    previous_id = next((
                        old_id for old_id, old_interface
                        in self._rssi_backend_interfaces.items()
                        if old_interface == interface and
                        old_id in self._rssi_backends and
                        old_id not in wanted), None)
                    if previous_id is not None:
                        source = self._rssi_backends[previous_id]
                    elif self._rssi_backend_factory:
                        source = self._rssi_backend_factory(
                            receiver, access_points)
                        if source is None:
                            raise ValueError(
                                f"could not create RSSI receiver {receiver_id!r}")
                        created.append(source)
                    else:
                        raise ValueError(
                            f"RSSI receiver {receiver_id!r} needs a backend "
                            "factory to apply this topology change")
                setter = getattr(source, "set_access_point_inventory", None)
                if setter:
                    setter(access_points)
                prepared[receiver_id] = source
                interfaces[receiver_id] = interface
        except (OSError, RuntimeError, ValueError):
            for source in created:
                try:
                    source.close()
                except Exception:
                    pass
            raise
        return prepared, interfaces, created

    def reload_topology_config(self) -> bool:
        """Apply a valid topology edit without deleting history."""
        if not self.topology_config_path:
            return False
        try:
            signature_before = self._file_signature(self.topology_config_path)
            config = load_topology(self.topology_config_path)
            signature_after = self._file_signature(self.topology_config_path)
            if signature_before != signature_after:
                raise ValueError(
                    "topology config changed while being read; retrying")
            old_config = self.topology_config
            old_rssi_receiver_id = self._rssi_receiver_id
            old_rssi_interface = self._rssi_backend_interfaces.get(
                old_rssi_receiver_id)
            old_mode = self.sensing_mode
            access_points = topology_capture_allowlist(config)
            by_bssid = normalize_ap_allowlist(access_points) or {}
            locations = normalize_ap_locations(access_points)
            removed_backends = []
            with self._config_lock:
                prepared_backends, prepared_interfaces, _created = (
                    self._prepare_rssi_backends(config, access_points))
                old_backends = self._rssi_backends
                self.topology_config = deepcopy(config)
                self._apply_topology_config(config)
                self._rssi_backends = prepared_backends
                self._rssi_backend_interfaces = prepared_interfaces
                if self._rssi_receiver_id in prepared_backends:
                    self.backend = prepared_backends[self._rssi_receiver_id]
                elif not prepared_backends:
                    self.backend = NoRssiBackend()
                retained_ids = {id(source) for source in prepared_backends.values()}
                removed_backends = [
                    source for source in old_backends.values()
                    if id(source) not in retained_ids]
                new_rssi_receiver_id = self._rssi_receiver_id
                primary_source_changed = (
                    old_rssi_receiver_id != new_rssi_receiver_id or
                    old_rssi_interface != prepared_interfaces.get(
                        new_rssi_receiver_id))
                if primary_source_changed:
                    self._rssi_retained_calibration.clear()
                    self._rssi_calibrated.clear()
                    self._rssi_calibration_started.clear()
                    self._rssi_last_valid_at = None
                else:
                    self._rssi_retained_calibration = {
                        bssid: values
                        for bssid, values in self._rssi_retained_calibration.items()
                        if bssid in by_bssid
                    }
                    self._rssi_calibrated.intersection_update(by_bssid)
                if old_mode != self.sensing_mode:
                    self.room = RoomState(self.room.cfg)
                    self.anomaly = AnomalyZScore()
                for bssid in list(self.procs):
                    if (bssid not in by_bssid or
                            new_rssi_receiver_id is None or
                            primary_source_changed):
                        self._drop_rssi_processor(bssid)
                    else:
                        self.procs[bssid].stats.physical_ap = by_bssid[bssid]
                        self.procs[bssid].stats.location = locations.get(bssid, "")
                self.order = [bssid for bssid in self.order if bssid in self.procs]
                self._snapshot_bssids = [
                    bssid for bssid in self._snapshot_bssids
                    if (bssid in by_bssid and
                        new_rssi_receiver_id is not None and
                        not primary_source_changed)]
                self._config_signature = signature_after
                self.fingerprint_manager.update_topology(config)
            with self._lock:
                self.snapshot.topology_config_error = ""
                self.snapshot.topology_config_reloaded_at = time.time()
                self.snapshot.access_points = self._configured_access_points()
                self.snapshot.receivers = self._configured_receivers()
                self.snapshot.sensing_links = self._configured_sensing_links()
                self.snapshot.sensing_measurements = (
                    self._last_rssi_measurements + self._last_csi_measurements)
                self.snapshot.topology_config_editable = True
                self.snapshot.sensing_mode = self._current_sensing_mode()
                self.snapshot.fingerprint = self.fingerprint_manager.snapshot()
                if old_mode != self.snapshot.sensing_mode:
                    self.snapshot.state = "UNKNOWN"
                    self.snapshot.energy = 0.0
                    self.snapshot.z = 0.0
                    self.snapshot.dwell = 0.0
                    self.snapshot.alarm_active = False
                    self.snapshot.mode_status = "unknown"
                    self.snapshot.sensor_health = {
                        "rssi": self._empty_sensor_health(),
                        "csi": self._empty_sensor_health(),
                    }
                retained_links = []
                retained_bssids = []
                for bssid, link in zip(
                        self._snapshot_bssids, self.snapshot.links):
                    ap_name = by_bssid[bssid]
                    retained_links.append(dict(
                        link, physical_ap=ap_name, name=ap_name,
                        location=locations.get(bssid)))
                    retained_bssids.append(bssid)
                self.snapshot.links = retained_links
                self._snapshot_bssids = retained_bssids
                self._monitoring_radios = [
                    dict(
                        radio,
                        name=by_bssid[radio["bssid"]],
                        location=locations.get(radio["bssid"]),
                        source_determined=True,
                    )
                    for radio in self._monitoring_radios
                    if (radio.get("bssid") in self._monitoring_allowlist and
                        self._rssi_receiver_id is not None)
                ]
                link_stats = {b: p.stats for b, p in self.procs.items()}
                energy, n_reliable = fuse_energy(link_stats)
                sectors = sector_energies(link_stats, self.order, sectors=3)
                sector_index, sector_confidence = dominant_sector(sectors)
                self.snapshot.energy = round(energy, 4)
                self.snapshot.n_links = len(retained_links)
                self.snapshot.n_reliable = n_reliable
                self.snapshot.sector = (
                    _SECTOR_NAMES[sector_index] if sector_index >= 0 else "")
                self.snapshot.sector_conf = round(sector_confidence, 2)
                self.snapshot.sectors = [round(value, 3) for value in sectors]
                self.snapshot.activity_aps = self._activity_ap_summary({
                    bssid: proc.stats for bssid, proc in self.procs.items()
                })
                self.snapshot.most_relevant_ap = self._most_relevant_ap(
                    self.snapshot.activity_aps)
            self._broadcast_snapshot()
            for source in removed_backends:
                try:
                    source.close()
                except Exception:
                    pass
            return True
        except (OSError, RuntimeError, ValueError) as exc:
            with self._lock:
                self.snapshot.topology_config_error = str(exc)
            self._broadcast_snapshot()
            return False

    def _broadcast_snapshot(self) -> None:
        with self._lock:
            self.snapshot.access_points = self._configured_access_points()
            self.snapshot.receivers = self._configured_receivers()
            self.snapshot.sensing_links = self._configured_sensing_links()
            self.snapshot.sensing_measurements = (
                self._last_rssi_measurements + self._last_csi_measurements)
            self.snapshot.topology_config_editable = bool(
                self.topology_config_path)
            payload = self.snapshot.to_dict()
            listeners = list(self._listeners)
        for fn in listeners:
            try:
                fn(payload)
            except Exception:
                pass

    def _check_topology_config_reload(self, now: float) -> None:
        if (not self.topology_config_path or
                now - self._last_config_check < 1.0):
            return
        self._last_config_check = now
        signature = self._file_signature(self.topology_config_path)
        if signature != self._config_signature:
            self.reload_topology_config()

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        self._t_start = time.time()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2.0)
        backends = list(self._rssi_backends.values()) + [self.csi_backend]
        closed = set()
        for backend in backends:
            if backend is None:
                continue
            if id(backend) in closed:
                continue
            closed.add(id(backend))
            try:
                backend.close()
            except Exception:
                pass

    def add_listener(self, fn: Callable[[dict], None]) -> None:
        with self._lock:
            self._listeners.append(fn)

    def remove_listener(self, fn: Callable[[dict], None]) -> None:
        with self._lock:
            if fn in self._listeners:
                self._listeners.remove(fn)

    def get_snapshot(self) -> dict:
        with self._lock:
            return self.snapshot.to_dict()

    def start_fingerprint_session(self, room_id: str, activity: str) -> dict:
        status = self.fingerprint_manager.start_session(room_id, activity)
        with self._lock:
            self.snapshot.fingerprint = status
        self._broadcast_snapshot()
        return self.get_snapshot()

    def stop_fingerprint_session(self) -> dict:
        status = self.fingerprint_manager.stop_session()
        with self._lock:
            self.snapshot.fingerprint = status
        self._broadcast_snapshot()
        return self.get_snapshot()

    # -- main loop ---------------------------------------------------------
    def _run(self) -> None:
        while not self._stop.is_set():
            tick = time.time()
            self._check_topology_config_reload(tick)
            if self.store:
                self.store.prune_if_due(tick)
            sample = None
            csi_observation = None
            rssi_samples = {}
            self._rssi_fresh_bssids = set()
            with self._config_lock:
                mode = self._current_sensing_mode()
                calibration_generation = self._calibration_generation
                if self.topology_config:
                    for receiver_id in self._rssi_receiver_ids:
                        source = self._rssi_backends.get(receiver_id)
                        if source is None:
                            continue
                        try:
                            raw_sample = source.read()
                        except Exception:
                            raw_sample = None
                        rssi_samples[receiver_id] = self._route_rssi_sample(
                            raw_sample, receiver_id)
                    sample = rssi_samples.get(self._rssi_receiver_id)
                else:
                    try:
                        sample = self.backend.read()
                    except Exception:
                        sample = None
                    rssi_samples[None] = sample
                if self.csi_backend is not None:
                    try:
                        csi_observation = self.csi_backend.read()
                    except Exception:
                        csi_observation = None
                    self._last_csi_measurements = self._persist_csi_signals(
                        csi_observation, time.time())
                else:
                    self._last_csi_measurements = []

            strict = getattr(self.backend, "strict_own_network", False)
            physical_ap_mode = getattr(self.backend, "physical_ap_mode", False)
            valid_rssi_sample = False
            if sample and sample.links:
                invalid_strict_sample = strict and (
                    len(sample.links) != 1 or not sample.primary or
                    sample.primary not in sample.links)
                groups = [
                    (sample.physical_aps.get(bssid), sample.bands.get(bssid))
                    for bssid in sample.links
                ]
                invalid_ap_sample = physical_ap_mode and (
                    any(not ap or band not in ("2.4 GHz", "5 GHz")
                        for ap, band in groups) or len(set(groups)) != len(groups))
                if invalid_strict_sample or invalid_ap_sample:
                    with self._config_lock:
                        self._clear_private_capture()
                    sample = None
                else:
                    # Keep the RSSI DSP calibrated independently even when CSI
                    # is selected. Publishing is deferred until selected-mode
                    # evidence is known to be usable.
                    with self._config_lock:
                        if mode == self.sensing_mode:
                            rssi_energy = self._process(
                                sample, calibrating=True, publish=False,
                                per_radio_calibration=True)
                            if self._rssi_fresh_bssids:
                                self._rssi_last_valid_at = time.monotonic()
                        else:
                            rssi_energy = None
                            sample = None
            elif strict or physical_ap_mode:
                with self._config_lock:
                    last_valid = self._rssi_last_valid_at
                    preserve_calibration = (
                        last_valid is not None and
                        time.monotonic() - last_valid <=
                        _RSSI_RECONNECT_GRACE_SECONDS)
                    self._clear_private_capture(
                        preserve_calibration=preserve_calibration)
                    if not preserve_calibration:
                        self._rssi_last_valid_at = None
            else:
                rssi_energy = None

            now_wall = time.time()
            active_rssi_bssids = {
                bssid for bssid, processor in self.procs.items()
                if (processor.stats.last_observed_at is not None and
                    max(0.0, now_wall - processor.stats.last_observed_at) <=
                    _RSSI_STALE_AFTER_SECONDS)
            }
            valid_rssi_sample = bool(active_rssi_bssids)
            if not valid_rssi_sample:
                rssi_energy = None
                if not (sample and sample.links):
                    self._last_rssi_measurements = []
            secondary_rssi_measurements = []
            if self.topology_config:
                for receiver_id, receiver_sample in rssi_samples.items():
                    if receiver_id == self._rssi_receiver_id:
                        continue
                    _fresh_sample, statuses = self._classify_rssi_sample(
                        receiver_sample, receiver_id, now=now_wall)
                    secondary_rssi_measurements.extend(
                        self._persist_rssi_signals(
                            receiver_sample, receiver_id, statuses))
                self._last_rssi_measurements.extend(
                    secondary_rssi_measurements)

            rssi_quality = None
            rssi_calibration_remaining = 0.0
            rssi_usable_bssids = set()
            if valid_rssi_sample:
                values = [
                    self.procs[bssid].stats.last_rssi
                    for bssid in active_rssi_bssids
                ]
                rssi_quality = sum(
                    max(0.0, min(1.0, (value + 100.0) / 50.0))
                    for value in values) / len(values)
                now_mono = time.monotonic()
                rssi_usable_bssids = (
                    active_rssi_bssids.intersection(self._rssi_calibrated))
                rssi_calibration_remaining = max(
                    (
                        max(0.0, self.calibrate_seconds -
                            (now_mono - self._rssi_calibration_started.get(
                                bssid, now_mono)))
                        for bssid in active_rssi_bssids
                        if bssid not in self._rssi_calibrated
                    ),
                    default=0.0)
            rssi_calibrated = bool(rssi_usable_bssids)
            rssi_health = {
                "connection": "connected" if valid_rssi_sample else "disconnected",
                "connected": valid_rssi_sample,
                "freshness": (
                    "fresh" if self._rssi_fresh_bssids else
                    "cached" if valid_rssi_sample else
                    "stale" if self.procs else "unavailable"),
                "sample_age": (
                    round(max(
                        max(0.0, now_wall -
                            self.procs[bssid].stats.last_observed_at)
                        for bssid in active_rssi_bssids), 3)
                    if active_rssi_bssids else None),
                "fresh_observations": len(self._rssi_fresh_bssids),
                "active_links": len(active_rssi_bssids),
                "signal_quality": (round(rssi_quality, 3)
                                   if rssi_quality is not None else None),
                "calibrated": rssi_calibrated,
                "calibration_state": (
                    "ready" if rssi_calibrated else
                    "calibrating" if valid_rssi_sample else "unavailable"),
                "calibrated_links": len(rssi_usable_bssids),
                "calibrating_links": (
                    len(active_rssi_bssids) - len(rssi_usable_bssids)
                    if valid_rssi_sample else 0),
                "calibration_remaining": round(
                    rssi_calibration_remaining, 2),
                "motion_score": (round(rssi_energy, 4)
                                 if rssi_energy is not None else None),
            }
            expected_node_ids = set(self._csi_receiver_by_node)
            observation_rows = (
                getattr(csi_observation, "measurements", ()) or ()
                if csi_observation else ())
            nodes_by_id = {
                node_id: [
                    row for row in observation_rows
                    if row.get("node_id") == node_id
                ]
                for node_id in expected_node_ids
            }
            expected_nodes = []
            for node_id, rows in nodes_by_id.items():
                connected_rows = [row for row in rows if row.get("connected")]
                calibrated_rows = [
                    row for row in connected_rows if row.get("calibrated")]
                expected_nodes.append({
                    "connected": bool(connected_rows),
                    "calibrated": bool(calibrated_rows),
                    "motion_score": max(
                        (row["motion_score"] for row in calibrated_rows
                         if row.get("motion_score") is not None), default=None),
                    "signal_quality": max(
                        (row["signal_quality"] for row in connected_rows
                         if row.get("signal_quality") is not None), default=None),
                    "sample_age": min(
                        (row["sample_age"] for row in connected_rows
                         if row.get("sample_age") is not None), default=None),
                    "subcarriers": max(
                        (row.get("subcarriers", 0) for row in connected_rows),
                        default=0),
                    "calibration_remaining": max(
                        (row.get("calibration_remaining", 0.0)
                         for row in connected_rows), default=0.0),
                })
            csi_connected_count = sum(
                bool(node.get("connected")) for node in expected_nodes)
            csi_connected = bool(expected_node_ids) and (
                csi_connected_count == len(expected_node_ids))
            csi_calibrated = csi_connected and all(
                node.get("calibrated") for node in expected_nodes)
            csi_scores = [
                node["motion_score"] for node in expected_nodes
                if node.get("calibrated") and node.get("motion_score") is not None]
            csi_qualities = [
                node["signal_quality"] for node in expected_nodes
                if node.get("connected") and node.get("signal_quality") is not None]
            csi_age_values = [
                node["sample_age"] for node in expected_nodes
                if node.get("connected") and node.get("sample_age") is not None]
            csi_calibration_remaining = max(
                (node.get("calibration_remaining", 0.0)
                 for node in expected_nodes), default=0.0)
            if not expected_node_ids:
                csi_connection = "unconfigured"
            elif csi_connected:
                csi_connection = "connected"
            elif csi_connected_count:
                csi_connection = "degraded"
            elif (csi_observation is None or csi_observation.error):
                csi_connection = "unavailable"
            else:
                csi_connection = "disconnected"
            csi_health = {
                "connection": csi_connection,
                "connected": csi_connected,
                "signal_quality": (
                    round(sum(csi_qualities) / len(csi_qualities), 3)
                    if csi_qualities else None),
                "calibrated": csi_calibrated,
                "calibration_state": (
                    "ready" if csi_calibrated else
                    "calibrating" if csi_connected else csi_connection),
                "calibration_remaining": round(
                    csi_calibration_remaining, 2),
                "motion_score": round(max(csi_scores), 4) if csi_scores else None,
                "sample_age": round(max(csi_age_values), 3)
                if csi_age_values else None,
                "node_count": csi_connected_count,
                "configured_nodes": len(expected_node_ids),
                "subcarriers": max(
                    (node.get("subcarriers", 0) for node in expected_nodes),
                    default=0),
                "accepted_frames": (
                    csi_observation.accepted_frames if csi_observation else 0),
                "error": csi_observation.error if csi_observation else "",
            }

            rssi_ready = rssi_health["connected"] and rssi_health["calibrated"]
            csi_ready = csi_health["connected"] and csi_health["calibrated"]
            if mode == "rssi":
                mode_status = (
                    "ready" if rssi_ready else
                    "calibrating" if rssi_health["connected"] else "unknown")
                ready = rssi_ready
                energy_override = None
            elif mode == "csi":
                mode_status = (
                    "ready" if csi_ready else
                    "calibrating" if csi_health["connected"] else
                    "degraded" if csi_connection == "degraded" else
                    "unknown")
                ready = csi_ready
                energy_override = (
                    (lambda _rssi: max(csi_scores))
                    if csi_ready else None)
            elif mode == "hybrid":
                if rssi_ready and csi_ready:
                    mode_status, ready = "ready", True
                elif rssi_health["connected"] and csi_health["connected"]:
                    mode_status, ready = "calibrating", False
                elif rssi_health["connected"] or csi_health["connected"]:
                    mode_status, ready = "degraded", False
                else:
                    mode_status, ready = "unknown", False
                energy_override = (
                    (lambda rssi: self._fuse_hybrid(
                        rssi, max(csi_scores)))
                    if ready else None)
            else:
                mode_status, ready = "unknown", False
                energy_override = None

            health = {"rssi": rssi_health, "csi": csi_health}
            with self._config_lock:
                if calibration_generation != self._calibration_generation:
                    pass
                elif mode != self._current_sensing_mode():
                    # A mode changed while a backend read was in flight. Do not
                    # publish that pre-transition sample into the new mode.
                    current_mode = self._current_sensing_mode()
                    self._set_unavailable_mode(
                        current_mode, "unknown", {
                            "rssi": self._empty_sensor_health(),
                            "csi": self._empty_sensor_health(),
                        }, tick)
                elif ready:
                    selected_sample = sample or Sample(ts=tick)
                    fresh_csi = any(
                        row.get("fresh")
                        for row in observation_rows)
                    advance_state = (
                        bool(self._rssi_fresh_bssids)
                        if mode == "rssi" else
                        bool(self._rssi_fresh_bssids or fresh_csi)
                        if mode == "hybrid" else None)
                    self._process(
                        selected_sample, calibrating=False,
                        energy_override=energy_override, push_sample=False,
                        sensor_health=health, sensing_mode=mode,
                        mode_status=mode_status,
                        included_bssids=(
                            rssi_usable_bssids
                            if mode in ("rssi", "hybrid") else None),
                        advance_state=advance_state)
                else:
                    self._set_unavailable_mode(
                        mode, mode_status, health,
                        sample.ts if valid_rssi_sample else tick)

            self._refresh_alarm_snapshot(time.time())

            # pace the loop
            dt = time.time() - tick
            time.sleep(max(0.0, self.interval - dt))

    def _fuse_hybrid(self, rssi: float, csi: float) -> float:
        if self.hybrid_fusion == "max":
            return max(rssi, csi)
        if self.hybrid_fusion == "mean":
            return (rssi + csi) / 2.0
        return (self.hybrid_rssi_weight * rssi +
                (1.0 - self.hybrid_rssi_weight) * csi)

    def _set_unavailable_mode(self, mode: str, status: str,
                              sensor_health: dict, ts: float) -> None:
        self._record_calibration_status(status == "calibrating", ts)
        fingerprint = self.fingerprint_manager.observe(
            self._last_rssi_measurements + self._last_csi_measurements, ts)
        with self._lock:
            self.snapshot.ts = ts
            self.snapshot.state = (
                "CALIBRATING" if status == "calibrating" else
                "DEGRADED" if status == "degraded" else "UNKNOWN")
            self.snapshot.energy = 0.0
            self.snapshot.z = 0.0
            self.snapshot.dwell = 0.0
            self.snapshot.calibrating = status == "calibrating"
            self.snapshot.alarm_active = False
            self.snapshot.sensing_mode = mode
            self.snapshot.mode_status = status
            self.snapshot.sensor_health = sensor_health
            self.snapshot.fingerprint = fingerprint
            self.snapshot.sensing_links = self._configured_sensing_links()
            self.snapshot.access_points = self._configured_access_points()
            self.snapshot.receivers = self._configured_receivers()
            self.snapshot.sensing_measurements = (
                self._last_rssi_measurements + self._last_csi_measurements)
            self.snapshot.topology_config_editable = bool(
                self.topology_config_path)
            active_sensors = (
                ("rssi",) if mode == "rssi" else
                ("csi",) if mode == "csi" else ("rssi", "csi"))
            self.snapshot.calib_remaining = max(
                (sensor_health.get(sensor, {}).get(
                    "calibration_remaining", 0.0)
                 for sensor in active_sensors),
                default=0.0)
            self.snapshot.arming_remaining = self._arming_remaining(
                self.armed, self.armed_at, time.time())
            payload = self.snapshot.to_dict()
            listeners = list(self._listeners)
        for listener in listeners:
            try:
                listener(payload)
            except Exception:
                pass

    def _process(self, sample, calibrating: bool, energy_override=None,
                 push_sample: bool = True, publish: bool = True,
                 sensor_health=None,
                  sensing_mode: Optional[str] = None,
                  mode_status: Optional[str] = None,
                  per_radio_calibration: bool = False,
                  included_bssids: Optional[set] = None,
                  advance_state: Optional[bool] = None):
        current_mode = sensing_mode or self.sensing_mode
        strict = getattr(self.backend, "strict_own_network", False)
        physical_ap_mode = getattr(self.backend, "physical_ap_mode", False)
        fresh_sample = None
        statuses = {}
        if push_sample:
            fresh_sample, statuses = self._classify_rssi_sample(sample)
            self._rssi_fresh_bssids = (
                set(fresh_sample.links) if fresh_sample else set())
        data_sample = fresh_sample or Sample(
            ts=sample.ts, unit=sample.unit)
        if push_sample and strict and data_sample.links:
            # Strict capture is one currently associated BSSID, never a set of
            # links. Drop old per-link DSP history if association changes.
            if (len(data_sample.links) != 1 or not data_sample.primary or
                    data_sample.primary not in data_sample.links):
                return
            current_bssid = data_sample.primary
            for bssid in list(self.procs):
                if bssid != current_bssid:
                    self._drop_rssi_processor(bssid)
            self.order = [bssid for bssid in self.order
                          if bssid == current_bssid]
        elif push_sample and physical_ap_mode and data_sample.links:
            current_bssids = set(data_sample.links)
            current_groups = {
                (data_sample.physical_aps.get(bssid),
                 data_sample.bands.get(bssid))
                for bssid in current_bssids
            }
            stale = {
                bssid for bssid, proc in self.procs.items()
                if (proc.stats.physical_ap, proc.stats.band) in current_groups
                and bssid not in current_bssids
            }
            for bssid in stale:
                self._drop_rssi_processor(bssid)
            if stale:
                self.order = [bssid for bssid in self.order if bssid not in stale]

        if push_sample:
            dsp_now = time.monotonic()
            for bssid, rssi in data_sample.links.items():
                ssid = data_sample.ssids.get(bssid, "")
                physical_ap = data_sample.physical_aps.get(bssid, "")
                location = data_sample.ap_locations.get(bssid, "")
                band = data_sample.bands.get(bssid, "")
                source_ts = statuses.get(bssid, {}).get(
                    "timestamp", data_sample.ts)
                if bssid not in self.procs:
                    processor = LinkProcessor(
                        bssid, ssid=ssid,
                        sample_interval=self.interval,
                        physical_ap=physical_ap,
                        location=location,
                        band=band,
                    )
                    retained = self._rssi_retained_calibration.pop(
                        bssid, None)
                    if retained and bssid in self._rssi_calibrated:
                        processor.restore_calibration(*retained)
                    self.procs[bssid] = processor
                    self.order.append(bssid)
                else:
                    stats = self.procs[bssid].stats
                    if ssid and not stats.ssid:
                        stats.ssid = ssid
                    stats.physical_ap = physical_ap
                    stats.location = location
                    stats.band = band
                link_calibrating = calibrating
                if per_radio_calibration:
                    if bssid in self._rssi_calibrated:
                        link_calibrating = False
                    else:
                        now_mono = time.monotonic()
                        started = self._rssi_calibration_started.setdefault(
                            bssid, now_mono)
                        link_calibrating = (
                            now_mono - started < self.calibrate_seconds)
                self.procs[bssid].push(
                    rssi, link_calibrating,
                    observed_at=source_ts,
                    elapsed_at=dsp_now - max(
                        0.0, statuses.get(bssid, {}).get("sample_age", 0.0)))
                if (per_radio_calibration and not link_calibrating and
                        bssid not in self._rssi_calibrated):
                    self.procs[bssid].finalize_calibration()
                    self._rssi_calibrated.add(bssid)
            self._last_rssi_measurements = self._persist_rssi_signals(
                sample, statuses=statuses)
        elif push_sample:
            self._last_rssi_measurements = []

        now = time.time()
        link_stats = {
            b: p.stats for b, p in self.procs.items()
            if ((included_bssids is None or b in included_bssids) and
                (p.stats.last_observed_at is None or
                 now - p.stats.last_observed_at <=
                 _RSSI_STALE_AFTER_SECONDS))
        }
        active_order = [b for b in self.order if b in link_stats]
        rssi_fused, n_reliable = fuse_energy(
            link_stats, now=now, stale_after=_RSSI_STALE_AFTER_SECONDS)
        fused = (energy_override(rssi_fused) if callable(energy_override)
                 else energy_override if energy_override is not None
                 else rssi_fused)
        if not publish:
            return rssi_fused
        if advance_state is None:
            advance_state = (
                bool(self._rssi_fresh_bssids)
                if current_mode in ("rssi", "hybrid") else True)
        self._record_calibration_status(
            calibrating or mode_status == "calibrating", sample.ts)
        sec_e = sector_energies(link_stats, active_order, sectors=3)
        sec_idx, sec_conf = dominant_sector(sec_e)
        activity_aps = self._activity_ap_summary(link_stats)
        most_relevant_ap = self._most_relevant_ap(activity_aps)
        if current_mode == "csi":
            activity_aps = []
            most_relevant_ap = None

        if not advance_state:
            z, is_anom = self.snapshot.z, False
            state, transition = self.room.state, None
        elif calibrating:
            z, is_anom = 0.0, False
            state, transition = self.room.state, None
        else:
            z, is_anom = self.anomaly.push(fused)
            state, transition = self.room.update(
                fused, now=time.monotonic())

        # build link view sorted by signal strength
        link_rows = []
        for index, b in enumerate(active_order, 1):
            st = self.procs[b].stats
            link = {
                "physical_ap": st.physical_ap or None,
                "name": (st.physical_ap or st.ssid or f"Access point {index}"),
                "location": st.location or None,
                "band": st.band or None,
                "rssi": round(st.last_rssi, 1),
                "energy": round(st.energy, 3),
                "coherence": round(st.coherence, 3),
                "reliable": st.reliable,
                "sample_age": round(
                    max(0.0, now - st.last_observed_at), 3)
                if st.last_observed_at is not None else None,
            }
            if not physical_ap_mode:
                link["bssid"] = b
                link["ssid"] = st.ssid or "(hidden)"
            link_rows.append((link, b))
        link_rows.sort(key=lambda pair: pair[0]["rssi"], reverse=True)
        links_view = [link for link, _bssid in link_rows]
        snapshot_bssids = [bssid for _link, bssid in link_rows]

        health = sensor_health or self.snapshot.sensor_health
        if current_mode == "rssi":
            calibration_remaining = health.get("rssi", {}).get(
                "calibration_remaining", 0.0)
        elif current_mode == "csi":
            calibration_remaining = health.get("csi", {}).get(
                "calibration_remaining", 0.0)
        else:
            calibration_remaining = max(
                health.get("rssi", {}).get("calibration_remaining", 0.0),
                health.get("csi", {}).get("calibration_remaining", 0.0))
        fingerprint = self.fingerprint_manager.observe(
            self._last_rssi_measurements + self._last_csi_measurements,
            sample.ts)
        snap = Snapshot(
            ts=sample.ts,
            energy=round(fused, 4),
            z=round(z, 2),
            state=state,
            dwell=round(self.room.dwell, 1),
            n_links=len(link_stats),
            n_reliable=n_reliable,
            calibrating=calibrating,
            calib_remaining=calibration_remaining,
            backend=self.backend.name,
            backend_desc=self.backend.description,
            unit=sample.unit,
            sector=_SECTOR_NAMES[sec_idx] if sec_idx >= 0 else "",
            sector_conf=round(sec_conf, 2),
            sectors=[round(x, 3) for x in sec_e],
            links=links_view,
            activity_aps=activity_aps,
            most_relevant_ap=most_relevant_ap,
            movement_location=None,
            movement_location_status="not_estimated",
            ruview_note=self.snapshot.ruview_note,
            ruview_installed=self.snapshot.ruview_installed,
            sensing_mode=current_mode,
            mode_status=mode_status or ("calibrating" if calibrating else "ready"),
            hybrid_fusion=self.hybrid_fusion,
            sensor_health=health,
            access_points=self._configured_access_points(),
            receivers=self._configured_receivers(),
            sensing_links=self._configured_sensing_links(),
            sensing_measurements=(
                self._last_rssi_measurements + self._last_csi_measurements),
            topology_config_editable=bool(self.topology_config_path),
            fingerprint=fingerprint,
        )
        with self._lock:
            snap.armed = self.armed
            snap.arming_remaining, snap.alarm_active = self._alarm_status(
                snap.state, time.time())
            snap.exit_delay_seconds = self.exit_delay_seconds
            snap.control_enabled = self.control_enabled
            snap.control_auth_required = self.control_auth_required
            self.snapshot = snap
            self._snapshot_bssids = snapshot_bssids
            self._monitoring_radios = (
                [] if snap.sensing_mode == "csi"
                else self._monitoring_radios_for_sample(sample, active_order))
            listeners = list(self._listeners)

        if self.store and advance_state:
            self.store.log_sample(sample.ts, fused, state, len(link_stats), z)
            if transition:
                self.store.log_event(sample.ts, "transition", transition)
            if is_anom:
                self.store.log_event(
                    sample.ts, "anomaly", f"z={z:.1f} energy={fused:.2f}")

        if transition:
            self._emit_event(
                "transition", transition, sample.ts,
                most_relevant_ap=(
                    most_relevant_ap if current_mode == "rssi" else None))
        if is_anom:
            self._emit_event(
                "anomaly", f"z={z:.1f}", sample.ts,
                most_relevant_ap=(
                    most_relevant_ap if current_mode == "rssi" else None))

        payload = snap.to_dict()
        for fn in listeners:
            try:
                fn(payload)
            except Exception:
                pass
        return rssi_fused

    def _drop_rssi_processor(self, bssid: str) -> None:
        self.procs.pop(bssid, None)
        self._rssi_calibration_started.pop(bssid, None)
        self._rssi_calibrated.discard(bssid)
        self._rssi_retained_calibration.pop(bssid, None)

    def _clear_private_capture(self, preserve_calibration: bool = False) -> None:
        """Clear live link data, optionally retaining only completed baselines."""
        if (not self.procs and not self.snapshot.links and
                not self._rssi_calibrated and
                not self._rssi_retained_calibration):
            return
        if preserve_calibration and self.procs:
            self._rssi_retained_calibration = {
                bssid: (proc.stats.baseline, proc.noise_floor)
                for bssid, proc in self.procs.items()
                if bssid in self._rssi_calibrated
            }
            self._rssi_calibrated.intersection_update(
                self._rssi_retained_calibration)
        elif not preserve_calibration:
            self._rssi_retained_calibration.clear()
            self._rssi_calibrated.clear()
            self._rssi_last_valid_at = None
        self.procs.clear()
        self.order.clear()
        self._rssi_calibration_started.clear()
        self._snapshot_bssids.clear()
        # A missing RSSI sample must not reset an active CSI-only state machine.
        # RSSI and Hybrid will be put into UNKNOWN/DEGRADED by the current tick.
        if self.sensing_mode != "csi":
            self.room = RoomState(self.room.cfg)
            self.anomaly = AnomalyZScore()
        with self._lock:
            self.snapshot.ts = time.time()
            self.snapshot.n_links = 0
            self.snapshot.n_reliable = 0
            self.snapshot.sector = ""
            self.snapshot.sector_conf = 0.0
            self.snapshot.sectors = [0.0, 0.0, 0.0]
            self.snapshot.links = []
            self.snapshot.activity_aps = []
            self.snapshot.most_relevant_ap = None
            self._monitoring_radios = []
            if self.sensing_mode == "rssi":
                self.snapshot.energy = 0.0
                self.snapshot.z = 0.0
                self.snapshot.state = "UNKNOWN"
                self.snapshot.dwell = 0.0
                self.snapshot.alarm_active = False

    @staticmethod
    def _activity_ap_summary(links: Dict[str, LinkStats]) -> List[dict]:
        grouped = {}
        for index, (bssid, stats) in enumerate(links.items(), 1):
            name = stats.physical_ap or stats.ssid or f"Access point {index}"
            key = stats.physical_ap or bssid
            item = grouped.setdefault(key, {
                "name": name,
                "location": stats.location or None,
                "energy": 0.0,
                "reliable_energy": 0.0,
                "reliable": False,
                "samples": 0,
                "bands": set(),
            })
            item["energy"] = max(item["energy"], stats.energy)
            if stats.reliable:
                item["reliable_energy"] = max(
                    item["reliable_energy"], stats.energy)
            item["reliable"] = item["reliable"] or stats.reliable
            item["samples"] = max(item["samples"], stats.samples)
            if stats.band:
                item["bands"].add(stats.band)
        result = []
        for item in grouped.values():
            if item["reliable"]:
                item["energy"] = item["reliable_energy"]
            del item["reliable_energy"]
            item["energy"] = round(item["energy"], 3)
            item["bands"] = sorted(item["bands"])
            item["contributing"] = item["samples"] >= 5 and item["energy"] > 0
            result.append(item)
        return sorted(result, key=lambda item: item["energy"], reverse=True)

    @staticmethod
    def _most_relevant_ap(activity_aps: List[dict]) -> Optional[dict]:
        eligible = [ap for ap in activity_aps if ap["samples"] >= 5]
        if not eligible:
            return None
        reliable = [ap for ap in eligible if ap["reliable"]]
        pool = reliable or eligible
        return dict(max(pool, key=lambda ap: ap["energy"]))

    def _emit_event(self, kind: str, detail: str, ts: float,
                    most_relevant_ap: Optional[dict] = None) -> None:
        ev = {
            "_event": kind, "detail": detail, "ts": ts,
            "sensing_mode": self.sensing_mode,
        }
        if most_relevant_ap:
            ev["most_relevant_ap"] = most_relevant_ap
        with self._lock:
            listeners = list(self._listeners)
        for fn in listeners:
            try:
                fn(ev)
            except Exception:
                pass
