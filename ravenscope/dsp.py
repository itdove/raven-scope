"""
Signal processing for WiFi RSSI motion sensing.

This is a faithful, stdlib-only implementation of the documented RuView
"$0 / Any WiFi" tier pipeline. RuView's full CSI stack uses Hampel outlier
rejection, a self-calibrating coherence gate, and motion-band power on phase;
on a commodity laptop we only have RSSI (one scalar per access point, not the
full 56-subcarrier complex CSI), so we apply the same *ideas* at the resolution
RSSI allows:

    raw RSSI  ->  Hampel despike  ->  EMA baseline / detrend
              ->  motion energy (windowed variance of the detrended signal)
              ->  coherence gate (reject links that are just noisy, not moving)
              ->  adaptive z-score anomaly score

Everything here is intentionally numpy-free so the whole app installs with
nothing but the Python standard library.
"""

from __future__ import annotations

import math
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Deque, Optional

_TRANSIENT_RESET_GAP_SECONDS = 3.0


def _median(values) -> float:
    s = sorted(values)
    n = len(s)
    if n == 0:
        return 0.0
    mid = n // 2
    if n % 2:
        return float(s[mid])
    return (s[mid - 1] + s[mid]) / 2.0


def _mean(values) -> float:
    return sum(values) / len(values) if values else 0.0


def _stdev(values, mean: Optional[float] = None) -> float:
    n = len(values)
    if n < 2:
        return 0.0
    m = _mean(values) if mean is None else mean
    var = sum((v - m) ** 2 for v in values) / (n - 1)
    return math.sqrt(var)


class Hampel:
    """Rolling Hampel filter: replaces outliers more than `k` MADs from the
    local median with the median. This is how RuView rejects the sudden RSSI
    spikes that come from rate adaptation / beacon jitter rather than motion."""

    def __init__(self, window: int = 7, k: float = 3.0):
        self.window = max(3, window | 1)  # force odd
        self.k = k
        self.buf: Deque[float] = deque(maxlen=self.window)

    def push(self, x: float) -> float:
        self.buf.append(x)
        if len(self.buf) < 3:
            return x
        med = _median(self.buf)
        mad = _median([abs(v - med) for v in self.buf]) * 1.4826 + 1e-9
        if abs(x - med) > self.k * mad:
            return med
        return x


@dataclass
class LinkStats:
    """Per-access-point (per-link) running state and derived motion metrics."""

    bssid: str
    ssid: str = ""
    last_rssi: float = 0.0
    baseline: float = 0.0          # slow EMA = the "still room" level
    energy: float = 0.0            # current motion energy (0..1-ish, scaled)
    raw_energy: float = 0.0        # unscaled windowed variance of detrend
    coherence: float = 0.0         # how trustworthy this link is right now
    samples: int = 0
    reliable: bool = False
    last_observed_at: Optional[float] = None
    physical_ap: str = ""
    location: str = ""
    band: str = ""


