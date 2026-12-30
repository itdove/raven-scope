import io
import json
import tempfile
import time
import unittest
import urllib.error
from types import SimpleNamespace
from unittest import mock

from ravenscope.capture.base import NoRssiBackend
from ravenscope.engine import SensingEngine
from ravenscope.fingerprint import FingerprintManager
from ravenscope.receiver_metadata import (
    ReceiverMetadataPoller,
    management_address,
    parse_status_document,
)
from ravenscope.store import Store


AP_A = "02:00:00:00:10:01"
AP_B = "02:00:00:00:10:02"
UNKNOWN = "02:00:00:00:10:99"


def topology(receiver_count=2):
    receivers = []
    links = []
    for index in range(receiver_count):
        receiver_id = f"esp-{index + 1}"
        receivers.append({
            "id": receiver_id,
            "name": f"ESP {index + 1}",
            "type": "esp32_csi",
            "location": f"Desk {index + 1}",
            "node_id": 7 + index,
            "management_address": f"192.0.2.{10 + index}",
            "allowed_sources": [],
            "calibration_seconds": 1.0,
            "enabled": True,
        })
        links.append({
            "id": f"link-{index + 1}",
            "receiver": receiver_id,
            "measurement": "csi",
            "enabled": True,
        })
        links.append({
            "id": f"rssi-link-{index + 1}",
            "receiver": receiver_id,
            "measurement": "rssi",
            "enabled": True,
        })
    return {
        "access_points": [{
            "id": "ap-Example room C",
            "name": "Test room C AP",
            "location": "Upstairs",
            "bssids": [AP_A, AP_B],
            "bssid_metadata": {},
        }],
        "receivers": receivers,
        "sensing_links": links,
    }


class FakeCsi:
    def __init__(self):
        self.resets = []
        self.calibrations = {}

    def set_node_configurations(self, _configurations):
        pass

    def reset_measurement(self, node_id):
        self.resets.append(node_id)
        self.calibrations.pop(node_id, None)

    def restore_measurement(self, node_id, noise_floor):
        self.calibrations[node_id] = noise_floor

    def export_calibrations(self):
        return dict(self.calibrations)


