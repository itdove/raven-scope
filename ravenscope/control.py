"""Persistence for dashboard arm/disarm control state."""

from __future__ import annotations

import json
import math
import os
import tempfile
import threading
import time
from dataclasses import asdict
from typing import Optional, Tuple

from .confirmation import ConfirmationSettings
from .capture.base import normalize_bssid
from .state import StateConfig


class ArmStateStore:
    """Atomically persist only the armed flag and its start timestamp."""

    def __init__(self, path: str):
        self.path = os.path.abspath(os.path.expanduser(path))

    def load(self) -> Tuple[bool, Optional[float]]:
        try:
            with open(self.path, "r", encoding="utf-8") as stream:
                data = json.load(stream)
        except FileNotFoundError:
            return False, None
        except (OSError, ValueError, TypeError):
            # A damaged/unreadable state file must fail safe to DISARMED.
            return False, None
        if not isinstance(data, dict) or type(data.get("armed")) is not bool:
            return False, None
        armed = data["armed"]
        armed_at = data.get("armed_at")
        if not armed:
            return False, None
        if (isinstance(armed_at, bool) or
                not isinstance(armed_at, (int, float)) or
                not math.isfinite(armed_at) or armed_at <= 0):
            return True, time.time()
        return True, float(armed_at)

    def save(self, armed: bool, armed_at: Optional[float]) -> None:
        parent = os.path.dirname(self.path) or "."
        os.makedirs(parent, mode=0o700, exist_ok=True)
        payload = {
            "armed": bool(armed),
            "armed_at": float(armed_at) if armed and armed_at is not None else None,
        }
        fd, temporary = tempfile.mkstemp(
            prefix=".ravenscope-arm-", suffix=".tmp", dir=parent)
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(payload, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise


class AlarmSettingsStore:
    """Atomically persist alarm sensitivity and confirmation preferences."""

    def __init__(self, path: str):
        self.path = os.path.abspath(os.path.expanduser(path))

    def load(self) -> ConfirmationSettings:
        try:
            with open(self.path, "r", encoding="utf-8") as stream:
                data = json.load(stream)
        except FileNotFoundError:
            return ConfirmationSettings()
        except (OSError, ValueError, TypeError):
            return ConfirmationSettings()
        if not isinstance(data, dict):
            return ConfirmationSettings()
        try:
            return ConfirmationSettings(
                sensitivity=data.get("sensitivity", "medium"),
                motion_confirmation_seconds=data.get(
                    "motion_confirmation_seconds", 3.0),
                motion_confirmation_peaks=data.get(
                    "motion_confirmation_peaks", 3),
            )
        except (TypeError, ValueError):
            return ConfirmationSettings()

    def save(self, settings: ConfirmationSettings) -> None:
        if not isinstance(settings, ConfirmationSettings):
            raise ValueError("settings must be ConfirmationSettings")
        parent = os.path.dirname(self.path) or "."
        os.makedirs(parent, mode=0o700, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(
            prefix=".ravenscope-alarm-", suffix=".tmp", dir=parent)
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump(asdict(settings), stream, sort_keys=True)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
        except Exception:
            try:
                os.close(descriptor)
            except OSError:
                pass
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise


class BssidSettingsStore:
    """Persist disabled BSSID paths, scoped to their receiving RSSI sensor."""

    def __init__(self, path: str):
        self.path = os.path.abspath(os.path.expanduser(path))

    def load(self) -> set:
        by_receiver = self.load_by_receiver()
        return set().union(*by_receiver.values()) if by_receiver else set()

    def load_by_receiver(self) -> dict:
        try:
            with open(self.path, "r", encoding="utf-8") as stream:
                data = json.load(stream)
        except (OSError, ValueError, TypeError):
            return {}
        if not isinstance(data, dict):
            return {}
        result = {}
        configured = data.get("disabled_bssids_by_receiver")
        if isinstance(configured, dict):
            for receiver_id, values in configured.items():
                if not isinstance(receiver_id, str) or not isinstance(values, list):
                    continue
                result[receiver_id] = self._normalize(values)
        legacy = data.get("disabled_bssids", ())
        if isinstance(legacy, list):
            result["*"] = self._normalize(legacy)
        return {receiver: values for receiver, values in result.items() if values}

    @staticmethod
    def _normalize(values) -> set:
        normalized = set()
        for bssid in values:
            try:
                normalized.add(normalize_bssid(bssid))
            except (TypeError, ValueError):
                continue
        return normalized

    def save(self, disabled_bssids) -> None:
        normalized = sorted({normalize_bssid(bssid) for bssid in disabled_bssids})
        self._write({"disabled_bssids": normalized})

    def save_by_receiver(self, disabled_bssids_by_receiver) -> None:
        normalized = {
            receiver_id: sorted({
                normalize_bssid(bssid) for bssid in bssids
            })
            for receiver_id, bssids in disabled_bssids_by_receiver.items()
            if bssids
        }
        self._write({"disabled_bssids_by_receiver": normalized})

    def _write(self, data) -> None:
        parent = os.path.dirname(self.path) or "."
        os.makedirs(parent, mode=0o700, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(
            prefix=".ravenscope-bssids-", suffix=".tmp", dir=parent)
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump(data, stream, sort_keys=True)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
        except Exception:
            try:
                os.close(descriptor)
            except OSError:
                pass
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise


class ReceiverSettingsStore:
    """Persist receiver IDs that are disabled in the dashboard."""

    def __init__(self, path: str):
        self.path = os.path.abspath(os.path.expanduser(path))

    def load(self) -> set:
        try:
            with open(self.path, "r", encoding="utf-8") as stream:
                data = json.load(stream)
        except (OSError, ValueError, TypeError):
            return set()
        disabled = data.get("disabled_receivers", ()) if isinstance(data, dict) else ()
        return {
            receiver_id for receiver_id in disabled
            if isinstance(receiver_id, str) and receiver_id
        } if isinstance(disabled, list) else set()

    def save(self, disabled_receivers) -> None:
        normalized = sorted({
            receiver_id for receiver_id in disabled_receivers
            if isinstance(receiver_id, str) and receiver_id
        })
        parent = os.path.dirname(self.path) or "."
        os.makedirs(parent, mode=0o700, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(
            prefix=".ravenscope-receivers-", suffix=".tmp", dir=parent)
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump({"disabled_receivers": normalized}, stream, sort_keys=True)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
        except Exception:
            try:
                os.close(descriptor)
            except OSError:
                pass
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise


class SensingSettingsStore:
    """Persist sensing mode, motion thresholds, and independent baselines."""

    MODES = {"rssi", "csi", "hybrid", "fallback"}
    PRIORITIES = {"CSI_FIRST", "RSSI_FIRST"}

    def __init__(self, path: str):
        self.path = os.path.abspath(os.path.expanduser(path))
        self._lock = threading.Lock()

    def _read(self) -> dict:
        try:
            with open(self.path, "r", encoding="utf-8") as stream:
                data = json.load(stream)
        except (OSError, ValueError, TypeError):
            return {}
        return data if isinstance(data, dict) else {}

    def load(self, shared_thresholds: Optional[dict] = None) -> dict:
        with self._lock:
            data = self._read()
        mode = data.get("mode")
        priority = data.get("fallback_priority")
        shared = self._shared_thresholds(shared_thresholds)
        legacy_motion = data.get("motion_enter")
        saved_thresholds = data.get("room_thresholds")
        room_thresholds = {}
        for technology in ("rssi", "csi"):
            base = dict(shared)
            legacy_value = (
                legacy_motion.get(technology)
                if isinstance(legacy_motion, dict) else None)
            if (self._valid_threshold_value(legacy_value) and
                    shared["still_enter"] < float(legacy_value) <
                    shared["active_enter"]):
                base["motion_enter"] = float(legacy_value)

            saved = (
                saved_thresholds.get(technology)
                if isinstance(saved_thresholds, dict) else None)
            candidate = dict(base)
            if isinstance(saved, dict):
                for boundary in (
                        "still_enter", "motion_enter", "active_enter"):
                    value = saved.get(boundary)
                    if self._valid_threshold_value(value):
                        candidate[boundary] = float(value)
            room_thresholds[technology] = (
                candidate if self._valid_threshold_set(candidate) else base)

        calibrations = data.get("calibrations", ())
        clean = []
        if isinstance(calibrations, list):
            for row in calibrations:
                if not isinstance(row, dict):
                    continue
                receiver_id = row.get("receiver_id")
                measurement = row.get("measurement")
                try:
                    raw_bssid = row.get("bssid")
                    bssid = (
                        normalize_bssid(raw_bssid)
                        if raw_bssid is not None else None)
                    baseline = float(row.get("baseline"))
                    noise_floor = float(row.get("noise_floor"))
                except (TypeError, ValueError, OverflowError):
                    continue
                if (not isinstance(receiver_id, str) or not receiver_id or
                        measurement not in ("rssi", "csi") or
                        (bssid is None and measurement != "csi") or
                        not math.isfinite(baseline) or
                        not math.isfinite(noise_floor) or noise_floor < 0):
                    continue
                clean.append({
                    "receiver_id": receiver_id,
                    "bssid": bssid,
                    "measurement": measurement,
                    "baseline": baseline,
                    "noise_floor": noise_floor,
                })
        return {
            "mode": mode if isinstance(mode, str) and mode in self.MODES else None,
            "fallback_priority": (
                priority if isinstance(priority, str) and
                priority in self.PRIORITIES else "CSI_FIRST"),
            "room_thresholds": room_thresholds,
            # Compatibility view for callers that still read the former
            # per-technology motion_enter-only setting.
            "motion_enter": {
                technology: (
                    values["motion_enter"]
                    if values["motion_enter"] != shared["motion_enter"]
                    else None)
                for technology, values in room_thresholds.items()
            },
            "calibrations": clean,
        }

    @staticmethod
    def _shared_thresholds(value: Optional[dict]) -> dict:
        defaults = StateConfig()
        result = {
            "still_enter": defaults.still_enter,
            "motion_enter": defaults.motion_enter,
            "active_enter": defaults.active_enter,
        }
        if isinstance(value, dict):
            candidate = {}
            for boundary in result:
                raw = value.get(boundary)
                if not SensingSettingsStore._valid_threshold_value(raw):
                    return result
                candidate[boundary] = float(raw)
            if SensingSettingsStore._valid_threshold_set(candidate):
                return candidate
        return result

    @staticmethod
    def _valid_threshold_value(value) -> bool:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False
        try:
            value = float(value)
        except (TypeError, ValueError, OverflowError):
            return False
        return math.isfinite(value) and 0.0 <= value <= 1.0

    @staticmethod
    def _valid_threshold_set(value: dict) -> bool:
        return (
            isinstance(value, dict) and
            all(SensingSettingsStore._valid_threshold_value(value.get(name))
                for name in (
                    "still_enter", "motion_enter", "active_enter")) and
            value["still_enter"] < value["motion_enter"] <
            value["active_enter"])

    def _write(self, data: dict) -> None:
        parent = os.path.dirname(self.path) or "."
        os.makedirs(parent, mode=0o700, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(
            prefix=".ravenscope-sensing-", suffix=".tmp", dir=parent)
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump(data, stream, sort_keys=True)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
        except Exception:
            try:
                os.close(descriptor)
            except OSError:
                pass
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise

    def save_mode(self, mode: str, fallback_priority: str) -> None:
        if mode not in self.MODES:
            raise ValueError("mode must be rssi, csi, hybrid, or fallback")
        if fallback_priority not in self.PRIORITIES:
            raise ValueError("fallback priority must be CSI_FIRST or RSSI_FIRST")
        with self._lock:
            data = self._read()
            data["mode"] = mode
            data["fallback_priority"] = fallback_priority
            if not isinstance(data.get("calibrations"), list):
                data["calibrations"] = []
            self._write(data)

    def save_room_thresholds(self, thresholds: dict,
                             shared_thresholds: Optional[dict] = None) -> None:
        if (not isinstance(thresholds, dict) or
                set(thresholds) != {"rssi", "csi"}):
            raise ValueError("room thresholds must contain RSSI and CSI")
        clean = {}
        for technology in ("rssi", "csi"):
            values = thresholds[technology]
            if (not isinstance(values, dict) or set(values) != {
                    "still_enter", "motion_enter", "active_enter"} or
                    not self._valid_threshold_set(values)):
                raise ValueError(
                    f"{technology.upper()} thresholds must satisfy "
                    "0 <= still_enter < motion_enter < active_enter <= 1")
            clean[technology] = {
                name: float(values[name])
                for name in ("still_enter", "motion_enter", "active_enter")
            }
        shared = self._shared_thresholds(shared_thresholds)
        with self._lock:
            data = self._read()
            data["room_thresholds"] = clean
            # Keep the old field coherent for older clients. Null still means
            # “same as the shared StateConfig motion boundary”.
            data["motion_enter"] = {
                technology: (
                    values["motion_enter"]
                    if values["motion_enter"] != shared["motion_enter"]
                    else None)
                for technology, values in clean.items()
            }
            self._write(data)

    def save_calibration(self, receiver_id: str, bssid: Optional[str],
                         measurement: str, baseline: float,
                         noise_floor: float) -> None:
        bssid = normalize_bssid(bssid) if bssid is not None else None
        try:
            baseline = float(baseline)
            noise_floor = float(noise_floor)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("invalid sensing-path calibration") from exc
        if (not isinstance(receiver_id, str) or not receiver_id or
                measurement not in ("rssi", "csi") or
                (bssid is None and measurement != "csi") or
                not math.isfinite(baseline) or
                not math.isfinite(noise_floor) or noise_floor < 0):
            raise ValueError("invalid sensing-path calibration")
        with self._lock:
            data = self._read()
            saved = data.get("calibrations")
            if not isinstance(saved, list):
                saved = []
            calibrations = [
                row for row in saved
                if isinstance(row, dict) and not (
                    row.get("receiver_id") == receiver_id and
                    ((row.get("bssid") is None and bssid is None) or
                     str(row.get("bssid", "")).upper() == bssid) and
                    row.get("measurement") == measurement)
            ]
            calibrations.append({
                "receiver_id": receiver_id,
                "bssid": bssid,
                "measurement": measurement,
                "baseline": baseline,
                "noise_floor": noise_floor,
            })
            data["calibrations"] = calibrations
            data.setdefault("fallback_priority", "CSI_FIRST")
            self._write(data)

    def delete_calibration(self, receiver_id: str, bssid: Optional[str],
                           measurement: Optional[str] = None) -> None:
        normalized = normalize_bssid(bssid) if bssid is not None else None
        with self._lock:
            data = self._read()
            saved = data.get("calibrations")
            if not isinstance(saved, list):
                saved = []
            data["calibrations"] = [
                row for row in saved
                if isinstance(row, dict) and not (
                    row.get("receiver_id") == receiver_id and
                    ((row.get("bssid") is None and normalized is None) or
                     str(row.get("bssid", "")).upper() == normalized) and
                    (measurement is None or row.get("measurement") == measurement))
            ]
            self._write(data)
