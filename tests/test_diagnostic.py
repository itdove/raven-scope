import unittest
from urllib.request import Request

from ravenscope.diagnostic import (
    _HttpOnlyRedirectHandler, _validate_state_api_url, diagnostic_record,
)


class DiagnosticCaptureTests(unittest.TestCase):
    def test_state_api_url_allows_only_http_and_https(self):
        self.assertEqual(
            _validate_state_api_url("http://127.0.0.1:8731/api/state"),
            "http://127.0.0.1:8731/api/state")
        self.assertEqual(
            _validate_state_api_url("https://example.test/api/state"),
            "https://example.test/api/state")
        for url in (
                "file:///etc/passwd", "ftp://example.test/state",
                "http:///missing-host"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                _validate_state_api_url(url)

    def test_http_redirects_cannot_change_to_an_unsupported_scheme(self):
        handler = _HttpOnlyRedirectHandler()
        request = Request("https://example.test/api/state")
        redirected = handler.redirect_request(
            request, None, 302, "Found", {}, "/api/next")
        self.assertEqual(redirected.full_url, "https://example.test/api/next")

        with self.assertRaises(ValueError):
            handler.redirect_request(
                request, None, 302, "Found", {}, "file:///etc/passwd")

    def test_record_preserves_source_units_and_enriches_per_path_energy(self):
        snapshot = {
            "ts": 100.0,
            "state": "MOTION",
            "energy": 0.4,
            "sensing_mode": "rssi",
            "active_technology": "rssi",
            "motion_thresholds": {
                "effective_motion_enter": 0.32,
                "effective_technology": "rssi",
                "effective_thresholds": {
                    "still_enter": 0.10,
                    "motion_enter": 0.32,
                    "active_enter": 0.64,
                },
                "active_technology": "rssi",
            },
            "mode_status": "ready",
            "unit": "pseudo-dBm (NetworkManager SIGNAL %)",
            "sensing_links": [{
                "id": "receiver-rssi", "receiver": "receiver",
                "measurement": "rssi", "enabled": True,
            }],
            "receivers": [],
            "access_points": [{
                "id": "ap", "name": "AP", "bssids": ["AA:BB:CC:DD:EE:FF"],
            }],
            "links": [{
                "physical_ap": "AP", "band": "5 GHz", "energy": 0.31,
                "coherence": 0.45, "reliable": True, "sample_age": 0.2,
            }],
            "sensing_measurements": [{
                "signal_type": "rssi",
                "receiver_id": "receiver",
                "bssid": "AA:BB:CC:DD:EE:FF",
                "access_point_id": "ap",
                "access_point_name": "AP",
                "band": "5 GHz",
                "ts": 99.8,
                "sample_age": 0.2,
                "value": -61.0,
                "baseline": -63.5,
                "unit": "pseudo-dBm (NetworkManager SIGNAL %)",
                "fresh": True,
                "freshness": "fresh",
                "connected": True,
            }],
        }
        record = diagnostic_record(snapshot, "EMPTY", 100.0, 100.1)
        measurement = record["measurements"][0]

        self.assertEqual(measurement["rssi"], -61.0)
        self.assertEqual(measurement["baseline"], -63.5)
        self.assertEqual(measurement["adaptive_baseline"], -63.5)
        self.assertEqual(measurement["session_reference_baseline"], -63.5)
        self.assertEqual(measurement["deviation"], 2.5)
        self.assertEqual(
            measurement["unit"], "pseudo-dBm (NetworkManager SIGNAL %)")
        self.assertEqual(measurement["deviation_unit"], "pseudo-dB")
        self.assertEqual(measurement["motion_energy"], 0.31)
        self.assertEqual(measurement["source_observation_ts"], 99.8)
        self.assertEqual(measurement["reported_source_age_seconds"], 0.2)
        self.assertEqual(record["active_technology"], "rssi")
        self.assertEqual(
            record["motion_thresholds"]["effective_motion_enter"], 0.32)
        self.assertEqual(
            record["motion_thresholds"]["effective_thresholds"],
            {"still_enter": 0.10, "motion_enter": 0.32,
             "active_enter": 0.64})
        self.assertEqual(record["missing_paths"], [])

    def test_missing_and_nonfresh_paths_are_reported_separately(self):
        snapshot = {
            "state": "UNKNOWN",
            "sensing_links": [{
                "receiver": "rx", "measurement": "rssi", "enabled": True,
            }],
            "access_points": [{
                "name": "AP",
                "bssids": ["AA:BB:CC:DD:EE:01", "AA:BB:CC:DD:EE:02"],
            }],
            "sensing_measurements": [{
                "signal_type": "rssi",
                "receiver_id": "rx",
                "bssid": "AA:BB:CC:DD:EE:01",
                "fresh": False,
                "freshness": "stale",
                "connected": True,
            }],
        }
        record = diagnostic_record(snapshot, "EMPTY", 10.0, 10.1)

        self.assertEqual(len(record["missing_paths"]), 1)
        self.assertEqual(len(record["nonfresh_paths"]), 1)
        self.assertEqual(len(record["unavailable_paths"]), 1)

    def test_baseline_changes_and_source_gaps_are_tracked(self):
        snapshot = {
            "sensing_measurements": [{
                "signal_type": "rssi",
                "receiver_id": "rx",
                "bssid": "AA:BB:CC:DD:EE:01",
                "ts": 12.0,
                "value": -60.0,
                "baseline": -65.0,
                "fresh": True,
                "freshness": "fresh",
                "connected": True,
            }],
        }
        baselines = {"rx|AA:BB:CC:DD:EE:01": -66.0}
        fresh = {"rx|AA:BB:CC:DD:EE:01": 10.0}
        record = diagnostic_record(
            snapshot, "MOTION", 12.0, 12.1, baselines, fresh, 1.2)
        measurement = record["measurements"][0]

        self.assertEqual(measurement["baseline_delta"], 1.0)
        self.assertEqual(measurement["source_gap_seconds"], 2.0)
        self.assertTrue(measurement["gap_detected"])
        self.assertEqual(measurement["session_reference_baseline"], -65.0)

    def test_repeated_api_poll_is_not_counted_as_another_fresh_observation(self):
        snapshot = {
            "ts": 12.0,
            "sensing_measurements": [{
                "signal_type": "rssi",
                "receiver_id": "rx",
                "bssid": "AA:BB:CC:DD:EE:01",
                "ts": 12.0,
                "value": -60.0,
                "baseline": -65.0,
                "fresh": True,
                "freshness": "fresh",
                "connected": True,
            }],
        }
        fresh = {}
        references = {}
        first = diagnostic_record(
            snapshot, "EMPTY", 12.0, 12.1, previous_fresh=fresh,
            reference_baselines=references)
        second = diagnostic_record(
            snapshot, "EMPTY", 12.2, 12.3, previous_fresh=fresh,
            previous_snapshot_ts=12.0, reference_baselines=references)

        self.assertTrue(first["measurements"][0]["new_observation"])
        self.assertFalse(second["measurements"][0]["new_observation"])
        self.assertFalse(second["backend_sample_advanced"])


if __name__ == "__main__":
    unittest.main()