class ReceiverMetadataTests(unittest.TestCase):
    def setUp(self):
        self.csi = FakeCsi()
        self.engine = SensingEngine(
            NoRssiBackend(), topology_config=topology(),
            csi_backend=self.csi, control_enabled=True)

    def tearDown(self):
        self.engine.stop()

    def publish(self, receiver_id, values, *, status="fresh",
                reported=None, invalid=None):
        node_id = self.engine._receiver_by_id[receiver_id]["node_id"]
        metadata = {"node_id": node_id, **values}
        reported_fields = ["node_id", *(reported or values.keys())]
        state = {
            "status": status,
            "last_success_at": 1.0 if status in ("fresh", "stale") else None,
            "last_attempt_at": 1.0,
            "last_error": "" if status == "fresh" else "timeout",
            "metadata": metadata,
            "reported_fields": reported_fields,
            "invalid_fields": list(invalid or ()),
        }
        with self.engine._receiver_metadata_poller._lock:
            self.engine._receiver_metadata_poller._states[receiver_id] = state
        self.engine._metadata_updates.put((receiver_id, state))
        self.engine._apply_receiver_metadata_updates()
        return self.engine._receiver_metadata_view(receiver_id)

    def confirm_pending_transition(self, receiver_id, state):
        self.engine._metadata_updates.put((receiver_id, state))
        self.engine._apply_receiver_metadata_updates()

    def test_parser_keeps_persisted_and_effective_filters_distinct(self):
        parsed = parse_status_document({
            "node_id": 7,
            "filter_mac": AP_A.lower(),
            "effective_filter_mac": AP_B.lower(),
            "wifi_bssid": AP_A,
            "connected_bssid": AP_B,
            "channel": 11,
            "wifi_connected": True,
        }, 7)
        self.assertEqual(parsed["metadata"]["filter_mac"], AP_A)
        self.assertEqual(parsed["metadata"]["effective_filter_mac"], AP_B)
        self.assertIn("effective_filter_mac", parsed["reported_fields"])

    def test_null_and_absent_effective_filters_are_not_fallbacks(self):
        disabled = self.publish("esp-1", {
            "filter_mac": AP_A,
            "effective_filter_mac": None,
            "wifi_bssid": AP_A,
            "connected_bssid": AP_B,
            "channel": 6,
        })
        self.assertEqual(
            disabled["monitored_source"]["resolution"], "unfiltered")
        self.assertIsNone(self.engine._receiver_source_bssid("esp-1"))
        self.assertTrue(disabled["configuration_mismatch"])

        absent = self.publish("esp-2", {
            "filter_mac": AP_A,
            "wifi_bssid": AP_A,
            "connected_bssid": AP_B,
            "channel": 6,
        })
        self.assertEqual(
            absent["monitored_source"]["resolution"], "not_reported")
        self.assertIsNone(self.engine._receiver_source_bssid("esp-2"))
        self.assertEqual(
            absent["persisted_source_filter"]["mac"], AP_A)

        invalid = self.publish("esp-2", {
            "filter_mac": AP_A,
            "effective_filter_mac": "bad-mac",
            "channel": 6,
        }, invalid=["effective_filter_mac"])
        self.assertEqual(
            invalid["monitored_source"]["resolution"], "invalid")
        self.assertIsNone(self.engine._receiver_source_bssid("esp-2"))

    def test_effective_filter_wins_and_persisted_mismatch_does_not_reset(self):
        first = self.publish("esp-1", {
            "filter_mac": AP_A,
            "effective_filter_mac": AP_A,
            "wifi_bssid": AP_B,
            "connected_bssid": AP_B,
            "channel": 6,
        })
        self.assertEqual(first["monitored_source"]["ap_name"], "Test room C AP")
        self.assertEqual(self.engine._receiver_source_bssid("esp-1"), AP_A)
        processor = self.engine._ensure_receiver_rssi_processor("esp-1")
        resets_after_first = list(self.csi.resets)

        mismatch = self.publish("esp-1", {
            "filter_mac": AP_B,
            "effective_filter_mac": AP_A,
            "wifi_bssid": AP_B,
            "connected_bssid": AP_B,
            "channel": 6,
        })
        self.assertTrue(mismatch["configuration_mismatch"])
        self.assertEqual(self.engine._receiver_source_bssid("esp-1"), AP_A)
        self.assertEqual(self.csi.resets, resets_after_first)
        self.assertIs(
            self.engine._receiver_rssi_processors["esp-1"], processor)

    def test_unknown_effective_mac_is_preserved_and_unresolved(self):
        view = self.publish("esp-1", {
            "filter_mac": AP_A,
            "effective_filter_mac": UNKNOWN,
            "wifi_bssid": AP_A,
            "connected_bssid": AP_A,
            "channel": 1,
        })
        self.assertEqual(view["monitored_source"]["resolution"], "unknown")
        self.assertEqual(view["monitored_source"]["mac"], UNKNOWN)
        self.assertEqual(self.engine._receiver_source_bssid("esp-1"), UNKNOWN)
        state = self.engine._receiver_metadata_state("esp-1")
        self.confirm_pending_transition("esp-1", state)
        self.assertEqual(self.engine._receiver_source_bssid("esp-1"), UNKNOWN)

    def test_radio_links_include_receiver_source_and_channel(self):
        status = {
            "filter_mac": AP_A,
            "effective_filter_mac": AP_A,
            "wifi_bssid": AP_B,
            "connected_bssid": AP_B,
            "channel": 6,
        }
        self.publish("esp-1", status)
        self.publish("esp-2", status)
        rows = {
            row["receiver"]: row
            for row in self.engine._configured_sensing_links()
        }
        self.assertEqual(rows["esp-1"]["monitored_source_bssid"], AP_A)
        self.assertEqual(rows["esp-2"]["monitored_source_bssid"], AP_A)
        self.assertNotEqual(
            self.engine._measurement_link_id(
                "esp-1", AP_A, "csi", rows["esp-1"]["radio_link_context_id"]),
            self.engine._measurement_link_id(
                "esp-2", AP_A, "csi", rows["esp-2"]["radio_link_context_id"]))

        old_context = rows["esp-1"]["radio_link_context_id"]
        self.publish("esp-1", {**status, "channel": 11})
        changed = next(
            row for row in self.engine._configured_sensing_links()
            if row["receiver"] == "esp-1")
        self.assertNotEqual(old_context, changed["radio_link_context_id"])
        self.assertTrue(changed["source_transition_pending"])

    def test_effective_source_change_after_reconnect_gets_new_link(self):
        first = self.publish("esp-1", {
            "filter_mac": AP_A,
            "effective_filter_mac": AP_A,
            "wifi_bssid": AP_A,
            "connected_bssid": AP_A,
            "channel": 6,
        })
        old_link_id = self.engine._measurement_link_id(
            "esp-1", AP_A, "csi", first["source_context_id"])
        self.engine._ensure_receiver_rssi_processor("esp-1")
        self.engine._ensure_receiver_rssi_processor("esp-2")

        changed = self.publish("esp-1", {
            "filter_mac": AP_A,
            "effective_filter_mac": AP_B,
            "wifi_bssid": AP_A,
            "connected_bssid": AP_A,
            "channel": 6,
        })
        self.assertTrue(
            self.engine._configured_sensing_links()[0][
                "source_transition_pending"])
        self.assertNotIn("esp-1", self.engine._receiver_rssi_processors)
        self.assertIn("esp-2", self.engine._receiver_rssi_processors)
        self.assertIn(7, self.csi.resets)
        self.assertEqual(self.engine._receiver_source_bssid("esp-1"), None)

        self.confirm_pending_transition(
            "esp-1", self.engine._receiver_metadata_state("esp-1"))
        self.assertEqual(self.engine._receiver_source_bssid("esp-1"), AP_B)
        new_link_id = self.engine._measurement_link_id(
            "esp-1", AP_B, "csi", changed["source_context_id"])
        self.assertNotEqual(old_link_id, new_link_id)

    def test_reconnect_requests_metadata_and_quarantines_transition_sample(self):
        self.publish("esp-1", {
            "filter_mac": AP_A,
            "effective_filter_mac": AP_A,
            "wifi_bssid": AP_A,
            "connected_bssid": AP_A,
            "channel": 6,
        })
        observation = lambda connected: type("Observation", (), {
            "measurements": [{
                "node_id": 7, "connected": connected,
            }]
        })()
        self.engine._request_metadata_for_csi_reconnect(observation(True))
        lost = self.engine._request_metadata_for_csi_reconnect(
            observation(False))
        resumed = self.engine._request_metadata_for_csi_reconnect(
            observation(True))
        self.assertEqual(lost, {"esp-1"})
        self.assertEqual(resumed, {"esp-1"})
        self.assertIn("esp-1", self.engine._receiver_metadata_transition_pending)

        state = {
            "status": "fresh",
            "last_success_at": 2.0,
            "last_attempt_at": 2.0,
            "last_error": "",
            "metadata": {
                "node_id": 7,
                "filter_mac": AP_A,
                "effective_filter_mac": AP_B,
                "wifi_bssid": AP_A,
                "connected_bssid": AP_A,
                "channel": 6,
            },
            "reported_fields": [
                "node_id", "filter_mac", "effective_filter_mac",
                "wifi_bssid", "connected_bssid", "channel",
            ],
            "invalid_fields": [],
        }
        with self.engine._receiver_metadata_poller._lock:
            self.engine._receiver_metadata_poller._states["esp-1"] = state
        self.engine._metadata_updates.put(("esp-1", state))
        self.engine._apply_receiver_metadata_updates()
        self.assertNotIn(
            "esp-1", self.engine._receiver_metadata_transition_pending)
        self.assertEqual(self.engine._receiver_source_bssid("esp-1"), AP_B)

    def test_channel_change_separates_fingerprint_path_signature(self):
        first = self.publish("esp-1", {
            "filter_mac": AP_A,
            "effective_filter_mac": AP_A,
            "wifi_bssid": AP_A,
            "connected_bssid": AP_A,
            "channel": 6,
        })
        manager = self.engine.fingerprint_manager
        manager.update_receiver_sources(
            self.engine._fingerprint_receiver_sources())
        old_signature = manager._paths[
            ("esp-1", AP_A, "csi")]["path_signature"]
        rssi_path = ("esp-1", AP_A, "rssi")
        csi_path = ("esp-1", AP_A, "csi")
        feature = (*rssi_path, "rssi_dbm")
        manager._rssi_windows[rssi_path] = [(1.0, -60.0)] * 5
        manager._path_frequencies[csi_path] = 2437
        manager._last_values[feature] = -60.0
        manager._last_times[feature] = 1.0

        self.publish("esp-1", {
            "filter_mac": AP_A,
            "effective_filter_mac": AP_A,
            "wifi_bssid": AP_A,
            "connected_bssid": AP_A,
            "channel": 11,
        })
        manager.update_receiver_sources(
            self.engine._fingerprint_receiver_sources())
        self.assertNotIn(rssi_path, manager._rssi_windows)
        self.assertNotIn(csi_path, manager._path_frequencies)
        self.assertNotIn(feature, manager._last_values)
        transition_path = manager._paths[("esp-1", None, "csi")]
        self.assertNotEqual(old_signature, transition_path["path_signature"])
        self.confirm_pending_transition(
            "esp-1", self.engine._receiver_metadata_state("esp-1"))
        manager.update_receiver_sources(
            self.engine._fingerprint_receiver_sources())
        new_signature = manager._paths[
            ("esp-1", AP_A, "csi")]["path_signature"]
        self.assertNotEqual(old_signature, new_signature)

    def test_unchanged_metadata_does_not_rebuild_fingerprint_models(self):
        self.publish("esp-1", {
            "filter_mac": AP_A,
            "effective_filter_mac": AP_A,
            "wifi_bssid": AP_A,
            "connected_bssid": AP_A,
            "channel": 6,
        })
        manager = self.engine.fingerprint_manager
        sources = self.engine._fingerprint_receiver_sources()
        with mock.patch.object(
                manager, "_rebuild_locked",
                wraps=manager._rebuild_locked) as rebuild:
            manager.update_receiver_sources(sources)
        rebuild.assert_not_called()

    def test_reconnect_without_management_endpoint_never_waits_for_metadata(self):
        receiver = self.engine._receiver_by_id["esp-1"]
        receiver.pop("management_address", None)
        with mock.patch.object(
                self.engine._receiver_metadata_poller,
                "request_refresh") as request_refresh:
            disconnected = SimpleNamespace(measurements=[{
                "node_id": 7, "connected": False,
            }])
            transitioned = self.engine._request_metadata_for_csi_reconnect(
                disconnected)
            self.assertEqual(transitioned, set())
            self.assertNotIn(
                "esp-1", self.engine._receiver_metadata_transition_pending)

            reconnected = SimpleNamespace(measurements=[{
                "node_id": 7, "connected": True,
            }])
            transitioned = self.engine._request_metadata_for_csi_reconnect(
                reconnected)
            self.assertEqual(transitioned, set())
            self.assertNotIn(
                "esp-1", self.engine._receiver_metadata_transition_pending)
            request_refresh.assert_not_called()

    def test_legacy_fingerprint_signature_rows_are_retained_as_stale(self):
        with tempfile.TemporaryDirectory() as td:
            store = Store(f"{td}/legacy-fingerprints.db")
            try:
                manager = FingerprintManager(store)
                manager.update_topology(topology(1))
                self.publish("esp-1", {
                    "filter_mac": AP_A,
                    "effective_filter_mac": AP_A,
                    "wifi_bssid": AP_A,
                    "connected_bssid": AP_A,
                    "channel": 6,
                })
                manager.update_receiver_sources(
                    self.engine._fingerprint_receiver_sources())
                now = time.time()
                session_id = "legacy-signature-session"
                store.start_fingerprint_session(
                    session_id, "Test room C", "MOTION", now - 120)
                store.log_fingerprint_features(session_id, [{
                    "ts": now - 60,
                    "receiver_id": "esp-1",
                    "transmitter_bssid": AP_A,
                    "measurement_type": "csi",
                    "feature_name": "motion_score",
                    "value": 0.4,
                    "path_signature": "legacy-signature",
                    "path_signature_version": 1,
                }])
                store.finish_fingerprint_session(session_id, now)

                manager.update_topology(topology(1))
                path = manager.snapshot()["paths"]
                current = next(
                    item for item in path
                    if item["receiver_id"] == "esp-1" and
                    item["transmitter_bssid"] == AP_A and
                    item["measurement_type"] == "csi")
                self.assertEqual(current["status"], "Stale")
                self.assertIn("version 1", current["reason"])
                self.assertEqual(
                    len(store.fingerprint_feature_rows()), 1)
            finally:
                store.close()

    def test_stale_metadata_keeps_processing_on_separate_unknown_route(self):
        self.engine.set_receiver_measurements("esp-1", True, True)
        fresh = self.publish("esp-1", {
            "filter_mac": AP_A,
            "effective_filter_mac": AP_A,
            "wifi_bssid": AP_A,
            "connected_bssid": AP_A,
            "channel": 6,
        })
        self.assertEqual(self.engine._receiver_source_bssid("esp-1"), AP_A)
        stale = self.publish("esp-1", {
            "filter_mac": AP_A,
            "effective_filter_mac": AP_A,
            "wifi_bssid": AP_A,
            "connected_bssid": AP_A,
            "channel": 6,
        }, status="stale")
        self.assertEqual(stale["metadata_freshness"], "stale")
        self.assertIsNone(self.engine._receiver_source_bssid("esp-1"))

        self.engine._csi_score_value = lambda _health: 0.42
        observation = type("Observation", (), {
            "measurements": [{
                "node_id": 7,
                "connected": True,
                "fresh": True,
                "calibrated": True,
                "sample_time": None,
                "sample_age": 0.1,
                "signal_quality": 0.8,
            }]
        })()
        rows = self.engine._persist_csi_signals(observation, 10.0)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["value"], 0.42)
        self.assertIsNone(rows[0]["bssid"])
        self.assertEqual(rows[0]["source_metadata_freshness"], "stale")
        self.assertNotEqual(
            rows[0]["link_id"],
            self.engine._measurement_link_id(
                "esp-1", AP_A, "csi", fresh["source_context_id"]))

        rssi_observation = type("Observation", (), {
            "measurements": [{
                "node_id": 7,
                "connected": True,
                "fresh": True,
                "calibrated": False,
                "sample_time": 20.0,
                "sample_age": 0.1,
                "rssi_dbm": -55,
                "signal_quality": 0.7,
            }]
        })()
        rssi_rows = self.engine._persist_receiver_rssi_signals(
            rssi_observation, 20.0)
        self.assertEqual(len(rssi_rows), 1)
        self.assertIsNone(rssi_rows[0]["bssid"])
        self.assertEqual(rssi_rows[0]["source_metadata_freshness"], "stale")

    def test_unknown_source_measurements_can_be_stored_without_ap_claim(self):
        self.publish("esp-1", {
            "filter_mac": AP_A,
            "effective_filter_mac": UNKNOWN,
            "wifi_bssid": AP_A,
            "connected_bssid": AP_A,
            "channel": 6,
        })
        self.confirm_pending_transition(
            "esp-1", self.engine._receiver_metadata_state("esp-1"))
        self.engine._csi_score_value = lambda _health: 0.37
        observation = type("Observation", (), {
            "measurements": [{
                "node_id": 7,
                "connected": True,
                "fresh": True,
                "calibrated": True,
                "sample_time": None,
                "sample_age": 0.1,
                "signal_quality": 0.7,
                "subcarriers": 32,
            }]
        })()
        rows = self.engine._persist_csi_signals(observation, 10.0)
        self.assertEqual(rows[0]["bssid"], UNKNOWN)
        self.assertEqual(
            rows[0]["attribution_level"], "effective_monitored_source")
        self.assertIsNone(rows[0]["access_point_id"])
        with tempfile.TemporaryDirectory() as directory:
            store = Store(directory + "/history.db")
            self.assertEqual(store.log_signal_measurements(
                rows, self.engine._authorized_measurement_routes()), 1)
            stored = store.signal_history(0, 20)
            self.assertEqual(stored[0]["bssid"], UNKNOWN)
            self.assertEqual(
                stored[0]["attribution_level"],
                "effective_monitored_source")
            store.close()

    def test_esp_rssi_raw_history_is_saved_before_baseline_exists(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(f"{directory}/history.db")
            self.engine.store = store
            try:
                self.engine._mode_preference = "rssi"
                self.engine.set_receiver_measurements(
                    "esp-1", rssi_enabled=True, csi_enabled=True)
                self.publish("esp-1", {
                    "filter_mac": AP_A,
                    "effective_filter_mac": AP_A,
                    "channel": 6,
                })

                class NoBaselineProcessor:
                    noise_floor = 0.0
                    stats = SimpleNamespace(
                        samples=0, baseline=None, energy=0.0)

                    def push(self, *_args, **_kwargs):
                        pass

                self.engine._receiver_rssi_processors[
                    "esp-1"] = NoBaselineProcessor()
                sample_time = time.monotonic()
                wall_now = 1000.0
                observation = type("Observation", (), {
                    "measurements": [{
                        "node_id": 7,
                        "connected": True,
                        "fresh": True,
                        "sample_time": sample_time,
                        "rssi_dbm": -61,
                        "noise_floor_dbm": -96,
                        "signal_quality": 0.8,
                    }]
                })()
                rows = self.engine._persist_receiver_rssi_signals(
                    observation, wall_now)

                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["metric"], "raw_rssi_dbm")
                self.assertIsNone(rows[0]["value"])
                self.assertIsNone(rows[0]["rssi_baseline_dbm"])
                self.assertEqual(rows[0]["rssi_dbm"], -61)
                history = store.signal_history(
                    wall_now - 1, wall_now + 1, points=20)
                self.assertEqual(len(history), 1)
                self.assertEqual(history[0]["attribution_level"],
                                 "effective_monitored_source")
                self.assertEqual(history[0]["bssid"], AP_A)
                self.assertEqual(history[0]["metric"], "raw_rssi_dbm")
                self.assertEqual(history[0]["mean_rssi_dbm"], -61)
                self.assertIsNone(history[0]["mean_rssi_baseline_dbm"])
            finally:
                store.close()
                self.engine.store = None

    def test_management_address_inference_is_single_ipv4_32_only(self):
        self.assertEqual(management_address({
            "allowed_sources": ["192.0.2.99/32"],
        }), "192.0.2.99")
        self.assertIsNone(management_address({
            "allowed_sources": ["192.0.2.0/24"],
        }))
        self.assertIsNone(management_address({
            "allowed_sources": ["192.0.2.99/32", "198.51.100.99/32"],
        }))


