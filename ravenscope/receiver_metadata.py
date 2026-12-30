"""Read-only runtime metadata polling for RuView ESP32 receivers."""

from __future__ import annotations

import copy
import hashlib
import ipaddress
import json
import threading
import time
import urllib.error
import urllib.request
from typing import Callable, Optional

from .capture.base import normalize_bssid


_STATUS_FIELDS = (
    "wifi_bssid",
    "connected_bssid",
    "filter_mac",
    "effective_filter_mac",
    "channel",
    "wifi_connected",
)
_MAX_RESPONSE_BYTES = 16 * 1024
RADIO_CONTEXT_SCHEMA_LEGACY = 1
RADIO_CONTEXT_SCHEMA_CURRENT = 2


def radio_context_hash(
        effective_filter_mac, channel, *, schema_version: int,
        node_id: Optional[int] = None) -> str:
    """Return the versioned, canonical radio-context digest.

    Schema 1 hashes ``channel``, ``effective_filter_mac`` and ``node_id``.
    Schema 2 hashes only ``channel`` and ``effective_filter_mac`` so the
    dynamic receiver binding remains separate from radio identity. Both
    schemas serialize compact JSON with sorted keys, SHA-256 the UTF-8 bytes,
    and use the first 16 lowercase hexadecimal characters.
    """
    if (isinstance(schema_version, bool) or
            not isinstance(schema_version, int)):
        raise ValueError("unsupported radio-context hash schema")
    if schema_version == RADIO_CONTEXT_SCHEMA_LEGACY:
        fields = {
            "node_id": node_id,
            "effective_filter_mac": effective_filter_mac,
            "channel": channel,
        }
    elif schema_version == RADIO_CONTEXT_SCHEMA_CURRENT:
        fields = {
            "effective_filter_mac": effective_filter_mac,
            "channel": channel,
        }
    else:
        raise ValueError("unsupported radio-context hash schema")
    encoded = json.dumps(
        fields, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:16]


def management_address(receiver: dict) -> Optional[str]:
    """Return an unambiguous ESP management host without inventing an address."""
    configured = receiver.get("management_address")
    if configured:
        return str(configured)

    sources = receiver.get("allowed_sources", ())
    if len(sources) != 1:
        return None
    try:
        network = ipaddress.ip_network(sources[0], strict=False)
    except (TypeError, ValueError):
        return None
    if network.version == 4 and network.prefixlen == 32:
        return str(network.network_address)
    return None


