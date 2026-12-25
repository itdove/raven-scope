"""Fresh-observation confirmation policies, separate from room-state detection."""

from __future__ import annotations

import math
import statistics
from collections import deque
from dataclasses import dataclass
from typing import Dict, Optional, Tuple


SENSITIVITY_LEVELS = {
    # These intentionally reuse the existing room-state energy boundaries.
    # They affect confirmation only; RoomState still sees the original energy.
    "low": "active_enter",
    "medium": "motion_enter",
    "high": "still_enter",
}


@dataclass(frozen=True)
class ConfirmationSettings:
    sensitivity: str = "medium"
    motion_confirmation_seconds: float = 3.0
    motion_confirmation_peaks: int = 3

    def __post_init__(self):
        sensitivity = str(self.sensitivity).lower()
        if sensitivity not in SENSITIVITY_LEVELS:
            raise ValueError("sensitivity must be low, medium, or high")
        object.__setattr__(self, "sensitivity", sensitivity)
        value = self.motion_confirmation_seconds
        if (isinstance(value, bool) or not isinstance(value, (int, float)) or
                not math.isfinite(value) or value <= 0):
            raise ValueError(
                "motion confirmation must be finite and positive")
        if self.motion_confirmation_seconds > 3600:
            raise ValueError("motion confirmation must not exceed 3600 seconds")
        peaks = self.motion_confirmation_peaks
        if isinstance(peaks, bool) or not isinstance(peaks, int):
            raise ValueError("motion confirmation peaks must be an integer")
        if not 1 <= peaks <= 100:
            raise ValueError(
                "motion confirmation peaks must be between 1 and 100")

    def threshold(self, state_config) -> float:
        return float(getattr(state_config, SENSITIVITY_LEVELS[self.sensitivity]))

    def to_dict(self) -> dict:
        return {
            "sensitivity": self.sensitivity,
            "motion_confirmation_seconds": float(
                self.motion_confirmation_seconds),
            "motion_confirmation_peaks": self.motion_confirmation_peaks,
        }


