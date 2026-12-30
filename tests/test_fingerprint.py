import tempfile
import unittest
from pathlib import Path

from ravenscope.capture.base import ReceiverMeasurement
from ravenscope.fingerprint import FingerprintManager
from ravenscope.store import Store


BSSID = "02:00:00:00:00:01"


def topology(receiver_ids=("receiver-a",), locations=None):
    locations = locations or {}
    receivers = []
    links = []
    for index, receiver_id in enumerate(receiver_ids):
        receivers.append({
            "id": receiver_id,
            "name": receiver_id,
            "type": "linux_wifi",
            "interface": f"wlan{index}",
            "location": locations.get(receiver_id, f"position-{index}"),
        })
        links.append({
            "id": f"link-{receiver_id}",
            "receiver": receiver_id,
            "measurement": "rssi",
            "enabled": True,
        })
    return {
        "access_points": [{
            "id": "ap-one", "name": "AP one", "location": "Hall",
            "bssids": [BSSID],
        }],
        "receivers": receivers,
        "sensing_links": links,
    }


def measurement(receiver_id, ts, value, signal_type="rssi",
                frequency_mhz=None):
    row = {
        "receiver_id": receiver_id,
        "bssid": BSSID,
        "signal_type": signal_type,
        "ts": ts,
        "value": value,
        "quality": 0.8,
        "connected": True,
        "fresh": True,
    }
    if signal_type == "csi":
        row["bssid"] = None
    if frequency_mhz is not None:
        row["frequency_mhz"] = frequency_mhz
    return row


class FingerprintLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(str(Path(self.temp.name) / "fingerprints.db"))
        self.manager = FingerprintManager(self.store)
        self.manager.update_topology(topology())

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def capture(self, room_id, activity, start, values, receiver_id="receiver-a",
                duration=None):
        self.manager.start_session(room_id, activity, now=start)
        for index, value in enumerate(values):
            ts = start + index
            self.manager.observe(
                [measurement(receiver_id, ts, value)], now=ts)
        end = start + (duration if duration is not None else len(values))
        return self.manager.stop_session(now=end)

    def train_two_rooms(self):
        self.capture("whole-home", "EMPTY", 1000,
                     [-70.0] * 35, duration=35)
        movement_a = [-60.0, -50.0] * 33
        movement_b = [-70.0, -68.0] * 33
        self.capture("Test room B", "MOTION", 1100, movement_a)
        self.capture("Test room B", "MOTION", 1200, movement_a)
        self.capture("Test room A", "MOTION", 1300, movement_b)
        self.capture("Test room A", "MOTION", 1400, movement_b)

    def capture_two_receivers(self, room_id, activity, start, values_a,
                              values_b, duration):
        self.manager.start_session(room_id, activity, now=start)
        for index, (value_a, value_b) in enumerate(zip(values_a, values_b)):
            ts = start + index
            self.manager.observe([
                measurement("receiver-a", ts, value_a),
                measurement("receiver-b", ts + 0.1, value_b),
            ], now=ts + 0.1)
        return self.manager.stop_session(now=start + duration)

    def train_two_receivers(self):
        self.manager.update_topology(topology(
            ("receiver-a", "receiver-b")))
        self.capture_two_receivers(
            "whole-home", "EMPTY", 1000, [-70.0] * 35, [-70.0] * 35, 35)
        movement_a = [-60.0, -50.0] * 33
        movement_b = [-70.0, -68.0] * 33
        movement_c = [-65.0, -55.0] * 33
        movement_d = [-45.0, -40.0] * 33
        self.capture_two_receivers(
            "Test room B", "MOTION", 1100,
            movement_a, movement_c, 66)
        self.capture_two_receivers(
            "Test room B", "MOTION", 1200,
            movement_a, movement_c, 66)
        self.capture_two_receivers(
            "Test room A", "MOTION", 1300,
            movement_b, movement_d, 66)
        self.capture_two_receivers(
            "Test room A", "MOTION", 1400,
            movement_b, movement_d, 66)

    def test_labeled_sessions_validate_room_path_without_using_runtime_labels(self):
        self.train_two_rooms()
        status = self.manager.snapshot()
        self.assertEqual(status["status"], "Calibrated")
        self.assertEqual(status["rooms"], ["Test room A", "Test room B"])
        self.assertEqual(
            {room["room_id"]: room["status"]
             for room in status["room_fingerprints"]},
            {"Test room A": "fingerprinted", "Test room B": "fingerprinted"})
        self.assertTrue(all(
            room["validated_path_count"] == 1
            for room in status["room_fingerprints"]))
        result = self.manager.observe(
            [measurement("receiver-a", 1465 + index, value)
             for index, value in enumerate([-60.0, -50.0] * 5)],
            now=1474)
        self.assertEqual(result["decision"], "localized")
        self.assertEqual(result["room_id"], "Test room B")
        self.assertEqual(result["runtime_path_count"], 1)

    def test_room_status_does_not_call_live_or_empty_data_a_fingerprint(self):
        initial = self.manager.snapshot()
        self.assertEqual(initial["rooms"], [])
        self.assertEqual(initial["room_fingerprints"], [])

        self.capture("whole-home", "EMPTY", 1000, [-70.0] * 35, duration=35)
        baseline_only = self.manager.snapshot()
        self.assertEqual(baseline_only["rooms"], [])
        self.assertEqual(baseline_only["room_fingerprints"], [])

    def test_adding_receiver_preserves_validated_subset_and_history(self):
        self.train_two_rooms()
        before = len(self.store.fingerprint_feature_rows())
        self.manager.update_topology(topology(
            ("receiver-a", "receiver-b")))
        status = self.manager.snapshot()
        self.assertEqual(status["status"], "Partially Calibrated")
        self.assertEqual(status["validated_path_count"], 1)
        self.assertTrue(any(
            row["receiver_id"] == "receiver-b" and
            row["status"] == "Needs Calibration"
            for row in status["paths"]))
        self.assertEqual(len(self.store.fingerprint_feature_rows()), before)

    def test_moving_receiver_marks_path_stale_without_deleting_sessions(self):
        self.train_two_rooms()
        before = len(self.store.fingerprint_feature_rows())
        self.manager.update_topology(topology(
            locations={"receiver-a": "new-position"}))
        status = self.manager.snapshot()
        self.assertEqual(status["status"], "Stale")
        self.assertEqual(status["paths"][0]["status"], "Stale")
        self.assertEqual(len(self.store.fingerprint_feature_rows()), before)
        self.assertEqual(
            self.store.fingerprint_sessions()[-1]["status"], "complete")

    def test_multi_receiver_fusion_requires_fresh_same_window_observations(self):
        self.train_two_receivers()
        self.assertEqual(self.manager.snapshot()["validated_path_count"], 2)

        now = 1470.0
        fused_rows = []
        for index in range(5):
            ts = now - 0.5 + index * 0.1
            fused_rows.extend([
                measurement("receiver-a", ts, -55.0),
                measurement("receiver-b", ts + 0.1, -60.0),
            ])
        fused = self.manager.observe(fused_rows, now=now)
        self.assertEqual(fused["runtime_path_count"], 2)
        self.assertEqual(fused["path_coverage"], 1.0)
        self.assertAlmostEqual(fused["timestamp_skew_seconds"], 0.1)

        split_rows = []
        for index in range(5):
            split_rows.extend([
                measurement("receiver-a", now + index * 0.2, -55.0),
                measurement("receiver-b", now + 3.0 + index * 0.2, -60.0),
            ])
        split = self.manager.observe(split_rows, now=now + 4.0)
        self.assertEqual(split["runtime_path_count"], 1)
        self.assertEqual(split["path_coverage"], 0.5)
        self.assertEqual(split["timestamp_skew_seconds"], 0.0)
        self.assertEqual(len(split["runtime_paths"]), 1)

    def test_feature_timestamps_retain_precision_and_completed_rows_are_immutable(self):
        timestamp = 1700.123456
        session_id = "immutable-session"
        self.store.start_fingerprint_session(
            session_id, "Test room B", "MOTION", timestamp - 60)
        feature = {
            "ts": timestamp,
            "receiver_id": "receiver-a",
            "transmitter_bssid": BSSID,
            "measurement_type": "rssi",
            "feature_name": "rssi_dbm",
            "value": -61.0,
            "path_signature": "signature",
        }
        self.assertEqual(
            self.store.log_fingerprint_features(session_id, [feature]), 1)
        self.assertTrue(self.store.finish_fingerprint_session(
            session_id, timestamp))
        self.assertEqual(
            self.store.log_fingerprint_features(session_id, [dict(
                feature, value=-20.0)]), 0)
        rows = [
            row for row in self.store.fingerprint_feature_rows()
            if row["session_id"] == session_id
        ]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["ts"], timestamp)
        self.assertEqual(rows[0]["value"], -61.0)

    def test_incomplete_motion_session_is_preserved_but_not_promoted(self):
        result = self.capture(
            "Test room B", "MOTION", 1000, [-60.0] * 20, duration=20)
        self.assertEqual(result["last_session"]["status"], "incomplete")
        self.assertEqual(
            self.store.fingerprint_sessions()[0]["status"], "incomplete")
        self.assertEqual(self.manager.snapshot()["status"], "Needs Calibration")
        fingerprint = self.manager.snapshot()
        self.assertEqual(fingerprint["rooms"], [])
        self.assertEqual(fingerprint["room_fingerprints"][0]["room_id"],
                         "Test room B")
        self.assertEqual(
            fingerprint["room_fingerprints"][0]["status"], "training")
        self.assertEqual(
            fingerprint["room_fingerprints"][0]["completed_sessions"], 0)

    def test_room_reset_removes_only_that_rooms_sessions_and_features(self):
        self.train_two_rooms()
        before = self.store.fingerprint_feature_rows()
        self.assertTrue(before)

        result = self.manager.reset_room("Test room B")

        self.assertEqual(result["last_reset"], {
            "room_id": "Test room B",
            "sessions_removed": 2,
            "features_removed": sum(
                row["room_id"] == "Test room B" for row in before),
        })
        sessions = self.store.fingerprint_sessions()
        self.assertEqual(
            {row["room_id"] for row in sessions},
            {"whole-home", "Test room A"})
        self.assertTrue(all(
            row["room_id"] != "Test room B"
            for row in self.store.fingerprint_feature_rows()))
        self.assertEqual(result["status"], "Needs Calibration")

    def test_room_reset_rejects_active_capture_for_that_room(self):
        self.manager.start_session(
            "Test room B", "MOTION", now=1000)

        with self.assertRaisesRegex(ValueError, "stop the active capture"):
            self.manager.reset_room("Test room B")

        self.assertEqual(
            self.manager.snapshot()["active_session"]["room_id"],
            "Test room B")
        self.assertEqual(len(self.store.fingerprint_sessions()), 1)

    def test_csi_frequency_switch_marks_stale_and_reuses_prior_frequency_training(self):
        self.manager.update_topology({
            "access_points": [],
            "receivers": [{
                "id": "esp-csi", "name": "CSI receiver",
                "type": "esp32_csi", "node_id": 7,
                "location": "Hall",
            }],
            "sensing_links": [{
                "id": "csi-link", "receiver": "esp-csi",
                "measurement": "csi", "enabled": True,
            }],
        })

        def capture_csi(room, activity, start, values, frequency, duration):
            self.manager.start_session(room, activity, now=start)
            for index, value in enumerate(values):
                timestamp = start + index
                self.manager.observe([measurement(
                    "esp-csi", timestamp, value, signal_type="csi",
                    frequency_mhz=frequency)], now=timestamp,
                    measurement_types={"csi"})
            return self.manager.stop_session(now=start + duration)

        capture_csi(
            "whole-home", "EMPTY", 1000, [0.05] * 35, 5180, 35)
        room_a = [0.2, 0.25] * 33
        room_b = [0.7, 0.75] * 33
        capture_csi("Test room B", "MOTION", 1100, room_a, 5180, 66)
        capture_csi("Test room B", "MOTION", 1200, room_a, 5180, 66)
        capture_csi("Test room A", "MOTION", 1300, room_b, 5180, 66)
        capture_csi("Test room A", "MOTION", 1400, room_b, 5180, 66)
        self.assertEqual(self.manager.snapshot()["status"], "Calibrated")

        changed = self.manager.observe([measurement(
            "esp-csi", 1470, None, signal_type="csi",
            frequency_mhz=5200)], now=1470, measurement_types={"csi"})
        self.assertEqual(changed["paths"][0]["status"], "Stale")
        self.assertEqual(changed["paths"][0]["frequency_mhz"], 5200)

        returned = self.manager.observe([measurement(
            "esp-csi", 1471, 0.2, signal_type="csi",
            frequency_mhz=5180)], now=1471, measurement_types={"csi"})
        self.assertEqual(returned["paths"][0]["status"], "Calibrated")
        self.assertEqual(returned["paths"][0]["frequency_mhz"], 5180)

    def test_esp32_receiver_rssi_fingerprint_keeps_raw_score_and_identity_separate(self):
        self.manager.update_topology({
            "access_points": [],
            "receivers": [{
                "id": "esp-rx", "name": "ESP receiver",
                "type": "esp32_csi", "node_id": 7, "location": "Hall",
            }],
            "sensing_links": [{
                "id": "esp-csi", "receiver": "esp-rx",
                "measurement": "csi", "enabled": True,
            }],
        })
        self.assertIn(("esp-rx", None, "csi"), self.manager._paths)
        self.assertIn(("esp-rx", None, "rssi"), self.manager._paths)
        self.assertIsNone(
            self.manager._paths[("esp-rx", None, "rssi")]["transmitter_bssid"])
        self.assertIsNone(
            self.manager._paths[("esp-rx", None, "rssi")]["access_point_id"])

        measurement_row = {
            "receiver_id": "esp-rx",
            "bssid": None,
            "signal_type": "rssi",
            "metric": "motion_score",
            "ts": 1800.0,
            "value": 0.73,
            "rssi_dbm": -58,
            "rssi_baseline_dbm": -64.0,
            "rssi_deviation_db": 6.0,
            "quality": 0.8,
            "connected": True,
            "fresh": True,
        }
        parsed = ReceiverMeasurement.from_mapping(measurement_row)
        self.assertIsNone(parsed.transmitter_bssid)
        self.assertEqual(parsed.features["rssi_dbm"], -58)
        self.assertEqual(parsed.features["motion_score"], 0.73)
        self.assertEqual(parsed.features["rssi_baseline"], -64.0)
        self.assertEqual(parsed.features["rssi_deviation_db"], 6.0)

        self.manager.start_session("Hall", "MOTION", now=1800.0)
        for index in range(61):
            row = dict(measurement_row, ts=1800.0 + index)
            self.manager.observe(
                [row], now=1800.0 + index, measurement_types={"rssi"})
        self.manager.stop_session(now=1861.0)
        rows = self.store.fingerprint_feature_rows()
        features = {row["feature_name"]: row["value"] for row in rows}
        self.assertEqual(features["rssi_dbm"], -58)
        self.assertEqual(features["motion_score"], 0.73)
        self.assertEqual(features["rssi_baseline"], -64.0)
        self.assertEqual(features["rssi_deviation_db"], 6.0)
        self.assertEqual({row["transmitter_bssid"] for row in rows}, {""})

    def test_selected_technology_filters_paths_and_keeps_receiver_csi_unattributed(self):
        configured = topology()
        configured["sensing_links"].append({
            "id": "csi-link",
            "receiver": "receiver-a",
            "measurement": "csi",
            "enabled": True,
        })
        manager = FingerprintManager(self.store)
        manager.update_topology(configured)
        csi_paths = [
            path for path in manager._paths.values()
            if path["measurement_type"] == "csi"
        ]
        self.assertEqual(len(csi_paths), 1)
        self.assertIsNone(csi_paths[0]["transmitter_bssid"])
        rssi = measurement("receiver-a", 1500, -60.0)
        csi = {
            "receiver_id": "receiver-a",
            "signal_type": "csi",
            "timestamp": 1500,
            "value": 0.4,
            "quality": 0.8,
            "connected": True,
            "fresh": True,
        }

        csi_snapshot = manager.observe(
            [rssi, csi], now=1500, measurement_types={"csi"})
        self.assertEqual(
            {path["measurement_type"] for path in csi_snapshot["paths"]},
            {"csi"})
        self.assertEqual(len(csi_snapshot["paths"]), 1)
        self.assertIsNone(csi_snapshot["paths"][0]["transmitter_bssid"])
        self.assertEqual(csi_snapshot["runtime_path_count"], 0)

        rssi_snapshot = manager.observe(
            [rssi, csi], now=1500, measurement_types={"rssi"})
        self.assertEqual(
            {path["measurement_type"] for path in rssi_snapshot["paths"]},
            {"rssi"})
        self.assertEqual(
            rssi_snapshot["paths"][0]["transmitter_bssid"], BSSID)

        no_technology = manager.observe(
            [rssi, csi], now=1500, measurement_types=set())
        self.assertEqual(no_technology["paths"], [])
        self.assertEqual(no_technology["status"], "No active sensing technology")


if __name__ == "__main__":
    unittest.main()