def receiver_endpoint_key(receiver: dict) -> str:
    """Fingerprint configured management and UDP endpoints, not device identity."""
    material = {
        "management_address": management_address(receiver),
        "allowed_sources": sorted(str(value) for value in
                                  receiver.get("allowed_sources", ())),
    }
    encoded = json.dumps(
        material, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def parse_status_document(document, expected_node_id: Optional[int] = None) -> dict:
    """Validate the documented metadata fields while tolerating older firmware."""
    if not isinstance(document, dict):
        raise ValueError("status response must be a JSON object")
    node_id = document.get("node_id")
    if (isinstance(node_id, bool) or not isinstance(node_id, int) or
            not 0 <= node_id <= 255):
        raise ValueError("status response has no valid node_id")
    if expected_node_id is not None and node_id != expected_node_id:
        raise ValueError("status response node_id does not match receiver")

    metadata = {"node_id": node_id}
    reported = ["node_id"]
    invalid_fields = []
    for field in _STATUS_FIELDS:
        if field not in document:
            continue
        reported.append(field)
        value = document[field]
        if field in (
                "wifi_bssid", "connected_bssid", "filter_mac",
                "effective_filter_mac"):
            if value is None:
                metadata[field] = None
                continue
            try:
                metadata[field] = normalize_bssid(value)
            except ValueError:
                metadata[field] = None
                invalid_fields.append(field)
        elif field == "channel":
            if value is None:
                metadata[field] = None
            elif (isinstance(value, bool) or not isinstance(value, int) or
                  not 1 <= value <= 233):
                metadata[field] = None
                invalid_fields.append(field)
            else:
                metadata[field] = value
        elif field == "wifi_connected":
            if type(value) is bool:
                metadata[field] = value
            else:
                metadata[field] = None
                invalid_fields.append(field)

    return {
        "metadata": metadata,
        "reported_fields": reported,
        "invalid_fields": invalid_fields,
    }


class ReceiverMetadataPoller:
    """Poll each configured ESP independently of Raven-Scope's sensing loop."""

    def __init__(
            self, receivers, interval: float = 30.0, timeout: float = 2.0,
            on_update: Optional[Callable[[str, dict], None]] = None,
            opener=None):
        interval = float(interval)
        timeout = float(timeout)
        if interval <= 0 or interval > 3600:
            raise ValueError("receiver metadata interval must be in (0, 3600]")
        if timeout <= 0 or timeout > 10:
            raise ValueError("receiver metadata timeout must be in (0, 10]")
        self.interval = interval
        self.timeout = timeout
        self.on_update = on_update
        self._opener = opener or urllib.request.urlopen
        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._receivers = {}
        self._states = {}
        self._next_due = {}
        self._failures = {}
        self._thread = None
        self.configure(receivers)

    def configure(self, receivers) -> None:
        """Apply current receiver identities and queue new endpoints immediately."""
        definitions = {
            item["id"]: dict(item)
            for item in receivers
            if item.get("type") == "esp32_csi"
        }
        now = time.monotonic()
        with self._lock:
            old_definitions = self._receivers
            old_states = self._states
            self._receivers = definitions
            self._states = {}
            self._next_due = {}
            self._failures = {}
            for receiver_id, receiver in definitions.items():
                address = management_address(receiver)
                previous = old_definitions.get(receiver_id, {})
                same_target = (
                    previous.get("expected_node_id") ==
                    receiver.get("expected_node_id") and
                    management_address(previous) == address)
                if same_target and receiver_id in old_states:
                    self._states[receiver_id] = old_states[receiver_id]
                    self._next_due[receiver_id] = now
                    self._failures[receiver_id] = 0
                else:
                    self._states[receiver_id] = {
                        "status": "unavailable",
                        "last_success_at": None,
                        "last_attempt_at": None,
                        "last_error": (
                            "management address is not configured"
                            if address is None else ""),
                        "metadata": None,
                        "reported_fields": [],
                        "invalid_fields": [],
                    }
                    self._next_due[receiver_id] = now
                    self._failures[receiver_id] = 0
        self._wake.set()

    def start(self) -> None:
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._run, name="receiver-metadata", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        thread = self._thread
        if thread:
            thread.join(timeout=self.timeout + 0.5)

    def request_refresh(self, receiver_id: str) -> None:
        """Coalesce an immediate refresh request for a reachable receiver."""
        with self._lock:
            if receiver_id not in self._receivers:
                return
            self._next_due[receiver_id] = min(
                self._next_due.get(receiver_id, time.monotonic()),
                time.monotonic())
        self._wake.set()

    def snapshot(self, receiver_id: str) -> dict:
        with self._lock:
            state = self._states.get(receiver_id)
            if state is None:
                return {
                    "status": "unavailable",
                    "last_success_at": None,
                    "last_attempt_at": None,
                    "last_error": "receiver metadata is not configured",
                    "metadata": None,
                    "reported_fields": [],
                    "invalid_fields": [],
                }
            result = copy.deepcopy(state)
            if result.get("last_success_at") is not None:
                result["age_seconds"] = max(
                    0.0, time.time() - result["last_success_at"])
            else:
                result["age_seconds"] = None
            return result

    def snapshots(self) -> dict:
        with self._lock:
            receiver_ids = tuple(self._states)
        return {receiver_id: self.snapshot(receiver_id)
                for receiver_id in receiver_ids}

    def _fetch(self, receiver_id: str, receiver: dict) -> dict:
        address = management_address(receiver)
        if address is None:
            raise ValueError("management address is not configured")
        url = f"http://{address}:8032/ota/status"
        request = urllib.request.Request(url, method="GET")
        with self._opener(request, timeout=self.timeout) as response:
            raw = response.read(_MAX_RESPONSE_BYTES + 1)
        if len(raw) > _MAX_RESPONSE_BYTES:
            raise ValueError("status response is too large")
        try:
            document = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("status response is not valid JSON") from exc
        # The legacy topology ``node_id`` is deliberately not a runtime
        # expectation. Only the explicitly named optional pin is strict.
        expected_node_id = receiver.get("expected_node_id")
        if expected_node_id is not None:
            expected_node_id = int(expected_node_id)
        return parse_status_document(document, expected_node_id)

    def _is_current_target_locked(
            self, receiver_id: str, receiver: dict) -> bool:
        current = self._receivers.get(receiver_id)
        return bool(
            current and
            current.get("expected_node_id") ==
            receiver.get("expected_node_id") and
            management_address(current) == management_address(receiver))

    def _publish(self, receiver_id: str, state: dict) -> None:
        if self.on_update:
            try:
                self.on_update(receiver_id, copy.deepcopy(state))
            except Exception:
                pass

    def _poll(self, receiver_id: str, receiver: dict) -> None:
        attempted_at = time.time()
        try:
            parsed = self._fetch(receiver_id, receiver)
        except (OSError, ValueError, urllib.error.URLError) as exc:
            # Keep errors deliberately terse: do not emit response bodies, headers,
            # or network-library strings that could expose sensitive details.
            error_type = (
                "not_configured" if management_address(receiver) is None
                else "timeout" if isinstance(exc, TimeoutError) or
                "timed out" in str(exc).lower()
                else "invalid_metadata" if isinstance(exc, ValueError)
                else "unavailable")
            with self._lock:
                if not self._is_current_target_locked(receiver_id, receiver):
                    return
                previous = self._states.get(receiver_id, {})
                state = {
                    **previous,
                    "status": (
                        "stale" if previous.get("metadata") is not None
                        else "unavailable"),
                    "last_attempt_at": attempted_at,
                    "last_error": error_type,
                }
                self._states[receiver_id] = state
                failures = self._failures.get(receiver_id, 0) + 1
                self._failures[receiver_id] = failures
                delay = min(self.interval, 2 ** min(failures - 1, 7))
                self._next_due[receiver_id] = time.monotonic() + delay
        else:
            state = {
                "status": "fresh",
                "last_success_at": attempted_at,
                "last_attempt_at": attempted_at,
                "last_error": "",
                **parsed,
            }
            with self._lock:
                if not self._is_current_target_locked(receiver_id, receiver):
                    return
                self._states[receiver_id] = state
                self._failures[receiver_id] = 0
                self._next_due[receiver_id] = (
                    time.monotonic() + self.interval)
        self._publish(receiver_id, state)

    def _run(self) -> None:
        while not self._stop.is_set():
            now = time.monotonic()
            with self._lock:
                due = [
                    (receiver_id, receiver)
                    for receiver_id, receiver in self._receivers.items()
                    if self._next_due.get(receiver_id, now) <= now
                ]
                wait = min(
                    (max(0.0, due_at - now)
                     for due_at in self._next_due.values()),
                    default=self.interval)
            if due:
                for receiver_id, receiver in due:
                    if self._stop.is_set():
                        break
                    self._poll(receiver_id, receiver)
                continue
            self._wake.wait(min(wait, self.interval))
            self._wake.clear()