class ReceiverMetadataPollerTests(unittest.TestCase):
    RECEIVER = {
        "id": "esp",
        "type": "esp32_csi",
        "node_id": 7,
        "management_address": "192.0.2.10",
    }

    @staticmethod
    def response(values):
        return io.BytesIO(json.dumps(values).encode("utf-8"))

    def test_poll_url_timeout_freshness_and_recovery(self):
        calls = []
        responses = [
            self.response({
                "node_id": 7,
                "filter_mac": AP_A,
                "effective_filter_mac": AP_B,
                "channel": 6,
            }),
            urllib.error.URLError("offline"),
            self.response({
                "node_id": 7,
                "filter_mac": AP_A,
                "effective_filter_mac": None,
                "channel": 11,
            }),
        ]

        def opener(request, timeout):
            calls.append((request.full_url, timeout))
            response = responses.pop(0)
            if isinstance(response, Exception):
                raise response
            return response

        poller = ReceiverMetadataPoller(
            [self.RECEIVER], interval=30, timeout=1.25, opener=opener)
        poller._poll("esp", self.RECEIVER)
        first = poller.snapshot("esp")
        self.assertEqual(first["status"], "fresh")
        self.assertEqual(first["metadata"]["effective_filter_mac"], AP_B)

        poller._poll("esp", self.RECEIVER)
        stale = poller.snapshot("esp")
        self.assertEqual(stale["status"], "stale")
        self.assertEqual(stale["metadata"]["effective_filter_mac"], AP_B)

        poller._poll("esp", self.RECEIVER)
        recovered = poller.snapshot("esp")
        self.assertEqual(recovered["status"], "fresh")
        self.assertIsNone(recovered["metadata"]["effective_filter_mac"])
        self.assertEqual(calls[0], (
            "http://192.0.2.10:8032/ota/status", 1.25))

    def test_legacy_node_id_is_not_required_to_match_runtime_status(self):
        def opener(_request, timeout):
            self.assertGreater(timeout, 0)
            return self.response({"node_id": 8, "effective_filter_mac": AP_A})

        poller = ReceiverMetadataPoller(
            [self.RECEIVER], opener=opener)
        poller._poll("esp", self.RECEIVER)
        state = poller.snapshot("esp")
        self.assertEqual(state["status"], "fresh")
        self.assertEqual(state["metadata"]["node_id"], 8)

    def test_missing_management_address_is_explicit_and_never_polled(self):
        def opener(_request, timeout):
            self.fail("unconfigured receiver must not make an HTTP request")

        receiver = {**self.RECEIVER}
        receiver.pop("management_address")
        poller = ReceiverMetadataPoller([receiver], opener=opener)
        poller._poll("esp", receiver)
        state = poller.snapshot("esp")
        self.assertEqual(state["status"], "unavailable")
        self.assertEqual(state["last_error"], "not_configured")

    def test_parser_distinguishes_absent_from_null_effective_filter(self):
        disabled = parse_status_document({
            "node_id": 7, "effective_filter_mac": None,
        }, 7)
        absent = parse_status_document({"node_id": 7}, 7)
        self.assertIn("effective_filter_mac", disabled["reported_fields"])
        self.assertNotIn("effective_filter_mac", absent["reported_fields"])
        self.assertIsNone(disabled["metadata"]["effective_filter_mac"])
        self.assertNotIn("effective_filter_mac", absent["metadata"])


if __name__ == "__main__":
    unittest.main()