class LinkProcessor:
    """Turns a stream of RSSI readings for ONE access point into a motion
    energy value, following the RuView RSSI-tier pipeline."""

    def __init__(
        self,
        bssid: str,
        ssid: str = "",
        baseline_alpha: float = 0.02,
        motion_window: int = 16,
        hampel_window: int = 7,
        sample_interval: float = 0.4,
        physical_ap: str = "",
        location: str = "",
        band: str = "",
    ):
        if not math.isfinite(sample_interval) or sample_interval <= 0:
            raise ValueError("sample_interval must be finite and positive")
        self.stats = LinkStats(
            bssid=bssid, ssid=ssid, physical_ap=physical_ap,
            location=location, band=band)
        self.hampel = Hampel(window=hampel_window)
        self.baseline_alpha = baseline_alpha
        self.sample_interval = float(sample_interval)
        self.detrended: Deque[float] = deque(maxlen=motion_window)
        # calibration noise floor for this link (set during calibrate())
        self.noise_floor: float = 0.0
        self.noise_cal: Deque[float] = deque(maxlen=256)
        self._init = False
        self._last_elapsed_at: Optional[float] = None

    def push(self, rssi: float, calibrating: bool,
             observed_at: Optional[float] = None,
             elapsed_at: Optional[float] = None) -> LinkStats:
        """Process one fresh reading.

        ``observed_at`` is the source timestamp retained for freshness checks;
        ``elapsed_at`` is its monotonic equivalent for DSP time constants.
        """
        s = self.stats
        has_source_time = observed_at is not None
        observed_at = time.time() if observed_at is None else float(observed_at)
        if elapsed_at is not None:
            elapsed_at = float(elapsed_at)
        elif has_source_time:
            elapsed_at = observed_at
        else:
            # Direct callers without source timestamps represent nominal-rate
            # samples, preserving the public push() behavior.
            elapsed_at = (
                (self._last_elapsed_at or 0.0) + self.sample_interval)
        previous_elapsed_at = self._last_elapsed_at
        elapsed = self.sample_interval
        if previous_elapsed_at is not None:
            elapsed = elapsed_at - previous_elapsed_at
            if not math.isfinite(elapsed) or elapsed <= 0:
                elapsed = self.sample_interval
        if (previous_elapsed_at is not None and
                elapsed_at - previous_elapsed_at >
                _TRANSIENT_RESET_GAP_SECONDS):
            # Retain explicit/adaptive calibration but discard transient samples
            # across a long path outage; never bridge the gap as motion.
            self.hampel.buf.clear()
            self.detrended.clear()
        self._last_elapsed_at = elapsed_at
        s.last_rssi = rssi
        s.last_observed_at = observed_at
        s.samples += 1

        clean = self.hampel.push(rssi)

        if not self._init:
            s.baseline = clean
            self._init = True
        else:
            a = self.baseline_alpha
            # Post-calibration, slow down baseline adaptation during strong
            # perturbations so sustained motion or stationary presence isn't
            # absorbed into the "still room" baseline within ~20s, while still
            # tracking permanent environmental shifts (e.g. a closed door).
            if not calibrating:
                floor_est = max(self.noise_floor, 0.3)
                if abs(clean - s.baseline) > 2.0 * floor_est:
                    a *= 0.1
            # baseline_alpha is specified at the engine's nominal poll
            # interval. Scale it by elapsed source time so a sparse scan-cache
            # path has the same wall-clock baseline time constant as a live
            # path; otherwise one update every ~36 s adapts ~90x slower than
            # the nominal 0.4 s stream.
            if a <= 0:
                a = 0.0
            elif a >= 1:
                a = 1.0
            else:
                a = -math.expm1(
                    (elapsed / self.sample_interval) * math.log1p(-a))
            if clean != s.baseline:
                s.baseline = (1 - a) * s.baseline + a * clean

        residual = clean - s.baseline
        self.detrended.append(residual)

        # motion energy = RMS of the detrended residual over the window.
        # A still room sits near the noise floor; a moving body inflates it.
        if len(self.detrended) >= 4:
            rms = math.sqrt(_mean([d * d for d in self.detrended]))
        else:
            rms = abs(residual)
        s.raw_energy = rms

        if calibrating:
            self.noise_cal.append(rms)
            # provisional noise floor while calibrating
            self.noise_floor = _median(self.noise_cal) if self.noise_cal else rms

        # Coherence gate: a link is trustworthy if it actually moves above its
        # own calibrated noise floor. Dead/echoey links contribute ~nothing.
        floor = max(self.noise_floor, 0.3)
        excess = max(0.0, rms - floor)
        # squash into 0..~1 with a soft knee at ~3x the floor
        s.energy = 1.0 - math.exp(-excess / (1.5 * floor))
        s.coherence = min(1.0, excess / (3.0 * floor)) if floor > 0 else 0.0
        s.reliable = s.samples > 8 and floor < 8.0  # absurd noise => unreliable
        return s

    def finalize_calibration(self) -> None:
        if self.noise_cal:
            # use a high-ish percentile so normal jitter doesn't read as motion
            vals = sorted(self.noise_cal)
            idx = min(len(vals) - 1, int(0.75 * len(vals)))
            self.noise_floor = max(vals[idx], 0.3)

    def restore_calibration(self, baseline: float, noise_floor: float) -> None:
        """Restore only the learned baseline after a short capture dropout."""
        if not math.isfinite(baseline) or not math.isfinite(noise_floor):
            raise ValueError("calibration values must be finite")
        self.stats.baseline = float(baseline)
        self.noise_floor = max(float(noise_floor), 0.3)
        self._init = True


class AnomalyZScore:
    """Adaptive z-score on the fused motion energy. Flags bursts that are far
    above the recent rolling distribution (e.g. a sudden entry, a fall-like
    lunge). Mirrors RuView's debounce + cooldown so one spike isn't an alarm."""

    def __init__(self, window: int = 240, k: float = 4.0, debounce: int = 3,
                 cooldown: int = 30):
        self.buf: Deque[float] = deque(maxlen=window)
        self.k = k
        self.debounce = debounce
        self.cooldown = cooldown
        self._hot = 0
        self._cool = 0

    def push(self, energy: float):
        """Returns (z_score, is_anomaly)."""
        if self._cool > 0:
            self._cool -= 1
        z = 0.0
        if len(self.buf) >= 20:
            m = _mean(self.buf)
            sd = _stdev(self.buf, m)
            if sd > 1e-6:
                z = (energy - m) / sd
        self.buf.append(energy)

        is_anom = False
        if z >= self.k and self._cool == 0:
            self._hot += 1
            if self._hot >= self.debounce:
                is_anom = True
                self._hot = 0
                self._cool = self.cooldown
        else:
            self._hot = max(0, self._hot - 1)
        return z, is_anom
