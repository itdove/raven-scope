"""Room state machine.

Turns the continuous fused motion-energy stream into a small set of meaningful,
stable states with hysteresis and debouncing, so the UI and any automations
react to real transitions instead of flickering on every sample.

States:
  EMPTY   - energy at/near the calibrated floor for a sustained period
  STILL   - low but non-floor energy: someone present but not moving (sitting)
  MOTION  - clear movement in the space
  ACTIVE  - vigorous / continuous movement

Thresholds are set relative to the calibrated quiet baseline (energy ~0 when
still), so the same code adapts to any room after the 30 s calibration.
"""

from __future__ import annotations

import math
import time
from collections import Counter, deque
from dataclasses import dataclass
from typing import Optional, Tuple

EMPTY = "EMPTY"
STILL = "STILL"
MOTION = "MOTION"
ACTIVE = "ACTIVE"

_ORDER = {EMPTY: 0, STILL: 1, MOTION: 2, ACTIVE: 3}
_ACTIVITY_STATES = (EMPTY, STILL, MOTION, ACTIVE)


class RollingActivityState:
    """Select the highest state with enough samples in a rolling window."""

    def __init__(self, window_seconds: float = 3.0, required_peaks: int = 3):
        self.configure(window_seconds, required_peaks)

    def configure(self, window_seconds: float, required_peaks: int):
        self.window_seconds = float(window_seconds)
        self.required_peaks = int(required_peaks)
        self._observations = deque()

    def _prune(self, now: float):
        cutoff = float(now) - self.window_seconds
        while self._observations and self._observations[0][0] < cutoff:
            self._observations.popleft()

    def observe(self, timestamp: float, state: str):
        if state not in _ORDER:
            return
        timestamp = float(timestamp)
        if self._observations and timestamp <= self._observations[-1][0]:
            return
        self._observations.append((timestamp, state))
        self._prune(timestamp)

    def current(self, raw_state: str, now: float) -> str:
        self._prune(now)
        if raw_state not in _ORDER:
            return raw_state
        counts = Counter(state for _timestamp, state in self._observations)
        for state in (ACTIVE, MOTION, STILL, EMPTY):
            if counts[state] >= self.required_peaks:
                return state
        if raw_state in (EMPTY, STILL):
            return raw_state
        return STILL


@dataclass
class StateConfig:
    still_enter: float = 0.10   # energy above this => at least STILL
    motion_enter: float = 0.28  # => MOTION
    active_enter: float = 0.62  # => ACTIVE
    hysteresis: float = 0.06    # must drop this far below to step down
    debounce: int = 3           # consecutive samples required to change
    empty_hold: float = 6.0     # seconds of floor energy before declaring EMPTY


class RoomState:
    def __init__(self, cfg: Optional[StateConfig] = None):
        self.cfg = cfg or StateConfig()
        self.state = EMPTY
        self.since = time.monotonic()
        self._pending: Optional[str] = None
        self._pending_count = 0
        self._below_floor_since: Optional[float] = None

    def _target(self, energy: float,
                motion_enter: Optional[float] = None,
                thresholds: Optional[dict] = None) -> str:
        c = self.cfg
        if thresholds is None:
            still_enter = c.still_enter
            motion_enter = (
                c.motion_enter if motion_enter is None else motion_enter)
            active_enter = c.active_enter
        else:
            if not isinstance(thresholds, dict) or set(thresholds) != {
                    "still_enter", "motion_enter", "active_enter"}:
                raise ValueError(
                    "thresholds must contain still_enter, motion_enter, "
                    "and active_enter")
            values = []
            for name in ("still_enter", "motion_enter", "active_enter"):
                value = thresholds[name]
                if (isinstance(value, bool) or
                        not isinstance(value, (int, float))):
                    raise ValueError(
                        f"{name} must be a finite normalized score")
                try:
                    value = float(value)
                except (TypeError, ValueError, OverflowError) as exc:
                    raise ValueError(
                        f"{name} must be a finite normalized score") from exc
                if not math.isfinite(value):
                    raise ValueError(
                        f"{name} must be a finite normalized score")
                values.append(value)
            still_enter, motion_enter, active_enter = values
            if not (0.0 <= still_enter < motion_enter < active_enter <= 1.0):
                raise ValueError(
                    "thresholds must satisfy "
                    "0 <= still_enter < motion_enter < active_enter <= 1")
        cur = _ORDER[self.state]

        def lvl(e):
            if e >= active_enter:
                return ACTIVE
            if e >= motion_enter:
                return MOTION
            if e >= still_enter:
                return STILL
            return EMPTY

        t = lvl(energy)
        # Keep the configured absolute hysteresis band shared across
        # technologies; apply it to each selected technology's own boundaries.
        if _ORDER[t] < cur:
            exit_thresholds = [
                (ACTIVE, active_enter - c.hysteresis, MOTION),
                (MOTION, motion_enter - c.hysteresis, STILL),
                (STILL, max(0.0, still_enter - c.hysteresis), EMPTY),
            ]
            step_down_to = self.state
            for level, exit_at, lower in exit_thresholds:
                if _ORDER[level] <= cur and energy < exit_at:
                    step_down_to = lower
            return step_down_to
        return t

    def update(self, energy: float, now: Optional[float] = None,
               motion_enter: Optional[float] = None,
               thresholds: Optional[dict] = None
               ) -> Tuple[str, Optional[str]]:
        """Feed one fused value with optional complete technology boundaries.

        ``motion_enter`` remains for legacy callers. The engine passes a
        complete technology-specific threshold set; debounce and empty hold
        remain shared, as does the absolute hysteresis band.
        """
        now = time.monotonic() if now is None else float(now)
        target = self._target(
            energy, motion_enter=motion_enter, thresholds=thresholds)

        # EMPTY requires a sustained quiet hold to avoid declaring "empty" the
        # instant someone pauses.
        if target == EMPTY and self.state != EMPTY:
            if self._below_floor_since is None:
                self._below_floor_since = now
            if now - self._below_floor_since < self.cfg.empty_hold:
                target = STILL  # hold occupancy until the quiet period elapses
        else:
            self._below_floor_since = None

        if target == self.state:
            self._pending = None
            self._pending_count = 0
            return self.state, None

        if target == self._pending:
            self._pending_count += 1
        else:
            self._pending = target
            self._pending_count = 1

        if self._pending_count >= self.cfg.debounce:
            prev = self.state
            self.state = target
            self.since = now
            self._pending = None
            self._pending_count = 0
            return self.state, f"{prev}->{self.state}"
        return self.state, None

    def reset_pending(self) -> None:
        """Discard partial debounce evidence without changing current state."""
        self._pending = None
        self._pending_count = 0

    @property
    def dwell(self) -> float:
        return time.monotonic() - self.since
