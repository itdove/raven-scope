"""Verified ESP32-S3/RuView ADR-018 CSI-over-UDP capture."""

from __future__ import annotations

import ipaddress
import json
import math
import os
import shutil
import socket
import statistics
import struct
import time
from copy import deepcopy
from collections import deque
from dataclasses import dataclass, field
from typing import Dict, Optional, Tuple

from .base import CaptureBackend

_CSI_MAGIC = 0xC5110001
_CSI_HEADER = struct.Struct("<IBBHIIbbBB")
_SOURCE_MAC_DIAG_MAGIC = b"RSMD"
_SOURCE_MAC_DIAG_HEADER = struct.Struct("<4sBBBBI")
_SOURCE_MAC_DIAG_ENTRY = struct.Struct("<6sI")
_SOURCE_MAC_DIAG_MAX = 16
_CSI_FIRST_WORD_SANITIZED = 1 << 5
_MAX_SUBCARRIERS = 512
_MAX_ANTENNAS = 4
_SHADOW_WINDOW_FRAMES = 32
_IQ_CAPTURE_MAX_BYTES = 64 * 1024 * 1024
_IQ_CAPTURE_MIN_FREE_BYTES = 64 * 1024 * 1024
_IQ_CAPTURE_END_RESERVE_BYTES = 512


@dataclass(frozen=True)
class CsiFrame:
    node_id: int
    antennas: int
    subcarriers: int
    frequency_mhz: int
    sequence: int
    rssi_dbm: int
    noise_floor_dbm: int
    ppdu_type: int
    flags: int
    iq_pairs: Tuple[Tuple[int, int], ...]
    amplitudes: Tuple[float, ...]
    phases: Tuple[Optional[float], ...]


def _sanitize_subcarrier_phase(
        phases: Tuple[Optional[float], ...],
        antennas: int,
        subcarriers: int) -> Tuple[Optional[float], ...]:
    """Remove per-frame linear phase offset/slope for shadow comparisons."""
    sanitized = [None] * len(phases)
    for antenna in range(antennas):
        start = antenna * subcarriers
        valid = [
            (subcarrier, phases[start + subcarrier])
            for subcarrier in range(subcarriers)
            if phases[start + subcarrier] is not None
        ]
        if len(valid) < 8:
            continue

        unwrapped = []
        previous_phase = None
        previous_unwrapped = None
        for index, phase in valid:
            if previous_phase is None:
                current = phase
            else:
                difference = math.atan2(
                    math.sin(phase - previous_phase),
                    math.cos(phase - previous_phase))
                current = previous_unwrapped + difference
            unwrapped.append((index, current))
            previous_phase = phase
            previous_unwrapped = current

        mean_index = math.fsum(
            index for index, _phase in unwrapped) / len(unwrapped)
        mean_phase = math.fsum(
            phase for _index, phase in unwrapped) / len(unwrapped)
        denominator = math.fsum(
            (index - mean_index) ** 2 for index, _phase in unwrapped)
        if denominator <= 0:
            continue
        slope = math.fsum(
            (index - mean_index) * (phase - mean_phase)
            for index, phase in unwrapped) / denominator
        for index, phase in unwrapped:
            residual = phase - (mean_phase + slope * (index - mean_index))
            sanitized[start + index] = math.atan2(
                math.sin(residual), math.cos(residual))
    return tuple(sanitized)


