"""The sensing engine: the loop that turns WiFi readings into room state.

Runs in a background thread. Each tick it:
  1. reads a Sample from the capture backend,
  2. updates per-AP DSP (Hampel -> baseline -> motion energy -> coherence),
  3. fuses links into one room-energy value + coarse sector,
  4. drives the room state machine + anomaly detector,
  5. logs to SQLite and updates an atomic snapshot for the web UI.
"""

from __future__ import annotations

import json
import math
import os
import queue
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
from .control import (
    CALIBRATION_ALGORITHM_VERSIONS, CALIBRATION_EXPORT_FORMAT,
    CALIBRATION_EXPORT_VERSION,
    CALIBRATION_IDENTITY_SCHEMA_VERSION,
    SensingSettingsStore,
)
from .dsp import AnomalyZScore, LinkProcessor, LinkStats
from .fingerprint import FingerprintManager
from .fusion import dominant_sector, fuse_energy, sector_energies
from .receiver_metadata import (
    RADIO_CONTEXT_SCHEMA_CURRENT, RADIO_CONTEXT_SCHEMA_LEGACY,
    ReceiverMetadataPoller,
    management_address, radio_context_hash, receiver_endpoint_key,
)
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
_RECEIVER_RSSI_HISTORY_INTERVAL_SECONDS = 1.0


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
    configuration_errors: dict = field(default_factory=dict)
    receivers: List[dict] = field(default_factory=list)
    sensing_links: List[dict] = field(default_factory=list)
    sensing_routes: List[dict] = field(default_factory=list)
    sensing_measurements: List[dict] = field(default_factory=list)
    calibration_paths: List[dict] = field(default_factory=list)
    calibration_errors: List[dict] = field(default_factory=list)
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
                   sensing_settings_store=None,
                   access_point_settings_store=None,
                   receiver_metadata_interval: float = 30.0):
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
        self._dynamic_csi_identity = bool(
            callable(getattr(csi_backend, "set_receiver_configurations", None))
            and callable(getattr(csi_backend, "set_identity_bindings", None)))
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
        if (not math.isfinite(float(receiver_metadata_interval)) or
                not 0 < float(receiver_metadata_interval) <= 3600):
            raise ValueError(
                "receiver metadata interval must be between 0 and 3600 seconds")
        self._metadata_updates = queue.Queue()
        self._receiver_metadata_contexts = {}
        self._receiver_metadata_statuses = {}
        self._receiver_csi_reachable = {}
        self._receiver_metadata_transition_pending = set()
        self._receiver_metadata_transition_generation = {}
        self._receiver_metadata_interval = float(receiver_metadata_interval)
        self._receiver_metadata_poller = ReceiverMetadataPoller(
            self.topology_config.get("receivers", ()),
            interval=self._receiver_metadata_interval,
            on_update=lambda receiver_id, state: self._metadata_updates.put(
                (receiver_id, state)))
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
        self.access_point_settings_store = access_point_settings_store
        self._bssid_settings_error = None
        self._receiver_settings_error = None
        self._access_point_settings_error = None
        self._access_point_inventory_error = None
        self._last_verified_effective_source_ap = {}
        receiver_measurement_defaults = {}
        for receiver in self.topology_config.get("receivers", ()):
            receiver_id = receiver["id"]
            receiver_type = receiver["type"]
            linked_measurements = {
                link["measurement"]
                for link in self.topology_config.get("sensing_links", ())
                if link["receiver"] == receiver_id and link["enabled"]
            }
            supported = {
                "rssi": receiver_type in ("linux_wifi", "esp32_csi"),
                "csi": receiver_type == "esp32_csi",
            }
            default_measurement = (
                "rssi" if receiver_type == "linux_wifi" and
                "rssi" in linked_measurements else
                "csi" if receiver_type == "esp32_csi" and
                "csi" in linked_measurements else
                "rssi" if receiver_type == "esp32_csi" and
                "rssi" in linked_measurements else None)
            receiver_measurement_defaults[receiver_id] = {
                "type": receiver_type,
                "supported": supported,
                "default_measurement": default_measurement,
            }
        state_config = state_cfg or StateConfig()
        self._shared_room_thresholds = {
            "still_enter": float(state_config.still_enter),
            "motion_enter": float(state_config.motion_enter),
            "active_enter": float(state_config.active_enter),
        }
        persisted_sensing = (
            sensing_settings_store.load(
                self._shared_room_thresholds,
                receiver_defaults=receiver_measurement_defaults)
            if sensing_settings_store else {})
        self._mode_preference = persisted_sensing.get("mode") or "auto"
        self.fallback_priority = persisted_sensing.get(
            "fallback_priority", "CSI_FIRST")
        self._persisted_receiver_modes = dict(
            persisted_sensing.get("receiver_modes", {}))
        self._persisted_receiver_measurements = dict(
            persisted_sensing.get("receiver_measurements", {}))
        receiver_measurement_migration = persisted_sensing.get(
            "receiver_measurement_migration", {})
        self._receiver_measurement_migration_pending = dict(
            receiver_measurement_migration.get("pending", {})
            if isinstance(receiver_measurement_migration, dict) else {})
        self._receiver_measurement_migration_error = persisted_sensing.get(
            "receiver_measurement_migration_error")
        self._receiver_measurement_config = {}
        self._receiver_identity_bindings = dict(
            persisted_sensing.get("receiver_bindings", {}))
        self._receiver_identity_statuses = {}
        self._receiver_identity_quarantined = {
            receiver_id
            for receiver_id, binding
            in self._receiver_identity_bindings.items()
            if isinstance(binding, dict) and binding.get("quarantined") is True
        }
        self._persisted_calibrations = {
            SensingSettingsStore._calibration_key(row): row
            for row in persisted_sensing.get("calibrations", ())
        }
        self._calibration_errors = [
            dict(row) for row in persisted_sensing.get(
                "calibration_errors", ())
        ]
        self._calibration_restore_status = {}
        self._calibration_migration_pending = {}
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
        self._bssid_settings_error = getattr(
            bssid_settings_store, "load_error", None)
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
        self._receiver_settings_error = getattr(
            receiver_settings_store, "load_error", None)
        self._disabled_access_points = set(
            access_point_settings_store.load()
            if access_point_settings_store else ())
        self._access_point_settings_error = getattr(
            access_point_settings_store, "load_error", None)
        self._links_by_id = {}
        self._rssi_receiver_id = None
        self._rssi_receiver_ids = []
        self._configured_rssi_receiver_ids = []
        self._csi_receiver_by_node = {}
        self._receiver_sensing_modes = {}
        self._receiver_by_id = {
            receiver["id"]: receiver
            for receiver in self.topology_config.get("receivers", ())
        }
        self._last_csi_measurements = []
        self._last_receiver_rssi_measurements = []
        self._receiver_rssi_processors: Dict[str, LinkProcessor] = {}
        self._receiver_rssi_calibration_started: Dict[str, float] = {}
        self._receiver_rssi_last_history_sample: Dict[str, float] = {}
        self._receiver_rssi_calibrated = set()
        self._last_rssi_measurements = []
        self._rssi_source_timestamps = {}
        self._rssi_fresh_bssids = set()
        self._rssi_path_status = {}
        self._calibration_generation = 0
        self._apply_topology_config(self.topology_config)
        self._migrate_legacy_bssid_preferences()
        self._refresh_disabled_bssids()
        supplied_rssi_backends = dict(rssi_backends or {})
        if self.topology_config:
            configured_rssi_receiver_ids = list(dict.fromkeys(
                self._rssi_receiver_ids + [
                link["receiver"]
                for link in self.topology_config.get("sensing_links", ())
                if (link["enabled"] and
                    link["measurement"] == "rssi" and
                    self._receiver_by_id.get(
                        link["receiver"], {}).get("type") == "linux_wifi" and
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
        self._sync_rssi_backend_inventories()
        self._sync_csi_processing_gates()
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
        self._last_detection_update_advanced = False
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
                                    calibration_errors=[
                                        dict(row) for row in
                                        self._calibration_errors],
                                     topology_config_editable=bool(topology_config_path))
        self._monitoring_activity_state = self.snapshot.state
        self._monitoring_location = None
        self.fingerprint_manager = FingerprintManager(store)
        self.fingerprint_manager.update_topology(self.topology_config)
        self.fingerprint_manager.update_receiver_sources(
            self._fingerprint_receiver_sources())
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

    @staticmethod
    def _store_has_validated_configuration(store) -> bool:
        return bool(getattr(store, "has_validated_configuration", False))

    def _receiver_admin_enabled(self, receiver_id: str) -> bool:
        if (self._receiver_settings_error and
                not self._store_has_validated_configuration(
                    self.receiver_settings_store)):
            return False
        return receiver_id not in self._disabled_receivers

    def _access_point_admin_enabled(self, access_point_id: str) -> bool:
        if (self._access_point_settings_error and
                not self._store_has_validated_configuration(
                    self.access_point_settings_store)):
            return False
        if self._access_point_inventory_error:
            return False
        return access_point_id not in self._disabled_access_points

    def _bssid_preference_enabled(
            self, receiver_id: str, bssid: str) -> bool:
        if (self._bssid_settings_error and
                not self._store_has_validated_configuration(
                    self.bssid_settings_store)):
            return False
        return not self._is_bssid_disabled(receiver_id, bssid)

    def _configuration_errors(self) -> dict:
        errors = {}
        for key, store, message in (
                ("receiver", self.receiver_settings_store,
                 self._receiver_settings_error),
                ("bssid", self.bssid_settings_store,
                 self._bssid_settings_error),
                ("access_point", self.access_point_settings_store,
                 self._access_point_settings_error)):
            if message:
                errors[key] = {
                    "status": getattr(store, "load_status", "invalid"),
                    "message": message,
                    "using_last_known_good": (
                        self._store_has_validated_configuration(store)),
                }
        if self._access_point_inventory_error:
            errors["access_point_runtime"] = {
                "status": "unavailable",
                "message": self._access_point_inventory_error,
                "using_last_known_good": False,
            }
        return errors

    def _effective_access_point_inventory(self, config=None) -> dict:
        config = self.topology_config if config is None else config
        return {
            ap["name"]: {
                "id": ap["id"],
                "location": ap["location"],
                "bssids": list(ap["bssids"]),
            }
            for ap in (config or {}).get("access_points", ())
            if self._access_point_admin_enabled(ap["id"])
        }

    def _sync_rssi_backend_inventories(self) -> None:
        inventory = self._effective_access_point_inventory()
        seen = set()
        try:
            for source in self._rssi_backends.values():
                if id(source) in seen:
                    continue
                seen.add(id(source))
                setter = getattr(source, "set_access_point_inventory", None)
                if callable(setter):
                    setter(inventory)
        except (OSError, RuntimeError, ValueError) as exc:
            self._access_point_inventory_error = (
                f"Could not apply the enabled AP inventory to capture: {exc}. "
                "AP-bound monitoring is suspended until the inventory can be "
                "applied.")
            raise
        self._access_point_inventory_error = None

    def _receiver_effective_source_gate(self, receiver_id: str) -> dict:
        """Resolve only fresh effective_filter_mac metadata for AP gating."""
        metadata = self._receiver_metadata_view(receiver_id)
        source = metadata.get("monitored_source") or {}
        fresh = (
            metadata.get("metadata_freshness") == "fresh" and
            not metadata.get("source_transition_pending"))
        if fresh:
            resolution = source.get("resolution")
            bssid = source.get("mac")
            access_point = (
                self._access_point_by_bssid.get(str(bssid).upper())
                if resolution in ("known", "unknown") and
                isinstance(bssid, str) else None)
            if resolution == "known" and access_point:
                self._last_verified_effective_source_ap[receiver_id] = (
                    access_point["id"])
                enabled = self._access_point_admin_enabled(access_point["id"])
                return {
                    "status": "known_enabled" if enabled else "known_disabled",
                    "access_point_id": access_point["id"],
                    "access_point_name": access_point["name"],
                    "effective_filter_mac": bssid,
                    "suspended": not enabled,
                    "reason": (
                        None if enabled else
                        "effective_source_access_point_disabled"),
                }
            if resolution in ("unknown", "unfiltered"):
                self._last_verified_effective_source_ap[receiver_id] = None
                return {
                    "status": resolution,
                    "access_point_id": None,
                    "effective_filter_mac": bssid,
                    "suspended": False,
                    "reason": "AP-specific suppression is not guaranteed "
                    "without a known effective AP source",
                }

        previous_id = self._last_verified_effective_source_ap.get(receiver_id)
        previous_ap = next((
            ap for ap in self.topology_config.get("access_points", ())
            if ap.get("id") == previous_id), None)
        if previous_ap and not self._access_point_admin_enabled(previous_id):
            transition = bool(metadata.get("source_transition_pending"))
            invalid_fresh_source = (
                metadata.get("metadata_freshness") == "fresh" and
                not transition and
                source.get("resolution") in ("invalid", "not_reported"))
            return {
                "status": (
                    "transition_pending" if transition else
                    source.get("resolution")
                    if invalid_fresh_source else "stale"),
                "access_point_id": previous_id,
                "access_point_name": previous_ap.get("name"),
                "effective_filter_mac": None,
                "suspended": True,
                "reason": (
                    "verified_disabled_source_transition_pending"
                    if transition else
                    "verified_disabled_source_metadata_invalid"
                    if invalid_fresh_source else
                    "verified_disabled_source_metadata_stale"),
            }
        return {
            "status": (
                "transition_pending"
                if metadata.get("source_transition_pending") else
                source.get("resolution")
                if source.get("resolution") in (
                    "invalid", "not_reported", "unavailable") else
                metadata.get("metadata_freshness", "unavailable")),
            "access_point_id": previous_id,
            "effective_filter_mac": None,
            "suspended": False,
            "reason": (
                "AP-specific suppression is not guaranteed while the "
                "effective source is unknown, unfiltered, stale, or ambiguous"),
        }

    def _receiver_csi_processing_suspended(self, receiver_id: str) -> bool:
        if not self._receiver_admin_enabled(receiver_id):
            return True
        return bool(
            self._receiver_effective_source_gate(receiver_id).get("suspended"))

    def _migrate_legacy_bssid_preferences(self) -> None:
        if not self._legacy_disabled_bssids:
            return
        receiver_ids = list(self._configured_rssi_receiver_ids)
        if not receiver_ids:
            return
        for receiver_id in receiver_ids:
            self._disabled_bssids_by_receiver.setdefault(
                receiver_id, set()).update(self._legacy_disabled_bssids)
        self._legacy_disabled_bssids.clear()
        self._refresh_disabled_bssids()
        if self.bssid_settings_store:
            saver = getattr(
                self.bssid_settings_store, "save_by_receiver", None)
            if callable(saver):
                try:
                    saver(self._disabled_bssids_by_receiver)
                except OSError as exc:
                    self._bssid_settings_error = (
                        f"Could not persist migrated BSSID preferences: {exc}. "
                        "The previous settings file was preserved; verify its "
                        "permissions before restarting.")

    def _sync_csi_processing_gates(self) -> None:
        if not self.csi_backend:
            return
        if self._dynamic_csi_identity:
            configurations = deepcopy(getattr(
                self.csi_backend, "receiver_configurations", {}))
            changed = False
            for receiver_id, definition in configurations.items():
                suspended = self._receiver_csi_processing_suspended(
                    receiver_id)
                if definition.get("processing_suspended") is not suspended:
                    definition["processing_suspended"] = suspended
                    changed = True
            setter = getattr(
                self.csi_backend, "set_receiver_configurations", None)
            if changed and callable(setter):
                setter(configurations)
                self._refresh_csi_identity_bindings()
            return
        configurations = deepcopy(getattr(
            self.csi_backend, "node_configurations", {}))
        changed = False
        for node_id, receiver_id in self._csi_receiver_by_node.items():
            definition = configurations.get(node_id)
            if definition is None:
                continue
            suspended = self._receiver_csi_processing_suspended(receiver_id)
            if definition.get("processing_suspended") is not suspended:
                definition["processing_suspended"] = suspended
                changed = True
        setter = getattr(self.csi_backend, "set_node_configurations", None)
        if changed and callable(setter):
            setter(configurations)

    def _apply_topology_config(self, config: dict) -> None:
        access_points = {
            ap["id"]: ap for ap in (config or {}).get("access_points", ())
        }
        previous_receiver_measurements = dict(
            self._receiver_measurement_config)
        receivers = {
            receiver["id"]: receiver
            for receiver in (config or {}).get("receivers", ())
        }
        self._receiver_by_id = receivers
        self._receiver_metadata_poller.configure(receivers.values())
        self._receiver_metadata_contexts = {
            receiver_id: context
            for receiver_id, context in self._receiver_metadata_contexts.items()
            if receiver_id in receivers and
            receivers[receiver_id].get("type") == "esp32_csi"
        }
        self._receiver_metadata_statuses = {
            receiver_id: status
            for receiver_id, status in self._receiver_metadata_statuses.items()
            if receiver_id in receivers and
            receivers[receiver_id].get("type") == "esp32_csi"
        }
        self._receiver_csi_reachable = {
            receiver_id: reachable
            for receiver_id, reachable in self._receiver_csi_reachable.items()
            if receiver_id in receivers and
            receivers[receiver_id].get("type") == "esp32_csi"
        }
        self._receiver_metadata_transition_pending.intersection_update(
            receiver_id for receiver_id, receiver in receivers.items()
            if receiver.get("type") == "esp32_csi")
        self._receiver_metadata_transition_generation = {
            receiver_id: generation
            for receiver_id, generation
            in self._receiver_metadata_transition_generation.items()
            if receiver_id in receivers and
            receivers[receiver_id].get("type") == "esp32_csi"
        }
        self._receiver_measurement_config = {}
        for receiver_id, receiver in receivers.items():
            configured = (
                self._persisted_receiver_measurements.get(receiver_id) or
                previous_receiver_measurements.get(receiver_id))
            if (isinstance(configured, dict) and
                    type(configured.get("rssi_enabled")) is bool and
                    type(configured.get("csi_enabled")) is bool):
                self._receiver_measurement_config[receiver_id] = {
                    "rssi_enabled": configured["rssi_enabled"],
                    "csi_enabled": configured["csi_enabled"],
                }
                continue
            if receiver_id in self._receiver_measurement_migration_pending:
                self._receiver_measurement_config[receiver_id] = {
                    "rssi_enabled": False,
                    "csi_enabled": False,
                }
                continue
            if self._receiver_measurement_migration_error:
                self._receiver_measurement_config[receiver_id] = {
                    "rssi_enabled": False,
                    "csi_enabled": False,
                }
                continue
            links = [
                link for link in (config or {}).get("sensing_links", ())
                if link["receiver"] == receiver_id and link["enabled"]
            ]
            default = (
                "rssi" if receiver["type"] == "linux_wifi" and
                any(link["measurement"] == "rssi" for link in links) else
                "csi" if receiver["type"] == "esp32_csi" and
                any(link["measurement"] == "csi" for link in links) else
                None)
            self._receiver_measurement_config[receiver_id] = {
                "rssi_enabled": default == "rssi",
                "csi_enabled": default == "csi",
            }
        self._receiver_sensing_modes = {
            receiver_id: (
                "combined" if config["rssi_enabled"] and
                config["csi_enabled"] else
                "rssi" if config["rssi_enabled"] else
                "csi" if config["csi_enabled"] else "none")
            for receiver_id, config
            in self._receiver_measurement_config.items()
            if receivers.get(receiver_id, {}).get("type") == "esp32_csi"
        }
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
        self._configured_rssi_receiver_ids = [
            receiver_id for receiver_id, receiver in receivers.items()
            if (receiver["type"] == "linux_wifi" and
                any(link["receiver"] == receiver_id and
                    link["measurement"] == "rssi"
                    for link in (config or {}).get("sensing_links", ())))
        ]
        self._csi_receiver_by_node = {}
        self._configured_csi_receiver_ids = []
        self._all_csi_receiver_ids = [
            receiver["id"]
            for receiver in receivers.values()
            if receiver.get("type") == "esp32_csi"
        ]
        for link in enabled_sensing_links(config or {}):
            receiver = receivers[link["receiver"]]
            receiver_id = receiver["id"]
            if (receiver["type"] == "linux_wifi" and
                    link["measurement"] == "rssi" and
                    self._receiver_measurement_enabled(
                        receiver_id, "rssi")):
                if receiver_id not in self._rssi_receiver_ids:
                    self._rssi_receiver_ids.append(receiver_id)
            if (receiver["type"] == "esp32_csi" and
                    link["measurement"] == "csi" and
                    self._receiver_measurement_enabled(
                        receiver_id, "csi") and
                    receiver_id not in self._configured_csi_receiver_ids):
                self._configured_csi_receiver_ids.append(receiver_id)
        if not self._dynamic_csi_identity:
            for receiver_id in self._all_csi_receiver_ids:
                receiver = receivers[receiver_id]
                node_id = receiver.get(
                    "expected_node_id", receiver.get("node_id"))
                if node_id is not None:
                    self._csi_receiver_by_node[node_id] = receiver_id
        self._rssi_receiver_id = (
            self._rssi_receiver_ids[0] if self._rssi_receiver_ids else None)
        self._refresh_disabled_bssids()
        requested = self._requested_mode()
        self.sensing_mode = "none" if requested == "fallback" else requested

        if self.csi_backend:
            if self._dynamic_csi_identity:
                receiver_configurations = {}
                for receiver_id in self._all_csi_receiver_ids:
                    receiver = receivers[receiver_id]
                    receiver_configurations[receiver_id] = {
                        "allowed_sources": receiver["allowed_sources"],
                        "calibration_seconds": receiver["calibration_seconds"],
                        "csi_enabled": self._receiver_csi_enabled(
                            receiver_id),
                        "rssi_enabled": self._receiver_measurement_enabled(
                            receiver_id, "rssi"),
                        "processing_suspended": (
                            self._receiver_csi_processing_suspended(
                                receiver_id)),
                        "algorithm": receiver.get(
                            "csi_algorithm", "ravenscope"),
                        "ruview_top_k": receiver.get("ruview_top_k", 8),
                        "ruview_presence_threshold": receiver.get(
                            "ruview_presence_threshold", 0.0),
                        "ruview_max_subcarriers": receiver.get(
                            "ruview_max_subcarriers", 128),
                    }
                self.csi_backend.set_receiver_configurations(
                    receiver_configurations)
                self._refresh_csi_identity_bindings()
            else:
                node_configurations = {}
                for node_id, receiver_id in self._csi_receiver_by_node.items():
                    receiver = receivers[receiver_id]
                    node_configurations[node_id] = {
                        "allowed_sources": receiver["allowed_sources"],
                        "calibration_seconds": receiver["calibration_seconds"],
                        "csi_enabled": self._receiver_csi_enabled(
                            receiver_id),
                        "rssi_enabled": self._receiver_rssi_enabled(
                            receiver_id),
                        "processing_suspended": (
                            self._receiver_csi_processing_suspended(
                                receiver_id)),
                        "algorithm": receiver.get(
                            "csi_algorithm", "ravenscope"),
                        "ruview_top_k": receiver.get("ruview_top_k", 8),
                        "ruview_presence_threshold": receiver.get(
                            "ruview_presence_threshold", 0.0),
                        "ruview_max_subcarriers": receiver.get(
                            "ruview_max_subcarriers", 128),
                    }
                setter = getattr(
                    self.csi_backend, "set_node_configurations", None)
                if setter:
                    setter(node_configurations)

    def _receiver_runtime_node_id(self, receiver_id: str) -> Optional[int]:
        return next(
            (node_id for node_id, current_receiver_id
             in self._csi_receiver_by_node.items()
             if current_receiver_id == receiver_id),
            None)

    def _refresh_csi_identity_bindings(self, reconciled_receivers=()) -> set:
        """Resolve fresh runtime IDs to stable receiver IDs, fail-closed."""
        if not self._dynamic_csi_identity:
            return set()

        configured_ids = set(self._all_csi_receiver_ids)
        reports = {}
        report_owners = {}
        for receiver_id in configured_ids:
            state = self._receiver_metadata_state(receiver_id)
            metadata = state.get("metadata") or {}
            node_id = metadata.get("node_id")
            if (state.get("status") == "fresh" and
                    isinstance(node_id, int) and
                    not isinstance(node_id, bool) and 0 <= node_id <= 255):
                reports[receiver_id] = node_id
                report_owners.setdefault(node_id, []).append(receiver_id)

        stored_owners = {}
        for receiver_id, binding in self._receiver_identity_bindings.items():
            if receiver_id not in configured_ids or not isinstance(binding, dict):
                continue
            node_id = binding.get("node_id")
            if isinstance(node_id, int) and not isinstance(node_id, bool):
                stored_owners.setdefault(node_id, []).append(receiver_id)

        conflict_receivers = {
            receiver_id
            for owners in report_owners.values() if len(owners) > 1
            for receiver_id in owners
        }
        conflict_receivers.update(
            receiver_id
            for owners in stored_owners.values() if len(owners) > 1
            for receiver_id in owners
        )
        for node_id, owners in report_owners.items():
            for stored_owner in stored_owners.get(node_id, ()):
                if stored_owner != owners[0]:
                    conflict_receivers.add(stored_owner)
                    conflict_receivers.update(owners)

        # First observations bind automatically only when unique and not
        # colliding with a previously accepted identity.
        for receiver_id, node_id in reports.items():
            if receiver_id in self._receiver_identity_bindings:
                continue
            receiver = self._receiver_by_id.get(receiver_id, {})
            expected = receiver.get("expected_node_id")
            if (receiver_id in conflict_receivers or
                    expected is not None and expected != node_id):
                continue
            binding = {
                "node_id": node_id,
                "endpoint_key": receiver_endpoint_key(receiver),
            }
            try:
                saver = getattr(
                    self.sensing_settings_store,
                    "save_receiver_binding", None)
                if callable(saver):
                    saver(receiver_id, node_id, binding["endpoint_key"])
            except OSError:
                continue
            self._receiver_identity_bindings[receiver_id] = binding

        statuses = {}
        bindings = {}
        for receiver_id in configured_ids:
            receiver = self._receiver_by_id.get(receiver_id, {})
            state = self._receiver_metadata_state(receiver_id)
            metadata = state.get("metadata") or {}
            reported_node_id = metadata.get("node_id")
            fresh = state.get("status") == "fresh"
            binding = self._receiver_identity_bindings.get(receiver_id)
            endpoint_key = receiver_endpoint_key(receiver)
            expected = receiver.get("expected_node_id")
            status = "awaiting_metadata"
            reason = "waiting for a valid /ota/status node_id"
            bound_node_id = binding.get("node_id") if binding else None
            endpoint_matches = bool(
                binding and binding.get("endpoint_key") == endpoint_key)

            if receiver_id in conflict_receivers:
                status = "conflict"
                reason = "duplicate runtime node_id or endpoint claim"
            elif expected is not None and fresh and reported_node_id != expected:
                status = "expected_id_mismatch"
                reason = "reported runtime node_id differs from the optional expectation"
            elif (expected is not None and binding and
                  expected != bound_node_id):
                status = "expected_id_mismatch"
                reason = "optional expected_node_id changed from the accepted binding"
            elif binding and not endpoint_matches:
                status = "reconciliation_required"
                reason = "configured management/source endpoint changed"
            elif binding and fresh and reported_node_id != bound_node_id:
                status = "reconciliation_required"
                reason = "reported runtime node_id changed"
            elif binding and fresh:
                status = "bound"
                reason = "fresh metadata confirms the persisted binding"
            elif binding and not fresh:
                if reported_node_id is not None and reported_node_id != bound_node_id:
                    status = "reconciliation_required"
                    reason = "last reported runtime node_id differs from binding"
                else:
                    status = "stale_binding"
                    reason = (
                        "metadata is stale; retaining the previously verified "
                        "binding without confirming the runtime ID")
            elif fresh and expected is not None:
                status = "expected_id_mismatch"
                reason = "no binding exists for the configured expected node_id"
            elif fresh:
                status = "persistence_failed"
                reason = "could not persist the newly discovered identity binding"

            if receiver_id in self._receiver_identity_quarantined:
                status = "packet_mismatch"
                reason = "authorized source sent a conflicting runtime node_id"

            if (receiver_id in self._all_csi_receiver_ids and
                    binding and endpoint_matches and
                    status in ("bound", "stale_binding") and
                    receiver_id not in self._receiver_identity_quarantined):
                bindings[receiver_id] = bound_node_id
            statuses[receiver_id] = {
                "status": status,
                "reason": reason,
                "bound_node_id": bound_node_id,
                "reported_node_id": (
                    reported_node_id if fresh else None),
                "last_reported_node_id": reported_node_id,
                "metadata_freshness": state.get("status", "unavailable"),
                "endpoint_matches": endpoint_matches if binding else None,
                "reconciliation_available": (
                    fresh and reported_node_id is not None and
                    status in ("reconciliation_required", "packet_mismatch")),
                "packet_mismatch_count": (
                    getattr(self.csi_backend, "_identity_mismatch_counts", {})
                    .get(receiver_id, 0)),
            }

        old_routes = dict(self._csi_receiver_by_node)
        new_routes = {
            node_id: receiver_id
            for receiver_id, node_id in bindings.items()
        }
        changed_receivers = {
            receiver_id
            for receiver_id in set(old_routes.values()) |
            set(new_routes.values())
            if next((node_id for node_id, owner in old_routes.items()
                     if owner == receiver_id), None) !=
            next((node_id for node_id, owner in new_routes.items()
                  if owner == receiver_id), None)
        }
        self._csi_receiver_by_node = new_routes
        self._receiver_identity_statuses = statuses
        self.csi_backend.set_identity_bindings(
            bindings, reconciled_receivers=reconciled_receivers)

        old_node_by_receiver = {
            receiver_id: node_id
            for node_id, receiver_id in old_routes.items()
        }
        for receiver_id in changed_receivers:
            self._reset_receiver_radio_context(
                receiver_id,
                previous_node_id=old_node_by_receiver.get(receiver_id))
        if changed_receivers:
            self._restore_persisted_calibrations(changed_receivers)
        return changed_receivers

    def _receiver_identity_view(self, receiver_id: str) -> dict:
        state = self._receiver_identity_statuses.get(receiver_id)
        if state is None:
            if not self._dynamic_csi_identity:
                node_id = self._receiver_runtime_node_id(receiver_id)
                return {
                    "status": "legacy_configured" if node_id is not None
                    else "unavailable",
                    "reason": (
                        "legacy CSI backend uses a configured node route"
                        if node_id is not None else
                        "dynamic runtime identity is not configured"),
                    "bound_node_id": node_id,
                    "reported_node_id": None,
                    "metadata_freshness": "unavailable",
                    "reconciliation_available": False,
                    "packet_mismatch_count": 0,
                }
            return {
                "status": "unavailable",
                "reason": "dynamic runtime identity is not configured",
                "bound_node_id": None,
                "reported_node_id": None,
                "metadata_freshness": "unavailable",
                "reconciliation_available": False,
                "packet_mismatch_count": 0,
            }
        return dict(state)

    def _refresh_disabled_bssids(self) -> None:
        self._disabled_bssids = set().union(
            self._legacy_disabled_bssids,
            *self._disabled_bssids_by_receiver.values())

    def _receiver_disabled_bssids(self, receiver_id: str) -> set:
        return (
            self._legacy_disabled_bssids |
            self._disabled_bssids_by_receiver.get(receiver_id, set()))

    def _is_bssid_disabled(self, receiver_id: Optional[str], bssid: str) -> bool:
        normalized = str(bssid).upper()
        if (self._bssid_settings_error and
                not self._store_has_validated_configuration(
                    self.bssid_settings_store)):
            return True
        if receiver_id is None:
            return any(
                normalized in disabled
                for disabled in (
                    [self._legacy_disabled_bssids] +
                    list(self._disabled_bssids_by_receiver.values())))
        return normalized in self._receiver_disabled_bssids(receiver_id)

    def _effective_measurement_path_enabled(
            self, receiver_id: Optional[str], measurement: str,
            bssid: Optional[str] = None) -> bool:
        if not self.topology_config or receiver_id is None:
            return True
        receiver = self._receiver_by_id.get(receiver_id)
        if (receiver is None or not self._receiver_admin_enabled(receiver_id) or
                not self._receiver_measurement_enabled(
                    receiver_id, measurement)):
            return False
        if not any(
                link.get("receiver") == receiver_id and
                link.get("measurement") == measurement and
                link.get("enabled") is True
                for link in self._links_by_id.values()):
            return False
        if receiver.get("type") == "esp32_csi":
            if self._receiver_effective_source_gate(receiver_id).get(
                    "suspended"):
                return False
        if measurement == "rssi" and bssid:
            normalized = str(bssid).upper()
            access_point = self._access_point_by_bssid.get(normalized)
            if access_point and not self._access_point_admin_enabled(
                    access_point["id"]):
                return False
            if (receiver.get("type") == "linux_wifi" and
                    not self._bssid_preference_enabled(
                        receiver_id, normalized)):
                return False
        return True

    def _receiver_measurement_is_configured(
            self, receiver_id: str, measurement: str) -> bool:
        if measurement not in ("rssi", "csi"):
            return False
        receiver_measurement_config = getattr(
            self, "_receiver_measurement_config", {})
        configured = receiver_measurement_config.get(receiver_id)
        if not isinstance(configured, dict):
            receiver = getattr(self, "_receiver_by_id", {}).get(
                receiver_id, {})
            if receiver.get("type") == "esp32_csi":
                legacy_modes = getattr(self, "_receiver_sensing_modes", {})
                legacy_mode = legacy_modes.get(receiver_id)
                if legacy_mode in ("rssi", "csi"):
                    return legacy_mode == measurement
                return any(
                    link.get("receiver") == receiver_id and
                    link.get("enabled") and
                    link.get("measurement") == "csi"
                    for link in getattr(self, "_links_by_id", {}).values())
            return any(
                link.get("receiver") == receiver_id and
                link.get("enabled") and
                link.get("measurement") == measurement
                for link in getattr(self, "_links_by_id", {}).values())
        return configured.get(f"{measurement}_enabled") is True

    def _receiver_measurement_route_available(
            self, receiver_id: str, measurement: str) -> bool:
        return any(
            link.get("receiver") == receiver_id and
            link.get("measurement") == measurement and
            link.get("enabled") is True
            for link in getattr(self, "_links_by_id", {}).values())

    def _receiver_measurement_enabled(
            self, receiver_id: str, measurement: str) -> bool:
        receiver = getattr(self, "_receiver_by_id", {}).get(receiver_id, {})
        supported = (
            measurement == "rssi" and
            receiver.get("type") in ("linux_wifi", "esp32_csi") or
            measurement == "csi" and
            receiver.get("type") == "esp32_csi")
        return bool(
            supported and receiver_id not in getattr(
                self, "_disabled_receivers", set()) and
            self._receiver_measurement_is_configured(
                receiver_id, measurement) and
            self._receiver_measurement_route_available(
                receiver_id, measurement))

    def _effective_receiver_mode(self, receiver_id: str) -> str:
        """Compatibility label for old clients; never applies global mode."""
        configured = self._receiver_measurement_config.get(receiver_id, {})
        rssi = configured.get("rssi_enabled") is True
        csi = configured.get("csi_enabled") is True
        if rssi and csi:
            return "combined"
        if rssi:
            return "rssi"
        if csi:
            return "csi"
        return "none"

    def _receiver_metadata_state(self, receiver_id: str) -> dict:
        return self._receiver_metadata_poller.snapshot(receiver_id)

    def _receiver_metadata_view(self, receiver_id: str) -> dict:
        """Resolve firmware metadata without conflating association and source."""
        state = self._receiver_metadata_state(receiver_id)
        metadata = state.get("metadata") or {}
        reported = set(state.get("reported_fields") or ())
        invalid = set(state.get("invalid_fields") or ())

        def resolve_ap(field: str) -> dict:
            if field not in reported:
                resolution = "not_reported"
                bssid = None
            elif field in invalid:
                resolution = "invalid"
                bssid = None
            else:
                bssid = metadata.get(field)
                resolution = (
                    "unfiltered"
                    if bssid is None else
                    "known" if bssid in self._access_point_by_bssid else
                    "unknown")
            ap = self._access_point_by_bssid.get(bssid) if bssid else None
            return {
                "bssid": bssid,
                "resolution": resolution,
                "ap_id": ap.get("id") if ap else None,
                "ap_name": ap.get("name") if ap else None,
                "ap_location": ap.get("location") if ap else None,
            }

        configured = resolve_ap("wifi_bssid")
        connected = resolve_ap("connected_bssid")
        persisted_reported = "filter_mac" in reported
        persisted_filter_mac = (
            metadata.get("filter_mac")
            if persisted_reported and "filter_mac" not in invalid else None)
        if not persisted_reported:
            persisted_resolution = "not_reported"
        elif "filter_mac" in invalid:
            persisted_resolution = "invalid"
        elif persisted_filter_mac is None:
            persisted_resolution = "unset"
        else:
            persisted_resolution = (
                "known" if persisted_filter_mac in self._access_point_by_bssid
                else "unknown")

        effective_reported = "effective_filter_mac" in reported
        effective_filter_mac = (
            metadata.get("effective_filter_mac")
            if effective_reported and
            "effective_filter_mac" not in invalid else None)
        if not metadata:
            effective_resolution = "unavailable"
        elif not effective_reported:
            effective_resolution = "not_reported"
        elif "effective_filter_mac" in invalid:
            effective_resolution = "invalid"
        elif state.get("status") == "stale":
            effective_resolution = "stale"
        elif effective_filter_mac is None:
            effective_resolution = "unfiltered"
        elif effective_filter_mac in self._access_point_by_bssid:
            effective_resolution = "known"
        else:
            effective_resolution = "unknown"
        source_ap = (
            self._access_point_by_bssid.get(effective_filter_mac)
            if effective_filter_mac else None)
        mismatch = None
        if (state.get("status") == "fresh" and
                persisted_reported and effective_reported and
                "filter_mac" not in invalid and
                "effective_filter_mac" not in invalid):
            mismatch = persisted_filter_mac != effective_filter_mac

        context_effective_filter_mac = (
            effective_filter_mac if effective_reported and
            "effective_filter_mac" not in invalid else
            "__invalid__" if effective_reported else "__not_reported__")
        context_channel = (
            metadata.get("channel")
            if "channel" in reported and "channel" not in invalid
            else "__invalid__" if "channel" in reported
            else "__not_reported__")
        context_id = None
        if metadata:
            context_id = radio_context_hash(
                context_effective_filter_mac, context_channel,
                schema_version=RADIO_CONTEXT_SCHEMA_CURRENT)

        return {
            "status": state.get("status", "unavailable"),
            "last_success_at": state.get("last_success_at"),
            "last_attempt_at": state.get("last_attempt_at"),
            "age_seconds": state.get("age_seconds"),
            "last_error": state.get("last_error", ""),
            "metadata_freshness": state.get("status", "unavailable"),
            "reported_fields": sorted(reported),
            "invalid_fields": list(state.get("invalid_fields") or ()),
            "runtime_node_id": (
                metadata.get("node_id")
                if state.get("status") == "fresh" else None),
            "last_runtime_node_id": metadata.get("node_id"),
            "identity": self._receiver_identity_view(receiver_id),
            "configured_association": configured,
            "connected_ap": connected,
            "persisted_source_filter": {
                "mac": persisted_filter_mac,
                "resolution": persisted_resolution,
                "reported": persisted_reported,
            },
            "effective_source_filter": {
                "mac": effective_filter_mac,
                "resolution": effective_resolution,
                "reported": effective_reported,
            },
            "configuration_mismatch": mismatch,
            "source_transition_pending": (
                receiver_id in self._receiver_metadata_transition_pending),
            "monitored_source": {
                "mac": effective_filter_mac,
                "resolution": effective_resolution,
                "ap_id": source_ap.get("id") if source_ap else None,
                "ap_name": source_ap.get("name") if source_ap else None,
                "ap_location": source_ap.get("location") if source_ap else None,
                "attribution": (
                    "effective_monitored_source"
                    if effective_filter_mac else "unknown"),
            },
            "channel": (
                metadata.get("channel")
                if "channel" in reported else None),
            "wifi_connected": (
                metadata.get("wifi_connected")
                if "wifi_connected" in reported else None),
            "source_context_id": context_id,
            "source_context_schema_version": (
                RADIO_CONTEXT_SCHEMA_CURRENT if context_id is not None
                else None),
        }

    def _receiver_radio_link_context_id(
            self, receiver_id: str, view: Optional[dict] = None) -> Optional[str]:
        view = view or self._receiver_metadata_view(receiver_id)
        context_id = view.get("source_context_id")
        if receiver_id in self._receiver_metadata_transition_pending:
            generation = self._receiver_metadata_transition_generation.get(
                receiver_id, 0)
            return f"transition:{generation}:{context_id or 'unknown'}"
        if view.get("metadata_freshness") != "fresh":
            if context_id is None and view.get("metadata_freshness") == "unavailable":
                return None
            return f"{view.get('metadata_freshness', 'unavailable')}:{context_id or 'unknown'}"
        return context_id

    def _receiver_source_bssid(self, receiver_id: str) -> Optional[str]:
        view = self._receiver_metadata_view(receiver_id)
        source = view["monitored_source"]
        if (receiver_id not in self._receiver_metadata_transition_pending and
                view["metadata_freshness"] == "fresh" and
                source["resolution"] in ("known", "unknown")):
            return source["mac"]
        return None

    def _fingerprint_receiver_sources(self) -> dict:
        sources = {}
        for receiver_id, receiver in self._receiver_by_id.items():
            if receiver.get("type") != "esp32_csi":
                continue
            view = self._receiver_metadata_view(receiver_id)
            view["source_context_id"] = (
                self._receiver_radio_link_context_id(receiver_id, view))
            if receiver_id in self._receiver_metadata_transition_pending:
                view["monitored_source"] = {
                    **view["monitored_source"],
                    "resolution": "transition_pending",
                }
            sources[receiver_id] = view
        return sources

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
            receiver_mode = (
                self._effective_receiver_mode(receiver["id"])
                if receiver["type"] == "esp32_csi" else "rssi")
            row = {
                "id": link["id"],
                "receiver": receiver["id"],
                "receiver_name": receiver["name"],
                "receiver_location": receiver["location"],
                "receiver_type": receiver["type"],
                "measurement": link["measurement"],
                "receiver_sensing_mode": receiver_mode,
                "active_measurements": [
                    measurement for measurement in ("rssi", "csi")
                    if self._receiver_measurement_is_configured(
                        receiver["id"], measurement)],
                "configured_enabled": bool(link["enabled"]),
                "enabled": (
                    link["enabled"] and
                    self._receiver_admin_enabled(receiver["id"])),
                "measurement_processing_enabled": (
                    bool(link["enabled"]) and
                    self._receiver_measurement_enabled(
                        receiver["id"], link["measurement"])),
                "receiver_enabled": (
                    self._receiver_admin_enabled(receiver["id"])),
                "receiver_administrative_error": (
                    self._receiver_settings_error),
                "configured_transmitter_count": (
                    len(self._monitoring_allowlist)
                    if (link["measurement"] == "rssi" and
                        receiver["type"] == "linux_wifi") else 0),
                "transmitter_count": (
                    len(self._monitoring_allowlist -
                        self._receiver_disabled_bssids(receiver["id"]))
                    if (link["measurement"] == "rssi" and
                        receiver["type"] == "linux_wifi") else 0),
                "attribution_levels": (
                    ["receiver"] if (
                        link["measurement"] == "csi" or
                        receiver["type"] == "esp32_csi") else
                    ["transmitter"] if self._monitoring_allowlist else []),
                "recalibration_supported": (
                    (receiver["id"] == self._rssi_receiver_id or
                     receiver["type"] == "esp32_csi")
                    if link["measurement"] == "rssi" else
                    callable(getattr(
                        self.csi_backend, "reset_measurement", None))),
            }
            if receiver["type"] == "esp32_csi":
                metadata = self._receiver_metadata_view(receiver["id"])
                source_gate = self._receiver_effective_source_gate(
                    receiver["id"])
                identity = metadata["identity"]
                row["node_id"] = (
                    identity.get("bound_node_id")
                    if identity.get("status") in (
                        "bound", "legacy_configured") else None)
                row["reported_node_id"] = identity.get("reported_node_id")
                row["bound_node_id"] = identity.get("bound_node_id")
                row["identity_status"] = identity.get("status")
                row["identity_reason"] = identity.get("reason")
                row["identity"] = identity
                source = metadata["monitored_source"]
                row["metadata_status"] = metadata["status"]
                row["metadata_freshness"] = metadata["metadata_freshness"]
                row["configured_association"] = metadata[
                    "configured_association"]
                row["connected_ap"] = metadata["connected_ap"]
                row["persisted_source_filter"] = metadata[
                    "persisted_source_filter"]
                row["effective_source_filter"] = metadata[
                    "effective_source_filter"]
                row["configuration_mismatch"] = metadata[
                    "configuration_mismatch"]
                row["radio_channel"] = metadata["channel"]
                row["source_context_id"] = metadata["source_context_id"]
                row["radio_link_context_id"] = (
                    self._receiver_radio_link_context_id(
                        receiver["id"], metadata))
                row["source_transition_pending"] = (
                    receiver["id"] in
                    self._receiver_metadata_transition_pending)
                row["monitored_source"] = dict(source)
                row["emitter_gate_status"] = source_gate["status"]
                row["emitter_gate_suspended"] = source_gate["suspended"]
                row["emitter_gate_reason"] = source_gate["reason"]
                row["emitter_gate_access_point_id"] = (
                    source_gate.get("access_point_id"))
                row["monitored_source_bssid"] = self._receiver_source_bssid(
                    receiver["id"])
            rows.append(row)
        return rows

    def _configured_sensing_routes(
            self, *, receiver_rows=None, measurement_rows=None,
            sensing_links=None) -> List[dict]:
        """Expose canonical status for each configured receiver/measurement path."""
        receiver_rows = (
            self._receiver_statuses_for_snapshot()
            if receiver_rows is None else receiver_rows)
        measurement_rows = (
            self._sensing_measurement_view()
            if measurement_rows is None else measurement_rows)
        sensing_links = (
            self._configured_sensing_links()
            if sensing_links is None else sensing_links)
        receiver_by_id = {row["id"]: row for row in receiver_rows}
        access_points_by_bssid = {
            str(bssid).upper(): ap
            for ap in self.topology_config.get("access_points", ())
            for bssid in ap.get("bssids", ())
        }
        routes = []

        def sample_for(
                receiver_id, measurement, bssid, effective_source_bssid=None):
            matches = []
            for row in measurement_rows:
                if (row.get("receiver_id") != receiver_id or
                        row.get("signal_type") != measurement):
                    continue
                if measurement == "csi":
                    matches.append(row)
                elif bssid is not None:
                    if str(row.get("bssid") or "").upper() == bssid:
                        matches.append(row)
                elif (
                        row.get("bssid") is None or
                        (
                            effective_source_bssid and
                            str(row.get("bssid") or "").upper() ==
                            str(effective_source_bssid).upper()
                        )):
                    matches.append(row)
            return max(
                matches,
                key=lambda row: float(row.get("ts") or 0),
                default=None)

        for link in sensing_links:
            receiver_id = link["receiver"]
            receiver = receiver_by_id.get(receiver_id, {})
            technology = link["measurement"]
            technology_status = (
                receiver.get("measurements", {}).get(technology, {}))
            access_point_routes = (
                [
                    (str(bssid).upper(), access_points_by_bssid.get(
                        str(bssid).upper()))
                    for ap in self.topology_config.get("access_points", ())
                    for bssid in ap.get("bssids", ())
                ]
                if technology == "rssi" else [(None, None)]
            )
            if technology == "rssi" and not access_point_routes:
                access_point_routes = [(None, None)]
            effective_source_bssid = link.get("monitored_source_bssid")
            source_gate = (
                self._receiver_effective_source_gate(receiver_id)
                if receiver.get("type") == "esp32_csi" else {
                    "status": "not_applicable",
                    "access_point_id": None,
                    "suspended": False,
                    "reason": None,
                })
            if (
                    technology == "rssi" and
                    receiver.get("type") == "esp32_csi" and
                    (
                        not effective_source_bssid or
                        str(effective_source_bssid).upper()
                        not in access_points_by_bssid
                    )):
                access_point_routes.append((None, None))
            for bssid, access_point in access_point_routes:
                sample = sample_for(
                    receiver_id, technology, bssid, effective_source_bssid)
                receiver_enabled = self._receiver_admin_enabled(receiver_id)
                measurement_enabled = (
                    technology_status.get("configured_enabled") is True)
                route_configured = link.get("configured_enabled") is True
                bssid_applicable = (
                    bssid is not None and
                    receiver.get("type") == "linux_wifi")
                bssid_settings_blocked = bool(
                    bssid_applicable and self._bssid_settings_error and
                    not self._store_has_validated_configuration(
                        self.bssid_settings_store))
                bssid_enabled = (
                    None if bssid_settings_blocked else
                    not self._is_bssid_disabled(receiver_id, bssid)
                    if bssid_applicable else True)
                emitter_enabled = (
                    self._access_point_admin_enabled(access_point["id"])
                    if access_point else None)
                emitter_gate_applies = (
                    technology == "csi" and
                    receiver.get("type") == "esp32_csi" and
                    source_gate.get("access_point_id") is not None)
                if emitter_gate_applies:
                    emitter_enabled = not source_gate.get("suspended")
                disabled_by = []
                if not measurement_enabled:
                    disabled_by.append("measurement")
                if not route_configured:
                    disabled_by.append("sensing_link")
                if bssid_enabled is False:
                    disabled_by.append("bssid")
                suspended_by = []
                if not receiver_enabled:
                    suspended_by.append("receiver")
                if not self._receiver_admin_enabled(receiver_id) and (
                        self._receiver_settings_error and
                        not self._store_has_validated_configuration(
                            self.receiver_settings_store)):
                    suspended_by.append("receiver_settings_error")
                if emitter_enabled is False:
                    suspended_by.append("emitter")
                    if (self._access_point_settings_error and
                            not self._store_has_validated_configuration(
                                self.access_point_settings_store)):
                        suspended_by.append("access_point_settings_error")
                    if self._access_point_inventory_error:
                        suspended_by.append("access_point_runtime_error")
                if bssid_settings_blocked:
                    suspended_by.append("bssid_settings_error")
                effective_enabled = bool(
                    receiver_enabled and measurement_enabled and
                    route_configured and
                    link.get("measurement_processing_enabled") is True and
                    bssid_enabled is True and
                    emitter_enabled is not False and
                    not (emitter_gate_applies and source_gate.get("suspended")))
                freshness = (
                    sample.get("freshness")
                    if sample is not None else "no_sample")
                if disabled_by:
                    status = "disabled"
                elif suspended_by or not effective_enabled:
                    status = "suspended"
                elif sample is None:
                    status = "no_sample"
                elif sample.get("connected") is False:
                    status = "unavailable"
                elif freshness == "stale":
                    status = "stale"
                elif freshness == "cached":
                    status = "cached"
                elif sample.get("fresh") is True or freshness == "fresh":
                    status = "fresh"
                else:
                    status = "unavailable"
                calibrated = bool(
                    sample and sample.get("calibrated") is True and
                    effective_enabled)
                tech_eligible = (
                    technology_status.get("eligible_for_detection") is True)
                eligible = bool(effective_enabled and tech_eligible)
                feeding_detection = bool(
                    eligible and status == "fresh" and calibrated and
                    technology_status.get("contributing") is True)
                if calibrated:
                    calibration_status = "ready"
                elif sample is None:
                    calibration_status = "not_observed"
                elif technology_status.get("calibration_status") == "calibrating":
                    calibration_status = "calibrating"
                else:
                    calibration_status = "not_ready"
                effective_source_matches = bool(
                    bssid is not None and effective_source_bssid and
                    str(effective_source_bssid).upper() == bssid and
                    link.get("metadata_freshness") == "fresh" and
                    not link.get("source_transition_pending"))
                source_scope = (
                    "receiver" if technology == "csi" or bssid is None else
                    "effective_monitored_source"
                    if (receiver.get("type") == "esp32_csi" and
                        effective_source_matches) else
                    "receiver" if receiver.get("type") == "esp32_csi" else
                    "bssid")
                attribution_level = (
                    "receiver" if source_scope == "receiver" else
                    "effective_monitored_source"
                    if source_scope == "effective_monitored_source"
                    else "transmitter")
                routes.append({
                    "link_id": link["id"],
                    "receiver_id": receiver_id,
                    "receiver_name": receiver.get(
                        "name", link.get("receiver_name", receiver_id)),
                    "receiver_location": receiver.get(
                        "location", link.get("receiver_location", "")),
                    "receiver_type": receiver.get(
                        "type", link.get("receiver_type")),
                    "measurement": technology,
                    "bssid": bssid,
                    "access_point_id": access_point.get("id")
                    if access_point else None,
                    "access_point_name": access_point.get("name")
                    if access_point else None,
                    "access_point_location": access_point.get("location")
                    if access_point else None,
                    "configured_enabled": route_configured,
                    "receiver_enabled": receiver_enabled,
                    "measurement_enabled": measurement_enabled,
                    "sensing_link_enabled": route_configured,
                    "emitter_enabled": emitter_enabled,
                    "bssid_enabled": bssid_enabled,
                    "effective_enabled": effective_enabled,
                    "enabled": effective_enabled,
                    "disabled_by": disabled_by,
                    "suspended_by": suspended_by,
                    "emitter_gate_status": (
                        source_gate.get("status")
                        if technology == "csi" else None),
                    "emitter_gate_reason": (
                        source_gate.get("reason")
                        if technology == "csi" else None),
                    "status": status,
                    "freshness": (
                        freshness if sample is not None else "unavailable"),
                    "fresh": status == "fresh",
                    "sample_age": (
                        sample.get("sample_age") if sample else None),
                    "sample_ts": sample.get("ts") if sample else None,
                    "value": sample.get("value") if sample else None,
                    "unit": sample.get("unit") if sample else None,
                    "band": sample.get("band") if sample else None,
                    "frequency_mhz": (
                        sample.get("frequency_mhz") if sample else None),
                    "calibrated": calibrated,
                    "calibration_status": calibration_status,
                    "eligible_for_detection": eligible,
                    "contributing": feeding_detection,
                    "not_contributing_reason": (
                        technology_status.get("not_contributing_reason")
                        if not feeding_detection else None),
                    "communication_status": technology_status.get(
                        "communication_status", "unknown"),
                    "transport": technology_status.get(
                        "communication_transport", "unknown"),
                    "source_scope": source_scope,
                    "attribution_level": attribution_level,
                    "effective_source_bssid": effective_source_bssid,
                    "source_context_id": (
                        sample.get("source_context_id") if sample else
                        link.get("source_context_id")),
                    "radio_link_context_id": link.get(
                        "radio_link_context_id"),
                    "metadata_status": link.get("metadata_status"),
                    "metadata_freshness": link.get("metadata_freshness"),
                    "source_transition_pending": bool(
                        link.get("source_transition_pending")),
                })
        return routes

    def _configured_calibration_paths(self) -> List[dict]:
        """Expose calibration identity/state for real configured paths only."""
        configured_routes = {
            (link["receiver"], link["measurement"])
            for link in self._links_by_id.values()
        }
        valid_bssids = set(self._access_point_by_bssid)
        paths = {}
        no_filter = object()

        def matching_path_key(
                receiver_id, bssid, measurement, *, algorithm=None,
                context_id=no_filter, schema_version=no_filter,
                frame_layout=None):
            candidates = []
            for candidate_key, candidate_state in paths.items():
                if candidate_key[:3] != (receiver_id, bssid, measurement):
                    continue
                if (algorithm is not None and
                        candidate_state.get("algorithm") != algorithm):
                    continue
                if (context_id is not no_filter and
                        candidate_state.get("context_id") != context_id):
                    continue
                if (schema_version is not no_filter and
                        candidate_state.get(
                            "radio_context_schema_version") != schema_version):
                    continue
                if (frame_layout is not None and
                        candidate_state.get("frame_layout") != frame_layout):
                    continue
                candidates.append(candidate_key)
            if candidates:
                return sorted(candidates, key=repr)[0]
            return receiver_id, bssid, measurement

        for key, record in self._persisted_calibrations.items():
            receiver_id, bssid, measurement = key[:3]
            receiver = self._receiver_by_id.get(receiver_id, {})
            is_esp = receiver.get("type") == "esp32_csi"
            metadata_managed = bool(is_esp and management_address(receiver))
            metadata_state = (
                self._receiver_metadata_state(receiver_id)
                if metadata_managed else {})
            metadata_view = (
                self._receiver_metadata_view(receiver_id)
                if metadata_managed else {})
            has_runtime_metadata = bool(metadata_state.get("metadata"))
            metadata_available = bool(
                has_runtime_metadata and
                metadata_state.get("status") == "fresh" and
                receiver_id not in
                self._receiver_metadata_transition_pending)
            current_source_bssid = (
                self._receiver_source_bssid(receiver_id)
                if metadata_available else None)
            if not metadata_managed:
                source_context_matches = True
            elif not has_runtime_metadata:
                source_context_matches = (
                    bssid is None and
                    record.get("context_id") is None)
            elif not metadata_available:
                source_context_matches = False
            else:
                source_context_matches = (
                    record.get("context_id") ==
                    self._receiver_radio_link_context_id(
                        receiver_id, metadata_view) and
                    bssid == current_source_bssid)
            esp_path = (
                is_esp and measurement in ("csi", "rssi") and
                (receiver_id, measurement) in configured_routes and
                source_context_matches)
            valid_path = (
                esp_path or
                measurement == "rssi" and bssid in valid_bssids and
                receiver.get("type") == "linux_wifi" and
                (receiver_id, "rssi") in configured_routes)
            if valid_path:
                status = self._calibration_restore_status.get(key, {})
                if is_esp and measurement == "csi":
                    node_id = self._receiver_runtime_node_id(receiver_id)
                    backend_status_fn = getattr(
                        self.csi_backend, "calibration_restore_status", None)
                    backend_status = (
                        backend_status_fn(node_id)
                        if node_id is not None and
                        callable(backend_status_fn) else {})
                    backend_state = backend_status.get("status")
                    if backend_state not in (None, "not_loaded"):
                        if backend_state == "rejected":
                            self._set_calibration_restore_status(
                                key, backend_state,
                                backend_status.get("reason"))
                        elif status.get("status") in (
                                None, "pending", "waiting_for_context"):
                            self._calibration_restore_status[key] = {
                                "status": backend_state,
                                "reason": backend_status.get("reason"),
                            }
                        status = self._calibration_restore_status.get(
                            key, backend_status)
                paths[key] = {
                    "stored": True,
                    "algorithm": record.get("algorithm"),
                    "algorithm_version": record.get("algorithm_version"),
                    "retained_in_storage": True,
                    "compatible_with_selected_algorithm": (
                        measurement != "csi" or
                        record.get("algorithm") == receiver.get(
                            "csi_algorithm", "ravenscope")),
                    "context_id": record.get("context_id"),
                    "radio_context_schema_version": record.get(
                        "radio_context_schema_version"),
                    "frame_layout": (
                        (record.get("calibration_context") or {}).get(
                            "frame_layout")
                        if isinstance(record.get("calibration_context"), dict)
                        else None),
                    "persistence_status": status.get("status", "stored"),
                    "persistence_reason": status.get("reason"),
                }

        if self._rssi_receiver_id:
            receiver_id = self._rssi_receiver_id
            if (receiver_id, "rssi") in configured_routes:
                for bssid in self._rssi_calibrated:
                    if bssid in valid_bssids:
                        paths_key = matching_path_key(
                            receiver_id, bssid, "rssi",
                            algorithm="rssi", context_id=None)
                        paths[paths_key] = {
                            **paths.get(paths_key, {}),
                            "calibrated": True,
                        }

        for receiver_id in self._receiver_rssi_calibrated:
            if receiver_id in self._receiver_sensing_modes:
                source_bssid = self._receiver_source_bssid(receiver_id)
                metadata = self._receiver_metadata_view(receiver_id)
                context_id = (
                    self._receiver_radio_link_context_id(receiver_id, metadata)
                    if metadata.get("metadata_freshness") == "fresh"
                    else None)
                paths_key = matching_path_key(
                    receiver_id, source_bssid, "rssi",
                    algorithm="rssi", context_id=context_id)
                paths[paths_key] = {
                    **paths.get(paths_key, {}),
                    "calibrated": True,
                }

        export_records = getattr(
            self.csi_backend, "export_calibration_records", None)
        export_calibrations = getattr(
            self.csi_backend, "export_calibrations", None)
        if callable(export_calibrations) and not callable(export_records):
            for node_id, _noise_floor in export_calibrations().items():
                receiver_id = self._csi_receiver_by_node.get(node_id)
                key = (
                    receiver_id,
                    self._receiver_source_bssid(receiver_id)
                    if receiver_id else None,
                    "csi")
                if (receiver_id and
                        (receiver_id, "csi") in configured_routes):
                    record = {
                        "receiver_id": receiver_id,
                        "bssid": key[1],
                        "measurement": "csi",
                        "algorithm": self._receiver_by_id.get(
                            receiver_id, {}).get(
                                "csi_algorithm", "ravenscope"),
                    }
                    record["algorithm_version"] = (
                        CALIBRATION_ALGORITHM_VERSIONS.get(
                            record["algorithm"], 1))
                    record["context_id"] = (
                        self._receiver_radio_link_context_id(
                            receiver_id,
                            self._receiver_metadata_view(receiver_id)))
                    path_key = (
                        SensingSettingsStore._calibration_key(record))
                    paths[path_key] = {
                        **paths.get(path_key, {}),
                        "calibrated": True,
                    }

        if callable(export_records):
            for node_id, record in export_records().items():
                receiver_id = self._csi_receiver_by_node.get(node_id)
                key = (
                    receiver_id,
                    self._receiver_source_bssid(receiver_id)
                    if receiver_id else None,
                    "csi")
                if (receiver_id and
                        (receiver_id, "csi") in configured_routes):
                    metadata_view = self._receiver_metadata_view(receiver_id)
                    context_id = self._receiver_radio_link_context_id(
                        receiver_id, metadata_view)
                    calibration_context = dict(
                        record.get("calibration_context") or {})
                    calibration_context.setdefault(
                        "radio_channel", metadata_view.get("channel"))
                    calibration_context.setdefault(
                        "stable_receiver_id", receiver_id)
                    calibration_context.setdefault(
                        "runtime_node_id", node_id)
                    calibration_context.setdefault(
                        "effective_filter_mac", key[1])
                    live_record = {
                        **record,
                        "receiver_id": receiver_id,
                        "bssid": key[1],
                        "measurement": "csi",
                        "context_id": context_id,
                        "radio_context_schema_version": (
                            RADIO_CONTEXT_SCHEMA_CURRENT),
                        "calibration_context": calibration_context,
                    }
                    normalized, error = (
                        SensingSettingsStore._normalize_calibration_record(
                            live_record))
                    path_key = (
                        SensingSettingsStore._calibration_key(normalized)
                        if error is None else
                        matching_path_key(
                            receiver_id, key[1], "csi",
                            algorithm=record.get("algorithm"),
                            context_id=context_id))
                    status = getattr(
                        self.csi_backend, "calibration_restore_status", None)
                    backend_status = (
                        status(node_id) if callable(status) else {})
                    paths[path_key] = {
                        **paths.get(path_key, {}),
                        "calibrated": True,
                        "algorithm": record.get("algorithm"),
                        "algorithm_version": record.get("algorithm_version"),
                        "persistence_status": (
                            self._calibration_restore_status.get(
                                path_key, {}).get("status") or
                            backend_status.get("status") or
                            ("stored" if path_key in self._persisted_calibrations
                             else "not_stored")),
                        "persistence_reason": (
                            self._calibration_restore_status.get(
                                path_key, {}).get("reason") or
                            backend_status.get("reason")),
                    }

        for key, status in self._calibration_restore_status.items():
            receiver_id, _bssid, measurement = key[:3]
            if status.get("status") == "waiting_for_context":
                continue
            if (receiver_id, measurement) in configured_routes:
                paths[key] = {
                    **paths.get(key, {}),
                    "stored": key in self._persisted_calibrations,
                    "persistence_status": status.get("status"),
                    "persistence_reason": status.get("reason"),
                }

        return [
            {
                "receiver_id": receiver_id,
                "bssid": bssid,
                "measurement": measurement,
                "attribution_level": (
                    "effective_monitored_source"
                    if bssid is not None and receiver_id in
                    self._receiver_sensing_modes else
                    "receiver" if bssid is None else "transmitter"),
                "stored": bool(state.get("stored")),
                "loaded": key in self._calibration_loaded_paths,
                "calibrated": bool(
                    state.get("calibrated") or
                    (state.get("stored") and
                     state.get("persistence_status") not in (
                         "rejected", "write_failed"))),
                "algorithm": state.get("algorithm"),
                "algorithm_version": state.get("algorithm_version"),
                "context_id": state.get("context_id"),
                "radio_context_schema_version": state.get(
                    "radio_context_schema_version"),
                "frame_layout": state.get("frame_layout"),
                "persistence_status": state.get("persistence_status"),
                "persistence_reason": state.get("persistence_reason"),
            }
            for key, state in sorted(
                paths.items(),
                key=lambda item: (
                    item[0][0], item[0][1] or "", item[0][2],
                    (item[0][3] or 0) if len(item[0]) > 3 else 0,
                    (item[0][4] or "") if len(item[0]) > 4 else "",
                    item[0][5] if len(item[0]) > 5 else "",
                    item[0][6] if len(item[0]) > 6 else 0,
                    repr(item[0][7]) if len(item[0]) > 7 else "",
                    repr(item[0][8]) if len(item[0]) > 8 else ""))
            for receiver_id, bssid, measurement in (key[:3],)
        ]

    def _receiver_mode_has(self, receiver_id: str, measurement: str) -> bool:
        return self._receiver_measurement_is_configured(
            receiver_id, measurement)

    def _receiver_rssi_enabled(self, receiver_id: str) -> bool:
        return self._receiver_measurement_enabled(receiver_id, "rssi")

    def _receiver_csi_enabled(self, receiver_id: str) -> bool:
        return (
            receiver_id in self._configured_csi_receiver_ids and
            self._receiver_measurement_enabled(receiver_id, "csi"))

    def _ensure_receiver_rssi_processor(self, receiver_id: str) -> LinkProcessor:
        processor = self._receiver_rssi_processors.get(receiver_id)
        if processor is None:
            processor = LinkProcessor(
                f"{receiver_id}|receiver-level",
                sample_interval=self.interval)
            self._receiver_rssi_processors[receiver_id] = processor
        return processor

    def _configured_access_points(self) -> List[dict]:
        return [
            {
                "id": ap["id"], "name": ap["name"],
                "location": ap["location"], "bssids": list(ap["bssids"]),
                "bssid_metadata": dict(ap.get("bssid_metadata", {})),
                "administrative_enabled": (
                    self._access_point_admin_enabled(ap["id"])),
                "administrative_error": (
                    self._access_point_settings_error or
                    self._access_point_inventory_error),
            }
            for ap in self.topology_config.get("access_points", ())
        ]

    def _configured_receivers(self) -> List[dict]:
        result = []
        for receiver in self.topology_config.get("receivers", ()):
            receiver_id = receiver["id"]
            config = self._receiver_measurement_config.get(
                receiver_id, {})
            supported = {
                "rssi": receiver["type"] in ("linux_wifi", "esp32_csi"),
                "csi": receiver["type"] == "esp32_csi",
            }
            row = {
                "id": receiver_id, "name": receiver["name"],
                "type": receiver["type"], "location": receiver["location"],
                "enabled": self._receiver_admin_enabled(receiver_id),
                "administrative_enabled": (
                    self._receiver_admin_enabled(receiver_id)),
                "administrative_error": self._receiver_settings_error,
                "sensing_mode": (
                    self._effective_receiver_mode(receiver_id)
                    if receiver["type"] == "esp32_csi" else "rssi"),
                "sensing_mode_options": (
                    ["csi", "rssi"]
                    if receiver["type"] == "esp32_csi" else ["rssi"]),
                "measurement_configuration_status": (
                    "migration_pending"
                    if receiver_id in
                    self._receiver_measurement_migration_pending else
                    "migration_error"
                    if self._receiver_measurement_migration_error else
                    "ready"),
                "measurements": {
                    measurement: {
                        "supported": supported[measurement],
                        "configured_enabled": (
                            config.get(f"{measurement}_enabled") is True),
                        "route_available": False,
                        "runtime_available": False,
                        "freshness": "unavailable",
                        "calibration_status": (
                            "not_configured"
                            if not config.get(f"{measurement}_enabled")
                            else "unavailable"),
                        "calibration_progress": None,
                        "blocker_reason": (
                            self._receiver_measurement_migration_pending.get(
                                receiver_id)
                            if receiver_id in
                            self._receiver_measurement_migration_pending
                            else self._receiver_measurement_migration_error
                            if self._receiver_measurement_migration_error
                            else None),
                        "eligible_for_detection": False,
                        "contributing": False,
                        "not_contributing_reason": (
                            "measurement_disabled"
                            if not config.get(f"{measurement}_enabled")
                            else None),
                    }
                    for measurement in ("rssi", "csi")
                },
                **({"interface": receiver["interface"]}
                   if receiver["type"] == "linux_wifi" else {}),
            }
            if receiver["type"] == "esp32_csi":
                metadata = self._receiver_metadata_view(receiver["id"])
                identity = metadata["identity"]
                row.update({
                        "node_id": (
                            identity.get("bound_node_id")
                            if identity.get("status") in (
                                "bound", "legacy_configured") else None),
                        "bound_node_id": identity.get("bound_node_id"),
                        "reported_node_id": identity.get("reported_node_id"),
                        "identity_status": identity.get("status"),
                        "identity_reason": identity.get("reason"),
                        "identity": identity,
                        "metadata": metadata,
                        "csi_algorithm": receiver.get(
                            "csi_algorithm", "ravenscope"),
                       "csi_algorithm_options": [
                           "ravenscope", "ruview_reference"],
                       "ruview_top_k": receiver.get("ruview_top_k", 8),
                       "ruview_presence_threshold": receiver.get(
                           "ruview_presence_threshold", 0.0),
                       "ruview_max_subcarriers": receiver.get(
                           "ruview_max_subcarriers", 128),
                    })
            result.append(row)
        return result

    def _receiver_measurement_statuses(
            self, *, configured_mode=None, active_sensors=None,
            technology_ready=None, measurement_rows=None,
            detection_update_advanced=True) -> List[dict]:
        """Expose configuration, runtime, eligibility, and contribution apart."""
        configured_mode = configured_mode or self._configured_mode_for_display()
        active_sensors = set(active_sensors or ())
        technology_ready = technology_ready or {}
        measurement_rows = (
            self._sensing_measurement_view()
            if measurement_rows is None else measurement_rows)
        mode_eligible = {
            "rssi": configured_mode in ("rssi", "hybrid", "fallback"),
            "csi": configured_mode in ("csi", "hybrid", "fallback"),
        }
        routes_by_receiver = {}
        for link in self._links_by_id.values():
            if link.get("enabled"):
                routes_by_receiver.setdefault(link["receiver"], set()).add(
                    link["measurement"])
        result = self._configured_receivers()
        for receiver_row in result:
            receiver_id = receiver_row["id"]
            receiver = self._receiver_by_id[receiver_id]
            receiver_enabled = receiver_row["enabled"]
            pending_reason = self._receiver_measurement_migration_pending.get(
                receiver_id)
            source_gate = (
                self._receiver_effective_source_gate(receiver_id)
                if receiver.get("type") == "esp32_csi" else None)
            for measurement in ("rssi", "csi"):
                status = receiver_row["measurements"][measurement]
                supported = status["supported"]
                configured = status["configured_enabled"]
                rows = [
                    row for row in measurement_rows
                    if row.get("receiver_id") == receiver_id and
                    row.get("signal_type") == measurement
                ]
                connected_rows = [
                    row for row in rows if row.get("connected")]
                fresh_rows = [
                    row for row in connected_rows
                    if row.get("fresh") and row.get("freshness") not in (
                        "stale", "cached", "unavailable")]
                fresh_calibrated_rows = [
                    row for row in connected_rows
                    if row.get("fresh") and row.get("calibrated") and
                    row.get("freshness") not in (
                        "stale", "cached", "unavailable")]
                calibrated_rows = [
                    row for row in connected_rows if row.get("calibrated")]
                calibration_ready_rows = [
                    row for row in rows
                    if row.get("calibration_ready", row.get("calibrated"))]
                stale_rows = [
                    row for row in rows
                    if row.get("freshness") == "stale" or
                    (
                        measurement == "rssi" and
                        row.get("sample_age") is not None and
                        float(row.get("sample_age") or 0) >
                        _RSSI_STALE_AFTER_SECONDS
                    )
                ]
                cached_rows = [
                    row for row in rows
                    if row.get("freshness") == "cached"]
                route_available = (
                    measurement in routes_by_receiver.get(receiver_id, set()))
                emitter_suspended = bool(
                    measurement == "csi" and source_gate and
                    source_gate.get("suspended"))
                runtime_available = bool(
                    supported and configured and receiver_enabled and
                    route_available and connected_rows and
                    not emitter_suspended)
                status.update({
                    "route_available": route_available,
                    "runtime_available": runtime_available,
                    "administratively_suspended": emitter_suspended,
                    "emitter_gate_status": (
                        source_gate.get("status") if source_gate else None),
                    "emitter_gate_reason": (
                        source_gate.get("reason") if source_gate else None),
                    "fresh": bool(fresh_rows),
                    "freshness": (
                        "fresh" if fresh_rows else
                        "stale" if stale_rows else
                        "cached" if cached_rows else
                        "suspended" if emitter_suspended and rows else
                        "unavailable" if rows else "unavailable"),
                    "communication_status": (
                        "communicating"
                        if any(
                            row.get("connected") and
                            (
                                row.get("freshness") in (
                                    "fresh", "cached", "suspended") or
                                row.get("transport_connected") is True or
                                (
                                    row.get("fresh") and
                                    row.get("freshness") not in (
                                        "stale", "unavailable")
                                )
                            )
                            for row in rows)
                        else "no_recent_communication" if rows else "unknown"),
                    "communication_transport": (
                        "linux_wifi_capture"
                        if receiver.get("type") == "linux_wifi" and
                        measurement == "rssi" else
                        "esp32_udp"
                        if receiver.get("type") == "esp32_csi" else
                        "not_applicable"),
                    "calibration_status": (
                        "unsupported" if not supported else
                        "migration_pending" if pending_reason else
                        "not_configured" if not configured else
                        "receiver_disabled" if not receiver_enabled else
                        "ready" if calibration_ready_rows else
                        "calibrating" if connected_rows else
                        "stale" if rows else "unavailable"),
                    "calibration_ready": bool(calibration_ready_rows),
                    "calibration_progress": (
                        {
                            key: newest.get(key)
                            for key in (
                                "calibration_samples",
                                "calibration_required_samples",
                                "calibration_samples_remaining",
                                "calibration_observation_remaining",
                                "calibration_waiting_for",
                                "calibration_progress_status",
                            )
                            if key in newest
                        } | {
                            "remaining_seconds": newest.get(
                                "calibration_remaining", 0.0),
                        }
                        if (newest := max(
                            rows, key=lambda row: float(row.get("ts") or 0),
                            default=None)) is not None else None),
                })
                eligible = bool(
                    supported and configured and receiver_enabled and
                    route_available and mode_eligible[measurement] and
                    not emitter_suspended)
                contributing = bool(
                    eligible and measurement in active_sensors and
                    technology_ready.get(measurement) and
                    detection_update_advanced and fresh_calibrated_rows)
                status["eligible_for_detection"] = eligible
                status["contributing"] = contributing
                reason = None
                if not supported:
                    reason = "measurement_unsupported"
                elif pending_reason:
                    reason = pending_reason
                elif not receiver_enabled:
                    reason = "receiver_disabled"
                elif not configured:
                    reason = "measurement_disabled"
                elif not route_available:
                    reason = "measurement_route_unavailable"
                elif emitter_suspended:
                    reason = source_gate.get("reason") or "emitter_disabled"
                elif not mode_eligible[measurement]:
                    reason = "global_mode_excludes_measurement"
                elif not contributing:
                    if (configured_mode == "fallback" and active_sensors and
                            measurement not in active_sensors):
                        reason = "fallback_selected_other_technology"
                    elif not technology_ready.get(measurement):
                        reason = "technology_not_ready"
                    elif not connected_rows:
                        reason = "measurement_unavailable"
                    elif not fresh_rows:
                        reason = "measurement_stale"
                    elif not fresh_calibrated_rows:
                        reason = "calibration_not_ready"
                    elif not detection_update_advanced:
                        reason = "detection_update_not_advanced"
                    else:
                        reason = "technology_not_active_in_current_decision"
                status["not_contributing_reason"] = (
                    None if contributing else reason)
                status["blocker_reason"] = (
                    pending_reason or (
                        reason if configured and not contributing else None))
        return result

    def _receiver_statuses_for_snapshot(self) -> List[dict]:
        snapshot = self.snapshot
        configured_mode = snapshot.configured_sensing_mode
        active_sensors = set()
        if snapshot.mode_status == "ready":
            if configured_mode == "fallback":
                if snapshot.active_technology in ("rssi", "csi"):
                    active_sensors.add(snapshot.active_technology)
            elif configured_mode == "hybrid":
                active_sensors.update(("rssi", "csi"))
            elif configured_mode in ("rssi", "csi"):
                active_sensors.add(configured_mode)
        technology_ready = {
            technology: bool(
                snapshot.sensor_health.get(technology, {}).get(
                    "connected") and
                snapshot.sensor_health.get(technology, {}).get("calibrated"))
            for technology in ("rssi", "csi")
        }
        return self._receiver_measurement_statuses(
            configured_mode=configured_mode,
            active_sensors=active_sensors,
            technology_ready=technology_ready,
            detection_update_advanced=(
                self._last_detection_update_advanced))

    def _current_sensing_mode(self) -> str:
        """Derive auto mode from enabled, non-overridden technologies."""
        if not self.topology_config:
            return "rssi"
        has_rssi = any(
            self._receiver_measurement_enabled(receiver_id, "rssi")
            for receiver_id in self._receiver_by_id)
        has_csi = any(
            self._receiver_measurement_enabled(receiver_id, "csi")
            for receiver_id in self._receiver_by_id)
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

    def _set_calibration_restore_status(
            self, key, status: str, reason: Optional[str] = None) -> None:
        previous = self._calibration_restore_status.get(key)
        self._calibration_restore_status[key] = {
            "status": status, "reason": reason,
        }
        if status == "rejected":
            getattr(self, "_calibration_loaded_paths", set()).discard(key)
        incompatible_reasons = {
            "calibration_algorithm_mismatch",
            "calibration_algorithm_version_unsupported",
            "ruview_configuration_mismatch",
            "radio_context_schema_version_unsupported",
            "radio_context_mismatch",
            "radio_channel_mismatch",
            "radio_source_mismatch",
            "calibration_frame_layout_mismatch",
        }
        receiver_id, _bssid, measurement = key[:3]
        record = self._persisted_calibrations.get(key, {})
        status_changed = (
            previous is None or previous.get("status") != status or
            previous.get("reason") != reason)
        if status_changed and measurement == "csi":
            event = (
                "calibration_restore_pending"
                if status in (
                    "waiting_for_context", "waiting_for_metadata",
                    "waiting_for_frame_layout", "pending") else
                "calibration_incompatible_retained"
                if status == "rejected" and reason in incompatible_reasons else
                "calibration_restore_rejected"
                if status == "rejected" else None)
            if event:
                self._record_calibration_lifecycle_event(
                    event, receiver_id=receiver_id, key=key,
                    reason=reason)
        if status != "rejected" or reason in incompatible_reasons:
            return
        _receiver_id, bssid, measurement = key[:3]
        error = {
            "receiver_id": receiver_id,
            "bssid": bssid,
            "measurement": measurement,
            "reason": reason or "calibration_rejected",
        }
        if error not in self._calibration_errors:
            self._calibration_errors.append(error)

    def _record_calibration_lifecycle_event(
            self, event, *, receiver_id=None, key=None, data=None,
            reason=None) -> None:
        """Persist one structured, low-volume CSI calibration transition."""
        store = getattr(self, "store", None)
        if store is None:
            return
        data = dict(data or {})
        if key is not None:
            receiver_id = receiver_id or key[0]
        record = (
            getattr(self, "_persisted_calibrations", {}).get(key, {})
            if key is not None else {})
        node_id = data.get("node_id")
        if node_id is None and receiver_id:
            node_id = self._receiver_runtime_node_id(receiver_id)
        context = record.get("calibration_context")
        context = context if isinstance(context, dict) else {}
        metadata_view = {}
        if receiver_id and callable(getattr(
                self, "_receiver_metadata_view", None)):
            try:
                metadata_view = self._receiver_metadata_view(receiver_id)
            except (KeyError, TypeError, ValueError):
                metadata_view = {}
        source_mac = (
            data.get("source_mac") or
            context.get("effective_filter_mac") or
            (key[1] if key is not None else None) or
            (self._receiver_source_bssid(receiver_id)
             if receiver_id else None))
        channel = data.get("channel")
        if channel is None:
            channel = context.get("radio_channel")
        if channel is None:
            channel = metadata_view.get("channel")
        context_id = data.get("context_id") or record.get("context_id")
        if context_id is None and receiver_id:
            context_id = self._receiver_radio_link_context_id(
                receiver_id, metadata_view)
        schema_version = data.get("radio_context_schema_version")
        if schema_version is None:
            schema_version = record.get("radio_context_schema_version")
        if schema_version is None and context_id is not None:
            schema_version = RADIO_CONTEXT_SCHEMA_CURRENT
        frame_layout = data.get("frame_layout") or context.get("frame_layout")
        identity = {}
        if receiver_id and callable(getattr(
                self, "_receiver_identity_view", None)):
            try:
                identity = self._receiver_identity_view(receiver_id) or {}
            except (KeyError, TypeError, ValueError):
                identity = {}
        timestamp = data.get("timestamp", time.time())
        payload = {
            "event": event,
            "timestamp": timestamp,
            "receiver_identity": {
                "receiver_id": receiver_id,
                "runtime_node_id": node_id,
                "status": identity.get("status"),
                "bound_node_id": identity.get("bound_node_id"),
            },
            "measurement_technology": (
                data.get("measurement_technology") or "csi"),
            "algorithm": data.get("algorithm") or record.get("algorithm"),
            "radio_context": {
                "context_id": context_id,
                "schema_version": schema_version,
                "source_mac": source_mac,
                "channel": channel,
                "frame_layout": frame_layout,
            },
            "reason": data.get("reason", reason),
        }
        for name in (
                "algorithm", "calibration_count", "sample_count",
                "required_samples", "noise_floor", "mean", "sigma"):
            value = data.get(name)
            if value is not None:
                payload[name] = value
        try:
            detail = json.dumps(
                payload, sort_keys=True, separators=(",", ":"),
                allow_nan=False)
        except (TypeError, ValueError):
            return
        store.log_event(float(timestamp), event, detail)

    def _record_csi_backend_lifecycle_events(self) -> None:
        drain = getattr(
            self.csi_backend, "drain_calibration_lifecycle_events", None)
        if not callable(drain):
            return
        for event in drain() or ():
            if not isinstance(event, dict):
                continue
            receiver_id = event.get("receiver_id")
            if receiver_id is None:
                receiver_id = self._csi_receiver_by_node.get(
                    event.get("node_id"))
            self._record_calibration_lifecycle_event(
                event.get("event", "calibration_lifecycle"),
                receiver_id=receiver_id,
                data=event)

    def _restore_persisted_calibrations(
            self, receiver_ids=None, observation=None) -> None:
        """Restore only still-authorized sensing paths; never infer routes."""
        allowed_receivers = (
            set(receiver_ids) if receiver_ids is not None else None)
        live_frame_layouts = {}
        for measurement in getattr(observation, "measurements", ()) or ():
            if not isinstance(measurement, dict):
                continue
            receiver_id = self._csi_receiver_by_node.get(
                measurement.get("node_id"))
            if receiver_id:
                live_frame_layouts[receiver_id] = {
                    "antennas": measurement.get("antennas"),
                    "subcarriers": measurement.get("subcarriers"),
                    "frequency_mhz": measurement.get("frequency_mhz"),
                    "ppdu_type": measurement.get("ppdu_type"),
                }
        for key, row in self._persisted_calibrations.items():
            receiver_id, bssid, measurement = key[:3]
            if (allowed_receivers is not None and
                    receiver_id not in allowed_receivers):
                continue
            receiver = self._receiver_by_id.get(receiver_id)
            if measurement == "rssi":
                expected_version = CALIBRATION_ALGORITHM_VERSIONS["rssi"]
                if (row.get("algorithm") != "rssi" or
                        row.get("algorithm_version") != expected_version):
                    self._set_calibration_restore_status(
                        key, "rejected",
                        "calibration_algorithm_version_unsupported")
                    continue
            elif measurement == "csi":
                expected_algorithm = receiver.get(
                    "csi_algorithm", "ravenscope") if receiver else None
                expected_version = CALIBRATION_ALGORITHM_VERSIONS.get(
                    expected_algorithm)
                if row.get("algorithm") != expected_algorithm:
                    self._set_calibration_restore_status(
                        key, "rejected", "calibration_algorithm_mismatch")
                    continue
                if row.get("algorithm_version") != expected_version:
                    self._set_calibration_restore_status(
                        key, "rejected",
                        "calibration_algorithm_version_unsupported")
                    continue
                if expected_algorithm == "ruview_reference":
                    state = row.get("processor_state") or {}
                    expected_configuration = {
                        "top_k": receiver.get("ruview_top_k", 8),
                        "max_subcarriers": receiver.get(
                            "ruview_max_subcarriers", 128),
                        "fixed_presence_threshold": receiver.get(
                            "ruview_presence_threshold", 0.0),
                        "calibration_frames": 1200,
                        "sigma_multiplier": 3.0,
                    }
                    if state.get("configuration") != expected_configuration:
                        self._set_calibration_restore_status(
                            key, "rejected", "ruview_configuration_mismatch")
                        continue
                context_schema = row.get("radio_context_schema_version")
                if context_schema not in (
                        None, RADIO_CONTEXT_SCHEMA_LEGACY,
                        RADIO_CONTEXT_SCHEMA_CURRENT):
                    self._set_calibration_restore_status(
                        key, "rejected",
                        "radio_context_schema_version_unsupported")
                    continue
            metadata_managed = bool(
                receiver and receiver.get("type") == "esp32_csi" and
                management_address(receiver))
            if measurement == "csi" and getattr(
                    self, "_dynamic_csi_identity", False):
                identity = self._receiver_identity_view(receiver_id)
                if identity.get("status") in (
                        "conflict", "reconciliation_required",
                        "expected_id_mismatch", "packet_mismatch"):
                    self._set_calibration_restore_status(
                        key, "rejected",
                        "calibration_identity_ambiguous")
                    continue
            metadata_state = (
                self._receiver_metadata_state(receiver_id)
                if metadata_managed else {})
            metadata_view = (
                self._receiver_metadata_view(receiver_id)
                if metadata_managed else {})
            has_runtime_metadata = bool(metadata_state.get("metadata"))
            metadata_available = bool(
                metadata_managed and has_runtime_metadata and
                metadata_state.get("status") == "fresh" and
                receiver_id not in
                self._receiver_metadata_transition_pending)
            source_bssid = (
                self._receiver_source_bssid(receiver_id)
                if metadata_available else None)
            if (metadata_managed and has_runtime_metadata and
                    not metadata_available):
                self._set_calibration_restore_status(
                    key, "waiting_for_context", "receiver_metadata_not_fresh")
                continue
            if metadata_managed and not has_runtime_metadata and (
                    bssid is not None or row.get("context_id") is not None):
                self._set_calibration_restore_status(
                    key, "waiting_for_context",
                    "receiver_metadata_not_available")
                continue
            stored_context = row.get("calibration_context") or {}
            stored_channel = (
                stored_context.get("radio_channel")
                if isinstance(stored_context, dict) else None)
            current_context_id = (
                self._receiver_radio_link_context_id(
                    receiver_id, metadata_view)
                if metadata_available else None)
            current_channel = metadata_view.get("channel")
            if (metadata_available and measurement == "csi" and
                    row.get("algorithm") == "ruview_reference"):
                if row.get("receiver_id") != receiver_id:
                    self._set_calibration_restore_status(
                        key, "rejected", "stable_receiver_identity_mismatch")
                    continue
                if bssid != source_bssid:
                    self._set_calibration_restore_status(
                        key, "rejected", "radio_source_mismatch")
                    continue
                if (stored_channel is not None and
                        current_channel is not None and
                        stored_channel != current_channel):
                    self._set_calibration_restore_status(
                        key, "rejected", "radio_channel_mismatch")
                    continue
                runtime_node_id = self._receiver_runtime_node_id(receiver_id)
                if runtime_node_id is None:
                    self._set_calibration_restore_status(
                        key, "waiting_for_context", "runtime_identity_unbound")
                    continue
                if getattr(self, "_dynamic_csi_identity", False):
                    identity = self._receiver_identity_view(receiver_id)
                    if (identity.get("status") != "bound" or
                            identity.get("bound_node_id") != runtime_node_id or
                            identity.get("endpoint_matches") is not True):
                        self._set_calibration_restore_status(
                            key, "rejected", "stable_receiver_identity_mismatch")
                        continue
                expected_current_context = radio_context_hash(
                    source_bssid, current_channel,
                    schema_version=RADIO_CONTEXT_SCHEMA_CURRENT)
                stored_schema = row.get("radio_context_schema_version")
                current_record = (
                    stored_schema in (None, RADIO_CONTEXT_SCHEMA_CURRENT) and
                    row.get("context_id") == expected_current_context and
                    current_context_id == expected_current_context)
                if stored_schema == RADIO_CONTEXT_SCHEMA_CURRENT and not (
                        current_record):
                    self._set_calibration_restore_status(
                        key, "rejected", "radio_context_mismatch")
                    continue
                if current_record:
                    if current_context_id != row.get("context_id"):
                        self._set_calibration_restore_status(
                            key, "rejected", "radio_context_mismatch")
                        continue
                    if stored_schema is None:
                        candidate, migration_error = (
                            SensingSettingsStore.migrate_legacy_ruview_context(
                                row,
                                receiver_id=receiver_id,
                                runtime_node_id=runtime_node_id,
                                effective_filter_mac=source_bssid,
                                channel=current_channel))
                        if migration_error is None:
                            self._calibration_migration_pending = getattr(
                                self, "_calibration_migration_pending", {})
                            self._calibration_migration_pending[key] = (
                                row, candidate)
                else:
                    candidate, migration_error = (
                        SensingSettingsStore.migrate_legacy_ruview_context(
                            row,
                            receiver_id=receiver_id,
                            runtime_node_id=runtime_node_id,
                            effective_filter_mac=source_bssid,
                            channel=current_channel))
                    if migration_error:
                        # Keep the long-standing diagnostic for unversioned
                        # arbitrary IDs; explicit legacy records get the
                        # precise failed proof step.
                        if (stored_schema is None and
                                migration_error ==
                                "legacy_node_identity_missing"):
                            migration_error = "radio_context_mismatch"
                        self._set_calibration_restore_status(
                            key, "rejected", migration_error)
                        continue
                    self._calibration_migration_pending = getattr(
                        self, "_calibration_migration_pending", {})
                    self._calibration_migration_pending[key] = (row, candidate)
            elif metadata_available and (
                    row.get("context_id") != current_context_id or
                    bssid != source_bssid or
                    (stored_channel is not None and
                     current_channel is not None and
                     stored_channel != current_channel)):
                self._set_calibration_restore_status(
                    key, "rejected",
                    "radio_context_mismatch"
                    if row.get("context_id") != current_context_id else
                    "radio_channel_mismatch"
                    if (stored_channel is not None and
                        current_channel is not None and
                        stored_channel != current_channel) else
                    "radio_source_mismatch")
                continue
            if (not receiver or
                    (bssid is not None and
                     receiver.get("type") == "linux_wifi" and
                     (bssid not in self._access_point_by_bssid or
                      self._is_bssid_disabled(receiver_id, bssid))) or
                    receiver_id in self._disabled_receivers):
                continue
            receiver_level_rssi = (
                measurement == "rssi" and
                receiver.get("type") == "esp32_csi" and
                bssid == source_bssid)
            valid_identity = (
                measurement == "csi" and
                receiver.get("type") == "esp32_csi" and
                bssid == source_bssid or
                receiver_level_rssi or
                measurement == "rssi" and bssid is not None and
                receiver.get("type") == "linux_wifi")
            if not valid_identity:
                self._set_calibration_restore_status(
                    key, "rejected", "receiver_or_measurement_mismatch")
                continue
            has_route = any(
                link.get("receiver") == receiver_id and
                link.get("measurement") == measurement and
                link.get("enabled")
                for link in self._links_by_id.values())
            if not has_route:
                self._set_calibration_restore_status(
                    key, "rejected", "configured_route_unavailable")
                continue
            if not self._receiver_measurement_enabled(
                    receiver_id, measurement):
                self._calibration_restore_status[key] = {
                    "status": "retained_disabled",
                    "reason": "measurement_disabled",
                }
                continue
            if measurement == "csi":
                state = row.get("processor_state")
                configuration = (
                    state.get("configuration")
                    if isinstance(state, dict) else None)
                compatible_layouts = {}
                for candidate_key, candidate in (
                        self._persisted_calibrations.items()):
                    if (candidate_key[:3] !=
                            (receiver_id, bssid, "csi") or
                            candidate.get("context_id") !=
                            row.get("context_id") or
                            candidate.get("algorithm") !=
                            row.get("algorithm") or
                            candidate.get("algorithm_version") !=
                            row.get("algorithm_version")):
                        continue
                    candidate_state = candidate.get("processor_state")
                    candidate_configuration = (
                        candidate_state.get("configuration")
                        if isinstance(candidate_state, dict) else None)
                    if candidate_configuration != configuration:
                        continue
                    candidate_context = candidate.get("calibration_context")
                    candidate_layout = (
                        candidate_context.get("frame_layout")
                        if isinstance(candidate_context, dict) else None)
                    if isinstance(candidate_layout, dict):
                        compatible_layouts[
                            SensingSettingsStore._freeze_identity_value(
                                candidate_layout)] = candidate_layout
                if len(compatible_layouts) > 1:
                    live_layout = live_frame_layouts.get(receiver_id)
                    if live_layout is None:
                        self._set_calibration_restore_status(
                            key, "waiting_for_context",
                            "live_frame_layout_required")
                        continue
                    stored_layout = (
                        (row.get("calibration_context") or {}).get(
                            "frame_layout")
                        if isinstance(row.get("calibration_context"), dict)
                        else None)
                    if stored_layout != live_layout:
                        self._set_calibration_restore_status(
                            key, "rejected",
                            "calibration_frame_layout_mismatch")
                        continue
                stored_layout = (
                    (row.get("calibration_context") or {}).get(
                        "frame_layout")
                    if isinstance(row.get("calibration_context"), dict)
                    else None)
                live_layout = live_frame_layouts.get(receiver_id)
                if isinstance(stored_layout, dict):
                    if (live_layout is not None and
                            stored_layout != live_layout):
                        self._set_calibration_restore_status(
                            key, "rejected",
                            "calibration_frame_layout_mismatch")
                        continue
            if key in self._calibration_loaded_paths:
                continue
            if receiver_level_rssi:
                processor = self._ensure_receiver_rssi_processor(receiver_id)
                processor.restore_calibration(
                    row["baseline"], row["noise_floor"])
                self._receiver_rssi_calibrated.add(receiver_id)
            elif measurement == "rssi":
                if receiver_id != self._rssi_receiver_id:
                    continue
                self._rssi_retained_calibration[bssid] = (
                    row["baseline"], row["noise_floor"])
                self._rssi_calibrated.add(bssid)
            elif measurement == "csi" and self.csi_backend:
                node_id = self._receiver_runtime_node_id(receiver_id)
                if node_id is None:
                    self._set_calibration_restore_status(
                        key, "waiting_for_context", "runtime_identity_unbound")
                    continue
                restore_record = getattr(
                    self.csi_backend, "restore_calibration_record", None)
                if callable(restore_record):
                    result = restore_record(node_id, row)
                    if result.get("status") == "rejected":
                        self._set_calibration_restore_status(
                            key, "rejected",
                            result.get("reason", "calibration_rejected"))
                        continue
                    if (result.get("status") == "pending" and
                            measurement == "csi" and
                            receiver_id not in live_frame_layouts and
                            isinstance(
                                (row.get("calibration_context") or {}).get(
                                    "frame_layout"), dict)):
                        self._set_calibration_restore_status(
                            key, "waiting_for_frame_layout",
                            "live_frame_layout_required")
                        self._calibration_loaded_paths.add(key)
                        continue
                    self._set_calibration_restore_status(
                        key, result.get("status", "pending"),
                        result.get("reason"))
                else:
                    restore = getattr(
                        self.csi_backend, "restore_measurement", None)
                    if not callable(restore):
                        continue
                    restore(node_id, row["noise_floor"])
            else:
                continue
            self._calibration_loaded_paths.add(key)

    def _save_calibration(self, receiver_id: str, bssid: Optional[str],
                          measurement: str, baseline: float,
                          noise_floor: float,
                          context_id: Optional[str] = None,
                          algorithm: Optional[str] = None,
                          algorithm_version: Optional[int] = None,
                          calibration_context: Optional[dict] = None,
                          radio_context_schema_version: Optional[int] = None):
        if not self.sensing_settings_store:
            return None
        receiver = self._receiver_by_id.get(receiver_id, {})
        algorithm = algorithm or (
            "rssi" if measurement == "rssi" else
            receiver.get("csi_algorithm", "ravenscope"))
        algorithm_version = algorithm_version or (
            CALIBRATION_ALGORITHM_VERSIONS.get(algorithm))
        if (measurement == "csi" and context_id is not None and
                radio_context_schema_version is None):
            radio_context_schema_version = RADIO_CONTEXT_SCHEMA_CURRENT
        metadata_managed = (
            receiver.get("type") == "esp32_csi" and
            management_address(receiver))
        metadata_state = (
            self._receiver_metadata_state(receiver_id)
            if metadata_managed else {})
        if (context_id is None and metadata_managed and
                metadata_state.get("metadata")):
            context_id = self._receiver_metadata_view(
                receiver_id)
            context_id = self._receiver_radio_link_context_id(
                receiver_id, context_id)
            if measurement == "csi" and context_id is not None:
                radio_context_schema_version = (
                    RADIO_CONTEXT_SCHEMA_CURRENT)
        record = {
            "receiver_id": receiver_id,
            "bssid": bssid.upper() if bssid is not None else None,
            "measurement": measurement,
            "algorithm": algorithm,
            "algorithm_version": algorithm_version,
            "baseline": baseline,
            "noise_floor": noise_floor,
            "context_id": context_id,
        }
        if radio_context_schema_version is not None:
            record["radio_context_schema_version"] = (
                radio_context_schema_version)
        if calibration_context is not None:
            record["calibration_context"] = calibration_context
        try:
            self.sensing_settings_store.save_calibration_record(record)
            key = SensingSettingsStore._calibration_key(record)
            self._persisted_calibrations[key] = record
            self._calibration_loaded_paths.add(key)
            self._set_calibration_restore_status(key, "stored")
            return key
        except (OSError, ValueError):
            key = SensingSettingsStore._calibration_key(record)
            self._calibration_restore_status[key] = {
                "status": "write_failed", "reason": "settings_write_failed",
            }
            self._calibration_errors.append({
                "receiver_id": receiver_id, "bssid": record["bssid"],
                "measurement": measurement, "reason": "settings_write_failed",
            })
            return key

    def _save_processor_calibration(self, record: dict) -> None:
        if not self.sensing_settings_store:
            return
        normalized, error = SensingSettingsStore._normalize_calibration_record(
            record)
        if error:
            key = (
                record.get("receiver_id"), record.get("bssid"),
                record.get("measurement"))
            self._calibration_restore_status[key] = {
                "status": "write_failed",
                "reason": f"invalid_calibration_record:{error}",
            }
            return
        key = SensingSettingsStore._calibration_key(normalized)
        try:
            self.sensing_settings_store.save_calibration_record(normalized)
        except (OSError, TypeError, ValueError):
            self._calibration_restore_status[key] = {
                "status": "write_failed", "reason": "settings_write_failed",
            }
            error = {
                "receiver_id": record.get("receiver_id"),
                "bssid": record.get("bssid"),
                "measurement": record.get("measurement"),
                "reason": "settings_write_failed",
            }
            if error not in self._calibration_errors:
                self._calibration_errors.append(error)
            return
        self._persisted_calibrations[key] = normalized
        self._calibration_loaded_paths.add(key)
        self._set_calibration_restore_status(key, "stored")
        state = record.get("processor_state") or {}
        self._record_calibration_lifecycle_event(
            "calibration_persisted", receiver_id=key[0], key=key,
            data={
                "timestamp": time.time(),
                "node_id": (
                    self._receiver_runtime_node_id(key[0])
                    if key[0] else None),
                "context_id": record.get("context_id"),
                "radio_context_schema_version": record.get(
                    "radio_context_schema_version"),
                "measurement_technology": "csi",
                "source_mac": record.get("bssid"),
                "channel": (record.get("calibration_context") or {}).get(
                    "radio_channel"),
                "frame_layout": (record.get("calibration_context") or {}).get(
                    "frame_layout"),
                "calibration_count": state.get("calibration_count"),
                "mean": state.get("mean"),
                "sigma": state.get("sigma"),
            })
        self._calibration_errors = [
            error for error in self._calibration_errors
            if not (
                error.get("receiver_id") == key[0] and
                error.get("bssid") == key[1] and
                error.get("measurement") == key[2])
        ]

    def _complete_csi_context_schema_updates(
            self, observation, transition_receivers=()) -> None:
        """Persist context schema changes only after live layout verification."""
        pending = getattr(self, "_calibration_migration_pending", {})
        if not pending or observation is None:
            return
        status_reader = getattr(
            self.csi_backend, "calibration_restore_status", None)
        if not callable(status_reader):
            return
        rows_by_node = {
            row.get("node_id"): row
            for row in getattr(observation, "measurements", ()) or ()
            if isinstance(row, dict)
        }
        for key, migration in list(pending.items()):
            source_record, candidate = migration
            receiver_id, bssid, measurement = key[:3]
            if (measurement != "csi" or
                    self._receiver_by_id.get(receiver_id, {}).get(
                        "csi_algorithm", "ravenscope") !=
                    source_record.get("algorithm") or
                    receiver_id in transition_receivers):
                continue
            node_id = self._receiver_runtime_node_id(receiver_id)
            if node_id is None:
                continue
            backend_status = status_reader(node_id)
            if backend_status.get("status") == "rejected":
                pending.pop(key, None)
                self._set_calibration_restore_status(
                    key, "rejected",
                    backend_status.get("reason") or
                    "calibration_rejected")
                continue
            if backend_status.get("status") != "restored":
                continue
            live = rows_by_node.get(node_id)
            if not isinstance(live, dict):
                continue
            frame_layout = {
                "antennas": live.get("antennas"),
                "subcarriers": live.get("subcarriers"),
                "frequency_mhz": live.get("frequency_mhz"),
                "ppdu_type": live.get("ppdu_type"),
            }
            metadata_view = self._receiver_metadata_view(receiver_id)
            source_bssid = self._receiver_source_bssid(receiver_id)
            current_channel = metadata_view.get("channel")
            migrated, error = (
                SensingSettingsStore.migrate_legacy_ruview_context(
                    candidate,
                    receiver_id=receiver_id,
                    runtime_node_id=node_id,
                    effective_filter_mac=source_bssid,
                    channel=current_channel,
                    frame_layout=frame_layout))
            if error:
                pending.pop(key, None)
                self._set_calibration_restore_status(key, "rejected", error)
                continue
            try:
                if self.sensing_settings_store:
                    self.sensing_settings_store.migrate_calibration_record(
                        source_record, migrated)
            except (OSError, TypeError, ValueError):
                pending.pop(key, None)
                reason = "radio_context_migration_persistence_failed"
                self._calibration_restore_status[key] = {
                    "status": "migration_failed", "reason": reason,
                }
                error_row = {
                    "receiver_id": receiver_id,
                    "bssid": bssid,
                    "measurement": measurement,
                    "reason": reason,
                }
                if error_row not in self._calibration_errors:
                    self._calibration_errors.append(error_row)
                continue
            pending.pop(key, None)
            migrated_key = SensingSettingsStore._calibration_key(migrated)
            self._persisted_calibrations.pop(key, None)
            self._persisted_calibrations[migrated_key] = migrated
            self._calibration_loaded_paths.discard(key)
            self._calibration_loaded_paths.add(migrated_key)
            self._calibration_restore_status.pop(key, None)
            self._set_calibration_restore_status(migrated_key, "restored")
            state = migrated.get("processor_state") or {}
            self._record_calibration_lifecycle_event(
                "calibration_persisted", receiver_id=receiver_id,
                key=migrated_key,
                data={
                    "timestamp": time.time(),
                    "node_id": node_id,
                    "context_id": migrated.get("context_id"),
                    "radio_context_schema_version": migrated.get(
                        "radio_context_schema_version"),
                    "measurement_technology": "csi",
                    "calibration_count": state.get("calibration_count"),
                    "mean": state.get("mean"),
                    "sigma": state.get("sigma"),
                })

    def _sync_csi_calibration_restore_status(self) -> None:
        status_reader = getattr(
            self.csi_backend, "calibration_restore_status", None)
        if not callable(status_reader):
            return
        for key, record in self._persisted_calibrations.items():
            receiver = self._receiver_by_id.get(key[0], {})
            if (key[2] != "csi" or
                    record.get("algorithm") != receiver.get(
                        "csi_algorithm", "ravenscope") or
                    key not in self._calibration_loaded_paths):
                continue
            node_id = self._receiver_runtime_node_id(key[0])
            if node_id is None:
                continue
            status = status_reader(node_id)
            if status.get("status") in ("restored", "rejected"):
                self._set_calibration_restore_status(
                    key, status["status"], status.get("reason"))

    def _can_persist_csi_calibration(self, key) -> bool:
        """Do not replace a saved RuView record until restore is resolved."""
        saved = self._persisted_calibrations.get(key)
        if not saved or saved.get("algorithm") != "ruview_reference":
            return True
        status = self._calibration_restore_status.get(key, {}).get("status")
        return status in ("restored", "stored")

    def _has_pending_ruview_calibration_restores(self) -> bool:
        """Compatibility wrapper for the active RuView restoration guard."""
        for key, record in self._persisted_calibrations.items():
            if (key[2] == "csi" and
                    record.get("algorithm") == "ruview_reference" and
                    getattr(self, "_receiver_by_id", {}).get(key[0], {}).get(
                        "csi_algorithm", "ravenscope") ==
                    "ruview_reference" and
                    record.get("algorithm_version") ==
                    CALIBRATION_ALGORITHM_VERSIONS["ruview_reference"] and
                    record.get("radio_context_schema_version") in (
                        None, RADIO_CONTEXT_SCHEMA_LEGACY,
                        RADIO_CONTEXT_SCHEMA_CURRENT) and
                    self._calibration_restore_status.get(
                        key, {}).get("status") in (
                            "pending", "waiting_for_context",
                            "waiting_for_metadata",
                            "waiting_for_frame_layout")):
                return True
        return False

    def _pending_csi_calibration_restore_nodes(self) -> set:
        """Return only active routes whose compatible saved record is pending."""
        pending = set()
        for key, record in self._persisted_calibrations.items():
            if key[2] != "csi":
                continue
            receiver_id = key[0]
            receiver = self._receiver_by_id.get(receiver_id, {})
            if record.get("algorithm") != receiver.get(
                    "csi_algorithm", "ravenscope"):
                continue
            status = self._calibration_restore_status.get(key, {}).get(
                "status")
            if status not in (
                    "pending", "waiting_for_context",
                    "waiting_for_metadata", "waiting_for_frame_layout"):
                continue
            node_id = self._receiver_runtime_node_id(receiver_id)
            if node_id is not None:
                pending.add(node_id)
        return pending

    def _calibration_restore_diagnostic(self, receiver_id: str) -> dict:
        """Summarize active-algorithm restoration and retained alternatives."""
        receiver = self._receiver_by_id.get(receiver_id, {})
        algorithm = receiver.get("csi_algorithm", "ravenscope")
        records = [
            (key, row) for key, row in self._persisted_calibrations.items()
            if key[0] == receiver_id and key[2] == "csi"
        ]
        active_records = [
            (key, row) for key, row in records
            if row.get("algorithm") == algorithm
        ]
        identity = self._receiver_identity_view(receiver_id)
        identity_blocked = identity.get("status") in (
            "conflict", "reconciliation_required", "expected_id_mismatch",
            "packet_mismatch")
        identity_error = next(
            (
                row.get("reason")
                for row in getattr(self, "_calibration_errors", ())
                if row.get("receiver_id") == receiver_id and
                row.get("measurement") == "csi" and
                ("identity" in str(row.get("reason", "")).lower() or
                 "ambiguous" in str(row.get("reason", "")).lower())
            ),
            None)
        identity_rejected = any(
            state.get("status") == "rejected" and
            any(token in str(state.get("reason", "")).lower()
                for token in ("identity", "ambiguous"))
            for key, state in (
                (key, self._calibration_restore_status.get(key, {}))
                for key, _row in active_records)
        )
        identity_blocked = identity_blocked or bool(
            identity_error or identity_rejected)
        retained = [
            {
                "algorithm": row.get("algorithm"),
                "algorithm_version": row.get("algorithm_version"),
                "context_id": row.get("context_id"),
                "reason": self._calibration_restore_status.get(
                    key, {}).get("reason") or (
                        "calibration_algorithm_mismatch"
                        if row.get("algorithm") != algorithm else None),
            }
            for key, row in records
            if (row.get("algorithm") != algorithm or
                self._calibration_restore_status.get(
                    key, {}).get("status") == "rejected")
        ]
        state_rows = [
            (key, self._calibration_restore_status.get(key, {}))
            for key, _row in active_records
        ]
        waiting = next(
            ((key, state) for key, state in state_rows
             if state.get("status") in (
                 "waiting_for_context", "waiting_for_metadata",
                 "waiting_for_frame_layout", "pending")),
            None)
        restored = next(
            ((key, state) for key, state in state_rows
             if state.get("status") in ("restored", "stored")),
            None)
        if identity_blocked:
            status = "restoration_rejected"
            reason = (
                identity_error or
                next(
                    (self._calibration_restore_status.get(key, {}).get(
                        "reason")
                     for key, _row in active_records
                     if self._calibration_restore_status.get(
                         key, {}).get("status") == "rejected" and
                     any(token in str(
                         self._calibration_restore_status.get(
                             key, {}).get("reason", "")).lower()
                         for token in ("identity", "ambiguous"))),
                    None) or
                "calibration_identity_ambiguous")
            permitted = False
        elif restored:
            status = "compatible_calibration_restored"
            reason = None
            permitted = False
        elif waiting:
            _key, state = waiting
            reason = state.get("reason")
            status = (
                "waiting_for_frame_layout"
                if state.get("status") == "waiting_for_frame_layout" or
                reason == "live_frame_layout_required" else
                "waiting_for_metadata"
                if state.get("status") in (
                    "waiting_for_context", "waiting_for_metadata") else
                "restoring_saved_calibration")
            permitted = False
        else:
            status = "no_compatible_calibration"
            reason = (
                self._calibration_restore_status.get(
                    active_records[0][0], {}).get("reason")
                if active_records else None)
            permitted = not identity_blocked
        return {
            "receiver_id": receiver_id,
            "algorithm": algorithm,
            "status": status,
            "reason": reason,
            "new_calibration_permitted": permitted,
            "incompatible_retained_count": len(retained),
            "incompatible_retained": retained,
        }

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
        for key in list(self._calibration_saved_values):
            if (key[0] == receiver_id and key[1] == normalized and
                    (measurement is None or key[2] == measurement)):
                self._calibration_saved_values.pop(key, None)

    def _forget_saved_calibration_values(
            self, receiver_id: str, bssid: Optional[str],
            measurement: str) -> None:
        normalized = bssid.upper() if bssid is not None else None
        for key in list(self._calibration_saved_values):
            if (key[0] == receiver_id and key[1] == normalized and
                    key[2] == measurement):
                self._calibration_saved_values.pop(key, None)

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

    def set_csi_algorithm(self, receiver_id: str, algorithm: str) -> dict:
        """Select the CSI motion algorithm for one configured ESP32 receiver."""
        if not self.control_enabled:
            raise PermissionError("receiver controls are not configured")
        if not isinstance(receiver_id, str):
            raise ValueError("receiver_id must be a string")
        if algorithm not in ("ravenscope", "ruview_reference"):
            raise ValueError(
                "CSI algorithm must be ravenscope or ruview_reference")
        if not self.topology_config_path:
            raise PermissionError("CSI algorithm controls require --config")
        with self._control_lock:
            with self._config_lock:
                config = load_topology(self.topology_config_path)
                receiver = next(
                    (item for item in config["receivers"]
                     if item["id"] == receiver_id), None)
                if not receiver or receiver.get("type") != "esp32_csi":
                    raise ValueError(
                        "CSI algorithm controls require a configured ESP32 CSI receiver")
                if receiver.get("csi_algorithm", "ravenscope") == algorithm:
                    return self.get_snapshot()
                receiver["csi_algorithm"] = algorithm
                save_topology(self.topology_config_path, config)
                self.topology_config = deepcopy(config)
                self._apply_topology_config(config)
                for key in tuple(self._calibration_loaded_paths):
                    if key[0] == receiver_id and key[2] == "csi":
                        self._calibration_loaded_paths.discard(key)
                for key in tuple(self._calibration_restore_status):
                    if key[0] == receiver_id and key[2] == "csi":
                        self._calibration_restore_status.pop(key, None)
                self._restore_persisted_calibrations({receiver_id})
                self._config_signature = self._file_signature(
                    self.topology_config_path)
                self._last_csi_measurements = [
                    row for row in self._last_csi_measurements
                    if row.get("receiver_id") != receiver_id]
                self.snapshot.receivers = self._configured_receivers()
                self.snapshot.sensing_links = self._configured_sensing_links()
                self.snapshot.calibration_paths = (
                    self._configured_calibration_paths())
                self.snapshot.sensing_measurements = (
                    self._all_signal_measurements())
            now = time.time()
            if self.store:
                self.store.log_event(
                    now, "csi_algorithm_changed",
                    f"{receiver_id} → {algorithm}")
            self._emit_event(
                "csi_algorithm_changed",
                f"{receiver_id} → {algorithm}", now,
                receiver_id=receiver_id, algorithm=algorithm)
            self._broadcast_snapshot()
            return self.get_snapshot()

    def reconcile_receiver_identity(
            self, receiver_id: str, node_id: int,
            confirm_continuity: bool = False) -> dict:
        """Explicitly accept a fresh runtime ID/endpoint for one receiver."""
        if not self.control_enabled:
            raise PermissionError(
                "receiver identity controls are not configured")
        if confirm_continuity is not True:
            raise ValueError(
                "identity reconciliation requires explicit continuity confirmation")
        if (isinstance(node_id, bool) or not isinstance(node_id, int) or
                not 0 <= node_id <= 255):
            raise ValueError("runtime node_id must be between 0 and 255")
        with self._control_lock:
            with self._config_lock:
                receiver = self._receiver_by_id.get(receiver_id)
                if (not self._dynamic_csi_identity or not receiver or
                        receiver.get("type") != "esp32_csi" or
                        receiver_id not in self._all_csi_receiver_ids):
                    raise ValueError(
                        "identity reconciliation requires a configured "
                        "dynamic ESP32 CSI receiver")
                state = self._receiver_metadata_state(receiver_id)
                metadata = state.get("metadata") or {}
                if (state.get("status") != "fresh" or
                        metadata.get("node_id") != node_id):
                    raise ValueError(
                        "reconciliation node_id must match fresh /ota/status")
                expected = receiver.get("expected_node_id")
                if expected is not None and expected != node_id:
                    raise ValueError(
                        "remove or update expected_node_id before reconciling")
                for other_id in self._all_csi_receiver_ids:
                    if other_id == receiver_id:
                        continue
                    other_state = self._receiver_metadata_state(other_id)
                    other_metadata = other_state.get("metadata") or {}
                    if (other_state.get("status") == "fresh" and
                            other_metadata.get("node_id") == node_id):
                        raise ValueError(
                            "runtime node_id is currently reported by another "
                            "receiver; resolve the duplicate first")
                    other_binding = self._receiver_identity_bindings.get(
                        other_id, {})
                    if other_binding.get("node_id") == node_id:
                        raise ValueError(
                            "runtime node_id is reserved by another stable "
                            "receiver; reconcile that binding first")

                endpoint_key = receiver_endpoint_key(receiver)
                saver = getattr(
                    self.sensing_settings_store,
                    "save_receiver_binding", None)
                if callable(saver):
                    saver(receiver_id, node_id, endpoint_key)
                self._receiver_identity_bindings[receiver_id] = {
                    "node_id": node_id,
                    "endpoint_key": endpoint_key,
                    "quarantined": False,
                }
                self._receiver_identity_quarantined.discard(receiver_id)
                self._refresh_csi_identity_bindings(
                    reconciled_receivers={receiver_id})
                self._receiver_metadata_contexts.pop(receiver_id, None)
                self._receiver_metadata_statuses.pop(receiver_id, None)
                self.fingerprint_manager.update_receiver_sources(
                    self._fingerprint_receiver_sources())
                self.snapshot.receivers = self._configured_receivers()
                self.snapshot.sensing_links = self._configured_sensing_links()
                self.snapshot.calibration_paths = (
                    self._configured_calibration_paths())
                self.snapshot.sensing_measurements = (
                    self._sensing_measurement_view())
            self._broadcast_snapshot()
            return self.get_snapshot()

    def set_receiver_measurements(
            self, receiver_id: str, rssi_enabled: bool,
            csi_enabled: bool) -> dict:
        """Persist independent measurement processing for one receiver."""
        if not self.control_enabled:
            raise PermissionError(
                "receiver measurement controls are not configured")
        if (not isinstance(receiver_id, str) or not receiver_id or
                type(rssi_enabled) is not bool or
                type(csi_enabled) is not bool):
            raise ValueError(
                "receiver_id and boolean rssi_enabled/csi_enabled are required")
        receiver = self._receiver_by_id.get(receiver_id)
        if not receiver:
            raise ValueError("receiver is not configured")
        if rssi_enabled and receiver.get("type") not in (
                "linux_wifi", "esp32_csi"):
            raise ValueError("RSSI is not supported by this receiver")
        if csi_enabled and receiver.get("type") != "esp32_csi":
            raise ValueError("CSI is not supported by this receiver")
        with self._control_lock:
            with self._config_lock:
                new_config = {
                    "rssi_enabled": rssi_enabled,
                    "csi_enabled": csi_enabled,
                }
                if self._receiver_measurement_config.get(
                        receiver_id) == new_config:
                    return self.get_snapshot()
                old_technology = (
                    self.snapshot.active_technology
                    if self.snapshot else None)
                if self.sensing_settings_store:
                    self.sensing_settings_store.save_receiver_measurements(
                        receiver_id, rssi_enabled, csi_enabled)
                self._persisted_receiver_measurements[receiver_id] = (
                    dict(new_config))
                self._receiver_measurement_migration_pending.pop(
                    receiver_id, None)
                self._receiver_measurement_config[receiver_id] = dict(
                    new_config)
                if receiver.get("type") == "esp32_csi":
                    self._receiver_sensing_modes[receiver_id] = (
                        "combined" if rssi_enabled and csi_enabled else
                        "rssi" if rssi_enabled else
                        "csi" if csi_enabled else "none")
                self._apply_topology_config(self.topology_config)
                self._restore_persisted_calibrations({receiver_id})
                configured_mode = self._configured_mode_for_display()
                requested = self._requested_mode()
                self.sensing_mode = (
                    "none" if requested == "fallback" else requested)
                self._fallback_active_technology = None
                self._fallback_unhealthy_since = None
                self._fallback_primary_healthy_since = None
                self._fallback_last_switch_at = None
                self._fallback_reason = ""
                now = time.time()
                self._reset_decision_state(
                    "Receiver measurement configuration changed; "
                    "fresh evidence is required",
                    now)
                self.snapshot.sensing_mode = self.sensing_mode
                self.snapshot.configured_sensing_mode = configured_mode
                self.snapshot.mode_status = "unknown"
                self.snapshot.mode_reason = (
                    "Receiver measurement configuration changed; "
                    "waiting for fresh health")
                self.snapshot.active_technology = None
                self.snapshot.fallback_active = False
                self.snapshot.fallback_reason = (
                    "Waiting for receiver health"
                    if configured_mode == "fallback" else "")
                self.snapshot.receivers = self._configured_receivers()
                self.snapshot.sensing_links = self._configured_sensing_links()
                self.snapshot.calibration_paths = (
                    self._configured_calibration_paths())
                self.snapshot.sensing_measurements = (
                    self._sensing_measurement_view())
                self._record_mode_transition(
                    old_technology, None,
                    f"receiver {receiver_id} RSSI "
                    f"{'enabled' if rssi_enabled else 'disabled'}, CSI "
                    f"{'enabled' if csi_enabled else 'disabled'}", now,
                    "receiver_measurements_changed")
            self._broadcast_snapshot()
            return self.get_snapshot()

    def set_receiver_sensing_mode(self, receiver_id: str, mode: str) -> dict:
        """Compatibility endpoint: choose exactly one ESP32 technology."""
        if mode not in ("csi", "rssi"):
            raise ValueError("receiver mode must be csi or rssi")
        if self._configured_mode_for_display() not in ("hybrid", "fallback"):
            raise ValueError(
                "receiver mode controls require hybrid or fallback mode")
        receiver = self._receiver_by_id.get(receiver_id)
        if (not receiver or receiver.get("type") != "esp32_csi"):
            raise ValueError(
                "receiver mode controls require a configured ESP32 CSI receiver")
        return self.set_receiver_measurements(
            receiver_id, rssi_enabled=(mode == "rssi"),
            csi_enabled=(mode == "csi"))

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
            if self._mode_preference == mode and self.fallback_priority == priority:
                return self.get_snapshot()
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
        receiver_rssi = any(
            self._receiver_measurement_enabled(receiver_id, "rssi")
            for receiver_id in self._receiver_by_id)
        receiver_csi = any(
            self._receiver_measurement_enabled(receiver_id, "csi")
            for receiver_id in self._receiver_by_id)
        return {
            "rssi": receiver_rssi or bool(self._rssi_receiver_ids) or (
                not self.topology_config and self.backend is not None),
            "csi": receiver_csi,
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
                list(self._configured_csi_receiver_ids))
            if technology == "rssi":
                receiver_ids = list(dict.fromkeys(
                    receiver_ids + [
                        receiver_id
                        for receiver_id in self._csi_receiver_by_node.values()
                        if self._receiver_rssi_enabled(receiver_id)
                    ]))
            tech_health = health.get(technology, {})
            rows = [
                row for row in measurement_rows
                if row.get("signal_type") == technology and (
                    row.get("bssid") is not None or
                    technology == "rssi" and self._receiver_rssi_enabled(
                        row.get("receiver_id")) or
                    technology == "csi" and self._receiver_csi_enabled(
                        row.get("receiver_id")))]
            calibrated_paths = sum(bool(row.get("calibrated")) for row in rows)
            path_count = (
                len(self.procs) if technology == "rssi" and
                not self.topology_config else
                (sum(
                    len(set(self._access_point_by_bssid) -
                        self._receiver_disabled_bssids(receiver_id))
                    for receiver_id in self._rssi_receiver_ids) +
                 sum(1 for receiver_id in receiver_ids
                     if receiver_id in self._receiver_sensing_modes)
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
            was_enabled = self._receiver_admin_enabled(receiver_id)
            if was_enabled == enabled:
                return self.get_snapshot()
            old_mode = self.sensing_mode
            old_rssi_receiver = self._rssi_receiver_id
            next_disabled_receivers = set(self._disabled_receivers)
            if enabled:
                next_disabled_receivers.discard(receiver_id)
            else:
                next_disabled_receivers.add(receiver_id)
            if self.receiver_settings_store:
                self.receiver_settings_store.save(next_disabled_receivers)
            self._disabled_receivers = next_disabled_receivers

            with self._config_lock:
                self._apply_topology_config(self.topology_config)
                self.backend = self._rssi_backends.get(
                    self._rssi_receiver_id, NoRssiBackend())
                if old_rssi_receiver != self._rssi_receiver_id:
                    if old_rssi_receiver is not None:
                        self._calibration_loaded_paths = {
                            key for key in self._calibration_loaded_paths
                            if not (key[0] == old_rssi_receiver and
                                    key[2] == "rssi")
                        }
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
                    self._all_signal_measurements())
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

    def set_access_point_enabled(
            self, access_point_id: str, enabled: bool) -> dict:
        """Persist AP administration independently of topology and routes."""
        if not self.control_enabled:
            raise PermissionError("access-point controls are not configured")
        if type(enabled) is not bool:
            raise ValueError("enabled must be a boolean")
        access_point = next((
            ap for ap in self.topology_config.get("access_points", ())
            if ap["id"] == access_point_id), None)
        if access_point is None:
            raise ValueError("access point is not configured")

        with self._control_lock:
            was_enabled = access_point_id not in self._disabled_access_points
            if was_enabled == enabled and not self._access_point_inventory_error:
                return self.get_snapshot()
            previous_disabled = set(self._disabled_access_points)
            next_disabled = set(previous_disabled)
            if enabled:
                next_disabled.discard(access_point_id)
            else:
                next_disabled.add(access_point_id)
            if (next_disabled != previous_disabled and
                    self.access_point_settings_store):
                self.access_point_settings_store.save(next_disabled)
            self._disabled_access_points = next_disabled

            now = time.time()
            affected_bssids = {
                str(bssid).upper() for bssid in access_point.get("bssids", ())
            }
            try:
                with self._config_lock:
                    self._sync_rssi_backend_inventories()
                    self._sync_csi_processing_gates()
                    if enabled:
                        self._restore_persisted_calibrations()
                    else:
                        for bssid in affected_bssids:
                            processor = self.procs.pop(bssid, None)
                            if processor and bssid in self._rssi_calibrated:
                                self._rssi_retained_calibration[bssid] = (
                                    processor.stats.baseline,
                                    processor.noise_floor)
                            elif processor:
                                self._rssi_calibrated.discard(bssid)
                            self._rssi_calibration_started.pop(bssid, None)
                            self.order = [
                                value for value in self.order if value != bssid]
                            self.motion_confirmation.invalidate_bssid(
                                bssid,
                                "Emitter administration changed; fresh evidence is required")
                    self._last_rssi_measurements = [
                        row for row in self._last_rssi_measurements
                        if str(row.get("bssid") or "").upper()
                        not in affected_bssids]
                    self._last_receiver_rssi_measurements = [
                        row for row in self._last_receiver_rssi_measurements
                        if str(row.get("bssid") or "").upper()
                        not in affected_bssids]
                    affected_csi_receivers = {
                        receiver_id for receiver_id in self._all_csi_receiver_ids
                        if self._receiver_effective_source_gate(
                            receiver_id).get("access_point_id") == access_point_id
                    }
                    self._last_csi_measurements = [
                        row for row in self._last_csi_measurements
                        if (row.get("receiver_id") not in
                            affected_csi_receivers and
                            str(row.get("source_filter_mac") or
                                row.get("bssid") or "").upper()
                            not in affected_bssids)
                    ]
                    kept_links = [
                        (bssid, link) for bssid, link in zip(
                            self._snapshot_bssids, self.snapshot.links)
                        if bssid.upper() not in affected_bssids]
                    self._snapshot_bssids = [bssid for bssid, _ in kept_links]
                    self._monitoring_radios = [
                        row for row in self._monitoring_radios
                        if str(row.get("bssid") or "").upper()
                        not in affected_bssids]
                    if affected_csi_receivers:
                        self.motion_confirmation.invalidate_sensor(
                            "csi",
                            "Emitter administration changed; fresh evidence is required")
                    self._reset_decision_state(
                        "Emitter administration changed; waiting for fresh evidence",
                        now)
                    with self._lock:
                        self.snapshot.links = [
                            dict(link) for _, link in kept_links]
                        self.snapshot.n_links = len(self.snapshot.links)
                        self.snapshot.n_reliable = sum(
                            bool(link.get("reliable"))
                            for link in self.snapshot.links)
                        self.snapshot.activity_aps = (
                            self._activity_ap_summary({
                                bssid: processor.stats
                                for bssid, processor in self.procs.items()
                            }))
                        self.snapshot.most_relevant_ap = (
                            self._most_relevant_ap(self.snapshot.activity_aps))
                        if affected_csi_receivers:
                            self.snapshot.sensor_health["csi"] = (
                                self._empty_sensor_health())
            except (OSError, RuntimeError, ValueError) as exc:
                # The persisted preference remains authoritative. The runtime
                # gate fails closed until the capture inventory can be applied.
                self._access_point_inventory_error = (
                    f"Could not apply access-point administration: {exc}. "
                    "AP-bound monitoring is suspended; retry the control or "
                    "restart after resolving the capture error.")
                self._broadcast_snapshot()
                raise OSError(self._access_point_inventory_error) from exc

            if self.store:
                self.store.log_event(
                    now, "access_point_enabled" if enabled else
                    "access_point_disabled",
                    f"{access_point_id} {'enabled' if enabled else 'disabled'}")
            self._emit_event(
                "access_point_enabled" if enabled else "access_point_disabled",
                f"{access_point_id} {'enabled' if enabled else 'disabled'}", now)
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
            changed = thresholds != self._room_thresholds
            if not changed:
                return self.get_snapshot()
            if self.sensing_settings_store:
                self.sensing_settings_store.save_room_thresholds(
                    thresholds, self._shared_room_thresholds)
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
            if settings == self.alarm_settings:
                return self.get_snapshot()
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
        if any(target not in self._configured_rssi_receiver_ids
               for target in targets):
            raise ValueError(
                "BSSID controls apply to receivers with a configured RSSI link; "
                "CSI is receiver-level")
        with self._control_lock:
            with self._config_lock:
                targeted_active = self._rssi_receiver_id in targets
                changed = any(
                    (normalized in self._receiver_disabled_bssids(target)) ==
                    enabled for target in targets)
                if not changed:
                    return self.get_snapshot()
                next_disabled = {
                    key: set(value)
                    for key, value in self._disabled_bssids_by_receiver.items()
                }
                for target in targets:
                    disabled = next_disabled.setdefault(target, set())
                    if enabled:
                        disabled.discard(normalized)
                    else:
                        disabled.add(normalized)
                next_disabled = {
                    key: value for key, value in next_disabled.items() if value
                }
                if self.bssid_settings_store:
                    save_paths = getattr(
                        self.bssid_settings_store, "save_by_receiver", None)
                    if callable(save_paths):
                        save_paths(next_disabled)
                    else:
                        save_paths = getattr(
                            self.bssid_settings_store, "save", None)
                        if callable(save_paths):
                            save_paths(set().union(*next_disabled.values()))
                self._disabled_bssids_by_receiver = next_disabled
                self._refresh_disabled_bssids()
                for target in targets:
                    if not enabled:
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
                    self._all_signal_measurements())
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
                                self._forget_saved_calibration_values(
                                    receiver_id, target_bssid, "rssi")
                        for receiver_id in self._csi_receiver_by_node.values():
                            if not self._receiver_rssi_enabled(receiver_id):
                                continue
                            source_bssid = self._receiver_source_bssid(receiver_id)
                            self._delete_saved_calibration(
                                receiver_id, source_bssid, "rssi")
                            self._forget_saved_calibration_values(
                                receiver_id, source_bssid, "rssi")
                            self._receiver_rssi_processors.pop(
                                receiver_id, None)
                            self._receiver_rssi_calibration_started.pop(
                                receiver_id, None)
                            self._receiver_rssi_calibrated.discard(receiver_id)
                    if mode in ("csi", "hybrid"):
                        active_csi_receiver_ids = [
                            receiver_id
                            for receiver_id in
                            self._csi_receiver_by_node.values()
                            if self._receiver_csi_enabled(receiver_id)]
                        for receiver_id in active_csi_receiver_ids:
                            self._delete_saved_calibration(
                                receiver_id, None, "csi")
                            self._forget_saved_calibration_values(
                                receiver_id, None, "csi")
                            for key in tuple(self._persisted_calibrations):
                                if (key[0] == receiver_id and key[1] is not None
                                        and key[2] == "csi"):
                                    self._delete_saved_calibration(*key[:3])
                                    self._forget_saved_calibration_values(
                                        *key[:3])
                    self.procs.clear()
                    self.order.clear()
                    self._snapshot_bssids.clear()
                    self._rssi_calibration_started.clear()
                    self._rssi_calibrated.clear()
                    self._rssi_retained_calibration.clear()
                    self._rssi_last_valid_at = None
                    self._monitoring_radios = []
                    self._last_rssi_measurements = []
                    if mode in ("rssi", "hybrid"):
                        self._last_receiver_rssi_measurements = [
                            row for row in self._last_receiver_rssi_measurements
                            if not self._receiver_rssi_enabled(
                                row.get("receiver_id"))
                        ]
                    if mode in ("csi", "hybrid"):
                        self._last_csi_measurements = []

                    durations = []
                    if mode in ("rssi", "hybrid"):
                        durations.append(self.calibrate_seconds)
                        durations.extend(
                            self._receiver_by_id[receiver_id].get(
                                "calibration_seconds", self.calibrate_seconds)
                            for receiver_id
                            in self._csi_receiver_by_node.values()
                            if self._receiver_rssi_enabled(receiver_id))
                    if mode in ("csi", "hybrid"):
                        durations.extend(
                            self._receiver_by_id[receiver_id][
                                "calibration_seconds"]
                            for receiver_id in active_csi_receiver_ids)
                        reset_measurement = getattr(
                            self.csi_backend, "reset_measurement", None)
                        if callable(reset_measurement):
                            for receiver_id in active_csi_receiver_ids:
                                node_id = self._receiver_runtime_node_id(
                                    receiver_id)
                                if node_id is not None:
                                    reset_measurement(node_id)
                        else:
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
                self._forget_saved_calibration_values(
                    self._rssi_receiver_id, normalized, "rssi")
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
        """Reset one configured transmitter or receiver-level sensing path."""
        with self._control_lock:
            with self._config_lock:
                if not isinstance(receiver_id, str) or not receiver_id:
                    raise ValueError("receiver_id must be a configured receiver")
                if measurement not in ("rssi", "csi"):
                    raise ValueError(
                        "measurement must be rssi or csi")
                if bssid is not None and not isinstance(bssid, str):
                    raise ValueError("BSSID must be a configured transmitter")

                receiver = self._receiver_by_id.get(receiver_id)
                receiver_level_rssi = (
                    measurement == "rssi" and bssid is None and receiver and
                    receiver.get("type") == "esp32_csi")
                esp_source_path = (
                    receiver and receiver.get("type") == "esp32_csi" and
                    bssid is not None and
                    bssid.strip().upper() ==
                    self._receiver_source_bssid(receiver_id))
                expected_type = (
                    "esp32_csi" if measurement == "csi" or
                    receiver_level_rssi or esp_source_path else "linux_wifi")
                if not receiver or receiver.get("type") != expected_type:
                    raise ValueError(
                        f"receiver_id is not a configured {measurement.upper()} receiver")
                if measurement == "csi" and bssid is not None and not esp_source_path:
                    raise ValueError(
                        "CSI source must match the receiver's configured monitored source")
                if measurement == "rssi" and bssid is None and not receiver_level_rssi:
                    raise ValueError(
                        "receiver-level RSSI recalibration requires an ESP32 CSI receiver")

                normalized = bssid.strip().upper() if bssid is not None else None
                if normalized is not None:
                    if (not esp_source_path and
                            normalized not in self._access_point_by_bssid):
                        raise ValueError("BSSID is not configured")
                    if (not esp_source_path and
                            self._is_bssid_disabled(receiver_id, normalized)):
                        raise ValueError("BSSID is disabled")
                if receiver_id in self._disabled_receivers:
                    raise ValueError("receiver is disabled")

                route_enabled = any(
                    link.get("receiver") == receiver_id and
                    link.get("measurement") == (
                        "csi" if (receiver_level_rssi or esp_source_path)
                        else measurement) and
                    link.get("enabled")
                    for link in self._links_by_id.values())
                if not route_enabled:
                    raise ValueError(f"{measurement.upper()} sensing route is disabled")
                if (measurement == "rssi" and bssid is not None and
                        not esp_source_path and
                        receiver_id != self._rssi_receiver_id):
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
                        (f"{receiver_id}|receiver-level"
                         if receiver_level_rssi else normalized)
                        if measurement == "rssi"
                        else f"{self._receiver_runtime_node_id(receiver_id)}|"
                        "receiver-level"), reason)
                if measurement == "csi":
                    node_id = self._receiver_runtime_node_id(receiver_id)
                    if self._csi_receiver_by_node.get(node_id) != receiver_id:
                        raise ValueError("CSI sensing route is disabled")
                    reset_measurement = getattr(
                        self.csi_backend, "reset_measurement", None)
                    if not callable(reset_measurement):
                        raise ValueError(
                            "CSI backend does not support pair-specific recalibration")
                    reset_measurement(node_id)
                elif receiver_level_rssi or esp_source_path:
                    self._receiver_rssi_processors.pop(receiver_id, None)
                    self._receiver_rssi_calibration_started.pop(
                        receiver_id, None)
                    self._receiver_rssi_calibrated.discard(receiver_id)
                else:
                    self._drop_rssi_processor(normalized)
                    self.order = [
                        item for item in self.order if item != normalized]
                self._delete_saved_calibration(
                    receiver_id, normalized, measurement)
                self._forget_saved_calibration_values(
                    receiver_id, normalized, measurement)
                rows = (
                    self._last_csi_measurements if measurement == "csi"
                    else self._last_receiver_rssi_measurements
                    if receiver_level_rssi or esp_source_path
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
                elif receiver_level_rssi or esp_source_path:
                    self._last_receiver_rssi_measurements = retained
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
                    if path_id.endswith("|receiver-level"):
                        candidate = path_id[:-len("|receiver-level")]
                        if candidate in self._csi_receiver_by_node.values():
                            receiver_id = candidate
                    else:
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
        receiver_rssi_ids = {
            receiver_id for receiver_id
            in self._csi_receiver_by_node.values()
            if self._receiver_rssi_enabled(receiver_id)
        }
        if not self._rssi_receiver_id and not receiver_rssi_ids:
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
            for row in self._last_receiver_rssi_measurements:
                if (row.get("receiver_id") not in receiver_rssi_ids or
                        not row.get("connected") or
                        not row.get("fresh") or
                        not row.get("calibrated") or
                        row.get("value") is None):
                    continue
                try:
                    score = float(row["value"])
                    timestamp = float(row["ts"])
                except (TypeError, ValueError, OverflowError):
                    continue
                self.motion_confirmation.observe(
                    "rssi", f"{row['receiver_id']}|receiver-level",
                    timestamp, score, True,
                    self._confirmation_threshold_for("rssi"),
                    now=wall_now)

        expected_nodes = {
            node_id for node_id, receiver_id
            in self._csi_receiver_by_node.items()
            if self._receiver_csi_enabled(receiver_id)
        }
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
                if row.get("attribution_level") not in (
                        None, "receiver", "configured_monitored_source",
                        "effective_monitored_source"):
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
                receiver_id not in self._rssi_receiver_ids or
                not self._receiver_admin_enabled(receiver_id)):
            return []
        statuses = statuses or {}
        measurements = []
        receiver = self._receiver_by_id[receiver_id]
        for bssid, rssi in sample.links.items():
            normalized = bssid.upper()
            if not self._effective_measurement_path_enabled(
                    receiver_id, "rssi", normalized):
                continue
            ap = self._access_point_by_bssid.get(normalized)
            if not ap:
                continue
            processor = (
                self.procs.get(bssid)
                if receiver_id == self._rssi_receiver_id else None)
            stats = processor.stats if processor else None
            status = statuses.get(bssid, {})
            motion_score = None
            if (stats is not None and status.get("fresh", True) and
                    (bssid in self._rssi_calibrated or
                     normalized in self._rssi_calibrated)):
                try:
                    candidate_score = float(stats.energy)
                    if (math.isfinite(candidate_score) and
                            0.0 <= candidate_score <= 1.0):
                        motion_score = candidate_score
                except (TypeError, ValueError, OverflowError):
                    pass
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
                "motion_score": motion_score,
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

    def _persist_csi_signals(
            self, observation, wall_now: float,
            skip_receiver_ids=None) -> List[dict]:
        if not observation:
            return []
        skip_receiver_ids = set(skip_receiver_ids or ())
        monotonic_now = time.monotonic()
        measurements = []
        for health in getattr(observation, "measurements", ()) or ():
            node_id = health.get("node_id")
            receiver_id = self._csi_receiver_by_node.get(node_id)
            if not receiver_id or receiver_id in skip_receiver_ids:
                continue
            path_enabled = self._effective_measurement_path_enabled(
                receiver_id, "csi")
            administrative_gate = (
                self._receiver_csi_processing_suspended(receiver_id))
            if not path_enabled and not administrative_gate:
                continue
            receiver = self._receiver_by_id.get(receiver_id)
            source = self._receiver_metadata_view(receiver_id)
            metadata_fresh = (
                source.get("metadata_freshness") == "fresh")
            metadata_connected = (
                administrative_gate and metadata_fresh)
            transport_connected = bool(health.get("connected"))
            if not transport_connected and not metadata_connected:
                continue
            measurement_fresh = bool(
                health.get("measurement_fresh", health.get("fresh")) and
                path_enabled and not administrative_gate)
            calibration_ready = bool(
                health.get("calibration_ready", health.get("calibrated")))
            calibrated = bool(health.get("calibrated") and path_enabled)
            detection_eligible = bool(
                health.get(
                    "detection_eligible", measurement_fresh and calibrated)
                and measurement_fresh and calibrated)
            score = (
                self._csi_score_value(health)
                if detection_eligible else None)
            sample_time = health.get("sample_time")
            try:
                if sample_time is not None:
                    sample_time = float(sample_time)
                    if not math.isfinite(sample_time):
                        continue
                    ts = wall_now - max(
                        0.0, monotonic_now - sample_time)
                else:
                    age = health.get("sample_age")
                    if age is None:
                        if metadata_connected:
                            ts = wall_now
                        else:
                            continue
                    else:
                        age = float(age)
                        if not math.isfinite(age):
                            continue
                        ts = wall_now - max(0.0, age)
            except (TypeError, ValueError, OverflowError):
                continue
            if not math.isfinite(ts):
                continue
            raw_rssi_dbm = health.get("rssi_dbm")
            try:
                csi_rssi_dbm = (
                    int(raw_rssi_dbm)
                    if raw_rssi_dbm is not None else None)
            except (TypeError, ValueError, OverflowError):
                csi_rssi_dbm = None
            if (csi_rssi_dbm is not None and
                    not -127 <= csi_rssi_dbm <= 0):
                csi_rssi_dbm = None
            receiver = receiver or self._receiver_by_id[receiver_id]
            monitored = source["monitored_source"]
            source_bssid = self._receiver_source_bssid(receiver_id)
            radio_link_context_id = self._receiver_radio_link_context_id(
                receiver_id, source)
            source_ap = (
                self._access_point_by_bssid.get(source_bssid)
                if source_bssid else None)
            row = {
                "ts": ts,
                "link_id": self._measurement_link_id(
                    receiver_id, source_bssid, "csi",
                    radio_link_context_id),
                "access_point_id": source_ap["id"] if source_ap else None,
                "access_point_name": (
                    source_ap["name"] if source_ap else
                    "Unresolved effective source" if source_bssid else ""),
                "access_point_location": (
                    source_ap["location"] if source_ap else ""),
                "bssid": source_bssid,
                "attribution_level": (
                    "effective_monitored_source"
                    if source_bssid is not None else "receiver"),
                "source_filter_mac": monitored["mac"],
                "source_resolution": monitored["resolution"],
                "source_context_id": radio_link_context_id,
                "metadata_context_id": source["source_context_id"],
                "source_metadata_freshness": source["status"],
                "receiver_channel": source["channel"],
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
                "csi_algorithm": health.get(
                    "csi_algorithm", "ravenscope"),
                "ruview_motion_energy": health.get("ruview_motion_energy"),
                "ruview_presence_threshold": health.get(
                    "ruview_presence_threshold"),
                "ruview_presence_detected": health.get(
                    "ruview_presence_detected"),
                "ruview_baseline_calibrated": health.get(
                    "ruview_baseline_calibrated"),
                "ruview_calibration_frames": health.get(
                    "ruview_calibration_frames"),
                "ruview_calibration_frames_remaining": health.get(
                    "ruview_calibration_frames_remaining"),
                "ruview_calibration_mean": health.get(
                    "ruview_calibration_mean"),
                "ruview_calibration_sigma": health.get(
                    "ruview_calibration_sigma"),
                "ruview_top_k_indices": health.get("ruview_top_k_indices"),
                "ruview_top_k_variances": health.get(
                    "ruview_top_k_variances"),
                "ruview_primary_subcarrier": health.get(
                    "ruview_primary_subcarrier"),
                "ruview_primary_variance": health.get(
                    "ruview_primary_variance"),
                "ruview_phase_window_count": health.get(
                    "ruview_phase_window_count"),
                "ruview_input_fidelity": health.get(
                    "ruview_input_fidelity"),
                "ruview_sanitized_input_frames": health.get(
                    "ruview_sanitized_input_frames"),
                "subcarriers": health.get("subcarriers", 0),
                "antennas": health.get("antennas"),
                "previous_antennas": health.get("previous_antennas"),
                "previous_subcarriers": health.get("previous_subcarriers"),
                "previous_frequency_mhz": health.get(
                    "previous_frequency_mhz"),
                "previous_ppdu_type": health.get("previous_ppdu_type"),
                "previous_frame_flags": health.get("previous_frame_flags"),
                "comparison_shape_changed": health.get(
                    "comparison_shape_changed"),
                "comparison_metadata_changed": health.get(
                    "comparison_metadata_changed"),
                "comparison_change_fields": health.get(
                    "comparison_change_fields"),
                "frequency_mhz": health.get("frequency_mhz"),
                "rssi_dbm": csi_rssi_dbm,
                "noise_floor_dbm": health.get("noise_floor_dbm"),
                "ppdu_type": health.get("ppdu_type"),
                "frame_sequence": health.get("frame_sequence"),
                "frequency_change_count": health.get(
                    "frequency_change_count", 0),
                "last_frequency_change_from_mhz": health.get(
                    "last_frequency_change_from_mhz"),
                "last_frequency_change_to_mhz": health.get(
                    "last_frequency_change_to_mhz"),
                "last_frequency_change_sequence": health.get(
                    "last_frequency_change_sequence"),
                "frame_flags": health.get("frame_flags"),
                "last_sequence_advance": health.get("last_sequence_advance"),
                "sequence_gap_events": health.get("sequence_gap_events", 0),
                "sequence_missing_frames": health.get(
                    "sequence_missing_frames", 0),
                "log_amplitude_delta": health.get("log_amplitude_delta"),
                "log_amplitude_delta_p10": health.get(
                    "log_amplitude_delta_p10"),
                "log_amplitude_delta_p90": health.get(
                    "log_amplitude_delta_p90"),
                "log_amplitude_delta_max": health.get(
                    "log_amplitude_delta_max"),
                "calibration_noise_floor": health.get(
                    "calibration_noise_floor"),
                "motion_delta_threshold": health.get("motion_delta_threshold"),
                "motion_delta_saturation": health.get(
                    "motion_delta_saturation"),
                "shadow_history_frames": health.get("shadow_history_frames"),
                "shadow_log_amplitude_variance": health.get(
                    "shadow_log_amplitude_variance"),
                "shadow_normalized_change": health.get(
                    "shadow_normalized_change"),
                "shadow_phase_circular_variance": health.get(
                    "shadow_phase_circular_variance"),
                "shadow_phase_change_rms": health.get(
                    "shadow_phase_change_rms"),
                "shadow_phase_valid_subcarriers": health.get(
                    "shadow_phase_valid_subcarriers"),
                "connected": transport_connected,
                "transport_connected": transport_connected,
                "metadata_connected": metadata_fresh,
                "transport_fresh": bool(
                    health.get("transport_fresh", health.get("fresh"))),
                "measurement_fresh": measurement_fresh,
                "processor_available": bool(
                    health.get("processor_available", False)),
                "calibration_ready": calibration_ready,
                "detection_eligible": detection_eligible,
                "administratively_suspended": (
                    administrative_gate or not path_enabled),
                "fresh": measurement_fresh,
                "freshness": (
                    "suspended" if administrative_gate or not path_enabled else
                    "fresh" if measurement_fresh else
                    health.get("freshness", "cached")),
                "sample_age": health.get("sample_age"),
                "calibrated": calibrated,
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

    def _csi_score_value(self, health: dict) -> Optional[float]:
        """Return Raven's normalized CSI score without losing RuView raw energy."""
        if health.get("csi_algorithm") != "ruview_reference":
            value = health.get("motion_score")
            return float(value) if value is not None else None
        energy = health.get("ruview_motion_energy")
        threshold = health.get("ruview_presence_threshold")
        if energy is None:
            return None
        energy = max(0.0, float(energy))
        threshold = max(1e-9, float(threshold or 0.05))
        anchor = float(self._room_thresholds["csi"]["motion_enter"])
        weighted = (energy / threshold) * anchor / (1.0 - anchor)
        if not math.isfinite(weighted):
            return 1.0
        return max(0.0, min(1.0, weighted / (1.0 + weighted)))

    def _persist_receiver_rssi_signals(
            self, observation, wall_now: float,
            skip_receiver_ids=None) -> List[dict]:
        """Process ADR-018 RSSI as receiver-level motion evidence."""
        if not observation:
            return []
        skip_receiver_ids = set(skip_receiver_ids or ())
        monotonic_now = time.monotonic()
        measurements = []
        sample_times = {}
        for health in getattr(observation, "measurements", ()) or ():
            node_id = health.get("node_id")
            receiver_id = self._csi_receiver_by_node.get(node_id)
            if (not receiver_id or receiver_id in skip_receiver_ids or
                    not self._effective_measurement_path_enabled(
                        receiver_id, "rssi",
                        self._receiver_source_bssid(receiver_id)) or
                    not health.get("connected")):
                continue
            raw_rssi = health.get("rssi_dbm")
            if raw_rssi is None:
                continue
            try:
                rssi_dbm = int(raw_rssi)
                if not -127 <= rssi_dbm <= 0:
                    continue
                sample_time = health.get("sample_time")
                if sample_time is None:
                    age = health.get("sample_age")
                    if age is None:
                        continue
                    sample_time = monotonic_now - max(0.0, float(age))
                else:
                    sample_time = float(sample_time)
                if not math.isfinite(sample_time):
                    continue
            except (TypeError, ValueError, OverflowError):
                continue
            receiver = self._receiver_by_id.get(receiver_id)
            if not receiver:
                continue
            source = self._receiver_metadata_view(receiver_id)
            monitored = source["monitored_source"]
            source_bssid = self._receiver_source_bssid(receiver_id)
            radio_link_context_id = self._receiver_radio_link_context_id(
                receiver_id, source)
            source_ap = (
                self._access_point_by_bssid.get(source_bssid)
                if source_bssid else None)
            processor = self._ensure_receiver_rssi_processor(receiver_id)
            calibrated = receiver_id in self._receiver_rssi_calibrated
            started_at = self._receiver_rssi_calibration_started.setdefault(
                receiver_id, sample_time)
            calibration_seconds = float(
                receiver.get("calibration_seconds", self.calibrate_seconds))
            calibrating = (
                not calibrated and
                sample_time - started_at < calibration_seconds)
            if health.get("fresh"):
                processor.push(
                    rssi_dbm, calibrating,
                    observed_at=wall_now - max(
                        0.0, monotonic_now - sample_time),
                    elapsed_at=sample_time)
                if not calibrating and not calibrated:
                    processor.finalize_calibration()
                    calibrated = True
                    self._receiver_rssi_calibrated.add(receiver_id)
                    saved_key = self._save_calibration(
                        receiver_id, source_bssid, "rssi",
                        processor.stats.baseline, processor.noise_floor,
                        context_id=radio_link_context_id)
                    if (saved_key is not None and
                            self._calibration_restore_status.get(
                                saved_key, {}).get("status") == "stored"):
                        self._calibration_saved_values[saved_key] = (
                            processor.stats.baseline, processor.noise_floor)
            if calibrated:
                score = processor.stats.energy
            else:
                score = None
            link_id = self._measurement_link_id(
                receiver_id, source_bssid, "rssi", radio_link_context_id)
            rssi_baseline_dbm = (
                processor.stats.baseline if processor.stats.samples else None)
            rssi_deviation_db = (
                rssi_dbm - rssi_baseline_dbm
                if rssi_baseline_dbm is not None else None)
            measurements.append({
                "ts": wall_now - max(0.0, monotonic_now - sample_time),
                "link_id": link_id,
                "access_point_id": source_ap["id"] if source_ap else None,
                "access_point_name": (
                    source_ap["name"] if source_ap else
                    "Unresolved effective source" if source_bssid else ""),
                "access_point_location": (
                    source_ap["location"] if source_ap else ""),
                "bssid": source_bssid,
                "attribution_level": (
                    "effective_monitored_source"
                    if source_bssid is not None else "receiver"),
                "source_filter_mac": monitored["mac"],
                "source_resolution": monitored["resolution"],
                "source_context_id": radio_link_context_id,
                "metadata_context_id": source["source_context_id"],
                "source_metadata_freshness": source["status"],
                "receiver_channel": source["channel"],
                "protocol": "ADR-018",
                "receiver_id": receiver_id,
                "receiver_name": receiver["name"],
                "receiver_location": receiver["location"],
                "node_id": node_id,
                "signal_type": "rssi",
                "value": score,
                "baseline": None,
                "rssi_baseline_dbm": rssi_baseline_dbm,
                "rssi_deviation_db": rssi_deviation_db,
                "quality": health.get("signal_quality"),
                "metric": (
                    "motion_score"
                    if calibrated and score is not None else "raw_rssi_dbm"),
                "unit": (
                    "score (0–1)"
                    if calibrated and score is not None else "dBm"),
                "frequency_mhz": health.get("frequency_mhz"),
                "rssi_dbm": rssi_dbm,
                "noise_floor_dbm": health.get("noise_floor_dbm"),
                "connected": True,
                "fresh": bool(health.get("fresh")),
                "freshness": (
                    "fresh" if health.get("fresh") else "cached"),
                "sample_age": health.get("sample_age"),
                "calibrated": calibrated,
                "calibration_remaining": (
                    max(0.0, calibration_seconds -
                        max(0.0, sample_time - started_at))
                    if not calibrated else 0.0),
            })
            sample_times[link_id] = sample_time
        persisted = [
            row for row in measurements
            if row["fresh"] and (
                row["calibrated"] and row["value"] is not None or
                row["metric"] == "raw_rssi_dbm" and
                row["rssi_dbm"] is not None)
            and (
                row["link_id"] not in
                self._receiver_rssi_last_history_sample
                or sample_times[row["link_id"]] -
                self._receiver_rssi_last_history_sample[row["link_id"]] >=
                _RECEIVER_RSSI_HISTORY_INTERVAL_SECONDS)
        ]
        if self.store and persisted:
            inserted = self.store.log_signal_measurements(
                persisted, self._authorized_measurement_routes())
            if inserted:
                for row in persisted:
                    self._receiver_rssi_last_history_sample[row["link_id"]] = (
                        sample_times[row["link_id"]])
        return measurements

    @staticmethod
    def _measurement_link_id(receiver_id: str, bssid: Optional[str],
                             signal_type: str,
                             source_context_id: Optional[str] = None) -> str:
        identity = bssid.upper() if bssid else "receiver-level"
        context = f"|{source_context_id}" if source_context_id else ""
        return f"{receiver_id}|{identity}|{signal_type}{context}"

    def _authorized_measurement_routes(self):
        routes = set()
        for receiver_id in self._rssi_receiver_ids:
            if not self._receiver_admin_enabled(receiver_id):
                continue
            for bssid in (
                    self._monitoring_allowlist -
                    self._receiver_disabled_bssids(receiver_id)):
                ap = self._access_point_by_bssid.get(bssid)
                if (self._receiver_measurement_enabled(receiver_id, "rssi") and
                        (ap is None or self._access_point_admin_enabled(
                            ap["id"])) and
                        self._bssid_preference_enabled(receiver_id, bssid)):
                    routes.add((receiver_id, bssid, "rssi"))

        for receiver_id in self._csi_receiver_by_node.values():
            source_bssid = self._receiver_source_bssid(receiver_id)
            # ADR-018 carries both values, but each must be explicitly
            # configured and have its own enabled sensing route.
            if self._effective_measurement_path_enabled(
                    receiver_id, "csi"):
                routes.add((receiver_id, source_bssid, "csi"))
            if self._effective_measurement_path_enabled(
                    receiver_id, "rssi", source_bssid):
                routes.add((receiver_id, source_bssid, "rssi"))
        return routes

    def _record_calibration_status(self, active: bool, ts: float,
                                   reason: str = "") -> None:
        active = bool(active)
        if active == self._calibration_active:
            return
        self._calibration_active = active
        detail = (
            "Sensing calibration started" if active else
            "Sensing calibration status ended")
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
        links = {
            bssid: value for bssid, value in sample.links.items()
            if (bssid.upper() in self._monitoring_allowlist and
                self._effective_measurement_path_enabled(
                    receiver_id, "rssi", bssid))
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
            if (link["measurement"] == "rssi" and
                    receiver["type"] == "linux_wifi" and
                    receiver_id not in wanted):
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
            access_points = self._effective_access_point_inventory(config)
            by_bssid = normalize_ap_allowlist(access_points) or {}
            locations = normalize_ap_locations(access_points)
            removed_backends = []
            with self._config_lock:
                prepared_backends, prepared_interfaces, _created = (
                    self._prepare_rssi_backends(config, access_points))
                old_backends = self._rssi_backends
                self.topology_config = deepcopy(config)
                self._apply_topology_config(config)
                self._migrate_legacy_bssid_preferences()
                self._rssi_backends = prepared_backends
                self._rssi_backend_interfaces = prepared_interfaces
                self._sync_rssi_backend_inventories()
                self._sync_csi_processing_gates()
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
                self.fingerprint_manager.update_receiver_sources(
                    self._fingerprint_receiver_sources())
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
                    self._all_signal_measurements())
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
            self.snapshot.configuration_errors = self._configuration_errors()
            self.snapshot.receivers = self._receiver_statuses_for_snapshot()
            self.snapshot.sensing_links = self._configured_sensing_links()
            self.snapshot.calibration_paths = (
                self._configured_calibration_paths())
            self.snapshot.sensing_measurements = (
                self._sensing_measurement_view())
            self.snapshot.sensing_routes = self._configured_sensing_routes(
                receiver_rows=self.snapshot.receivers,
                measurement_rows=self.snapshot.sensing_measurements,
                sensing_links=self.snapshot.sensing_links)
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

    def _reset_receiver_radio_context(
        self, receiver_id: str,
            previous_node_id: Optional[int] = None) -> None:
        """Discard active DSP state when an ESP32 radio context changes."""
        node_id = self._receiver_runtime_node_id(receiver_id)
        node_ids = {value for value in (previous_node_id, node_id)
                    if value is not None}
        if node_ids and self.csi_backend:
            reset = getattr(self.csi_backend, "reset_measurement", None)
            if callable(reset):
                for previous_node_id in node_ids:
                    reset(previous_node_id)
        self._receiver_rssi_processors.pop(receiver_id, None)
        self._receiver_rssi_calibration_started.pop(receiver_id, None)
        self._receiver_rssi_calibrated.discard(receiver_id)
        self._receiver_rssi_last_history_sample = {
            link_id: sample_time
            for link_id, sample_time
            in self._receiver_rssi_last_history_sample.items()
            if not link_id.startswith(f"{receiver_id}|")
        }
        self._last_csi_measurements = [
            row for row in self._last_csi_measurements
            if row.get("receiver_id") != receiver_id]
        self._last_receiver_rssi_measurements = [
            row for row in self._last_receiver_rssi_measurements
            if row.get("receiver_id") != receiver_id]
        self._calibration_loaded_paths = {
            key for key in self._calibration_loaded_paths
            if key[0] != receiver_id
        }
        migration_pending = getattr(
            self, "_calibration_migration_pending", {})
        self._calibration_migration_pending = {
            key: record for key, record in migration_pending.items()
            if key[0] != receiver_id
        }
        for key in list(self._calibration_saved_values):
            if key[0] == receiver_id:
                self._calibration_saved_values.pop(key, None)
        for previous_node_id in node_ids:
            self.motion_confirmation.invalidate_path(
                "csi", f"{previous_node_id}|receiver-level",
                "ESP32 radio metadata changed; fresh evidence is required")
        self.motion_confirmation.invalidate_path(
            "rssi", f"{receiver_id}|receiver-level",
            "ESP32 radio metadata changed; fresh evidence is required")

    def _request_metadata_for_csi_reconnect(self, observation) -> set:
        if observation is None:
            return set()
        transitioned = set()
        for row in getattr(observation, "measurements", ()) or ():
            receiver_id = self._csi_receiver_by_node.get(row.get("node_id"))
            if not receiver_id:
                continue
            receiver = self._receiver_by_id.get(receiver_id, {})
            if not row.get("connected"):
                metadata = self._receiver_metadata_view(receiver_id)
                administratively_suspended = (
                    not self._receiver_csi_enabled(receiver_id) or
                    self._receiver_csi_processing_suspended(receiver_id))
                if (administratively_suspended and
                        metadata.get("metadata_freshness") == "fresh"):
                    # A stale CSI measurement is not a receiver disconnect
                    # while an administrative gate is closed. Fresh metadata
                    # remains independent evidence of receiver communication.
                    continue
            can_confirm_source = bool(management_address(receiver))
            reachable = bool(row.get("connected"))
            was_reachable = self._receiver_csi_reachable.get(receiver_id)
            self._receiver_csi_reachable[receiver_id] = reachable
            if was_reachable is True and not reachable:
                if (can_confirm_source and receiver_id not in
                        self._receiver_metadata_transition_pending):
                    self._receiver_metadata_transition_generation[receiver_id] = (
                        self._receiver_metadata_transition_generation.get(
                            receiver_id, 0) + 1)
                    self._receiver_metadata_transition_pending.add(receiver_id)
                else:
                    self._receiver_metadata_transition_pending.discard(
                        receiver_id)
                if can_confirm_source:
                    transitioned.add(receiver_id)
                self._reset_receiver_radio_context(receiver_id)
                self.fingerprint_manager.update_receiver_sources(
                    self._fingerprint_receiver_sources())
            elif reachable and was_reachable is not True:
                if was_reachable is False and can_confirm_source:
                    if receiver_id not in self._receiver_metadata_transition_pending:
                        self._receiver_metadata_transition_generation[receiver_id] = (
                            self._receiver_metadata_transition_generation.get(
                                receiver_id, 0) + 1)
                        self._receiver_metadata_transition_pending.add(
                            receiver_id)
                    transitioned.add(receiver_id)
                    self._reset_receiver_radio_context(receiver_id)
                    self.fingerprint_manager.update_receiver_sources(
                        self._fingerprint_receiver_sources())
                elif was_reachable is False:
                    self._receiver_metadata_transition_pending.discard(
                        receiver_id)
                    self._restore_persisted_calibrations({receiver_id})
                    self.fingerprint_manager.update_receiver_sources(
                        self._fingerprint_receiver_sources())
                if receiver_id in self._receiver_metadata_transition_pending:
                    transitioned.add(receiver_id)
                if can_confirm_source:
                    self._receiver_metadata_poller.request_refresh(receiver_id)
        return transitioned

    def _apply_receiver_metadata_updates(self) -> None:
        updates = []
        while True:
            try:
                updates.append(self._metadata_updates.get_nowait())
            except queue.Empty:
                break
        if not updates:
            return

        with self._config_lock:
            previous_identity_statuses = deepcopy(
                self._receiver_identity_statuses)
            self._refresh_csi_identity_bindings()
            changed = (
                previous_identity_statuses !=
                self._receiver_identity_statuses)
            for receiver_id, state in updates:
                receiver = self._receiver_by_id.get(receiver_id)
                if not receiver or receiver.get("type") != "esp32_csi":
                    continue
                view = self._receiver_metadata_view(receiver_id)
                context_id = view.get("source_context_id")
                status = view.get("metadata_freshness", "unavailable")
                previous = self._receiver_metadata_contexts.get(receiver_id)
                previous_status = self._receiver_metadata_statuses.get(
                    receiver_id)
                context_changed = (
                    previous != context_id and
                    (previous is not None or context_id is not None))
                freshness_changed = (
                    previous_status is not None and
                    previous_status != status)
                transition_pending = (
                    receiver_id in
                    self._receiver_metadata_transition_pending)
                transition_confirmed = transition_pending and status == "fresh"
                new_context_transition = (
                    previous is not None and context_id != previous and
                    status == "fresh" and not transition_pending)
                if (context_changed or freshness_changed or
                        transition_confirmed):
                    self._reset_receiver_radio_context(receiver_id)
                if transition_confirmed:
                    self._receiver_metadata_transition_pending.discard(
                        receiver_id)
                elif new_context_transition:
                    self._receiver_metadata_transition_generation[
                        receiver_id] = (
                            self._receiver_metadata_transition_generation.get(
                                receiver_id, 0) + 1)
                    self._receiver_metadata_transition_pending.add(receiver_id)
                if ((context_changed or freshness_changed or
                     transition_confirmed) and
                        receiver_id not in
                        self._receiver_metadata_transition_pending):
                    self._restore_persisted_calibrations({receiver_id})
                self._receiver_metadata_contexts[receiver_id] = context_id
                self._receiver_metadata_statuses[receiver_id] = status
                changed = True

            if changed:
                self._sync_csi_processing_gates()
                self.fingerprint_manager.update_receiver_sources(
                    self._fingerprint_receiver_sources())
                self.snapshot.receivers = self._configured_receivers()
                self.snapshot.sensing_links = self._configured_sensing_links()
                self.snapshot.calibration_paths = (
                    self._configured_calibration_paths())
                self.snapshot.sensing_measurements = (
                    self._sensing_measurement_view())
        if changed:
            self._broadcast_snapshot()

    def _apply_csi_identity_quarantine(self, observation) -> bool:
        if not self._dynamic_csi_identity or observation is None:
            return False
        quarantined = set(
            getattr(observation, "quarantined_receivers", ()) or ())
        new_quarantined = quarantined - self._receiver_identity_quarantined
        if not new_quarantined:
            return False
        self._receiver_identity_quarantined.update(new_quarantined)
        saver = getattr(
            self.sensing_settings_store, "save_receiver_binding", None)
        for receiver_id in new_quarantined:
            binding = self._receiver_identity_bindings.get(receiver_id)
            if binding is None:
                continue
            quarantined_binding = {**binding, "quarantined": True}
            self._receiver_identity_bindings[receiver_id] = quarantined_binding
            if callable(saver):
                try:
                    saver(
                        receiver_id, binding["node_id"], binding["endpoint_key"],
                        quarantined=True)
                except OSError:
                    pass
        self._refresh_csi_identity_bindings()
        return True

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        self._t_start = time.time()
        self._receiver_metadata_poller.start()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2.0)
        self._receiver_metadata_poller.stop()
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
            if not self._effective_measurement_path_enabled(
                    row.get("receiver_id"), row.get("signal_type", "rssi"),
                    row.get("bssid")):
                continue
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
        receiver_rssi_rows = []
        for row in self._last_receiver_rssi_measurements:
            if not self._effective_measurement_path_enabled(
                    row.get("receiver_id"), row.get("signal_type", "rssi"),
                    row.get("bssid")):
                continue
            current = dict(row)
            try:
                timestamp = float(current["ts"])
            except (KeyError, TypeError, ValueError, OverflowError):
                receiver_rssi_rows.append(current)
                continue
            if math.isfinite(timestamp):
                age = max(0.0, now - timestamp)
                current["sample_age"] = age
                if age > _RSSI_STALE_AFTER_SECONDS:
                    current["fresh"] = False
                    current["freshness"] = "stale"
            receiver_rssi_rows.append(current)
        csi_rows = [
            dict(row) for row in self._last_csi_measurements
            if (self._effective_measurement_path_enabled(
                    row.get("receiver_id"), "csi") or
                row.get("administratively_suspended"))
        ]
        return rssi_rows + receiver_rssi_rows + csi_rows

    def _all_signal_measurements(self) -> List[dict]:
        return self._sensing_measurement_view()

    def get_snapshot(self) -> dict:
        with self._lock:
            self.snapshot.access_points = self._configured_access_points()
            self.snapshot.configuration_errors = self._configuration_errors()
            self.snapshot.receivers = self._receiver_statuses_for_snapshot()
            self.snapshot.sensing_links = self._configured_sensing_links()
            self.snapshot.calibration_paths = self._configured_calibration_paths()
            self.snapshot.calibration_errors = [
                dict(row) for row in self._calibration_errors]
            self.snapshot.motion_thresholds = self._motion_threshold_view(
                self.snapshot.sensing_mode,
                self.snapshot.active_technology,
                self.snapshot.configured_sensing_mode)
            self.snapshot.sensing_measurements = (
                self._sensing_measurement_view())
            self.snapshot.sensing_routes = self._configured_sensing_routes(
                receiver_rows=self.snapshot.receivers,
                measurement_rows=self.snapshot.sensing_measurements,
                sensing_links=self.snapshot.sensing_links)
            return self.snapshot.to_dict()

    def export_calibrations(self) -> dict:
        """Export persisted and currently live calibration, never history."""
        with self._config_lock:
            if self.sensing_settings_store:
                payload = self.sensing_settings_store.export_calibrations()
            else:
                payload = {
                    "format": CALIBRATION_EXPORT_FORMAT,
                    "version": CALIBRATION_EXPORT_VERSION,
                    "calibration_identity_schema_version": (
                        CALIBRATION_IDENTITY_SCHEMA_VERSION),
                    "calibrations": [],
                }
            records = {
                SensingSettingsStore._calibration_key(row): row
                for row in payload["calibrations"]
            }
            export_live = getattr(
                self.csi_backend, "export_calibration_records", None)
            if callable(export_live):
                for node_id, processor_record in export_live().items():
                    receiver_id = self._csi_receiver_by_node.get(node_id)
                    if not receiver_id:
                        raise ValueError(
                            "live CSI calibration has no stable receiver binding")
                    source = self._receiver_metadata_view(receiver_id)
                    source_bssid = self._receiver_source_bssid(receiver_id)
                    context_id = self._receiver_radio_link_context_id(
                        receiver_id, source)
                    if (source.get("metadata_freshness") != "fresh" or
                            context_id is None):
                        raise ValueError(
                            "live CSI calibration radio context is unavailable")
                    calibration_context = dict(
                        processor_record.get("calibration_context") or {})
                    calibration_context["radio_channel"] = source.get("channel")
                    calibration_context["stable_receiver_id"] = receiver_id
                    calibration_context["runtime_node_id"] = node_id
                    calibration_context["effective_filter_mac"] = source_bssid
                    record = {
                        "receiver_id": receiver_id,
                        "bssid": source_bssid,
                        "measurement": "csi",
                        "context_id": context_id,
                        "radio_context_schema_version": (
                            RADIO_CONTEXT_SCHEMA_CURRENT),
                        **processor_record,
                        "calibration_context": calibration_context,
                    }
                    normalized, error = (
                        SensingSettingsStore._normalize_calibration_record(
                            record))
                    if error:
                        raise ValueError(
                            f"live calibration cannot be exported: {error}")
                    records[SensingSettingsStore._calibration_key(
                        normalized)] = normalized
            payload["calibrations"] = sorted(
                records.values(),
                key=SensingSettingsStore._calibration_sort_key)
            if self.sensing_settings_store:
                # Run the same strict schema checks used by import before
                # returning a backup that could not later be restored.
                payload = (
                    self.sensing_settings_store.validate_calibration_export(
                        payload))
            return payload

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
            self._apply_receiver_metadata_updates()
            if self.store:
                self.store.prune_if_due(tick)
            sample = None
            csi_observation = None
            rssi_samples = {}
            transition_sample_receiver_ids = set()
            self._rssi_fresh_bssids = set()
            with self._config_lock:
                self._sync_csi_processing_gates()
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
                        diagnostic_unavailable = (
                            "csi" in self._diagnostic_unavailable)
                        pending_nodes = (
                            set() if diagnostic_unavailable else
                            self._pending_csi_calibration_restore_nodes())
                        freeze(
                            diagnostic_unavailable or bool(pending_nodes),
                            reason=(
                                "diagnostic_unavailable"
                                if diagnostic_unavailable else
                                "awaiting_saved_calibration_compatibility"
                                if pending_nodes else None),
                            node_ids=None if diagnostic_unavailable else
                            pending_nodes)
                    try:
                        csi_observation = self.csi_backend.read()
                    except Exception:
                        csi_observation = None
                    self._record_csi_backend_lifecycle_events()
                    self._apply_csi_identity_quarantine(csi_observation)
                    transition_sample_receiver_ids = (
                        self._request_metadata_for_csi_reconnect(
                            csi_observation))
                    self._restore_persisted_calibrations(
                        observation=csi_observation)
                    self._complete_csi_context_schema_updates(
                        csi_observation,
                        transition_sample_receiver_ids)
                    self._sync_csi_calibration_restore_status()
                    self._last_csi_measurements = self._persist_csi_signals(
                        csi_observation, time.time(),
                        transition_sample_receiver_ids)
                    self._last_receiver_rssi_measurements = (
                        self._persist_receiver_rssi_signals(
                            csi_observation, time.time(),
                            transition_sample_receiver_ids))
                    export_records = getattr(
                        self.csi_backend, "export_calibration_records", None)
                    if callable(export_records):
                        for node_id, processor_record in (
                                export_records().items()):
                            receiver_id = self._csi_receiver_by_node.get(node_id)
                            if (not receiver_id or
                                    receiver_id in transition_sample_receiver_ids):
                                continue
                            source = self._receiver_metadata_view(receiver_id)
                            source_bssid = self._receiver_source_bssid(receiver_id)
                            context_id = self._receiver_radio_link_context_id(
                                receiver_id, source)
                            if (source.get("metadata_freshness") != "fresh" or
                                    source_bssid is None or context_id is None):
                                self._set_calibration_restore_status(
                                    (receiver_id, source_bssid, "csi"),
                                    "waiting_for_context",
                                    "fresh_radio_context_required")
                                continue
                            calibration_context = dict(
                                processor_record.get(
                                    "calibration_context") or {})
                            calibration_context["radio_channel"] = (
                                source.get("channel"))
                            calibration_context["stable_receiver_id"] = (
                                receiver_id)
                            calibration_context["runtime_node_id"] = node_id
                            calibration_context["effective_filter_mac"] = (
                                source_bssid)
                            record = {
                                "receiver_id": receiver_id,
                                "bssid": source_bssid,
                                "measurement": "csi",
                                "context_id": context_id,
                                "radio_context_schema_version": (
                                    RADIO_CONTEXT_SCHEMA_CURRENT),
                                **processor_record,
                                "calibration_context": calibration_context,
                            }
                            key = SensingSettingsStore._calibration_key(record)
                            if not self._can_persist_csi_calibration(key):
                                continue
                            try:
                                signature = json.dumps(
                                    record, sort_keys=True,
                                    separators=(",", ":"), allow_nan=False)
                            except (TypeError, ValueError):
                                signature = None
                            previous = self._calibration_saved_values.get(key)
                            if signature is not None and previous != signature:
                                self._save_processor_calibration(record)
                                if (self._calibration_restore_status.get(
                                        key, {}).get("status") == "stored"):
                                    self._calibration_saved_values[key] = (
                                        signature)
                                    mark = getattr(
                                        self.csi_backend,
                                        "mark_calibration_persisted", None)
                                    if callable(mark):
                                        mark(node_id)
                                else:
                                    fail = getattr(
                                        self.csi_backend,
                                        "mark_calibration_persistence_failed",
                                        None)
                                    if callable(fail):
                                        fail(node_id, "settings_write_failed")
                    else:
                        export_calibrations = getattr(
                            self.csi_backend, "export_calibrations", None)
                        if callable(export_calibrations):
                            for node_id, noise_floor in (
                                    export_calibrations().items()):
                                receiver_id = self._csi_receiver_by_node.get(
                                    node_id)
                                if (not receiver_id or
                                        receiver_id in
                                        transition_sample_receiver_ids):
                                    continue
                                source = self._receiver_metadata_view(
                                    receiver_id)
                                source_bssid = self._receiver_source_bssid(
                                    receiver_id)
                                context_id = (
                                    self._receiver_radio_link_context_id(
                                        receiver_id, source))
                                algorithm = self._receiver_by_id.get(
                                    receiver_id, {}).get(
                                        "csi_algorithm", "ravenscope")
                                record = {
                                    "receiver_id": receiver_id,
                                    "bssid": source_bssid,
                                    "measurement": "csi",
                                    "algorithm": algorithm,
                                    "algorithm_version": (
                                        CALIBRATION_ALGORITHM_VERSIONS.get(
                                            algorithm)),
                                    "baseline": noise_floor,
                                    "noise_floor": noise_floor,
                                    "context_id": context_id,
                                }
                                if context_id is not None:
                                    record["radio_context_schema_version"] = (
                                        RADIO_CONTEXT_SCHEMA_CURRENT)
                                key = SensingSettingsStore._calibration_key(
                                    record)
                                previous = self._calibration_saved_values.get(
                                    key)
                                if (previous is None or
                                        abs(previous - noise_floor) >= max(
                                            0.00001, abs(previous) * 0.002)):
                                    saved_key = self._save_calibration(
                                        receiver_id, source_bssid, "csi",
                                        noise_floor, noise_floor,
                                        context_id=context_id)
                                    if (saved_key is not None and
                                            self._calibration_restore_status.get(
                                                saved_key, {}).get(
                                                    "status") == "stored"):
                                        self._calibration_saved_values[
                                            saved_key] = noise_floor
                else:
                    self._last_csi_measurements = []
                    self._last_receiver_rssi_measurements = []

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
            linux_rssi_sample = bool(active_rssi_bssids)
            if not linux_rssi_sample:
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

            receiver_rssi_rows = [
                row for row in self._last_receiver_rssi_measurements
                if self._receiver_rssi_enabled(row.get("receiver_id"))
            ]
            connected_receiver_rssi = [
                row for row in receiver_rssi_rows
                if row.get("connected") and
                (row.get("sample_age") is None or
                 row.get("sample_age") <= _RSSI_STALE_AFTER_SECONDS)
            ]
            fresh_receiver_rssi = [
                row for row in connected_receiver_rssi if row.get("fresh")]
            calibrated_receiver_rssi = [
                row for row in connected_receiver_rssi
                if row.get("calibrated") and row.get("value") is not None]
            receiver_rssi_scores = [
                float(row["value"]) for row in calibrated_receiver_rssi
            ]
            receiver_rssi_quality = [
                float(row["quality"]) for row in connected_receiver_rssi
                if row.get("quality") is not None]
            valid_rssi_sample = bool(linux_rssi_sample or connected_receiver_rssi)

            rssi_quality = None
            rssi_calibration_remaining = 0.0
            rssi_usable_bssids = set()
            if linux_rssi_sample:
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
            quality_values = (
                ([rssi_quality] if rssi_quality is not None else []) +
                receiver_rssi_quality)
            if quality_values:
                rssi_quality = sum(quality_values) / len(quality_values)
            receiver_rssi_calibration_remaining = max(
                (row.get("calibration_remaining", 0.0)
                 for row in connected_receiver_rssi
                 if not row.get("calibrated")), default=0.0)
            rssi_calibration_remaining = max(
                rssi_calibration_remaining,
                receiver_rssi_calibration_remaining)
            rssi_calibrated = bool(
                rssi_usable_bssids or calibrated_receiver_rssi)
            rssi_motion_scores = list(receiver_rssi_scores)
            if rssi_energy is not None:
                rssi_motion_scores.append(float(rssi_energy))
            rssi_motion_score = max(rssi_motion_scores, default=None)
            rssi_connected = bool(linux_rssi_sample or connected_receiver_rssi)
            rssi_fresh = bool(
                self._rssi_fresh_bssids or fresh_receiver_rssi)
            configured_rssi_paths = self._configured_technology_state()["rssi"]
            rssi_health = {
                "connection": "connected" if rssi_connected else "disconnected",
                "configured": configured_rssi_paths,
                "receiver_id": self._rssi_receiver_id,
                "connected": rssi_connected,
                "freshness": (
                    "fresh" if rssi_fresh else
                    "cached" if rssi_connected else
                    "stale" if self.procs else "unavailable"),
                "sample_age": (
                    round(max(
                        [max(0.0, now_wall -
                             self.procs[bssid].stats.last_observed_at)
                         for bssid in active_rssi_bssids] +
                        [float(row.get("sample_age") or 0.0)
                         for row in connected_receiver_rssi]), 3)
                    if active_rssi_bssids or connected_receiver_rssi else None),
                "fresh_observations": (
                    len(self._rssi_fresh_bssids) + len(fresh_receiver_rssi)),
                "active_links": (
                    len(active_rssi_bssids) + len(connected_receiver_rssi)),
                "signal_quality": (round(rssi_quality, 3)
                                   if rssi_quality is not None else None),
                "calibrated": rssi_calibrated,
                "calibration_state": (
                    "ready" if rssi_calibrated else
                    "calibrating" if rssi_connected else "unavailable"),
                "calibrated_links": (
                    len(rssi_usable_bssids) + len(calibrated_receiver_rssi)),
                "calibrating_links": (
                    (len(active_rssi_bssids) - len(rssi_usable_bssids) +
                     len(connected_receiver_rssi) -
                     len(calibrated_receiver_rssi))
                    if rssi_connected else 0),
                "calibration_remaining": round(
                    rssi_calibration_remaining, 2),
                "motion_score": (
                    round(rssi_motion_score, 4)
                    if rssi_motion_score is not None else None),
                "receiver_health": [
                    {
                        "receiver_id": row.get("receiver_id"),
                        "node_id": row.get("node_id"),
                        "connected": row.get("connected", False),
                        "fresh": row.get("fresh", False),
                        "freshness": row.get("freshness", "unavailable"),
                        "sample_age": row.get("sample_age"),
                        "calibrated": row.get("calibrated", False),
                        "motion_score": row.get("value"),
                        "signal_quality": row.get("quality"),
                        "rssi_dbm": row.get("rssi_dbm"),
                        "rssi_baseline_dbm": row.get("rssi_baseline_dbm"),
                        "rssi_deviation_db": row.get("rssi_deviation_db"),
                    }
                    for row in receiver_rssi_rows
                ],
            }
            expected_node_ids = {
                node_id for node_id, receiver_id
                in self._csi_receiver_by_node.items()
                if receiver_id in self._configured_csi_receiver_ids
            }
            observation_rows = (
                getattr(csi_observation, "measurements", ()) or ()
                if csi_observation else ())
            if transition_sample_receiver_ids:
                observation_rows = [
                    row for row in observation_rows
                    if self._csi_receiver_by_node.get(row.get("node_id"))
                    not in transition_sample_receiver_ids
                ]
            nodes_by_id = {
                node_id: [
                    row for row in observation_rows
                    if row.get("node_id") == node_id
                ]
                for node_id in expected_node_ids
            }
            expected_nodes = []
            for node_id, rows in nodes_by_id.items():
                receiver_id = self._csi_receiver_by_node.get(node_id)
                connected_rows = [row for row in rows if row.get("connected")]
                calibrated_rows = [
                    row for row in connected_rows if row.get("calibrated")]
                detection_rows = [
                    row for row in connected_rows
                    if row.get(
                        "detection_eligible",
                        row.get("fresh") and row.get("calibrated"))]
                administrative_suspension = bool(
                    receiver_id and
                    self._receiver_csi_processing_suspended(receiver_id))
                metadata_communicating = bool(
                    receiver_id and
                    self._receiver_metadata_view(receiver_id).get(
                        "metadata_freshness") == "fresh")
                latest_row = max(
                    connected_rows,
                    key=lambda row: row.get("sample_time") or 0,
                    default={})
                expected_nodes.append({
                    "node_id": node_id,
                    "receiver_id": receiver_id,
                    "frequency_mhz": latest_row.get("frequency_mhz"),
                    "csi_algorithm": latest_row.get(
                        "csi_algorithm", "ravenscope"),
                    "ruview_motion_energy": latest_row.get(
                        "ruview_motion_energy"),
                    "ruview_presence_threshold": latest_row.get(
                        "ruview_presence_threshold"),
                    "ruview_presence_detected": latest_row.get(
                        "ruview_presence_detected"),
                    "ruview_baseline_calibrated": latest_row.get(
                        "ruview_baseline_calibrated"),
                    "ruview_calibration_frames": latest_row.get(
                        "ruview_calibration_frames"),
                    "ruview_calibration_frames_remaining": latest_row.get(
                        "ruview_calibration_frames_remaining"),
                    "ruview_calibration_mean": latest_row.get(
                        "ruview_calibration_mean"),
                    "ruview_calibration_sigma": latest_row.get(
                        "ruview_calibration_sigma"),
                    "calibration_persistence_status": latest_row.get(
                        "calibration_persistence_status"),
                    "calibration_persistence_reason": latest_row.get(
                        "calibration_persistence_reason"),
                    "calibration_progress_status": latest_row.get(
                        "calibration_progress_status"),
                    "calibration_samples": latest_row.get(
                        "calibration_samples"),
                    "calibration_required_samples": latest_row.get(
                        "calibration_required_samples"),
                    "calibration_samples_remaining": latest_row.get(
                        "calibration_samples_remaining"),
                    "calibration_observation_remaining": latest_row.get(
                        "calibration_observation_remaining"),
                    "calibration_waiting_for": latest_row.get(
                        "calibration_waiting_for"),
                    "calibration_blocker_reason": latest_row.get(
                        "calibration_blocker_reason"),
                    "ruview_top_k_indices": latest_row.get(
                        "ruview_top_k_indices"),
                    "ruview_top_k_variances": latest_row.get(
                        "ruview_top_k_variances"),
                    "ruview_primary_subcarrier": latest_row.get(
                        "ruview_primary_subcarrier"),
                    "ruview_primary_variance": latest_row.get(
                        "ruview_primary_variance"),
                    "ruview_phase_window_count": latest_row.get(
                        "ruview_phase_window_count"),
                    "ruview_input_fidelity": latest_row.get(
                        "ruview_input_fidelity"),
                    "ruview_sanitized_input_frames": latest_row.get(
                        "ruview_sanitized_input_frames"),
                    "rssi_dbm": latest_row.get("rssi_dbm"),
                    "noise_floor_dbm": latest_row.get("noise_floor_dbm"),
                    "antennas": latest_row.get("antennas"),
                    "previous_antennas": latest_row.get("previous_antennas"),
                    "previous_subcarriers": latest_row.get(
                        "previous_subcarriers"),
                    "previous_frequency_mhz": latest_row.get(
                        "previous_frequency_mhz"),
                    "previous_ppdu_type": latest_row.get("previous_ppdu_type"),
                    "previous_frame_flags": latest_row.get(
                        "previous_frame_flags"),
                    "comparison_shape_changed": latest_row.get(
                        "comparison_shape_changed"),
                    "comparison_metadata_changed": latest_row.get(
                        "comparison_metadata_changed"),
                    "comparison_change_fields": latest_row.get(
                        "comparison_change_fields"),
                    "ppdu_type": latest_row.get("ppdu_type"),
                    "frame_sequence": latest_row.get("frame_sequence"),
                    "frequency_change_count": latest_row.get(
                        "frequency_change_count", 0),
                    "last_frequency_change_from_mhz": latest_row.get(
                        "last_frequency_change_from_mhz"),
                    "last_frequency_change_to_mhz": latest_row.get(
                        "last_frequency_change_to_mhz"),
                    "last_frequency_change_sequence": latest_row.get(
                        "last_frequency_change_sequence"),
                    "frame_flags": latest_row.get("frame_flags"),
                    "last_sequence_advance": latest_row.get(
                        "last_sequence_advance"),
                    "sequence_gap_events": latest_row.get(
                        "sequence_gap_events", 0),
                    "sequence_missing_frames": latest_row.get(
                        "sequence_missing_frames", 0),
                    "log_amplitude_delta": latest_row.get(
                        "log_amplitude_delta"),
                    "log_amplitude_delta_p10": latest_row.get(
                        "log_amplitude_delta_p10"),
                    "log_amplitude_delta_p90": latest_row.get(
                        "log_amplitude_delta_p90"),
                    "log_amplitude_delta_max": latest_row.get(
                        "log_amplitude_delta_max"),
                    "calibration_noise_floor": latest_row.get(
                        "calibration_noise_floor"),
                    "motion_delta_threshold": latest_row.get(
                        "motion_delta_threshold"),
                    "motion_delta_saturation": latest_row.get(
                        "motion_delta_saturation"),
                    "shadow_history_frames": latest_row.get(
                        "shadow_history_frames"),
                    "shadow_log_amplitude_variance": latest_row.get(
                        "shadow_log_amplitude_variance"),
                    "shadow_normalized_change": latest_row.get(
                        "shadow_normalized_change"),
                    "shadow_phase_circular_variance": latest_row.get(
                        "shadow_phase_circular_variance"),
                    "shadow_phase_change_rms": latest_row.get(
                        "shadow_phase_change_rms"),
                    "shadow_phase_valid_subcarriers": latest_row.get(
                        "shadow_phase_valid_subcarriers"),
                    "connected": bool(connected_rows),
                    "transport_connected": bool(connected_rows),
                    "metadata_connected": metadata_communicating,
                    "transport_fresh": any(
                        row.get("transport_fresh", row.get("fresh"))
                        for row in connected_rows),
                    "measurement_fresh": any(
                        row.get(
                            "measurement_fresh", row.get("fresh"))
                        for row in connected_rows),
                    "fresh": any(
                        row.get(
                            "measurement_fresh", row.get("fresh"))
                        for row in connected_rows),
                    "freshness": (
                        "suspended" if administrative_suspension else
                        "fresh" if any(
                            row.get(
                                "measurement_fresh", row.get("fresh"))
                            for row in connected_rows) else
                        "cached" if connected_rows else
                        "stale" if rows else "unavailable"),
                    "calibrated": bool(calibrated_rows),
                    "calibration_ready": any(
                        row.get(
                            "calibration_ready", row.get("calibrated"))
                        for row in rows),
                    "processor_available": any(
                        row.get("processor_available") for row in rows),
                    "administratively_suspended": administrative_suspension,
                    "detection_eligible": bool(detection_rows),
                    "motion_score": max(
                        (score for row in detection_rows
                         if (score := self._csi_score_value(row)) is not None),
                        default=None),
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
            configured_csi_count = len(self._configured_csi_receiver_ids)
            csi_connected = bool(configured_csi_count) and (
                len(expected_node_ids) == configured_csi_count and
                csi_connected_count == configured_csi_count)
            csi_calibrated = csi_connected and all(
                node.get("calibrated") for node in expected_nodes)
            csi_scores = [
                node["motion_score"] for node in expected_nodes
                if node.get("detection_eligible") and
                node.get("motion_score") is not None]
            csi_measurement_fresh = any(
                node.get("measurement_fresh") for node in expected_nodes)
            csi_administratively_suspended = any(
                node.get("administratively_suspended")
                for node in expected_nodes)
            csi_qualities = [
                node["signal_quality"] for node in expected_nodes
                if node.get("connected") and node.get("signal_quality") is not None]
            csi_age_values = [
                node["sample_age"] for node in expected_nodes
                if node.get("connected") and node.get("sample_age") is not None]
            csi_calibration_remaining = max(
                (node.get("calibration_remaining", 0.0)
                 for node in expected_nodes), default=0.0)
            identity_statuses = [
                self._receiver_identity_view(receiver_id)
                for receiver_id in self._configured_csi_receiver_ids
            ]
            identity_conflict = any(
                item.get("status") in (
                    "conflict", "reconciliation_required",
                    "expected_id_mismatch", "packet_mismatch")
                for item in identity_statuses)
            if not configured_csi_count:
                csi_connection = "unconfigured"
            elif identity_conflict:
                csi_connection = "identity_conflict"
            elif len(expected_node_ids) < configured_csi_count:
                csi_connection = "identity_pending"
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
                "configured": bool(configured_csi_count),
                "connected": csi_connected,
                "fresh": csi_measurement_fresh,
                "transport_fresh": bool(
                    csi_observation and getattr(
                        csi_observation, "transport_fresh", csi_observation.fresh)),
                "measurement_fresh": csi_measurement_fresh,
                "freshness": (
                    "fresh" if csi_measurement_fresh else
                    "suspended" if csi_administratively_suspended else
                    "cached" if csi_connected else
                    "stale" if expected_node_ids else "unavailable"),
                "fresh_observations": sum(
                    bool(node.get("measurement_fresh"))
                    for node in expected_nodes),
                "signal_quality": (
                    round(sum(csi_qualities) / len(csi_qualities), 3)
                    if csi_qualities else None),
                "calibrated": csi_calibrated,
                "calibration_ready": bool(expected_nodes) and all(
                    node.get("calibration_ready") for node in expected_nodes),
                "calibration_state": (
                    "suspended" if csi_administratively_suspended else
                    "ready" if csi_calibrated else
                    "calibrating" if csi_connected else csi_connection),
                "administratively_suspended": (
                    csi_administratively_suspended),
                "calibration_remaining": round(
                    csi_calibration_remaining, 2),
                "motion_score": round(max(csi_scores), 4) if csi_scores else None,
                "sample_age": round(max(csi_age_values), 3)
                if csi_age_values else None,
                "node_count": csi_connected_count,
                "configured_nodes": configured_csi_count,
                "bound_nodes": len(expected_node_ids),
                "receiver_identities": [
                    {
                        "receiver_id": receiver_id,
                        **self._receiver_identity_view(receiver_id),
                    }
                    for receiver_id in self._configured_csi_receiver_ids
                ],
                "receiver_health": expected_nodes,
                "calibration_diagnostics": [
                    {
                        **self._calibration_restore_diagnostic(receiver_id),
                        **{
                            name: expected_node.get(name)
                            for name in (
                                "calibration_progress_status",
                                "calibration_samples",
                                "calibration_required_samples",
                                "calibration_samples_remaining",
                                "calibration_observation_remaining",
                                "calibration_waiting_for",
                                "calibration_blocker_reason",
                            )
                        },
                    }
                    for receiver_id in self._configured_csi_receiver_ids
                    for expected_node in [
                        next(
                            (node for node in expected_nodes
                             if node.get("receiver_id") == receiver_id), {})
                    ]
                ],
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
                "identity_mismatch_packets": (
                    getattr(csi_observation, "identity_mismatch_packets", 0)
                    if csi_observation else 0),
                "identity_mismatch_counts": (
                    dict(getattr(
                        csi_observation, "identity_mismatch_counts", {}) or {})
                    if csi_observation else {}),
                "quarantined_receivers": (
                    list(getattr(
                        csi_observation, "quarantined_receivers", ()) or ())
                    if csi_observation else []),
                "unbound_receiver_packets": (
                    getattr(csi_observation, "unbound_receiver_packets", 0)
                    if csi_observation else 0),
                "source_mac_diagnostics": (
                    getattr(csi_observation, "source_mac_diagnostics", {})
                    if csi_observation else {}),
                "source_mac_diagnostic_packets": (
                    getattr(
                        csi_observation, "source_mac_diagnostic_packets", 0)
                    if csi_observation else 0),
                "malformed_source_mac_diagnostics": (
                    getattr(
                        csi_observation,
                        "malformed_source_mac_diagnostics", 0)
                    if csi_observation else 0),
                "rejected_source_mac_diagnostics": (
                    getattr(
                        csi_observation,
                        "rejected_source_mac_diagnostics", 0)
                    if csi_observation else 0),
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
                energy_override = (
                    (lambda rssi: max(
                        rssi, max(receiver_rssi_scores, default=0.0)))
                    if ready else None)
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
                        max(rssi, max(receiver_rssi_scores, default=0.0)),
                        max(csi_scores, default=0.0)))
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
                    energy_override = (
                        (lambda rssi: max(
                            rssi, max(receiver_rssi_scores, default=0.0)))
                        if ready else None)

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
                    self._all_signal_measurements(),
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
                        row.get("node_id") in expected_node_ids and
                        row.get("fresh") and row.get("calibrated")
                        for row in observation_rows)
                    advance_state = (
                        bool(self._rssi_fresh_bssids or fresh_receiver_rssi)
                        if mode == "rssi" else
                        fresh_csi
                        if mode == "csi" else
                        bool(self._rssi_fresh_bssids or
                             fresh_receiver_rssi or fresh_csi))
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
                        (sample.ts
                         if sample is not None and valid_rssi_sample else tick),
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
        self._last_detection_update_advanced = False
        active_sensors = (
            {active_technology}
            if requested == "fallback" and active_technology in ("rssi", "csi")
            else {"rssi", "csi"} if requested == "hybrid"
            else {requested} if requested in ("rssi", "csi")
            else set())
        selected_measurements = [
            row for row in (
                self._all_signal_measurements())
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
            self.snapshot.receivers = self._receiver_measurement_statuses(
                configured_mode=requested,
                active_sensors=active_sensors if status == "ready" else set(),
                technology_ready={
                    technology: bool(
                        sensor_health.get(technology, {}).get("connected") and
                        sensor_health.get(technology, {}).get("calibrated"))
                    for technology in ("rssi", "csi")
                },
                detection_update_advanced=False)
            self.snapshot.calibration_paths = (
                self._configured_calibration_paths())
            self.snapshot.sensing_measurements = (
                self._sensing_measurement_view())
            self.snapshot.sensing_routes = self._configured_sensing_routes(
                receiver_rows=self.snapshot.receivers,
                measurement_rows=self.snapshot.sensing_measurements,
                sensing_links=self.snapshot.sensing_links)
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
        self._last_detection_update_advanced = bool(advance_state)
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
                self._all_signal_measurements())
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
        measurement_view = self._sensing_measurement_view()
        receiver_statuses = self._receiver_measurement_statuses(
            configured_mode=(
                configured_mode or self._configured_mode_for_display()),
            active_sensors=selected_confirmation_sensors,
            technology_ready={
                technology: bool(
                    health.get(technology, {}).get("connected") and
                    health.get(technology, {}).get("calibrated"))
                for technology in ("rssi", "csi")
            },
            measurement_rows=measurement_view,
            detection_update_advanced=bool(advance_state))
        sensing_links = self._configured_sensing_links()
        sensing_routes = self._configured_sensing_routes(
            receiver_rows=receiver_statuses,
            measurement_rows=measurement_view,
            sensing_links=sensing_links)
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
            receivers=receiver_statuses,
            sensing_links=sensing_links,
            sensing_routes=sensing_routes,
            sensing_measurements=measurement_view,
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
