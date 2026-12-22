"""Verified ESP32-S3/RuView ADR-018 CSI-over-UDP capture."""

from __future__ import annotations

import ipaddress
import math
import socket
import statistics
import struct
import time
from dataclasses import dataclass, field
from typing import Dict, Optional, Tuple

from .base import CaptureBackend, normalize_bssid

_CSI_MAGIC = 0xC5110001
_CSI_HEADER = struct.Struct("<IBBHIIbbBB")
_ENVELOPE_MAGIC = b"RSC1"
_ENVELOPE_VERSION = 1
_ENVELOPE_SOURCE_MAC_PRESENT = 1
_CSI_ENVELOPE = struct.Struct("<4sBB6sH")
_CSI_FIRST_WORD_SANITIZED = 1 << 5
_MAX_SUBCARRIERS = 512
_MAX_ANTENNAS = 4


@dataclass(frozen=True)
class CsiFrame:
    node_id: int
    antennas: int
    subcarriers: int
    frequency_mhz: int
    sequence: int
    rssi_dbm: int
    noise_floor_dbm: int
    flags: int
    amplitudes: Tuple[float, ...]
    transmitter_mac: Optional[str] = None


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


class _NodeCalibration:
    """Independent adaptive motion calibration for one authorized CSI node."""

    def __init__(self, calibration_seconds: float):
        self.calibration_seconds = calibration_seconds
        self.started_at = time.monotonic()
        self.previous = None
        self.noise_samples = []
        self.noise_floor = None
        self.calibrated = False
        self.motion_score = 0.0
        self.signal_quality = 0.0
        self.last_seen = 0.0
        self.subcarriers = 0
        self.frames = 0

    def push(self, frame: CsiFrame, now: float) -> None:
        # Log-amplitude changes are scale-independent and less sensitive to
        # receiver gain than raw I/Q magnitude differences.
        current = tuple(math.log1p(value) for value in frame.amplitudes)
        self.last_seen = now
        self.subcarriers = frame.subcarriers
        self.frames += 1
        snr = max(0.0, float(frame.rssi_dbm - frame.noise_floor_dbm))
        self.signal_quality = min(1.0, snr / 40.0)

        if self.previous is None or len(self.previous) != len(current):
            self.previous = current
            self.motion_score = 0.0
            return
        delta = statistics.median(
            abs(a - b) for a, b in zip(current, self.previous))
        self.previous = current

        elapsed = now - self.started_at
        if not self.calibrated:
            self.noise_samples.append(delta)
            if len(self.noise_samples) > 2048:
                self.noise_samples.pop(0)
            if elapsed >= self.calibration_seconds and len(self.noise_samples) >= 5:
                self.noise_floor = max(
                    statistics.median(self.noise_samples), 0.001)
                self.calibrated = True
            self.motion_score = 0.0
            return

        floor = max(self.noise_floor or 0.001, 0.001)
        threshold = floor * 1.7 + 0.003
        self.motion_score = max(0.0, min(1.0, (delta - threshold) / (floor * 8 + 0.02)))
        # Slowly adapt only to low-activity frames, so sustained movement does
        # not quickly become the new baseline.
        if delta < threshold:
            self.noise_floor = floor * 0.995 + delta * 0.005


