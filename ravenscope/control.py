"""Persistence for dashboard arm/disarm control state."""

from __future__ import annotations

import copy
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
from .receiver_metadata import (
    RADIO_CONTEXT_SCHEMA_CURRENT, RADIO_CONTEXT_SCHEMA_LEGACY,
    radio_context_hash,
)


CALIBRATION_EXPORT_FORMAT = "ravenscope-calibrations"
CALIBRATION_EXPORT_VERSION = 1
CALIBRATION_IDENTITY_SCHEMA_VERSION = 2
RECEIVER_MEASUREMENT_SCHEMA_VERSION = 1
CALIBRATION_ALGORITHM_VERSIONS = {
    "rssi": 1,
    "ravenscope": 1,
    "ruview_reference": 1,
}


class _AtomicAdminSettingsStore:
    """Shared safe loading and atomic replacement for admin sidecars."""

    def __init__(self, path: str, prefix: str):
        self.path = os.path.abspath(os.path.expanduser(path))
        self._prefix = prefix
        self._lock = threading.RLock()
        self._loaded_once = False
        self._last_good = None
        self.load_status = "uninitialized"
        self.load_error = None

    @property
    def has_validated_configuration(self) -> bool:
        return self._last_good is not None

    def _load_validated(self, default, validator):
        with self._lock:
            try:
                with open(self.path, "r", encoding="utf-8") as stream:
                    data = json.load(stream)
            except FileNotFoundError:
                if self._last_good is not None:
                    self.load_status = "missing_after_initialization"
                    self.load_error = (
                        f"Settings file disappeared: {self.path}. "
                        "The validated in-memory configuration is being used; "
                        "restore the file before changing these settings.")
                    self._loaded_once = True
                    return copy.deepcopy(self._last_good)
                self.load_status = "missing"
                self.load_error = None
                self._loaded_once = True
                return copy.deepcopy(default)
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                self.load_status = "malformed"
                self.load_error = (
                    f"Malformed settings file {self.path}: {exc}. "
                    "The file was preserved. Correct it or restore a valid "
                    "backup before changing these settings.")
            except OSError as exc:
                self.load_status = "unreadable"
                self.load_error = (
                    f"Settings file {self.path} is unreadable: {exc}. "
                    "The file was preserved. Restore read access before "
                    "changing these settings.")
            else:
                try:
                    normalized = validator(data)
                except (TypeError, ValueError, OverflowError) as exc:
                    self.load_status = "malformed"
                    self.load_error = (
                        f"Invalid settings in {self.path}: {exc}. "
                        "The file was preserved. Correct it or restore a "
                        "valid backup before changing these settings.")
                else:
                    self._last_good = copy.deepcopy(normalized)
                    self.load_status = "valid"
                    self.load_error = None
                    self._loaded_once = True
                    return normalized

            self._loaded_once = True
            return copy.deepcopy(
                self._last_good if self._last_good is not None else default)

    def _write_atomic(self, data, normalized) -> None:
        with self._lock:
            if not self._loaded_once:
                # Inspect the path before the first write so an invalid file is
                # never silently replaced by defaults.
                self._load_validated({}, self._validate_data)
            if self.load_error:
                raise OSError(self.load_error)
            parent = os.path.dirname(self.path) or "."
            os.makedirs(parent, mode=0o700, exist_ok=True)
            descriptor, temporary = tempfile.mkstemp(
                prefix=f".{self._prefix}-", suffix=".tmp", dir=parent)
            try:
                if hasattr(os, "fchmod"):
                    os.fchmod(descriptor, 0o600)
                with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                    json.dump(
                        data, stream, sort_keys=True, allow_nan=False)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, self.path)
                try:
                    os.chmod(self.path, 0o600)
                except OSError:
                    pass
                if hasattr(os, "O_DIRECTORY"):
                    directory_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
                    try:
                        os.fsync(directory_fd)
                    finally:
                        os.close(directory_fd)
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
            self._last_good = copy.deepcopy(normalized)
            self._loaded_once = True
            self.load_status = "valid"
            self.load_error = None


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


class BssidSettingsStore(_AtomicAdminSettingsStore):
    """Persist disabled BSSID paths, scoped to their receiving RSSI sensor."""

    def __init__(self, path: str):
        super().__init__(path, "ravenscope-bssids")

    def load(self) -> set:
        by_receiver = self.load_by_receiver()
        return set().union(*by_receiver.values()) if by_receiver else set()

    def load_by_receiver(self) -> dict:
        return self._load_validated({}, self._validate_data)

    @classmethod
    def _validate_data(cls, data) -> dict:
        if not isinstance(data, dict):
            raise ValueError("the root value must be an object")
        allowed = {"disabled_bssids", "disabled_bssids_by_receiver"}
        if set(data) - allowed:
            raise ValueError("unsupported BSSID settings fields")
        result = {}
        legacy = data.get("disabled_bssids", [])
        if not isinstance(legacy, list):
            raise ValueError("disabled_bssids must be an array")
        if legacy:
            result["*"] = cls._normalize_strict(legacy)
        configured = data.get("disabled_bssids_by_receiver", {})
        if not isinstance(configured, dict):
            raise ValueError("disabled_bssids_by_receiver must be an object")
        for receiver_id, values in configured.items():
            if not isinstance(receiver_id, str) or not receiver_id:
                raise ValueError("receiver IDs must be non-empty strings")
            if not isinstance(values, list):
                raise ValueError(
                    f"disabled BSSIDs for receiver {receiver_id!r} must be an array")
            normalized = cls._normalize_strict(values)
            if normalized:
                result[receiver_id] = (
                    result.get(receiver_id, set()) | normalized)
        return result

    @staticmethod
    def _normalize(values) -> set:
        normalized = set()
        for bssid in values:
            try:
                normalized.add(normalize_bssid(bssid))
            except (TypeError, ValueError):
                continue
        return normalized

    @staticmethod
    def _normalize_strict(values) -> set:
        normalized = set()
        for bssid in values:
            try:
                normalized.add(normalize_bssid(bssid))
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    "disabled BSSIDs must be valid MAC addresses") from exc
        return normalized

    def save(self, disabled_bssids) -> None:
        values = self._normalize_strict(list(disabled_bssids))
        normalized = {"*": values} if values else {}
        self._write_atomic(
            {"disabled_bssids": sorted(values)}, normalized)

    def save_by_receiver(self, disabled_bssids_by_receiver) -> None:
        if not isinstance(disabled_bssids_by_receiver, dict):
            raise ValueError("disabled BSSID paths must be an object")
        normalized = {}
        for receiver_id, bssids in disabled_bssids_by_receiver.items():
            if not isinstance(receiver_id, str) or not receiver_id:
                raise ValueError("receiver IDs must be non-empty strings")
            values = self._normalize_strict(list(bssids))
            if values:
                normalized[receiver_id] = values
        data = {
            "disabled_bssids_by_receiver": {
                receiver_id: sorted(values)
                for receiver_id, values in sorted(normalized.items())
            }
        }
        self._write_atomic(data, normalized)


