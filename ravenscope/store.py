"""SQLite persistence — makes RavenScope a real monitor, not a live-only toy.

Stores a downsampled motion track, every state transition / anomaly event, and
supports an occupancy heatmap query (activity per hour-of-day). stdlib sqlite3.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import math
import re
from typing import List, Optional, Tuple

_BSSID_PATTERN = re.compile(r"^[0-9A-F]{2}(?::[0-9A-F]{2}){5}$")
_GRAPH_EVENT_KINDS = (
    "anomaly", "transition", "activity_transition", "location_transition",
    "alarm_trigger", "alarm_clear", "armed", "disarmed",
    "calibration_start", "calibration_end",
    "calibration_started", "calibration_completed",
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS samples (
    ts REAL PRIMARY KEY,
    energy REAL NOT NULL,
    state TEXT NOT NULL,
    n_links INTEGER NOT NULL,
    z REAL DEFAULT 0,
    sensing_mode TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    kind TEXT NOT NULL,
    detail TEXT,
    armed BOOLEAN CHECK (armed IN (0,1)),
    technology TEXT,
    receiver_id TEXT,
    motion_score REAL,
    sources_json TEXT NOT NULL DEFAULT '[]',
    motion_estimated_location TEXT
);
CREATE INDEX IF NOT EXISTS idx_samples_ts ON samples(ts);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
CREATE TABLE IF NOT EXISTS signal_link_samples (
    ts REAL NOT NULL,
    link_id TEXT NOT NULL,
    access_point_id TEXT,
    access_point_name TEXT NOT NULL DEFAULT '',
    access_point_location TEXT NOT NULL DEFAULT '',
    bssid TEXT,
    receiver_id TEXT NOT NULL,
    receiver_name TEXT NOT NULL,
    receiver_location TEXT NOT NULL,
    signal_type TEXT NOT NULL,
    attribution_level TEXT NOT NULL DEFAULT 'transmitter',
    protocol TEXT NOT NULL DEFAULT '',
    node_id INTEGER,
    value REAL NOT NULL,
    motion_score REAL,
    baseline REAL,
    quality REAL,
    metric TEXT NOT NULL,
    unit TEXT NOT NULL,
    frequency_mhz INTEGER,
    rssi_dbm INTEGER,
    rssi_baseline_dbm REAL,
    rssi_deviation_db REAL,
    noise_floor_dbm INTEGER,
    log_amplitude_delta REAL,
    log_amplitude_delta_p10 REAL,
    log_amplitude_delta_p90 REAL,
    log_amplitude_delta_max REAL,
    shadow_history_frames INTEGER,
    shadow_log_amplitude_variance REAL,
    shadow_normalized_change REAL,
    shadow_phase_circular_variance REAL,
    shadow_phase_change_rms REAL,
    shadow_phase_valid_subcarriers INTEGER,
    calibration_noise_floor REAL,
    motion_delta_threshold REAL,
    motion_delta_saturation REAL,
    frequency_change_count INTEGER,
    ppdu_type INTEGER,
    frame_flags INTEGER,
    antennas INTEGER,
    subcarriers INTEGER,
    previous_antennas INTEGER,
    previous_subcarriers INTEGER,
    previous_frequency_mhz INTEGER,
    previous_ppdu_type INTEGER,
    previous_frame_flags INTEGER,
    comparison_shape_changed INTEGER,
    comparison_metadata_changed INTEGER,
    comparison_change_fields TEXT,
    last_sequence_advance INTEGER,
    sequence_gap_events INTEGER,
    sequence_missing_frames INTEGER,
    PRIMARY KEY (ts, link_id)
);
CREATE INDEX IF NOT EXISTS idx_signal_link_samples_ts
    ON signal_link_samples(ts, signal_type, link_id);
CREATE INDEX IF NOT EXISTS idx_signal_link_samples_link_ts
    ON signal_link_samples(link_id, ts);
CREATE TABLE IF NOT EXISTS fingerprint_sessions (
    session_id TEXT PRIMARY KEY,
    room_id TEXT NOT NULL,
    activity TEXT NOT NULL,
    started_at REAL NOT NULL,
    ended_at REAL,
    status TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_fingerprint_sessions_label
    ON fingerprint_sessions(room_id, activity, started_at);
CREATE TABLE IF NOT EXISTS fingerprint_features (
    session_id TEXT NOT NULL,
    ts REAL NOT NULL,
    receiver_id TEXT NOT NULL,
    transmitter_bssid TEXT NOT NULL,
    measurement_type TEXT NOT NULL,
    feature_name TEXT NOT NULL,
    value REAL NOT NULL,
    path_signature TEXT NOT NULL,
    path_signature_version INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (
        session_id, ts, receiver_id, transmitter_bssid,
        measurement_type, feature_name
    ),
    FOREIGN KEY(session_id) REFERENCES fingerprint_sessions(session_id)
);
CREATE INDEX IF NOT EXISTS idx_fingerprint_features_path
    ON fingerprint_features(
        receiver_id, transmitter_bssid, measurement_type, feature_name,
        session_id
    );
"""

_SIGNAL_LINK_COLUMNS = (
    "ts", "link_id", "access_point_id", "access_point_name",
    "access_point_location", "bssid", "receiver_id", "receiver_name",
    "receiver_location", "signal_type", "attribution_level", "protocol",
    "node_id", "value", "motion_score", "baseline", "quality", "metric",
    "unit",
    "frequency_mhz", "rssi_dbm", "rssi_baseline_dbm",
    "rssi_deviation_db", "noise_floor_dbm",
    "log_amplitude_delta", "log_amplitude_delta_p10",
    "log_amplitude_delta_p90", "log_amplitude_delta_max",
    "shadow_history_frames", "shadow_log_amplitude_variance",
    "shadow_normalized_change", "shadow_phase_circular_variance",
    "shadow_phase_change_rms", "shadow_phase_valid_subcarriers",
    "calibration_noise_floor",
    "motion_delta_threshold", "motion_delta_saturation",
    "frequency_change_count", "ppdu_type", "frame_flags", "antennas",
    "subcarriers", "previous_antennas", "previous_subcarriers",
    "previous_frequency_mhz", "previous_ppdu_type", "previous_frame_flags",
    "comparison_shape_changed", "comparison_metadata_changed",
    "comparison_change_fields", "last_sequence_advance",
    "sequence_gap_events", "sequence_missing_frames",
)

# Values match the fixed column order of signal_link_samples_receiver_scope.
_SIGNAL_LINK_MIGRATION_INSERT = (
    "INSERT INTO signal_link_samples_receiver_scope VALUES ("
    "?,?,?,?,?,?,?,?,?,?,"  # 10
    "?,?,?,?,?,?,?,?,?,?,"  # 20
    "?,?,?,?,?,?,?,?,?,?,"  # 30
    "?,?,?,?,?,?,?,?,?,?,"  # 40
    "?,?,?,?,?,?,?,?,?,?,"  # 50
    "?,?,?)"
)