class _PathConfirmation:
    """Confirm one sensor path using only its new, valid observations."""

    def __init__(self, nominal_interval: float):
        self.nominal_interval = max(float(nominal_interval), 0.01)
        self.observation_times = deque(maxlen=12)
        self.candidate_count = 0
        self.first_candidate_ts: Optional[float] = None
        self.last_candidate_ts: Optional[float] = None
        self.last_observation_ts: Optional[float] = None
        self.last_score: Optional[float] = None
        self.confirmed = False
        self.status = "unconfirmed"
        self.reason = "no qualifying fresh motion observations"

    @property
    def cadence(self) -> Optional[float]:
        if len(self.observation_times) < 3:
            return None
        intervals = [
            right - left
            for left, right in zip(
                list(self.observation_times)[:-1],
                list(self.observation_times)[1:])
            if right > left
        ]
        return statistics.median(intervals) if intervals else None

    def _gap_limit(self, duration: float) -> float:
        cadence = self.cadence
        if cadence is None:
            # Until a path has enough observations to estimate its cadence,
            # permit gaps only up to the requested confirmation duration.
            # This lets a slower CSI path learn a plausible cadence while
            # still rejecting an isolated sparse scan (e.g. every 36 seconds).
            return duration
        # A gap longer than the requested confirmation duration cannot prove
        # uninterrupted motion. The cadence term also rejects missing cycles
        # on normally fast paths.
        return min(duration, max(0.5, cadence * 2.5))

    def _clear_candidate(self):
        self.candidate_count = 0
        self.first_candidate_ts = None
        self.last_candidate_ts = None
        self.confirmed = False

    def observe(self, timestamp: float, score: float, valid: bool,
                threshold: float, duration: float) -> bool:
        """Accept one new observation; return whether it newly confirmed."""
        if not valid:
            self.invalidate("measurement is not fresh, connected, and calibrated")
            return False
        if (isinstance(timestamp, bool) or not math.isfinite(timestamp) or
                isinstance(score, bool) or not math.isfinite(score)):
            self.invalidate("measurement timestamp or score is invalid")
            return False
        if (self.last_observation_ts is not None and
                timestamp <= self.last_observation_ts + 0.0002):
            return False

        self.last_score = score
        newly_confirmed = False
        gap_rejected = False
        if self.last_observation_ts is not None:
            gap = timestamp - self.last_observation_ts
            if gap > self._gap_limit(duration):
                self._clear_candidate()
                self.observation_times.clear()
                gap_rejected = True
                self.status = "insufficient_evidence"
                self.reason = (
                    f"fresh-observation gap {gap:.2f}s exceeds the "
                    f"confirmation coverage limit")
        self.last_observation_ts = timestamp
        self.observation_times.append(timestamp)

        if score < threshold:
            self._clear_candidate()
            self.status = "unconfirmed"
            self.reason = "fresh evidence is below the selected sensitivity threshold"
            return False

        if self.candidate_count == 0:
            self.first_candidate_ts = timestamp
        self.candidate_count += 1
        self.last_candidate_ts = timestamp
        if self.candidate_count < 2:
            if not gap_rejected:
                self.status = "confirming"
                self.reason = "collecting fresh observations to estimate cadence"
            return False

        span = self.last_candidate_ts - self.first_candidate_ts
        cadence = self.cadence
        required = (
            max(3, int(math.ceil(duration / cadence)) + 1)
            if cadence and cadence > 0 else 3)
        coverage_ok = (
            span >= duration and self.candidate_count >= required)
        if coverage_ok:
            newly_confirmed = not self.confirmed
            self.confirmed = True
            self.status = "confirmed"
            self.reason = (
                f"{self.candidate_count} fresh observations span "
                f"{span:.2f}s at an estimated {cadence:.2f}s cadence")
        else:
            self.status = "confirming"
            if cadence is not None and cadence > duration:
                self.status = "insufficient_evidence"
                self.reason = (
                    f"estimated cadence {cadence:.2f}s is too sparse for "
                    f"{duration:.2f}s confirmation")
            else:
                self.reason = (
                    f"need {required} fresh observations spanning "
                    f"{duration:.2f}s; have {self.candidate_count} "
                    f"over {span:.2f}s")
        return newly_confirmed

    def invalidate(self, reason: str):
        self._clear_candidate()
        self.observation_times.clear()
        self.last_observation_ts = None
        self.last_score = None
        self.status = "insufficient_evidence"
        self.reason = reason

    def tick(self, now: float, duration: float):
        if self.last_observation_ts is None:
            return
        gap = float(now) - self.last_observation_ts
        if gap > self._gap_limit(duration):
            self.invalidate(
                f"no fresh observation for {gap:.2f}s; confirmation evidence expired")

    def snapshot(self, duration: float) -> dict:
        span = (
            self.last_candidate_ts - self.first_candidate_ts
            if self.candidate_count > 1 else 0.0)
        cadence = self.cadence
        required = (
            max(3, int(math.ceil(duration / cadence)) + 1)
            if cadence and cadence > 0 else 3)
        return {
            "status": self.status,
            "confirmed": self.confirmed,
            "last_score": self.last_score,
            "progress": min(1.0, span / duration),
            "fresh_observations": self.candidate_count,
            "required_observations": required,
            "estimated_interval_seconds": cadence,
            "coverage_seconds": span,
            "reason": self.reason,
        }


