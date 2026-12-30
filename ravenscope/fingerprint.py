"""Independent, incrementally calibrated room-motion fingerprinting.

Fingerprints are trained from explicitly labelled capture sessions. Runtime
classification is performed by independently validated receiver/transmitter
paths; missing paths are omitted rather than filled with features from a
different session or receiver.
"""

from __future__ import annotations

import hashlib
import json
import math
import statistics
import threading
import time
import uuid
from collections import defaultdict
from copy import deepcopy
from typing import Dict, Iterable, List, Optional, Tuple

from .capture.base import ReceiverMeasurement


_ACTIVITIES = ("EMPTY", "STILL", "MOTION", "ACTIVE")
_MIN_SESSIONS_PER_ROOM = 2
_MIN_VALIDATION_ACCURACY = 0.75
_FUSION_WINDOW_SECONDS = 2.5
_FRESHNESS_SECONDS = 5.0
_MIN_PATH_COVERAGE = 0.5
_MIN_FEATURE_COVERAGE = 0.75
_RECEIVER_SOURCE_SIGNATURE_VERSION = 2
_FEATURES_BY_TYPE = {
    "rssi": ("rssi_dbm", "rssi_variance", "rssi_baseline",
             "rssi_deviation_db", "motion_score", "signal_quality"),
    "csi": ("motion_score", "signal_quality"),
}
_CLASSIFIER_FEATURES_BY_TYPE = {
    "rssi": ("rssi_dbm", "rssi_variance", "motion_score"),
    "csi": ("motion_score",),
}
_SCALE_FLOORS = {
    "rssi_dbm": 1.0,
    "rssi_variance": 0.25,
    "motion_score": 0.05,
}


def _path_id(receiver_id: str, bssid: Optional[str],
             measurement_type: str) -> Tuple[str, Optional[str], str]:
    return receiver_id, bssid.upper() if bssid else None, measurement_type


def _feature_id(path: Tuple[str, Optional[str], str], feature_name: str):
    return path + (feature_name,)


def _median(values: Iterable[float]) -> float:
    return float(statistics.median(list(values)))


def _mean(values: Iterable[float]) -> float:
    values = list(values)
    return float(sum(values) / len(values)) if values else 0.0


def _scale(values: Iterable[float], feature_name: str) -> float:
    values = list(values)
    if len(values) > 1:
        variation = statistics.pstdev(values)
    else:
        variation = 0.0
    return max(_SCALE_FLOORS.get(feature_name, 0.05), variation)