class CsiIqCapture:
    """Write a short, labeled capture of authorized raw CSI I/Q frames."""

    def __init__(self, path: str, quiet_seconds: float = 30.0,
                 movement_seconds: float = 30.0,
                 monotonic_clock=time.monotonic,
                 wall_clock=time.time,
                 max_bytes: int = _IQ_CAPTURE_MAX_BYTES,
                 min_free_bytes: int = _IQ_CAPTURE_MIN_FREE_BYTES,
                 free_space_check_interval: float = 1.0,
                 stale_after_seconds: float = 2.5,
                 disk_usage=shutil.disk_usage):
        quiet_seconds = float(quiet_seconds)
        movement_seconds = float(movement_seconds)
        if (not math.isfinite(quiet_seconds) or
                not math.isfinite(movement_seconds) or
                quiet_seconds <= 0 or movement_seconds <= 0 or
                quiet_seconds + movement_seconds > 300):
            raise ValueError(
                "CSI I/Q capture phases must be positive and total at most 300 seconds")
        if (isinstance(max_bytes, bool) or int(max_bytes) < 1024 or
                isinstance(min_free_bytes, bool) or int(min_free_bytes) < 0):
            raise ValueError("CSI I/Q storage limits are invalid")
        if (not math.isfinite(float(free_space_check_interval)) or
                float(free_space_check_interval) < 0):
            raise ValueError("CSI I/Q free-space check interval is invalid")
        if (not math.isfinite(float(stale_after_seconds)) or
                float(stale_after_seconds) <= 0):
            raise ValueError("CSI sequence stale interval must be positive")
        self.path = os.path.abspath(os.path.expanduser(path))
        self.quiet_seconds = quiet_seconds
        self.movement_seconds = movement_seconds
        self.max_bytes = int(max_bytes)
        self.min_free_bytes = int(min_free_bytes)
        self.stale_after_seconds = float(stale_after_seconds)
        self._free_space_check_interval = float(free_space_check_interval)
        self._disk_usage = disk_usage
        self._monotonic_clock = monotonic_clock
        self._wall_clock = wall_clock
        self._started_at = monotonic_clock()
        self._last_free_space_check = self._started_at
        self._stream = None
        self._frames = 0
        self._closed = False
        self._bytes_written = 0
        self._stop_reason = None

        directory = os.path.dirname(self.path) or "."
        if self._disk_usage(directory).free < self.min_free_bytes:
            raise OSError(
                "insufficient free space for CSI I/Q capture")

        descriptor = os.open(
            self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            self._stream = os.fdopen(
                descriptor, "w", encoding="utf-8", newline="\n")
        except Exception:
            os.close(descriptor)
            raise
        try:
            self._write({
                "type": "capture",
                "format": "ravenscope-csi-iq-jsonl",
                "version": 1,
                "quiet_seconds": self.quiet_seconds,
                "movement_seconds": self.movement_seconds,
                "max_bytes": self.max_bytes,
                "min_free_bytes": self.min_free_bytes,
                "stale_after_seconds": self.stale_after_seconds,
                "iq_encoding": "signed-int8 [antenna][subcarrier][I,Q]",
            })
        except Exception:
            self._stream.close()
            self._closed = True
            raise

    @property
    def complete(self) -> bool:
        return self._monotonic_clock() - self._started_at >= (
            self.quiet_seconds + self.movement_seconds)

    @property
    def frames(self) -> int:
        return self._frames

    @property
    def closed(self) -> bool:
        return self._closed

    def finalize_if_complete(self) -> bool:
        """Close the file once the bounded capture interval has elapsed."""
        if not self.complete:
            return False
        self.close()
        return True

    def _write(self, value: dict, *, frame: bool = False) -> bool:
        line = json.dumps(
            value, separators=(",", ":"), allow_nan=False) + "\n"
        size = len(line.encode("utf-8"))
        reserve = _IQ_CAPTURE_END_RESERVE_BYTES if frame else 0
        if self._bytes_written + size + reserve > self.max_bytes:
            return False
        self._stream.write(line)
        self._stream.flush()
        self._bytes_written += size
        return True

    def _free_space_is_safe(self) -> bool:
        now = self._monotonic_clock()
        if (now - self._last_free_space_check <
                self._free_space_check_interval):
            return True
        self._last_free_space_check = now
        directory = os.path.dirname(self.path) or "."
        return self._disk_usage(directory).free >= self.min_free_bytes

    def record(self, frame: CsiFrame) -> bool:
        """Store one accepted frame, preserving its original signed I/Q pairs."""
        if self._closed:
            return False
        elapsed = max(0.0, self._monotonic_clock() - self._started_at)
        duration = self.quiet_seconds + self.movement_seconds
        if elapsed >= duration:
            self.close()
            return False
        if not self._free_space_is_safe():
            self._stop_reason = "minimum_free_space_reached"
            self.close()
            return False
        label = "quiet" if elapsed < self.quiet_seconds else "movement"
        try:
            written = self._write({
                "type": "frame",
                "timestamp": self._wall_clock(),
                "elapsed_seconds": elapsed,
                "label": label,
                "node_id": frame.node_id,
                "sequence": frame.sequence,
                "antennas": frame.antennas,
                "subcarriers": frame.subcarriers,
                "frequency_mhz": frame.frequency_mhz,
                "rssi_dbm": frame.rssi_dbm,
                "noise_floor_dbm": frame.noise_floor_dbm,
                "ppdu_type": frame.ppdu_type,
                "flags": frame.flags,
                "iq_pairs": frame.iq_pairs,
            }, frame=True)
            if not written:
                self._stop_reason = "maximum_bytes_reached"
                self.close()
                return False
        except OSError:
            self.close()
            raise
        self._frames += 1
        return True

    def close(self) -> None:
        if self._closed:
            return
        elapsed = max(0.0, self._monotonic_clock() - self._started_at)
        try:
            self._write({
                "type": "capture_end",
                "timestamp": self._wall_clock(),
                "elapsed_seconds": elapsed,
                "complete": elapsed >= (
                    self.quiet_seconds + self.movement_seconds),
                "frames": self._frames,
                "stop_reason": self._stop_reason,
            })
        finally:
            self._stream.close()
            self._closed = True


@dataclass(frozen=True)
class CsiObservation:
    configured: bool
    connected: bool
    fresh: bool
    calibrated: bool
    calibration_state: str
    signal_quality: Optional[float]
    motion_score: Optional[float]
    sample_age: Optional[float]
    node_count: int
    subcarriers: int
    accepted_frames: int
    calibration_remaining: float = 0.0
    error: str = ""
    node_health: dict = field(default_factory=dict)
    measurements: list = field(default_factory=list)
    datagrams_received: int = 0
    protocol_valid_frames: int = 0
    malformed_csi_datagrams: int = 0
    unsupported_datagrams: int = 0
    rejected_frames: dict = field(default_factory=dict)
    source_mac_diagnostics: dict = field(default_factory=dict)
    source_mac_diagnostic_packets: int = 0
    malformed_source_mac_diagnostics: int = 0
    rejected_source_mac_diagnostics: int = 0
    identity_mismatch_packets: int = 0
    identity_mismatch_counts: dict = field(default_factory=dict)
    quarantined_receivers: list = field(default_factory=list)
    unbound_receiver_packets: int = 0
    transport_fresh: bool = False
    measurement_fresh: bool = False


def _float32(value: float) -> float:
    """Round an intermediate the way RuView's C ``float`` pipeline does."""
    return struct.unpack("<f", struct.pack("<f", float(value)))[0]


class RuViewReferenceProcessor:
    """Host reference for RuView ``edge_processing.c`` motion/presence.

    This intentionally follows the firmware's phase -> unwrap -> Welford
    variance -> top-K -> primary phase -> recent phase variance path.  The
    output ``motion_energy`` is the firmware's raw, unbounded phase variance;
    ``motion_score`` is a RavenScope-only normalized adapter for its existing
    0..1 room-state API and is not a RuView output.
    """

    MAX_TOP_K = 8
    ALGORITHM_VERSION = 1
    PHASE_HISTORY_LEN = 256
    CALIBRATION_FRAMES = 1200
    CALIBRATION_SIGMA_MULT = 3.0
    PRESENCE_HYSTERESIS_RATIO = 0.5
    PRESENCE_CLEAR_FRAMES = 5

    def __init__(self, top_k_count: int = 8,
                 presence_threshold: float = 0.0,
                 max_subcarriers: int = 128,
                 score_anchor: float = 0.28):
        if (isinstance(top_k_count, bool) or
                not isinstance(top_k_count, int) or
                not 1 <= top_k_count <= 32):
            raise ValueError("RuView top-K must be between 1 and 32")
        if (isinstance(max_subcarriers, bool) or
                not isinstance(max_subcarriers, int) or
                max_subcarriers not in (128, 256)):
            raise ValueError("RuView max_subcarriers must be 128 or 256")
        presence_threshold = float(presence_threshold)
        if (not math.isfinite(presence_threshold) or
                not 0.0 <= presence_threshold <= 65.535):
            raise ValueError(
                "RuView presence threshold must be between 0 and 65.535")
        self.configured_top_k = top_k_count
        self.max_subcarriers = max_subcarriers
        self.fixed_presence_threshold = presence_threshold
        self.score_anchor = float(score_anchor)
        self._previous_phase = [0.0] * max_subcarriers
        self._phase_initialized = False
        self._variance = [[0.0, 0.0, 0] for _ in range(max_subcarriers)]
        self.top_k_indices = []
        self.subcarrier_count = 0
        self.frame_count = 0
        self.phase_history = deque(maxlen=self.PHASE_HISTORY_LEN)
        self.primary_subcarrier = None
        self.primary_phase = None
        self.primary_variance = None
        self.motion_energy = 0.0
        self.phase_window_count = 0
        self.calibration_count = 0
        self.calibration_sum = 0.0
        self.calibration_sum_squares = 0.0
        self.calibration_mean = None
        self.calibration_sigma = None
        self.adaptive_presence_threshold = None
        self.baseline_calibrated = False
        self.presence_detected = False
        self.presence_below_count = 0
        self.presence_threshold = (
            presence_threshold if presence_threshold > 0.0 else 0.05)
        self.motion_score = 0.0
        self.sanitized_input_frames = 0
        self.last_input_fidelity = True
        self.last_top_k_variances = ()

    @property
    def calibrated(self) -> bool:
        # A fixed firmware threshold is immediately usable; auto mode is only
        # ready after the exact 1200 motion samples used by firmware.
        return (self.fixed_presence_threshold > 0.0 or
                self.baseline_calibrated)

    @property
    def calibration_frames_remaining(self) -> int:
        if self.fixed_presence_threshold > 0.0:
            return 0
        return max(0, self.CALIBRATION_FRAMES - self.calibration_count)

    def set_score_anchor(self, value: float) -> None:
        value = float(value)
        if not math.isfinite(value) or not 0.0 < value < 1.0:
            raise ValueError("RuView score anchor must be between 0 and 1")
        self.score_anchor = value

    def calibration_configuration(self) -> dict:
        return {
            "top_k": self.configured_top_k,
            "max_subcarriers": self.max_subcarriers,
            "fixed_presence_threshold": self.fixed_presence_threshold,
            "calibration_frames": self.CALIBRATION_FRAMES,
            "sigma_multiplier": self.CALIBRATION_SIGMA_MULT,
        }

    def export_calibration_state(self) -> Optional[dict]:
        if not self.calibrated:
            return None
        fixed = self.fixed_presence_threshold > 0.0
        return {
            "mode": "fixed" if fixed else "adaptive",
            "baseline_calibrated": self.baseline_calibrated,
            "calibration_count": self.calibration_count,
            "mean": self.calibration_mean,
            "sigma": self.calibration_sigma,
            "presence_threshold": self.presence_threshold,
            "configuration": self.calibration_configuration(),
        }

    def restore_calibration_state(self, state: dict) -> None:
        if not isinstance(state, dict):
            raise ValueError("ruview_processor_state_invalid")
        configuration = state.get("configuration")
        if configuration != self.calibration_configuration():
            raise ValueError("ruview_configuration_mismatch")
        mode = state.get("mode")
        if mode == "fixed":
            if self.fixed_presence_threshold <= 0.0:
                raise ValueError("ruview_threshold_mode_mismatch")
            if not math.isclose(
                    float(state.get("presence_threshold", -1.0)),
                    self.fixed_presence_threshold, rel_tol=0, abs_tol=1e-9):
                raise ValueError("ruview_fixed_threshold_mismatch")
            return
        if mode != "adaptive" or self.fixed_presence_threshold > 0.0:
            raise ValueError("ruview_threshold_mode_mismatch")
        count = state.get("calibration_count")
        mean = state.get("mean")
        sigma = state.get("sigma")
        threshold = state.get("presence_threshold")
        if (state.get("baseline_calibrated") is not True or
                isinstance(count, bool) or not isinstance(count, int) or
                count < self.CALIBRATION_FRAMES or
                isinstance(mean, bool) or not isinstance(mean, (int, float)) or
                not math.isfinite(mean) or mean < 0 or
                isinstance(sigma, bool) or not isinstance(sigma, (int, float)) or
                not math.isfinite(sigma) or sigma < 0.001 or
                isinstance(threshold, bool) or
                not isinstance(threshold, (int, float)) or
                not math.isfinite(threshold) or threshold < 0.01):
            raise ValueError("ruview_adaptive_baseline_invalid")
        expected = max(
            0.01, float(mean) + self.CALIBRATION_SIGMA_MULT * float(sigma))
        if not math.isclose(
                float(threshold), expected, rel_tol=2e-6, abs_tol=2e-6):
            raise ValueError("ruview_threshold_inconsistent")
        # Calibration statistics are restored; frame history and presence
        # state intentionally remain fresh for this process.
        self.calibration_count = count
        self.calibration_sum = 0.0
        self.calibration_sum_squares = 0.0
        self.calibration_mean = float(mean)
        self.calibration_sigma = float(sigma)
        self.adaptive_presence_threshold = float(threshold)
        self.presence_threshold = float(threshold)
        self.baseline_calibrated = True
        self.presence_detected = False
        self.presence_below_count = 0

    def _variance_for(self, index: int) -> float:
        _mean, m2, count = self._variance[index]
        return m2 / (count - 1) if count > 1 else 0.0

    def _update_top_k(self, n_subcarriers: int) -> None:
        count = min(self.configured_top_k, self.MAX_TOP_K, n_subcarriers)
        used = set()
        selected = []
        for _ in range(count):
            best_variance = -1.0
            best_index = 0
            for index in range(n_subcarriers):
                if index in used:
                    continue
                variance = self._variance_for(index)
                if variance > best_variance:
                    best_variance = variance
                    best_index = index
            selected.append(best_index)
            used.add(best_index)
        self.top_k_indices = selected

    def _adaptive_calibration_update(self, motion: float) -> None:
        if self.baseline_calibrated:
            return
        self.calibration_sum = _float32(self.calibration_sum + motion)
        self.calibration_sum_squares = _float32(
            self.calibration_sum_squares + _float32(motion * motion))
        self.calibration_count += 1
        if self.calibration_count < self.CALIBRATION_FRAMES:
            return
        mean = _float32(
            self.calibration_sum / _float32(self.calibration_count))
        variance = _float32(
            _float32(self.calibration_sum_squares /
                     _float32(self.calibration_count)) -
            _float32(mean * mean))
        sigma = _float32(math.sqrt(variance)) if variance > 0.0 else 0.001
        threshold = _float32(
            mean + _float32(self.CALIBRATION_SIGMA_MULT * sigma))
        if threshold < 0.01:
            threshold = 0.01
        self.calibration_mean = mean
        self.calibration_sigma = sigma
        self.adaptive_presence_threshold = threshold
        self.baseline_calibrated = True

    def _presence_flag_update(self, score: float, threshold: float) -> None:
        low_threshold = _float32(
            threshold * self.PRESENCE_HYSTERESIS_RATIO)
        if score > threshold:
            self.presence_below_count = 0
            self.presence_detected = True
            return
        if score >= low_threshold:
            self.presence_below_count = 0
            return
        self.presence_below_count = min(255, self.presence_below_count + 1)
        if not self.presence_detected:
            return
        if self.presence_below_count >= self.PRESENCE_CLEAR_FRAMES:
            self.presence_below_count = 0
            self.presence_detected = False

    def normalized_score(self) -> float:
        """Map native energy monotonically onto RavenScope's 0..1 scale.

        The effective RuView presence threshold maps to the current CSI
        ``motion_enter`` anchor.  Native energy and native Boolean detection
        remain separately available and are the authoritative reference data.
        """
        threshold = max(self.presence_threshold, 1e-9)
        ratio = max(0.0, self.motion_energy) / threshold
        anchor = min(0.999999, max(0.000001, self.score_anchor))
        weighted = ratio * anchor / (1.0 - anchor)
        self.motion_score = (
            weighted / (1.0 + weighted)
            if math.isfinite(weighted) else 1.0)
        return self.motion_score

    def reset_motion_window(self) -> None:
        """Drop pre-suspension motion evidence without changing calibration."""
        self.phase_history.clear()
        self.motion_energy = 0.0
        self.motion_score = 0.0
        self.phase_window_count = 0
        self.primary_subcarrier = None
        self.primary_phase = None
        self.primary_variance = None
        self.last_top_k_variances = ()
        self.presence_detected = False
        self.presence_below_count = 0

    def push(self, frame: CsiFrame, update_calibration: bool = True) -> None:
        # edge_processing.c sees iq_len / 2 flat pairs and truncates to the
        # target's EDGE_MAX_SUBCARRIERS. It does not split antennas.
        n_subcarriers = min(len(frame.iq_pairs), self.max_subcarriers)
        if n_subcarriers == 0:
            return
        self.frame_count += 1
        self.subcarrier_count = n_subcarriers
        self.last_input_fidelity = not bool(
            frame.flags & _CSI_FIRST_WORD_SANITIZED)
        if not self.last_input_fidelity:
            self.sanitized_input_frames += 1

        phases = []
        for index, (in_phase, quadrature) in enumerate(
                frame.iq_pairs[:n_subcarriers]):
            raw_phase = _float32(math.atan2(quadrature, in_phase))
            if self._phase_initialized:
                difference = _float32(
                    raw_phase - self._previous_phase[index])
                if difference > math.pi:
                    difference = _float32(difference - _float32(2.0 * math.pi))
                elif difference < -math.pi:
                    difference = _float32(difference + _float32(2.0 * math.pi))
                phase = _float32(self._previous_phase[index] + difference)
            else:
                phase = raw_phase
            self._previous_phase[index] = phase
            phases.append(phase)
        self._phase_initialized = True

        for index, phase in enumerate(phases):
            mean, m2, count = self._variance[index]
            count += 1
            delta = phase - mean
            mean += delta / count
            delta2 = phase - mean
            m2 += delta * delta2
            self._variance[index] = [mean, m2, count]

        top_k_outside_grid = any(
            index >= n_subcarriers for index in self.top_k_indices)
        if (self.frame_count % 100 == 1 or not self.top_k_indices or
                top_k_outside_grid):
            self._update_top_k(n_subcarriers)
        if not self.top_k_indices:
            return

        self.primary_subcarrier = self.top_k_indices[0]
        self.primary_phase = phases[self.primary_subcarrier]
        self.primary_variance = self._variance_for(self.primary_subcarrier)
        self.last_top_k_variances = tuple(
            self._variance_for(index) for index in self.top_k_indices)
        self.phase_history.append(self.primary_phase)
        if len(self.phase_history) >= 10:
            window_count = min(len(self.phase_history), 20)
            window = list(self.phase_history)[-window_count:]
            total = 0.0
            total_squares = 0.0
            for value in window:
                total = _float32(total + value)
                total_squares = _float32(
                    total_squares + _float32(value * value))
            mean = _float32(total / _float32(window_count))
            self.motion_energy = _float32(
                _float32(total_squares / _float32(window_count)) -
                _float32(mean * mean))
            if self.motion_energy < 0.0:
                self.motion_energy = 0.0
        self.phase_window_count = min(len(self.phase_history), 20)

        if (update_calibration and
                self.fixed_presence_threshold == 0.0):
            self._adaptive_calibration_update(self.motion_energy)
        if self.fixed_presence_threshold > 0.0:
            self.presence_threshold = self.fixed_presence_threshold
        elif self.baseline_calibrated:
            self.presence_threshold = self.adaptive_presence_threshold
        else:
            self.presence_threshold = 0.05
        self._presence_flag_update(
            self.motion_energy, self.presence_threshold)
        self.normalized_score()


class _NodeCalibration:
    """Independent adaptive motion calibration for one authorized CSI node."""

    ALGORITHM_VERSION = 1

    def __init__(self, calibration_seconds: float, algorithm: str = "ravenscope",
                 ruview_top_k: int = 8,
                 ruview_presence_threshold: float = 0.0,
                 ruview_max_subcarriers: int = 128,
                 start_time: Optional[float] = None):
        self.calibration_seconds = calibration_seconds
        self.algorithm = algorithm
        self.ruview = (
            RuViewReferenceProcessor(
                top_k_count=ruview_top_k,
                presence_threshold=ruview_presence_threshold,
                max_subcarriers=ruview_max_subcarriers)
            if algorithm == "ruview_reference" else None)
        self.started_at = (
            time.monotonic() if start_time is None else float(start_time))
        self.previous = None
        self.noise_samples = []
        self.noise_floor = None
        self.calibrated = False
        self.motion_score = 0.0
        self.signal_quality = 0.0
        self.last_seen = 0.0
        self.antennas = None
        self.subcarriers = 0
        self.previous_antennas = None
        self.previous_subcarriers = None
        self.previous_frequency_mhz = None
        self.previous_ppdu_type = None
        self.previous_frame_flags = None
        self.comparison_shape_changed = None
        self.comparison_metadata_changed = None
        self.comparison_change_fields = None
        self._previous_frame_metadata = None
        self.frames = 0
        self.frequency_mhz = None
        self.rssi_dbm = None
        self.noise_floor_dbm = None
        self.ppdu_type = None
        self.frame_sequence = None
        self.frequency_change_count = 0
        self.last_frequency_change_from_mhz = None
        self.last_frequency_change_to_mhz = None
        self.last_frequency_change_sequence = None
        self.frame_flags = None
        self.last_sequence_advance = None
        self.sequence_gap_events = 0
        self.sequence_missing_frames = 0
        self.log_amplitude_delta = None
        self.log_amplitude_delta_p10 = None
        self.log_amplitude_delta_p90 = None
        self.log_amplitude_delta_max = None
        self.calibration_noise_floor = None
        self.motion_delta_threshold = None
        self.motion_delta_saturation = None
        self._shadow_layout = None
        self._shadow_history = deque()
        self._shadow_sum = None
        self._shadow_sum_squares = None
        self._shadow_previous_amplitudes = None
        self._shadow_phase_history = deque()
        self._shadow_previous_sanitized_phase = None
        self.shadow_history_frames = 0
        self.shadow_log_amplitude_variance = None
        self.shadow_normalized_change = None
        self.shadow_phase_circular_variance = None
        self.shadow_phase_change_rms = None
        self.shadow_phase_valid_subcarriers = None

    def set_score_anchor(self, value: float) -> None:
        if self.ruview is not None:
            self.ruview.set_score_anchor(value)
            self.motion_score = self.ruview.normalized_score()

    def reset_transient_measurements(self) -> None:
        """Discard cached motion evidence while retaining learned calibration."""
        self.previous = None
        self.motion_score = 0.0
        self.log_amplitude_delta = None
        self.log_amplitude_delta_p10 = None
        self.log_amplitude_delta_p90 = None
        self.log_amplitude_delta_max = None
        self.motion_delta_threshold = None
        self.motion_delta_saturation = None
        self._shadow_layout = None
        self._shadow_history.clear()
        self._shadow_sum = None
        self._shadow_sum_squares = None
        self._shadow_previous_amplitudes = None
        self._shadow_phase_history.clear()
        self._shadow_previous_sanitized_phase = None
        self.shadow_history_frames = 0
        self.shadow_log_amplitude_variance = None
        self.shadow_normalized_change = None
        self.shadow_phase_circular_variance = None
        self.shadow_phase_change_rms = None
        self.shadow_phase_valid_subcarriers = None
        if self.ruview is not None:
            self.ruview.reset_motion_window()

    def _push_shadow_diagnostics(self, frame: CsiFrame,
                                 current: Tuple[float, ...]) -> None:
        """Track layout-consistent rolling features without affecting scoring."""
        layout = (
            frame.antennas, frame.subcarriers, frame.frequency_mhz,
            frame.ppdu_type)
        if (layout != self._shadow_layout or
                self._shadow_sum is None or
                len(self._shadow_sum) != len(current)):
            self._shadow_layout = layout
            self._shadow_history.clear()
            self._shadow_sum = [0.0] * len(current)
            self._shadow_sum_squares = [0.0] * len(current)
            self._shadow_previous_amplitudes = None
            self._shadow_phase_history.clear()
            self._shadow_previous_sanitized_phase = None
            self.shadow_log_amplitude_variance = None
            self.shadow_phase_circular_variance = None

        previous_amplitudes = self._shadow_previous_amplitudes
        if previous_amplitudes is None:
            self.shadow_normalized_change = None
        else:
            count = len(frame.amplitudes)
            mean_amplitude = math.fsum(frame.amplitudes) / count
            difference_rms = math.sqrt(
                math.fsum(
                    (current_amplitude - previous_amplitude) ** 2
                    for current_amplitude, previous_amplitude in zip(
                        frame.amplitudes, previous_amplitudes)
                ) / count)
            self.shadow_normalized_change = (
                difference_rms / max(mean_amplitude, 1e-9))

        if len(self._shadow_history) >= _SHADOW_WINDOW_FRAMES:
            oldest = self._shadow_history.popleft()
            for index, value in enumerate(oldest):
                self._shadow_sum[index] -= value
                self._shadow_sum_squares[index] -= value * value

        self._shadow_history.append(current)
        for index, value in enumerate(current):
            self._shadow_sum[index] += value
            self._shadow_sum_squares[index] += value * value

        self.shadow_history_frames = len(self._shadow_history)
        if self.shadow_history_frames == _SHADOW_WINDOW_FRAMES:
            count = float(self.shadow_history_frames)
            variance_sum = 0.0
            for total, total_squares in zip(
                    self._shadow_sum, self._shadow_sum_squares):
                mean = total / count
                variance_sum += max(0.0, total_squares / count - mean * mean)
            self.shadow_log_amplitude_variance = (
                variance_sum / len(self._shadow_sum))
        else:
            self.shadow_log_amplitude_variance = None

        self._shadow_previous_amplitudes = tuple(frame.amplitudes)

        sanitized_phase = _sanitize_subcarrier_phase(
            frame.phases, frame.antennas, frame.subcarriers)
        self.shadow_phase_valid_subcarriers = sum(
            phase is not None for phase in sanitized_phase)
        previous_phase = self._shadow_previous_sanitized_phase
        common_phase = [
            math.atan2(math.sin(phase - previous), math.cos(phase - previous))
            for phase, previous in zip(sanitized_phase, previous_phase or ())
            if phase is not None and previous is not None
        ]
        self.shadow_phase_change_rms = (
            math.sqrt(math.fsum(value * value for value in common_phase) /
                      len(common_phase)) / math.pi
            if len(common_phase) >= 8 else None)
        self._shadow_previous_sanitized_phase = sanitized_phase

        if len(self._shadow_phase_history) >= _SHADOW_WINDOW_FRAMES:
            self._shadow_phase_history.popleft()
        self._shadow_phase_history.append(sanitized_phase)
        self.shadow_phase_circular_variance = None
        if len(self._shadow_phase_history) == _SHADOW_WINDOW_FRAMES:
            variance_by_subcarrier = []
            minimum_valid = max(
                8, (_SHADOW_WINDOW_FRAMES + 1) // 2)
            for index in range(len(sanitized_phase)):
                angles = [
                    sample[index] for sample in self._shadow_phase_history
                    if sample[index] is not None
                ]
                if len(angles) < minimum_valid:
                    continue
                mean_cos = math.fsum(
                    math.cos(angle) for angle in angles) / len(angles)
                mean_sin = math.fsum(
                    math.sin(angle) for angle in angles) / len(angles)
                resultant = min(1.0, math.hypot(mean_cos, mean_sin))
                variance_by_subcarrier.append(1.0 - resultant)
            if variance_by_subcarrier:
                self.shadow_phase_circular_variance = (
                    math.fsum(variance_by_subcarrier) /
                    len(variance_by_subcarrier))

    def push(self, frame: CsiFrame, now: float,
             update_calibration: bool = True,
             sequence_advance: Optional[int] = None) -> None:
        # Log-amplitude changes are scale-independent and less sensitive to
        # receiver gain than raw I/Q magnitude differences.
        current = tuple(math.log1p(value) for value in frame.amplitudes)
        self._push_shadow_diagnostics(frame, current)
        current_metadata = {
            "antenna_count": frame.antennas,
            "subcarriers": frame.subcarriers,
            "frequency_mhz": frame.frequency_mhz,
            "ppdu_type": frame.ppdu_type,
            "frame_flags": frame.flags,
        }
        previous_metadata = self._previous_frame_metadata
        if previous_metadata is None:
            self.previous_antennas = None
            self.previous_subcarriers = None
            self.previous_frequency_mhz = None
            self.previous_ppdu_type = None
            self.previous_frame_flags = None
            self.comparison_shape_changed = None
            self.comparison_metadata_changed = None
            self.comparison_change_fields = None
        else:
            self.previous_antennas = previous_metadata["antenna_count"]
            self.previous_subcarriers = previous_metadata["subcarriers"]
            self.previous_frequency_mhz = previous_metadata["frequency_mhz"]
            self.previous_ppdu_type = previous_metadata["ppdu_type"]
            self.previous_frame_flags = previous_metadata["frame_flags"]
            changes = [
                name for name, value in current_metadata.items()
                if previous_metadata[name] != value
            ]
            self.comparison_shape_changed = any(
                name in changes for name in ("antenna_count", "subcarriers"))
            self.comparison_metadata_changed = bool(changes)
            self.comparison_change_fields = changes
        self._previous_frame_metadata = current_metadata
        if (self.frequency_mhz is not None and
                frame.frequency_mhz != self.frequency_mhz):
            self.frequency_change_count += 1
            self.last_frequency_change_from_mhz = self.frequency_mhz
            self.last_frequency_change_to_mhz = frame.frequency_mhz
            self.last_frequency_change_sequence = frame.sequence
        self.last_seen = now
        self.antennas = frame.antennas
        self.subcarriers = frame.subcarriers
        self.frequency_mhz = frame.frequency_mhz
        self.rssi_dbm = frame.rssi_dbm
        self.noise_floor_dbm = frame.noise_floor_dbm
        self.ppdu_type = frame.ppdu_type
        self.frame_sequence = frame.sequence
        self.frame_flags = frame.flags
        self.last_sequence_advance = sequence_advance
        self.frames += 1
        snr = max(0.0, float(frame.rssi_dbm - frame.noise_floor_dbm))
        self.signal_quality = min(1.0, snr / 40.0)

        if self.ruview is not None:
            if self.previous is None or len(self.previous) != len(current):
                self.previous = current
                self.log_amplitude_delta = None
                self.log_amplitude_delta_p10 = None
                self.log_amplitude_delta_p90 = None
                self.log_amplitude_delta_max = None
            else:
                element_deltas = sorted(
                    abs(a - b) for a, b in zip(current, self.previous))
                self.previous = current
                self.log_amplitude_delta = statistics.median(element_deltas)
                self.log_amplitude_delta_p10 = element_deltas[
                    round((len(element_deltas) - 1) * 0.10)]
                self.log_amplitude_delta_p90 = element_deltas[
                    round((len(element_deltas) - 1) * 0.90)]
                self.log_amplitude_delta_max = element_deltas[-1]
            self.ruview.push(frame, update_calibration=update_calibration)
            self.calibrated = self.ruview.calibrated
            self.motion_score = self.ruview.normalized_score()
            self.calibration_noise_floor = None
            self.motion_delta_threshold = None
            self.motion_delta_saturation = None
            return

        if self.previous is None or len(self.previous) != len(current):
            self.previous = current
            self.log_amplitude_delta = None
            self.log_amplitude_delta_p10 = None
            self.log_amplitude_delta_p90 = None
            self.log_amplitude_delta_max = None
            self.calibration_noise_floor = self.noise_floor
            self.motion_delta_threshold = None
            self.motion_delta_saturation = None
            self.motion_score = 0.0
            return
        element_deltas = sorted(
            abs(a - b) for a, b in zip(current, self.previous))
        delta = statistics.median(element_deltas)
        self.previous = current
        self.log_amplitude_delta = delta
        self.log_amplitude_delta_p10 = element_deltas[
            round((len(element_deltas) - 1) * 0.10)]
        self.log_amplitude_delta_p90 = element_deltas[
            round((len(element_deltas) - 1) * 0.90)]
        self.log_amplitude_delta_max = element_deltas[-1]

        elapsed = now - self.started_at
        if not self.calibrated:
            if update_calibration:
                self.noise_samples.append(delta)
                if len(self.noise_samples) > 2048:
                    self.noise_samples.pop(0)
                if elapsed >= self.calibration_seconds and len(self.noise_samples) >= 5:
                    self.noise_floor = max(
                        statistics.median(self.noise_samples), 0.001)
                    self.calibrated = True
            self.calibration_noise_floor = self.noise_floor
            self.motion_delta_threshold = None
            self.motion_delta_saturation = None
            self.motion_score = 0.0
            return

        floor = max(self.noise_floor or 0.001, 0.001)
        threshold = floor * 1.7 + 0.003
        saturation = threshold + floor * 8 + 0.02
        self.calibration_noise_floor = floor
        self.motion_delta_threshold = threshold
        self.motion_delta_saturation = saturation
        self.motion_score = max(
            0.0, min(1.0, (delta - threshold) / (floor * 8 + 0.02)))
        # Slowly adapt only to low-activity frames, so sustained movement does
        # not quickly become the new baseline.
        if update_calibration and delta < threshold:
            self.noise_floor = floor * 0.995 + delta * 0.005

    def restore(self, noise_floor: float) -> None:
        """Restore a completed baseline without restoring transient evidence."""
        if self.ruview is not None:
            return
        if not math.isfinite(noise_floor) or noise_floor < 0:
            raise ValueError("CSI noise floor must be finite and non-negative")
        self.noise_floor = max(float(noise_floor), 0.001)
        self.calibration_noise_floor = self.noise_floor
        self.motion_delta_threshold = None
        self.motion_delta_saturation = None
        self.calibrated = True
        self.started_at = time.monotonic()

    def frame_layout(self) -> dict:
        return {
            "antennas": self.antennas,
            "subcarriers": self.subcarriers,
            "frequency_mhz": self.frequency_mhz,
            "ppdu_type": self.ppdu_type,
        }

    def export_calibration_record(self) -> Optional[dict]:
        if not self.calibrated:
            return None
        record = {
            "algorithm": self.algorithm,
            "algorithm_version": (
                RuViewReferenceProcessor.ALGORITHM_VERSION
                if self.algorithm == "ruview_reference"
                else self.ALGORITHM_VERSION),
            "calibration_context": {"frame_layout": self.frame_layout()},
        }
        if self.ruview is not None:
            record["processor_state"] = self.ruview.export_calibration_state()
        else:
            record["baseline"] = self.noise_floor
            record["noise_floor"] = self.noise_floor
        return record

    def restore_calibration_record(
            self, record: dict, frame_layout: Optional[dict] = None) -> None:
        if not isinstance(record, dict):
            raise ValueError("calibration_record_invalid")
        if record.get("algorithm") != self.algorithm:
            raise ValueError("calibration_algorithm_mismatch")
        expected_version = (
            RuViewReferenceProcessor.ALGORITHM_VERSION
            if self.algorithm == "ruview_reference"
            else self.ALGORITHM_VERSION)
        if record.get("algorithm_version") != expected_version:
            raise ValueError("calibration_algorithm_version_unsupported")
        calibration_context = record.get("calibration_context")
        stored_layout = (
            calibration_context.get("frame_layout")
            if isinstance(calibration_context, dict) else None)
        current_layout = frame_layout or self.frame_layout()
        if (stored_layout != current_layout and
                not (self.algorithm == "ravenscope" and
                     stored_layout is None)):
            raise ValueError("calibration_frame_layout_mismatch")
        if self.ruview is not None:
            self.ruview.restore_calibration_state(
                record.get("processor_state"))
            self.calibrated = self.ruview.calibrated
            return
        self.restore(float(record.get("noise_floor")))


class CsiUdpBackend(CaptureBackend):
    """Receive and validate live ADR-018 frames from authorized ESP32 nodes.

    RuView package discovery is deliberately not used as a live-source signal.
    The backend becomes connected only after valid, fresh CSI frames arrive
    from a source allowlisted for its configured receiver node ID.
    """

    name = "esp32-csi"
    description = "ESP32-S3/RuView CSI (ADR-018 UDP)"
    quantity = "csi"

    def __init__(self, node_configurations=None, bind_address="127.0.0.1",
                 port=5005, calibration_seconds=30.0, stale_after=2.5,
                 iq_capture_path: Optional[str] = None,
                 iq_capture_quiet_seconds: float = 30.0,
                 iq_capture_movement_seconds: float = 30.0,
                 receiver_configurations=None):
        if calibration_seconds < 0 or not math.isfinite(calibration_seconds):
            raise ValueError("CSI calibration time must be finite and non-negative")
        if not 1 <= int(port) <= 65535:
            raise ValueError("CSI UDP port must be between 1 and 65535")
        self.calibration_seconds = float(calibration_seconds)
        self.node_configurations = self._normalize_node_configurations(
            node_configurations or {})
        self.allow_node_ids = set(self.node_configurations)
        self._dynamic_identity = receiver_configurations is not None
        self.receiver_configurations = (
            self._normalize_receiver_configurations(receiver_configurations)
            if receiver_configurations is not None else {})
        self._receiver_node_bindings = {}
        self._identity_quarantined = set()
        self._identity_mismatch_counts = {}
        self._identity_mismatch_packets = 0
        self._unbound_receiver_packets = 0
        self.bind_address = bind_address
        self.port = int(port)
        self.stale_after = max(0.5, float(stale_after))
        self._score_anchor = 0.28
        self._socket = None
        self._error = ""
        self._nodes: Dict[int, _NodeCalibration] = {}
        self._last_sequences: Dict[int, int] = {}
        self._last_sequence_at: Dict[int, float] = {}
        self._last_valid_at = None
        self._accepted_frames = 0
        self._datagrams_received = 0
        self._protocol_valid_frames = 0
        self._malformed_csi_datagrams = 0
        self._unsupported_datagrams = 0
        self._source_mac_diagnostics = {}
        self._source_mac_diagnostic_packets = 0
        self._malformed_source_mac_diagnostics = 0
        self._rejected_source_mac_diagnostics = 0
        self._rejected_frames = {
            "node_id": 0,
            "source_ip": 0,
            "sequence": 0,
        }
        if self._dynamic_identity:
            self._rejected_frames.update({
                "identity_mismatch": 0,
                "unbound_receiver": 0,
            })
        self._last_fresh = False
        self._fresh_node_ids = set()
        self._fresh_measurement_keys = set()
        self._resume_pending_nodes = set()
        self._protocol_frames = {}
        self._persisted_calibrations = {}
        self._pending_calibration_records = {}
        self._calibration_restore_status = {}
        self._calibration_lifecycle_events = deque(maxlen=128)
        self._calibration_started_nodes = set()
        self.calibration_frozen = False
        self._calibration_frozen_nodes = set()
        self._calibration_freeze_reason = None
        self._iq_capture = None

        if not self.allow_node_ids and not self.receiver_configurations:
            if iq_capture_path:
                raise ValueError(
                    "CSI I/Q capture requires an enabled, authorized CSI receiver")
            self._error = "configure an enabled esp32_csi receiver and sensing link"
            return
        sock = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((self.bind_address, self.port))
            sock.setblocking(False)
            self._socket = sock
        except OSError as exc:
            self._error = f"CSI UDP receiver unavailable: {exc}"
            if sock is not None:
                sock.close()
            return
        if iq_capture_path:
            try:
                self._iq_capture = CsiIqCapture(
                    iq_capture_path,
                    quiet_seconds=iq_capture_quiet_seconds,
                    movement_seconds=iq_capture_movement_seconds,
                    stale_after_seconds=self.stale_after)
            except Exception:
                self._socket.close()
                self._socket = None
                raise

    def _normalize_receiver_configurations(self, configurations):
        if not isinstance(configurations, dict):
            raise ValueError("CSI receiver configurations must be a mapping")
        normalized = {}
        for receiver_id, definition in configurations.items():
            if not isinstance(receiver_id, str) or not receiver_id:
                raise ValueError("CSI receiver IDs must be non-empty strings")
            if not isinstance(definition, dict):
                raise ValueError(
                    f"CSI receiver {receiver_id!r} needs a configuration")
            networks = tuple(
                ipaddress.ip_network(source, strict=False)
                for source in definition.get("allowed_sources", ()))
            if not networks:
                raise ValueError(
                    f"CSI receiver {receiver_id!r} requires an explicit "
                    "source allowlist")
            if any(network.version != 4 for network in networks):
                raise ValueError(
                    "CSI UDP source allowlists must use IPv4 addresses")
            normalized[receiver_id] = {
                "allowed_sources": networks,
                "calibration_seconds": definition.get(
                    "calibration_seconds", self.calibration_seconds),
                "csi_enabled": (
                    definition.get("csi_enabled", True) is True),
                "rssi_enabled": (
                    definition.get("rssi_enabled", True) is True),
                "processing_suspended": (
                    definition.get("processing_suspended", False) is True),
                "algorithm": definition.get("algorithm", "ravenscope"),
                "ruview_top_k": definition.get("ruview_top_k", 8),
                "ruview_presence_threshold": definition.get(
                    "ruview_presence_threshold", 0.0),
                "ruview_max_subcarriers": definition.get(
                    "ruview_max_subcarriers", 128),
            }
        return normalized

    @staticmethod
    def parse_frame(data: bytes) -> CsiFrame:
        """Parse one complete, unmodified ADR-018 frame."""
        return CsiUdpBackend._parse_adr018(data)

    @staticmethod
    def parse_source_mac_diagnostic(data: bytes) -> dict:
        """Parse one versioned RuView source-MAC diagnostic datagram."""
        if len(data) < _SOURCE_MAC_DIAG_HEADER.size:
            raise ValueError("short source-MAC diagnostic")
        (magic, version, node_id, entry_count, reserved,
         untracked_callbacks) = _SOURCE_MAC_DIAG_HEADER.unpack_from(data)
        if magic != _SOURCE_MAC_DIAG_MAGIC:
            raise ValueError("invalid source-MAC diagnostic magic")
        if version != 1:
            raise ValueError("unsupported source-MAC diagnostic version")
        if reserved != 0:
            raise ValueError("invalid source-MAC diagnostic reserved byte")
        if entry_count > _SOURCE_MAC_DIAG_MAX:
            raise ValueError("too many source-MAC diagnostic entries")
        expected = (
            _SOURCE_MAC_DIAG_HEADER.size +
            entry_count * _SOURCE_MAC_DIAG_ENTRY.size)
        if len(data) != expected:
            raise ValueError("source-MAC diagnostic size does not match header")

        sources = []
        seen = set()
        offset = _SOURCE_MAC_DIAG_HEADER.size
        for _ in range(entry_count):
            raw_mac, callbacks = _SOURCE_MAC_DIAG_ENTRY.unpack_from(data, offset)
            offset += _SOURCE_MAC_DIAG_ENTRY.size
            if raw_mac in seen:
                raise ValueError("duplicate source-MAC diagnostic address")
            seen.add(raw_mac)
            sources.append({
                "mac": ":".join(f"{octet:02X}" for octet in raw_mac),
                "callbacks": callbacks,
            })
        return {
            "node_id": node_id,
            "untracked_callbacks": untracked_callbacks,
            "sources": sources,
        }

    @staticmethod
    def _parse_adr018(data: bytes) -> CsiFrame:
        """Parse one complete, unmodified ADR-018 frame."""
        if len(data) < _CSI_HEADER.size:
            raise ValueError("short CSI frame")
        (magic, node_id, antennas, subcarriers, frequency_mhz, sequence,
         rssi_dbm, noise_floor_dbm, ppdu_type, flags) = _CSI_HEADER.unpack_from(data)
        if magic != _CSI_MAGIC:
            raise ValueError("invalid CSI frame magic")
        if not 1 <= antennas <= _MAX_ANTENNAS:
            raise ValueError("invalid CSI antenna count")
        if not 16 <= subcarriers <= _MAX_SUBCARRIERS:
            raise ValueError("invalid CSI subcarrier count")
        if frequency_mhz and not 2300 <= frequency_mhz <= 7125:
            raise ValueError("invalid CSI frequency")
        expected = _CSI_HEADER.size + antennas * subcarriers * 2
        if len(data) != expected:
            raise ValueError("CSI frame size does not match its header")
        if not -127 <= rssi_dbm <= 0 or not -127 <= noise_floor_dbm <= 0:
            raise ValueError("invalid CSI signal metadata")
        values = struct.unpack_from(
            f"<{antennas * subcarriers * 2}b", data, _CSI_HEADER.size)
        iq_pairs = tuple(
            (values[index], values[index + 1])
            for index in range(0, len(values), 2))
        amplitudes = []
        phases = []
        for index in range(0, len(values), 2):
            # Firmware marks the first four bytes invalid when bit 5 is set.
            if flags & _CSI_FIRST_WORD_SANITIZED and index < 4:
                phases.append(None)
                continue
            in_phase, quadrature = values[index], values[index + 1]
            amplitudes.append(math.hypot(in_phase, quadrature))
            phases.append(
                math.atan2(quadrature, in_phase)
                if in_phase or quadrature else None)
        if len(amplitudes) < 8:
            raise ValueError("CSI frame has too few valid subcarriers")
        return CsiFrame(
            node_id=node_id, antennas=antennas, subcarriers=subcarriers,
            frequency_mhz=frequency_mhz, sequence=sequence,
            rssi_dbm=rssi_dbm, noise_floor_dbm=noise_floor_dbm,
            ppdu_type=ppdu_type, flags=flags, iq_pairs=iq_pairs,
            amplitudes=tuple(amplitudes), phases=tuple(phases))

    def available(self) -> bool:
        return self._socket is not None

    def set_calibration_frozen(
            self, frozen: bool, reason=None, node_ids=None) -> None:
        """Pause baseline learning globally or for selected runtime nodes."""
        self.calibration_frozen = bool(frozen) and node_ids is None
        self._calibration_frozen_nodes = (
            set(int(node_id) for node_id in (node_ids or ()))
            if not self.calibration_frozen else set())
        self._calibration_freeze_reason = (
            str(reason) if reason and
            (self.calibration_frozen or self._calibration_frozen_nodes)
            else None)

    def _queue_calibration_lifecycle_event(
            self, event, node_id, *, record=None, node=None, reason=None):
        """Queue low-volume RuView lifecycle evidence for the engine."""
        record = record if isinstance(record, dict) else {}
        context = record.get("calibration_context")
        context = context if isinstance(context, dict) else {}
        state = record.get("processor_state")
        if node is not None and node.ruview is not None:
            state = node.ruview.export_calibration_state()
        state = state if isinstance(state, dict) else {}
        layout = context.get("frame_layout")
        if layout is None and node is not None:
            layout = node.frame_layout()
        algorithm = (
            node.algorithm if node is not None else record.get("algorithm"))
        sample_count = (
            state.get("calibration_count")
            if node is None or node.ruview is not None else
            len(node.noise_samples))
        required_samples = (
            RuViewReferenceProcessor.CALIBRATION_FRAMES
            if node is not None and node.ruview is not None and
            node.ruview.fixed_presence_threshold == 0.0 else
            0 if node is not None and node.ruview is not None else 5)
        self._calibration_lifecycle_events.append({
            "event": event,
            "timestamp": time.time(),
            "node_id": int(node_id),
            "receiver_id": (
                record.get("receiver_id") or
                context.get("stable_receiver_id")),
            "measurement_technology": "csi",
            "algorithm": algorithm,
            "context_id": record.get("context_id"),
            "radio_context_schema_version": record.get(
                "radio_context_schema_version"),
            "source_mac": (
                context.get("effective_filter_mac") or record.get("bssid")),
            "channel": context.get("radio_channel"),
            "frame_layout": layout,
            "reason": reason,
            "calibration_count": state.get("calibration_count"),
            "sample_count": sample_count,
            "required_samples": required_samples,
            "noise_floor": (
                node.noise_floor if node is not None else
                record.get("noise_floor")),
            "mean": state.get("mean"),
            "sigma": state.get("sigma"),
        })

    def drain_calibration_lifecycle_events(self) -> list:
        events = list(self._calibration_lifecycle_events)
        self._calibration_lifecycle_events.clear()
        return events

    def _normalize_node_configurations(self, configurations):
        normalized = {}
        for raw_node_id, definition in configurations.items():
            node_id = int(raw_node_id)
            if not 0 <= node_id <= 255:
                raise ValueError("CSI node IDs must be between 0 and 255")
            networks = tuple(
                ipaddress.ip_network(source, strict=False)
                for source in definition.get("allowed_sources", ()))
            if not networks:
                raise ValueError(
                    f"CSI node {node_id} requires an explicit source allowlist")
            if any(network.version != 4 for network in networks):
                raise ValueError("CSI UDP source allowlists must use IPv4 addresses")
            seconds = float(definition.get(
                "calibration_seconds", self.calibration_seconds))
            if not math.isfinite(seconds) or seconds < 0:
                raise ValueError(
                    f"CSI node {node_id} calibration time must be finite and non-negative")
            algorithm = str(definition.get(
                "algorithm", "ravenscope")).strip().lower()
            if algorithm not in ("ravenscope", "ruview_reference"):
                raise ValueError(
                    f"CSI node {node_id} algorithm must be ravenscope "
                    "or ruview_reference")
            top_k = definition.get("ruview_top_k", 8)
            if (isinstance(top_k, bool) or not isinstance(top_k, int) or
                    not 1 <= top_k <= 32):
                raise ValueError(
                    f"CSI node {node_id} RuView top-K must be between 1 and 32")
            presence_threshold = float(definition.get(
                "ruview_presence_threshold", 0.0))
            if (not math.isfinite(presence_threshold) or
                    not 0.0 <= presence_threshold <= 65.535):
                raise ValueError(
                    f"CSI node {node_id} RuView presence threshold must be "
                    "between 0 and 65.535")
            max_subcarriers = definition.get("ruview_max_subcarriers", 128)
            if (isinstance(max_subcarriers, bool) or
                    not isinstance(max_subcarriers, int) or
                    max_subcarriers not in (128, 256)):
                raise ValueError(
                    f"CSI node {node_id} RuView max_subcarriers must be "
                    "128 or 256")
            normalized[node_id] = {
                "allowed_sources": networks,
                "calibration_seconds": seconds,
                "csi_enabled": (
                    definition.get("csi_enabled", True) is True),
                "rssi_enabled": (
                    definition.get("rssi_enabled", True) is True),
                "processing_suspended": (
                    definition.get("processing_suspended", False) is True),
                "algorithm": algorithm,
                "ruview_top_k": top_k,
                "ruview_presence_threshold": presence_threshold,
                "ruview_max_subcarriers": max_subcarriers,
                "receiver_id": definition.get("receiver_id"),
            }
        return normalized

    def _source_allowed(self, address: str, node_id: int) -> bool:
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            return False
        definition = self.node_configurations.get(node_id)
        return bool(definition) and any(
            ip.version == net.version and ip in net
            for net in definition["allowed_sources"])

    def set_node_configurations(self, configurations) -> None:
        """Replace the configured receiver-node policies."""
        previous = self.node_configurations
        normalized = self._normalize_node_configurations(configurations)
        if normalized == previous:
            return
        self.node_configurations = normalized
        self.allow_node_ids = set(normalized)
        if not normalized and not self.receiver_configurations:
            self._error = "configure an enabled esp32_csi sensing policy"
        elif self._socket is not None:
            self._error = ""
        def calibration_policy(definition):
            if definition is None:
                return None
            return {
                key: value for key, value in definition.items()
                if key not in (
                    "csi_enabled", "rssi_enabled", "processing_suspended")
            }

        changed_node_ids = {
            node_id for node_id in set(previous) | set(normalized)
            if calibration_policy(previous.get(node_id)) !=
            calibration_policy(normalized.get(node_id))
        }
        processing_gate_changed = {
            node_id for node_id in set(previous) & set(normalized)
            if (
                previous[node_id].get("csi_enabled") is not
                normalized[node_id].get("csi_enabled") or
                previous[node_id].get("processing_suspended") is not
                normalized[node_id].get("processing_suspended")
            )
        }
        for node_id in processing_gate_changed:
            was_enabled = (
                previous[node_id].get("csi_enabled") is True and
                previous[node_id].get("processing_suspended") is not True)
            is_enabled = (
                normalized[node_id].get("csi_enabled") is True and
                normalized[node_id].get("processing_suspended") is not True)
            if not was_enabled and is_enabled:
                self._resume_pending_nodes.add(node_id)
            elif not is_enabled:
                self._resume_pending_nodes.discard(node_id)
        self._resume_pending_nodes.intersection_update(normalized)
        self._nodes = {
            key: node for key, node in self._nodes.items()
            if key in normalized and key not in changed_node_ids
        }
        for node_id in processing_gate_changed:
            node = self._nodes.get(node_id)
            if node is not None:
                # Administrative gates do not change radio identity or
                # receiver communication. Preserve calibration and require
                # fresh processor input before motion can contribute again.
                node.reset_transient_measurements()
        for node_id in changed_node_ids:
            self._pending_calibration_records.pop(node_id, None)
            self._calibration_restore_status.pop(node_id, None)
            self._calibration_started_nodes.discard(node_id)
        self._calibration_lifecycle_events = deque(
            (
                event for event in self._calibration_lifecycle_events
                if event.get("node_id") not in changed_node_ids
            ),
            maxlen=128)
        self._calibration_frozen_nodes.difference_update(changed_node_ids)
        self._calibration_frozen_nodes.intersection_update(normalized)
        if not self.calibration_frozen and not self._calibration_frozen_nodes:
            self._calibration_freeze_reason = None
        self._last_valid_at = max(
            (node.last_seen for node in self._nodes.values()),
            default=None)
        self._last_fresh = False
        self._fresh_node_ids.clear()
        self._fresh_measurement_keys.clear()
        for node_id in changed_node_ids:
            self._persisted_calibrations.pop(node_id, None)
        self._last_sequences = {
            node_id: sequence for node_id, sequence in self._last_sequences.items()
            if node_id in normalized
        }
        self._last_sequence_at = {
            node_id: timestamp
            for node_id, timestamp in self._last_sequence_at.items()
            if node_id in normalized
        }

    def set_receiver_configurations(self, configurations) -> None:
        """Configure stable receiver policies before runtime IDs are known."""
        if not self._dynamic_identity:
            raise ValueError(
                "receiver configurations require dynamic identity mode")
        normalized = self._normalize_receiver_configurations(configurations)
        self.receiver_configurations = normalized
        self._identity_quarantined.intersection_update(normalized)
        bindings = {
            receiver_id: node_id
            for receiver_id, node_id in self._receiver_node_bindings.items()
            if receiver_id in normalized
        }
        self.set_identity_bindings(bindings)

    def set_identity_bindings(self, bindings, reconciled_receivers=()) -> None:
        """Replace validated stable-receiver to runtime-node routes."""
        if not self._dynamic_identity:
            raise ValueError("dynamic identity mode is not enabled")
        if not isinstance(bindings, dict):
            raise ValueError("CSI identity bindings must be a mapping")
        normalized_bindings = {}
        seen_node_ids = set()
        for receiver_id, node_id in bindings.items():
            if (receiver_id not in self.receiver_configurations or
                    isinstance(node_id, bool) or not isinstance(node_id, int) or
                    not 0 <= node_id <= 255):
                raise ValueError("CSI identity binding is invalid")
            if node_id in seen_node_ids:
                raise ValueError("runtime CSI node IDs must be unique")
            seen_node_ids.add(node_id)
            normalized_bindings[receiver_id] = node_id

        node_configurations = {}
        for receiver_id, node_id in normalized_bindings.items():
            definition = dict(self.receiver_configurations[receiver_id])
            definition["receiver_id"] = receiver_id
            node_configurations[node_id] = definition
        self.set_node_configurations(node_configurations)
        self._receiver_node_bindings = normalized_bindings

        reconciled = set(reconciled_receivers or ())
        for receiver_id in reconciled:
            self._identity_quarantined.discard(receiver_id)
            node_id = normalized_bindings.get(receiver_id)
            if node_id is not None:
                node = self._nodes.get(node_id)
                if node is not None:
                    node.last_seen = 0.0
                self._last_sequences.pop(node_id, None)
                self._last_sequence_at.pop(node_id, None)
        if self._socket is not None and (
                self.receiver_configurations or self.node_configurations):
            self._error = ""

    def _receiver_ids_for_source(self, address: str) -> list:
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            return []
        return [
            receiver_id
            for receiver_id, definition in self.receiver_configurations.items()
            if any(ip.version == network.version and ip in network
                   for network in definition["allowed_sources"])
        ]

    def _quarantine_identity_mismatch(self, receiver_ids) -> None:
        self._rejected_frames.setdefault("identity_mismatch", 0)
        for receiver_id in receiver_ids:
            self._identity_quarantined.add(receiver_id)
            self._identity_mismatch_counts[receiver_id] = (
                self._identity_mismatch_counts.get(receiver_id, 0) + 1)
        self._identity_mismatch_packets += 1
        self._rejected_frames["identity_mismatch"] += 1

    def _accept_dynamic_identity(self, address: str, node_id: int) -> bool:
        """Authorize by source first, then require the metadata-bound ID."""
        receiver_ids = self._receiver_ids_for_source(address)
        if len(receiver_ids) != 1:
            if receiver_ids:
                self._quarantine_identity_mismatch(receiver_ids)
            else:
                self._rejected_frames["source_ip"] += 1
            return False
        receiver_id = receiver_ids[0]
        if receiver_id in self._identity_quarantined:
            return False
        expected_node_id = self._receiver_node_bindings.get(receiver_id)
        if expected_node_id is None:
            self._unbound_receiver_packets += 1
            self._rejected_frames.setdefault("unbound_receiver", 0)
            self._rejected_frames["unbound_receiver"] += 1
            return False
        if node_id != expected_node_id:
            self._quarantine_identity_mismatch((receiver_id,))
            return False
        return True
    def set_score_anchor(self, value: float) -> None:
        """Set the CSI motion-enter anchor used by the RuView score adapter."""
        value = float(value)
        if not math.isfinite(value) or not 0.0 < value < 1.0:
            raise ValueError("CSI score anchor must be between 0 and 1")
        self._score_anchor = value
        for node in self._nodes.values():
            node.set_score_anchor(value)

    def read(self) -> CsiObservation:
        if (self._iq_capture is not None and
                self._iq_capture.finalize_if_complete()):
            self._iq_capture = None
        self._last_fresh = False
        self._fresh_node_ids.clear()
        self._fresh_measurement_keys.clear()
        for node in self._nodes.values():
            node.sequence_gap_events = 0
            node.sequence_missing_frames = 0
        if self._socket is not None:
            for _ in range(256):
                try:
                    data, source = self._socket.recvfrom(8192)
                except BlockingIOError:
                    break
                except OSError as exc:
                    self._error = f"CSI UDP receive failed: {exc}"
                    break
                self._datagrams_received += 1
                if data.startswith(_SOURCE_MAC_DIAG_MAGIC):
                    self._source_mac_diagnostic_packets += 1
                    try:
                        diagnostic = self.parse_source_mac_diagnostic(data)
                    except ValueError:
                        self._malformed_source_mac_diagnostics += 1
                        continue
                    node_id = diagnostic["node_id"]
                    if self._dynamic_identity:
                        authorized = self._accept_dynamic_identity(
                            source[0], node_id)
                    else:
                        authorized = (
                            node_id in self.allow_node_ids and
                            self._source_allowed(source[0], node_id))
                    if not authorized:
                        self._rejected_source_mac_diagnostics += 1
                        continue
                    diagnostic["received_at"] = time.time()
                    self._source_mac_diagnostics[node_id] = diagnostic
                    continue
                try:
                    frame = self.parse_frame(data)
                except ValueError:
                    if (len(data) >= 4 and
                            struct.unpack_from("<I", data)[0] == _CSI_MAGIC):
                        self._malformed_csi_datagrams += 1
                    else:
                        self._unsupported_datagrams += 1
                    continue
                self._protocol_valid_frames += 1
                if self._dynamic_identity:
                    if not self._accept_dynamic_identity(
                            source[0], frame.node_id):
                        continue
                else:
                    if frame.node_id not in self.allow_node_ids:
                        self._rejected_frames["node_id"] += 1
                        continue
                if not self._source_allowed(source[0], frame.node_id):
                    self._rejected_frames["source_ip"] += 1
                    continue
                now = time.monotonic()
                if frame.node_id in self._resume_pending_nodes:
                    previous_node = self._nodes.get(frame.node_id)
                    incoming_layout = {
                        "antennas": frame.antennas,
                        "subcarriers": frame.subcarriers,
                        "frequency_mhz": frame.frequency_mhz,
                        "ppdu_type": frame.ppdu_type,
                    }
                    if (previous_node is not None and
                            previous_node.frame_layout() != incoming_layout):
                        # Re-enter the existing saved-record compatibility
                        # path with the new frame layout instead of reusing a
                        # processor learned under a different PHY layout.
                        self._nodes.pop(frame.node_id, None)
                        self._calibration_restore_status.pop(
                            frame.node_id, None)
                        self._calibration_started_nodes.discard(frame.node_id)
                    self._resume_pending_nodes.discard(frame.node_id)
                previous = self._last_sequences.get(frame.node_id)
                rebooted = False
                sequence_advance = None
                if previous is not None:
                    distance = (frame.sequence - previous) & 0xFFFFFFFF
                    stale_gap = (
                        now - self._last_sequence_at.get(frame.node_id, now)
                        > self.stale_after)
                    sequence_restarted = distance >= 0x80000000
                    if distance == 0 or (sequence_restarted and not stale_gap):
                        self._rejected_frames["sequence"] += 1
                        continue
                    # A quiet interval alone is not a reboot. Preserve the
                    # calibrated node when frames resume with a forward
                    # sequence; reset only when a stale sender resumes from a
                    # genuinely earlier sequence number.
                    rebooted = stale_gap and sequence_restarted
                if not rebooted and previous is not None:
                    sequence_advance = distance
                if rebooted and previous is not None:
                    self._nodes.pop(frame.node_id, None)
                    self._calibration_started_nodes.discard(frame.node_id)
                self._last_sequences[frame.node_id] = frame.sequence
                self._last_sequence_at[frame.node_id] = now
                measurement_key = frame.node_id
                self._protocol_frames[measurement_key] = {
                    "last_seen": now,
                    "frame": frame,
                }
                self._error = ""
                self._last_valid_at = now
                self._accepted_frames += 1
                self._last_fresh = True
                self._fresh_node_ids.add(measurement_key)
                if measurement_key not in self.node_configurations:
                    # The ADR-018 frame is protocol-validated and its receiver
                    # RSSI remains available, but disabled CSI motion
                    # processing does not allocate or advance a CSI processor.
                    continue
                if self.node_configurations[measurement_key].get(
                        "csi_enabled") is not True:
                    # Preserve the validated receiver-level RSSI/transport
                    # observation without advancing CSI processor state.
                    continue
                if self.node_configurations[measurement_key].get(
                        "processing_suspended") is True:
                    # AP administration is a RavenScope processing-boundary
                    # gate based only on its fresh effective-source context.
                    # Keep authorized transport/RSSI telemetry and calibration
                    # state, but do not advance the CSI processor.
                    continue
                self._fresh_measurement_keys.add(measurement_key)
                node = self._nodes.get(measurement_key)
                if node is None:
                    definition = self.node_configurations[frame.node_id]
                    node = _NodeCalibration(
                        definition["calibration_seconds"],
                        algorithm=definition["algorithm"],
                        ruview_top_k=definition["ruview_top_k"],
                        ruview_presence_threshold=definition[
                            "ruview_presence_threshold"],
                        ruview_max_subcarriers=definition[
                            "ruview_max_subcarriers"])
                    node.set_score_anchor(self._score_anchor)
                    saved_record = self._pending_calibration_records.pop(
                        measurement_key, None)
                    if saved_record is not None:
                        try:
                            node.restore_calibration_record(
                                saved_record, frame_layout={
                                    "antennas": frame.antennas,
                                    "subcarriers": frame.subcarriers,
                                    "frequency_mhz": frame.frequency_mhz,
                                    "ppdu_type": frame.ppdu_type,
                                })
                        except (TypeError, ValueError, OverflowError) as exc:
                            self._calibration_restore_status[measurement_key] = {
                                "status": "rejected", "reason": str(exc),
                            }
                        else:
                            self._calibration_restore_status[measurement_key] = {
                                "status": "restored", "reason": None,
                            }
                            self._queue_calibration_lifecycle_event(
                                "calibration_restore_accepted",
                                measurement_key, record=saved_record,
                                node=node)
                    saved_floor = self._persisted_calibrations.pop(
                        measurement_key, None)
                    if (saved_floor is not None and saved_record is None and
                            definition["algorithm"] == "ravenscope"):
                        node.restore(saved_floor)
                    self._nodes[measurement_key] = node
                if self._iq_capture is not None:
                    try:
                        if not self._iq_capture.record(frame):
                            self._iq_capture = None
                    except OSError:
                        self._iq_capture = None
                node_frozen = (
                    self.calibration_frozen or
                    measurement_key in self._calibration_frozen_nodes)
                update_calibration = not node_frozen
                ruview = node.ruview
                calibration_was_complete = node.calibrated
                if (update_calibration and
                        not calibration_was_complete and
                        measurement_key not in
                        self._calibration_started_nodes):
                    self._calibration_started_nodes.add(measurement_key)
                    self._queue_calibration_lifecycle_event(
                        "calibration_started", measurement_key, node=node)
                node.push(
                    frame, now,
                    update_calibration=update_calibration,
                    sequence_advance=sequence_advance)
                if (ruview and not calibration_was_complete and
                        ruview.baseline_calibrated):
                    self._queue_calibration_lifecycle_event(
                        "calibration_completed", measurement_key, node=node)
                if (not calibration_was_complete and
                        node.algorithm == "ravenscope" and node.calibrated):
                    self._queue_calibration_lifecycle_event(
                        "calibration_completed", measurement_key, node=node)
                if sequence_advance is not None and sequence_advance > 1:
                    node.sequence_gap_events += 1
                    node.sequence_missing_frames += sequence_advance - 1

        now = time.monotonic()
        active = [
            (key, node) for key, node in self._nodes.items()
            if (now - node.last_seen <= self.stale_after and
                self.node_configurations.get(key, {}).get(
                    "csi_enabled") is True and
                self.node_configurations.get(key, {}).get(
                    "processing_suspended") is not True)
        ]
        age = (now - self._last_valid_at
               if self._last_valid_at is not None else None)
        transport_active = [
            (key, state) for key, state in self._protocol_frames.items()
            if (key in self.node_configurations and
                now - state["last_seen"] <= self.stale_after)
        ]
        connected = bool(transport_active)
        measurement_fresh = bool(self._fresh_measurement_keys)
        calibrated = bool(active) and connected and all(
            node.calibrated for _key, node in active)
        node_health = {}
        measurements = []
        for node_id, node in self._nodes.items():
            node_age = max(0.0, now - node.last_seen)
            protocol_state = self._protocol_frames.get(node_id)
            transport_age = (
                max(0.0, now - protocol_state["last_seen"])
                if protocol_state is not None else node_age)
            node_connected = transport_age <= self.stale_after
            measurement_key = node_id
            definition = self.node_configurations.get(node_id, {})
            processing_suspended = (
                definition.get("processing_suspended") is True)
            processing_enabled = (
                definition.get("csi_enabled") is True and
                not processing_suspended)
            node_measurement_fresh = (
                measurement_key in self._fresh_measurement_keys and
                processing_enabled)
            detection_eligible = (
                node_measurement_fresh and node.calibrated)
            restore_status = self._calibration_restore_status.get(
                node_id, {})
            required_samples = (
                RuViewReferenceProcessor.CALIBRATION_FRAMES
                if node.ruview is not None and
                node.ruview.fixed_presence_threshold == 0.0 else
                0 if node.ruview is not None else 5)
            sample_count = (
                node.ruview.calibration_count
                if node.ruview is not None else len(node.noise_samples))
            observation_remaining = (
                max(0.0, node.calibration_seconds -
                    max(0.0, now - node.started_at))
                if node.algorithm == "ravenscope" and not node.calibrated
                else 0.0)
            node_frozen = (
                self.calibration_frozen or
                measurement_key in self._calibration_frozen_nodes)
            waiting_for = (
                "observation_duration"
                if node.algorithm == "ravenscope" and observation_remaining > 0
                else "sample_count"
                if sample_count < required_samples else None)
            actively_learning = bool(
                not node.calibrated and not node_frozen and
                measurement_key in self._fresh_measurement_keys)
            if node.calibrated:
                calibration_progress_status = (
                    "restored"
                    if restore_status.get("status") == "restored" else
                    "calibration_completed")
            elif node_frozen:
                calibration_progress_status = "calibration_blocked"
            elif restore_status.get("status") == "pending":
                calibration_progress_status = "restoring_saved_calibration"
            elif actively_learning:
                calibration_progress_status = "actively_learning"
            elif waiting_for == "observation_duration":
                calibration_progress_status = "waiting_for_observation_duration"
            elif waiting_for == "sample_count":
                calibration_progress_status = "waiting_for_sample_count"
            else:
                calibration_progress_status = "actively_learning"
            row = {
                "node_id": node_id,
                "protocol": "ADR-018",
                "attribution_level": "receiver",
                "fresh": node_id in self._fresh_node_ids,
                "connected": node_connected,
                "transport_fresh": node_id in self._fresh_node_ids,
                "measurement_fresh": node_measurement_fresh,
                "processing_suspended": processing_suspended,
                "csi_processing_enabled": processing_enabled,
                "processor_available": True,
                "calibration_ready": node.calibrated,
                "detection_eligible": detection_eligible,
                "freshness": (
                    "suspended" if processing_suspended else
                    "fresh" if node_measurement_fresh else
                    "cached" if node_connected and
                    node_age <= self.stale_after else
                    "stale" if node_connected else "unavailable"),
                "calibrated": (
                    node_connected and node.calibrated and processing_enabled),
                "calibration_state": (
                    "suspended" if processing_suspended else
                    "ready" if node_connected and node.calibrated and
                    processing_enabled else
                    "calibrating" if node_connected and processing_enabled else
                    "disabled" if not processing_enabled else "disconnected"),
                "calibration_remaining": (
                    max(0.0, node.calibration_seconds -
                        (now - node.started_at))
                    if (node_connected and processing_enabled and
                        not node.calibrated and
                        node.algorithm == "ravenscope") else 0.0),
                "calibration_persistence_status": (
                    self._calibration_restore_status.get(
                        node_id, {}).get("status")),
                "calibration_persistence_reason": (
                    self._calibration_restore_status.get(
                        node_id, {}).get("reason")),
                "calibration_progress_status": calibration_progress_status,
                "calibration_samples": sample_count,
                "calibration_required_samples": required_samples,
                "calibration_samples_remaining": max(
                    0, required_samples - sample_count),
                "calibration_observation_remaining": observation_remaining,
                "calibration_waiting_for": waiting_for,
                "calibration_blocker_reason": (
                    self._calibration_freeze_reason if node_frozen else None),
                "csi_algorithm": node.algorithm,
                "ruview_motion_energy": (
                    node.ruview.motion_energy if node.ruview else None),
                "ruview_presence_threshold": (
                    node.ruview.presence_threshold if node.ruview else None),
                "ruview_presence_detected": (
                    node.ruview.presence_detected if node.ruview else None),
                "ruview_baseline_calibrated": (
                    node.ruview.baseline_calibrated if node.ruview else None),
                "ruview_calibration_frames": (
                    node.ruview.calibration_count if node.ruview else None),
                "ruview_calibration_frames_remaining": (
                    node.ruview.calibration_frames_remaining
                    if node.ruview else None),
                "ruview_calibration_mean": (
                    node.ruview.calibration_mean if node.ruview else None),
                "ruview_calibration_sigma": (
                    node.ruview.calibration_sigma if node.ruview else None),
                "ruview_top_k_indices": (
                    list(node.ruview.top_k_indices) if node.ruview else None),
                "ruview_top_k_variances": (
                    list(node.ruview.last_top_k_variances)
                    if node.ruview else None),
                "ruview_primary_subcarrier": (
                    node.ruview.primary_subcarrier if node.ruview else None),
                "ruview_primary_variance": (
                    node.ruview.primary_variance if node.ruview else None),
                "ruview_phase_window_count": (
                    node.ruview.phase_window_count if node.ruview else None),
                "ruview_input_fidelity": (
                    node.ruview.last_input_fidelity if node.ruview else None),
                "ruview_sanitized_input_frames": (
                    node.ruview.sanitized_input_frames if node.ruview else 0),
                "signal_quality": node.signal_quality if node_connected else None,
                "motion_score": (
                    node.motion_score if detection_eligible else None),
                "sample_age": node_age if node_age <= self.stale_after else None,
                "sample_time": (
                    node.last_seen if node_age <= self.stale_after else None),
                "antennas": node.antennas if node_connected else None,
                "subcarriers": node.subcarriers if node_connected else 0,
                "previous_antennas": node.previous_antennas,
                "previous_subcarriers": node.previous_subcarriers,
                "previous_frequency_mhz": node.previous_frequency_mhz,
                "previous_ppdu_type": node.previous_ppdu_type,
                "previous_frame_flags": node.previous_frame_flags,
                "comparison_shape_changed": node.comparison_shape_changed,
                "comparison_metadata_changed": (
                    node.comparison_metadata_changed),
                "comparison_change_fields": node.comparison_change_fields,
                "frequency_mhz": (
                    node.frequency_mhz if node_connected else None),
                "rssi_dbm": node.rssi_dbm if node_connected else None,
                "noise_floor_dbm": (
                    node.noise_floor_dbm if node_connected else None),
                "ppdu_type": node.ppdu_type,
                "frame_sequence": node.frame_sequence,
                "frequency_change_count": node.frequency_change_count,
                "last_frequency_change_from_mhz": (
                    node.last_frequency_change_from_mhz),
                "last_frequency_change_to_mhz": (
                    node.last_frequency_change_to_mhz),
                "last_frequency_change_sequence": (
                    node.last_frequency_change_sequence),
                "frame_flags": node.frame_flags,
                "last_sequence_advance": node.last_sequence_advance,
                "sequence_gap_events": node.sequence_gap_events,
                "sequence_missing_frames": node.sequence_missing_frames,
                "log_amplitude_delta": node.log_amplitude_delta,
                "log_amplitude_delta_p10": node.log_amplitude_delta_p10,
                "log_amplitude_delta_p90": node.log_amplitude_delta_p90,
                "log_amplitude_delta_max": node.log_amplitude_delta_max,
                "calibration_noise_floor": node.calibration_noise_floor,
                "motion_delta_threshold": node.motion_delta_threshold,
                "motion_delta_saturation": node.motion_delta_saturation,
                "shadow_history_frames": node.shadow_history_frames,
                "shadow_log_amplitude_variance": (
                    node.shadow_log_amplitude_variance),
                "shadow_normalized_change": node.shadow_normalized_change,
                "shadow_phase_circular_variance": (
                    node.shadow_phase_circular_variance),
                "shadow_phase_change_rms": node.shadow_phase_change_rms,
                "shadow_phase_valid_subcarriers": (
                    node.shadow_phase_valid_subcarriers),
            }
            measurements.append(row)
            aggregate = node_health.setdefault(node_id, {
                "fresh": False, "connected": False, "calibrated": False,
                "transport_fresh": False, "measurement_fresh": False,
                "processing_suspended": False, "processor_available": False,
                "calibration_ready": False, "detection_eligible": False,
                "signal_quality": None, "motion_score": None,
                "sample_age": None, "subcarriers": 0,
                "calibration_remaining": 0.0,
            })
            for key in (
                    "freshness", "transport_fresh", "measurement_fresh",
                    "processing_suspended", "csi_processing_enabled",
                    "processor_available", "calibration_ready",
                    "detection_eligible",
                    "antennas", "subcarriers", "previous_antennas",
                    "previous_subcarriers", "previous_frequency_mhz",
                    "previous_ppdu_type", "previous_frame_flags",
                    "comparison_shape_changed",
                    "comparison_metadata_changed", "comparison_change_fields",
                    "frequency_mhz", "rssi_dbm", "noise_floor_dbm",
                    "ppdu_type", "frame_sequence",
                    "frequency_change_count",
                    "last_frequency_change_from_mhz",
                    "last_frequency_change_to_mhz",
                    "last_frequency_change_sequence",
                    "frame_flags", "last_sequence_advance",
                    "csi_algorithm", "ruview_motion_energy",
                    "calibration_progress_status", "calibration_samples",
                    "calibration_required_samples",
                    "calibration_samples_remaining",
                    "calibration_observation_remaining",
                    "calibration_waiting_for",
                    "calibration_blocker_reason",
                    "ruview_presence_threshold", "ruview_presence_detected",
                    "ruview_baseline_calibrated", "ruview_calibration_frames",
                    "ruview_calibration_frames_remaining",
                    "ruview_calibration_mean", "ruview_calibration_sigma",
                    "ruview_top_k_indices", "ruview_top_k_variances",
                    "ruview_primary_subcarrier", "ruview_primary_variance",
                    "ruview_phase_window_count", "ruview_input_fidelity",
                    "ruview_sanitized_input_frames",
                    "sequence_gap_events", "sequence_missing_frames",
                    "log_amplitude_delta", "log_amplitude_delta_p10",
                    "log_amplitude_delta_p90", "log_amplitude_delta_max",
                    "calibration_noise_floor",
                    "motion_delta_threshold", "motion_delta_saturation",
                    "shadow_history_frames",
                    "shadow_log_amplitude_variance",
                    "shadow_normalized_change",
                    "shadow_phase_circular_variance",
                    "shadow_phase_change_rms",
                    "shadow_phase_valid_subcarriers"):
                aggregate[key] = row[key]
            aggregate["fresh"] = aggregate["fresh"] or row["fresh"]
            aggregate["transport_fresh"] = (
                aggregate["transport_fresh"] or row["transport_fresh"])
            aggregate["measurement_fresh"] = (
                aggregate["measurement_fresh"] or row["measurement_fresh"])
            aggregate["processing_suspended"] = (
                aggregate["processing_suspended"] or
                row["processing_suspended"])
            aggregate["processor_available"] = (
                aggregate["processor_available"] or row["processor_available"])
            aggregate["calibration_ready"] = (
                aggregate["calibration_ready"] or row["calibration_ready"])
            aggregate["detection_eligible"] = (
                aggregate["detection_eligible"] or row["detection_eligible"])
            aggregate["connected"] = aggregate["connected"] or node_connected
            aggregate["calibrated"] = aggregate["calibrated"] or row["calibrated"]
            if node_connected:
                aggregate["signal_quality"] = max(
                    aggregate["signal_quality"] or 0.0, node.signal_quality)
            if detection_eligible:
                aggregate["motion_score"] = max(
                    aggregate["motion_score"] or 0.0, node.motion_score)
            if node_age <= self.stale_after:
                aggregate["sample_age"] = min(
                    aggregate["sample_age"] if aggregate["sample_age"] is not None
                    else node_age, node_age)
            if node_connected:
                aggregate["subcarriers"] = max(
                    aggregate["subcarriers"], node.subcarriers)
            aggregate["calibration_remaining"] = max(
                aggregate["calibration_remaining"], row["calibration_remaining"])

        for node_id, protocol_state in self._protocol_frames.items():
            if node_id in self._nodes:
                continue
            frame = protocol_state["frame"]
            node_age = max(0.0, now - protocol_state["last_seen"])
            node_connected = node_age <= self.stale_after
            definition = self.node_configurations.get(node_id, {})
            processing_suspended = (
                definition.get("processing_suspended") is True)
            processing_enabled = (
                definition.get("csi_enabled") is True and
                not processing_suspended)
            measurements.append({
                "node_id": node_id,
                "protocol": "ADR-018",
                "attribution_level": "receiver",
                "fresh": node_id in self._fresh_node_ids,
                "connected": node_connected,
                "transport_fresh": node_id in self._fresh_node_ids,
                "measurement_fresh": False,
                "processing_suspended": processing_suspended,
                "processor_available": False,
                "calibration_ready": False,
                "detection_eligible": False,
                "calibrated": False,
                "calibration_state": (
                    "suspended" if processing_suspended else
                    "disabled" if not processing_enabled else "calibrating"),
                "freshness": (
                    "suspended" if processing_suspended else
                    "fresh" if node_connected and node_id in
                    self._fresh_node_ids else
                    "cached" if node_connected else "unavailable"),
                "calibration_remaining": 0.0,
                "calibration_progress_status": "measurement_disabled",
                "calibration_blocker_reason": (
                    "CSI motion processing is disabled for this receiver"),
                "csi_processing_enabled": False,
                "signal_quality": None,
                "motion_score": None,
                "sample_age": node_age if node_connected else None,
                "sample_time": protocol_state["last_seen"],
                "antennas": frame.antennas,
                "subcarriers": frame.subcarriers,
                "frequency_mhz": frame.frequency_mhz,
                "rssi_dbm": frame.rssi_dbm,
                "noise_floor_dbm": frame.noise_floor_dbm,
                "frame_sequence": frame.sequence,
                "ppdu_type": frame.ppdu_type,
                "frame_flags": frame.flags,
            })
        calibration_remaining = max(
            (
                max(0.0, node.calibration_seconds -
                    (now - node.started_at))
                for _key, node in active
                if not node.calibrated and node.algorithm == "ravenscope"
            ),
            default=0.0)
        scores = [node.motion_score for _key, node in active if node.calibrated]
        quality = (
            sum(node.signal_quality for _key, node in active) / len(active)
            if active else None)
        score = max(scores) if scores else None
        state = (
            "ready" if calibrated else
            "suspended" if connected and not active else
            "calibrating" if connected else
            "unconfigured" if not (
                self.allow_node_ids or self.receiver_configurations) else
            "unavailable" if self._error else "disconnected")
        return CsiObservation(
            configured=bool(
                self.allow_node_ids or self.receiver_configurations),
            connected=connected, fresh=self._last_fresh,
            calibrated=calibrated, calibration_state=state,
            signal_quality=quality, motion_score=score,
            sample_age=age if connected else None,
            node_count=len(active),
            subcarriers=max((node.subcarriers for _key, node in active), default=0),
            accepted_frames=self._accepted_frames,
            calibration_remaining=calibration_remaining,
            error=self._error, node_health=node_health,
            measurements=measurements,
            datagrams_received=self._datagrams_received,
            protocol_valid_frames=self._protocol_valid_frames,
            malformed_csi_datagrams=self._malformed_csi_datagrams,
            unsupported_datagrams=self._unsupported_datagrams,
            rejected_frames=dict(self._rejected_frames),
            source_mac_diagnostics={
                node_id: {
                    **diagnostic,
                    "sources": [
                        dict(source) for source in diagnostic["sources"]],
                }
                for node_id, diagnostic in self._source_mac_diagnostics.items()
            },
            source_mac_diagnostic_packets=(
                self._source_mac_diagnostic_packets),
            malformed_source_mac_diagnostics=(
                self._malformed_source_mac_diagnostics),
            rejected_source_mac_diagnostics=(
                self._rejected_source_mac_diagnostics),
            identity_mismatch_packets=self._identity_mismatch_packets,
            identity_mismatch_counts=dict(self._identity_mismatch_counts),
            quarantined_receivers=sorted(self._identity_quarantined),
            unbound_receiver_packets=self._unbound_receiver_packets,
            transport_fresh=bool(self._fresh_node_ids),
            measurement_fresh=measurement_fresh)

    def close(self) -> None:
        if self._iq_capture is not None:
            self._iq_capture.close()
            self._iq_capture = None
        if self._socket is not None:
            self._socket.close()
            self._socket = None

    def reset_freshness(self) -> None:
        """Drop queued pre-transition frames without discarding calibration."""
        if self._socket is not None:
            while True:
                try:
                    self._socket.recvfrom(8192)
                except (BlockingIOError, OSError):
                    break
        self._last_valid_at = None
        self._last_fresh = False
        self._fresh_node_ids.clear()
        for node in self._nodes.values():
            node.last_seen = 0.0

    def reset_calibration(self) -> None:
        """Discard CSI noise floors so the next frames establish a new baseline."""
        self.reset_freshness()
        self._nodes.clear()
        self._persisted_calibrations.clear()
        self._pending_calibration_records.clear()
        self._calibration_restore_status.clear()
        self._calibration_lifecycle_events.clear()
        self._calibration_started_nodes.clear()
        if self._socket is not None:
            self._error = ""

    def restore_measurement(self, node_id: int, noise_floor: float) -> None:
        """Restore a receiver-level baseline on its next frame."""
        key = int(node_id)
        if key not in self.allow_node_ids:
            return
        if self.node_configurations[key]["algorithm"] == "ruview_reference":
            return
        if key in self._nodes:
            self._nodes[key].restore(float(noise_floor))
        else:
            self._persisted_calibrations[key] = float(noise_floor)

    def restore_calibration_record(self, node_id: int, record: dict) -> dict:
        """Queue or apply a versioned baseline after validating its contract."""
        key = int(node_id)
        if not isinstance(record, dict):
            result = {
                "status": "rejected",
                "reason": "calibration_record_invalid",
            }
            self._calibration_restore_status[key] = result
            return dict(result)
        definition = self.node_configurations.get(key)
        if definition is None:
            result = {
                "status": "rejected",
                "reason": "runtime_receiver_unbound",
            }
            self._calibration_restore_status[key] = result
            return dict(result)
        algorithm = definition["algorithm"]
        expected_version = (
            RuViewReferenceProcessor.ALGORITHM_VERSION
            if algorithm == "ruview_reference"
            else _NodeCalibration.ALGORITHM_VERSION)
        if record.get("algorithm") != algorithm:
            result = {
                "status": "rejected",
                "reason": "calibration_algorithm_mismatch",
            }
        elif record.get("algorithm_version") != expected_version:
            result = {
                "status": "rejected",
                "reason": "calibration_algorithm_version_unsupported",
            }
        elif algorithm == "ruview_reference":
            state = record.get("processor_state")
            expected_config = {
                "top_k": definition["ruview_top_k"],
                "max_subcarriers": definition["ruview_max_subcarriers"],
                "fixed_presence_threshold": (
                    definition["ruview_presence_threshold"]),
                "calibration_frames": (
                    RuViewReferenceProcessor.CALIBRATION_FRAMES),
                "sigma_multiplier": (
                    RuViewReferenceProcessor.CALIBRATION_SIGMA_MULT),
            }
            if (not isinstance(state, dict) or
                    state.get("configuration") != expected_config):
                result = {
                    "status": "rejected",
                    "reason": "ruview_configuration_mismatch",
                }
            else:
                result = {"status": "pending", "reason": None}
        elif (isinstance(record.get("noise_floor"), bool) or
              not isinstance(record.get("noise_floor"), (int, float)) or
              not math.isfinite(record["noise_floor"]) or
              record["noise_floor"] < 0):
            result = {
                "status": "rejected",
                "reason": "scalar_baseline_invalid",
            }
        else:
            result = {"status": "pending", "reason": None}

        if result["status"] == "rejected":
            self._pending_calibration_records.pop(key, None)
            self._calibration_restore_status[key] = result
            return dict(result)
        node = self._nodes.get(key)
        if node is None:
            self._pending_calibration_records[key] = deepcopy(record)
            self._calibration_restore_status[key] = result
            return dict(result)
        try:
            node.restore_calibration_record(record)
        except (TypeError, ValueError, OverflowError) as exc:
            result = {"status": "rejected", "reason": str(exc)}
        else:
            result = {"status": "restored", "reason": None}
            self._queue_calibration_lifecycle_event(
                "calibration_restore_accepted", key,
                record=record, node=node)
        self._calibration_restore_status[key] = result
        return dict(result)

    def calibration_restore_status(self, node_id: int) -> dict:
        return dict(self._calibration_restore_status.get(
            int(node_id), {"status": "not_loaded", "reason": None}))

    def mark_calibration_persisted(self, node_id: int) -> None:
        key = int(node_id)
        if self._calibration_restore_status.get(key, {}).get(
                "status") != "rejected":
            self._calibration_restore_status[key] = {
                "status": "stored", "reason": None}

    def mark_calibration_persistence_failed(
            self, node_id: int, reason: str) -> None:
        self._calibration_restore_status[int(node_id)] = {
            "status": "write_failed",
            "reason": reason or "settings_write_failed",
        }

    def export_calibration_records(self) -> dict:
        """Export complete supported CSI baselines keyed by runtime route."""
        records = {}
        for node_id, node in self._nodes.items():
            record = node.export_calibration_record()
            if record is not None and node_id in self.allow_node_ids:
                records[node_id] = record
        return records

    def export_calibrations(self) -> dict:
        """Return completed receiver-level baselines, not transient data."""
        return {
            key: node.noise_floor
            for key, node in self._nodes.items()
            if (node.calibrated and node.noise_floor is not None and
                node.algorithm == "ravenscope" and key in self.allow_node_ids)
        }

    def reset_measurement(self, node_id: int) -> None:
        """Reset one receiver-level CSI calibration."""
        key = int(node_id)
        self._nodes.pop(key, None)
        getattr(self, "_persisted_calibrations", {}).pop(key, None)
        getattr(self, "_pending_calibration_records", {}).pop(key, None)
        getattr(self, "_calibration_restore_status", {}).pop(key, None)
        self._fresh_measurement_keys.discard(key)
