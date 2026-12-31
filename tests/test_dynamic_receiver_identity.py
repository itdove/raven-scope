import io
import json
import os
import struct
import tempfile
import time
import unittest
from unittest import mock

from ravenscope.capture.base import NoRssiBackend
from ravenscope.capture.csi import CsiObservation, CsiUdpBackend
from ravenscope.control import SensingSettingsStore
from ravenscope.engine import SensingEngine
from ravenscope.receiver_metadata import (
    ReceiverMetadataPoller, parse_status_document,
)
from ravenscope.store import Store
from ravenscope.topology import load_topology


def receiver_topology(receiver_count=2):
    receivers = []
    links = []
    for index in range(receiver_count):
        receiver_id = f"esp-{index + 1}"
        receivers.append({
            "id": receiver_id,
            "name": f"ESP {index + 1}",
            "type": "esp32_csi",
            "location": f"Room {index + 1}",
            "management_address": f"192.0.2.{10 + index}",
            "allowed_sources": [f"192.0.2.{10 + index}/32"],
            "bind_address": "127.0.0.1",
            "port": 5005,
            "calibration_seconds": 0.0,
        })
        links.append({
            "id": f"link-{index + 1}",
            "receiver": receiver_id,
            "measurement": "csi",
            "enabled": True,
        })
    links.extend({
        "id": f"rssi-link-{index + 1}",
        "receiver": f"esp-{index + 1}",
        "measurement": "rssi",
        "enabled": True,
    } for index in range(receiver_count))
    return {
        "access_points": [],
        "receivers": receivers,
        "sensing_links": links,
    }


class FakeDynamicCsi:
    def __init__(self):
        self.receiver_configurations = {}
        self.bindings = {}
        self.quarantined = set()
        self.resets = []
        self.calibrations = {}

    def set_receiver_configurations(self, configurations):
        self.receiver_configurations = dict(configurations)
        self.bindings = {
            receiver_id: node_id
            for receiver_id, node_id in self.bindings.items()
            if receiver_id in configurations
        }

    def set_identity_bindings(self, bindings, reconciled_receivers=()):
        self.bindings = dict(bindings)
        self.quarantined.difference_update(reconciled_receivers or ())

    def reset_measurement(self, node_id):
        self.resets.append(node_id)
        self.calibrations.pop(node_id, None)

    def restore_measurement(self, node_id, noise_floor):
        self.calibrations[node_id] = noise_floor

    def export_calibrations(self):
        return dict(self.calibrations)


class FakeSocket:
    def __init__(self):
        self.pending = []

    def setsockopt(self, *_args):
        pass

    def bind(self, *_args):
        pass

    def setblocking(self, _value):
        pass

    def recvfrom(self, _size):
        if not self.pending:
            raise BlockingIOError()
        return self.pending.pop(0)

    def close(self):
        pass


def adr018_frame(node_id, sequence=1):
    header = struct.pack(
        "<IBBHIIbbBB", 0xC5110001, node_id, 1, 16, 2412,
        sequence, -55, -95, 0, 0)
    return header + bytes([1, 0] * 16)


class DynamicReceiverIdentityTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.settings = SensingSettingsStore(
            os.path.join(self.tempdir.name, "sensing.json"))
        self.csi = FakeDynamicCsi()
        self.engine = SensingEngine(
            NoRssiBackend(), topology_config=receiver_topology(),
            sensing_settings_store=self.settings, csi_backend=self.csi,
            control_enabled=True, calibrate_seconds=0.0)

    def tearDown(self):
        self.engine.stop()
        self.tempdir.cleanup()

    def publish(self, receiver_id, node_id, status="fresh"):
        state = {
            "status": status,
            "last_success_at": time.time() if status in ("fresh", "stale")
            else None,
            "last_attempt_at": time.time(),
            "last_error": "" if status == "fresh" else "timeout",
            "metadata": {"node_id": node_id} if node_id is not None else None,
            "reported_fields": ["node_id"] if node_id is not None else [],
            "invalid_fields": [],
        }
        with self.engine._receiver_metadata_poller._lock:
            self.engine._receiver_metadata_poller._states[receiver_id] = state
        self.engine._metadata_updates.put((receiver_id, state))
        self.engine._apply_receiver_metadata_updates()
        return self.engine._receiver_identity_view(receiver_id)

    def test_status_parser_discovers_any_valid_runtime_byte_id(self):
        self.assertEqual(
            parse_status_document({"node_id": 253})["metadata"]["node_id"],
            253)
        with self.assertRaisesRegex(ValueError, "does not match"):
            parse_status_document({"node_id": 253}, expected_node_id=7)
        for invalid in (-1, 256, True, "7"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                parse_status_document({"node_id": invalid})

    def test_topology_allows_runtime_discovery_without_a_configured_node_id(self):
        path = os.path.join(self.tempdir.name, "topology.yaml")
        with open(path, "w", encoding="utf-8") as stream:
            stream.write(
                "access_points:\n"
                "receivers:\n"
                "  - id: esp-dynamic\n"
                "    name: Dynamic ESP\n"
                "    type: esp32_csi\n"
                "    location: Test room C\n"
                "    allowed_sources:\n"
                '      - "192.0.2.10/32"\n'
                "sensing_links:\n"
                "  - id: dynamic-csi\n"
                "    receiver: esp-dynamic\n"
                "    measurement: csi\n")
        config = load_topology(path)
        self.assertNotIn("node_id", config["receivers"][0])
        self.assertNotIn("expected_node_id", config["receivers"][0])
        self.assertNotIn("node_id", config["sensing_links"][0])

    def test_legacy_topology_node_id_is_not_a_runtime_discovery_pin(self):
        poller = ReceiverMetadataPoller(
            [{
                "id": "esp-legacy",
                "type": "esp32_csi",
                "node_id": 7,
                "management_address": "192.0.2.10",
                "allowed_sources": ["192.0.2.10/32"],
            }],
            opener=lambda *_args, **_kwargs: io.BytesIO(
                json.dumps({"node_id": 203}).encode("utf-8")))
        poller._poll("esp-legacy", poller._receivers["esp-legacy"])
        self.assertEqual(poller.snapshot("esp-legacy")["status"], "fresh")
        self.assertEqual(
            poller.snapshot("esp-legacy")["metadata"]["node_id"], 203)

    def test_explicit_expected_node_id_is_a_strict_runtime_expectation(self):
        config = receiver_topology(receiver_count=1)
        config["receivers"][0]["expected_node_id"] = 7
        engine = SensingEngine(
            NoRssiBackend(), topology_config=config,
            sensing_settings_store=self.settings, csi_backend=self.csi)
        try:
            state = {
                "status": "fresh",
                "last_success_at": time.time(),
                "last_attempt_at": time.time(),
                "last_error": "",
                "metadata": {"node_id": 203},
                "reported_fields": ["node_id"],
                "invalid_fields": [],
            }
            with engine._receiver_metadata_poller._lock:
                engine._receiver_metadata_poller._states["esp-1"] = state
            engine._metadata_updates.put(("esp-1", state))
            engine._apply_receiver_metadata_updates()
            self.assertEqual(engine._csi_receiver_by_node, {})
            self.assertEqual(
                engine._receiver_identity_view("esp-1")["status"],
                "expected_id_mismatch")
        finally:
            engine.stop()

    def test_unique_dynamic_ids_bind_by_receiver_id_not_registration_order(self):
        first = self.publish("esp-1", 211)
        second = self.publish("esp-2", 4)
        self.assertEqual(first["status"], "bound")
        self.assertEqual(second["status"], "bound")
        self.assertEqual(self.engine._csi_receiver_by_node, {
            211: "esp-1", 4: "esp-2"})
        saved = self.settings.load()["receiver_bindings"]
        self.assertEqual(saved["esp-1"]["node_id"], 211)
        self.assertNotEqual(
            saved["esp-1"]["endpoint_key"], saved["esp-2"]["endpoint_key"])

    def test_duplicate_runtime_ids_quarantine_every_claimant(self):
        self.publish("esp-1", 37)
        self.publish("esp-2", 37)
        self.assertEqual(self.engine._csi_receiver_by_node, {})
        self.assertEqual(
            self.engine._receiver_identity_view("esp-1")["status"],
            "conflict")
        self.assertEqual(
            self.engine._receiver_identity_view("esp-2")["status"],
            "conflict")
        self.assertNotIn("esp-2", self.settings.load()["receiver_bindings"])

    def test_duplicate_id_on_disabled_route_still_quarantines_active_receiver(self):
        config = receiver_topology()
        config["sensing_links"][1]["enabled"] = False
        engine = SensingEngine(
            NoRssiBackend(), topology_config=config,
            sensing_settings_store=self.settings, csi_backend=self.csi)
        try:
            for receiver_id in ("esp-1", "esp-2"):
                state = {
                    "status": "fresh",
                    "last_success_at": time.time(),
                    "last_attempt_at": time.time(),
                    "last_error": "",
                    "metadata": {"node_id": 31},
                    "reported_fields": ["node_id"],
                    "invalid_fields": [],
                }
                with engine._receiver_metadata_poller._lock:
                    engine._receiver_metadata_poller._states[receiver_id] = state
                engine._metadata_updates.put((receiver_id, state))
            engine._apply_receiver_metadata_updates()
            self.assertEqual(engine._csi_receiver_by_node, {})
            self.assertEqual(
                engine._receiver_identity_view("esp-1")["status"], "conflict")
            self.assertEqual(
                engine._receiver_identity_view("esp-2")["status"], "conflict")
        finally:
            engine.stop()

    def test_metadata_outage_retains_only_previously_verified_stale_route(self):
        self.publish("esp-1", 19)
        stale = self.publish("esp-1", 19, status="stale")
        self.assertEqual(self.engine._csi_receiver_by_node[19], "esp-1")
        self.assertEqual(stale["status"], "stale_binding")
        receiver = next(
            item for item in self.engine._configured_receivers()
            if item["id"] == "esp-1")
        self.assertIsNone(receiver["node_id"])
        self.assertEqual(receiver["bound_node_id"], 19)
        self.assertIsNone(receiver["metadata"]["runtime_node_id"])

        recovered = self.publish("esp-1", 19)
        self.assertEqual(recovered["status"], "bound")
        self.assertEqual(self.engine._csi_receiver_by_node[19], "esp-1")

    def test_changed_runtime_id_requires_explicit_reconciliation(self):
        self.publish("esp-1", 12)
        prior_context = self.engine._receiver_metadata_view(
            "esp-1")["source_context_id"]
        changed = self.publish("esp-1", 220)
        self.assertEqual(changed["status"], "reconciliation_required")
        self.assertEqual(self.engine._csi_receiver_by_node, {})
        self.assertEqual(
            self.settings.load()["receiver_bindings"]["esp-1"]["node_id"], 12)
        with self.assertRaisesRegex(ValueError, "explicit continuity"):
            self.engine.reconcile_receiver_identity("esp-1", 220)

        snapshot = self.engine.reconcile_receiver_identity(
            "esp-1", 220, confirm_continuity=True)
        self.assertEqual(self.engine._csi_receiver_by_node, {220: "esp-1"})
        self.assertEqual(
            self.engine._receiver_identity_view("esp-1")["status"], "bound")
        self.assertEqual(
            self.settings.load()["receiver_bindings"]["esp-1"]["node_id"], 220)
        self.assertEqual(
            self.engine._receiver_metadata_view("esp-1")["source_context_id"],
            prior_context)
        self.assertEqual(
            next(r for r in snapshot["receivers"] if r["id"] == "esp-1")[
                "node_id"], 220)

    def test_endpoint_change_requires_fresh_metadata_and_reconciliation(self):
        self.publish("esp-1", 23)
        config = receiver_topology()
        config["receivers"][0]["management_address"] = "192.0.2.99"
        config["receivers"][0]["allowed_sources"] = ["192.0.2.99/32"]
        self.engine._apply_topology_config(config)
        self.assertEqual(self.engine._csi_receiver_by_node, {})
        self.assertEqual(
            self.engine._receiver_identity_view("esp-1")["status"],
            "reconciliation_required")

        state = self.publish("esp-1", 23)
        self.assertEqual(state["status"], "reconciliation_required")
        self.engine.reconcile_receiver_identity(
            "esp-1", 23, confirm_continuity=True)
        self.assertEqual(self.engine._csi_receiver_by_node, {23: "esp-1"})
        self.assertEqual(
            self.engine._receiver_identity_view("esp-1")["status"], "bound")

    def test_packet_quarantine_is_persisted_across_engine_restart(self):
        self.publish("esp-1", 77)
        binding = self.settings.load()["receiver_bindings"]["esp-1"]
        self.settings.save_receiver_binding(
            "esp-1", binding["node_id"], binding["endpoint_key"],
            quarantined=True)

        restarted_csi = FakeDynamicCsi()
        restarted = SensingEngine(
            NoRssiBackend(), topology_config=receiver_topology(),
            sensing_settings_store=self.settings, csi_backend=restarted_csi)
        try:
            self.assertEqual(restarted._csi_receiver_by_node, {})
            self.assertEqual(
                restarted._receiver_identity_view("esp-1")["status"],
                "packet_mismatch")
        finally:
            restarted.stop()

    def test_packet_id_mismatch_quarantines_until_explicit_reconciliation(self):
        sock = FakeSocket()
        with mock.patch(
                "ravenscope.capture.csi.socket.socket", return_value=sock):
            backend = CsiUdpBackend(
                receiver_configurations={
                    "esp-a": {
                        "allowed_sources": ["192.0.2.10/32"],
                        "calibration_seconds": 0,
                    },
                })
        try:
            backend.set_identity_bindings({"esp-a": 201})
            sock.pending.extend([
                (adr018_frame(202), ("192.0.2.10", 5005)),
                (adr018_frame(201), ("192.0.2.10", 5005)),
            ])
            observation = backend.read()
            self.assertEqual(observation.accepted_frames, 0)
            self.assertEqual(observation.identity_mismatch_counts, {"esp-a": 1})
            self.assertEqual(observation.quarantined_receivers, ["esp-a"])
            self.assertEqual(
                observation.rejected_frames["identity_mismatch"], 1)

            backend.set_identity_bindings(
                {"esp-a": 201}, reconciled_receivers={"esp-a"})
            sock.pending.append(
                (adr018_frame(201, sequence=1), ("192.0.2.10", 5005)))
            recovered = backend.read()
            self.assertEqual(recovered.accepted_frames, 1)
            self.assertEqual(recovered.quarantined_receivers, [])
        finally:
            backend.close()

    def test_engine_persists_backend_quarantine_and_requires_reconciliation(self):
        self.publish("esp-1", 188)
        self.publish("esp-2", 9)
        self.csi.quarantined.add("esp-1")
        observation = CsiObservation(
            configured=True, connected=False, fresh=False, calibrated=False,
            calibration_state="identity_conflict", signal_quality=None,
            motion_score=None, sample_age=None, node_count=0, subcarriers=0,
            accepted_frames=0, quarantined_receivers=["esp-1"])
        self.assertTrue(
            self.engine._apply_csi_identity_quarantine(observation))
        self.assertNotIn(188, self.engine._csi_receiver_by_node)
        self.assertEqual(
            self.engine._receiver_identity_view("esp-1")["status"],
            "packet_mismatch")
        self.assertTrue(
            self.settings.load()["receiver_bindings"]["esp-1"]["quarantined"])

        self.engine.reconcile_receiver_identity(
            "esp-1", 188, confirm_continuity=True)
        self.assertEqual(self.engine._csi_receiver_by_node[188], "esp-1")
        self.assertEqual(
            self.engine._receiver_identity_view("esp-1")["status"], "bound")
        self.assertFalse(
            self.settings.load()["receiver_bindings"]["esp-1"]["quarantined"])

    def test_allowlist_is_independent_of_runtime_id_and_overlap_is_ambiguous(self):
        sock = FakeSocket()
        with mock.patch(
                "ravenscope.capture.csi.socket.socket", return_value=sock):
            backend = CsiUdpBackend(
                receiver_configurations={
                    "esp-a": {
                        "allowed_sources": ["192.0.2.10/32"],
                        "calibration_seconds": 0,
                    },
                })
        try:
            backend.set_identity_bindings({"esp-a": 201})
            sock.pending.extend([
                (adr018_frame(201), ("192.0.2.11", 5005)),
                (adr018_frame(201), ("192.0.2.10", 5005)),
            ])
            observation = backend.read()
            self.assertEqual(observation.accepted_frames, 1)
            self.assertEqual(observation.rejected_frames["source_ip"], 1)
        finally:
            backend.close()

        sock = FakeSocket()
        with mock.patch(
                "ravenscope.capture.csi.socket.socket", return_value=sock):
            backend = CsiUdpBackend(
                receiver_configurations={
                    "esp-a": {
                        "allowed_sources": ["192.0.2.0/24"],
                        "calibration_seconds": 0,
                    },
                    "esp-b": {
                        "allowed_sources": ["192.0.2.10/32"],
                        "calibration_seconds": 0,
                    },
                })
        try:
            backend.set_identity_bindings({"esp-a": 201, "esp-b": 22})
            sock.pending.append(
                (adr018_frame(201), ("192.0.2.10", 5005)))
            observation = backend.read()
            self.assertEqual(observation.accepted_frames, 0)
            self.assertEqual(
                observation.quarantined_receivers, ["esp-a", "esp-b"])
        finally:
            backend.close()

    def test_measurement_and_history_attribution_stays_on_stable_receiver(self):
        # RSSI processing is explicitly independent of CSI and requires its
        # own sensing route; do not infer it from ADR-018 reception alone.
        self.engine.set_receiver_measurements("esp-1", True, True)
        self.engine.set_receiver_measurements("esp-2", True, True)
        self.publish("esp-1", 207)
        self.publish("esp-2", 14)
        now_mono = time.monotonic()
        observation = CsiObservation(
            configured=True, connected=True, fresh=True,
            calibrated=True, calibration_state="ready",
            signal_quality=0.8, motion_score=0.25, sample_age=0,
            node_count=2, subcarriers=32, accepted_frames=2,
            measurements=[
                {
                    "node_id": 207, "connected": True, "fresh": True,
                    "calibrated": True, "sample_time": now_mono,
                    "sample_age": 0, "rssi_dbm": -51,
                    "noise_floor_dbm": -95, "signal_quality": 0.8,
                    "motion_score": 0.25,
                    "subcarriers": 32,
                },
                {
                    "node_id": 14, "connected": True, "fresh": True,
                    "calibrated": True, "sample_time": now_mono,
                    "sample_age": 0, "rssi_dbm": -70,
                    "noise_floor_dbm": -95, "signal_quality": 0.7,
                    "motion_score": 0.3,
                    "subcarriers": 32,
                },
                {
                    "node_id": 99, "connected": True, "fresh": True,
                    "calibrated": True, "sample_time": now_mono,
                    "sample_age": 0, "rssi_dbm": -30,
                    "noise_floor_dbm": -95, "signal_quality": 0.9,
                    "motion_score": 0.9,
                    "subcarriers": 32,
                },
            ])
        csi_rows = self.engine._persist_csi_signals(observation, time.time())
        rssi_rows = self.engine._persist_receiver_rssi_signals(
            observation, time.time())
        self.assertEqual(
            {row["receiver_id"] for row in csi_rows}, {"esp-1", "esp-2"})
        self.assertEqual(
            {row["receiver_id"] for row in rssi_rows}, {"esp-1", "esp-2"})
        self.assertEqual(
            {row["receiver_id"]: row["node_id"] for row in csi_rows},
            {"esp-1": 207, "esp-2": 14})

        store = Store(os.path.join(self.tempdir.name, "history.db"))
        try:
            rows = []
            for row in csi_rows:
                rows.append({
                    **row,
                    "ts": time.time(),
                    "signal_type": "csi",
                    "value": row["value"] if row["value"] is not None else 0.1,
                    "metric": "motion_score",
                    "unit": "score (0–1)",
                    "link_id": f"{row['receiver_id']}|csi",
                })
            routes = [(row["receiver_id"], row["bssid"], "csi")
                      for row in rows]
            store.log_signal_measurements(rows, routes)
            history = store.signal_history(
                time.time() - 1, time.time() + 1, points=20)
            self.assertEqual(
                {row["receiver_id"] for row in history}, {"esp-1", "esp-2"})
            self.assertEqual(
                {row["node_id"] for row in history}, {207, 14})
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