class FingerprintManager:
    """Store labels and classify rooms without changing activity detection."""

    def __init__(self, store):
        self.store = store
        self._lock = threading.RLock()
        self._paths: Dict[Tuple[str, Optional[str], str], dict] = {}
        self._path_frequencies: Dict[
            Tuple[str, Optional[str], str], int] = {}
        self._models: Dict[Tuple[str, Optional[str], str], dict] = {}
        self._path_status: Dict[Tuple[str, Optional[str], str], dict] = {}
        self._last_values: Dict[
            Tuple[str, Optional[str], str, str], float] = {}
        self._last_times: Dict[
            Tuple[str, Optional[str], str, str], float] = {}
        self._rssi_windows: Dict[Tuple[str, Optional[str], str], List[Tuple[float, float]]] = {}
        self._active_measurement_types = None
        self._active_session: Optional[dict] = None
        self._last_snapshot = {}
        self._topology = {}
        self._receiver_sources = {}
        if self.store:
            self.store.interrupt_active_fingerprint_sessions(time.time())
        self.update_topology({})

    @staticmethod
    def _topology_paths(
            topology: dict,
            receiver_sources: Optional[dict] = None
            ) -> Dict[Tuple[str, Optional[str], str], dict]:
        receivers = {
            receiver["id"]: receiver
            for receiver in (topology or {}).get("receivers", ())
        }
        access_points = {
            ap["id"]: ap for ap in (topology or {}).get("access_points", ())
        }
        paths = {}
        for link in (topology or {}).get("sensing_links", ()):
            if not link.get("enabled"):
                continue
            receiver = receivers.get(link.get("receiver"))
            signal_type = link.get("measurement")
            if not receiver or signal_type not in _FEATURES_BY_TYPE:
                continue
            relevant_receiver = {
                key: receiver.get(key)
                for key in (
                    "id", "type", "location", "interface", "node_id",
                    "allowed_sources", "bind_address", "port",
                )
                if key in receiver
            }
            source = (receiver_sources or {}).get(receiver["id"], {})
            monitored = source.get("monitored_source", {})
            source_bssid = (
                monitored.get("mac")
                if monitored.get("resolution") in ("known", "unknown")
                else None)
            source_context_id = source.get("source_context_id")
            ap = next(
                (item for item in (topology or {}).get("access_points", ())
                 if item.get("id") == monitored.get("ap_id")), None)
            attribution = (
                "effective_monitored_source"
                if source_bssid else "receiver")
            source_name = (
                ap.get("name") if ap else
                f"Unresolved effective source · {source_bssid}"
                if source_bssid else
                "Receiver-level source unknown")
            if signal_type == "rssi" and receiver.get("type") == "esp32_csi":
                identity = json.dumps({
                    "receiver": relevant_receiver,
                    "measurement_type": "rssi",
                    "attribution_level": attribution,
                    "source_context_id": source_context_id,
                    "source_filter_mac": monitored.get("mac"),
                    "source_resolution": monitored.get("resolution"),
                    "protocol": "ADR-018",
                }, sort_keys=True, separators=(",", ":"), default=list)
                signature = hashlib.sha256(
                    identity.encode("utf-8")).hexdigest()
                path = _path_id(receiver["id"], source_bssid, signal_type)
                paths[path] = {
                    "receiver_id": receiver["id"],
                    "receiver_name": receiver.get("name", receiver["id"]),
                    "receiver_location": receiver.get("location", ""),
                    "transmitter_bssid": source_bssid,
                    "measurement_type": signal_type,
                    "access_point_id": ap.get("id") if ap else None,
                    "access_point_name": f"{source_name} · RSSI",
                    "access_point_location": ap.get("location", "") if ap else "",
                    "attribution_level": attribution,
                    "source_filter_mac": monitored.get("mac"),
                    "source_resolution": monitored.get("resolution"),
                    "radio_channel": source.get("channel"),
                    "metadata_freshness": source.get(
                        "metadata_freshness", source.get("status")),
                    "path_signature": signature,
                    "path_signature_version":
                        _RECEIVER_SOURCE_SIGNATURE_VERSION,
                }
                continue
            if signal_type == "csi":
                identity = json.dumps({
                    "receiver": relevant_receiver,
                    "measurement_type": signal_type,
                    "attribution_level": attribution,
                    "source_context_id": source_context_id,
                    "source_filter_mac": monitored.get("mac"),
                    "source_resolution": monitored.get("resolution"),
                }, sort_keys=True, separators=(",", ":"), default=list)
                signature = hashlib.sha256(
                    identity.encode("utf-8")).hexdigest()
                path = _path_id(receiver["id"], source_bssid, signal_type)
                paths[path] = {
                    "receiver_id": receiver["id"],
                    "receiver_name": receiver.get("name", receiver["id"]),
                    "receiver_location": receiver.get("location", ""),
                    "transmitter_bssid": source_bssid,
                    "measurement_type": signal_type,
                    "access_point_id": ap.get("id") if ap else None,
                    "access_point_name": f"{source_name} · CSI",
                    "access_point_location": ap.get("location", "") if ap else "",
                    "attribution_level": attribution,
                    "source_filter_mac": monitored.get("mac"),
                    "source_resolution": monitored.get("resolution"),
                    "radio_channel": source.get("channel"),
                    "metadata_freshness": source.get(
                        "metadata_freshness", source.get("status")),
                    "path_signature": signature,
                    "path_signature_version":
                        _RECEIVER_SOURCE_SIGNATURE_VERSION,
                }
                if receiver.get("type") == "esp32_csi":
                    rssi_identity = json.dumps({
                        "receiver": relevant_receiver,
                        "measurement_type": "rssi",
                        "attribution_level": attribution,
                        "source_context_id": source_context_id,
                        "source_filter_mac": monitored.get("mac"),
                        "source_resolution": monitored.get("resolution"),
                        "protocol": "ADR-018",
                    }, sort_keys=True, separators=(",", ":"), default=list)
                    rssi_signature = hashlib.sha256(
                        rssi_identity.encode("utf-8")).hexdigest()
                    rssi_path = _path_id(
                        receiver["id"], source_bssid, "rssi")
                    paths[rssi_path] = {
                        "receiver_id": receiver["id"],
                        "receiver_name": receiver.get("name", receiver["id"]),
                        "receiver_location": receiver.get("location", ""),
                        "transmitter_bssid": source_bssid,
                        "measurement_type": "rssi",
                        "access_point_id": ap.get("id") if ap else None,
                        "access_point_name": f"{source_name} · RSSI",
                        "access_point_location": ap.get("location", "") if ap else "",
                        "attribution_level": attribution,
                        "source_filter_mac": monitored.get("mac"),
                        "source_resolution": monitored.get("resolution"),
                        "radio_channel": source.get("channel"),
                        "metadata_freshness": source.get(
                            "metadata_freshness", source.get("status")),
                        "path_signature": rssi_signature,
                        "path_signature_version":
                            _RECEIVER_SOURCE_SIGNATURE_VERSION,
                    }
                continue
            for ap in access_points.values():
                for bssid in ap.get("bssids", ()):
                    normalized = str(bssid).upper()
                    path = _path_id(receiver["id"], normalized, signal_type)
                    relevant_ap = {
                        key: ap.get(key)
                        for key in (
                            "id", "location", "band", "channel",
                            "frequency_mhz", "width_mhz", "radio_config",
                        )
                        if key in ap
                    }
                    identity = json.dumps({
                        "receiver": relevant_receiver,
                        "access_point": relevant_ap,
                        "transmitter_bssid": normalized,
                        "measurement_type": signal_type,
                    }, sort_keys=True, separators=(",", ":"), default=list)
                    signature = hashlib.sha256(
                        identity.encode("utf-8")).hexdigest()
                    paths[path] = {
                        "receiver_id": receiver["id"],
                        "receiver_name": receiver.get("name", receiver["id"]),
                        "receiver_location": receiver.get("location", ""),
                        "transmitter_bssid": normalized,
                        "measurement_type": signal_type,
                        "access_point_id": ap["id"],
                        "access_point_name": ap.get("name", ap["id"]),
                        "access_point_location": ap.get("location", ""),
                        "path_signature": signature,
                    }
        return paths

    def _current_path_signature(self, path, info: dict) -> str:
        signature = info["path_signature"]
        frequency = self._path_frequencies.get(path)
        if info.get("measurement_type") != "csi" or frequency is None:
            return signature
        identity = f"{signature}|frequency_mhz={frequency}"
        return hashlib.sha256(identity.encode("utf-8")).hexdigest()

    def update_topology(self, topology: dict) -> None:
        with self._lock:
            self._topology = deepcopy(topology or {})
            paths = self._topology_paths(
                self._topology, self._receiver_sources)
            self._reset_changed_path_state_locked(paths)
            self._path_frequencies = {
                path: frequency
                for path, frequency in self._path_frequencies.items()
                if path in paths
            }
            self._paths = paths
            self._rebuild_locked()
            self._last_snapshot = self._make_snapshot_locked({})

    def update_receiver_sources(self, receiver_sources: dict) -> None:
        """Rebuild paths when metadata changes a receiver's monitored source."""
        with self._lock:
            self._receiver_sources = deepcopy(receiver_sources or {})
            paths = self._topology_paths(
                self._topology, self._receiver_sources)
            signatures_unchanged = (
                set(paths) == set(self._paths) and
                all(
                    paths[path].get("path_signature") ==
                    self._paths[path].get("path_signature") and
                    paths[path].get("path_signature_version", 1) ==
                    self._paths[path].get("path_signature_version", 1)
                    for path in paths
                ))
            if signatures_unchanged:
                self._paths = paths
                for path, info in paths.items():
                    status = self._path_status.get(path)
                    if status is not None:
                        status.update(info)
                self._last_snapshot = self._make_snapshot_locked(
                    self._last_values)
                return
            self._reset_changed_path_state_locked(paths)
            self._path_frequencies = {
                path: frequency
                for path, frequency in self._path_frequencies.items()
                if path in paths
            }
            self._paths = paths
            self._rebuild_locked()
            self._last_snapshot = self._make_snapshot_locked(self._last_values)

    def _reset_changed_path_state_locked(self, paths: dict) -> None:
        """Drop rolling runtime data when a fingerprint path identity changes."""
        changed = {
            path for path in set(self._paths) | set(paths)
            if self._paths.get(path, {}).get("path_signature") !=
            paths.get(path, {}).get("path_signature") or
            self._paths.get(path, {}).get("path_signature_version", 1) !=
            paths.get(path, {}).get("path_signature_version", 1)
        }
        if not changed:
            return
        self._path_frequencies = {
            path: frequency for path, frequency in self._path_frequencies.items()
            if path not in changed
        }
        self._rssi_windows = {
            path: values for path, values in self._rssi_windows.items()
            if path not in changed
        }
        for feature in list(self._last_values):
            if feature[:3] in changed:
                self._last_values.pop(feature, None)
                self._last_times.pop(feature, None)

    def start_session(self, room_id: str, activity: str,
                      now: Optional[float] = None) -> dict:
        if not self.store:
            raise ValueError("fingerprint calibration requires database storage")
        room_id = str(room_id or "").strip()
        activity = str(activity or "").strip().upper()
        if not room_id or len(room_id) > 80:
            raise ValueError("room identifier must contain 1 to 80 characters")
        if activity not in _ACTIVITIES:
            raise ValueError("activity must be EMPTY, STILL, MOTION, or ACTIVE")
        now = time.time() if now is None else float(now)
        with self._lock:
            if self._active_session:
                raise ValueError("a fingerprint capture session is already active")
            session = {
                "session_id": uuid.uuid4().hex,
                "room_id": room_id,
                "activity": activity,
                "started_at": now,
                "status": "active",
            }
            self.store.start_fingerprint_session(
                session["session_id"], room_id, activity, now)
            self._active_session = session
            self._last_snapshot = self._make_snapshot_locked(self._last_values)
            return self.snapshot()

    def stop_session(self, now: Optional[float] = None) -> dict:
        now = time.time() if now is None else float(now)
        with self._lock:
            session = self._active_session
            if not session:
                raise ValueError("there is no active fingerprint capture session")
            minimum_seconds = 60.0 if session["activity"] == "MOTION" else 30.0
            duration = max(0.0, now - session["started_at"])
            complete = duration >= minimum_seconds
            self.store.finish_fingerprint_session(
                session["session_id"], now, complete=complete)
            self._active_session = None
            self._rebuild_locked()
            self._last_snapshot = self._make_snapshot_locked(self._last_values)
            result = self.snapshot()
            result["last_session"] = {
                "room_id": session["room_id"],
                "activity": session["activity"],
                "duration_seconds": round(duration, 1),
                "status": "complete" if complete else "incomplete",
                "minimum_seconds": minimum_seconds,
            }
            return result

    def reset_room(self, room_id: str) -> dict:
        """Remove one room's saved training captures and rebuild the model."""
        if not self.store:
            raise ValueError("fingerprint training requires database storage")
        room_id = str(room_id or "").strip()
        if not room_id or len(room_id) > 80:
            raise ValueError("room identifier must contain 1 to 80 characters")
        with self._lock:
            if (self._active_session and
                    self._active_session["room_id"] == room_id):
                raise ValueError(
                    "stop the active capture for this room before resetting it")
            removed = self.store.delete_fingerprint_room(room_id)
            self._rebuild_locked()
            self._last_snapshot = self._make_snapshot_locked(self._last_values)
            result = self.snapshot()
            result["last_reset"] = {
                "room_id": room_id,
                **removed,
            }
            return result

    def observe(self, measurements: Iterable[dict],
                now: Optional[float] = None,
                measurement_types: Optional[Iterable[str]] = None) -> dict:
        now = time.time() if now is None else float(now)
        with self._lock:
            self._active_measurement_types = (
                None if measurement_types is None
                else frozenset(measurement_types))
            current = {}
            current_times = {}
            rows = []
            frequency_changed = False
            for raw_measurement in measurements or ():
                try:
                    measurement = (
                        raw_measurement if isinstance(
                            raw_measurement, ReceiverMeasurement)
                        else ReceiverMeasurement.from_mapping(raw_measurement))
                except (TypeError, ValueError):
                    continue
                if not measurement.connected or not measurement.fresh:
                    continue
                receiver_id = measurement.receiver_id
                bssid = measurement.transmitter_bssid
                signal_type = measurement.measurement_type
                if (self._active_measurement_types is not None and
                        signal_type not in self._active_measurement_types):
                    continue
                path = _path_id(receiver_id, bssid, signal_type)
                path_info = self._paths.get(path)
                if not path_info:
                    continue
                if (signal_type == "csi" and
                        measurement.frequency_mhz is not None):
                    previous_frequency = self._path_frequencies.get(path)
                    if previous_frequency != measurement.frequency_mhz:
                        self._path_frequencies[path] = (
                            measurement.frequency_mhz)
                        frequency_changed = True
                ts = measurement.timestamp
                features = self._features_for(
                    path, signal_type, measurement.features, ts)
                for feature_name, feature_value in features.items():
                    feature = _feature_id(path, feature_name)
                    current[feature] = feature_value
                    current_times[feature] = ts
                    if self._active_session:
                        rows.append({
                            "ts": ts,
                            "receiver_id": receiver_id,
                            "transmitter_bssid": bssid,
                            "measurement_type": signal_type,
                            "feature_name": feature_name,
                            "value": feature_value,
                            "path_signature_version": int(
                                path_info.get("path_signature_version", 1)),
                            "path_signature": self._current_path_signature(
                                path, path_info),
                        })
            self._last_values = current
            self._last_times = current_times
            if self.store and self._active_session and rows:
                self.store.log_fingerprint_features(
                    self._active_session["session_id"], rows)
            if frequency_changed:
                self._rebuild_locked()
            self._last_snapshot = self._make_snapshot_locked(current, now)
            return self.snapshot()

    def _features_for(
            self, path: Tuple[str, Optional[str], str], signal_type: str,
            source_features: dict, ts: float) -> dict:
        features = {
            name: float(value)
            for name, value in source_features.items()
            if name in _FEATURES_BY_TYPE.get(signal_type, ())
        }
        if signal_type == "rssi":
            value = features.get("rssi_dbm")
            if value is None:
                return features
            window = self._rssi_windows.setdefault(path, [])
            window.append((ts, value))
            while window and ts - window[0][0] > 5.0:
                window.pop(0)
            if len(window) >= 5:
                average = _mean(sample for _sample_ts, sample in window)
                features["rssi_dbm"] = average
                features["rssi_variance"] = _mean(
                    (sample - average) ** 2 for _sample_ts, sample in window)
        elif signal_type == "csi" and "motion_score" not in features:
            return features
        return features

    def _rebuild_locked(self) -> None:
        self._models = {}
        self._path_status = {}
        if not self.store:
            for path, info in self._paths.items():
                self._path_status[path] = {
                    **info, "status": "Needs Calibration",
                    "reason": "Persistent fingerprint storage is disabled.",
                }
            return

        history = self.store.fingerprint_feature_rows()
        records_by_path = defaultdict(list)
        historical_signatures = defaultdict(set)
        for row in history:
            path = _path_id(
                row["receiver_id"], row["transmitter_bssid"],
                row["measurement_type"])
            signature_version = int(row.get("path_signature_version", 1))
            signature = (signature_version, row["path_signature"])
            historical_signatures[path].add(signature)
            records_by_path[(path, *signature)].append(row)

        for path, info in self._paths.items():
            signature = self._current_path_signature(path, info)
            signature_version = int(info.get("path_signature_version", 1))
            rows = records_by_path.get(
                (path, signature_version, signature), [])
            has_old = any(
                old_version != signature_version or old_signature != signature
                for old_version, old_signature
                in historical_signatures.get(path, set()))
            model = self._build_path_model(rows, info)
            if model:
                self._models[path] = model
                status, reason = "Calibrated", (
                    f"Independent validation accuracy {model['accuracy']:.0%}.")
            elif rows:
                status, reason = "Partially Calibrated", (
                    "More labeled quiet-baseline or room-motion sessions are needed.")
            elif has_old:
                old_versions = sorted({
                    version
                    for version, _old_signature
                    in historical_signatures.get(path, set())
                })
                version_note = (
                    f" Fingerprint signature version {old_versions[-1]} "
                    f"does not match current version {signature_version}; "
                    "recapture is required."
                    if old_versions and signature_version not in old_versions
                    else "")
                status, reason = "Stale", (
                    "Receiver, source attribution, or radio configuration "
                    f"changed.{version_note}")
            else:
                status, reason = "Needs Calibration", (
                    "Capture a quiet baseline and labeled room motion.")
            self._path_status[path] = {
                **info, "status": status, "reason": reason,
                "path_signature_version": signature_version,
                "frequency_mhz": self._path_frequencies.get(path),
                "validation_accuracy": (
                    model["accuracy"] if model else None),
            }

        for path, signatures in historical_signatures.items():
            if path in self._paths:
                continue
            signature_version, signature = (
                sorted(signatures)[-1] if signatures else (1, ""))
            self._path_status[path] = {
                "receiver_id": path[0],
                "transmitter_bssid": path[1],
                "measurement_type": path[2],
                "path_signature": signature,
                "path_signature_version": signature_version,
                "status": "Stale",
                "archived": True,
                "reason": "Receiver path is no longer enabled; history is retained.",
            }

    def _build_path_model(self, rows: List[dict], info: dict) -> Optional[dict]:
        if not rows:
            return None
        session_rows = defaultdict(list)
        for row in rows:
            session_rows[row["session_id"]].append(row)
        vectors = defaultdict(dict)
        session_labels = {}
        for session_id, samples in session_rows.items():
            first = samples[0]
            session_labels[session_id] = (
                first["room_id"], first["activity"])
            by_feature = defaultdict(list)
            for sample in samples:
                by_feature[sample["feature_name"]].append(
                    float(sample["value"]))
            vectors[session_id] = {
                name: _median(values) for name, values in by_feature.items()
            }

        quiet_sessions = [
            session_id for session_id, (_room, activity) in session_labels.items()
            if activity == "EMPTY"
        ]
        motion_by_room = defaultdict(list)
        for session_id, (room, activity) in session_labels.items():
            if activity == "MOTION":
                motion_by_room[room].append(session_id)
        if (not quiet_sessions or len(motion_by_room) < 2 or
                any(len(items) < _MIN_SESSIONS_PER_ROOM
                    for items in motion_by_room.values())):
            return None

        feature_names = set.intersection(*(
            set(vectors[session_id]) for session_id in quiet_sessions))
        all_motion_sessions = [
            session_id
            for session_ids in motion_by_room.values()
            for session_id in session_ids
        ]
        if not all_motion_sessions:
            return None
        feature_names.intersection_update(*(
            set(vectors[session_id]) for session_id in all_motion_sessions))
        eligible = set(
            _CLASSIFIER_FEATURES_BY_TYPE.get(info["measurement_type"], ()))
        feature_names.intersection_update(eligible)
        if not feature_names:
            return None

        baseline = {
            name: _median(
                vectors[session_id][name] for session_id in quiet_sessions)
            for name in sorted(feature_names)
        }
        records = []
        for room, session_ids in motion_by_room.items():
            for session_id in session_ids:
                records.append((
                    room, session_id, {
                        name: vectors[session_id][name] - baseline[name]
                        for name in feature_names
                    }))
        accuracy = self._validate_path(records, feature_names)
        if accuracy < _MIN_VALIDATION_ACCURACY:
            return None

        scales = {
            name: _scale(
                (values[name] for _room, _session, values in records), name)
            for name in feature_names
        }
        centers = {}
        for room in motion_by_room:
            room_records = [
                values for record_room, _session, values in records
                if record_room == room
            ]
            centers[room] = {
                name: _mean(record[name] for record in room_records)
                for name in feature_names
            }
        return {
            "path": _path_id(
                info["receiver_id"], info["transmitter_bssid"],
                info["measurement_type"]),
            "path_signature": rows[0]["path_signature"],
            "path_signature_version": int(
                rows[0].get("path_signature_version", 1)),
            "feature_names": sorted(feature_names),
            "baseline": baseline,
            "scales": scales,
            "centers": centers,
            "accuracy": accuracy,
            "sessions_per_room": {
                room: len(sessions) for room, sessions in motion_by_room.items()
            },
        }

    @staticmethod
    def _validate_path(records, feature_names) -> float:
        correct = 0
        total = 0
        for held_index, (actual, _session, held_values) in enumerate(records):
            training = records[:held_index] + records[held_index + 1:]
            rooms = {room for room, _sid, _values in training}
            if len(rooms) < 2:
                continue
            centers = {}
            scales = {}
            for room in rooms:
                room_values = [
                    values for label, _sid, values in training
                    if label == room
                ]
                centers[room] = {
                    name: _mean(values[name] for values in room_values)
                    for name in feature_names
                }
                scales[room] = {
                    name: _scale(
                        (values[name] for values in room_values), name)
                    for name in feature_names
                }
            scores = {}
            for room in rooms:
                scores[room] = _mean(
                    ((held_values[name] - centers[room][name]) /
                     scales[room][name]) ** 2
                    for name in feature_names)
            prediction = min(scores, key=scores.get)
            correct += prediction == actual
            total += 1
        return correct / total if total else 0.0

    def _make_snapshot_locked(self, current, now: Optional[float] = None) -> dict:
        now = time.time() if now is None else float(now)
        measurement_types = self._active_measurement_types
        visible_paths = {
            path for path in self._paths
            if measurement_types is None or path[2] in measurement_types
        }
        if measurement_types is not None and "csi" in measurement_types:
            csi_paths = [path for path in visible_paths if path[2] == "csi"]
            receivers = {path[0] for path in csi_paths}
            for receiver_id in receivers:
                receiver_path = (receiver_id, None, "csi")
                transmitter_paths = [
                    path for path in csi_paths
                    if path[0] == receiver_id and path[1] is not None
                ]
                has_receiver_sample = any(
                    key[:3] == receiver_path for key in current)
                sampled_transmitters = {
                    path for path in transmitter_paths
                    if any(key[:3] == path for key in current)
                }
                if has_receiver_sample or not sampled_transmitters:
                    visible_paths.difference_update(transmitter_paths)
                else:
                    visible_paths.discard(receiver_path)
                    visible_paths.difference_update(
                        set(transmitter_paths) - sampled_transmitters)
        path_statuses = [
            status for path, status in self._path_status.items()
            if path in visible_paths
        ]
        calibrated = [
            path for path in visible_paths if path in self._models
        ]
        active_path_count = len(visible_paths)
        if not active_path_count:
            status = "No active sensing technology"
        elif calibrated:
            status = (
                "Calibrated" if len(calibrated) == active_path_count
                else "Partially Calibrated")
        elif any(item.get("status") == "Stale" for item in path_statuses):
            status = "Stale"
        else:
            status = "Needs Calibration"

        live_paths = []
        active_models = {
            path: model for path, model in self._models.items()
            if path in visible_paths
        }
        for path, model in active_models.items():
            info = self._paths.get(path, {})
            if self._current_path_signature(path, info) != model["path_signature"]:
                continue
            available = []
            for name in model["feature_names"]:
                feature = _feature_id(path, name)
                value = current.get(feature)
                timestamp = self._last_times.get(feature)
                if (value is None or timestamp is None or
                        not math.isfinite(float(value))):
                    continue
                age = now - timestamp
                if age < -0.5 or age > _FRESHNESS_SECONDS:
                    continue
                available.append((name, float(value), timestamp))
            expected_feature_count = len(model["feature_names"])
            feature_coverage = (
                len(available) / expected_feature_count
                if expected_feature_count else 0.0)
            if feature_coverage < _MIN_FEATURE_COVERAGE:
                continue
            path_timestamp = max(timestamp for _name, _value, timestamp in available)
            available = [
                (name, value, timestamp)
                for name, value, timestamp in available
                if path_timestamp - timestamp <= _FUSION_WINDOW_SECONDS
            ]
            feature_coverage = len(available) / expected_feature_count
            if feature_coverage < _MIN_FEATURE_COVERAGE:
                continue
            values = {name: value for name, value, _timestamp in available}
            distances = {}
            for room, center in model["centers"].items():
                distances[room] = _mean(
                    ((float(values[name]) - model["baseline"][name] -
                      center[name]) / model["scales"][name]) ** 2
                    for name in values if name in center)
            if not distances:
                continue
            live_paths.append({
                "timestamp": path_timestamp,
                "distances": distances,
                "room_set": tuple(sorted(distances)),
                "path": path,
                "feature_coverage": feature_coverage,
                "feature_count": len(available),
                "expected_feature_count": expected_feature_count,
            })

        newest_timestamp = max(
            (item["timestamp"] for item in live_paths),
            default=None)
        if newest_timestamp is not None:
            live_paths = [
                item for item in live_paths
                if newest_timestamp - item["timestamp"] <= _FUSION_WINDOW_SECONDS
            ]
        # Only fuse paths trained for the same room set. Paths collected for
        # different subsets are not treated as if they had observed every room.
        room_cohorts = defaultdict(list)
        for item in live_paths:
            room_cohorts[item["room_set"]].append(item)
        if room_cohorts:
            selected_rooms = max(
                room_cohorts,
                key=lambda room_set: (
                    len(room_cohorts[room_set]), len(room_set), room_set))
            live_paths = room_cohorts[selected_rooms]
        used_models = len(live_paths)
        best_path_distance = min(
            (math.sqrt(min(item["distances"].values()))
             for item in live_paths),
            default=float("inf"))
        path_coverage = (
            used_models / len(active_models) if active_models else 0.0)
        live_scores = defaultdict(list)
        if (used_models and
                path_coverage >= _MIN_PATH_COVERAGE):
            for item in live_paths:
                distances = item["distances"]
                scaled = {
                    room: math.exp(-0.5 * min(distance, 60.0))
                    for room, distance in distances.items()
                }
                denominator = sum(scaled.values()) or 1.0
                for room, score in scaled.items():
                    live_scores[room].append(score / denominator)
        room_scores = {
            room: _mean(scores) for room, scores in live_scores.items()
        }
        room = None
        confidence = 0.0
        decision = "unknown"
        if room_scores:
            ranked = sorted(
                room_scores.items(), key=lambda item: item[1], reverse=True)
            candidate, top = ranked[0]
            second = ranked[1][1] if len(ranked) > 1 else 0.0
            margin = top - second
            confidence = top
            if best_path_distance > 3.0:
                decision = "unknown"
            elif top < 0.55 or margin < 0.15:
                decision = "ambiguous"
            else:
                decision = "localized"
                room = candidate

        active_session = deepcopy(self._active_session)
        if active_session:
            active_session["elapsed_seconds"] = round(
                max(0.0, now - active_session["started_at"]), 1)
            active_session["minimum_seconds"] = (
                60 if active_session["activity"] == "MOTION" else 30)
        sessions = (
            self.store.fingerprint_sessions() if self.store else [])
        rooms = sorted({
            item["room_id"] for item in sessions
            if item["status"] == "complete" and item["activity"] == "MOTION"
        })
        training_rooms = {}
        for item in sessions:
            training_entry = training_rooms.setdefault(item["room_id"], {
                "room_id": item["room_id"],
                "sessions": 0,
                "completed_sessions": 0,
                "activities": set(),
            })
            training_entry["sessions"] += 1
            training_entry["completed_sessions"] += (
                item["status"] == "complete")
            training_entry["activities"].add(item["activity"])
        training_rooms = [
            {
                **training_entry,
                "activities": sorted(training_entry["activities"]),
            }
            for _room_id, training_entry in sorted(training_rooms.items())
        ]
        training_by_room = {
            item["room_id"]: item for item in training_rooms
        }
        room_cohorts = defaultdict(lambda: defaultdict(int))
        for model in active_models.values():
            room_set = tuple(sorted(model["centers"]))
            for room_id in room_set:
                room_cohorts[room_id][room_set] += 1
        room_ids = set(room_cohorts)
        room_ids.update(
            item["room_id"] for item in training_rooms
            if any(activity != "EMPTY" for activity in item["activities"]))
        room_fingerprints = []
        for room_id in sorted(room_ids):
            cohorts = room_cohorts.get(room_id, {})
            best_cohort_count = max(cohorts.values(), default=0)
            if active_models:
                coverage = best_cohort_count / len(active_models)
            else:
                coverage = 0.0
            required_paths = math.ceil(
                len(active_models) * _MIN_PATH_COVERAGE)
            training = training_by_room.get(room_id, {})
            activities = training.get("activities", [])
            if best_cohort_count and best_cohort_count >= required_paths:
                room_status = "fingerprinted"
            elif best_cohort_count:
                room_status = "partial"
            elif "MOTION" in activities:
                room_status = "training"
            else:
                room_status = "needs_motion"
            room_fingerprints.append({
                "room_id": room_id,
                "status": room_status,
                "validated_path_count": best_cohort_count,
                "active_path_count": len(active_models),
                "path_coverage": round(coverage, 3),
                "sessions": training.get("sessions", 0),
                "completed_sessions": training.get("completed_sessions", 0),
                "activities": activities,
            })
        rooms = [
            item["room_id"] for item in room_fingerprints
            if item["status"] == "fingerprinted"
        ]
        return {
            "status": status,
            "decision": decision,
            "room_id": room,
            "confidence": round(confidence, 3),
            "storage_enabled": self.store is not None,
            "validated_path_count": len(calibrated),
            "active_path_count": active_path_count,
            "runtime_path_count": used_models,
            "path_coverage": round(path_coverage, 3),
            "timestamp_skew_seconds": (
                round(newest_timestamp - min(
                    item["timestamp"] for item in live_paths), 3)
                if used_models and newest_timestamp is not None else None),
            "fusion_window_seconds": _FUSION_WINDOW_SECONDS,
            "freshness_seconds": _FRESHNESS_SECONDS,
            "minimum_feature_coverage": _MIN_FEATURE_COVERAGE,
            "runtime_paths": [
                {
                    "receiver_id": item["path"][0],
                    "transmitter_bssid": item["path"][1],
                    "measurement_type": item["path"][2],
                    "attribution_level": self._paths.get(
                        item["path"], {}).get("attribution_level", "receiver"),
                    "access_point_name": self._paths.get(
                        item["path"], {}).get("access_point_name", ""),
                    "radio_channel": self._paths.get(
                        item["path"], {}).get("radio_channel"),
                    "timestamp": item["timestamp"],
                    "age_seconds": round(now - item["timestamp"], 3),
                    "feature_coverage": round(item["feature_coverage"], 3),
                    "feature_count": item["feature_count"],
                    "expected_feature_count": item["expected_feature_count"],
                }
                for item in live_paths
            ],
            "minimum_sessions_per_room": _MIN_SESSIONS_PER_ROOM,
            "rooms": rooms,
            "room_fingerprints": room_fingerprints,
            "training_rooms": training_rooms,
            "sessions_total": len(sessions),
            "sessions": [
                {
                    "room_id": item["room_id"],
                    "activity": item["activity"],
                    "started_at": item["started_at"],
                    "ended_at": item["ended_at"],
                    "status": item["status"],
                }
                for item in sessions[-50:]
            ],
            "paths": sorted(
                path_statuses,
                key=lambda item: (
                    item.get("receiver_name", item["receiver_id"]),
                    item.get("transmitter_bssid") or "",
                    item["measurement_type"])),
            "active_session": active_session,
            "message": (
                "Room localization is independently validated."
                if decision == "localized" else
                "Room signal is ambiguous; no location is asserted."
                if decision == "ambiguous" else
                "No validated live fingerprint path is available."
                if not used_models else
                "Fresh validated path coverage is below the required threshold."
                if path_coverage < _MIN_PATH_COVERAGE else
                "Live features do not match a room fingerprint reliably."
            ),
        }

    def snapshot(self) -> dict:
        with self._lock:
            return deepcopy(self._last_snapshot)