class ReceiverSettingsStore(_AtomicAdminSettingsStore):
    """Persist receiver IDs that are disabled in the dashboard."""

    def __init__(self, path: str):
        super().__init__(path, "ravenscope-receivers")

    def load(self) -> set:
        return self._load_validated(set(), self._validate_data)

    @staticmethod
    def _validate_data(data) -> set:
        if not isinstance(data, dict):
            raise ValueError("the root value must be an object")
        if set(data) - {"disabled_receivers"}:
            raise ValueError("unsupported receiver settings fields")
        disabled = data.get("disabled_receivers", [])
        if not isinstance(disabled, list) or any(
                not isinstance(receiver_id, str) or not receiver_id
                for receiver_id in disabled):
            raise ValueError(
                "disabled_receivers must contain non-empty receiver IDs")
        return set(disabled)

    def save(self, disabled_receivers) -> None:
        receiver_ids = list(disabled_receivers)
        if any(not isinstance(receiver_id, str) or not receiver_id
               for receiver_id in receiver_ids):
            raise ValueError("disabled receiver IDs must be non-empty strings")
        normalized = set(receiver_ids)
        data = {"disabled_receivers": sorted(normalized)}
        self._write_atomic(data, normalized)


class AccessPointSettingsStore(_AtomicAdminSettingsStore):
    """Persist disabled AP administrative preferences by stable topology ID."""

    VERSION = 1

    def __init__(self, path: str):
        super().__init__(path, "ravenscope-access-points")

    def load(self) -> set:
        return self._load_validated(set(), self._validate_data)

    @classmethod
    def _validate_data(cls, data) -> set:
        if not isinstance(data, dict):
            raise ValueError("the root value must be an object")
        if set(data) != {"version", "disabled_access_points"}:
            raise ValueError(
                "expected version and disabled_access_points fields")
        if (type(data.get("version")) is not int or
                data.get("version") != cls.VERSION):
            raise ValueError("unsupported access-point settings version")
        disabled = data.get("disabled_access_points")
        if (not isinstance(disabled, list) or any(
                not isinstance(ap_id, str) or not ap_id for ap_id in disabled)):
            raise ValueError(
                "disabled_access_points must contain non-empty stable IDs")
        return set(disabled)

    def save(self, disabled_access_points) -> None:
        access_point_ids = list(disabled_access_points)
        if any(not isinstance(ap_id, str) or not ap_id
               for ap_id in access_point_ids):
            raise ValueError(
                "disabled access-point IDs must be non-empty strings")
        normalized = set(access_point_ids)
        data = {
            "version": self.VERSION,
            "disabled_access_points": sorted(normalized),
        }
        self._write_atomic(data, normalized)


