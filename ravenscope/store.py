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
    baseline REAL,
    quality REAL,
    metric TEXT NOT NULL,
    unit TEXT NOT NULL,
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
    "node_id", "value", "baseline", "quality", "metric", "unit",
)


class Store:
    def __init__(self, path: str = "ravenscope.db", retention_days: float = 30.0):
        self.path = path
        self.retention_days = retention_days
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.executescript(_SCHEMA)
        self._migrate_event_history()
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
        self._migrate_signal_link_samples()
        self._conn.commit()
        self._last_sample_write = 0.0
        self._last_prune = 0.0
        self.prune()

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
                ("node_id", "INTEGER")):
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
                    baseline REAL,
                    quality REAL,
                    metric TEXT NOT NULL,
                    unit TEXT NOT NULL,
                    PRIMARY KEY (ts, link_id)
                )
            """)
            select = []
            for name in _SIGNAL_LINK_COLUMNS:
                if name in columns:
                    select.append(name)
                elif name == "attribution_level":
                    select.append(
                        "CASE WHEN bssid IS NULL THEN 'receiver' "
                        "ELSE 'transmitter' END")
                elif name == "protocol":
                    select.append("''")
                elif name == "node_id":
                    select.append("NULL")
                elif name in ("access_point_name", "access_point_location"):
                    select.append("''")
                else:
                    raise RuntimeError(
                        f"signal history migration is missing {name}")
            names = ",".join(_SIGNAL_LINK_COLUMNS)
            self._conn.execute(
                "INSERT INTO signal_link_samples_receiver_scope "
                f"({names}) SELECT {','.join(select)} "
                "FROM signal_link_samples")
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
        """Persist only authorized transmitter or receiver-scoped CSI routes."""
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
                value = float(measurement["value"])
                baseline = measurement.get("baseline")
                baseline = float(baseline) if baseline is not None else None
                quality = measurement.get("quality")
                quality = float(quality) if quality is not None else None
                metric = str(measurement["metric"])
                unit = str(measurement["unit"])
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
            valid_identity = (
                attribution_level == "receiver" and
                signal_type == "csi" and bssid is None and
                access_point_id in ("", "None"))
            if (attribution_level == "transmitter" and
                    bssid is not None and access_point_id not in ("", "None")):
                valid_identity = True
            if ((receiver_id, bssid, signal_type) not in allowed or
                    not link_id or
                    not receiver_id or not receiver_name or
                    (bssid is not None and
                     not _BSSID_PATTERN.fullmatch(bssid)) or
                    not valid_identity or
                    not math.isfinite(ts) or not math.isfinite(value) or
                    (baseline is not None and not math.isfinite(baseline)) or
                    (quality is not None and not math.isfinite(quality)) or
                    signal_type not in ("rssi", "csi") or
                    not metric or not unit):
                continue
            rows.append((
                round(ts, 3), link_id,
                access_point_id if access_point_id != "None" else None,
                access_point_name, access_point_location, bssid,
                receiver_id, receiver_name, receiver_location, signal_type,
                attribution_level, protocol, node_id, value, baseline,
                quality, metric, unit))
        if not rows:
            return 0
        with self._lock:
            try:
                cursor = self._conn.executemany(
                    "INSERT OR IGNORE INTO signal_link_samples "
                    "(ts,link_id,access_point_id,access_point_name,"
                    "access_point_location,bssid,receiver_id,receiver_name,"
                    "receiver_location,signal_type,attribution_level,protocol,"
                    "node_id,value,baseline,quality,metric,unit) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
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
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
            if (not math.isfinite(ts) or not math.isfinite(value) or
                    not receiver_id or
                    (bssid and not _BSSID_PATTERN.fullmatch(bssid)) or
                    measurement_type not in ("rssi", "csi") or
                    not feature_name or not signature):
                continue
            rows.append((
                session_id, ts, receiver_id, bssid,
                measurement_type, feature_name, value, signature))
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
                    "measurement_type,feature_name,value,path_signature) "
                    "VALUES (?,?,?,?,?,?,?,?)",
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
                "f.feature_name,f.value,f.path_signature "
                "FROM fingerprint_features f JOIN fingerprint_sessions s "
                "ON s.session_id=f.session_id "
                "WHERE s.status='complete' ORDER BY f.ts").fetchall()
        keys = (
            "session_id", "room_id", "activity", "session_started_at",
            "session_ended_at", "ts", "receiver_id", "transmitter_bssid",
            "measurement_type", "feature_name", "value", "path_signature")
        return [dict(zip(keys, row)) for row in rows]

    def signal_bounds(self) -> Tuple[Optional[float], Optional[float]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT MIN(ts), MAX(ts) FROM signal_link_samples").fetchone()
        return row[0], row[1]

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
                            node_id,value,baseline,quality,metric,
                            unit,access_point_name AS ap_name,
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
                       AVG(value) AS value, MIN(value) AS min_value,
                       MAX(value) AS max_value, AVG(baseline) AS baseline,
                       AVG(value-baseline) AS deviation,
                       MIN(value-baseline) AS min_deviation,
                       MAX(value-baseline) AS max_deviation,
                       AVG(quality) AS signal_quality, COUNT(*) AS count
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
            "value", "min_value", "max_value", "baseline", "deviation",
            "min_deviation", "max_deviation", "signal_quality", "count")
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
        """Return monitor-state, alarm, and arm-state transitions, newest first."""
        limit = min(200, max(1, int(limit)))
        with self._lock:
            rows = self._conn.execute(
                "SELECT id,ts,kind,detail,armed,technology,receiver_id,"
                "motion_score,sources_json,motion_estimated_location "
                "FROM events WHERE kind IN "
                "('activity_transition','location_transition',"
                "'alarm_trigger','alarm_clear',"
                "'armed','disarmed') OR (kind='transition' AND armed IS NULL) "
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
