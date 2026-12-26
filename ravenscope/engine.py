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
from .capture.base import (
    normalize_ap_allowlist, normalize_ap_locations, normalize_bssid,
)
from .confirmation import (
    SENSITIVITY_LEVELS, ConfirmationSettings, MotionConfirmation,
)
from .dsp import AnomalyZScore, LinkProcessor, LinkStats
from .fingerprint import FingerprintManager
from .fusion import dominant_sector, fuse_energy, sector_energies
from .state import RollingActivityState, RoomState, StateConfig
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
    sample_interval_seconds: float = 0.4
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
    motion_confirmed: bool = False
    confirmation: dict = field(default_factory=dict)
    alarm_settings: dict = field(default_factory=dict)
    disabled_bssids: List[str] = field(default_factory=list)
    disabled_bssids_by_receiver: dict = field(default_factory=dict)
    disabled_receivers: List[str] = field(default_factory=list)
    arming_remaining: float = 0.0
    exit_delay_seconds: float = 60.0
    control_enabled: bool = False
    control_auth_required: bool = False
    ruview_note: str = ""
    ruview_installed: bool = False
    sensing_mode: str = "rssi"
    mode_status: str = "unknown"
    mode_reason: str = ""
    hybrid_fusion: str = "max"
    sensor_health: dict = field(default_factory=dict)
    configured_sensing_mode: str = "rssi"
    fallback_priority: str = "CSI_FIRST"
    active_technology: Optional[str] = None
    fallback_active: bool = False
    fallback_reason: str = ""
    last_mode_transition_at: float = 0.0
    technology_diagnostics: dict = field(default_factory=dict)
    diagnostic_simulation: dict = field(default_factory=dict)
    access_points: List[dict] = field(default_factory=list)
    receivers: List[dict] = field(default_factory=list)
    sensing_links: List[dict] = field(default_factory=list)
    sensing_measurements: List[dict] = field(default_factory=list)
    calibration_paths: List[dict] = field(default_factory=list)
    motion_thresholds: dict = field(default_factory=dict)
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
                  hybrid_rssi_weight: float = 0.5,
                  alarm_settings_store=None,
                  alarm_settings: Optional[ConfirmationSettings] = None,
                  bssid_settings_store=None,
                  receiver_settings_store=None,
                  sensing_settings_store=None):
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
        self.alarm_settings_store = alarm_settings_store
        loaded_alarm_settings = (
            alarm_settings_store.load() if alarm_settings_store else None)
        self.alarm_settings = (
            alarm_settings or loaded_alarm_settings or ConfirmationSettings())
        self.motion_confirmation = MotionConfirmation(
            self.alarm_settings, nominal_interval=self.interval)
        self.activity_state_window = RollingActivityState(
            self.alarm_settings.motion_confirmation_seconds,
            self.alarm_settings.motion_confirmation_peaks)
        self._confirmation_snapshot = self.motion_confirmation.snapshot(
            now=time.time())
        self.bssid_settings_store = bssid_settings_store
        self.receiver_settings_store = receiver_settings_store
        self.sensing_settings_store = sensing_settings_store
        state_config = state_cfg or StateConfig()
        self._shared_room_thresholds = {
            "still_enter": float(state_config.still_enter),
            "motion_enter": float(state_config.motion_enter),
            "active_enter": float(state_config.active_enter),
        }
        persisted_sensing = (
            sensing_settings_store.load(self._shared_room_thresholds)
            if sensing_settings_store else {})
        self._mode_preference = persisted_sensing.get("mode") or "auto"
        self.fallback_priority = persisted_sensing.get(
            "fallback_priority", "CSI_FIRST")
        self._persisted_calibrations = {
            (row["receiver_id"], row["bssid"], row["measurement"]): row
            for row in persisted_sensing.get("calibrations", ())
        }
        persisted_room_thresholds = persisted_sensing.get(
            "room_thresholds", {})
        self._calibration_loaded_paths = set()
        self._calibration_saved_values = {}
        self._fallback_active_technology = None
        self._fallback_unhealthy_since = None
        self._fallback_primary_healthy_since = None
        self._fallback_last_switch_at = None
        self._fallback_reason = ""
        self._last_mode_transition_at = 0.0
        self._diagnostic_unavailable = set()
        self._diagnostic_simulation_started_at = None
        self._diagnostic_simulation_reason = ""
        disabled_paths = (
            bssid_settings_store.load_by_receiver()
            if bssid_settings_store and
            callable(getattr(bssid_settings_store, "load_by_receiver", None))
            else {"*": set(
                bssid_settings_store.load() if bssid_settings_store else ())})
        self._disabled_bssids_by_receiver = {
            receiver_id: set(bssids)
            for receiver_id, bssids in disabled_paths.items()
            if receiver_id != "*"
        }
        self._legacy_disabled_bssids = set(disabled_paths.get("*", ()))
        self._disabled_bssids = set().union(
            self._legacy_disabled_bssids,
            *self._disabled_bssids_by_receiver.values())
        self._disabled_receivers = set(
            receiver_settings_store.load()
            if receiver_settings_store else ())
        self._links_by_id = {}
        self._rssi_receiver_id = None
        self._rssi_receiver_ids = []
        self._configured_rssi_receiver_ids = []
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
        for receiver_id in self._configured_rssi_receiver_ids:
            self._disabled_bssids_by_receiver.setdefault(
                receiver_id, set()).update(self._legacy_disabled_bssids)
        self._legacy_disabled_bssids.clear()
        self._disabled_bssids_by_receiver = {
            receiver_id: bssids & set(self._access_point_by_bssid)
            for receiver_id, bssids in self._disabled_bssids_by_receiver.items()
            if receiver_id in self._configured_rssi_receiver_ids and
            bssids & set(self._access_point_by_bssid)
        }
        self._refresh_disabled_bssids()
        configured_receiver_ids = set(self._receiver_by_id)
        self._disabled_receivers.intersection_update(configured_receiver_ids)
        supplied_rssi_backends = dict(rssi_backends or {})
        if self.topology_config:
            configured_rssi_receiver_ids = list(dict.fromkeys(
                self._rssi_receiver_ids + [
                link["receiver"]
                for link in self.topology_config.get("sensing_links", ())
                if (link["enabled"] and
                    link["measurement"] == "rssi" and
                    link["receiver"] in self._receiver_by_id)]))
            for receiver_id in configured_rssi_receiver_ids:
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
        self.room = RoomState(state_config)
        self._room_thresholds = {
            "rssi": dict(self._shared_room_thresholds),
            "csi": dict(self._shared_room_thresholds),
        }
        if isinstance(persisted_room_thresholds, dict):
            for technology in ("rssi", "csi"):
                try:
                    self._room_thresholds[technology] = (
                        self._validate_room_thresholds(
                            persisted_room_thresholds.get(technology),
                            technology))
                except ValueError:
                    # Invalid persisted values fall back to the full shared
                    # triplet rather than mixing incompatible boundaries.
                    pass
        self.anomaly = AnomalyZScore()
        self._rssi_calibration_started: Dict[str, float] = {}
        self._rssi_calibrated = set()
        self._rssi_retained_calibration: Dict[str, tuple] = {}
        self._rssi_last_valid_at: Optional[float] = None
        self._calibration_active = False
        self._restore_persisted_calibrations()
        self.snapshot = Snapshot(backend=backend.name,
                                 sample_interval_seconds=self.interval,
                                 backend_desc=backend.description,
                                 armed=self.armed,
                                 arming_remaining=self._arming_remaining(
                                     self.armed, self.armed_at, time.time()),
                                 exit_delay_seconds=self.exit_delay_seconds,
                                  control_enabled=self.control_enabled,
                                  control_auth_required=self.control_auth_required,
                                  motion_confirmed=False,
                                  confirmation=self._confirmation_snapshot,
                                   alarm_settings=self._alarm_settings_view(),
                                   disabled_bssids=sorted(self._disabled_bssids),
                                   disabled_bssids_by_receiver={
                                       key: sorted(value)
                                       for key, value in
                                       self._disabled_bssids_by_receiver.items()
                                       if value},
                                   disabled_receivers=sorted(
                                      self._disabled_receivers),
                                  ruview_note=ruview_note,
                                 ruview_installed=ruview_installed,
                                  sensing_mode=self.sensing_mode,
                                  configured_sensing_mode=(
                                      self._configured_mode_for_display()),
                                   fallback_priority=self.fallback_priority,
                                   active_technology=None,
                                  fallback_active=False,
                                  fallback_reason="",
                                  last_mode_transition_at=0.0,
                                  technology_diagnostics={},
                                  diagnostic_simulation={
                                      "active": False,
                                      "unavailable": [],
                                      "reason": "",
                                  },
                                 hybrid_fusion=self.hybrid_fusion,
                                  mode_status="unknown",
                                  motion_thresholds=self._motion_threshold_view(
                                      self.sensing_mode, None,
                                      self._configured_mode_for_display()),
                                   sensor_health={
                                      "rssi": self._empty_sensor_health(),
                                      "csi": self._empty_sensor_health(),
                                  },
                                   access_points=self._configured_access_points(),
                                   receivers=self._configured_receivers(),
                                   sensing_links=self._configured_sensing_links(),
                                   calibration_paths=(
                                       self._configured_calibration_paths()),
                                     topology_config_editable=bool(topology_config_path))
        self._monitoring_activity_state = self.snapshot.state
        self._monitoring_location = None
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
        self._configured_rssi_receiver_ids = list(dict.fromkeys(
            link["receiver"]
            for link in (config or {}).get("sensing_links", ())
            if link["measurement"] == "rssi"))
        self._csi_receiver_by_node = {}
        for link in enabled_sensing_links(config or {}):
            receiver = receivers[link["receiver"]]
            if receiver["id"] in self._disabled_receivers:
                continue
            if link["measurement"] == "rssi":
                if receiver["id"] not in self._rssi_receiver_ids:
                    self._rssi_receiver_ids.append(receiver["id"])
            else:
                self._csi_receiver_by_node[receiver["node_id"]] = receiver["id"]
        self._rssi_receiver_id = (
            self._rssi_receiver_ids[0] if self._rssi_receiver_ids else None)
        self._disabled_bssids_by_receiver = {
            receiver_id: self._disabled_bssids_by_receiver.get(
                receiver_id, set()) & self._monitoring_allowlist
            for receiver_id in self._configured_rssi_receiver_ids
            if (self._disabled_bssids_by_receiver.get(receiver_id, set()) &
                self._monitoring_allowlist)
        }
        self._refresh_disabled_bssids()
        requested = self._requested_mode()
        self.sensing_mode = "none" if requested == "fallback" else requested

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
                setter(node_configurations)

    def _refresh_disabled_bssids(self) -> None:
        self._disabled_bssids = set().union(
            *self._disabled_bssids_by_receiver.values())

    def _receiver_disabled_bssids(self, receiver_id: str) -> set:
        return self._disabled_bssids_by_receiver.get(receiver_id, set())

    def _is_bssid_disabled(self, receiver_id: Optional[str], bssid: str) -> bool:
        normalized = str(bssid).upper()
        if receiver_id is None:
            return any(
                normalized in disabled
                for disabled in self._disabled_bssids_by_receiver.values())
        return normalized in self._receiver_disabled_bssids(receiver_id)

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
                "configured_enabled": bool(link["enabled"]),
                "enabled": (
                    link["enabled"] and
                    receiver["id"] not in self._disabled_receivers),
                "receiver_enabled": (
                    receiver["id"] not in self._disabled_receivers),
                "configured_transmitter_count": (
                    len(self._monitoring_allowlist)
                    if link["measurement"] == "rssi" else 0),
                "transmitter_count": (
                    len(self._monitoring_allowlist -
                        self._receiver_disabled_bssids(receiver["id"]))
                    if link["measurement"] == "rssi" else 0),
                "attribution_levels": (
                    ["receiver"] if link["measurement"] == "csi" else
                    ["transmitter"] if self._monitoring_allowlist else []),
                "recalibration_supported": (
                    receiver["id"] == self._rssi_receiver_id
                    if link["measurement"] == "rssi" else
                    callable(getattr(
                        self.csi_backend, "reset_measurement", None))),
            }
            if receiver["type"] == "esp32_csi":
                row["node_id"] = receiver["node_id"]
            rows.append(row)
        return rows

    def _configured_calibration_paths(self) -> List[dict]:
        """Expose calibration identity/state for real configured paths only."""
        configured_routes = {
            (link["receiver"], link["measurement"])
            for link in self._links_by_id.values()
        }
        valid_bssids = set(self._access_point_by_bssid)
        paths = {}
        for key in self._persisted_calibrations:
            receiver_id, bssid, measurement = key
            if ((measurement == "csi" and bssid is None or
                 measurement == "rssi" and bssid in valid_bssids) and
                    (receiver_id, measurement) in configured_routes):
                paths[key] = {"stored": True}

        if self._rssi_receiver_id:
            receiver_id = self._rssi_receiver_id
            if (receiver_id, "rssi") in configured_routes:
                for bssid in self._rssi_calibrated:
                    if bssid in valid_bssids:
                        paths[(receiver_id, bssid, "rssi")] = {
                            **paths.get((receiver_id, bssid, "rssi"), {}),
                            "calibrated": True,
                        }

        export_calibrations = getattr(
            self.csi_backend, "export_calibrations", None)
        if callable(export_calibrations):
            for node_id, _noise_floor in export_calibrations().items():
                receiver_id = self._csi_receiver_by_node.get(node_id)
                key = (receiver_id, None, "csi")
                if (receiver_id and
                        (receiver_id, "csi") in configured_routes):
                    paths[key] = {
                        **paths.get(key, {}),
                        "calibrated": True,
                    }

        return [
            {
                "receiver_id": receiver_id,
                "bssid": bssid,
                "measurement": measurement,
                "attribution_level": (
                    "receiver" if bssid is None else "transmitter"),
                "stored": bool(state.get("stored")),
                "loaded": key in self._calibration_loaded_paths,
                "calibrated": bool(state.get("calibrated") or
                                   state.get("stored")),
            }
            for key, state in sorted(
                paths.items(),
                key=lambda item: (
                    item[0][0], item[0][1] or "", item[0][2]))
            for receiver_id, bssid, measurement in (key,)
        ]

    def _configured_access_points(self) -> List[dict]:
        return [
            {
                "id": ap["id"], "name": ap["name"],
                "location": ap["location"], "bssids": list(ap["bssids"]),
                "bssid_metadata": dict(ap.get("bssid_metadata", {})),
            }
            for ap in self.topology_config.get("access_points", ())
        ]

    def _configured_receivers(self) -> List[dict]:
        return [
            {
                "id": receiver["id"], "name": receiver["name"],
                "type": receiver["type"], "location": receiver["location"],
                "enabled": receiver["id"] not in self._disabled_receivers,
                **({"interface": receiver["interface"]}
                   if receiver["type"] == "linux_wifi" else
                   {"node_id": receiver["node_id"]}),
            }
            for receiver in self.topology_config.get("receivers", ())
        ]

    def _current_sensing_mode(self) -> str:
        """Return the legacy topology-derived mode for settings migration."""
        if not self.topology_config:
            return "rssi"
        measurements = {
            link["measurement"] for link in self._links_by_id.values()
            if (link["enabled"] and
                link["receiver"] not in self._disabled_receivers and
                (link["measurement"] != "rssi" or
                 link["receiver"] == self._rssi_receiver_id))
        }
        has_rssi = "rssi" in measurements
        has_csi = "csi" in measurements
        if has_rssi and has_csi:
            return "hybrid"
        if has_csi:
            return "csi"
        return "rssi" if has_rssi else "none"

    def _configured_mode_for_display(self) -> str:
        return (
            self._current_sensing_mode()
            if self._mode_preference == "auto" else self._mode_preference)

    def _requested_mode(self) -> str:
        return self._configured_mode_for_display()

    def _restore_persisted_calibrations(self, receiver_ids=None) -> None:
        """Restore only still-authorized sensing paths; never infer routes."""
        allowed_receivers = (
            set(receiver_ids) if receiver_ids is not None else None)
        for key, row in self._persisted_calibrations.items():
            receiver_id, bssid, measurement = key
            if (allowed_receivers is not None and
                    receiver_id not in allowed_receivers):
                continue
            if (receiver_id not in self._receiver_by_id or
                    (measurement == "csi" and bssid is not None) or
                    (bssid is None and measurement != "csi") or
                    (bssid is not None and
                     (bssid not in self._access_point_by_bssid or
                      self._is_bssid_disabled(receiver_id, bssid))) or
                    receiver_id in self._disabled_receivers):
                continue
            has_route = any(
                link.get("receiver") == receiver_id and
                link.get("measurement") == measurement and
                link.get("enabled")
                for link in self._links_by_id.values())
            if not has_route or key in self._calibration_loaded_paths:
                continue
            if measurement == "rssi":
                if receiver_id != self._rssi_receiver_id:
                    continue
                self._rssi_retained_calibration[bssid] = (
                    row["baseline"], row["noise_floor"])
                self._rssi_calibrated.add(bssid)
            elif measurement == "csi" and self.csi_backend:
                receiver = self._receiver_by_id[receiver_id]
                restore = getattr(
                    self.csi_backend, "restore_measurement", None)
                if not callable(restore):
                    continue
                restore(receiver["node_id"], row["noise_floor"])
            else:
                continue
            self._calibration_loaded_paths.add(key)

    def _save_calibration(self, receiver_id: str, bssid: Optional[str],
                          measurement: str, baseline: float,
                          noise_floor: float) -> None:
        if not self.sensing_settings_store:
            return
        try:
            self.sensing_settings_store.save_calibration(
                receiver_id, bssid, measurement, baseline, noise_floor)
            normalized = bssid.upper() if bssid is not None else None
            key = (receiver_id, normalized, measurement)
            self._persisted_calibrations[key] = {
                "receiver_id": receiver_id, "bssid": normalized,
                "measurement": measurement, "baseline": baseline,
                "noise_floor": noise_floor,
            }
            self._calibration_loaded_paths.add(key)
        except (OSError, ValueError):
            # Keep an in-memory baseline usable if persistence is unavailable.
            pass

    def _delete_saved_calibration(self, receiver_id: str, bssid: Optional[str],
                                  measurement: Optional[str] = None) -> None:
        if self.sensing_settings_store:
            self.sensing_settings_store.delete_calibration(
                receiver_id, bssid, measurement)
        normalized = bssid.upper() if bssid is not None else None
        for key in list(self._persisted_calibrations):
            if (key[0] == receiver_id and key[1] == normalized and
                    (measurement is None or key[2] == measurement)):
                self._persisted_calibrations.pop(key, None)
                self._calibration_loaded_paths.discard(key)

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

    def _reset_decision_state(self, reason: str, now: float,
                              invalidate_confirmation: bool = True) -> None:
        self.room = RoomState(self.room.cfg)
        self.anomaly = AnomalyZScore()
        if invalidate_confirmation:
            for technology in ("rssi", "csi"):
                self.motion_confirmation.invalidate_sensor(technology, reason)
            self._confirmation_snapshot = self.motion_confirmation.snapshot(
                raw_motion=False, now=now)
            self._set_confirmation_threshold_report(
                self._confirmation_snapshot)
        with self._lock:
            self.snapshot.state = "UNKNOWN"
            self.snapshot.energy = 0.0
            self.snapshot.z = 0.0
            self.snapshot.dwell = 0.0
            self.snapshot.motion_confirmed = False
            self.snapshot.confirmation = self._confirmation_snapshot
            self.snapshot.alarm_active = False

    def _record_mode_transition(self, old_technology: Optional[str],
                                new_technology: Optional[str], reason: str,
                                now: float, event_kind: str) -> None:
        self._last_mode_transition_at = now
        if self.store:
            self.store.log_event(
                now, event_kind,
                f"{old_technology or 'none'} → {new_technology or 'none'}: {reason}")
        self._emit_event(
            event_kind,
            f"{old_technology or 'none'} → {new_technology or 'none'}: {reason}",
            now, configured_mode=self._configured_mode_for_display(),
            active_technology=new_technology, reason=reason,
            diagnostic_simulation=bool(self._diagnostic_unavailable))

    def set_sensing_mode(self, mode: str,
                         fallback_priority: Optional[str] = None) -> dict:
        """Apply a mode immediately without touching calibration or arm state."""
        if not self.control_enabled:
            raise PermissionError("sensing mode controls are not configured")
        if mode not in ("rssi", "csi", "hybrid", "fallback"):
            raise ValueError("mode must be rssi, csi, hybrid, or fallback")
        priority = fallback_priority or self.fallback_priority
        if priority not in ("CSI_FIRST", "RSSI_FIRST"):
            raise ValueError("fallback priority must be CSI_FIRST or RSSI_FIRST")
        with self._control_lock:
            old_mode = self._configured_mode_for_display()
            old_technology = (
                self._fallback_active_technology
                if old_mode == "fallback" else
                self.sensing_mode if self.sensing_mode in ("rssi", "csi")
                else None)
            if self.sensing_settings_store:
                self.sensing_settings_store.save_mode(mode, priority)
            self._mode_preference = mode
            self.fallback_priority = priority
            self._fallback_active_technology = None
            self._fallback_unhealthy_since = None
            self._fallback_primary_healthy_since = None
            self._fallback_last_switch_at = None
            self._fallback_reason = ""
            requested = self._requested_mode()
            configured = self._configured_technology_state()
            health = self.snapshot.sensor_health or {}
            ready_by_technology = {
                technology: bool(
                    configured[technology] and
                    health.get(technology, {}).get("connected") and
                    health.get(technology, {}).get("calibrated"))
                for technology in ("rssi", "csi")
            }
            fallback_active = False
            if requested == "fallback":
                active_technology, mode_reason, _ = self._resolve_fallback(
                    ready_by_technology, configured, time.monotonic())
                self.sensing_mode = active_technology or "none"
                mode_status = (
                    "ready" if active_technology else
                    "calibrating" if any(
                        configured[technology] and
                        health.get(technology, {}).get("connected") and
                        not health.get(technology, {}).get("calibrated")
                        for technology in ("rssi", "csi")) else "unknown")
                fallback_active = bool(
                    active_technology and active_technology != (
                        "csi" if priority == "CSI_FIRST" else "rssi"))
            elif requested == "hybrid":
                self.sensing_mode = requested
                active_technology = (
                    "hybrid" if ready_by_technology["rssi"] and
                    ready_by_technology["csi"] else None)
                mode_status = (
                    "ready" if active_technology else
                    "unconfigured" if not all(configured.values()) else
                    "calibrating" if any(
                        configured[technology] and
                        health.get(technology, {}).get("connected") and
                        not health.get(technology, {}).get("calibrated")
                        for technology in ("rssi", "csi")) else "unknown")
                mode_reason = (
                    "RSSI and CSI are healthy" if active_technology else
                    "Hybrid requires both technologies to be ready")
            else:
                self.sensing_mode = requested
                active_technology = (
                    requested if ready_by_technology[requested] else None)
                selected_health = health.get(requested, {})
                mode_status = (
                    "ready" if active_technology else
                    "unconfigured" if not configured[requested] else
                    "calibrating" if selected_health.get("connected") and
                    not selected_health.get("calibrated") else "unknown")
                mode_reason = self._technology_health_reason(
                    requested, configured[requested], selected_health, False)
            now = time.time()
            self._reset_decision_state(
                "Sensing mode changed; fresh evidence is required", now)
            self.snapshot.configured_sensing_mode = requested
            self.snapshot.fallback_priority = priority
            self.snapshot.sensing_mode = self.sensing_mode
            self.snapshot.mode_status = mode_status
            self.snapshot.mode_reason = mode_reason
            self.snapshot.active_technology = active_technology
            self.snapshot.fallback_active = fallback_active
            self.snapshot.fallback_reason = (
                mode_reason if requested == "fallback" else "")
            self._fallback_reason = self.snapshot.fallback_reason
            self._record_mode_transition(
                old_technology, self.snapshot.active_technology,
                f"configured mode changed to {requested}", now,
                "sensing_mode_changed")
            self.snapshot.last_mode_transition_at = (
                self._last_mode_transition_at)
            self._refresh_alarm_snapshot(now)
            self._broadcast_snapshot()
            return self.get_snapshot()

    def set_diagnostic_simulation(self, action: str,
                                  unavailable: Optional[str] = None) -> dict:
        """Simulate a technology outage in memory, without altering samples."""
        if not self.control_enabled:
            raise PermissionError("diagnostic controls are not configured")
        if action == "start":
            if unavailable not in ("rssi", "csi"):
                raise ValueError("unavailable must be rssi or csi")
            configured = self._configured_technology_state()
            if not configured.get(unavailable):
                raise ValueError(f"{unavailable.upper()} is not configured")
            new_unavailable = {unavailable}
        elif action == "clear" and unavailable is None:
            new_unavailable = set()
        else:
            raise ValueError("action must be start or clear")
        with self._control_lock:
            was_active = bool(self._diagnostic_unavailable)
            self._diagnostic_unavailable = new_unavailable
            self._diagnostic_simulation_started_at = (
                time.time() if new_unavailable else None)
            self._diagnostic_simulation_reason = (
                f"Diagnostic simulation: {next(iter(new_unavailable)).upper()} "
                "marked unavailable" if new_unavailable else "")
            for technology in ("rssi", "csi"):
                self.motion_confirmation.invalidate_sensor(
                    technology,
                    "Diagnostic simulation changed; fresh evidence is required")
            self._confirmation_snapshot = self.motion_confirmation.snapshot(
                raw_motion=False, now=time.time())
            self._set_confirmation_threshold_report(
                self._confirmation_snapshot)
            with self._lock:
                self.snapshot.diagnostic_simulation = {
                    "active": bool(new_unavailable),
                    "unavailable": sorted(new_unavailable),
                    "reason": self._diagnostic_simulation_reason,
                }
                self.snapshot.confirmation = self._confirmation_snapshot
                self.snapshot.motion_confirmed = False
            now = time.time()
            event_kind = (
                "diagnostic_simulation_started"
                if new_unavailable else "diagnostic_simulation_cleared")
            detail = self._diagnostic_simulation_reason or (
                "Diagnostic sensing outage simulation cleared")
            if self.store and (was_active or new_unavailable):
                self.store.log_event(now, event_kind, detail)
            self._emit_event(event_kind, detail, now)
            self._refresh_alarm_snapshot(now)
            self._broadcast_snapshot()
            return self.get_snapshot()

    def _configured_technology_state(self) -> dict:
        return {
            "rssi": bool(self._rssi_receiver_ids) or (
                not self.topology_config and self.backend is not None),
            "csi": bool(self._csi_receiver_by_node),
        }

    def _resolve_fallback(self, ready: dict, configured: dict,
                          now: float) -> tuple:
        """Return active fallback technology and a stable diagnostic reason."""
        primary, secondary = (
            ("csi", "rssi") if self.fallback_priority == "CSI_FIRST"
            else ("rssi", "csi"))
        current = self._fallback_active_technology
        primary_ready = bool(configured.get(primary) and ready.get(primary))
        secondary_ready = bool(configured.get(secondary) and ready.get(secondary))
        old = current

        if primary_ready:
            self._fallback_unhealthy_since = None
            if current == primary:
                self._fallback_primary_healthy_since = now
                reason = f"{primary.upper()} primary healthy"
            elif current == secondary and secondary_ready:
                if self._fallback_primary_healthy_since is None:
                    self._fallback_primary_healthy_since = now
                stable = now - self._fallback_primary_healthy_since >= 5.0
                dwell_ok = (
                    self._fallback_last_switch_at is None or
                    now - self._fallback_last_switch_at >= 10.0)
                if stable and dwell_ok:
                    current = primary
                    self._fallback_last_switch_at = now
                    self._fallback_primary_healthy_since = None
                    reason = f"{primary.upper()} recovered; primary restored"
                else:
                    reason = (
                        f"Restoring primary: {primary.upper()} health "
                        "stabilizing")
            elif current == secondary and not secondary_ready:
                current = primary
                self._fallback_primary_healthy_since = None
                self._fallback_last_switch_at = now
                reason = f"{secondary.upper()} unhealthy; using {primary.upper()}"
            elif current is None:
                if self._fallback_last_switch_at is None:
                    current = primary
                    self._fallback_primary_healthy_since = None
                    reason = f"{primary.upper()} primary healthy"
                else:
                    if self._fallback_primary_healthy_since is None:
                        self._fallback_primary_healthy_since = now
                    if now - self._fallback_primary_healthy_since >= 5.0:
                        current = primary
                        self._fallback_last_switch_at = now
                        self._fallback_primary_healthy_since = None
                        reason = f"{primary.upper()} recovered; primary restored"
                    else:
                        reason = (
                            f"Restoring primary: {primary.upper()} health "
                            "stabilizing")
            else:
                current = primary
                reason = f"{primary.upper()} primary healthy"
        else:
            self._fallback_primary_healthy_since = None
            if self._fallback_unhealthy_since is None:
                self._fallback_unhealthy_since = now
            failure_age = now - self._fallback_unhealthy_since
            if current == secondary and secondary_ready:
                reason = (
                    f"Fallback active: {secondary.upper()} "
                    f"({primary.upper()} unhealthy)")
            elif secondary_ready and failure_age >= 1.5:
                if current == primary or current is None:
                    # The minimum dwell is only for returning to a recovered
                    # primary. A newly failed primary must still fail over
                    # after the activation delay, even if it recovered only
                    # moments ago.
                    current = secondary
                    self._fallback_last_switch_at = now
                    reason = (
                        f"Fallback active: {secondary.upper()} "
                        f"({primary.upper()} unavailable)")
                else:
                    reason = (
                        f"{secondary.upper()} recovery pending after "
                        f"{primary.upper()} failure")
            else:
                current = None
                reason = (
                    f"{primary.upper()} unavailable; fallback activation "
                    "delay" if configured.get(primary) else
                    f"{primary.upper()} not configured; fallback activation "
                    "delay")
                if not secondary_ready:
                    reason += f"; {secondary.upper()} is not ready"

        self._fallback_active_technology = current
        self._fallback_reason = reason
        return current, reason, current != old

    @staticmethod
    def _technology_health_reason(technology: str, configured: bool,
                                  health: dict, simulated: bool) -> str:
        if simulated:
            return "Unavailable by diagnostic simulation"
        if not configured:
            return "Technology not configured"
        if not health.get("connected"):
            freshness = health.get("freshness")
            if freshness == "stale":
                return "No fresh observations; receiver is stale"
            if health.get("connection") in ("unavailable", "degraded"):
                return "Receiver unhealthy or unavailable"
            return "Receiver disconnected; waiting for fresh observations"
        if not health.get("calibrated"):
            return "Calibration incomplete; motion evidence is suppressed"
        return "Healthy and calibrated"

    def _technology_diagnostics(self, health: dict, ready: dict,
                                configured: dict, active_technology: str,
                                measurement_rows, simulated: set,
                                active_sensors: set) -> dict:
        result = {}
        confirmation_sensors = (
            self._confirmation_snapshot.get("sensors", {}))
        for technology in ("rssi", "csi"):
            threshold = self._confirmation_threshold_for(technology)
            receiver_ids = (
                (list(self._rssi_receiver_ids) or
                 ([None] if not self.topology_config and
                  self.backend is not None else []))
                if technology == "rssi" else
                list(self._csi_receiver_by_node.values()))
            tech_health = health.get(technology, {})
            rows = [
                row for row in measurement_rows
                if row.get("signal_type") == technology]
            calibrated_paths = sum(bool(row.get("calibrated")) for row in rows)
            path_count = (
                len(self.procs) if technology == "rssi" and
                not self.topology_config else
                (sum(
                    len(set(self._access_point_by_bssid) -
                        self._receiver_disabled_bssids(receiver_id))
                    for receiver_id in receiver_ids)
                 if technology == "rssi" else len(receiver_ids)))
            if technology == "rssi" and not self.topology_config:
                calibrated_paths = len(self._rssi_calibrated)
            if technology == "csi":
                receiver_health = [
                    node for node in tech_health.get("receiver_health", ())
                ]
                healthy_receivers = sum(
                    bool(node.get("connected"))
                    for node in receiver_health)
                if not receiver_health and tech_health.get("connected"):
                    healthy_receivers = len(receiver_ids)
            else:
                healthy_receivers = (
                    1 if tech_health.get("connected") and receiver_ids else 0)
            is_active = technology in active_sensors
            reason = self._technology_health_reason(
                technology, bool(configured.get(technology)), tech_health,
                technology in simulated)
            if not is_active and reason == "Healthy and calibrated":
                reason = (
                    "Standby technology; not selected for motion decisions")
            elif is_active and not ready.get(technology):
                if active_technology == "none":
                    reason = self._fallback_reason or reason
            decision = confirmation_sensors.get(technology, {})
            result[technology] = {
                "configured_receivers": len(receiver_ids),
                "healthy_receivers": healthy_receivers,
                "configured_paths": path_count,
                "calibrated_paths": calibrated_paths,
                "freshness": tech_health.get("freshness", "unavailable"),
                "sample_age": tech_health.get("sample_age"),
                "last_observation_at": max(
                    (row.get("ts") for row in rows
                     if isinstance(row.get("ts"), (int, float))),
                    default=None),
                "motion_score": tech_health.get("motion_score"),
                "motion_decision": decision.get("status", "unconfirmed"),
                "motion_decision_reason": decision.get(
                    "reason", "No qualifying fresh motion observations"),
                "active_in_decision": is_active and bool(ready.get(technology)),
                "reason_if_excluded": "" if is_active else reason,
                "health_reason": reason,
                "threshold_context": (
                    f"{self.alarm_settings.sensitivity} sensitivity "
                    f"confirmation threshold {threshold:.3f}; native "
                    "technology score scales are independent"),
            }
        return result

    def _active_confirmation_sensors(self) -> set:
        mode = self._requested_mode()
        if mode == "fallback":
            return (
                {self._fallback_active_technology}
                if self._fallback_active_technology else set())
        if mode == "hybrid":
            return {"rssi", "csi"}
        return {mode} if mode in ("rssi", "csi") else set()

    def set_receiver_enabled(self, receiver_id: str, enabled: bool) -> dict:
        """Enable or disable one configured receiver without editing topology."""
        if not self.control_enabled:
            raise PermissionError("receiver controls are not configured")
        if type(enabled) is not bool:
            raise ValueError("enabled must be a boolean")
        if receiver_id not in self._receiver_by_id:
            raise ValueError("receiver is not configured")
        with self._control_lock:
            was_enabled = receiver_id not in self._disabled_receivers
            if was_enabled == enabled:
                return self.get_snapshot()
            old_mode = self.sensing_mode
            old_rssi_receiver = self._rssi_receiver_id
            if enabled:
                self._disabled_receivers.discard(receiver_id)
            else:
                self._disabled_receivers.add(receiver_id)
            if self.receiver_settings_store:
                self.receiver_settings_store.save(self._disabled_receivers)

            with self._config_lock:
                self._apply_topology_config(self.topology_config)
                if not enabled:
                    self._calibration_loaded_paths = {
                        key for key in self._calibration_loaded_paths
                        if key[0] != receiver_id}
                self.backend = self._rssi_backends.get(
                    self._rssi_receiver_id, NoRssiBackend())
                if old_rssi_receiver != self._rssi_receiver_id:
                    self._rssi_retained_calibration.clear()
                    self._rssi_calibrated.clear()
                    self._rssi_calibration_started.clear()
                    self._rssi_last_valid_at = None
                    self._last_rssi_measurements = []
                    self._monitoring_radios = []
                    self.procs.clear()
                    self.order.clear()
                    self._snapshot_bssids.clear()
                    self.motion_confirmation.invalidate_sensor(
                        "rssi", "RSSI receiver changed; fresh evidence is required")
                self._restore_persisted_calibrations({receiver_id})
                receiver = self._receiver_by_id[receiver_id]
                if receiver["type"] == "esp32_csi":
                    self._last_csi_measurements = [
                        row for row in self._last_csi_measurements
                        if row.get("receiver_id") != receiver_id]
                    self.motion_confirmation.invalidate_sensor(
                        "csi", "CSI receiver configuration changed")
                self._reset_decision_state(
                    "Receiver configuration changed; fresh evidence is required",
                    time.time())
                self._fallback_active_technology = None
                self._fallback_unhealthy_since = None
                self._fallback_primary_healthy_since = None
                self._fallback_last_switch_at = None
                self._fallback_reason = ""

            with self._lock:
                if receiver["type"] == "esp32_csi":
                    self.snapshot.sensor_health["csi"] = (
                        self._empty_sensor_health())
                if (receiver["type"] == "linux_wifi" and
                        receiver_id in (old_rssi_receiver,
                                        self._rssi_receiver_id)):
                    self.snapshot.sensor_health["rssi"] = (
                        self._empty_sensor_health())
                configured_mode = self._configured_mode_for_display()
                configured = self._configured_technology_state()
                mode_status = (
                    "unconfigured"
                    if configured_mode in ("rssi", "csi") and
                    not configured.get(configured_mode) else
                    "unconfigured"
                    if configured_mode == "hybrid" and
                    not all(configured.values()) else
                    "unknown")
                self.snapshot.sensing_mode = self.sensing_mode
                self.snapshot.configured_sensing_mode = configured_mode
                self.snapshot.fallback_priority = self.fallback_priority
                self.snapshot.active_technology = None
                self.snapshot.fallback_active = False
                self.snapshot.mode_status = mode_status
                self.snapshot.mode_reason = (
                    "Receiver configuration changed; waiting for fresh health")
                self.snapshot.fallback_reason = (
                    "Waiting for receiver health"
                    if configured_mode == "fallback" else "")
                self.snapshot.sensing_links = self._configured_sensing_links()
                if old_rssi_receiver != self._rssi_receiver_id:
                    self.snapshot.links = []
                    self.snapshot.n_links = 0
                    self.snapshot.n_reliable = 0
                    self.snapshot.activity_aps = []
                    self.snapshot.most_relevant_ap = None
                    self.snapshot.energy = 0.0
                    self.snapshot.z = 0.0
                    self.snapshot.sector = ""
                    self.snapshot.sector_conf = 0.0
                    self.snapshot.sectors = [0.0, 0.0, 0.0]
                self._confirmation_snapshot = self.motion_confirmation.snapshot(
                    raw_motion=self.snapshot.state in ("MOTION", "ACTIVE"),
                    now=time.time())
                self._set_confirmation_threshold_report(
                    self._confirmation_snapshot)
                self.snapshot.confirmation = self._confirmation_snapshot
                self.snapshot.motion_confirmed = bool(
                    self._confirmation_snapshot["confirmed"])
                self.snapshot.receivers = self._configured_receivers()
                self.snapshot.disabled_receivers = sorted(
                    self._disabled_receivers)
                self.snapshot.sensing_measurements = (
                    self._last_rssi_measurements + self._last_csi_measurements)
                self.snapshot.alarm_settings = self._alarm_settings_view()
            now = time.time()
            if self.store:
                self.store.log_event(
                    now, "receiver_enabled" if enabled else "receiver_disabled",
                    f"{receiver_id} {'enabled' if enabled else 'disabled'}")
            self._emit_event(
                "receiver_enabled" if enabled else "receiver_disabled",
                f"{receiver_id} {'enabled' if enabled else 'disabled'}", now)
            self._refresh_alarm_snapshot(now)
            self._broadcast_snapshot()
            return self.get_snapshot()

    def _alarm_settings_view(self, mode=None, active_technology=None,
                             configured_mode=None) -> dict:
        settings = self.alarm_settings.to_dict()
        values = {
            technology: {
                level: float(self._room_thresholds[technology][boundary])
                for level, boundary in SENSITIVITY_LEVELS.items()
            }
            for technology in ("rssi", "csi")
        }
        effective = self._confirmation_threshold_values(
            mode=mode, active_technology=active_technology,
            configured_mode=configured_mode)
        settings["technology_sensitivity_thresholds"] = values
        settings["effective_sensitivity_thresholds"] = effective
        settings["sensitivity_threshold"] = (
            next(iter(effective.values())) if len(effective) == 1 else None)
        settings["sensitivity_threshold_technology"] = (
            next(iter(effective)) if len(effective) == 1 else
            "hybrid" if len(effective) == 2 else None)
        return settings

    def _validate_room_thresholds(self, values, technology: str) -> dict:
        fields = ("still_enter", "motion_enter", "active_enter")
        if not isinstance(values, dict) or set(values) != set(fields):
            raise ValueError(
                f"{technology.upper()} thresholds must contain "
                "still_enter, motion_enter, and active_enter")
        clean = {}
        for field_name in fields:
            value = values[field_name]
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(
                    f"{technology.upper()} {field_name} must be a number "
                    "from 0 to 1")
            try:
                value = float(value)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError(
                    f"{technology.upper()} {field_name} must be finite and "
                    "between 0 and 1") from exc
            if not math.isfinite(value) or not 0.0 <= value <= 1.0:
                raise ValueError(
                    f"{technology.upper()} {field_name} must be finite and "
                    "between 0 and 1")
            clean[field_name] = value
        if not (clean["still_enter"] < clean["motion_enter"] <
                clean["active_enter"]):
            raise ValueError(
                f"{technology.upper()} thresholds must satisfy "
                "0 <= still_enter < motion_enter < active_enter <= 1")
        return clean

    def _effective_room_thresholds(self, mode: str,
                                   active_technology: Optional[str] = None,
                                   configured_mode: Optional[str] = None):
        selected_mode = configured_mode or mode
        if selected_mode == "fallback":
            technology = active_technology
            return (
                dict(self._room_thresholds[technology])
                if technology in ("rssi", "csi") else None)
        if selected_mode == "hybrid" or mode == "hybrid":
            return {
                boundary: self._fuse_hybrid(
                    self._room_thresholds["rssi"][boundary],
                    self._room_thresholds["csi"][boundary])
                for boundary in ("still_enter", "motion_enter", "active_enter")
            }
        technology = (
            selected_mode if selected_mode in ("rssi", "csi") else
            active_technology if active_technology in ("rssi", "csi") else
            mode if mode in ("rssi", "csi") else None)
        return (
            dict(self._room_thresholds[technology])
            if technology in ("rssi", "csi") else None)

    def _effective_motion_enter(self, mode: str,
                                active_technology: Optional[str] = None,
                                configured_mode: Optional[str] = None):
        thresholds = self._effective_room_thresholds(
            mode, active_technology, configured_mode)
        return thresholds["motion_enter"] if thresholds else None

    def _active_confirmation_sensors_for(
            self, mode=None, active_technology=None, configured_mode=None):
        mode = mode or getattr(self, "sensing_mode", "none")
        configured_mode = configured_mode or getattr(
            self, "_configured_mode_for_display", lambda: mode)()
        if configured_mode == "fallback":
            return (
                {active_technology}
                if active_technology in ("rssi", "csi") else set())
        if configured_mode == "hybrid" or mode == "hybrid":
            return {"rssi", "csi"}
        technology = (
            configured_mode if configured_mode in ("rssi", "csi") else
            active_technology if active_technology in ("rssi", "csi") else
            mode if mode in ("rssi", "csi") else None)
        return {technology} if technology else set()

    def _confirmation_threshold_for(self, technology: str) -> float:
        boundary = SENSITIVITY_LEVELS[self.alarm_settings.sensitivity]
        return float(self._room_thresholds[technology][boundary])

    def _confirmation_threshold_values(
            self, selected_sensors=None, mode=None,
            active_technology=None, configured_mode=None) -> dict:
        if selected_sensors is None:
            if mode is None and active_technology is None and \
                    configured_mode is None:
                snapshot = getattr(self, "snapshot", None)
                mode = getattr(snapshot, "sensing_mode", None)
                active_technology = getattr(
                    snapshot, "active_technology", None)
                configured_mode = getattr(
                    snapshot, "configured_sensing_mode", None)
            selected_sensors = self._active_confirmation_sensors_for(
                mode, active_technology, configured_mode)
        return {
            technology: self._confirmation_threshold_for(technology)
            for technology in ("rssi", "csi")
            if technology in selected_sensors
        }

    def _set_confirmation_threshold_report(self, confirmation: dict,
                                           selected_sensors=None, mode=None,
                                           active_technology=None,
                                           configured_mode=None) -> None:
        effective = self._confirmation_threshold_values(
            selected_sensors, mode, active_technology, configured_mode)
        confirmation["threshold"] = (
            next(iter(effective.values())) if len(effective) == 1 else None)
        confirmation["thresholds_by_technology"] = effective
        confirmation["sensitivity"] = self.alarm_settings.sensitivity

    def _motion_threshold_view(self, mode=None, active_technology=None,
                               configured_mode=None) -> dict:
        mode = mode or getattr(self, "sensing_mode", "none")
        configured_mode = configured_mode or getattr(
            self, "_configured_mode_for_display", lambda: mode)()
        technology_thresholds = {
            technology: dict(self._room_thresholds[technology])
            for technology in ("rssi", "csi")
        }
        effective = self._effective_room_thresholds(
            mode, active_technology, configured_mode)
        if configured_mode == "fallback":
            effective_technology = (
                active_technology
                if active_technology in ("rssi", "csi") else None)
        elif configured_mode == "hybrid" or mode == "hybrid":
            effective_technology = "hybrid"
        else:
            effective_technology = (
                configured_mode
                if configured_mode in ("rssi", "csi") else
                active_technology
                if active_technology in ("rssi", "csi") else
                mode if mode in ("rssi", "csi") else None)
        policy = (
            f"apply {self.hybrid_fusion} fusion independently to each "
            "RSSI/CSI boundary")
        if self.hybrid_fusion == "weighted":
            policy += f" (RSSI weight {self.hybrid_rssi_weight:g})"
        return {
            "unit": "normalized score (0–1)",
            "shared_thresholds": dict(self._shared_room_thresholds),
            "technology_thresholds": technology_thresholds,
            "effective_thresholds": (
                dict(effective) if effective is not None else None),
            "effective_technology": effective_technology,
            "shared_motion_enter": self._shared_room_thresholds["motion_enter"],
            "still_enter": self._shared_room_thresholds["still_enter"],
            "active_enter": self._shared_room_thresholds["active_enter"],
            "rssi_motion_enter": technology_thresholds["rssi"]["motion_enter"],
            "csi_motion_enter": technology_thresholds["csi"]["motion_enter"],
            "effective_motion_enter": (
                effective["motion_enter"] if effective is not None else None),
            "decision_mode": mode,
            "configured_mode": configured_mode,
            "active_technology": active_technology,
            "hybrid_fusion": self.hybrid_fusion,
            "hybrid_policy": policy,
        }

    def set_motion_thresholds(self, payload: dict) -> dict:
        """Update complete room-state thresholds, not alarm policy settings."""
        if not self.control_enabled:
            raise PermissionError("motion threshold controls are not configured")
        fields = (
            "rssi_still_enter", "rssi_motion_enter", "rssi_active_enter",
            "csi_still_enter", "csi_motion_enter", "csi_active_enter",
        )
        if not isinstance(payload, dict) or set(payload) != set(fields):
            raise ValueError(
                "settings must contain RSSI and CSI still_enter, "
                "motion_enter, and active_enter values")
        thresholds = {
            technology: self._validate_room_thresholds({
                boundary: payload[f"{technology}_{boundary}"]
                for boundary in ("still_enter", "motion_enter", "active_enter")
            }, technology)
            for technology in ("rssi", "csi")
        }
        with self._control_lock:
            if self.sensing_settings_store:
                self.sensing_settings_store.save_room_thresholds(
                    thresholds, self._shared_room_thresholds)
            changed = thresholds != self._room_thresholds
            self._room_thresholds = thresholds
            # Never combine debounce or confirmation evidence gathered under
            # different effective boundaries with the newly saved values.
            self.room.reset_pending()
            if changed:
                for technology in ("rssi", "csi"):
                    self.motion_confirmation.invalidate_sensor(
                        technology,
                        "Room-state thresholds changed; fresh evidence is required")
                self._confirmation_snapshot = self.motion_confirmation.snapshot(
                    raw_motion=self.snapshot.state in ("MOTION", "ACTIVE"),
                    now=time.time(),
                    active_sensors=self._active_confirmation_sensors_for(
                        self.snapshot.sensing_mode,
                        self.snapshot.active_technology,
                        self.snapshot.configured_sensing_mode))
                self._set_confirmation_threshold_report(
                    self._confirmation_snapshot)
            now = time.time()
            with self._lock:
                self.snapshot.motion_thresholds = self._motion_threshold_view(
                    self.snapshot.sensing_mode,
                    self.snapshot.active_technology,
                    self.snapshot.configured_sensing_mode)
                self.snapshot.confirmation = self._confirmation_snapshot
                self.snapshot.motion_confirmed = bool(
                    self._confirmation_snapshot["confirmed"])
                self.snapshot.alarm_settings = self._alarm_settings_view()
            if self.store:
                self.store.log_event(
                    now, "motion_thresholds",
                    "Technology-specific room-state thresholds updated")
            self._emit_event(
                "motion_thresholds",
                "Technology-specific room-state thresholds updated", now,
                motion_thresholds=self.snapshot.motion_thresholds)
            self._broadcast_snapshot()
            return self.get_snapshot()

    def set_alarm_settings(self, payload: dict) -> dict:
        """Update confirmation policy without touching raw room-state logic."""
        if not self.control_enabled:
            raise PermissionError("alarm settings control is not configured")
        if not isinstance(payload, dict) or set(payload) != {
                "sensitivity", "motion_confirmation_seconds",
                "motion_confirmation_peaks"}:
            raise ValueError(
                "settings must contain sensitivity, "
                "motion_confirmation_seconds, and motion_confirmation_peaks")
        settings = ConfirmationSettings(
            sensitivity=payload["sensitivity"],
            motion_confirmation_seconds=payload["motion_confirmation_seconds"],
            motion_confirmation_peaks=payload["motion_confirmation_peaks"])
        with self._control_lock:
            if self.alarm_settings_store:
                self.alarm_settings_store.save(settings)
            self.alarm_settings = settings
            self.motion_confirmation.configure(settings)
            now = time.time()
            with self._lock:
                previous_activity_state = self._monitoring_activity_state
                self.activity_state_window.configure(
                    settings.motion_confirmation_seconds,
                    settings.motion_confirmation_peaks)
                current_activity_state = self.activity_state_window.current(
                    self.snapshot.state, now)
                self._monitoring_activity_state = current_activity_state
                activity_transition = (
                    f"{previous_activity_state}->{current_activity_state}"
                    if previous_activity_state != current_activity_state
                    else None)
                armed = bool(self.snapshot.armed)
            self._confirmation_snapshot = self.motion_confirmation.snapshot(
                raw_motion=self.snapshot.state in ("MOTION", "ACTIVE"),
                now=now)
            self._set_confirmation_threshold_report(
                self._confirmation_snapshot)
            if self.store:
                self.store.log_event(
                    now, "alarm_settings", "Confirmation settings updated")
                if activity_transition:
                    self.store.log_event(
                        now, "activity_transition", activity_transition,
                        armed=armed)
            self._emit_event(
                "alarm_settings", "Confirmation settings updated", now,
                alarm_settings=self._alarm_settings_view())
            if activity_transition:
                self._emit_event(
                    "activity_transition", activity_transition, now,
                    armed=armed)
            self._refresh_alarm_snapshot(now)
            self._broadcast_snapshot()
            return self.get_snapshot()

    def set_bssid_enabled(self, bssid: str, enabled: bool,
                          receiver_id: Optional[str] = None) -> dict:
        """Toggle one configured emitter path for RSSI receiver(s)."""
        if not self.control_enabled:
            raise PermissionError("BSSID controls are not configured")
        if type(enabled) is not bool:
            raise ValueError("enabled must be a boolean")
        normalized = normalize_bssid(bssid)
        if normalized not in self._access_point_by_bssid:
            raise ValueError("BSSID is not a configured transmitter")
        targets = (
            [receiver_id] if receiver_id is not None
            else list(self._rssi_receiver_ids))
        if not targets:
            raise ValueError("emitter controls require a configured RSSI receiver")
        if any(target not in self._rssi_receiver_ids for target in targets):
            raise ValueError(
                "emitter controls apply to configured RSSI receivers; "
                "CSI is receiver-level")
        with self._control_lock:
            with self._config_lock:
                targeted_active = self._rssi_receiver_id in targets
                changed = any(
                    (normalized in self._receiver_disabled_bssids(target)) ==
                    enabled for target in targets)
                if not changed:
                    return self.get_snapshot()
                for target in targets:
                    disabled = self._disabled_bssids_by_receiver.setdefault(
                        target, set())
                    if enabled:
                        disabled.discard(normalized)
                    else:
                        disabled.add(normalized)
                        self._calibration_loaded_paths = {
                            key for key in self._calibration_loaded_paths
                            if not (key[0] == target and key[1] == normalized)}
                        if target == self._rssi_receiver_id:
                            processor = self.procs.pop(normalized, None)
                            if processor and normalized in self._rssi_calibrated:
                                self._rssi_retained_calibration[normalized] = (
                                    processor.stats.baseline,
                                    processor.noise_floor)
                            else:
                                self._rssi_calibrated.discard(normalized)
                            self._rssi_calibration_started.pop(normalized, None)
                            self.order = [
                                current for current in self.order
                                if current != normalized]
                            self._rssi_fresh_bssids.discard(normalized)
                        self._last_rssi_measurements = [
                            row for row in self._last_rssi_measurements
                            if not (row.get("receiver_id") == target and
                                    str(row.get("bssid", "")).upper() ==
                                    normalized)]
                self._refresh_disabled_bssids()
                if self.bssid_settings_store:
                    save_paths = getattr(
                        self.bssid_settings_store, "save_by_receiver", None)
                    if callable(save_paths):
                        save_paths(self._disabled_bssids_by_receiver)
                    else:
                        self.bssid_settings_store.save(self._disabled_bssids)
                if enabled:
                    self._restore_persisted_calibrations()
                for target in targets:
                    if target == self._rssi_receiver_id:
                        self.motion_confirmation.invalidate_bssid(
                            normalized,
                            "BSSID configuration changed; fresh evidence is required")
            with self._lock:
                keep = (
                    [
                        (key, link) for key, link in zip(
                            self._snapshot_bssids, self.snapshot.links)
                        if key != normalized
                    ] if targeted_active else list(zip(
                        self._snapshot_bssids, self.snapshot.links)))
                self._snapshot_bssids = [key for key, _link in keep]
                self.snapshot.links = [link for _key, link in keep]
                self.snapshot.n_links = len(keep)
                self.snapshot.n_reliable = sum(
                    bool(link.get("reliable")) for _key, link in keep)
                self.snapshot.activity_aps = self._activity_ap_summary({
                    key: processor.stats
                    for key, processor in self.procs.items()
                })
                self.snapshot.most_relevant_ap = self._most_relevant_ap(
                    self.snapshot.activity_aps)
                self.snapshot.disabled_bssids = sorted(self._disabled_bssids)
                self.snapshot.disabled_bssids_by_receiver = {
                    key: sorted(value)
                    for key, value in self._disabled_bssids_by_receiver.items()
                    if value
                }
                self.snapshot.sensing_links = self._configured_sensing_links()
                self.snapshot.sensing_measurements = (
                    self._last_rssi_measurements + self._last_csi_measurements)
            now = time.time()
            event = "bssid_enabled" if enabled else "bssid_disabled"
            receiver_label = ", ".join(targets)
            detail = (
                f"{normalized} {'enabled' if enabled else 'disabled'} for "
                f"{receiver_label}")
            if self.store:
                self.store.log_event(now, event, detail)
            self._emit_event(event, detail, now)
            self._confirmation_snapshot = self.motion_confirmation.snapshot(
                raw_motion=self.snapshot.state in ("MOTION", "ACTIVE"),
                now=now)
            self._set_confirmation_threshold_report(
                self._confirmation_snapshot)
            with self._lock:
                self.snapshot.confirmation = self._confirmation_snapshot
                self.snapshot.motion_confirmed = bool(
                    self._confirmation_snapshot["confirmed"])
            self._refresh_alarm_snapshot(now)
            self._broadcast_snapshot()
            return self.get_snapshot()

    def recalibrate(self, bssid: Optional[str] = None) -> dict:
        """Reset all baselines, or just one authorized RSSI transmitter."""
        with self._control_lock:
            with self._config_lock:
                mode = self._current_sensing_mode()
                if mode == "none":
                    raise ValueError("enable a sensing link before recalibrating")
                if bssid is not None:
                    self._recalibrate_bssid_locked(bssid, mode)
                    now = time.time()
                else:
                    self._calibration_generation += 1
                    if mode in ("rssi", "hybrid"):
                        for receiver_id in self._rssi_receiver_ids:
                            reset_bssids = (
                                set(self._access_point_by_bssid) -
                                self._receiver_disabled_bssids(receiver_id))
                            for target_bssid in reset_bssids:
                                self._delete_saved_calibration(
                                    receiver_id, target_bssid, "rssi")
                                self._calibration_saved_values.pop(
                                    (receiver_id, target_bssid, "rssi"), None)
                    if mode in ("csi", "hybrid"):
                        for receiver_id in self._csi_receiver_by_node.values():
                            self._delete_saved_calibration(
                                receiver_id, None, "csi")
                            self._calibration_saved_values.pop(
                                (receiver_id, None, "csi"), None)
                            for key in tuple(self._persisted_calibrations):
                                if (key[0] == receiver_id and key[1] is not None
                                        and key[2] == "csi"):
                                    self._delete_saved_calibration(*key)
                                    self._calibration_saved_values.pop(key, None)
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
                            self._receiver_by_id[receiver_id][
                                "calibration_seconds"]
                            for receiver_id in self._csi_receiver_by_node.values())
                        reset = getattr(
                            self.csi_backend, "reset_calibration", None)
                        if reset:
                            reset()

                    self.room = RoomState(self.room.cfg)
                    self.anomaly = AnomalyZScore()
                    self.motion_confirmation.configure(self.alarm_settings)
                    self._confirmation_snapshot = (
                        self.motion_confirmation.snapshot(
                            raw_motion=False, now=time.time()))
                    self._set_confirmation_threshold_report(
                        self._confirmation_snapshot)
                    self._calibration_active = False
                    now = time.time()
                    self._record_calibration_status(
                        True, now,
                        reason=f"manual full recalibration requested "
                        f"(mode={mode})")
                    with self._lock:
                        self.snapshot.ts = now
                        self.snapshot.energy = 0.0
                        self.snapshot.z = 0.0
                        self.snapshot.state = "CALIBRATING"
                        self.snapshot.dwell = 0.0
                        self.snapshot.n_links = 0
                        self.snapshot.n_reliable = 0
                        self.snapshot.calibrating = True
                        self.snapshot.calib_remaining = max(
                            durations, default=0.0)
                        self.snapshot.links = []
                        self.snapshot.activity_aps = []
                        self.snapshot.most_relevant_ap = None
                        self.snapshot.sensing_measurements = []
                        self.snapshot.sector = ""
                        self.snapshot.sector_conf = 0.0
                        self.snapshot.sensing_mode = mode
                        self.snapshot.mode_status = "calibrating"
                        self.snapshot.sensor_health = {
                            "rssi": self._empty_sensor_health(),
                            "csi": self._empty_sensor_health(),
                        }
                        self.snapshot.confirmation = self._confirmation_snapshot
                        self.snapshot.motion_confirmed = False
            self._refresh_alarm_snapshot(now)
            self._broadcast_snapshot()
            return self.get_snapshot()

    def _recalibrate_bssid_locked(self, bssid: str, mode: str) -> dict:
        """Reset one active RSSI emitter path, preserving other baselines."""
        if not isinstance(bssid, str):
            raise ValueError("BSSID must be a configured transmitter")
        normalized = bssid.strip().upper()
        if normalized not in self._access_point_by_bssid:
            raise ValueError("BSSID is not configured")
        reset_rssi = mode in ("rssi", "hybrid") and self._rssi_receiver_id is not None
        if not reset_rssi:
            raise ValueError(
                "per-BSSID recalibration is supported for RSSI paths only")

        self._calibration_generation += 1
        self.motion_confirmation.invalidate_bssid(
            normalized, "BSSID recalibrated; fresh evidence is required")
        if reset_rssi:
            if self._rssi_receiver_id:
                self._delete_saved_calibration(
                    self._rssi_receiver_id, normalized, "rssi")
                self._calibration_saved_values.pop(
                    (self._rssi_receiver_id, normalized, "rssi"), None)
            self._drop_rssi_processor(normalized)
            self.order = [item for item in self.order if item != normalized]
        self._last_rssi_measurements = [
            row for row in self._last_rssi_measurements
            if not (row.get("receiver_id") == self._rssi_receiver_id and
                    str(row.get("bssid", "")).upper() == normalized)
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
                self._sensing_measurement_view())
            self._confirmation_snapshot = self.motion_confirmation.snapshot(
                raw_motion=self.snapshot.state in ("MOTION", "ACTIVE"),
                now=time.time())
            self._set_confirmation_threshold_report(
                self._confirmation_snapshot)
            self.snapshot.confirmation = self._confirmation_snapshot
            self.snapshot.motion_confirmed = bool(
                self._confirmation_snapshot["confirmed"])
            payload = self.snapshot.to_dict()
            listeners = list(self._listeners)

        for listener in listeners:
            try:
                listener(payload)
            except Exception:
                pass
        return payload

    def recalibrate_pair(self, receiver_id: str, bssid: Optional[str],
                         measurement: str) -> dict:
        """Reset one configured transmitter path or receiver-level CSI path."""
        with self._control_lock:
            with self._config_lock:
                if not isinstance(receiver_id, str) or not receiver_id:
                    raise ValueError("receiver_id must be a configured receiver")
                if measurement not in ("rssi", "csi"):
                    raise ValueError(
                        "measurement must be rssi or csi")
                if bssid is None and measurement != "csi":
                    raise ValueError(
                        "receiver-level recalibration is supported for CSI only")
                if measurement == "csi" and bssid is not None:
                    raise ValueError(
                        "CSI recalibration is receiver-level only")
                if bssid is not None and not isinstance(bssid, str):
                    raise ValueError("BSSID must be a configured transmitter")

                receiver = self._receiver_by_id.get(receiver_id)
                expected_type = (
                    "linux_wifi" if measurement == "rssi" else "esp32_csi")
                if not receiver or receiver.get("type") != expected_type:
                    raise ValueError(
                        f"receiver_id is not a configured {measurement.upper()} receiver")

                normalized = bssid.strip().upper() if bssid is not None else None
                if normalized is not None:
                    if normalized not in self._access_point_by_bssid:
                        raise ValueError("BSSID is not configured")
                    if self._is_bssid_disabled(receiver_id, normalized):
                        raise ValueError("BSSID is disabled")
                if receiver_id in self._disabled_receivers:
                    raise ValueError("receiver is disabled")

                route_enabled = any(
                    link.get("receiver") == receiver_id and
                    link.get("measurement") == measurement and
                    link.get("enabled")
                    for link in self._links_by_id.values())
                if not route_enabled:
                    raise ValueError(f"{measurement.upper()} sensing route is disabled")
                if measurement == "rssi" and receiver_id != self._rssi_receiver_id:
                    raise ValueError(
                        "only the active RSSI receiver has an independent DSP baseline")

                self._calibration_generation += 1
                reason = (
                    f"{measurement.upper()} " +
                    ("receiver-level" if normalized is None else
                     "receiver/transmitter") +
                    " path recalibrated; "
                    "fresh evidence is required")
                self.motion_confirmation.invalidate_path(
                    measurement, (
                        normalized if measurement == "rssi"
                        else f"{receiver['node_id']}|" +
                        (normalized or "receiver-level")), reason)
                if measurement == "csi":
                    node_id = receiver.get("node_id")
                    if self._csi_receiver_by_node.get(node_id) != receiver_id:
                        raise ValueError("CSI sensing route is disabled")
                    reset_measurement = getattr(
                        self.csi_backend, "reset_measurement", None)
                    if not callable(reset_measurement):
                        raise ValueError(
                            "CSI backend does not support pair-specific recalibration")
                    reset_measurement(node_id)
                else:
                    self._drop_rssi_processor(normalized)
                    self.order = [
                        item for item in self.order if item != normalized]
                self._delete_saved_calibration(
                    receiver_id, normalized, measurement)
                self._calibration_saved_values.pop(
                    (receiver_id, normalized, measurement), None)
                rows = (
                    self._last_csi_measurements if measurement == "csi"
                    else self._last_rssi_measurements)
                retained = [
                    row for row in rows
                    if not (
                        row.get("receiver_id") == receiver_id and
                        ((row.get("bssid") is None and normalized is None) or
                         str(row.get("bssid", "")).upper() == normalized) and
                        row.get("signal_type") == measurement)
                ]
                if measurement == "csi":
                    self._last_csi_measurements = retained
                else:
                    self._last_rssi_measurements = retained
                    self._monitoring_radios = [
                        row for row in self._monitoring_radios
                        if str(row.get("bssid", "")).upper() != normalized]
                    with self._lock:
                        kept = [
                            (key, item) for key, item in zip(
                                self._snapshot_bssids, self.snapshot.links)
                            if key != normalized]
                        self._snapshot_bssids = [key for key, _ in kept]
                        self.snapshot.links = [item for _, item in kept]
                        self.snapshot.n_links = len(kept)
                        self.snapshot.n_reliable = sum(
                            bool(item.get("reliable")) for _, item in kept)

            self._broadcast_snapshot()
            return self.get_snapshot()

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
                    "Alarm armed" if armed else "Alarm disarmed",
                    armed=armed)
                if previous_alarm_active and not alarm_active:
                    self.store.log_event(
                        now, "alarm_clear", "Alarm cleared", armed=armed)
            self._emit_event(
                "armed" if armed else "disarmed",
                "Alarm armed" if armed else "Alarm disarmed", now)
            if previous_alarm_active and not alarm_active:
                self._emit_event("alarm_clear", "Alarm cleared", now)
            elif not previous_alarm_active and alarm_active:
                history_id = self._log_alarm_history(
                    now, "alarm_trigger", "Alarm active", armed=True)
                self._emit_event(
                    "alarm_trigger", "Alarm active", now,
                    history_id=history_id, armed=True,
                    motion_estimated_location=(
                        self.get_monitoring()["motion_estimated_location"]),
                    alarm_active=True,
                    motion_confirmed=bool(
                        self._confirmation_snapshot.get("confirmed")),
                    state=self.snapshot.state,
                    most_relevant_ap=self._alarm_notification_ap())
            for listener in listeners:
                try:
                    listener(payload)
                except Exception:
                    pass
            return payload

    def _alarm_status(self, state: str, now: float):
        remaining = self._arming_remaining(self.armed, self.armed_at, now)
        active = (
            self.armed and remaining <= 0 and
            not self._diagnostic_unavailable and
            bool(self._confirmation_snapshot.get("confirmed")))
        return remaining, active

    def _refresh_alarm_snapshot(self, now: float) -> None:
        with self._lock:
            self._set_confirmation_threshold_report(
                self._confirmation_snapshot)
            previous_active = self.snapshot.alarm_active
            remaining, active = self._alarm_status(self.snapshot.state, now)
            changed = (
                self.snapshot.alarm_active != active or
                (self.snapshot.arming_remaining > 0) != (remaining > 0))
            self.snapshot.arming_remaining = remaining
            self.snapshot.alarm_active = active
            self.snapshot.motion_confirmed = bool(
                self._confirmation_snapshot.get("confirmed"))
            confirmed = self.snapshot.motion_confirmed
            self.snapshot.confirmation = self._confirmation_snapshot
            self.snapshot.alarm_settings = self._alarm_settings_view()
            payload = self.snapshot.to_dict() if changed else None
            listeners = list(self._listeners) if changed else []

        if previous_active != active:
            if active:
                history_id = self._log_alarm_history(
                    now, "alarm_trigger", "Alarm active", armed=True)
            else:
                history_id = None
                if self.store:
                    self.store.log_event(
                        now, "alarm_clear", "Alarm cleared",
                        armed=bool(self.armed))
            self._emit_event(
                "alarm_trigger" if active else "alarm_clear",
                "Alarm active" if active else "Alarm cleared", now,
                history_id=history_id, armed=bool(self.armed),
                alarm_active=active,
                motion_confirmed=confirmed,
                motion_estimated_location=(
                    self.get_monitoring()["motion_estimated_location"]
                    if active else None),
                state=self.snapshot.state,
                most_relevant_ap=self._alarm_notification_ap())
        for listener in listeners:
            try:
                listener(payload)
            except Exception:
                pass

    def _alarm_history_source(self) -> dict:
        """Select confirmed, fresh source attribution without inventing it."""
        confirmation = self._confirmation_snapshot or {}
        confirmed_sensors = set(confirmation.get("confirmed_sensors") or ())
        sources_by_key = {}
        for technology in ("rssi", "csi"):
            if technology not in confirmed_sensors:
                continue
            sensor = (confirmation.get("sensors") or {}).get(technology, {})
            for path in sensor.get("paths", ()):
                if not path.get("confirmed"):
                    continue
                path_id = str(path.get("path_id") or "")
                receiver_id = None
                if technology == "rssi":
                    receiver_id = self._rssi_receiver_id
                elif "|" in path_id:
                    try:
                        node_id = int(path_id.split("|", 1)[0])
                    except (TypeError, ValueError):
                        node_id = None
                    if node_id is not None:
                        receiver_id = self._csi_receiver_by_node.get(node_id)
                try:
                    score = float(path["last_score"])
                except (KeyError, TypeError, ValueError, OverflowError):
                    score = None
                if not receiver_id or score is None:
                    continue
                source = {
                    "technology": technology.upper(),
                    "receiver_id": receiver_id,
                    "motion_score": score,
                }
                key = technology, receiver_id
                previous = sources_by_key.get(key)
                if previous is None or score > previous["motion_score"]:
                    sources_by_key[key] = source

        sources = sorted(
            sources_by_key.values(),
            key=lambda row: (row["technology"], row["receiver_id"]))
        primary = max(sources, key=lambda row: row["motion_score"]) if sources else {}
        technology_names = {row["technology"] for row in sources}
        technology = (
            "HYBRID" if len(technology_names) > 1 else
            next(iter(technology_names)) if technology_names else
            str(self.snapshot.sensing_mode or "unknown").upper())
        receiver_id = primary.get("receiver_id")
        if receiver_id is None and technology == "CSI":
            receiver_id = next(iter(self._csi_receiver_by_node.values()), None)
        if receiver_id is None and technology == "RSSI":
            receiver_id = self._rssi_receiver_id
        motion_score = primary.get("motion_score")
        if motion_score is None:
            motion_score = self.snapshot.energy
        return {
            "technology": technology,
            "receiver_id": receiver_id,
            "motion_score": motion_score,
            "sources": sources,
        }

    def _log_alarm_history(self, now: float, kind: str, detail: str, *,
                           armed: bool):
        if not self.store:
            return None
        source = self._alarm_history_source()
        location = self.get_monitoring()["motion_estimated_location"]
        return self.store.log_alarm_history(
            now, kind, detail, armed=armed,
            technology=source["technology"],
            receiver_id=source["receiver_id"],
            motion_score=source["motion_score"],
            sources=source["sources"],
            motion_estimated_location=location)

    def _arming_remaining(self, armed, armed_at, now: float) -> float:
        if not armed or armed_at is None:
            return 0.0
        return max(0.0, float(armed_at) + self.exit_delay_seconds - now)

    def _alarm_notification_ap(self) -> Optional[dict]:
        ap = self.snapshot.most_relevant_ap
        if (isinstance(ap, dict) and
                isinstance(ap.get("name"), str) and
                isinstance(ap.get("location"), str)):
            return dict(ap)
        candidates = [
            row for row in self._last_csi_measurements
            if (row.get("fresh") and row.get("calibrated") and
                isinstance(row.get("access_point_name"), str) and
                isinstance(row.get("access_point_location"), str) and
                row.get("value") is not None)
        ]
        if not candidates:
            return None
        row = max(candidates, key=lambda item: float(item["value"]))
        return {
            "name": row["access_point_name"],
            "location": row["access_point_location"],
            "energy": row["value"],
        }

    def _update_motion_confirmation(self, health: dict, csi_rows,
                                    wall_now: float,
                                    active_sensors=None) -> None:
        """Feed only newly observed, calibrated per-path scores."""
        rssi_health = health.get("rssi", {})
        if not self._rssi_receiver_id:
            self.motion_confirmation.invalidate_sensor(
                "rssi", "no enabled RSSI receiver")
        elif not rssi_health.get("connected") or not rssi_health.get("calibrated"):
            self.motion_confirmation.invalidate_sensor(
                "rssi", "RSSI receiver is disconnected or uncalibrated")
        else:
            self.motion_confirmation.mark_sensor_available("rssi")
            for bssid in list(self._rssi_fresh_bssids):
                processor = self.procs.get(bssid)
                if (processor is None or bssid not in self._rssi_calibrated or
                        processor.stats.last_observed_at is None):
                    continue
                self.motion_confirmation.observe(
                    "rssi", bssid, processor.stats.last_observed_at,
                    processor.stats.energy, True,
                    self._confirmation_threshold_for("rssi"),
                    now=wall_now)

        expected_nodes = set(self._csi_receiver_by_node)
        connected_rows = [
            row for row in csi_rows
            if row.get("node_id") in expected_nodes and row.get("connected")]
        if not expected_nodes:
            self.motion_confirmation.invalidate_sensor(
                "csi", "no enabled CSI receiver")
        elif not connected_rows:
            self.motion_confirmation.invalidate_sensor(
                "csi", "CSI receivers are disconnected")
        else:
            self.motion_confirmation.mark_sensor_available("csi")
            mono_now = time.monotonic()
            for row in csi_rows:
                if (row.get("node_id") not in expected_nodes or
                        not row.get("connected") or
                        not row.get("fresh") or
                        not row.get("calibrated") or
                        row.get("motion_score") is None):
                    continue
                try:
                    score = float(row["motion_score"])
                    sample_time = row.get("sample_time")
                    if sample_time is None:
                        age = row.get("sample_age")
                        if age is None:
                            continue
                        timestamp = wall_now - max(0.0, float(age))
                    else:
                        timestamp = wall_now - max(
                            0.0, mono_now - float(sample_time))
                except (TypeError, ValueError, OverflowError):
                    continue
                if row.get("attribution_level") not in (None, "receiver"):
                    continue
                path_id = f"{row['node_id']}|receiver-level"
                self.motion_confirmation.observe(
                    "csi", path_id, timestamp,
                    score, True, self._confirmation_threshold_for("csi"),
                    now=wall_now)

        self._confirmation_snapshot = self.motion_confirmation.snapshot(
            raw_motion=self.snapshot.state in ("MOTION", "ACTIVE"),
            now=wall_now, active_sensors=active_sensors)
        self._set_confirmation_threshold_report(
            self._confirmation_snapshot, active_sensors)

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
        """Return the single activity-state surface intended for monitors."""
        with self._lock:
            armed = bool(self.snapshot.armed)
            state = self.activity_state_window.current(
                self.snapshot.state, time.time())
            location = self._motion_estimated_location(
                armed, state, self.snapshot.fingerprint)
        return {
            "armed": armed,
            "monitor_state": state if armed else "DISARMED",
            "motion_estimated_location": location,
        }

    @staticmethod
    def _motion_estimated_location(armed: bool, monitor_state: str,
                                   fingerprint) -> Optional[str]:
        if not armed or monitor_state not in ("MOTION", "ACTIVE"):
            return None
        if (not isinstance(fingerprint, dict) or
                fingerprint.get("decision") != "localized"):
            return None
        room_id = fingerprint.get("room_id")
        if not isinstance(room_id, str) or not room_id.strip():
            return None
        return room_id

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
            if self._is_bssid_disabled(receiver_id, normalized):
                continue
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
            if self._is_bssid_disabled(receiver_id, normalized):
                continue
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
                "frequency_mhz": sample.frequencies_mhz.get(bssid),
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
            if not receiver_id:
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
                    receiver_id, None, "csi"),
                "access_point_id": None,
                "access_point_name": "",
                "access_point_location": "",
                "bssid": None,
                "attribution_level": "receiver",
                "protocol": "ADR-018",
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
                "subcarriers": health.get("subcarriers", 0),
                "frequency_mhz": health.get("frequency_mhz"),
                "rssi_dbm": health.get("rssi_dbm"),
                "connected": True,
                "fresh": bool(health.get("fresh")),
                "freshness": (
                    "fresh" if health.get("fresh") else "cached"),
                "sample_age": health.get("sample_age"),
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
    def _measurement_link_id(receiver_id: str, bssid: Optional[str],
                             signal_type: str) -> str:
        identity = bssid.upper() if bssid else "receiver-level"
        return f"{receiver_id}|{identity}|{signal_type}"

    def _authorized_measurement_routes(self):
        return {
            (receiver_id, bssid, measurement)
            for measurement, receiver_ids in (
                ("rssi", set(self._rssi_receiver_ids)),
                ("csi", set(self._csi_receiver_by_node.values())),
            )
            for receiver_id in receiver_ids
            for bssid in (
                self._monitoring_allowlist -
                self._receiver_disabled_bssids(receiver_id)
                if measurement == "rssi" else {None})
        }

    def _record_calibration_status(self, active: bool, ts: float,
                                   reason: str = "") -> None:
        active = bool(active)
        if active == self._calibration_active:
            return
        self._calibration_active = active
        detail = (
            "Sensor calibration started" if active else
            "Sensor calibration status ended")
        if reason:
            detail += f" ({reason})"
        if self.store:
            self.store.log_event(
                ts, "calibration_start" if active else "calibration_end",
                detail)
        self._emit_event(
            "calibration_start" if active else "calibration_end",
            detail, ts)

    def _route_rssi_sample(self, sample, receiver_id=None):
        if sample is None:
            return sample
        if not self.topology_config:
            return sample
        receiver_id = receiver_id or self._rssi_receiver_id
        if receiver_id not in self._rssi_receiver_ids:
            return None
        selected = (
            set(self._monitoring_allowlist) -
            self._receiver_disabled_bssids(receiver_id))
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
                    self._last_rssi_measurements = []
                    self._monitoring_radios = []
                else:
                    self._rssi_retained_calibration = {
                        bssid: values
                        for bssid, values in self._rssi_retained_calibration.items()
                        if bssid in by_bssid
                    }
                    self._rssi_calibrated.intersection_update(by_bssid)
                self._calibration_loaded_paths.clear()
                self._restore_persisted_calibrations()
                if (old_mode != self.sensing_mode or primary_source_changed):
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
                self._fallback_active_technology = None
                self._fallback_unhealthy_since = None
                self._fallback_primary_healthy_since = None
                self._fallback_last_switch_at = None
                self._fallback_reason = ""
                self.motion_confirmation.configure(self.alarm_settings)
                self._confirmation_snapshot = (
                    self.motion_confirmation.snapshot(now=time.time()))
                self._set_confirmation_threshold_report(
                    self._confirmation_snapshot)
            with self._lock:
                self.snapshot.topology_config_error = ""
                self.snapshot.topology_config_reloaded_at = time.time()
                self.snapshot.access_points = self._configured_access_points()
                self.snapshot.receivers = self._configured_receivers()
                self.snapshot.sensing_links = self._configured_sensing_links()
                self.snapshot.calibration_paths = (
                    self._configured_calibration_paths())
                self.snapshot.sensing_measurements = (
                    self._last_rssi_measurements + self._last_csi_measurements)
                self.snapshot.topology_config_editable = True
                self.snapshot.sensing_mode = self.sensing_mode
                self.snapshot.configured_sensing_mode = (
                    self._configured_mode_for_display())
                self.snapshot.active_technology = None
                self.snapshot.fallback_active = False
                self.snapshot.fallback_reason = (
                    "Waiting for receiver health"
                    if self._configured_mode_for_display() == "fallback" else "")
                self.snapshot.mode_status = "unknown"
                self.snapshot.mode_reason = (
                    "Sensing configuration changed; waiting for fresh health")
                self.snapshot.sensor_health = {
                    "rssi": self._empty_sensor_health(),
                    "csi": self._empty_sensor_health(),
                }
                self.snapshot.state = "UNKNOWN"
                self.snapshot.energy = 0.0
                self.snapshot.z = 0.0
                self.snapshot.dwell = 0.0
                self.snapshot.fingerprint = self.fingerprint_manager.snapshot()
                self.snapshot.confirmation = self._confirmation_snapshot
                self.snapshot.motion_confirmed = False
                self.snapshot.disabled_bssids = sorted(self._disabled_bssids)
                self.snapshot.disabled_bssids_by_receiver = {
                    key: sorted(value)
                    for key, value in self._disabled_bssids_by_receiver.items()
                    if value
                }
                self.snapshot.disabled_receivers = sorted(
                    self._disabled_receivers)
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
            self._refresh_alarm_snapshot(time.time())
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
            self.snapshot.motion_thresholds = self._motion_threshold_view(
                self.snapshot.sensing_mode,
                self.snapshot.active_technology,
                self.snapshot.configured_sensing_mode)
            self.snapshot.access_points = self._configured_access_points()
            self.snapshot.receivers = self._configured_receivers()
            self.snapshot.sensing_links = self._configured_sensing_links()
            self.snapshot.calibration_paths = (
                self._configured_calibration_paths())
            self.snapshot.sensing_measurements = (
                self._sensing_measurement_view())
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

    def _sensing_measurement_view(self, now: Optional[float] = None) -> List[dict]:
        """Return current measurement rows with RSSI freshness aged in real time."""
        now = time.time() if now is None else float(now)
        rssi_rows = []
        for row in self._last_rssi_measurements:
            current = dict(row)
            try:
                timestamp = float(current["ts"])
            except (KeyError, TypeError, ValueError, OverflowError):
                rssi_rows.append(current)
                continue
            if not math.isfinite(timestamp):
                rssi_rows.append(current)
                continue
            age = max(0.0, now - timestamp)
            current["sample_age"] = age
            if age > _RSSI_STALE_AFTER_SECONDS:
                current["fresh"] = False
                current["freshness"] = "stale"
            rssi_rows.append(current)
        return rssi_rows + [dict(row) for row in self._last_csi_measurements]

    def get_snapshot(self) -> dict:
        with self._lock:
            self.snapshot.motion_thresholds = self._motion_threshold_view(
                self.snapshot.sensing_mode,
                self.snapshot.active_technology,
                self.snapshot.configured_sensing_mode)
            self.snapshot.sensing_measurements = (
                self._sensing_measurement_view())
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

    def reset_fingerprint_room(self, room_id: str) -> dict:
        status = self.fingerprint_manager.reset_room(room_id)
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
                requested_mode_at_read = self._requested_mode()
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
                    freeze = getattr(
                        self.csi_backend, "set_calibration_frozen", None)
                    if callable(freeze):
                        freeze("csi" in self._diagnostic_unavailable)
                    try:
                        csi_observation = self.csi_backend.read()
                    except Exception:
                        csi_observation = None
                    self._last_csi_measurements = self._persist_csi_signals(
                        csi_observation, time.time())
                    export_calibrations = getattr(
                        self.csi_backend, "export_calibrations", None)
                    if callable(export_calibrations):
                        for node_id, noise_floor in (
                                export_calibrations().items()):
                            receiver_id = self._csi_receiver_by_node.get(node_id)
                            if not receiver_id:
                                continue
                            key = (receiver_id, None, "csi")
                            previous = self._calibration_saved_values.get(key)
                            if (previous is None or
                                    abs(previous - noise_floor) >= max(
                                        0.00001, abs(previous) * 0.002)):
                                self._save_calibration(
                                    receiver_id, None, "csi",
                                    noise_floor, noise_floor)
                                self._calibration_saved_values[key] = noise_floor
                else:
                    self._last_csi_measurements = []

            strict = getattr(self.backend, "strict_own_network", False)
            physical_ap_mode = getattr(self.backend, "physical_ap_mode", False)
            valid_rssi_sample = False
            rssi_energy = None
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
                        if "rssi" not in self._diagnostic_unavailable:
                            rssi_energy = self._process(
                                sample, calibrating=True, publish=False,
                                per_radio_calibration=True)
                            if self._rssi_fresh_bssids:
                                self._rssi_last_valid_at = time.monotonic()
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
                "configured": bool(self._rssi_receiver_ids),
                "receiver_id": self._rssi_receiver_id,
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
                    "node_id": node_id,
                    "receiver_id": self._csi_receiver_by_node.get(node_id),
                    "frequency_mhz": (
                        max(
                            connected_rows,
                            key=lambda row: row.get("sample_time") or 0
                        ).get("frequency_mhz")
                        if connected_rows else None),
                    "connected": bool(connected_rows),
                    "fresh": any(row.get("fresh") for row in connected_rows),
                    "freshness": (
                        "fresh" if any(
                            row.get("fresh") for row in connected_rows) else
                        "cached" if connected_rows else
                        "stale" if rows else "unavailable"),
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
                "configured": bool(expected_node_ids),
                "connected": csi_connected,
                "fresh": bool(csi_observation and csi_observation.fresh),
                "freshness": (
                    "fresh" if csi_observation and csi_observation.fresh else
                    "cached" if csi_connected else
                    "stale" if expected_node_ids else "unavailable"),
                "fresh_observations": sum(
                    bool(node.get("fresh")) for node in expected_nodes),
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
                "receiver_health": expected_nodes,
                "subcarriers": max(
                    (node.get("subcarriers", 0) for node in expected_nodes),
                    default=0),
                "accepted_frames": (
                    csi_observation.accepted_frames if csi_observation else 0),
                "datagrams_received": (
                    getattr(csi_observation, "datagrams_received", 0)
                    if csi_observation else 0),
                "protocol_valid_frames": (
                    getattr(csi_observation, "protocol_valid_frames", 0)
                    if csi_observation else 0),
                "malformed_csi_datagrams": (
                    getattr(csi_observation, "malformed_csi_datagrams", 0)
                    if csi_observation else 0),
                "unsupported_datagrams": (
                    getattr(csi_observation, "unsupported_datagrams", 0)
                    if csi_observation else 0),
                "rejected_frames": (
                    dict(getattr(csi_observation, "rejected_frames", {}) or {})
                    if csi_observation else {}),
                "error": csi_observation.error if csi_observation else "",
            }

            configured = self._configured_technology_state()
            actual_ready = {
                "rssi": bool(configured["rssi"] and
                             rssi_health["connected"] and
                             rssi_health["calibrated"]),
                "csi": bool(configured["csi"] and
                            csi_health["connected"] and
                            csi_health["calibrated"]),
            }
            simulated = set(self._diagnostic_unavailable)
            ready_by_technology = dict(actual_ready)
            for technology in simulated:
                ready_by_technology[technology] = False
            if "rssi" in simulated:
                rssi_health["simulated_unavailable"] = True
            if "csi" in simulated:
                csi_health["simulated_unavailable"] = True

            requested_mode = self._requested_mode()
            old_effective_mode = self.sensing_mode
            old_active_technology = self.snapshot.active_technology
            fallback_reason = ""
            fallback_active = False
            active_technology = None
            if requested_mode == "fallback":
                active_technology, fallback_reason, _fallback_changed = (
                    self._resolve_fallback(
                        ready_by_technology, configured, time.monotonic()))
                mode = active_technology or "none"
                fallback_active = bool(
                    active_technology and active_technology != (
                        "csi" if self.fallback_priority == "CSI_FIRST"
                        else "rssi"))
            else:
                mode = requested_mode
                if mode in ("rssi", "csi"):
                    active_technology = (
                        mode if ready_by_technology.get(mode) else None)
                elif mode == "hybrid":
                    active_technology = (
                        "hybrid" if ready_by_technology["rssi"] and
                        ready_by_technology["csi"] else None)

            if mode == "rssi":
                ready = ready_by_technology["rssi"]
                mode_status = (
                    "ready" if ready else
                    "unconfigured" if not configured["rssi"] else
                    "calibrating" if rssi_health["connected"] and
                    not rssi_health["calibrated"] else "unknown")
                mode_reason = self._technology_health_reason(
                    "rssi", configured["rssi"], rssi_health,
                    "rssi" in simulated)
                energy_override = None
                active_sensors = {"rssi"}
            elif mode == "csi":
                ready = ready_by_technology["csi"]
                mode_status = (
                    "ready" if ready else
                    "unconfigured" if not configured["csi"] else
                    "calibrating" if csi_health["connected"] and
                    not csi_health["calibrated"] else "unknown")
                mode_reason = self._technology_health_reason(
                    "csi", configured["csi"], csi_health,
                    "csi" in simulated)
                energy_override = (
                    (lambda _rssi: max(csi_scores, default=0.0))
                    if ready else None)
                active_sensors = {"csi"}
            elif mode == "hybrid":
                ready = ready_by_technology["rssi"] and ready_by_technology["csi"]
                if not configured["rssi"] or not configured["csi"]:
                    mode_status = "unconfigured"
                    missing = [
                        name.upper() for name in ("rssi", "csi")
                        if not configured[name]]
                    mode_reason = (
                        f"Hybrid requires both technologies; "
                        f"{', '.join(missing)} not configured")
                elif ready:
                    mode_status, mode_reason = "ready", "RSSI and CSI are healthy"
                elif any(
                        configured[technology] and
                        health_row.get("connected") and
                        not health_row.get("calibrated")
                        for technology, health_row in (
                            ("rssi", rssi_health), ("csi", csi_health))):
                    mode_status = "calibrating"
                    mode_reason = "One or more sensing paths are calibrating"
                elif ready_by_technology["rssi"] or ready_by_technology["csi"]:
                    mode_status = "degraded"
                    mode_reason = "Hybrid requires both technologies to be ready"
                else:
                    mode_status = "unknown"
                    mode_reason = "Neither technology has healthy calibrated evidence"
                energy_override = (
                    (lambda rssi: self._fuse_hybrid(
                        rssi, max(csi_scores, default=0.0)))
                    if ready else None)
                active_sensors = {"rssi", "csi"}
            else:
                ready = bool(active_technology)
                active_sensors = (
                    {active_technology} if active_technology else set())
                if ready:
                    mode_status = "ready"
                    mode_reason = fallback_reason
                elif any(
                        configured[technology] and
                        health_row.get("connected") and
                        not health_row.get("calibrated")
                        for technology, health_row in (
                            ("rssi", rssi_health), ("csi", csi_health))):
                    mode_status = "calibrating"
                    mode_reason = fallback_reason
                else:
                    mode_status = "unknown"
                    mode_reason = fallback_reason or (
                        "No healthy sensing technology")
                energy_override = (
                    (lambda _rssi: max(csi_scores, default=0.0))
                    if mode == "csi" and ready else None)
                if mode == "rssi":
                    energy_override = None

            if not ready:
                active_sensors = set()

            # Simulated outages are a diagnostic-only health override. They do
            # not alter measurements, baselines, room fingerprints, or alarms.
            health = {"rssi": rssi_health, "csi": csi_health}
            technology_mode = mode
            mode_changed = (
                requested_mode != self.snapshot.configured_sensing_mode or
                technology_mode != old_effective_mode or
                active_technology != old_active_technology)
            if mode_changed:
                self._reset_decision_state(
                    "Sensing technology changed; fresh evidence is required",
                    tick)
                if requested_mode == "fallback":
                    transition_kind = (
                        "sensing_failover"
                        if fallback_active else
                        "sensing_recovery" if active_technology else
                        "sensing_unavailable")
                    self._record_mode_transition(
                        old_active_technology, active_technology,
                        fallback_reason or mode_reason, tick, transition_kind)

            with self._control_lock:
                self._update_motion_confirmation(
                    health, observation_rows, now_wall,
                    active_sensors=active_sensors)
                diagnostics = self._technology_diagnostics(
                    health, ready_by_technology, configured,
                    active_technology or "none",
                    self._last_rssi_measurements + self._last_csi_measurements,
                    simulated, active_sensors)

            with self._config_lock:
                if calibration_generation != self._calibration_generation:
                    pass
                elif requested_mode_at_read != self._requested_mode():
                    # Do not publish an in-flight sample under newly selected
                    # settings; the next tick will read both paths again.
                    self._set_unavailable_mode(
                        self.sensing_mode, "unknown", health, tick,
                        configured_mode=self._requested_mode(),
                        active_technology=None,
                        mode_reason="Mode changed during receiver read")
                elif ready:
                    selected_sample = sample or Sample(ts=tick)
                    fresh_csi = any(
                        row.get("fresh") and row.get("calibrated")
                        for row in observation_rows)
                    advance_state = (
                        bool(self._rssi_fresh_bssids)
                        if mode == "rssi" else
                        fresh_csi
                        if mode == "csi" else
                        bool(self._rssi_fresh_bssids or fresh_csi))
                    if mode_changed:
                        advance_state = False
                    self._process(
                        selected_sample, calibrating=False,
                        energy_override=energy_override, push_sample=False,
                        sensor_health=health, sensing_mode=mode,
                        mode_status=mode_status,
                        included_bssids=(
                            rssi_usable_bssids
                            if mode in ("rssi", "hybrid") else None),
                        advance_state=advance_state,
                        configured_mode=requested_mode,
                        active_technology=active_technology,
                        fallback_active=fallback_active,
                        fallback_reason=fallback_reason,
                        mode_reason=mode_reason,
                        technology_diagnostics=diagnostics)
                else:
                    self._set_unavailable_mode(
                        mode, mode_status, health,
                        sample.ts if valid_rssi_sample else tick,
                        configured_mode=requested_mode,
                        active_technology=active_technology,
                        fallback_active=fallback_active,
                        fallback_reason=fallback_reason,
                        mode_reason=mode_reason,
                        technology_diagnostics=diagnostics)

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
                              sensor_health: dict, ts: float,
                              configured_mode: Optional[str] = None,
                              active_technology: Optional[str] = None,
                              fallback_active: bool = False,
                              fallback_reason: str = "",
                              mode_reason: str = "",
                              technology_diagnostics=None) -> None:
        if not self._diagnostic_unavailable:
            self._record_calibration_status(
                status == "calibrating", ts,
                reason=f"mode={mode}; {mode_reason or status}")
        requested = configured_mode or self._configured_mode_for_display()
        active_sensors = (
            {active_technology}
            if requested == "fallback" and active_technology in ("rssi", "csi")
            else {"rssi", "csi"} if requested == "hybrid"
            else {requested} if requested in ("rssi", "csi")
            else set())
        selected_measurements = [
            row for row in (
                self._last_rssi_measurements + self._last_csi_measurements)
            if row.get("signal_type") in active_sensors
        ]
        fingerprint = (
            self.snapshot.fingerprint if self._diagnostic_unavailable else
            self.fingerprint_manager.observe(
                selected_measurements, ts,
                measurement_types=active_sensors))
        with self._lock:
            self.snapshot.ts = ts
            self.snapshot.state = (
                "CALIBRATING" if status == "calibrating" else
                "DEGRADED" if status == "degraded" else "UNKNOWN")
            self.snapshot.energy = 0.0
            self.snapshot.z = 0.0
            self.snapshot.dwell = 0.0
            self.snapshot.calibrating = status == "calibrating"
            self.snapshot.sensing_mode = mode
            self.snapshot.mode_status = status
            self.snapshot.mode_reason = mode_reason
            self.snapshot.configured_sensing_mode = (
                configured_mode or self._configured_mode_for_display())
            self.snapshot.fallback_priority = self.fallback_priority
            self.snapshot.active_technology = active_technology
            self.snapshot.motion_thresholds = self._motion_threshold_view(
                mode, active_technology,
                configured_mode or self._configured_mode_for_display())
            self.snapshot.fallback_active = fallback_active
            self.snapshot.fallback_reason = fallback_reason
            self.snapshot.last_mode_transition_at = (
                self._last_mode_transition_at)
            self.snapshot.technology_diagnostics = (
                technology_diagnostics or {})
            self.snapshot.diagnostic_simulation = {
                "active": bool(self._diagnostic_unavailable),
                "unavailable": sorted(self._diagnostic_unavailable),
                "reason": self._diagnostic_simulation_reason,
            }
            self.snapshot.sensor_health = sensor_health
            self.snapshot.confirmation = self._confirmation_snapshot
            self.snapshot.motion_confirmed = bool(
                self._confirmation_snapshot.get("confirmed"))
            self.snapshot.alarm_settings = self._alarm_settings_view()
            self.snapshot.fingerprint = fingerprint
            self.snapshot.sensing_links = self._configured_sensing_links()
            self.snapshot.access_points = self._configured_access_points()
            self.snapshot.receivers = self._configured_receivers()
            self.snapshot.calibration_paths = (
                self._configured_calibration_paths())
            self.snapshot.sensing_measurements = (
                self._sensing_measurement_view())
            self.snapshot.topology_config_editable = bool(
                self.topology_config_path)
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
                  advance_state: Optional[bool] = None,
                  configured_mode: Optional[str] = None,
                  active_technology: Optional[str] = None,
                  fallback_active: bool = False,
                  fallback_reason: str = "",
                  mode_reason: str = "",
                  technology_diagnostics=None):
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
                    if self._rssi_receiver_id:
                        self._save_calibration(
                            self._rssi_receiver_id, bssid, "rssi",
                            self.procs[bssid].stats.baseline,
                            self.procs[bssid].noise_floor)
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
        if current_mode == "csi":
            # RSSI remains independently sampled and calibrated, but its live
            # paths must not appear as decision links in CSI-only/fallback CSI.
            link_stats = {}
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
        if not self._diagnostic_unavailable:
            self._record_calibration_status(
                calibrating or mode_status == "calibrating", sample.ts,
                reason=(
                    f"mode={current_mode}; "
                    f"{mode_reason or mode_status or 'sensor status changed'}"))
        sec_e = sector_energies(link_stats, active_order, sectors=3)
        sec_idx, sec_conf = dominant_sector(sec_e)
        activity_aps = self._activity_ap_summary(link_stats)
        most_relevant_ap = self._most_relevant_ap(activity_aps)
        if current_mode == "csi":
            activity_aps = []
            most_relevant_ap = None

        if not advance_state:
            z, is_anom = self.snapshot.z, False
            # A technology switch deliberately invalidates prior occupancy
            # evidence. Keep UNKNOWN until the new path supplies fresh samples;
            # ordinary cached observations preserve the prior snapshot state.
            state, transition = self.snapshot.state, None
        elif calibrating:
            z, is_anom = 0.0, False
            state, transition = self.room.state, None
        else:
            z, is_anom = self.anomaly.push(fused)
            state, transition = self.room.update(
                fused, now=time.monotonic(),
                thresholds=self._effective_room_thresholds(
                    current_mode, active_technology, configured_mode))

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
                "fresh": bool(self._rssi_path_status.get(
                    (self._rssi_receiver_id, b.upper()), {}).get("fresh")),
                "freshness": self._rssi_path_status.get(
                    (self._rssi_receiver_id, b.upper()), {}).get(
                        "freshness", "unavailable"),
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
        fingerprint_technologies = (
            {"rssi", "csi"} if current_mode == "hybrid" else
            {current_mode} if current_mode in ("rssi", "csi") else set())
        fingerprint_measurements = [
            row for row in (
                self._last_rssi_measurements + self._last_csi_measurements)
            if row.get("signal_type") in fingerprint_technologies
        ]
        fingerprint = (
            self.snapshot.fingerprint if self._diagnostic_unavailable else
            self.fingerprint_manager.observe(
                fingerprint_measurements, sample.ts,
                measurement_types=fingerprint_technologies))
        selected_confirmation_sensors = self._active_confirmation_sensors_for(
            current_mode, active_technology, configured_mode)
        self._confirmation_snapshot = self.motion_confirmation.snapshot(
            raw_motion=state in ("MOTION", "ACTIVE"), now=time.time(),
            active_sensors=selected_confirmation_sensors)
        self._set_confirmation_threshold_report(
            self._confirmation_snapshot, selected_confirmation_sensors)
        snap = Snapshot(
            ts=sample.ts,
            sample_interval_seconds=self.interval,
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
            mode_reason=mode_reason,
            hybrid_fusion=self.hybrid_fusion,
            sensor_health=health,
            configured_sensing_mode=(
                configured_mode or self._configured_mode_for_display()),
            fallback_priority=self.fallback_priority,
            active_technology=active_technology,
            motion_thresholds=self._motion_threshold_view(
                current_mode, active_technology,
                configured_mode or self._configured_mode_for_display()),
            fallback_active=fallback_active,
            fallback_reason=fallback_reason,
            last_mode_transition_at=self._last_mode_transition_at,
            technology_diagnostics=technology_diagnostics or {},
            diagnostic_simulation={
                "active": bool(self._diagnostic_unavailable),
                "unavailable": sorted(self._diagnostic_unavailable),
                "reason": self._diagnostic_simulation_reason,
            },
            motion_confirmed=bool(self._confirmation_snapshot["confirmed"]),
            confirmation=self._confirmation_snapshot,
            alarm_settings=self._alarm_settings_view(
                current_mode, active_technology, configured_mode),
            disabled_bssids=sorted(self._disabled_bssids),
            disabled_bssids_by_receiver={
                key: sorted(value)
                for key, value in self._disabled_bssids_by_receiver.items()
                if value
            },
            disabled_receivers=sorted(self._disabled_receivers),
            access_points=self._configured_access_points(),
            receivers=self._configured_receivers(),
            sensing_links=self._configured_sensing_links(),
            sensing_measurements=self._sensing_measurement_view(),
            calibration_paths=self._configured_calibration_paths(),
            topology_config_editable=bool(self.topology_config_path),
            fingerprint=fingerprint,
        )
        with self._lock:
            snap.armed = self.armed
            snap.arming_remaining = self._arming_remaining(
                self.armed, self.armed_at, time.time())
            snap.alarm_active = self.snapshot.alarm_active
            snap.exit_delay_seconds = self.exit_delay_seconds
            snap.control_enabled = self.control_enabled
            snap.control_auth_required = self.control_auth_required
            previous_activity_state = self._monitoring_activity_state
            if (advance_state and not calibrating and
                    not self._diagnostic_unavailable):
                self.activity_state_window.observe(sample.ts, state)
            monitoring_activity_state = self.activity_state_window.current(
                state, sample.ts)
            self._monitoring_activity_state = monitoring_activity_state
            activity_transition = (
                f"{previous_activity_state}->{monitoring_activity_state}"
                if (not calibrating and
                    previous_activity_state != monitoring_activity_state)
                else None)
            motion_estimated_location = (
                None if self._diagnostic_unavailable else
                self._motion_estimated_location(
                    bool(snap.armed), monitoring_activity_state,
                    snap.fingerprint))
            previous_location = self._monitoring_location
            location_transition = (
                f"{previous_location or 'UNKNOWN'}->"
                f"{motion_estimated_location or 'UNKNOWN'}"
                if (not calibrating and
                    previous_location != motion_estimated_location)
                else None)
            self._monitoring_location = motion_estimated_location
            self.snapshot = snap
            self._snapshot_bssids = snapshot_bssids
            self._monitoring_radios = (
                [] if snap.sensing_mode == "csi"
                else self._monitoring_radios_for_sample(sample, active_order))
            listeners = list(self._listeners)

        if self.store and advance_state and not self._diagnostic_unavailable:
            self.store.log_sample(
                sample.ts, fused, state, len(link_stats), z,
                sensing_mode=current_mode)
            if transition:
                self.store.log_event(
                    sample.ts, "transition", transition, armed=bool(snap.armed))
            if is_anom:
                self.store.log_event(
                    sample.ts, "anomaly", f"z={z:.1f} energy={fused:.2f}")
        if (self.store and activity_transition and
                not self._diagnostic_unavailable):
            self.store.log_event(
                sample.ts, "activity_transition", activity_transition,
                armed=bool(snap.armed),
                motion_estimated_location=motion_estimated_location)
        if (self.store and location_transition and
                not self._diagnostic_unavailable):
            self.store.log_event(
                sample.ts, "location_transition", location_transition,
                armed=bool(snap.armed),
                motion_estimated_location=motion_estimated_location)

        if transition and not self._diagnostic_unavailable:
            self._emit_event(
                "transition", transition, sample.ts,
                armed=bool(snap.armed),
                most_relevant_ap=(
                    most_relevant_ap if current_mode == "rssi" else None))
        if activity_transition and not self._diagnostic_unavailable:
            self._emit_event(
                "activity_transition", activity_transition, sample.ts,
                armed=bool(snap.armed),
                motion_estimated_location=motion_estimated_location)
        if location_transition and not self._diagnostic_unavailable:
            self._emit_event(
                "location_transition", location_transition, sample.ts,
                armed=bool(snap.armed),
                motion_estimated_location=motion_estimated_location)
        if is_anom and not self._diagnostic_unavailable:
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
                    most_relevant_ap: Optional[dict] = None,
                    **extra) -> None:
        ev = {
            "_event": kind, "detail": detail, "ts": ts,
            "sensing_mode": self.sensing_mode,
        }
        if most_relevant_ap:
            ev["most_relevant_ap"] = most_relevant_ap
        ev.update(extra)
        with self._lock:
            listeners = list(self._listeners)
        for fn in listeners:
            try:
                fn(ev)
            except Exception:
                pass