class SensingSettingsStore:
    """Persist global mode, receiver measurement choices, and baselines."""

    MODES = {"rssi", "csi", "hybrid", "fallback"}
    RECEIVER_MODES = {"rssi", "csi"}
    PRIORITIES = {"CSI_FIRST", "RSSI_FIRST"}

    def __init__(self, path: str):
        self.path = os.path.abspath(os.path.expanduser(path))
        self._lock = threading.Lock()

    @staticmethod
    def _normalize_receiver_measurements(value):
        """Return only explicit boolean measurement settings."""
        if not isinstance(value, dict):
            return {}, {"_settings": "receiver_measurements_invalid"}
        clean = {}
        errors = {}
        for receiver_id, row in value.items():
            if not isinstance(receiver_id, str) or not receiver_id:
                errors["_settings"] = "receiver_id_invalid"
                continue
            if (not isinstance(row, dict) or
                    set(row) != {"rssi_enabled", "csi_enabled"} or
                    type(row.get("rssi_enabled")) is not bool or
                    type(row.get("csi_enabled")) is not bool):
                errors[receiver_id] = "receiver_measurement_config_invalid"
                continue
            clean[receiver_id] = {
                "rssi_enabled": row["rssi_enabled"],
                "csi_enabled": row["csi_enabled"],
            }
        return clean, errors

    @classmethod
    def _migrate_receiver_measurements_data(
            cls, data: dict, receiver_defaults=None) -> dict:
        """Add explicit per-receiver flags without guessing conflicts.

        ``receiver_defaults`` describes topology-derived support and the
        existing single-technology default. A legacy global RSSI/CSI mode and
        an opposite explicit receiver mode are ambiguous: retain both legacy
        values, leave that receiver unresolved, and report it for explicit
        configuration. All other legacy choices migrate to one enabled
        technology so the migration cannot silently add a detection input.
        """
        version = data.get("receiver_measurement_schema_version")
        if version is not None and (
                isinstance(version, bool) or
                not isinstance(version, int) or
                version != RECEIVER_MEASUREMENT_SCHEMA_VERSION):
            raise ValueError(
                "receiver_measurement_schema_version_unsupported")

        current = data.get("receiver_measurements")
        if current is not None:
            clean, errors = cls._normalize_receiver_measurements(current)
            if errors:
                raise ValueError("receiver_measurements_invalid")
            existing_migration = data.get(
                "receiver_measurement_migration")
            pending = (
                dict(existing_migration.get("pending", {}))
                if isinstance(existing_migration, dict) and
                isinstance(existing_migration.get("pending", {}), dict)
                else {})
            changed = False
            if version is None:
                data["receiver_measurement_schema_version"] = (
                    RECEIVER_MEASUREMENT_SCHEMA_VERSION)
                changed = True
            for receiver_id in clean:
                if receiver_id in pending:
                    pending.pop(receiver_id, None)
                    changed = True
            if receiver_defaults is not None:
                if not isinstance(receiver_defaults, dict):
                    raise ValueError(
                        "receiver_measurement_defaults_invalid")
                legacy_data = dict(data)
                legacy_data.pop("receiver_measurements", None)
                legacy = cls._migrate_receiver_measurements_data(
                    legacy_data, receiver_defaults)
                legacy_configured = legacy["receiver_measurements"]
                legacy_pending = legacy[
                    "receiver_measurement_migration"]["pending"]
                for receiver_id in receiver_defaults:
                    if receiver_id in clean or receiver_id in pending:
                        continue
                    if receiver_id in legacy_configured:
                        clean[receiver_id] = legacy_configured[receiver_id]
                        changed = True
                    elif receiver_id in legacy_pending:
                        pending[receiver_id] = legacy_pending[receiver_id]
                        changed = True
                data["receiver_measurements"] = clean
                data["receiver_measurement_migration"] = {
                    "pending": pending}
            elif not isinstance(existing_migration, dict):
                data["receiver_measurement_migration"] = {"pending": pending}
                changed = True
            elif existing_migration.get("pending", {}) != pending:
                data["receiver_measurement_migration"] = {"pending": pending}
                changed = True
            return {
                "migrated": changed,
                "receiver_measurements": clean,
                "receiver_measurement_migration": {"pending": pending},
                "errors": {},
            }

        if receiver_defaults is None:
            return {
                "migrated": False,
                "receiver_measurements": {},
                "receiver_measurement_migration": {"pending": {}},
                "errors": {},
            }
        defaults = receiver_defaults
        if not isinstance(defaults, dict):
            raise ValueError("receiver_measurement_defaults_invalid")
        receiver_modes = data.get("receiver_modes", {})
        if not isinstance(receiver_modes, dict):
            receiver_modes = {}
        global_mode = data.get("mode")
        configured = {}
        pending = {}
        for receiver_id, definition in defaults.items():
            if not isinstance(receiver_id, str) or not receiver_id:
                continue
            if not isinstance(definition, dict):
                pending[receiver_id] = "receiver_capability_invalid"
                continue
            supported = definition.get("supported", {})
            if not isinstance(supported, dict):
                pending[receiver_id] = "receiver_capability_invalid"
                continue
            rssi_supported = supported.get("rssi") is True
            csi_supported = supported.get("csi") is True
            receiver_mode = receiver_modes.get(receiver_id)
            if receiver_mode not in cls.RECEIVER_MODES:
                receiver_mode = None

            only_supported = (
                "rssi" if rssi_supported and not csi_supported else
                "csi" if csi_supported and not rssi_supported else None)
            if (definition.get("type") == "esp32_csi" and
                    receiver_mode in cls.RECEIVER_MODES and
                    global_mode in cls.RECEIVER_MODES and
                    receiver_mode != global_mode):
                pending[receiver_id] = (
                    "conflicting_global_and_receiver_mode")
                continue

            selected = receiver_mode
            if selected is None and only_supported is not None:
                selected = only_supported
            if (selected is None and
                    global_mode in cls.RECEIVER_MODES and
                    supported.get(global_mode) is True):
                selected = global_mode
            if selected is None:
                selected = definition.get("default_measurement")
            if selected not in cls.RECEIVER_MODES:
                pending[receiver_id] = "legacy_measurement_preference_unavailable"
                continue
            configured[receiver_id] = {
                "rssi_enabled": selected == "rssi" and rssi_supported,
                "csi_enabled": selected == "csi" and csi_supported,
            }
            if not any(configured[receiver_id].values()):
                pending[receiver_id] = "legacy_measurement_unsupported"
                configured.pop(receiver_id, None)

        data["receiver_measurements"] = configured
        data["receiver_measurement_schema_version"] = (
            RECEIVER_MEASUREMENT_SCHEMA_VERSION)
        data["receiver_measurement_migration"] = {"pending": pending}
        return {
            "migrated": True,
            "receiver_measurements": configured,
            "receiver_measurement_migration": {
                "pending": copy.deepcopy(pending),
            },
            "errors": {},
        }

    def _read_with_error(self) -> Tuple[dict, Optional[str]]:
        try:
            with open(self.path, "r", encoding="utf-8") as stream:
                data = json.load(stream)
        except FileNotFoundError:
            return {}, None
        except (OSError, UnicodeDecodeError):
            return {}, "settings_file_unreadable"
        except (json.JSONDecodeError, ValueError, TypeError):
            return {}, "settings_file_corrupt"
        if not isinstance(data, dict):
            return {}, "settings_file_invalid"
        return data, None

    def _read(self) -> dict:
        data, error = self._read_with_error()
        if error:
            raise ValueError(
                f"refusing to overwrite sensing settings: {error}")
        return data

    @staticmethod
    def _finite_number(value, *, minimum=None, maximum=None) -> bool:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            return False
        return (
            math.isfinite(number) and
            (minimum is None or number >= minimum) and
            (maximum is None or number <= maximum))

    @classmethod
    def _normalize_calibration_record(
            cls, row, *, allow_legacy: bool = False):
        """Validate a single portable calibration record without coercion."""
        if not isinstance(row, dict):
            return None, "record_not_object"
        receiver_id = row.get("receiver_id")
        measurement = row.get("measurement")
        if not isinstance(receiver_id, str) or not receiver_id:
            return None, "receiver_id_invalid"
        if measurement not in ("rssi", "csi"):
            return None, "measurement_invalid"
        algorithm = row.get("algorithm")
        algorithm_version = row.get("algorithm_version")
        if allow_legacy and algorithm is None and algorithm_version is None:
            # The original store schema had only a scalar per-path baseline.
            # Its measurement identifies the old, stable processor contract.
            algorithm = "rssi" if measurement == "rssi" else "ravenscope"
            algorithm_version = CALIBRATION_ALGORITHM_VERSIONS[algorithm]
        if (algorithm not in CALIBRATION_ALGORITHM_VERSIONS or
                measurement == "rssi" and algorithm != "rssi" or
                measurement == "csi" and algorithm == "rssi"):
            return None, "algorithm_invalid"
        if (isinstance(algorithm_version, bool) or
                not isinstance(algorithm_version, int) or
                algorithm_version < 1):
            return None, "algorithm_version_invalid"
        try:
            raw_bssid = row.get("bssid")
            bssid = (
                normalize_bssid(raw_bssid)
                if raw_bssid is not None else None)
        except (TypeError, ValueError):
            return None, "bssid_invalid"
        context_id = row.get("context_id")
        if (context_id is not None and
                (not isinstance(context_id, str) or
                 not context_id or len(context_id) > 128)):
            return None, "radio_context_invalid"
        context_schema = row.get("radio_context_schema_version")
        if context_schema is not None and (
                isinstance(context_schema, bool) or
                not isinstance(context_schema, int) or
                context_schema < 1):
            return None, "radio_context_schema_version_unsupported"
        if context_schema is not None and measurement != "csi":
            return None, "radio_context_schema_measurement_invalid"
        result = copy.deepcopy(row)
        result.update({
            "receiver_id": receiver_id,
            "bssid": bssid,
            "measurement": measurement,
            "algorithm": algorithm,
            "algorithm_version": algorithm_version,
            "context_id": context_id,
        })
        if context_schema is not None:
            result["radio_context_schema_version"] = context_schema

        if algorithm == "ruview_reference":
            if not isinstance(context_id, str):
                return None, "radio_context_missing"
            state = row.get("processor_state")
            if not isinstance(state, dict):
                return None, "processor_state_missing"
            mode = state.get("mode")
            if mode not in ("adaptive", "fixed"):
                return None, "calibration_mode_invalid"
            config = state.get("configuration")
            if not isinstance(config, dict):
                return None, "algorithm_configuration_missing"
            top_k = config.get("top_k")
            max_subcarriers = config.get("max_subcarriers")
            fixed_threshold = config.get("fixed_presence_threshold")
            calibration_frames = config.get("calibration_frames")
            sigma_multiplier = config.get("sigma_multiplier")
            if (isinstance(top_k, bool) or not isinstance(top_k, int) or
                    not 1 <= top_k <= 32 or
                    max_subcarriers not in (128, 256) or
                    isinstance(max_subcarriers, bool) or
                    not cls._finite_number(
                        fixed_threshold, minimum=0, maximum=65.535) or
                    calibration_frames != 1200 or
                    not cls._finite_number(
                        sigma_multiplier, minimum=0.000001, maximum=100)):
                return None, "algorithm_configuration_invalid"
            threshold = state.get("presence_threshold")
            count = state.get("calibration_count")
            if not cls._finite_number(threshold, minimum=0, maximum=65.535):
                return None, "presence_threshold_invalid"
            if mode == "adaptive":
                mean = state.get("mean")
                sigma = state.get("sigma")
                if (state.get("baseline_calibrated") is not True or
                        isinstance(count, bool) or not isinstance(count, int) or
                        count < calibration_frames or
                        not cls._finite_number(mean, minimum=0) or
                        not cls._finite_number(sigma, minimum=0.001)):
                    return None, "adaptive_baseline_invalid"
                expected = max(0.01, float(mean) +
                               float(sigma_multiplier) * float(sigma))
                if not math.isclose(
                        float(threshold), expected, rel_tol=2e-6,
                        abs_tol=2e-6):
                    return None, "presence_threshold_inconsistent"
            elif (fixed_threshold <= 0 or
                  not math.isclose(
                      float(threshold), float(fixed_threshold),
                      rel_tol=0, abs_tol=1e-9)):
                return None, "fixed_threshold_inconsistent"

            calibration_context = row.get("calibration_context")
            if not isinstance(calibration_context, dict):
                return None, "calibration_context_missing"
            layout = calibration_context.get("frame_layout")
            if not isinstance(layout, dict):
                return None, "frame_layout_missing"
            integer_ranges = {
                "antennas": (1, 4),
                "subcarriers": (1, 512),
                "frequency_mhz": (1, 10000),
                "ppdu_type": (0, 255),
            }
            for name, (minimum, maximum) in integer_ranges.items():
                value = layout.get(name)
                if (isinstance(value, bool) or not isinstance(value, int) or
                        not minimum <= value <= maximum):
                    return None, f"frame_layout_{name}_invalid"
            channel = calibration_context.get("radio_channel")
            if (isinstance(channel, bool) or not isinstance(channel, int) or
                    not 1 <= channel <= 196):
                return None, "radio_channel_invalid"
            stable_receiver_id = calibration_context.get(
                "stable_receiver_id")
            if (stable_receiver_id is not None and
                    (not isinstance(stable_receiver_id, str) or
                     not stable_receiver_id)):
                return None, "stable_receiver_identity_invalid"
            if (stable_receiver_id is not None and
                    stable_receiver_id != receiver_id):
                return None, "stable_receiver_identity_mismatch"
            runtime_node_id = calibration_context.get("runtime_node_id")
            if runtime_node_id is None:
                runtime_node_id = calibration_context.get("node_id")
            if (runtime_node_id is not None and
                    (isinstance(runtime_node_id, bool) or
                     not isinstance(runtime_node_id, int) or
                     not 0 <= runtime_node_id <= 255)):
                return None, "legacy_node_identity_invalid"
            effective_filter_mac = calibration_context.get(
                "effective_filter_mac")
            if effective_filter_mac is not None:
                try:
                    effective_filter_mac = normalize_bssid(
                        effective_filter_mac)
                except (TypeError, ValueError):
                    return None, "effective_source_mac_invalid"
                if bssid is not None and effective_filter_mac != bssid:
                    return None, "effective_source_mac_mismatch"
            normalized_configuration = copy.deepcopy(config)
            normalized_configuration.update({
                "top_k": top_k,
                "max_subcarriers": max_subcarriers,
                "fixed_presence_threshold": float(fixed_threshold),
                "calibration_frames": calibration_frames,
                "sigma_multiplier": float(sigma_multiplier),
            })
            normalized_state = copy.deepcopy(state)
            normalized_state.update({
                "mode": mode,
                "baseline_calibrated": state.get(
                    "baseline_calibrated") is True,
                "calibration_count": count,
                "mean": state.get("mean"),
                "sigma": state.get("sigma"),
                "presence_threshold": float(threshold),
                "configuration": normalized_configuration,
            })
            result["processor_state"] = normalized_state
            normalized_context = copy.deepcopy(calibration_context)
            normalized_context["frame_layout"] = copy.deepcopy(layout)
            normalized_context["radio_channel"] = channel
            result["calibration_context"] = normalized_context
            if stable_receiver_id is not None:
                result["calibration_context"][
                    "stable_receiver_id"] = stable_receiver_id
            if runtime_node_id is not None:
                result["calibration_context"][
                    "runtime_node_id"] = runtime_node_id
            if effective_filter_mac is not None:
                result["calibration_context"][
                    "effective_filter_mac"] = effective_filter_mac
            return result, None

        baseline = row.get("baseline")
        noise_floor = row.get("noise_floor")
        if (not cls._finite_number(baseline) or
                not cls._finite_number(noise_floor, minimum=0)):
            return None, "scalar_baseline_invalid"
        result["baseline"] = float(baseline)
        result["noise_floor"] = float(noise_floor)
        if algorithm == "ravenscope":
            calibration_context = row.get("calibration_context")
            if calibration_context is not None:
                if not isinstance(calibration_context, dict):
                    return None, "calibration_context_invalid"
                layout = calibration_context.get("frame_layout")
                if layout is not None and not isinstance(layout, dict):
                    return None, "frame_layout_invalid"
                result["calibration_context"] = calibration_context
        return result, None

    @classmethod
    def _calibration_key(cls, row) -> tuple:
        context = row.get("calibration_context")
        context = context if isinstance(context, dict) else {}
        frame_layout = (
            context.get("frame_layout")
            if row.get("measurement") == "csi" else None)
        processor_state = row.get("processor_state")
        processor_state = (
            processor_state if isinstance(processor_state, dict) else {})
        algorithm_configuration = (
            processor_state.get("configuration")
            if row.get("algorithm") == "ruview_reference" else None)
        return (
            row["receiver_id"],
            row.get("bssid"),
            row["measurement"],
            row.get("radio_context_schema_version"),
            row.get("context_id"),
            row["algorithm"],
            row["algorithm_version"],
            cls._freeze_identity_value(frame_layout),
            cls._freeze_identity_value(algorithm_configuration),
        )

    @staticmethod
    def _freeze_identity_value(value):
        if isinstance(value, dict):
            return tuple(
                (key, SensingSettingsStore._freeze_identity_value(item))
                for key, item in sorted(value.items()))
        if isinstance(value, (list, tuple)):
            return tuple(
                SensingSettingsStore._freeze_identity_value(item)
                for item in value)
        return value

    @classmethod
    def _calibration_sort_key(cls, row) -> tuple:
        key = cls._calibration_key(row)
        return (
            key[0], key[1] or "", key[2], key[3] or 0,
            key[4] or "", key[5], key[6],
            repr(key[7]), repr(key[8]))

    @classmethod
    def _migrate_calibration_storage_data(cls, data: dict) -> dict:
        version = data.get("calibration_identity_schema_version", 1)
        if (isinstance(version, bool) or not isinstance(version, int) or
                version not in (1, CALIBRATION_IDENTITY_SCHEMA_VERSION)):
            raise ValueError("calibration_identity_schema_version_unsupported")
        records = data.get("calibrations", [])
        if not isinstance(records, list):
            raise ValueError("calibration_list_invalid")
        identities = {}
        for index, record in enumerate(records):
            normalized, error = cls._normalize_calibration_record(
                record, allow_legacy=True)
            if error:
                raise ValueError(
                    f"calibration_migration_invalid_record_{index}:{error}")
            identity = cls._calibration_key(normalized)
            if identity in identities:
                raise ValueError(
                    "calibration_identity_ambiguous:"
                    f"indices_{identities[identity]}_{index}")
            identities[identity] = index
        if version == CALIBRATION_IDENTITY_SCHEMA_VERSION:
            return {"migrated": False, "records": len(records)}
        data["calibration_identity_schema_version"] = (
            CALIBRATION_IDENTITY_SCHEMA_VERSION)
        return {"migrated": True, "records": len(records)}

    def migrate_calibration_storage(self) -> dict:
        """Atomically mark old calibration arrays with composite identity v2.

        Calibration rows are validated but not rewritten: their statistics and
        context evidence stay byte-for-value intact. Any invalid or ambiguous
        identity aborts before the atomic file replacement.
        """
        with self._lock:
            data, error = self._read_with_error()
            if error:
                raise ValueError(
                    f"refusing to migrate sensing settings: {error}")
            result = self._migrate_calibration_storage_data(data)
            if result["migrated"]:
                self._write(data)
            return result

    @classmethod
    def migrate_legacy_ruview_context(
            cls, record: dict, *, receiver_id: str, runtime_node_id: int,
            effective_filter_mac: str, channel: int,
            frame_layout: Optional[dict] = None):
        """Validate and migrate one legacy CSI context without changing stats.

        ``frame_layout`` may be omitted while the CSI backend is waiting for
        its first live frame. The caller must invoke this again with the live
        layout before persisting the returned current-schema record.
        """
        normalized, error = cls._normalize_calibration_record(record)
        if error:
            return None, error
        if (normalized["measurement"] != "csi" or
                normalized["algorithm"] != "ruview_reference"):
            return None, "calibration_algorithm_incompatible"
        if (normalized["algorithm_version"] !=
                CALIBRATION_ALGORITHM_VERSIONS["ruview_reference"]):
            return None, "algorithm_version_unsupported"
        if normalized["receiver_id"] != receiver_id:
            return None, "stable_receiver_identity_mismatch"
        try:
            effective_filter_mac = normalize_bssid(effective_filter_mac)
        except (TypeError, ValueError):
            return None, "effective_source_mac_invalid"
        if (isinstance(channel, bool) or not isinstance(channel, int) or
                not 1 <= channel <= 196):
            return None, "radio_channel_invalid"
        if (isinstance(runtime_node_id, bool) or
                not isinstance(runtime_node_id, int) or
                not 0 <= runtime_node_id <= 255):
            return None, "legacy_node_identity_invalid"

        context = normalized["calibration_context"]
        stored_receiver_id = context.get("stable_receiver_id")
        if (stored_receiver_id is not None and
                stored_receiver_id != receiver_id):
            return None, "stable_receiver_identity_mismatch"
        stored_mac = context.get("effective_filter_mac")
        if stored_mac is None:
            stored_mac = normalized.get("bssid")
        if (stored_mac is None or stored_mac != effective_filter_mac or
                normalized.get("bssid") != effective_filter_mac):
            return None, "radio_source_mismatch"
        stored_channel = context.get("radio_channel")
        if stored_channel != channel:
            return None, "radio_channel_mismatch"

        state = normalized["processor_state"]
        config = state["configuration"]
        if (state.get("mode") != "adaptive" or
                state.get("baseline_calibrated") is not True or
                isinstance(state.get("calibration_count"), bool) or
                not isinstance(state.get("calibration_count"), int) or
                state["calibration_count"] < config["calibration_frames"]):
            return None, "calibration_incomplete"

        expected_current = radio_context_hash(
            effective_filter_mac, channel,
            schema_version=RADIO_CONTEXT_SCHEMA_CURRENT)
        schema = normalized.get("radio_context_schema_version")
        if schema == RADIO_CONTEXT_SCHEMA_CURRENT:
            if normalized.get("context_id") != expected_current:
                return None, "radio_context_mismatch"
            if frame_layout is not None and (
                    context.get("frame_layout") != frame_layout):
                return None, "calibration_frame_layout_mismatch"
            return normalized, None
        if schema not in (None, RADIO_CONTEXT_SCHEMA_LEGACY):
            return None, "radio_context_schema_version_unsupported"

        # An unversioned row can be recognized as current only by exact
        # reproduction of the current digest. It is not accepted as a
        # mismatched legacy hash.
        if (schema is None and
                normalized.get("context_id") == expected_current):
            current = copy.deepcopy(normalized)
            current["radio_context_schema_version"] = (
                RADIO_CONTEXT_SCHEMA_CURRENT)
            current_context = current["calibration_context"]
            current_context["stable_receiver_id"] = receiver_id
            current_context["runtime_node_id"] = runtime_node_id
            current_context["effective_filter_mac"] = effective_filter_mac
            if frame_layout is not None and (
                    current_context.get("frame_layout") != frame_layout):
                return None, "calibration_frame_layout_mismatch"
            return current, None

        legacy_node_id = context.get("runtime_node_id")
        if legacy_node_id is None:
            legacy_node_id = context.get("node_id")
        if (isinstance(legacy_node_id, bool) or
                not isinstance(legacy_node_id, int) or
                not 0 <= legacy_node_id <= 255):
            return None, "legacy_node_identity_missing"
        if legacy_node_id != runtime_node_id:
            return None, "legacy_node_identity_mismatch"
        expected_legacy = radio_context_hash(
            effective_filter_mac, channel,
            schema_version=RADIO_CONTEXT_SCHEMA_LEGACY,
            node_id=legacy_node_id)
        if normalized.get("context_id") != expected_legacy:
            return None, "legacy_radio_context_hash_mismatch"
        if frame_layout is not None and (
                context.get("frame_layout") != frame_layout):
            return None, "calibration_frame_layout_mismatch"

        migrated = copy.deepcopy(normalized)
        migrated["context_id"] = expected_current
        migrated["radio_context_schema_version"] = (
            RADIO_CONTEXT_SCHEMA_CURRENT)
        migrated_context = migrated["calibration_context"]
        migrated_context["stable_receiver_id"] = receiver_id
        migrated_context["runtime_node_id"] = runtime_node_id
        migrated_context["effective_filter_mac"] = effective_filter_mac
        return migrated, None

    def load(self, shared_thresholds: Optional[dict] = None,
             receiver_defaults=None) -> dict:
        with self._lock:
            data, settings_error = self._read_with_error()
            migration_error = None
            changed = False
            if (not settings_error and "calibrations" in data):
                try:
                    migration = self._migrate_calibration_storage_data(data)
                    changed = changed or migration["migrated"]
                except (OSError, TypeError, ValueError) as exc:
                    migration_error = str(exc)
            measurement_migration = {
                "migrated": False,
                "receiver_measurements": {},
                "receiver_measurement_migration": {"pending": {}},
                "errors": {},
            }
            measurement_migration_error = None
            if not settings_error and not migration_error:
                try:
                    measurement_migration = (
                        self._migrate_receiver_measurements_data(
                            data, receiver_defaults))
                    changed = changed or measurement_migration["migrated"]
                except (OSError, TypeError, ValueError) as exc:
                    measurement_migration_error = str(exc)
            if changed and not settings_error and not migration_error:
                try:
                    self._write(data)
                except (OSError, TypeError, ValueError) as exc:
                    measurement_migration_error = (
                        "receiver_measurement_migration_write_failed")
                    if not migration_error:
                        migration_error = str(exc)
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
        calibration_errors = []
        if settings_error:
            calibration_errors.append({
                "receiver_id": None, "bssid": None, "measurement": None,
                "reason": settings_error,
            })
        if migration_error:
            calibration_errors.append({
                "receiver_id": None, "bssid": None, "measurement": None,
                "reason": (
                    migration_error
                    if migration_error.startswith(
                        "calibration_identity_ambiguous")
                    else "calibration_identity_migration_failed"),
            })
        if not settings_error and not isinstance(calibrations, list):
            if "calibrations" in data:
                calibration_errors.append({
                    "receiver_id": None, "bssid": None, "measurement": None,
                    "reason": "calibration_list_invalid",
                })
        elif (not settings_error and isinstance(calibrations, list) and
              migration_error !=
              "calibration_identity_schema_version_unsupported"):
            clean_by_identity = {}
            conflicting_identities = set()
            for index, row in enumerate(calibrations):
                normalized, error = self._normalize_calibration_record(
                    row, allow_legacy=True)
                if error:
                    calibration_errors.append({
                        "index": index,
                        "receiver_id": (
                            row.get("receiver_id")
                            if isinstance(row, dict) else None),
                        "bssid": (
                            row.get("bssid")
                            if isinstance(row, dict) else None),
                        "measurement": (
                            row.get("measurement")
                            if isinstance(row, dict) else None),
                        "reason": error,
                    })
                    continue
                identity = self._calibration_key(normalized)
                if identity in clean_by_identity:
                    conflicting_identities.add(identity)
                    calibration_errors.append({
                        "index": index,
                        "receiver_id": normalized["receiver_id"],
                        "bssid": normalized.get("bssid"),
                        "measurement": normalized["measurement"],
                        "reason": "calibration_identity_ambiguous",
                    })
                    continue
                clean_by_identity[identity] = normalized
            clean = [
                row for identity, row in clean_by_identity.items()
                if identity not in conflicting_identities
            ]
            clean.sort(key=self._calibration_sort_key)
        receiver_modes = data.get("receiver_modes", {})
        clean_receiver_modes = {}
        if isinstance(receiver_modes, dict):
            for receiver_id, receiver_mode in receiver_modes.items():
                if (isinstance(receiver_id, str) and receiver_id and
                        isinstance(receiver_mode, str) and
                        receiver_mode in self.RECEIVER_MODES):
                    clean_receiver_modes[receiver_id] = receiver_mode
        receiver_bindings = data.get("receiver_bindings", {})
        clean_receiver_bindings = {}
        if isinstance(receiver_bindings, dict):
            for receiver_id, binding in receiver_bindings.items():
                if not isinstance(receiver_id, str) or not receiver_id:
                    continue
                if not isinstance(binding, dict):
                    continue
                node_id = binding.get("node_id")
                endpoint_key = binding.get("endpoint_key")
                if (isinstance(node_id, int) and not isinstance(node_id, bool)
                        and 0 <= node_id <= 255 and
                        isinstance(endpoint_key, str) and
                        len(endpoint_key) == 64 and
                        all(char in "0123456789abcdef" for char in endpoint_key)):
                    clean_receiver_bindings[receiver_id] = {
                        "node_id": node_id,
                        "endpoint_key": endpoint_key,
                        "quarantined": binding.get("quarantined") is True,
                    }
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
            "calibration_errors": calibration_errors,
            "calibration_identity_schema_version": data.get(
                "calibration_identity_schema_version", 1),
            "receiver_modes": clean_receiver_modes,
            "receiver_measurements": (
                measurement_migration.get("receiver_measurements", {})),
            "receiver_measurement_migration": (
                measurement_migration.get(
                    "receiver_measurement_migration", {"pending": {}})),
            "receiver_measurement_migration_error": (
                measurement_migration_error or settings_error),
            "receiver_bindings": clean_receiver_bindings,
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
                json.dump(data, stream, sort_keys=True, allow_nan=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
            if hasattr(os, "O_DIRECTORY"):
                directory_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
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

    def save_receiver_mode(self, receiver_id: str, mode: str) -> None:
        if (not isinstance(receiver_id, str) or not receiver_id or
                not isinstance(mode, str) or
                mode not in self.RECEIVER_MODES):
            raise ValueError("receiver mode must be rssi or csi")
        with self._lock:
            data = self._read()
            receiver_modes = data.get("receiver_modes")
            if not isinstance(receiver_modes, dict):
                receiver_modes = {}
            receiver_modes[receiver_id] = mode
            data["receiver_modes"] = receiver_modes
            self._write(data)

    def save_receiver_measurements(
            self, receiver_id: str, rssi_enabled: bool,
            csi_enabled: bool) -> None:
        """Atomically save independent processing enablement for one receiver."""
        if (not isinstance(receiver_id, str) or not receiver_id or
                type(rssi_enabled) is not bool or
                type(csi_enabled) is not bool):
            raise ValueError(
                "receiver measurement settings require a receiver ID and "
                "boolean rssi_enabled/csi_enabled")
        with self._lock:
            data = self._read()
            version = data.get("receiver_measurement_schema_version")
            if version not in (None, RECEIVER_MEASUREMENT_SCHEMA_VERSION):
                raise ValueError(
                    "receiver_measurement_schema_version_unsupported")
            current, errors = self._normalize_receiver_measurements(
                data.get("receiver_measurements", {}))
            if errors:
                raise ValueError("receiver_measurements_invalid")
            current[receiver_id] = {
                "rssi_enabled": rssi_enabled,
                "csi_enabled": csi_enabled,
            }
            data["receiver_measurements"] = current
            data["receiver_measurement_schema_version"] = (
                RECEIVER_MEASUREMENT_SCHEMA_VERSION)
            migration = data.get("receiver_measurement_migration")
            if not isinstance(migration, dict):
                migration = {}
            pending = migration.get("pending")
            if not isinstance(pending, dict):
                pending = {}
            else:
                pending = dict(pending)
            pending.pop(receiver_id, None)
            data["receiver_measurement_migration"] = {"pending": pending}
            self._write(data)

    def save_receiver_binding(self, receiver_id: str, node_id: int,
                              endpoint_key: str,
                              quarantined: bool = False) -> None:
        """Persist a runtime ADR-018 binding under stable receiver identity."""
        if (not isinstance(receiver_id, str) or not receiver_id or
                isinstance(node_id, bool) or not isinstance(node_id, int) or
                not 0 <= node_id <= 255 or
                not isinstance(endpoint_key, str) or
                len(endpoint_key) != 64 or
                any(char not in "0123456789abcdef" for char in endpoint_key) or
                type(quarantined) is not bool):
            raise ValueError("invalid receiver identity binding")
        with self._lock:
            data = self._read()
            bindings = data.get("receiver_bindings")
            if not isinstance(bindings, dict):
                bindings = {}
            bindings[receiver_id] = {
                "node_id": node_id,
                "endpoint_key": endpoint_key,
                "quarantined": quarantined,
            }
            data["receiver_bindings"] = bindings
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
                         noise_floor: float,
                         context_id: Optional[str] = None,
                         algorithm: Optional[str] = None,
                         algorithm_version: Optional[int] = None,
                         calibration_context: Optional[dict] = None,
                         radio_context_schema_version: Optional[int] = None) -> None:
        bssid = normalize_bssid(bssid) if bssid is not None else None
        try:
            baseline = float(baseline)
            noise_floor = float(noise_floor)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("invalid sensing-path calibration") from exc
        if algorithm is None:
            algorithm = "rssi" if measurement == "rssi" else "ravenscope"
        if algorithm_version is None:
            algorithm_version = CALIBRATION_ALGORITHM_VERSIONS.get(algorithm)
        record = {
            "receiver_id": receiver_id,
            "bssid": bssid,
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
        self.save_calibration_record(record)

    def save_calibration_record(self, record: dict) -> None:
        normalized, error = self._normalize_calibration_record(record)
        if error:
            raise ValueError(f"invalid sensing-path calibration: {error}")
        with self._lock:
            data = self._read()
            self._migrate_calibration_storage_data(data)
            saved = data.get("calibrations")
            if not isinstance(saved, list):
                saved = []
            retained = []
            target_identity = self._calibration_key(normalized)
            for row in saved:
                existing, existing_error = self._normalize_calibration_record(
                    row, allow_legacy=True)
                if existing_error:
                    raise ValueError(
                        "refusing to overwrite invalid calibration record: "
                        f"{existing_error}")
                if self._calibration_key(existing) != target_identity:
                    retained.append(copy.deepcopy(row))
            retained.append(normalized)
            data["calibrations"] = retained
            data["calibration_identity_schema_version"] = (
                CALIBRATION_IDENTITY_SCHEMA_VERSION)
            data.setdefault("fallback_priority", "CSI_FIRST")
            self._write(data)

    def migrate_calibration_record(
            self, source_record: dict, migrated_record: dict) -> None:
        """Atomically replace a calibration proven compatible by migration."""
        source, source_error = self._normalize_calibration_record(
            source_record, allow_legacy=True)
        if source_error:
            raise ValueError(
                f"invalid source calibration for migration: {source_error}")
        migrated, migrated_error = self._normalize_calibration_record(
            migrated_record)
        if migrated_error:
            raise ValueError(
                f"invalid migrated calibration: {migrated_error}")
        source_identity = self._calibration_key(source)
        target_identity = self._calibration_key(migrated)
        with self._lock:
            data = self._read()
            self._migrate_calibration_storage_data(data)
            saved = data.get("calibrations")
            if not isinstance(saved, list):
                raise ValueError("existing calibration list is invalid")
            retained = []
            target_found = None
            source_found = False
            for row in saved:
                existing, error = self._normalize_calibration_record(
                    row, allow_legacy=True)
                if error:
                    raise ValueError(
                        "refusing to migrate invalid calibration record: "
                        f"{error}")
                identity = self._calibration_key(existing)
                if identity == source_identity:
                    if existing != source:
                        raise ValueError(
                            "source calibration changed during migration")
                    source_found = True
                    continue
                if identity == target_identity:
                    if target_found is not None:
                        raise ValueError(
                            "calibration_identity_ambiguous_at_migration_target")
                    target_found = existing
                    if existing != migrated:
                        raise ValueError(
                            "calibration_identity_conflict_at_migration_target")
                    continue
                retained.append(copy.deepcopy(row))
            if not source_found:
                if target_found == migrated:
                    return
                raise ValueError("source calibration disappeared during migration")
            retained.append(
                copy.deepcopy(target_found) if target_found is not None
                else migrated)
            data["calibrations"] = retained
            data["calibration_identity_schema_version"] = (
                CALIBRATION_IDENTITY_SCHEMA_VERSION)
            data.setdefault("fallback_priority", "CSI_FIRST")
            self._write(data)

    def export_calibrations(self) -> dict:
        loaded = self.load()
        errors = loaded.get("calibration_errors", ())
        if errors:
            reasons = ", ".join(sorted({
                row.get("reason", "invalid_calibration")
                for row in errors}))
            raise ValueError(f"cannot export invalid calibration data: {reasons}")
        payload = {
            "format": CALIBRATION_EXPORT_FORMAT,
            "version": CALIBRATION_EXPORT_VERSION,
            "calibration_identity_schema_version": (
                CALIBRATION_IDENTITY_SCHEMA_VERSION),
            "calibrations": loaded.get("calibrations", ()),
        }
        return self.validate_calibration_export(payload)

    def export_calibrations_to(self, path: str) -> None:
        if not isinstance(path, str) or not path:
            raise ValueError("calibration export path is required")
        SensingSettingsStore(path)._write(self.export_calibrations())

    @classmethod
    def validate_calibration_export(cls, payload: dict) -> dict:
        if (not isinstance(payload, dict) or
                payload.get("format") != CALIBRATION_EXPORT_FORMAT or
                payload.get("version") != CALIBRATION_EXPORT_VERSION or
                not isinstance(payload.get("calibrations"), list)):
            raise ValueError("unsupported calibration export format")
        identity_version = payload.get(
            "calibration_identity_schema_version", 1)
        if (isinstance(identity_version, bool) or
                not isinstance(identity_version, int) or
                identity_version not in (1, CALIBRATION_IDENTITY_SCHEMA_VERSION)):
            raise ValueError("unsupported calibration identity schema")
        imported = []
        seen = set()
        for index, row in enumerate(payload["calibrations"]):
            normalized, error = cls._normalize_calibration_record(row)
            if error:
                raise ValueError(
                    f"invalid calibration record {index}: {error}")
            key = cls._calibration_key(normalized)
            if key in seen:
                raise ValueError(
                    f"duplicate calibration record {index}: {key[0]}")
            seen.add(key)
            imported.append(normalized)
        imported.sort(key=cls._calibration_sort_key)
        return {
            "format": CALIBRATION_EXPORT_FORMAT,
            "version": CALIBRATION_EXPORT_VERSION,
            "calibration_identity_schema_version": (
                CALIBRATION_IDENTITY_SCHEMA_VERSION),
            "calibrations": imported,
        }

    def import_calibrations(self, payload: dict) -> int:
        validated = self.validate_calibration_export(payload)
        imported = validated["calibrations"]
        seen = {self._calibration_key(row) for row in imported}

        with self._lock:
            data = self._read()
            self._migrate_calibration_storage_data(data)
            existing_rows = data.get("calibrations", [])
            if not isinstance(existing_rows, list):
                raise ValueError("existing calibration list is invalid")
            retained = []
            for row in existing_rows:
                normalized, error = self._normalize_calibration_record(
                    row, allow_legacy=True)
                if error:
                    raise ValueError(
                        "refusing to overwrite invalid calibration record: "
                        f"{error}")
                if self._calibration_key(normalized) not in seen:
                    retained.append(copy.deepcopy(row))
            retained.extend(imported)
            data["calibrations"] = retained
            data["calibration_identity_schema_version"] = (
                CALIBRATION_IDENTITY_SCHEMA_VERSION)
            data.setdefault("fallback_priority", "CSI_FIRST")
            self._write(data)
        return len(imported)

    def import_calibrations_from(self, path: str) -> int:
        try:
            with open(os.path.abspath(os.path.expanduser(path)),
                      "r", encoding="utf-8") as stream:
                payload = json.load(stream)
        except FileNotFoundError as exc:
            raise ValueError("calibration import file does not exist") from exc
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("calibration import file is unreadable or corrupt") from exc
        return self.import_calibrations(payload)

    @classmethod
    def export_ruview_api_snapshot(
            cls, snapshot: dict, algorithm_version: int) -> dict:
        """Convert a legacy /api/state response without guessing context."""
        if (isinstance(algorithm_version, bool) or
                not isinstance(algorithm_version, int) or
                algorithm_version !=
                CALIBRATION_ALGORITHM_VERSIONS["ruview_reference"]):
            raise ValueError("RuView algorithm version is unsupported")
        if not isinstance(snapshot, dict):
            raise ValueError("live API snapshot must be an object")
        if (isinstance(snapshot.get("snapshot"), dict) and
                "sensor_health" not in snapshot):
            snapshot = snapshot["snapshot"]
        health = snapshot.get("sensor_health")
        csi_health = health.get("csi") if isinstance(health, dict) else None
        receiver_health = (
            csi_health.get("receiver_health")
            if isinstance(csi_health, dict) else None)
        if not isinstance(receiver_health, list):
            raise ValueError("live API snapshot has no CSI receiver health")
        receivers = {
            row.get("id"): row
            for row in snapshot.get("receivers", ())
            if isinstance(row, dict) and isinstance(row.get("id"), str)
        }
        csi_links = [
            row for row in snapshot.get("sensing_links", ())
            if isinstance(row, dict) and row.get("measurement") == "csi"
        ]
        records = []
        for live in receiver_health:
            if (not isinstance(live, dict) or
                    live.get("csi_algorithm") != "ruview_reference"):
                continue
            receiver_id = live.get("receiver_id")
            receiver = receivers.get(receiver_id)
            if not isinstance(receiver_id, str) or not receiver:
                raise ValueError("live RuView receiver identity is missing")
            if receiver.get("csi_algorithm") != "ruview_reference":
                raise ValueError(
                    "live API and receiver configuration algorithms disagree")
            links = [
                row for row in csi_links
                if row.get("receiver_id", row.get("receiver")) == receiver_id
            ]
            if len(links) != 1:
                raise ValueError(
                    "live RuView receiver has no unique configured CSI link")
            link = links[0]
            context_id = link.get("radio_link_context_id")
            if not isinstance(context_id, str) or not context_id:
                context_id = link.get("source_context_id")
            metadata = receiver.get("metadata")
            if not isinstance(metadata, dict):
                metadata = {}
            if not isinstance(context_id, str) or not context_id:
                context_id = metadata.get("source_context_id")
            metadata_freshness = link.get(
                "metadata_freshness", metadata.get("metadata_freshness",
                                                   metadata.get("status")))
            if (not isinstance(context_id, str) or not context_id or
                    metadata_freshness != "fresh" or
                    link.get(
                        "source_transition_pending",
                        metadata.get("source_transition_pending")) is True):
                raise ValueError(
                    "live RuView radio context is missing or not fresh")
            source_bssid = link.get("monitored_source_bssid")
            if source_bssid is None:
                effective = link.get(
                    "effective_source_filter",
                    metadata.get("effective_source_filter"))
                if isinstance(effective, dict):
                    source_bssid = effective.get("mac")
            if source_bssid is None:
                monitored = link.get(
                    "monitored_source", metadata.get("monitored_source"))
                if isinstance(monitored, dict):
                    source_bssid = monitored.get("mac")
            try:
                source_bssid = (
                    normalize_bssid(source_bssid)
                    if source_bssid is not None else None)
            except (TypeError, ValueError) as exc:
                raise ValueError("live RuView source identity is invalid") from exc

            fixed_threshold = receiver.get("ruview_presence_threshold")
            top_k = receiver.get("ruview_top_k")
            max_subcarriers = receiver.get("ruview_max_subcarriers")
            if (not cls._finite_number(
                    fixed_threshold, minimum=0, maximum=65.535) or
                    isinstance(top_k, bool) or not isinstance(top_k, int) or
                    isinstance(max_subcarriers, bool) or
                    not isinstance(max_subcarriers, int)):
                raise ValueError(
                    "live RuView algorithm configuration is incomplete")
            mode = "fixed" if fixed_threshold > 0 else "adaptive"
            count = live.get("ruview_calibration_frames")
            mean = live.get("ruview_calibration_mean")
            sigma = live.get("ruview_calibration_sigma")
            threshold = live.get("ruview_presence_threshold")
            if mode == "adaptive" and (
                    live.get("ruview_baseline_calibrated") is not True or
                    isinstance(count, bool) or not isinstance(count, int) or
                    count < 1200 or not cls._finite_number(mean, minimum=0) or
                    not cls._finite_number(sigma, minimum=0.001) or
                    not cls._finite_number(threshold, minimum=0.01)):
                raise ValueError(
                    "live adaptive RuView calibration is incomplete")
            if mode == "fixed":
                threshold = fixed_threshold
                mean = None
                sigma = None
                count = 0

            layout = {
                "antennas": live.get("antennas"),
                "subcarriers": live.get("subcarriers"),
                "frequency_mhz": live.get("frequency_mhz"),
                "ppdu_type": live.get("ppdu_type"),
            }
            radio_channel = link.get("radio_channel", metadata.get("channel"))
            if (isinstance(radio_channel, bool) or
                    not isinstance(radio_channel, int) or
                    not 1 <= radio_channel <= 196):
                raise ValueError("live RuView radio channel is missing")
            runtime_node_id = metadata.get("runtime_node_id")
            if runtime_node_id is not None and (
                    isinstance(runtime_node_id, bool) or
                    not isinstance(runtime_node_id, int) or
                    not 0 <= runtime_node_id <= 255):
                raise ValueError("live RuView node identity is invalid")
            current_context_id = radio_context_hash(
                source_bssid, radio_channel,
                schema_version=RADIO_CONTEXT_SCHEMA_CURRENT)
            if context_id == current_context_id:
                context_schema = RADIO_CONTEXT_SCHEMA_CURRENT
            elif (runtime_node_id is not None and
                  context_id == radio_context_hash(
                      source_bssid, radio_channel,
                      schema_version=RADIO_CONTEXT_SCHEMA_LEGACY,
                      node_id=runtime_node_id)):
                context_schema = RADIO_CONTEXT_SCHEMA_LEGACY
            else:
                raise ValueError(
                    "live RuView radio context hash is invalid")
            record = {
                "receiver_id": receiver_id,
                "bssid": source_bssid,
                "measurement": "csi",
                "algorithm": "ruview_reference",
                "algorithm_version": algorithm_version,
                "context_id": context_id,
                "radio_context_schema_version": context_schema,
                "processor_state": {
                    "mode": mode,
                    "baseline_calibrated": (
                        mode == "adaptive" or
                        live.get("ruview_baseline_calibrated") is True),
                    "calibration_count": count,
                    "mean": mean,
                    "sigma": sigma,
                    "presence_threshold": threshold,
                    "configuration": {
                        "top_k": top_k,
                        "max_subcarriers": max_subcarriers,
                        "fixed_presence_threshold": fixed_threshold,
                        "calibration_frames": 1200,
                        "sigma_multiplier": 3.0,
                    },
                },
                "calibration_context": {
                    "frame_layout": layout,
                    "radio_channel": radio_channel,
                    "stable_receiver_id": receiver_id,
                    "effective_filter_mac": source_bssid,
                    **(
                        {"runtime_node_id": runtime_node_id}
                        if runtime_node_id is not None else {}),
                },
            }
            normalized, error = cls._normalize_calibration_record(record)
            if error:
                raise ValueError(
                    f"live RuView calibration is invalid: {error}")
            records.append(normalized)
        if not records:
            raise ValueError("live API snapshot contains no RuView baseline")
        return cls.validate_calibration_export({
            "format": CALIBRATION_EXPORT_FORMAT,
            "version": CALIBRATION_EXPORT_VERSION,
            "calibrations": records,
        })

    def import_ruview_api_snapshot(
            self, snapshot: dict, algorithm_version: int) -> int:
        """Import a validated baseline exported by a pre-format live API."""
        return self.import_calibrations(
            self.export_ruview_api_snapshot(snapshot, algorithm_version))

    def import_ruview_api_snapshot_from(
            self, path: str, algorithm_version: int) -> int:
        try:
            with open(os.path.abspath(os.path.expanduser(path)),
                      "r", encoding="utf-8") as stream:
                snapshot = json.load(stream)
        except FileNotFoundError as exc:
            raise ValueError("live API snapshot file does not exist") from exc
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(
                "live API snapshot file is unreadable or corrupt") from exc
        return self.import_ruview_api_snapshot(snapshot, algorithm_version)

    def delete_calibration(self, receiver_id: str, bssid: Optional[str],
                           measurement: Optional[str] = None) -> None:
        normalized = normalize_bssid(bssid) if bssid is not None else None
        with self._lock:
            data = self._read()
            self._migrate_calibration_storage_data(data)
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
            data["calibration_identity_schema_version"] = (
                CALIBRATION_IDENTITY_SCHEMA_VERSION)
            self._write(data)