class Store:
    def __init__(self, path: str = "ravenscope.db", retention_days: float = 30.0):
        self.path = path
        self.retention_days = retention_days
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.executescript(_SCHEMA)
        self._last_sample_write = 0.0
        self._last_prune = 0.0
        self._migrate_event_history()
        self._migrate_fingerprint_features()
        sample_columns = {
            row[1] for row in self._conn.execute(
                "PRAGMA table_info(samples)")
        }
        if "sensing_mode" not in sample_columns:
            self._conn.execute(
                "ALTER TABLE samples ADD COLUMN "
                "sensing_mode TEXT NOT NULL DEFAULT ''")
        # Old signal rows have no receiver attribution. They cannot be merged
        # into topology-aware history without inventing provenance.
        self._conn.execute("DROP TABLE IF EXISTS signal_samples")
        # Prune expired history before any table-rebuild migration copies it.
        self.prune()
        self._migrate_signal_link_samples()
        self._conn.commit()

    def _migrate_event_history(self) -> None:
        """Add event-state and source fields without changing legacy identity."""
        columns = {
            row[1] for row in self._conn.execute("PRAGMA table_info(events)")
        }
        for name, definition in (
                ("armed", "BOOLEAN CHECK (armed IN (0,1))"),
                ("technology", "TEXT"),
                ("receiver_id", "TEXT"),
                ("motion_score", "REAL"),
                ("sources_json", "TEXT NOT NULL DEFAULT '[]'"),
                ("motion_estimated_location", "TEXT")):
            if name not in columns:
                self._conn.execute(
                    f"ALTER TABLE events ADD COLUMN {name} {definition}")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_events_alert_history "
            "ON events(kind, ts DESC)")

    def _migrate_fingerprint_features(self) -> None:
        columns = {
            row[1] for row in self._conn.execute(
                "PRAGMA table_info(fingerprint_features)")
        }
        if "path_signature_version" not in columns:
            self._conn.execute(
                "ALTER TABLE fingerprint_features ADD COLUMN "
                "path_signature_version INTEGER NOT NULL DEFAULT 1")

    def _migrate_signal_link_samples(self) -> None:
        """Allow receiver-scoped CSI rows without fabricating an AP/BSSID."""
        info = list(self._conn.execute(
            "PRAGMA table_info(signal_link_samples)"))
        columns = {row[1]: row for row in info}
        for name, definition in (
                ("access_point_name", "TEXT NOT NULL DEFAULT ''"),
                ("access_point_location", "TEXT NOT NULL DEFAULT ''"),
                ("attribution_level",
                 "TEXT NOT NULL DEFAULT 'transmitter'"),
                ("protocol", "TEXT NOT NULL DEFAULT ''"),
                ("node_id", "INTEGER"),
                ("motion_score", "REAL"),
                ("frequency_mhz", "INTEGER"),
                ("rssi_dbm", "INTEGER"),
                ("rssi_baseline_dbm", "REAL"),
                ("rssi_deviation_db", "REAL"),
                ("noise_floor_dbm", "INTEGER"),
                ("log_amplitude_delta", "REAL"),
                ("log_amplitude_delta_p10", "REAL"),
                ("log_amplitude_delta_p90", "REAL"),
                ("log_amplitude_delta_max", "REAL"),
                ("shadow_history_frames", "INTEGER"),
                ("shadow_log_amplitude_variance", "REAL"),
                ("shadow_normalized_change", "REAL"),
                ("shadow_phase_circular_variance", "REAL"),
                ("shadow_phase_change_rms", "REAL"),
                ("shadow_phase_valid_subcarriers", "INTEGER"),
                ("calibration_noise_floor", "REAL"),
                ("motion_delta_threshold", "REAL"),
                ("motion_delta_saturation", "REAL"),
                ("frequency_change_count", "INTEGER"),
                ("ppdu_type", "INTEGER"),
                ("frame_flags", "INTEGER"),
                ("antennas", "INTEGER"),
                ("subcarriers", "INTEGER"),
                ("previous_antennas", "INTEGER"),
                ("previous_subcarriers", "INTEGER"),
                ("previous_frequency_mhz", "INTEGER"),
                ("previous_ppdu_type", "INTEGER"),
                ("previous_frame_flags", "INTEGER"),
                ("comparison_shape_changed", "INTEGER"),
                ("comparison_metadata_changed", "INTEGER"),
                ("comparison_change_fields", "TEXT"),
                ("last_sequence_advance", "INTEGER"),
                ("sequence_gap_events", "INTEGER"),
                ("sequence_missing_frames", "INTEGER")):
            if name not in columns:
                self._conn.execute(
                    f"ALTER TABLE signal_link_samples ADD COLUMN "
                    f"{name} {definition}")
        info = list(self._conn.execute(
            "PRAGMA table_info(signal_link_samples)"))
        columns = {row[1]: row for row in info}
        requires_nullable_identity = any(
            columns.get(name) and columns[name][3]
            for name in ("access_point_id", "bssid"))
        if requires_nullable_identity:
            self._conn.execute("""
                CREATE TABLE signal_link_samples_receiver_scope (
                    ts REAL NOT NULL,
                    link_id TEXT NOT NULL,
                    access_point_id TEXT,
                    access_point_name TEXT NOT NULL DEFAULT '',
                    access_point_location TEXT NOT NULL DEFAULT '',
                    bssid TEXT,
                    receiver_id TEXT NOT NULL,
                    receiver_name TEXT NOT NULL,
                    receiver_location TEXT NOT NULL,
                    signal_type TEXT NOT NULL,
                    attribution_level TEXT NOT NULL DEFAULT 'transmitter',
                    protocol TEXT NOT NULL DEFAULT '',
                    node_id INTEGER,
                    value REAL NOT NULL,
                    motion_score REAL,
                    baseline REAL,
                    quality REAL,
                    metric TEXT NOT NULL,
                    unit TEXT NOT NULL,
                    frequency_mhz INTEGER,
                    rssi_dbm INTEGER,
                    rssi_baseline_dbm REAL,
                    rssi_deviation_db REAL,
                    noise_floor_dbm INTEGER,
                    log_amplitude_delta REAL,
                    log_amplitude_delta_p10 REAL,
                    log_amplitude_delta_p90 REAL,
                    log_amplitude_delta_max REAL,
                    shadow_history_frames INTEGER,
                    shadow_log_amplitude_variance REAL,
                    shadow_normalized_change REAL,
                    shadow_phase_circular_variance REAL,
                    shadow_phase_change_rms REAL,
                    shadow_phase_valid_subcarriers INTEGER,
                    calibration_noise_floor REAL,
                    motion_delta_threshold REAL,
                    motion_delta_saturation REAL,
                    frequency_change_count INTEGER,
                    ppdu_type INTEGER,
                    frame_flags INTEGER,
                    antennas INTEGER,
                    subcarriers INTEGER,
                    previous_antennas INTEGER,
                    previous_subcarriers INTEGER,
                    previous_frequency_mhz INTEGER,
                    previous_ppdu_type INTEGER,
                    previous_frame_flags INTEGER,
                    comparison_shape_changed INTEGER,
                    comparison_metadata_changed INTEGER,
                    comparison_change_fields TEXT,
                    last_sequence_advance INTEGER,
                    sequence_gap_events INTEGER,
                    sequence_missing_frames INTEGER,
                    PRIMARY KEY (ts, link_id)
                )
            """)
            source_names = tuple(row[1] for row in info)

            def migrated_rows():
                for row in self._conn.execute(
                        "SELECT * FROM signal_link_samples"):
                    source = dict(zip(source_names, row))
                    values = []
                    for name in _SIGNAL_LINK_COLUMNS:
                        if name in columns:
                            values.append(source[name])
                        elif name == "attribution_level":
                            values.append(
                                "receiver" if source["bssid"] is None
                                else "transmitter")
                        elif name in (
                                "protocol", "access_point_name",
                                "access_point_location"):
                            values.append("")
                        elif name == "node_id":
                            values.append(None)
                        elif name in (
                                "frequency_mhz", "rssi_dbm",
                                "rssi_baseline_dbm", "rssi_deviation_db",
                                "noise_floor_dbm", "log_amplitude_delta",
                                "log_amplitude_delta_p10",
                                "log_amplitude_delta_p90",
                                "log_amplitude_delta_max",
                                "shadow_history_frames",
                                "shadow_log_amplitude_variance",
                                "shadow_normalized_change",
                                "shadow_phase_circular_variance",
                                "shadow_phase_change_rms",
                                "shadow_phase_valid_subcarriers",
                                "calibration_noise_floor",
                                "motion_delta_threshold",
                                "motion_delta_saturation",
                                "frequency_change_count", "ppdu_type",
                                "frame_flags", "last_sequence_advance",
                                "antennas", "subcarriers",
                                "previous_antennas",
                                "previous_subcarriers",
                                "previous_frequency_mhz",
                                "previous_ppdu_type",
                                "previous_frame_flags",
                                "comparison_shape_changed",
                                "comparison_metadata_changed",
                                "comparison_change_fields",
                                "sequence_gap_events",
                                "sequence_missing_frames"):
                            values.append(None)
                        else:
                            raise RuntimeError(
                                f"signal history migration is missing {name}")
                    yield tuple(values)

            self._conn.executemany(
                _SIGNAL_LINK_MIGRATION_INSERT, migrated_rows())
            self._conn.execute("DROP TABLE signal_link_samples")
            self._conn.execute(
                "ALTER TABLE signal_link_samples_receiver_scope "
                "RENAME TO signal_link_samples")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_signal_link_samples_ts "
            "ON signal_link_samples(ts, signal_type, link_id)")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_signal_link_samples_link_ts "
            "ON signal_link_samples(link_id, ts)")

    def prune(self, now: Optional[float] = None) -> None:
        """Delete samples and events older than `retention_days`."""
        if self.retention_days <= 0:
            return
        now = time.time() if now is None else now
        cutoff = now - self.retention_days * 86400.0
        self._last_prune = now
        with self._lock:
            try:
                self._conn.execute("DELETE FROM samples WHERE ts < ?", (cutoff,))
                self._conn.execute("DELETE FROM events WHERE ts < ?", (cutoff,))
                self._conn.execute(
                    "DELETE FROM signal_link_samples WHERE ts < ?", (cutoff,))
                self._conn.commit()
            except sqlite3.Error:
                pass

    def prune_if_due(self, now: Optional[float] = None,
                     interval: float = 3600.0) -> None:
        now = time.time() if now is None else now
        if self.retention_days > 0 and now - self._last_prune >= interval:
            self.prune(now)

    def log_sample(self, ts: float, energy: float, state: str, n_links: int,
                   z: float = 0.0, min_interval: float = 1.0,
                   sensing_mode: Optional[str] = None) -> None:
        # downsample writes to ~1 Hz to keep the db small over long runs
        if ts - self._last_sample_write < min_interval:
            return
        self._last_sample_write = ts
        if self.retention_days > 0 and ts - self._last_prune >= 3600.0:
            self.prune(now=ts)
        with self._lock:
            try:
                self._conn.execute(
                    "INSERT OR REPLACE INTO samples "
                    "(ts,energy,state,n_links,z,sensing_mode) "
                    "VALUES (?,?,?,?,?,?)",
                    (ts, energy, state, n_links, z, sensing_mode or ""))
                self._conn.commit()
            except sqlite3.Error:
                pass

    def log_event(self, ts: float, kind: str, detail: str = "",
                  *, armed: Optional[bool] = None,
                  motion_estimated_location: Optional[str] = None) -> None:
        if armed is not None and type(armed) is not bool:
            raise ValueError("armed must be a boolean or None")
        if (motion_estimated_location is not None and
                not isinstance(motion_estimated_location, str)):
            raise ValueError(
                "motion_estimated_location must be a string or None")
        with self._lock:
            try:
                self._conn.execute(
                    "INSERT INTO events "
                    "(ts,kind,detail,armed,motion_estimated_location) "
                    "VALUES (?,?,?,?,?)",
                    (ts, kind, detail,
                     None if armed is None else int(armed),
                     motion_estimated_location))
                self._conn.commit()
            except sqlite3.Error:
                pass

    def log_alarm_history(
            self, ts: float, kind: str, detail: str, *, armed: bool,
            technology: Optional[str], receiver_id: Optional[str],
            motion_score: Optional[float], sources=None,
            motion_estimated_location: Optional[str] = None) -> Optional[int]:
        """Persist one alarm state transition in the durable event log."""
        if kind != "alarm_trigger":
            raise ValueError("unsupported alarm history event kind")
        if type(armed) is not bool:
            raise ValueError("armed must be a boolean")
        if (motion_estimated_location is not None and
                not isinstance(motion_estimated_location, str)):
            raise ValueError(
                "motion_estimated_location must be a string or None")
        source_rows = list(sources or ())
        with self._lock:
            try:
                cursor = self._conn.execute(
                    "INSERT INTO events "
                    "(ts,kind,detail,armed,technology,receiver_id,"
                    "motion_score,sources_json,motion_estimated_location) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (float(ts), str(kind), str(detail), int(armed),
                      str(technology).upper() if technology else None,
                      str(receiver_id) if receiver_id else None,
                      float(motion_score) if motion_score is not None else None,
                      json.dumps(source_rows), motion_estimated_location))
                self._conn.commit()
                return int(cursor.lastrowid)
            except (sqlite3.Error, TypeError, ValueError, OverflowError):
                return None

    def log_signal_measurements(self, measurements, authorized_routes=None) -> int:
        """Persist only authorized transmitter or receiver-scoped sensor routes."""
        allowed = {
            (str(receiver_id),
             str(bssid).upper() if bssid is not None else None,
             str(signal_type))
            for receiver_id, bssid, signal_type in (authorized_routes or ())
        }
        if not allowed:
            return 0
        rows = []
        for measurement in measurements:
            try:
                ts = float(measurement["ts"])
                link_id = str(measurement["link_id"])
                access_point_id = str(measurement["access_point_id"])
                access_point_name = str(measurement.get("access_point_name") or "")
                access_point_location = str(
                    measurement.get("access_point_location") or "")
                raw_bssid = measurement.get("bssid")
                bssid = (
                    str(raw_bssid).upper() if raw_bssid is not None else None)
                receiver_id = str(measurement["receiver_id"])
                receiver_name = str(measurement["receiver_name"])
                receiver_location = str(measurement["receiver_location"])
                signal_type = measurement["signal_type"]
                attribution_level = str(measurement.get(
                    "attribution_level",
                    "transmitter" if bssid is not None else "receiver"))
                protocol = str(measurement.get("protocol") or "")
                raw_node_id = measurement.get("node_id")
                node_id = int(raw_node_id) if raw_node_id is not None else None
                metric = str(measurement["metric"])
                raw_motion_score = measurement.get("motion_score")
                motion_score = (
                    float(raw_motion_score)
                    if raw_motion_score is not None else None)
                baseline = measurement.get("baseline")
                baseline = float(baseline) if baseline is not None else None
                quality = measurement.get("quality")
                quality = float(quality) if quality is not None else None
                unit = str(measurement["unit"])
                raw_frequency = measurement.get("frequency_mhz")
                frequency_mhz = (
                    int(raw_frequency) if raw_frequency is not None else None)
                raw_rssi = measurement.get("rssi_dbm")
                rssi_dbm = int(raw_rssi) if raw_rssi is not None else None
                raw_value = measurement.get("value")
                if (raw_value is None and signal_type == "rssi" and
                        metric == "raw_rssi_dbm" and rssi_dbm is not None):
                    value = float(rssi_dbm)
                else:
                    value = float(raw_value)
                raw_rssi_baseline = measurement.get("rssi_baseline_dbm")
                rssi_baseline_dbm = (
                    float(raw_rssi_baseline)
                    if raw_rssi_baseline is not None else None)
                raw_rssi_deviation = measurement.get("rssi_deviation_db")
                rssi_deviation_db = (
                    float(raw_rssi_deviation)
                    if raw_rssi_deviation is not None else None)
                raw_noise_floor_dbm = measurement.get("noise_floor_dbm")
                noise_floor_dbm = (
                    int(raw_noise_floor_dbm)
                    if raw_noise_floor_dbm is not None else None)
                raw_frequency_changes = measurement.get(
                    "frequency_change_count")
                frequency_change_count = (
                    int(raw_frequency_changes)
                    if raw_frequency_changes is not None else None)
                raw_ppdu_type = measurement.get("ppdu_type")
                ppdu_type = (
                    int(raw_ppdu_type) if raw_ppdu_type is not None else None)
                raw_frame_flags = measurement.get("frame_flags")
                frame_flags = (
                    int(raw_frame_flags)
                    if raw_frame_flags is not None else None)
                raw_antennas = measurement.get("antennas")
                antennas = (
                    int(raw_antennas) if raw_antennas is not None else None)
                raw_subcarriers = measurement.get("subcarriers")
                subcarriers = (
                    int(raw_subcarriers)
                    if raw_subcarriers is not None else None)
                raw_previous_antennas = measurement.get("previous_antennas")
                previous_antennas = (
                    int(raw_previous_antennas)
                    if raw_previous_antennas is not None else None)
                raw_previous_subcarriers = measurement.get(
                    "previous_subcarriers")
                previous_subcarriers = (
                    int(raw_previous_subcarriers)
                    if raw_previous_subcarriers is not None else None)
                raw_previous_frequency = measurement.get(
                    "previous_frequency_mhz")
                previous_frequency_mhz = (
                    int(raw_previous_frequency)
                    if raw_previous_frequency is not None else None)
                raw_previous_ppdu_type = measurement.get("previous_ppdu_type")
                previous_ppdu_type = (
                    int(raw_previous_ppdu_type)
                    if raw_previous_ppdu_type is not None else None)
                raw_previous_frame_flags = measurement.get(
                    "previous_frame_flags")
                previous_frame_flags = (
                    int(raw_previous_frame_flags)
                    if raw_previous_frame_flags is not None else None)
                raw_shape_changed = measurement.get("comparison_shape_changed")
                comparison_shape_changed = (
                    int(bool(raw_shape_changed))
                    if raw_shape_changed is not None else None)
                raw_metadata_changed = measurement.get(
                    "comparison_metadata_changed")
                comparison_metadata_changed = (
                    int(bool(raw_metadata_changed))
                    if raw_metadata_changed is not None else None)
                raw_change_fields = measurement.get(
                    "comparison_change_fields")
                if raw_change_fields is None:
                    comparison_change_fields = None
                elif (isinstance(raw_change_fields, (list, tuple)) and
                      all(isinstance(field, str) for field in raw_change_fields)):
                    comparison_change_fields = json.dumps(
                        list(raw_change_fields), separators=(",", ":"))
                else:
                    raise ValueError("CSI comparison fields must be a list")
                raw_sequence_advance = measurement.get(
                    "last_sequence_advance")
                last_sequence_advance = (
                    int(raw_sequence_advance)
                    if raw_sequence_advance is not None else None)
                raw_sequence_gap_events = measurement.get(
                    "sequence_gap_events")
                sequence_gap_events = (
                    int(raw_sequence_gap_events)
                    if raw_sequence_gap_events is not None else None)
                raw_sequence_missing_frames = measurement.get(
                    "sequence_missing_frames")
                sequence_missing_frames = (
                    int(raw_sequence_missing_frames)
                    if raw_sequence_missing_frames is not None else None)
                log_amplitude_delta = measurement.get("log_amplitude_delta")
                log_amplitude_delta = (
                    float(log_amplitude_delta)
                    if log_amplitude_delta is not None else None)
                raw_log_delta_p10 = measurement.get("log_amplitude_delta_p10")
                log_amplitude_delta_p10 = (
                    float(raw_log_delta_p10)
                    if raw_log_delta_p10 is not None else None)
                raw_log_delta_p90 = measurement.get("log_amplitude_delta_p90")
                log_amplitude_delta_p90 = (
                    float(raw_log_delta_p90)
                    if raw_log_delta_p90 is not None else None)
                raw_log_delta_max = measurement.get("log_amplitude_delta_max")
                log_amplitude_delta_max = (
                    float(raw_log_delta_max)
                    if raw_log_delta_max is not None else None)
                raw_shadow_history_frames = measurement.get(
                    "shadow_history_frames")
                shadow_history_frames = (
                    int(raw_shadow_history_frames)
                    if raw_shadow_history_frames is not None else None)
                raw_shadow_log_variance = measurement.get(
                    "shadow_log_amplitude_variance")
                shadow_log_amplitude_variance = (
                    float(raw_shadow_log_variance)
                    if raw_shadow_log_variance is not None else None)
                raw_shadow_normalized_change = measurement.get(
                    "shadow_normalized_change")
                shadow_normalized_change = (
                    float(raw_shadow_normalized_change)
                    if raw_shadow_normalized_change is not None else None)
                raw_shadow_phase_variance = measurement.get(
                    "shadow_phase_circular_variance")
                shadow_phase_circular_variance = (
                    float(raw_shadow_phase_variance)
                    if raw_shadow_phase_variance is not None else None)
                raw_shadow_phase_change = measurement.get(
                    "shadow_phase_change_rms")
                shadow_phase_change_rms = (
                    float(raw_shadow_phase_change)
                    if raw_shadow_phase_change is not None else None)
                raw_shadow_phase_subcarriers = measurement.get(
                    "shadow_phase_valid_subcarriers")
                shadow_phase_valid_subcarriers = (
                    int(raw_shadow_phase_subcarriers)
                    if raw_shadow_phase_subcarriers is not None else None)
                calibration_noise_floor = measurement.get(
                    "calibration_noise_floor")
                calibration_noise_floor = (
                    float(calibration_noise_floor)
                    if calibration_noise_floor is not None else None)
                motion_delta_threshold = measurement.get(
                    "motion_delta_threshold")
                motion_delta_threshold = (
                    float(motion_delta_threshold)
                    if motion_delta_threshold is not None else None)
                motion_delta_saturation = measurement.get(
                    "motion_delta_saturation")
                motion_delta_saturation = (
                    float(motion_delta_saturation)
                    if motion_delta_saturation is not None else None)
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
            valid_identity = (
                attribution_level == "receiver" and
                signal_type in ("csi", "rssi") and bssid is None and
                access_point_id in ("", "None"))
            if (attribution_level == "transmitter" and
                    bssid is not None and access_point_id not in ("", "None")):
                valid_identity = True
            if (attribution_level == "effective_monitored_source" and
                    signal_type in ("csi", "rssi") and bssid is not None):
                # The effective source MAC is runtime radio-link identity,
                # not per-frame attribution. An unknown source intentionally
                # has no AP inventory ID.
                valid_identity = True
            if ((receiver_id, bssid, signal_type) not in allowed or
                    not link_id or
                    not receiver_id or not receiver_name or
                    (bssid is not None and
                     not _BSSID_PATTERN.fullmatch(bssid)) or
                     not valid_identity or
                     not math.isfinite(ts) or not math.isfinite(value) or
                     (motion_score is not None and (
                         signal_type != "rssi" or metric == "motion_score" or
                         not math.isfinite(motion_score) or
                         not 0.0 <= motion_score <= 1.0)) or
                     (baseline is not None and not math.isfinite(baseline)) or
                    (quality is not None and not math.isfinite(quality)) or
                     (frequency_mhz is not None and
                      frequency_mhz != 0 and
                      not 2300 <= frequency_mhz <= 7125) or
                      (rssi_dbm is not None and
                       not -127 <= rssi_dbm <= 0) or
                      (rssi_baseline_dbm is not None and
                       (not math.isfinite(rssi_baseline_dbm) or
                        not -127 <= rssi_baseline_dbm <= 0)) or
                      (rssi_deviation_db is not None and
                       (not math.isfinite(rssi_deviation_db) or
                        not -127 <= rssi_deviation_db <= 127)) or
                      (noise_floor_dbm is not None and
                      not -127 <= noise_floor_dbm <= 0) or
                    (frequency_change_count is not None and
                     frequency_change_count < 0) or
                    (ppdu_type is not None and
                     not 0 <= ppdu_type <= 255) or
                    (frame_flags is not None and
                     not 0 <= frame_flags <= 255) or
                    (antennas is not None and not 1 <= antennas <= 4) or
                    (subcarriers is not None and
                     not 16 <= subcarriers <= 512) or
                    (previous_antennas is not None and
                     not 1 <= previous_antennas <= 4) or
                    (previous_subcarriers is not None and
                     not 16 <= previous_subcarriers <= 512) or
                    (previous_frequency_mhz is not None and
                     previous_frequency_mhz != 0 and
                     not 2300 <= previous_frequency_mhz <= 7125) or
                    (previous_ppdu_type is not None and
                     not 0 <= previous_ppdu_type <= 255) or
                    (previous_frame_flags is not None and
                     not 0 <= previous_frame_flags <= 255) or
                    (comparison_shape_changed is not None and
                     comparison_shape_changed not in (0, 1)) or
                    (comparison_metadata_changed is not None and
                     comparison_metadata_changed not in (0, 1)) or
                    (last_sequence_advance is not None and
                     not 1 <= last_sequence_advance < 0x80000000) or
                    (sequence_gap_events is not None and
                     sequence_gap_events < 0) or
                    (sequence_missing_frames is not None and
                     sequence_missing_frames < 0) or
                    (shadow_history_frames is not None and
                     shadow_history_frames < 0) or
                    (shadow_phase_valid_subcarriers is not None and
                     not 0 <= shadow_phase_valid_subcarriers <= 2048) or
                    (shadow_phase_circular_variance is not None and
                     not 0 <= shadow_phase_circular_variance <= 1) or
                    (shadow_phase_change_rms is not None and
                     not 0 <= shadow_phase_change_rms <= 1) or
                    any(item is not None and (
                        not math.isfinite(item) or item < 0)
                        for item in (
                             log_amplitude_delta, calibration_noise_floor,
                             log_amplitude_delta_p10, log_amplitude_delta_p90,
                             log_amplitude_delta_max,
                             shadow_log_amplitude_variance,
                             shadow_normalized_change,
                             shadow_phase_circular_variance,
                             shadow_phase_change_rms,
                             motion_delta_threshold, motion_delta_saturation)) or
                    signal_type not in ("rssi", "csi") or
                    not metric or not unit):
                continue
            rows.append((
                round(ts, 3), link_id,
                access_point_id if access_point_id != "None" else None,
                access_point_name, access_point_location, bssid,
                receiver_id, receiver_name, receiver_location, signal_type,
                attribution_level, protocol, node_id, value, motion_score,
                baseline,
                quality, metric, unit, frequency_mhz, rssi_dbm,
                rssi_baseline_dbm, rssi_deviation_db, noise_floor_dbm,
                log_amplitude_delta, log_amplitude_delta_p10,
                log_amplitude_delta_p90, log_amplitude_delta_max,
                shadow_history_frames, shadow_log_amplitude_variance,
                shadow_normalized_change, shadow_phase_circular_variance,
                shadow_phase_change_rms, shadow_phase_valid_subcarriers,
                calibration_noise_floor, motion_delta_threshold,
                motion_delta_saturation, frequency_change_count, ppdu_type,
                frame_flags, antennas, subcarriers, previous_antennas,
                previous_subcarriers, previous_frequency_mhz,
                previous_ppdu_type, previous_frame_flags,
                comparison_shape_changed, comparison_metadata_changed,
                comparison_change_fields,
                last_sequence_advance, sequence_gap_events,
                sequence_missing_frames))
        if not rows:
            return 0
        with self._lock:
            try:
                cursor = self._conn.executemany(
                    "INSERT OR IGNORE INTO signal_link_samples "
                    f"({','.join(_SIGNAL_LINK_COLUMNS)}) "
                    f"VALUES ({','.join('?' for _ in _SIGNAL_LINK_COLUMNS)})",
                    rows)
                self._conn.commit()
                return cursor.rowcount
            except sqlite3.Error:
                return 0

    def start_fingerprint_session(self, session_id: str, room_id: str,
                                  activity: str, started_at: float) -> None:
        with self._lock:
            active = self._conn.execute(
                "SELECT session_id FROM fingerprint_sessions "
                "WHERE status='active' LIMIT 1").fetchone()
            if active:
                raise ValueError("a fingerprint capture session is already active")
            self._conn.execute(
                "INSERT INTO fingerprint_sessions "
                "(session_id,room_id,activity,started_at,ended_at,status) "
                "VALUES (?,?,?,?,NULL,'active')",
                (session_id, room_id, activity, float(started_at)))
            self._conn.commit()

    def finish_fingerprint_session(self, session_id: str,
                                   ended_at: float,
                                   complete: bool = True) -> bool:
        status = "complete" if complete else "incomplete"
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE fingerprint_sessions SET ended_at=?,status=? "
                "WHERE session_id=? AND status='active'",
                (float(ended_at), status, session_id))
            self._conn.commit()
            return cursor.rowcount == 1

    def interrupt_active_fingerprint_sessions(self, ended_at: float) -> int:
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE fingerprint_sessions SET ended_at=?,status='interrupted' "
                "WHERE status='active'", (float(ended_at),))
            self._conn.commit()
            return cursor.rowcount

    def active_fingerprint_session(self) -> Optional[dict]:
        with self._lock:
            row = self._conn.execute(
                "SELECT session_id,room_id,activity,started_at,ended_at,status "
                "FROM fingerprint_sessions WHERE status='active' "
                "ORDER BY started_at DESC LIMIT 1").fetchone()
        if row is None:
            return None
        return dict(zip(
            ("session_id", "room_id", "activity", "started_at",
             "ended_at", "status"), row))

    def fingerprint_sessions(self) -> List[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT session_id,room_id,activity,started_at,ended_at,status "
                "FROM fingerprint_sessions ORDER BY started_at").fetchall()
        keys = (
            "session_id", "room_id", "activity", "started_at",
            "ended_at", "status")
        return [dict(zip(keys, row)) for row in rows]

    def delete_fingerprint_room(self, room_id: str) -> dict:
        """Delete all saved fingerprint sessions and features for one room."""
        with self._lock:
            try:
                session_count = self._conn.execute(
                    "SELECT COUNT(*) FROM fingerprint_sessions WHERE room_id=?",
                    (room_id,)).fetchone()[0]
                feature_count = self._conn.execute(
                    "SELECT COUNT(*) FROM fingerprint_features "
                    "WHERE session_id IN (SELECT session_id "
                    "FROM fingerprint_sessions WHERE room_id=?)",
                    (room_id,)).fetchone()[0]
                self._conn.execute(
                    "DELETE FROM fingerprint_features WHERE session_id IN "
                    "(SELECT session_id FROM fingerprint_sessions "
                    "WHERE room_id=?)", (room_id,))
                self._conn.execute(
                    "DELETE FROM fingerprint_sessions WHERE room_id=?",
                    (room_id,))
                self._conn.commit()
            except sqlite3.Error as exc:
                self._conn.rollback()
                raise OSError("could not reset room fingerprint training") from exc
        return {
            "sessions_removed": int(session_count),
            "features_removed": int(feature_count),
        }

    def log_fingerprint_features(self, session_id: str,
                                 features: List[dict]) -> int:
        rows = []
        for item in features:
            try:
                ts = float(item["ts"])
                receiver_id = str(item["receiver_id"])
                raw_bssid = item.get("transmitter_bssid")
                bssid = str(raw_bssid).upper() if raw_bssid else ""
                measurement_type = str(item["measurement_type"])
                feature_name = str(item["feature_name"])
                value = float(item["value"])
                signature = str(item["path_signature"])
                signature_version = int(
                    item.get("path_signature_version", 1))
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
            if (not math.isfinite(ts) or not math.isfinite(value) or
                    not receiver_id or
                    (bssid and not _BSSID_PATTERN.fullmatch(bssid)) or
                    measurement_type not in ("rssi", "csi") or
                    not feature_name or not signature or
                    signature_version < 1):
                continue
            rows.append((
                session_id, ts, receiver_id, bssid,
                measurement_type, feature_name, value, signature,
                signature_version))
        if not rows:
            return 0
        with self._lock:
            try:
                active = self._conn.execute(
                    "SELECT 1 FROM fingerprint_sessions "
                    "WHERE session_id=? AND status='active'",
                    (session_id,)).fetchone()
                if not active:
                    return 0
                cursor = self._conn.executemany(
                    "INSERT OR IGNORE INTO fingerprint_features "
                    "(session_id,ts,receiver_id,transmitter_bssid,"
                    "measurement_type,feature_name,value,path_signature,"
                    "path_signature_version) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    rows)
                self._conn.commit()
                return cursor.rowcount
            except sqlite3.Error:
                return 0

    def fingerprint_feature_rows(self) -> List[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT f.session_id,s.room_id,s.activity,s.started_at,s.ended_at,"
                "f.ts,f.receiver_id,f.transmitter_bssid,f.measurement_type,"
                "f.feature_name,f.value,f.path_signature,"
                "f.path_signature_version "
                "FROM fingerprint_features f JOIN fingerprint_sessions s "
                "ON s.session_id=f.session_id "
                "WHERE s.status='complete' ORDER BY f.ts").fetchall()
        keys = (
            "session_id", "room_id", "activity", "session_started_at",
            "session_ended_at", "ts", "receiver_id", "transmitter_bssid",
            "measurement_type", "feature_name", "value", "path_signature",
            "path_signature_version")
        return [dict(zip(keys, row)) for row in rows]

    def signal_bounds(self) -> Tuple[Optional[float], Optional[float]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT MIN(ts), MAX(ts) FROM signal_link_samples").fetchone()
        return row[0], row[1]

    def global_hybrid_score_bounds(
            self) -> Tuple[Optional[float], Optional[float]]:
        """Return bounds for persisted global Hybrid decision samples only."""
        with self._lock:
            row = self._conn.execute(
                "SELECT MIN(ts), MAX(ts) FROM samples "
                "WHERE sensing_mode='hybrid'").fetchone()
        return row[0], row[1]

    def global_hybrid_score_history(
            self, start: float, end: float, points: int = 1200,
            stale_after: float = 2.5) -> List[dict]:
        """Downsample stored Hybrid fusion outputs without inventing samples.

        Each result bucket aggregates only persisted rows marked
        ``sensing_mode='hybrid'``. A new segment marks gaps longer than the
        stale interval, so chart rendering does not draw through outages.
        """
        start, end = float(start), float(end)
        if (not math.isfinite(start) or not math.isfinite(end) or
                start >= end or end - start > 90001):
            raise ValueError(
                "signal history range must be positive and at most one day")
        points = int(points)
        if not 1 <= points <= 1200:
            raise ValueError("signal history points must be between 1 and 1200")
        if not math.isfinite(stale_after) or stale_after <= 0:
            raise ValueError("stale_after must be finite and positive")
        bucket_width = (end - start) / points
        with self._lock:
            rows = self._conn.execute(
                """
                WITH ordered AS (
                    SELECT ts,energy,
                           LAG(ts) OVER (ORDER BY ts) AS prior_ts
                    FROM samples
                    WHERE ts >= ? AND ts <= ? AND sensing_mode='hybrid'
                ), segmented AS (
                    SELECT *,
                           SUM(CASE WHEN prior_ts IS NULL OR
                                        ts-prior_ts > ? THEN 1 ELSE 0 END)
                             OVER (ORDER BY ts ROWS UNBOUNDED PRECEDING)
                             AS segment_id,
                           MIN(?, CAST((ts-?) / ? AS INTEGER)) AS bucket_index
                    FROM ordered
                )
                SELECT segment_id,bucket_index,
                       MIN(ts) AS first_ts,MAX(ts) AS last_ts,AVG(ts) AS ts,
                       AVG(energy) AS motion_score,
                       MIN(energy) AS min_motion_score,
                       MAX(energy) AS max_motion_score,COUNT(*) AS count
                FROM segmented
                GROUP BY segment_id,bucket_index
                ORDER BY segment_id,bucket_index
                LIMIT 12000
                """,
                (start, end, stale_after, points - 1, start, bucket_width),
            ).fetchall()
        columns = (
            "segment_id", "bucket_index", "first_ts", "last_ts", "ts",
            "motion_score", "min_motion_score", "max_motion_score", "count")
        return [dict(zip(columns, row)) for row in rows]

    def signal_history(self, start: float, end: float, points: int = 1200,
                       stale_after: float = 2.5, offset: int = 0,
                       limit: int = 2000) -> List[dict]:
        """Downsample an indexed UTC range while preserving real signal gaps.

        Buckets contain aggregates of observed measurements only; they never
        synthesize points through missing data. A windowed gap segment keeps
        outages visible even when several segments fall in the same bucket.
        """
        start, end = float(start), float(end)
        if (not math.isfinite(start) or not math.isfinite(end) or
                start >= end or end - start > 90001):
            raise ValueError("signal history range must be positive and at most one day")
        points = int(points)
        if not 1 <= points <= 1200:
            raise ValueError("signal history points must be between 1 and 1200")
        offset, limit = int(offset), int(limit)
        if offset < 0 or offset > 20000 or not 1 <= limit <= 2000:
            raise ValueError("signal history page is outside the allowed range")
        if not math.isfinite(stale_after) or stale_after <= 0:
            raise ValueError("stale_after must be finite and positive")
        bucket_width = (end - start) / points
        with self._lock:
            rows = self._conn.execute(
                """
                WITH ordered AS (
                     SELECT ts,bssid,signal_type,attribution_level,protocol,
                             node_id,value,motion_score,baseline,quality,metric,unit,
                             frequency_mhz,log_amplitude_delta,
                              shadow_history_frames,
                              shadow_log_amplitude_variance,
                              shadow_normalized_change,
                              shadow_phase_circular_variance,
                              shadow_phase_change_rms,
                              shadow_phase_valid_subcarriers,
                                calibration_noise_floor,motion_delta_threshold,
                               motion_delta_saturation,frequency_change_count,
                                rssi_dbm,rssi_baseline_dbm,rssi_deviation_db,
                                noise_floor_dbm,
                               log_amplitude_delta_p10,
                               log_amplitude_delta_p90,log_amplitude_delta_max,
                               ppdu_type,frame_flags,last_sequence_advance,
                              antennas,subcarriers,previous_antennas,
                              previous_subcarriers,previous_frequency_mhz,
                              previous_ppdu_type,previous_frame_flags,
                              comparison_shape_changed,
                              comparison_metadata_changed,
                              comparison_change_fields,
                              sequence_gap_events,sequence_missing_frames,
                            access_point_name AS ap_name,
                            access_point_location AS location,link_id,
                            access_point_id,receiver_id,receiver_name,
                            receiver_location,link_id AS series_id,
                             LAG(ts) OVER (
                                 PARTITION BY link_id
                                 ORDER BY ts
                             ) AS prior_ts
                    FROM signal_link_samples WHERE ts >= ? AND ts <= ?
                ), segmented AS (
                    SELECT *,
                           SUM(CASE WHEN prior_ts IS NULL OR
                                        ts-prior_ts > ? THEN 1 ELSE 0 END)
                            OVER (
                                PARTITION BY series_id
                                ORDER BY ts ROWS UNBOUNDED PRECEDING
                            ) AS segment_id,
                           MIN(?, CAST((ts-?) / ? AS INTEGER)) AS bucket_index
                    FROM ordered
                )
                 SELECT bssid,signal_type,attribution_level,protocol,node_id,
                        metric,unit,ap_name,location,link_id,
                        access_point_id,receiver_id,receiver_name,receiver_location,
                        segment_id,bucket_index,
                       MIN(ts) AS first_ts, MAX(ts) AS last_ts, AVG(ts) AS ts,
                        AVG(value) AS value,
                        AVG(CASE WHEN metric='motion_score'
                                 THEN value ELSE motion_score END)
                            AS motion_score,
                        MIN(CASE WHEN metric='motion_score'
                                 THEN value ELSE motion_score END)
                            AS min_motion_score,
                        MAX(CASE WHEN metric='motion_score'
                                 THEN value ELSE motion_score END)
                            AS max_motion_score,
                        MIN(value) AS min_value,
                       MAX(value) AS max_value, AVG(baseline) AS baseline,
                         AVG(value-baseline) AS deviation,
                         MIN(value-baseline) AS min_deviation,
                         MAX(value-baseline) AS max_deviation,
                         AVG(rssi_dbm) AS mean_rssi_dbm,
                         MIN(rssi_dbm) AS min_rssi_dbm,
                         MAX(rssi_dbm) AS max_rssi_dbm,
                         AVG(rssi_baseline_dbm) AS mean_rssi_baseline_dbm,
                         AVG(rssi_deviation_db) AS mean_rssi_deviation_db,
                         MIN(rssi_deviation_db) AS min_rssi_deviation_db,
                         MAX(rssi_deviation_db) AS max_rssi_deviation_db,
                         AVG(quality) AS signal_quality, COUNT(*) AS count,
                        MIN(frequency_mhz) AS min_frequency_mhz,
                        MAX(frequency_mhz) AS max_frequency_mhz,
                        AVG(log_amplitude_delta) AS mean_log_amplitude_delta,
                        MIN(log_amplitude_delta) AS min_log_amplitude_delta,
                        MAX(log_amplitude_delta) AS max_log_amplitude_delta,
                        MAX(shadow_history_frames) AS max_shadow_history_frames,
                        AVG(shadow_log_amplitude_variance)
                            AS mean_shadow_log_amplitude_variance,
                        MAX(shadow_log_amplitude_variance)
                            AS max_shadow_log_amplitude_variance,
                        COUNT(shadow_log_amplitude_variance)
                            AS shadow_variance_samples,
                        AVG(shadow_normalized_change)
                            AS mean_shadow_normalized_change,
                        MAX(shadow_normalized_change)
                            AS max_shadow_normalized_change,
                        AVG(shadow_phase_circular_variance)
                            AS mean_shadow_phase_circular_variance,
                        MAX(shadow_phase_circular_variance)
                            AS max_shadow_phase_circular_variance,
                        COUNT(shadow_phase_circular_variance)
                            AS shadow_phase_variance_samples,
                        AVG(shadow_phase_change_rms)
                            AS mean_shadow_phase_change_rms,
                        MAX(shadow_phase_change_rms)
                            AS max_shadow_phase_change_rms,
                        AVG(shadow_phase_valid_subcarriers)
                            AS mean_shadow_phase_valid_subcarriers,
                        MAX(shadow_phase_valid_subcarriers)
                            AS max_shadow_phase_valid_subcarriers,
                        AVG(log_amplitude_delta_p10)
                            AS mean_log_amplitude_delta_p10,
                        AVG(log_amplitude_delta_p90)
                            AS mean_log_amplitude_delta_p90,
                        MAX(log_amplitude_delta_max)
                            AS max_log_amplitude_delta_max,
                        MIN(rssi_dbm) AS min_csi_rssi_dbm,
                        MAX(rssi_dbm) AS max_csi_rssi_dbm,
                        MIN(noise_floor_dbm) AS min_csi_noise_floor_dbm,
                        MAX(noise_floor_dbm) AS max_csi_noise_floor_dbm,
                        AVG(calibration_noise_floor)
                            AS mean_calibration_noise_floor,
                        AVG(motion_delta_threshold)
                            AS mean_motion_delta_threshold,
                        AVG(motion_delta_saturation)
                            AS mean_motion_delta_saturation,
                        MAX(frequency_change_count) AS frequency_change_count,
                        MAX(frequency_change_count) -
                            MIN(frequency_change_count) AS frequency_changes,
                        MIN(frame_flags) AS min_frame_flags,
                        MAX(frame_flags) AS max_frame_flags,
                        COUNT(frame_flags) AS frame_flag_samples,
                        SUM(CASE WHEN frame_flags != 0 THEN 1 ELSE 0 END)
                            AS nonzero_frame_flag_samples,
                        MIN(ppdu_type) AS min_ppdu_type,
                        MAX(ppdu_type) AS max_ppdu_type,
                        COUNT(ppdu_type) AS ppdu_type_samples,
                        MIN(antennas) AS min_antenna_count,
                        MAX(antennas) AS max_antenna_count,
                        MIN(subcarriers) AS min_subcarriers,
                        MAX(subcarriers) AS max_subcarriers,
                        MIN(previous_antennas) AS min_previous_antennas,
                        MAX(previous_antennas) AS max_previous_antennas,
                        MIN(previous_subcarriers) AS min_previous_subcarriers,
                        MAX(previous_subcarriers) AS max_previous_subcarriers,
                        MIN(previous_frequency_mhz)
                            AS min_previous_frequency_mhz,
                        MAX(previous_frequency_mhz)
                            AS max_previous_frequency_mhz,
                        MIN(previous_ppdu_type) AS min_previous_ppdu_type,
                        MAX(previous_ppdu_type) AS max_previous_ppdu_type,
                        MIN(previous_frame_flags) AS min_previous_frame_flags,
                        MAX(previous_frame_flags) AS max_previous_frame_flags,
                        SUM(CASE WHEN comparison_shape_changed=1
                                 THEN 1 ELSE 0 END) AS comparison_shape_changes,
                        SUM(CASE WHEN comparison_metadata_changed=1
                                 THEN 1 ELSE 0 END)
                            AS comparison_metadata_changes,
                        COUNT(comparison_metadata_changed)
                            AS comparison_metadata_samples,
                        GROUP_CONCAT(DISTINCT comparison_change_fields)
                            AS comparison_change_fields,
                        MIN(last_sequence_advance) AS min_sequence_advance,
                        MAX(last_sequence_advance) AS max_sequence_advance,
                        COUNT(sequence_gap_events)
                            AS sequence_diagnostic_samples,
                        SUM(sequence_gap_events) AS sequence_gap_events,
                        SUM(sequence_missing_frames)
                            AS sequence_missing_frames
                FROM segmented
                  GROUP BY bssid,signal_type,attribution_level,protocol,node_id,
                           metric,unit,ap_name,location,link_id,
                           access_point_id,receiver_id,receiver_name,receiver_location,
                           segment_id,bucket_index
                  ORDER BY COALESCE(bssid,''),signal_type,link_id,segment_id,bucket_index
                LIMIT ? OFFSET ?
                """,
                (start, end, stale_after, points - 1, start, bucket_width,
                  limit + 1, offset)).fetchall()
        columns = (
            "bssid", "signal_type", "attribution_level", "protocol", "node_id",
            "metric", "unit", "ap_name", "location",
            "link_id", "access_point_id", "receiver_id", "receiver_name",
            "receiver_location",
             "segment_id", "bucket_index", "first_ts", "last_ts", "ts",
              "value", "motion_score", "min_motion_score",
              "max_motion_score", "min_value", "max_value", "baseline",
              "deviation",
             "min_deviation", "max_deviation", "mean_rssi_dbm",
             "min_rssi_dbm", "max_rssi_dbm", "mean_rssi_baseline_dbm",
             "mean_rssi_deviation_db", "min_rssi_deviation_db",
             "max_rssi_deviation_db", "signal_quality", "count",
             "min_frequency_mhz", "max_frequency_mhz",
             "mean_log_amplitude_delta", "min_log_amplitude_delta",
             "max_log_amplitude_delta",
             "max_shadow_history_frames",
             "mean_shadow_log_amplitude_variance",
             "max_shadow_log_amplitude_variance", "shadow_variance_samples",
             "mean_shadow_normalized_change", "max_shadow_normalized_change",
             "mean_shadow_phase_circular_variance",
             "max_shadow_phase_circular_variance",
             "shadow_phase_variance_samples",
             "mean_shadow_phase_change_rms", "max_shadow_phase_change_rms",
             "mean_shadow_phase_valid_subcarriers",
             "max_shadow_phase_valid_subcarriers",
             "mean_log_amplitude_delta_p10",
             "mean_log_amplitude_delta_p90", "max_log_amplitude_delta_max",
             "min_csi_rssi_dbm", "max_csi_rssi_dbm",
             "min_csi_noise_floor_dbm", "max_csi_noise_floor_dbm",
             "mean_calibration_noise_floor",
            "mean_motion_delta_threshold", "mean_motion_delta_saturation",
            "frequency_change_count", "frequency_changes",
            "min_frame_flags", "max_frame_flags", "frame_flag_samples",
            "nonzero_frame_flag_samples", "min_ppdu_type", "max_ppdu_type",
            "ppdu_type_samples", "min_antenna_count", "max_antenna_count",
            "min_subcarriers", "max_subcarriers",
            "min_previous_antennas", "max_previous_antennas",
            "min_previous_subcarriers", "max_previous_subcarriers",
            "min_previous_frequency_mhz", "max_previous_frequency_mhz",
            "min_previous_ppdu_type", "max_previous_ppdu_type",
            "min_previous_frame_flags", "max_previous_frame_flags",
            "comparison_shape_changes", "comparison_metadata_changes",
            "comparison_metadata_samples", "comparison_change_fields",
            "min_sequence_advance",
            "max_sequence_advance", "sequence_diagnostic_samples",
            "sequence_gap_events", "sequence_missing_frames")
        return [dict(zip(columns, row)) for row in rows]

    def events_between(self, start: float, end: float,
                       limit: int = 1000) -> List[Tuple]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT ts,kind,detail FROM events "
                "WHERE ts >= ? AND ts <= ? ORDER BY ts ASC LIMIT ?",
                (start, end, min(1000, max(1, int(limit))))).fetchall()
            context = self._conn.execute(
                "SELECT ts,kind,detail FROM events "
                "WHERE ts < ? AND kind IN ('calibration_start','calibration_end') "
                "ORDER BY ts DESC LIMIT 1", (start,)).fetchone()
        if context and context[1] == "calibration_start":
            return [context] + rows[:max(0, limit - 1)]
        return rows

    def graph_events_between(self, start: float, end: float,
                             limit: int = 1000) -> List[dict]:
        """Return only meaningful, receiver-attributed signal-graph events.

        The complete event table remains available to diagnostic/history
        consumers. High-rate calibration persistence and other internal
        diagnostics are deliberately excluded from this graph projection.
        """
        limit = min(1000, max(1, int(limit)))
        with self._lock:
            rows = self._conn.execute(
                "SELECT id,ts,kind,detail,receiver_id,technology FROM events "
                "WHERE ts >= ? AND ts <= ? AND kind IN ("
                "?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ORDER BY ts ASC,id ASC LIMIT ?",
                (float(start), float(end), *_GRAPH_EVENT_KINDS, limit),
            ).fetchall()
        result = []
        for event_id, ts, kind, detail, receiver_id, technology in rows:
            try:
                payload = json.loads(detail) if detail else {}
            except (TypeError, ValueError):
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            identity = payload.get("receiver_identity")
            if not isinstance(identity, dict):
                identity = {}
            result.append({
                "id": event_id,
                "ts": ts,
                "kind": kind,
                "detail": detail or "",
                "receiver_id": (
                    receiver_id or identity.get("receiver_id") or
                    payload.get("receiver_id")),
                "technology": (
                    technology or payload.get("measurement_technology") or
                    payload.get("technology")),
            })
        return result

    def recent_samples(self, seconds: float = 600,
                       sensing_mode: Optional[str] = None) -> List[Tuple]:
        cutoff = time.time() - seconds
        with self._lock:
            if sensing_mode is None:
                cur = self._conn.execute(
                    "SELECT ts, energy, state, z FROM samples WHERE ts >= ? "
                    "ORDER BY ts ASC", (cutoff,))
            else:
                cur = self._conn.execute(
                    "SELECT ts, energy, state, z FROM samples "
                    "WHERE ts >= ? AND sensing_mode=? ORDER BY ts ASC",
                    (cutoff, sensing_mode))
            return cur.fetchall()

    def recent_events(self, limit: int = 50) -> List[Tuple]:
        with self._lock:
            cur = self._conn.execute(
                "SELECT ts, kind, detail FROM events ORDER BY ts DESC LIMIT ?",
                (limit,))
            return cur.fetchall()

    def recent_alert_events(self, limit: int = 100) -> List[dict]:
        """Return room/activity, alarm, and arm transitions, newest first."""
        limit = min(200, max(1, int(limit)))
        with self._lock:
            rows = self._conn.execute(
                "SELECT id,ts,kind,detail,armed,technology,receiver_id,"
                "motion_score,sources_json,motion_estimated_location "
                "FROM events WHERE kind IN "
                "('activity_transition','location_transition',"
                "'alarm_trigger','alarm_clear','armed','disarmed',"
                "'transition') "
                "ORDER BY ts DESC,id DESC LIMIT ?",
                (limit,)).fetchall()
        result = []
        for (event_id, ts, kind, detail, armed, technology, receiver_id,
             motion_score, sources_json, motion_estimated_location) in rows:
            try:
                sources = json.loads(sources_json or "[]")
            except (TypeError, ValueError):
                sources = []
            result.append({
                "id": event_id,
                "ts": ts,
                "kind": kind,
                "detail": detail or "",
                "armed": None if armed is None else bool(armed),
                "technology": technology,
                "receiver_id": receiver_id,
                "motion_score": motion_score,
                "sources": sources if isinstance(sources, list) else [],
                "motion_estimated_location": motion_estimated_location,
            })
        return result

    def occupancy_by_hour(self, days: float = 7,
                          sensing_mode: Optional[str] = None) -> List[float]:
        """Average motion energy per hour-of-day over the last `days` days."""
        cutoff = time.time() - days * 86400
        buckets = [0.0] * 24
        counts = [0] * 24
        with self._lock:
            if sensing_mode is None:
                cur = self._conn.execute(
                    "SELECT ts, energy FROM samples WHERE ts >= ?", (cutoff,))
            else:
                cur = self._conn.execute(
                    "SELECT ts, energy FROM samples "
                    "WHERE ts >= ? AND sensing_mode=?",
                    (cutoff, sensing_mode))
            for ts, energy in cur.fetchall():
                hour = time.localtime(ts).tm_hour
                buckets[hour] += energy
                counts[hour] += 1
        return [
            buckets[hour] / counts[hour] if counts[hour] else 0.0
            for hour in range(24)
        ]

    def close(self) -> None:
        with self._lock:
            self._conn.close()