class _CsiRollingConfirmation:
    """Confirm bursty CSI motion from distributed evidence in a time window."""

    MIN_WINDOW_SPAN_FRACTION = 0.5

    def __init__(self, nominal_interval: float, required_peaks: int = 3):
        self.nominal_interval = max(float(nominal_interval), 0.01)
        self.required_peaks = int(required_peaks)
        self.observations = deque()
        self.last_observation_ts: Optional[float] = None
        self.last_score: Optional[float] = None
        self.threshold: Optional[float] = None
        self.confirmed = False
        self.status = "unconfirmed"
        self.reason = "no qualifying fresh CSI observations"

    def _gap_limit(self, duration: float) -> float:
        return min(duration, max(0.5, self.nominal_interval * 2.5))

    def _clear(self):
        self.observations.clear()
        self.confirmed = False

    def _window_stats(self, duration: float):
        if not self.observations:
            return [], 0.0
        latest = self.observations[-1][0]
        cutoff = latest - duration
        rows = list(self.observations)
        qualifying = [
            row for row in rows
            if row[0] >= cutoff and row[2]
        ]
        evidence = 0.0
        for left, right in zip(rows, rows[1:]):
            left_ts, left_excess, _left_qualifies = left
            right_ts, right_excess, _right_qualifies = right
            start = max(cutoff, left_ts)
            end = min(latest, right_ts)
            if end <= start or right_ts <= left_ts:
                continue
            span = right_ts - left_ts
            start_value = left_excess + (
                (right_excess - left_excess) * (start - left_ts) / span)
            end_value = left_excess + (
                (right_excess - left_excess) * (end - left_ts) / span)
            evidence += (max(0.0, start_value) +
                         max(0.0, end_value)) * (end - start) / 2.0
        return qualifying, evidence

    def _evaluate(self, duration: float):
        qualifying, evidence = self._window_stats(duration)
        count = len(qualifying)
        span = (
            qualifying[-1][0] - qualifying[0][0]
            if count > 1 else 0.0)
        required_span = duration * self.MIN_WINDOW_SPAN_FRACTION
        threshold = self.threshold if self.threshold is not None else 0.0
        # Require the cutoff's worth of positive score area across half the
        # window, in addition to distinct events and temporal distribution.
        required_evidence = threshold * required_span
        if not self.observations:
            return {
                "qualifying_observations": 0,
                "required_observations": self.required_peaks,
                "coverage_seconds": 0.0,
                "required_coverage_seconds": required_span,
                "accumulated_evidence": 0.0,
                "required_evidence": required_evidence,
                "progress": 0.0,
                "qualifying": [],
            }
        enough = (
            count >= self.required_peaks and
            span >= required_span and
            evidence + 1e-9 >= max(required_evidence, 1e-9))
        if enough:
            self.confirmed = True
            self.status = "confirmed"
            self.reason = (
                f"{count} qualifying observations span {span:.2f}s; "
                f"accumulated excess {evidence:.3f}/"
                f"{required_evidence:.3f} score-seconds in the "
                f"{duration:.2f}s window")
        elif count == 0:
            self.confirmed = False
            self.status = "unconfirmed"
            self.reason = (
                f"no fresh CSI score reached the {threshold:.3f} cutoff "
                f"in the {duration:.2f}s window")
        else:
            self.confirmed = False
            self.status = "confirming"
            reasons = []
            if count < self.required_peaks:
                reasons.append(
                    f"need {self.required_peaks} distinct "
                    f"qualifying observations; have {count}")
            if span < required_span:
                reasons.append(
                    f"qualifying observations span {span:.2f}s; need "
                    f"{required_span:.2f}s distribution")
            if evidence < required_evidence:
                reasons.append(
                    f"accumulated excess {evidence:.3f}; need "
                    f"{required_evidence:.3f} score-seconds")
            self.reason = (
                "; ".join(reasons) +
                f" within a {duration:.2f}s rolling window")
        count_progress = min(
            1.0, count / self.required_peaks)
        span_progress = min(
            1.0, span / max(required_span, 1e-9))
        evidence_progress = min(
            1.0, evidence / max(required_evidence, 1e-9))
        return {
            "qualifying_observations": count,
            "required_observations": self.required_peaks,
            "coverage_seconds": span,
            "required_coverage_seconds": required_span,
            "accumulated_evidence": evidence,
            "required_evidence": required_evidence,
            "progress": min(
                count_progress, span_progress, evidence_progress),
            "qualifying": qualifying,
        }

    def observe(self, timestamp: float, score: float, valid: bool,
                threshold: float, duration: float) -> bool:
        if not valid:
            self.invalidate(
                "measurement is not fresh, connected, and calibrated")
            return False
        if (isinstance(timestamp, bool) or not math.isfinite(timestamp) or
                isinstance(score, bool) or not math.isfinite(score) or
                not math.isfinite(threshold)):
            self.invalidate("measurement timestamp or score is invalid")
            return False
        if (self.last_observation_ts is not None and
                timestamp <= self.last_observation_ts + 0.0002):
            return False

        gap_rejected = False
        if self.last_observation_ts is not None:
            gap = timestamp - self.last_observation_ts
            if gap > self._gap_limit(duration):
                self._clear()
                gap_rejected = True
                self.status = "insufficient_evidence"
                self.reason = (
                    f"fresh-observation gap {gap:.2f}s exceeds the "
                    "CSI confirmation coverage limit")

        self.last_observation_ts = timestamp
        self.last_score = score
        self.threshold = threshold
        excess = max(0.0, score - threshold)
        self.observations.append(
            (timestamp, excess, score >= threshold))
        cutoff = timestamp - duration
        while (len(self.observations) > 1 and
               self.observations[1][0] < cutoff):
            self.observations.popleft()

        was_confirmed = self.confirmed
        stats = self._evaluate(duration)
        if gap_rejected and not stats["qualifying"]:
            self.status = "insufficient_evidence"
            self.reason = (
                f"fresh-observation gap {gap:.2f}s exceeded the CSI "
                "confirmation coverage limit")
        return self.confirmed and not was_confirmed

    def invalidate(self, reason: str):
        self._clear()
        self.last_observation_ts = None
        self.last_score = None
        self.status = "insufficient_evidence"
        self.reason = str(reason)

    def tick(self, now: float, duration: float):
        if self.last_observation_ts is None:
            return
        gap = float(now) - self.last_observation_ts
        if gap > self._gap_limit(duration):
            self.invalidate(
                f"no fresh CSI observation for {gap:.2f}s; "
                "confirmation evidence expired")

    def snapshot(self, duration: float) -> dict:
        stats = self._evaluate(duration)
        return {
            "status": self.status,
            "confirmed": self.confirmed,
            "progress": stats["progress"],
            "fresh_observations": stats["qualifying_observations"],
            "required_observations": stats["required_observations"],
            "coverage_seconds": stats["coverage_seconds"],
            "required_coverage_seconds": stats["required_coverage_seconds"],
            "accumulated_evidence": stats["accumulated_evidence"],
            "required_evidence": stats["required_evidence"],
            "last_score": self.last_score,
            "threshold": self.threshold,
            "reason": self.reason,
        }


