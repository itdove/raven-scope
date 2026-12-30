import unittest

from ravenscope.confirmation import ConfirmationSettings, MotionConfirmation
from ravenscope.state import RollingActivityState, StateConfig


class MotionConfirmationTests(unittest.TestCase):
    def make_tracker(self, duration=2.0, nominal_interval=0.4,
                     sensitivity="medium", peaks=3):
        settings = ConfirmationSettings(
            sensitivity=sensitivity,
            motion_confirmation_seconds=duration,
            motion_confirmation_peaks=peaks,
        )
        return MotionConfirmation(settings, nominal_interval), settings

    def feed(self, tracker, sensor, path, timestamps, score=0.5):
        threshold = tracker.settings.threshold(StateConfig())
        for timestamp in timestamps:
            tracker.observe(
                sensor, path, timestamp, score, True, threshold, now=timestamp)

    def feed_scores(self, tracker, sensor, path, scores, step=0.4):
        threshold = tracker.settings.threshold(StateConfig())
        for index, score in enumerate(scores):
            timestamp = index * step
            tracker.observe(
                sensor, path, timestamp, score, True, threshold, now=timestamp)

    def test_sensitivity_presets_reuse_existing_state_thresholds(self):
        low, _ = self.make_tracker(sensitivity="low")
        medium, _ = self.make_tracker(sensitivity="medium")
        high, _ = self.make_tracker(sensitivity="high")
        config = StateConfig()

        self.assertEqual(low.settings.threshold(config), config.active_enter)
        self.assertEqual(medium.settings.threshold(config), config.motion_enter)
        self.assertEqual(high.settings.threshold(config), config.still_enter)

    def test_brief_spike_is_unconfirmed_and_raw_activity_is_not_hidden(self):
        tracker, settings = self.make_tracker(duration=2.0)
        self.feed(tracker, "rssi", "rx|ap", [0.0, 0.4, 0.8])
        tracker.observe(
            "rssi", "rx|ap", 1.2, 0.0, True,
            settings.threshold(StateConfig()), now=1.2)

        snapshot = tracker.snapshot(raw_motion=True, now=1.2)
        self.assertFalse(snapshot["confirmed"])
        self.assertEqual(snapshot["status"], "insufficient_evidence")
        self.assertTrue(snapshot["raw_motion"])

    def test_periodic_hvac_like_pulses_do_not_accumulate_confirmation_time(self):
        tracker, settings = self.make_tracker(duration=2.0)
        threshold = settings.threshold(StateConfig())
        for index in range(10):
            timestamp = index * 0.4
            score = 0.5 if index % 3 == 0 else 0.0
            tracker.observe(
                "rssi", "rx|ap", timestamp, score, True, threshold,
                now=timestamp)

        snapshot = tracker.snapshot(raw_motion=True, now=3.6)
        self.assertFalse(snapshot["confirmed"])
        self.assertNotEqual(snapshot["status"], "confirmed")

    def test_sustained_fresh_motion_confirms_after_duration_and_coverage(self):
        tracker, settings = self.make_tracker(duration=2.0)
        threshold = settings.threshold(StateConfig())
        newly_confirmed = False
        for index in range(8):
            timestamp = index * 0.4
            newly_confirmed = tracker.observe(
                "rssi", "rx|ap", timestamp, 0.5, True, threshold,
                now=timestamp) or newly_confirmed

        snapshot = tracker.snapshot(raw_motion=True, now=2.8)
        self.assertTrue(newly_confirmed)
        self.assertTrue(snapshot["confirmed"])
        self.assertGreaterEqual(
            snapshot["sensors"]["rssi"]["paths"][0]["coverage_seconds"], 2.0)

    def test_sparse_rssi_observations_are_insufficient_not_continuous(self):
        tracker, settings = self.make_tracker(duration=3.0, nominal_interval=0.4)
        threshold = settings.threshold(StateConfig())
        for timestamp in (0.0, 36.0, 72.0):
            tracker.observe(
                "rssi", "rx|ap", timestamp, 0.5, True, threshold, now=timestamp)

        snapshot = tracker.snapshot(raw_motion=True, now=72.0)
        self.assertFalse(snapshot["confirmed"])
        self.assertEqual(snapshot["status"], "insufficient_evidence")
        self.assertIn("gap", snapshot["sensors"]["rssi"]["reason"])

    def test_single_maximum_csi_spike_is_not_enough(self):
        tracker, _settings = self.make_tracker(duration=3.0)
        self.feed_scores(
            tracker, "csi", "test-esp32", [0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0])

        snapshot = tracker.snapshot(raw_motion=True, now=2.4)
        self.assertFalse(snapshot["confirmed"])
        self.assertEqual(snapshot["sensors"]["csi"]["fresh_observations"], 1)
        self.assertIn("need 3 distinct", snapshot["sensors"]["csi"]["reason"])

    def test_walking_like_short_csi_peaks_confirm_from_distributed_evidence(self):
        tracker, _settings = self.make_tracker(
            duration=3.0, sensitivity="high")
        self.feed_scores(
            tracker, "csi", "test-esp32",
            [0.0, 0.7, 0.0, 0.7, 0.0, 0.7])

        snapshot = tracker.snapshot(raw_motion=True, now=2.0)
        path = snapshot["sensors"]["csi"]["paths"][0]
        self.assertTrue(snapshot["confirmed"])
        self.assertEqual(snapshot["confirmed_sensors"], ["csi"])
        self.assertEqual(path["fresh_observations"], 3)
        self.assertGreaterEqual(path["coverage_seconds"], 1.5)
        self.assertGreater(path["accumulated_evidence"], 0.15)

    def test_csi_peak_requirement_is_configurable(self):
        settings = ConfirmationSettings(
            sensitivity="high", motion_confirmation_seconds=1.4,
            motion_confirmation_peaks=2)
        tracker = MotionConfirmation(settings, nominal_interval=0.4)
        threshold = settings.threshold(StateConfig())
        scores = (0.7, 0.0, 0.7, 0.0)
        for index, score in enumerate(scores):
            timestamp = index * 0.4
            tracker.observe(
                "csi", "test-esp32", timestamp, score, True, threshold,
                now=timestamp)

        snapshot = tracker.snapshot(raw_motion=True, now=1.2)
        self.assertTrue(snapshot["confirmed"])
        self.assertEqual(
            snapshot["sensors"]["csi"]["required_observations"], 2)
        self.assertEqual(
            snapshot["sensors"]["csi"]["fresh_observations"], 2)

    def test_activity_state_peak_count_prefers_highest_qualified_state(self):
        state = RollingActivityState(window_seconds=30.0, required_peaks=3)
        for timestamp in (1.0, 2.0, 3.0):
            state.observe(timestamp, "ACTIVE")
        for timestamp in (4.0, 5.0, 6.0, 7.0, 8.0):
            state.observe(timestamp, "MOTION")

        self.assertEqual(state.current("EMPTY", 8.0), "ACTIVE")
        # Once fewer than three ACTIVE samples remain, enough MOTION samples
        # still keep the reported state at MOTION.
        self.assertEqual(state.current("EMPTY", 32.0), "MOTION")
        self.assertEqual(state.current("STILL", 40.0), "STILL")

    def test_sustained_csi_motion_confirms_without_changing_its_cutoff(self):
        tracker, settings = self.make_tracker(duration=3.0, sensitivity="high")
        self.feed_scores(tracker, "csi", "test-esp32", [0.45] * 6)

        snapshot = tracker.snapshot(raw_motion=True, now=2.0)
        path = snapshot["sensors"]["csi"]["paths"][0]
        self.assertTrue(snapshot["confirmed"])
        self.assertEqual(path["threshold"], settings.threshold(StateConfig()))
        self.assertEqual(path["threshold"], 0.10)

    def test_intermittent_csi_movement_confirms_when_events_span_the_window(self):
        tracker, _settings = self.make_tracker(
            duration=3.0, sensitivity="high")
        self.feed_scores(
            tracker, "csi", "test-esp32",
            [0.0, 0.7, 0.0, 0.0, 0.7, 0.0, 0.0, 0.7])

        snapshot = tracker.snapshot(raw_motion=True, now=2.8)
        self.assertTrue(snapshot["confirmed"])
        self.assertEqual(snapshot["sensors"]["csi"]["fresh_observations"], 3)

    def test_csi_quiet_and_weak_noise_do_not_confirm(self):
        tracker, _settings = self.make_tracker(
            duration=3.0, sensitivity="high")
        self.feed_scores(
            tracker, "csi", "test-esp32",
            [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0])
        self.assertFalse(tracker.snapshot(now=3.2)["confirmed"])

        noisy, _settings = self.make_tracker(
            duration=3.0, sensitivity="high")
        self.feed_scores(
            noisy, "csi", "test-esp32",
            [0.0, 0.18, 0.04, 0.0, 0.12, 0.0, 0.16, 0.02, 0.05])
        snapshot = noisy.snapshot(raw_motion=True, now=3.2)
        self.assertFalse(snapshot["confirmed"])
        self.assertIn(
            "accumulated excess", snapshot["sensors"]["csi"]["reason"])

    def test_csi_event_cluster_and_stale_observations_do_not_confirm(self):
        tracker, _settings = self.make_tracker(
            duration=3.0, sensitivity="high")
        self.feed_scores(
            tracker, "csi", "test-esp32",
            [0.7, 0.7, 0.7, 0.0, 0.0, 0.0, 0.0, 0.0])
        snapshot = tracker.snapshot(raw_motion=True, now=2.8)
        self.assertFalse(snapshot["confirmed"])
        self.assertIn(
            "distribution", snapshot["sensors"]["csi"]["reason"])

        stale, _settings = self.make_tracker(
            duration=3.0, sensitivity="high")
        self.feed_scores(stale, "csi", "test-esp32", [0.7, 0.7, 0.7])
        snapshot = stale.snapshot(raw_motion=True, now=2.0)
        self.assertFalse(snapshot["confirmed"])
        self.assertEqual(
            snapshot["sensors"]["csi"]["status"], "insufficient_evidence")
        self.assertIn(
            "no fresh CSI observation", snapshot["sensors"]["csi"]["reason"])

    def test_csi_and_rssi_evidence_are_not_combined_or_cross_selected(self):
        tracker = MotionConfirmation(
            ConfirmationSettings(
                sensitivity="high", motion_confirmation_seconds=3.0),
            nominal_interval=0.4)
        for index, (rssi_score, csi_score) in enumerate((
                (0.7, 0.0), (0.0, 0.7), (0.7, 0.0), (0.0, 0.7))):
            timestamp = index * 0.4
            tracker.observe(
                "rssi", "ap", timestamp, rssi_score, True, 0.10,
                now=timestamp)
            tracker.observe(
                "csi", "test-esp32", timestamp, csi_score, True, 0.10,
                now=timestamp)

        hybrid = tracker.snapshot(
            raw_motion=True, now=2.0, active_sensors={"rssi", "csi"})
        self.assertFalse(hybrid["confirmed"])
        csi_only = tracker.snapshot(
            raw_motion=True, now=2.0, active_sensors={"csi"})
        self.assertFalse(csi_only["confirmed"])
        self.assertEqual(csi_only["confirmed_sensors"], [])

    def test_csi_only_ignores_a_confirmed_rssi_path(self):
        tracker = MotionConfirmation(
            ConfirmationSettings(
                sensitivity="high", motion_confirmation_seconds=1.0),
            nominal_interval=0.4)
        for index, timestamp in enumerate((0.0, 0.4, 0.8, 1.2)):
            tracker.observe(
                "rssi", "ap", timestamp, 0.5, True, 0.10, now=timestamp)
            tracker.observe(
                "csi", "test-esp32", timestamp,
                1.0 if index == 2 else 0.0,
                True, 0.10, now=timestamp)

        rssi_only = tracker.snapshot(
            raw_motion=True, now=1.2, active_sensors={"rssi"})
        csi_only = tracker.snapshot(
            raw_motion=True, now=1.2, active_sensors={"csi"})
        self.assertTrue(rssi_only["confirmed"])
        self.assertFalse(csi_only["confirmed"])
        self.assertEqual(csi_only["confirmed_sensors"], [])

    def test_csi_outage_clears_unconfirmed_evidence(self):
        tracker, settings = self.make_tracker(duration=2.0)
        threshold = settings.threshold(StateConfig())
        self.feed(tracker, "csi", "node|ap", [0.0, 0.4, 0.8])
        tracker.invalidate_sensor("csi", "CSI receiver outage")

        snapshot = tracker.snapshot(raw_motion=True, now=0.8)
        self.assertFalse(snapshot["confirmed"])
        self.assertEqual(snapshot["status"], "insufficient_evidence")
        self.assertIn("outage", snapshot["sensors"]["csi"]["reason"])

    def test_outage_clears_an_already_confirmed_sensor(self):
        tracker, settings = self.make_tracker(duration=1.0)
        self.feed(tracker, "csi", "node|ap", [0.0, 0.4, 0.8, 1.2, 1.6])
        self.assertTrue(tracker.snapshot(now=1.6)["confirmed"])
        tracker.invalidate_sensor("csi", "CSI receiver outage")
        self.assertFalse(tracker.snapshot(raw_motion=True, now=1.7)["confirmed"])

    def test_missing_fresh_samples_expire_retained_motion_energy(self):
        tracker, settings = self.make_tracker(duration=2.0)
        self.feed(tracker, "rssi", "rx|ap", [0.0, 0.4, 0.8])

        snapshot = tracker.snapshot(raw_motion=True, now=2.0)
        self.assertFalse(snapshot["confirmed"])
        self.assertEqual(snapshot["status"], "insufficient_evidence")

    def test_settings_reject_invalid_values(self):
        for kwargs in (
                {"sensitivity": "extreme"},
                {"motion_confirmation_seconds": 0.0},
                {"motion_confirmation_seconds": float("nan")},
                {"motion_confirmation_seconds": 3600.1},
                {"motion_confirmation_peaks": 0},
                {"motion_confirmation_peaks": 1.5},
                {"motion_confirmation_peaks": True},
                {"motion_confirmation_peaks": 101}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                ConfirmationSettings(**kwargs)
if __name__ == "__main__":
    unittest.main()