class CsiUdpBackend(CaptureBackend):
    """Receive and validate live ADR-018 frames from authorized ESP32 nodes.

    RuView package discovery is deliberately not used as a live-source signal.
    The backend becomes connected only after valid, fresh CSI frames arrive
    from a source allowlisted for its configured receiver node ID.
    """

    name = "esp32-csi"
    description = "ESP32-S3/RuView CSI (ADR-018 UDP)"
    quantity = "csi"

    def __init__(self, node_configurations=None, bind_address="0.0.0.0",
                 port=5005, calibration_seconds=30.0, stale_after=2.5):
        if calibration_seconds < 0 or not math.isfinite(calibration_seconds):
            raise ValueError("CSI calibration time must be finite and non-negative")
        if not 1 <= int(port) <= 65535:
            raise ValueError("CSI UDP port must be between 1 and 65535")
        self.calibration_seconds = float(calibration_seconds)
        self.node_configurations = self._normalize_node_configurations(
            node_configurations or {})
        self.allow_node_ids = set(self.node_configurations)
        self.bind_address = bind_address
        self.port = int(port)
        self.stale_after = max(0.5, float(stale_after))
        self._socket = None
        self._error = ""
        self._nodes: Dict[tuple, _NodeCalibration] = {}
        self._last_sequences: Dict[int, int] = {}
        self._last_sequence_at: Dict[int, float] = {}
        self._last_valid_at = None
        self._accepted_frames = 0
        self._last_fresh = False
        self._fresh_node_ids = set()
        self._fresh_measurement_keys = set()
        self.allowed_bssids = set()

        if not self.allow_node_ids:
            self._error = "configure an enabled esp32_csi receiver and sensing link"
            return
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((self.bind_address, self.port))
            sock.setblocking(False)
            self._socket = sock
        except OSError as exc:
            self._error = f"CSI UDP receiver unavailable: {exc}"
            sock.close()

    @staticmethod
    def parse_frame(data: bytes) -> CsiFrame:
        """Parse raw ADR-018 or an RSC1 envelope around an unchanged frame.

        Raw ADR-018 stays parseable for protocol compatibility but has no
        transmitter identity. The receiver rejects it as a measurement.
        """
        transmitter_mac = None
        payload = data
        if data.startswith(_ENVELOPE_MAGIC):
            if len(data) < _CSI_ENVELOPE.size:
                raise ValueError("short RavenScope CSI envelope")
            magic, version, flags, mac, payload_size = _CSI_ENVELOPE.unpack_from(data)
            if magic != _ENVELOPE_MAGIC or version != _ENVELOPE_VERSION:
                raise ValueError("unsupported RavenScope CSI envelope version")
            if flags != _ENVELOPE_SOURCE_MAC_PRESENT:
                raise ValueError("CSI envelope must identify the source MAC")
            if payload_size != len(data) - _CSI_ENVELOPE.size:
                raise ValueError("CSI envelope payload size does not match")
            if mac == b"\x00" * 6 or mac[0] & 1:
                raise ValueError("CSI envelope source MAC is not a unicast transmitter")
            transmitter_mac = ":".join(f"{octet:02X}" for octet in mac)
            payload = data[_CSI_ENVELOPE.size:]
        return CsiUdpBackend._parse_adr018(payload, transmitter_mac)

    @staticmethod
    def _parse_adr018(data: bytes, transmitter_mac=None) -> CsiFrame:
        """Parse one complete, unchanged ADR-018 frame."""
        if len(data) < _CSI_HEADER.size:
            raise ValueError("short CSI frame")
        (magic, node_id, antennas, subcarriers, frequency_mhz, sequence,
         rssi_dbm, noise_floor_dbm, _ppdu_type, flags) = _CSI_HEADER.unpack_from(data)
        if magic != _CSI_MAGIC:
            raise ValueError("invalid CSI frame magic")
        if not 1 <= antennas <= _MAX_ANTENNAS:
            raise ValueError("invalid CSI antenna count")
        if not 16 <= subcarriers <= _MAX_SUBCARRIERS:
            raise ValueError("invalid CSI subcarrier count")
        expected = _CSI_HEADER.size + antennas * subcarriers * 2
        if len(data) != expected:
            raise ValueError("CSI frame size does not match its header")
        if not -127 <= rssi_dbm <= 0 or not -127 <= noise_floor_dbm <= 0:
            raise ValueError("invalid CSI signal metadata")
        values = struct.unpack_from(
            f"<{antennas * subcarriers * 2}b", data, _CSI_HEADER.size)
        amplitudes = []
        for index in range(0, len(values), 2):
            # Firmware marks the first four bytes invalid when bit 5 is set.
            if flags & _CSI_FIRST_WORD_SANITIZED and index < 4:
                continue
            amplitudes.append(math.hypot(values[index], values[index + 1]))
        if len(amplitudes) < 8:
            raise ValueError("CSI frame has too few valid subcarriers")
        return CsiFrame(
            node_id=node_id, antennas=antennas, subcarriers=subcarriers,
            frequency_mhz=frequency_mhz, sequence=sequence,
            rssi_dbm=rssi_dbm, noise_floor_dbm=noise_floor_dbm,
            flags=flags, amplitudes=tuple(amplitudes),
            transmitter_mac=transmitter_mac)

    @staticmethod
    def envelope_frame(adr018_frame: bytes, transmitter_mac: str) -> bytes:
        """Wrap an existing ADR-018 datagram without changing its payload."""
        try:
            octets = bytes(int(value, 16) for value in transmitter_mac.split(":"))
        except (AttributeError, TypeError, ValueError) as exc:
            raise ValueError("transmitter_mac must be a colon-separated MAC") from exc
        if (len(octets) != 6 or octets == b"\x00" * 6 or octets[0] & 1):
            raise ValueError("transmitter_mac must be a unicast MAC")
        if not isinstance(adr018_frame, bytes) or len(adr018_frame) > 65535:
            raise ValueError("ADR-018 payload is invalid or too large")
        return (_CSI_ENVELOPE.pack(
            _ENVELOPE_MAGIC, _ENVELOPE_VERSION,
            _ENVELOPE_SOURCE_MAC_PRESENT, octets, len(adr018_frame)) +
            adr018_frame)

    def available(self) -> bool:
        return self._socket is not None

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
            normalized[node_id] = {
                "allowed_sources": networks,
                "calibration_seconds": seconds,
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

    def set_node_configurations(self, configurations,
                                allowed_bssids=None) -> None:
        """Replace receiver policies and the independent AP BSSID allowlist."""
        previous = self.node_configurations
        normalized = self._normalize_node_configurations(configurations)
        try:
            bssids = {
                normalize_bssid(bssid) for bssid in (allowed_bssids or ())
            }
        except ValueError as exc:
            raise ValueError(f"invalid authorized AP BSSID: {exc}") from exc
        if normalized == previous and bssids == self.allowed_bssids:
            return
        self.node_configurations = normalized
        self.allow_node_ids = set(normalized)
        self.allowed_bssids = bssids
        if not normalized:
            self._error = "configure an enabled esp32_csi sensing policy"
        elif self._socket is not None:
            self._error = ""
        self.reset_freshness()
        self._nodes = {
            key: node for key, node in self._nodes.items()
            if key[0] in normalized and key[1] in bssids and
            previous.get(key[0]) == normalized.get(key[0])
        }
        self._last_sequences = {
            node_id: sequence for node_id, sequence in self._last_sequences.items()
            if node_id in normalized
        }
        self._last_sequence_at = {
            node_id: timestamp
            for node_id, timestamp in self._last_sequence_at.items()
            if node_id in normalized
        }

    def read(self) -> CsiObservation:
        self._last_fresh = False
        self._fresh_node_ids.clear()
        self._fresh_measurement_keys.clear()
        if self._socket is not None:
            for _ in range(256):
                try:
                    data, source = self._socket.recvfrom(8192)
                except BlockingIOError:
                    break
                except OSError as exc:
                    self._error = f"CSI UDP receive failed: {exc}"
                    break
                try:
                    frame = self.parse_frame(data)
                except ValueError:
                    continue
                if (frame.node_id not in self.allow_node_ids or
                        not self._source_allowed(source[0], frame.node_id) or
                        not frame.transmitter_mac or
                        frame.transmitter_mac not in self.allowed_bssids):
                    continue
                now = time.monotonic()
                previous = self._last_sequences.get(frame.node_id)
                rebooted = False
                if previous is not None:
                    distance = (frame.sequence - previous) & 0xFFFFFFFF
                    rebooted = (
                        now - self._last_sequence_at.get(frame.node_id, now)
                        > self.stale_after)
                    if distance == 0 or (
                        distance >= 0x80000000 and not rebooted):
                        continue
                if rebooted and previous is not None:
                    for key in [key for key in self._nodes if key[0] == frame.node_id]:
                        self._nodes.pop(key, None)
                self._last_sequences[frame.node_id] = frame.sequence
                self._last_sequence_at[frame.node_id] = now
                measurement_key = (frame.node_id, frame.transmitter_mac)
                node = self._nodes.setdefault(
                    measurement_key, _NodeCalibration(
                        self.node_configurations[frame.node_id][
                            "calibration_seconds"]))
                node.push(frame, now)
                self._error = ""
                self._last_valid_at = time.monotonic()
                self._accepted_frames += 1
                self._last_fresh = True
                self._fresh_node_ids.add(frame.node_id)
                self._fresh_measurement_keys.add(measurement_key)

        now = time.monotonic()
        active = [
            (key, node) for key, node in self._nodes.items()
            if now - node.last_seen <= self.stale_after
        ]
        age = (now - self._last_valid_at
               if self._last_valid_at is not None else None)
        connected = bool(active) and age is not None and age <= self.stale_after
        calibrated = connected and all(node.calibrated for _key, node in active)
        node_health = {}
        measurements = []
        for (node_id, transmitter_mac), node in self._nodes.items():
            node_age = max(0.0, now - node.last_seen)
            node_connected = node_age <= self.stale_after
            measurement_key = (node_id, transmitter_mac)
            row = {
                "node_id": node_id,
                "transmitter_mac": transmitter_mac,
                "fresh": measurement_key in self._fresh_measurement_keys,
                "connected": node_connected,
                "calibrated": node_connected and node.calibrated,
                "calibration_state": (
                    "ready" if node_connected and node.calibrated else
                    "calibrating" if node_connected else "disconnected"),
                "calibration_remaining": (
                    max(0.0, node.calibration_seconds -
                        (now - node.started_at))
                    if node_connected and not node.calibrated else 0.0),
                "signal_quality": node.signal_quality if node_connected else None,
                "motion_score": node.motion_score if node_connected else None,
                "sample_age": node_age if node_connected else None,
                "sample_time": node.last_seen if node_connected else None,
                "subcarriers": node.subcarriers if node_connected else 0,
            }
            measurements.append(row)
            aggregate = node_health.setdefault(node_id, {
                "fresh": False, "connected": False, "calibrated": False,
                "signal_quality": None, "motion_score": None,
                "sample_age": None, "subcarriers": 0,
                "calibration_remaining": 0.0,
            })
            aggregate["fresh"] = aggregate["fresh"] or row["fresh"]
            aggregate["connected"] = aggregate["connected"] or node_connected
            aggregate["calibrated"] = aggregate["calibrated"] or row["calibrated"]
            if node_connected:
                aggregate["signal_quality"] = max(
                    aggregate["signal_quality"] or 0.0, node.signal_quality)
                aggregate["motion_score"] = max(
                    aggregate["motion_score"] or 0.0, node.motion_score)
                aggregate["sample_age"] = min(
                    aggregate["sample_age"] if aggregate["sample_age"] is not None
                    else node_age, node_age)
                aggregate["subcarriers"] = max(
                    aggregate["subcarriers"], node.subcarriers)
                aggregate["calibration_remaining"] = max(
                    aggregate["calibration_remaining"], row["calibration_remaining"])
        calibration_remaining = max(
            (
                max(0.0, node.calibration_seconds -
                    (now - node.started_at))
                for _key, node in active if not node.calibrated
            ),
            default=0.0)
        scores = [node.motion_score for _key, node in active if node.calibrated]
        quality = (
            sum(node.signal_quality for _key, node in active) / len(active)
            if active else None)
        score = max(scores) if scores else (0.0 if connected else None)
        state = (
            "ready" if calibrated else
            "calibrating" if connected else
            "unconfigured" if not self.allow_node_ids else
            "unavailable" if self._error else "disconnected")
        return CsiObservation(
            configured=bool(self.allow_node_ids),
            connected=connected, fresh=self._last_fresh,
            calibrated=calibrated, calibration_state=state,
            signal_quality=quality, motion_score=score,
            sample_age=age if connected else None,
            node_count=len(active),
            subcarriers=max((node.subcarriers for _key, node in active), default=0),
            accepted_frames=self._accepted_frames,
            calibration_remaining=calibration_remaining,
            error=self._error, node_health=node_health,
            measurements=measurements)

    def close(self) -> None:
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
        if self._socket is not None:
            self._error = ""

    def reset_measurement(self, node_id: int, transmitter_bssid: str) -> None:
        """Reset one node/transmitter calibration without affecting other routes."""
        key = (int(node_id), str(transmitter_bssid).strip().upper())
        self._nodes.pop(key, None)
        self._fresh_measurement_keys.discard(key)