class MotionConfirmation:
    """Independent cadence-aware policies for RSSI and CSI paths."""

    def __init__(self, settings: Optional[ConfirmationSettings] = None,
                 nominal_interval: float = 0.4):
        self.settings = settings or ConfirmationSettings()
        self.nominal_interval = max(float(nominal_interval), 0.01)
        self._paths: Dict[
            Tuple[str, str], _PathConfirmation | _CsiRollingConfirmation] = {}
        self._sensor_invalid: Dict[str, str] = {}

    def configure(self, settings: ConfirmationSettings):
        self.settings = settings
        self._paths.clear()
        self._sensor_invalid.clear()

    def observe(self, sensor: str, path_id: str, timestamp: float,
                score: float, valid: bool, threshold: float,
                now: Optional[float] = None) -> bool:
        if sensor not in ("rssi", "csi"):
            raise ValueError("sensor must be rssi or csi")
        key = sensor, str(path_id)
        path = self._paths.get(key)
        if path is None:
            path = (
                _CsiRollingConfirmation(
                    self.nominal_interval,
                    self.settings.motion_confirmation_peaks)
                if sensor == "csi" else
                _PathConfirmation(self.nominal_interval))
            self._paths[key] = path
        self._sensor_invalid.pop(sensor, None)
        return path.observe(
            float(timestamp), float(score), bool(valid), float(threshold),
            self.settings.motion_confirmation_seconds)

    def invalidate_sensor(self, sensor: str, reason: str):
        if sensor not in ("rssi", "csi"):
            return
        self._sensor_invalid[sensor] = str(reason)
        for (path_sensor, _path_id), path in self._paths.items():
            if path_sensor == sensor:
                path.invalidate(reason)

    def mark_sensor_available(self, sensor: str):
        if sensor in ("rssi", "csi"):
            self._sensor_invalid.pop(sensor, None)

    def invalidate_path(self, sensor: str, path_id: str, reason: str):
        path = self._paths.get((sensor, str(path_id)))
        if path:
            path.invalidate(reason)

    def invalidate_bssid(self, bssid: str, reason: str):
        normalized = str(bssid).upper()
        for (_sensor, path_id), path in self._paths.items():
            if path_id == normalized or path_id.endswith("|" + normalized):
                path.invalidate(reason)

    def snapshot(self, raw_motion: bool = False,
                 now: Optional[float] = None,
                 active_sensors=None) -> dict:
        now = 0.0 if now is None else float(now)
        duration = self.settings.motion_confirmation_seconds
        for path in self._paths.values():
            path.tick(now, duration)

        sensors = {}
        for sensor in ("rssi", "csi"):
            paths = [
                dict(path.snapshot(duration), path_id=path_id)
                for (path_sensor, path_id), path in self._paths.items()
                if path_sensor == sensor
            ]
            confirmed = next((path for path in paths if path["confirmed"]), None)
            pending = max(
                (path for path in paths if path["status"] == "confirming"),
                key=lambda path: path["progress"], default=None)
            if confirmed:
                status, reason = "confirmed", confirmed["reason"]
            elif pending:
                status, reason = "confirming", pending["reason"]
            elif sensor in self._sensor_invalid:
                status, reason = (
                    "insufficient_evidence", self._sensor_invalid[sensor])
            elif any(path["status"] == "insufficient_evidence" for path in paths):
                status, reason = (
                    "insufficient_evidence",
                    next(path["reason"] for path in paths
                         if path["status"] == "insufficient_evidence"))
            else:
                status, reason = "unconfirmed", (
                    "no qualifying fresh motion observations")
            sensors[sensor] = {
                "status": status,
                "confirmed": confirmed is not None,
                "progress": pending["progress"] if pending else (
                    1.0 if confirmed else 0.0),
                "reason": reason,
                "paths": paths,
            }
            diagnostic_path = confirmed or pending or max(
                paths, key=lambda path: path["progress"], default=None)
            if diagnostic_path:
                for field in (
                        "fresh_observations", "required_observations",
                        "coverage_seconds", "required_coverage_seconds",
                        "accumulated_evidence", "required_evidence",
                        "last_score", "threshold"):
                    if field in diagnostic_path:
                        sensors[sensor][field] = diagnostic_path[field]

        selected = (
            {"rssi", "csi"} if active_sensors is None
            else set(active_sensors))
        confirmed_sensors = [
            sensor for sensor, detail in sensors.items()
            if sensor in selected and detail["confirmed"]
        ]
        pending_sensors = [
            sensor for sensor, detail in sensors.items()
            if sensor in selected and detail["status"] == "confirming"
        ]
        if confirmed_sensors:
            status = "confirmed"
        elif pending_sensors:
            status = "confirming"
        elif raw_motion:
            status = "insufficient_evidence"
        else:
            status = "unconfirmed"
        progress = max(
            (sensors[sensor]["progress"] for sensor in selected
             if sensor in sensors), default=0.0)
        if confirmed_sensors:
            reason = "confirmed by " + ", ".join(
                sensor.upper() for sensor in confirmed_sensors)
        elif pending_sensors:
            reason = "; ".join(
                sensors[sensor]["reason"] for sensor in pending_sensors)
        elif raw_motion:
            reasons = [
                sensors[sensor]["reason"] for sensor in selected
                if sensor in sensors and
                sensors[sensor]["status"] == "insufficient_evidence"
            ]
            reason = "; ".join(reasons) or (
                "raw motion state is active but no sensor has sufficient "
                "fresh confirmation evidence")
        else:
            reason = "no confirmed motion"
        return {
            "status": status,
            "confirmed": bool(confirmed_sensors),
            "raw_motion": bool(raw_motion),
            "confirmed_sensors": confirmed_sensors,
            "progress": progress,
            "duration_seconds": duration,
            "sensitivity": self.settings.sensitivity,
            "threshold": None,
            "reason": reason,
            "sensors": sensors,
        }
