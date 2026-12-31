import copy
import hashlib
import json
import os
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

from ravenscope.capture.base import NoRssiBackend
from ravenscope.capture.csi import (
    CsiFrame, CsiUdpBackend, RuViewReferenceProcessor, _NodeCalibration,
)
from ravenscope.calibration_validation import classify_calibration_restore
from ravenscope.control import SensingSettingsStore
from ravenscope.engine import SensingEngine
from ravenscope.receiver_metadata import (
    RADIO_CONTEXT_SCHEMA_CURRENT, RADIO_CONTEXT_SCHEMA_LEGACY,
    radio_context_hash,
)
from ravenscope.store import Store
from ravenscope.topology import save_topology


def _ruview_record(
        receiver_id="receiver-a", bssid="02:00:00:00:00:01",
        context_id="radio-context-a", frequency_mhz=2437):
    return {
        "receiver_id": receiver_id,
        "bssid": bssid,
        "measurement": "csi",
        "algorithm": "ruview_reference",
        "algorithm_version": 1,
        "context_id": context_id,
        "processor_state": {
            "mode": "adaptive",
            "baseline_calibrated": True,
            "calibration_count": 1200,
            "mean": 0.2,
            "sigma": 0.1,
            "presence_threshold": 0.5,
            "configuration": {
                "top_k": 8,
                "max_subcarriers": 128,
                "fixed_presence_threshold": 0.0,
                "calibration_frames": 1200,
                "sigma_multiplier": 3.0,
            },
        },
        "calibration_context": {
            "frame_layout": {
                "antennas": 1,
                "subcarriers": 64,
                "frequency_mhz": frequency_mhz,
                "ppdu_type": 0,
            },
            "radio_channel": 6,
        },
    }


def _legacy_ruview_record(
        receiver_id="receiver-a", bssid="02:00:00:00:00:01",
        node_id=7, channel=6, frequency_mhz=2437):
    record = _ruview_record(
        receiver_id=receiver_id, bssid=bssid,
        context_id=radio_context_hash(
            bssid, channel, schema_version=RADIO_CONTEXT_SCHEMA_LEGACY,
            node_id=node_id),
        frequency_mhz=frequency_mhz)
    record["radio_context_schema_version"] = RADIO_CONTEXT_SCHEMA_LEGACY
    record["calibration_context"].update({
        "stable_receiver_id": receiver_id,
        "runtime_node_id": node_id,
        "effective_filter_mac": bssid,
        "radio_channel": channel,
    })
    return record


class _FakeSocket:
    def __init__(self, pending=()):
        self.pending = list(pending)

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


def _frame(sequence=1, frequency_mhz=2437):
    return CsiFrame(
        node_id=7,
        antennas=1,
        subcarriers=64,
        frequency_mhz=frequency_mhz,
        sequence=sequence,
        rssi_dbm=-70,
        noise_floor_dbm=-90,
        ppdu_type=0,
        flags=0,
        iq_pairs=tuple((1, 0) for _ in range(64)),
        amplitudes=tuple(1.0 for _ in range(64)),
        phases=tuple(0.0 for _ in range(64)),
    )


class CalibrationPersistenceTests(unittest.TestCase):
    def test_store_import_export_round_trips_rssi_and_both_csi_algorithms(self):
        with tempfile.TemporaryDirectory() as directory:
            source = SensingSettingsStore(
                os.path.join(directory, "source-settings.json"))
            source.save_calibration(
                "wifi-receiver", "02:00:00:00:00:02", "rssi",
                -56.25, 1.125)
            source.save_calibration(
                "csi-rav", "02:00:00:00:00:03", "csi",
                0.12, 0.12, context_id="radio-rav")
            source.save_calibration_record(_ruview_record())
            source.save_mode("hybrid", "CSI_FIRST")

            export_path = os.path.join(directory, "portable-calibration.json")
            source.export_calibrations_to(export_path)
            with open(export_path, encoding="utf-8") as stream:
                payload = json.load(stream)

            target = SensingSettingsStore(
                os.path.join(directory, "target-settings.json"))
            target.save_mode("rssi", "RSSI_FIRST")
            self.assertEqual(target.import_calibrations(payload), 3)
            loaded = target.load()
            self.assertEqual(loaded["mode"], "rssi")
            self.assertEqual(
                {row["algorithm"] for row in loaded["calibrations"]},
                {"rssi", "ravenscope", "ruview_reference"})
            ruview = next(
                row for row in loaded["calibrations"]
                if row["algorithm"] == "ruview_reference")
            self.assertEqual(ruview["processor_state"]["mean"], 0.2)
            self.assertEqual(ruview["processor_state"]["sigma"], 0.1)
            self.assertEqual(ruview["context_id"], "radio-context-a")

    def test_ruview_processor_restore_keeps_baseline_but_not_motion_state(self):
        record = _ruview_record()
        source = _NodeCalibration(
            30.0, algorithm="ruview_reference", ruview_top_k=8,
            ruview_presence_threshold=0.0, ruview_max_subcarriers=128)
        source.antennas = 1
        source.subcarriers = 64
        source.frequency_mhz = 2437
        source.ppdu_type = 0
        source.ruview.calibration_count = 1200
        source.ruview.calibration_mean = 0.2
        source.ruview.calibration_sigma = 0.1
        source.ruview.adaptive_presence_threshold = 0.5
        source.ruview.presence_threshold = 0.5
        source.ruview.baseline_calibrated = True
        source.calibrated = True
        exported = source.export_calibration_record()
        record.update(exported)

        restored = _NodeCalibration(
            30.0, algorithm="ruview_reference", ruview_top_k=8,
            ruview_presence_threshold=0.0, ruview_max_subcarriers=128)
        restored.antennas = 1
        restored.subcarriers = 64
        restored.frequency_mhz = 2437
        restored.ppdu_type = 0
        restored.ruview.presence_detected = True
        restored.ruview.presence_below_count = 3
        restored.restore_calibration_record(record)

        self.assertTrue(restored.calibrated)
        self.assertEqual(restored.ruview.calibration_count, 1200)
        self.assertAlmostEqual(restored.ruview.calibration_mean, 0.2)
        self.assertAlmostEqual(restored.ruview.calibration_sigma, 0.1)
        self.assertAlmostEqual(restored.ruview.presence_threshold, 0.5)
        self.assertFalse(restored.ruview.presence_detected)
        self.assertEqual(restored.ruview.presence_below_count, 0)
        self.assertEqual(len(restored.ruview.phase_history), 0)

    def test_backend_restores_only_when_live_frame_layout_matches(self):
        record = _ruview_record()
        record["processor_state"] = {
            **record["processor_state"],
            "configuration": {
                "top_k": 8,
                "max_subcarriers": 128,
                "fixed_presence_threshold": 0.0,
                "calibration_frames": 1200,
                "sigma_multiplier": 3.0,
            },
        }
        fake_socket = _FakeSocket([(b"frame", ("192.0.2.10", 5005))])
        with mock.patch(
                "ravenscope.capture.csi.socket.socket",
            return_value=fake_socket):
            backend = CsiUdpBackend(node_configurations={7: {
                "allowed_sources": ["192.0.2.10/32"],
                "calibration_seconds": 30.0,
                "algorithm": "ruview_reference",
                "ruview_top_k": 8,
                "ruview_presence_threshold": 0.0,
                "ruview_max_subcarriers": 128,
            }})
        backend.parse_frame = lambda _data: _frame()
        self.assertEqual(
            backend.restore_calibration_record(7, record)["status"],
            "pending")
        observation = backend.read()
        self.assertEqual(
            backend.calibration_restore_status(7),
            {"status": "restored", "reason": None})
        self.assertTrue(observation.measurements[0]["ruview_baseline_calibrated"])
        self.assertEqual(
            observation.measurements[0]["ruview_calibration_frames"], 1200)
        accepted = [
            event for event in backend.drain_calibration_lifecycle_events()
            if event["event"] == "calibration_restore_accepted"
        ]
        self.assertEqual(len(accepted), 1)
        self.assertEqual(accepted[0]["calibration_count"], 1200)
        self.assertEqual(accepted[0]["mean"], 0.2)
        self.assertEqual(accepted[0]["sigma"], 0.1)
        self.assertEqual(accepted[0]["node_id"], 7)
        self.assertEqual(accepted[0]["measurement_technology"], "csi")
        backend.close()

        mismatch_socket = _FakeSocket([(b"frame", ("192.0.2.10", 5005))])
        with mock.patch(
                "ravenscope.capture.csi.socket.socket",
                return_value=mismatch_socket):
            mismatch_backend = CsiUdpBackend(node_configurations={7: {
                "allowed_sources": ["192.0.2.10/32"],
                "calibration_seconds": 30.0,
                "algorithm": "ruview_reference",
                "ruview_top_k": 8,
                "ruview_presence_threshold": 0.0,
                "ruview_max_subcarriers": 128,
            }})
        mismatch_backend.parse_frame = lambda _data: _frame(frequency_mhz=2412)
        self.assertEqual(
            mismatch_backend.restore_calibration_record(7, record)["status"],
            "pending")
        mismatch_backend.read()
        self.assertEqual(
            mismatch_backend.calibration_restore_status(7),
            {
                "status": "rejected",
                "reason": "calibration_frame_layout_mismatch",
            })
        mismatch_backend.close()

    def test_new_ruview_cycle_emits_started_and_completed_once(self):
        frames = [
            (str(sequence).encode(), ("192.0.2.10", 5005))
            for sequence in range(1, 1201)
        ]
        fake_socket = _FakeSocket(frames)
        with mock.patch(
                "ravenscope.capture.csi.socket.socket",
                return_value=fake_socket):
            backend = CsiUdpBackend(node_configurations={7: {
                "allowed_sources": ["192.0.2.10/32"],
                "calibration_seconds": 30.0,
                "algorithm": "ruview_reference",
                "ruview_top_k": 8,
                "ruview_presence_threshold": 0.0,
                "ruview_max_subcarriers": 128,
            }})
        backend.parse_frame = lambda data: _frame(sequence=int(data))
        for _ in range(5):
            backend.read()
        events = backend.drain_calibration_lifecycle_events()
        starts = [row for row in events
                  if row["event"] == "calibration_started"]
        completions = [row for row in events
                       if row["event"] == "calibration_completed"]
        self.assertEqual(len(starts), 1)
        self.assertEqual(len(completions), 1)
        self.assertEqual(completions[0]["calibration_count"], 1200)
        self.assertTrue(completions[0]["mean"] is not None)
        self.assertTrue(completions[0]["sigma"] is not None)
        backend.close()

    def test_calibration_lifecycle_diagnostics_are_structured(self):
        class EventStore:
            def __init__(self):
                self.events = []

            def log_event(self, timestamp, kind, detail):
                self.events.append((timestamp, kind, json.loads(detail)))

        record = _legacy_ruview_record()
        key = (record["receiver_id"], record["bssid"], "csi")
        engine = object.__new__(SensingEngine)
        engine.store = EventStore()
        engine._persisted_calibrations = {key: record}
        engine._calibration_restore_status = {}
        engine._calibration_errors = []
        engine._receiver_by_id = {
            record["receiver_id"]: {"type": "esp32_csi"},
        }
        engine._receiver_runtime_node_id = lambda _receiver_id: 7
        engine._receiver_source_bssid = lambda _receiver_id: record["bssid"]
        engine._receiver_metadata_view = lambda _receiver_id: {
            "metadata_freshness": "fresh",
            "channel": 6,
        }
        engine._receiver_radio_link_context_id = (
            lambda _receiver_id, _view: "current-context")
        engine._receiver_identity_view = lambda _receiver_id: {
            "status": "bound",
            "bound_node_id": 7,
        }

        engine._set_calibration_restore_status(
            key, "waiting_for_context", "receiver_metadata_not_fresh")
        engine._set_calibration_restore_status(
            key, "rejected", "calibration_frame_layout_mismatch")
        self.assertEqual(
            [row[1] for row in engine.store.events],
            ["calibration_restore_pending",
             "calibration_incompatible_retained"])
        pending = engine.store.events[0][2]
        self.assertEqual(
            pending["receiver_identity"]["receiver_id"], "receiver-a")
        self.assertEqual(
            pending["measurement_technology"], "csi")
        self.assertEqual(
            pending["radio_context"]["schema_version"],
            RADIO_CONTEXT_SCHEMA_LEGACY)
        self.assertEqual(
            pending["radio_context"]["source_mac"], record["bssid"])
        self.assertEqual(
            engine.store.events[1][2]["reason"],
            "calibration_frame_layout_mismatch")
        engine._record_calibration_lifecycle_event(
            "calibration_started", receiver_id="receiver-a",
            data={"node_id": 7, "frame_layout": {
                "antennas": 1,
                "subcarriers": 64,
                "frequency_mhz": 2437,
                "ppdu_type": 0,
            }})
        started = engine.store.events[2][2]
        self.assertEqual(
            started["radio_context"]["schema_version"],
            RADIO_CONTEXT_SCHEMA_CURRENT)
        self.assertEqual(
            started["radio_context"]["context_id"], "current-context")

    def test_successful_calibration_persistence_emits_applied_statistics(self):
        class EventStore:
            def __init__(self):
                self.events = []

            def log_event(self, timestamp, kind, detail):
                self.events.append((timestamp, kind, json.loads(detail)))

        with tempfile.TemporaryDirectory() as directory:
            settings = SensingSettingsStore(
                os.path.join(directory, "sensing-settings.json"))
            record = _legacy_ruview_record()
            key = (record["receiver_id"], record["bssid"], "csi")
            engine = object.__new__(SensingEngine)
            engine.store = EventStore()
            engine.sensing_settings_store = settings
            engine._persisted_calibrations = {}
            engine._calibration_restore_status = {}
            engine._calibration_loaded_paths = set()
            engine._calibration_errors = []
            engine._receiver_by_id = {
                record["receiver_id"]: {"type": "esp32_csi"},
            }
            engine._receiver_runtime_node_id = lambda _receiver_id: 7
            engine._receiver_source_bssid = (
                lambda _receiver_id: record["bssid"])
            engine._receiver_metadata_view = lambda _receiver_id: {
                "metadata_freshness": "fresh",
                "channel": 6,
            }
            engine._receiver_radio_link_context_id = (
                lambda _receiver_id, _view: record["context_id"])
            engine._receiver_identity_view = lambda _receiver_id: {
                "status": "bound",
                "bound_node_id": 7,
            }

            engine._save_processor_calibration(record)

        persisted = [
            row for row in engine.store.events
            if row[1] == "calibration_persisted"
        ]
        self.assertEqual(len(persisted), 1)
        detail = persisted[0][2]
        self.assertEqual(detail["receiver_identity"]["runtime_node_id"], 7)
        self.assertEqual(detail["radio_context"]["schema_version"], 1)
        self.assertEqual(detail["calibration_count"], 1200)
        self.assertEqual(detail["mean"], 0.2)
        self.assertEqual(detail["sigma"], 0.1)

    def test_restore_validation_uses_apply_event_not_later_live_statistics(self):
        record = _legacy_ruview_record()
        record["radio_context_schema_version"] = RADIO_CONTEXT_SCHEMA_CURRENT
        expected_state = record["processor_state"]
        accepted = {
            "event": "calibration_restore_accepted",
            "timestamp": 10.0,
            "receiver_identity": {
                "receiver_id": record["receiver_id"],
                "runtime_node_id": 7,
            },
            "radio_context": {
                "context_id": record["context_id"],
                "schema_version": RADIO_CONTEXT_SCHEMA_CURRENT,
                "source_mac": record["bssid"],
                "channel": 6,
            },
            "calibration_count": expected_state["calibration_count"],
            "mean": expected_state["mean"],
            "sigma": expected_state["sigma"],
        }
        observation = {
            "metadata_freshness": "fresh",
            "identity_status": "bound",
            "bound_node_id": 7,
            "reported_node_id": 7,
            "endpoint_matches": True,
            "source_mac": record["bssid"],
            "channel": 6,
            "context_id": record["context_id"],
            "health": {
                "connected": True,
                "fresh": True,
                # Health can reflect later/adaptive processor values.
                "ruview_calibration_frames": 1201,
                "ruview_calibration_mean": 0.25,
                "ruview_calibration_sigma": 0.11,
            },
        }
        result = classify_calibration_restore(
            record, [accepted], observation)
        self.assertEqual(result["status"], "restored")
        self.assertEqual(
            result["restored_statistics"], {
                "calibration_count": expected_state["calibration_count"],
                "mean": expected_state["mean"],
                "sigma": expected_state["sigma"],
            })

    def test_restore_validation_waits_for_stale_or_incomplete_api_state(self):
        record = _legacy_ruview_record()
        accepted = {
            "event": "calibration_restore_accepted",
            "timestamp": 10.0,
            "receiver_identity": {"receiver_id": record["receiver_id"]},
            "radio_context": {
                "context_id": record["context_id"],
                "schema_version": RADIO_CONTEXT_SCHEMA_LEGACY,
                "source_mac": record["bssid"],
                "channel": 6,
            },
            "calibration_count": 1200,
            "mean": 0.2,
            "sigma": 0.1,
        }
        result = classify_calibration_restore(
            record, [accepted], {
                "metadata_freshness": "cached",
                "identity_status": "bound",
                "endpoint_matches": True,
            })
        self.assertEqual(result, {
            "status": "pending",
            "reason": "runtime_identity_or_metadata_not_fresh",
        })

    def test_restore_validation_distinguishes_rejection_and_new_cycle(self):
        record = _legacy_ruview_record()
        accepted = {
            "event": "calibration_restore_accepted",
            "timestamp": 10.0,
            "receiver_identity": {"receiver_id": record["receiver_id"]},
            "radio_context": {
                "context_id": record["context_id"],
                "schema_version": RADIO_CONTEXT_SCHEMA_LEGACY,
                "source_mac": record["bssid"],
                "channel": 6,
            },
            "calibration_count": 1200,
            "mean": 0.2,
            "sigma": 0.1,
        }
        observation = {
            "metadata_freshness": "fresh",
            "identity_status": "bound",
            "bound_node_id": 7,
            "reported_node_id": 7,
            "endpoint_matches": True,
            "source_mac": record["bssid"],
            "channel": 6,
            "context_id": record["context_id"],
            "health": {"connected": True, "fresh": True},
        }
        rejected = {
            **accepted,
            "event": "calibration_restore_rejected",
            "timestamp": 9.0,
            "reason": "calibration_frame_layout_mismatch",
        }
        self.assertEqual(
            classify_calibration_restore(record, [rejected], observation),
            {
                "status": "failed",
                "reason": "restore_rejected",
                "detail": "calibration_frame_layout_mismatch",
            })
        started = {
            **accepted,
            "event": "calibration_started",
            "timestamp": 11.0,
        }
        result = classify_calibration_restore(
            record, [accepted, started], observation)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(
            result["reason"], "replacement_calibration_cycle")

    def test_import_rejects_corrupt_record_without_partial_write(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "sensing-settings.json")
            store = SensingSettingsStore(path)
            store.save_calibration("wifi", None, "rssi", -50, 1)
            before = open(path, "rb").read()
            payload = {
                "format": "ravenscope-calibrations",
                "version": 1,
                "calibrations": [_ruview_record()],
            }
            payload["calibrations"][0]["processor_state"][
                "presence_threshold"] = 4.0
            with self.assertRaisesRegex(
                    ValueError, "presence_threshold_inconsistent"):
                store.import_calibrations(payload)
            self.assertEqual(open(path, "rb").read(), before)

    def test_unsupported_algorithm_version_is_retained_without_application(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "sensing-settings.json")
            with open(path, "w", encoding="utf-8") as stream:
                json.dump({
                    "calibrations": [{
                        "receiver_id": "receiver-a",
                        "bssid": None,
                        "measurement": "rssi",
                        "algorithm": "rssi",
                        "algorithm_version": 99,
                        "baseline": -50,
                        "noise_floor": 1,
                    }],
                }, stream)
            store = SensingSettingsStore(path)
            loaded = store.load()
            self.assertEqual(loaded["calibration_errors"], [])
            self.assertEqual(loaded["calibrations"][0]["algorithm_version"], 99)
            original = open(path, "rb").read()
            store.save_calibration("another", None, "rssi", -40, 1)
            with open(path, "rb") as stream:
                saved = json.load(stream)
            self.assertEqual(
                next(row for row in saved["calibrations"]
                     if row["receiver_id"] == "receiver-a")[
                         "algorithm_version"], 99)
            self.assertNotEqual(open(path, "rb").read(), original)

    def test_legacy_api_snapshot_import_requires_complete_context(self):
        snapshot = {
            "receivers": [{
                "id": "receiver-a",
                "csi_algorithm": "ruview_reference",
                "ruview_top_k": 8,
                "ruview_max_subcarriers": 128,
                "ruview_presence_threshold": 0.0,
                "metadata": {
                    "channel": 6,
                    "metadata_freshness": "fresh",
                    "monitored_source": {
                        "mac": "02:00:00:00:00:01",
                    },
                },
            }],
            "sensing_links": [{
                "receiver": "receiver-a",
                "measurement": "csi",
                "radio_link_context_id": radio_context_hash(
                    "02:00:00:00:00:01", 6,
                    schema_version=RADIO_CONTEXT_SCHEMA_CURRENT),
            }],
            "sensor_health": {"csi": {"receiver_health": [{
                "receiver_id": "receiver-a",
                "csi_algorithm": "ruview_reference",
                "ruview_baseline_calibrated": True,
                "ruview_calibration_frames": 1200,
                "ruview_calibration_mean": 0.2,
                "ruview_calibration_sigma": 0.1,
                "ruview_presence_threshold": 0.5,
                "antennas": 1,
                "subcarriers": 64,
                "frequency_mhz": 2437,
                "ppdu_type": 0,
            }]}},
        }
        with tempfile.TemporaryDirectory() as directory:
            store = SensingSettingsStore(
                os.path.join(directory, "sensing-settings.json"))
            self.assertEqual(
                store.import_ruview_api_snapshot(snapshot, 1), 1)
            row = store.load()["calibrations"][0]
            self.assertEqual(row["bssid"], "02:00:00:00:00:01")
            self.assertEqual(
                row["context_id"],
                radio_context_hash(
                    "02:00:00:00:00:01", 6,
                    schema_version=RADIO_CONTEXT_SCHEMA_CURRENT))
            self.assertEqual(
                row["radio_context_schema_version"],
                RADIO_CONTEXT_SCHEMA_CURRENT)
            self.assertEqual(
                row["calibration_context"]["frame_layout"]["frequency_mhz"],
                2437)

            snapshot["sensing_links"][0].pop("radio_link_context_id")
            snapshot["receivers"][0]["metadata"].pop("source_context_id", None)
            with self.assertRaisesRegex(ValueError, "context is missing"):
                store.import_ruview_api_snapshot(snapshot, 1)
            snapshot["receivers"][0]["metadata"]["runtime_node_id"] = 7
            snapshot["sensing_links"][0]["radio_link_context_id"] = (
                radio_context_hash(
                    "02:00:00:00:00:01", 6,
                    schema_version=RADIO_CONTEXT_SCHEMA_LEGACY,
                    node_id=7))
            self.assertEqual(
                store.import_ruview_api_snapshot(snapshot, 1), 1)
            legacy = store.load()["calibrations"][0]
            self.assertEqual(
                legacy["radio_context_schema_version"],
                RADIO_CONTEXT_SCHEMA_LEGACY)
            self.assertEqual(
                legacy["calibration_context"]["runtime_node_id"], 7)

    def test_legacy_context_migration_is_exact_and_idempotent(self):
        record = _legacy_ruview_record()
        frame_layout = dict(record["calibration_context"]["frame_layout"])
        migrated, error = SensingSettingsStore.migrate_legacy_ruview_context(
            record, receiver_id="receiver-a", runtime_node_id=7,
            effective_filter_mac=record["bssid"], channel=6,
            frame_layout=frame_layout)
        self.assertIsNone(error)
        self.assertEqual(
            migrated["context_id"],
            radio_context_hash(
                record["bssid"], 6,
                schema_version=RADIO_CONTEXT_SCHEMA_CURRENT))
        self.assertEqual(
            migrated["radio_context_schema_version"],
            RADIO_CONTEXT_SCHEMA_CURRENT)
        self.assertEqual(migrated["processor_state"], record["processor_state"])
        self.assertEqual(migrated["bssid"], record["bssid"])
        self.assertEqual(
            migrated["calibration_context"]["frame_layout"], frame_layout)
        self.assertEqual(
            migrated["calibration_context"]["runtime_node_id"], 7)

        repeated, repeat_error = (
            SensingSettingsStore.migrate_legacy_ruview_context(
                migrated, receiver_id="receiver-a", runtime_node_id=7,
                effective_filter_mac=record["bssid"], channel=6,
                frame_layout=frame_layout))
        self.assertIsNone(repeat_error)
        self.assertEqual(repeated, migrated)

        current_hash = radio_context_hash(
            record["bssid"], 6,
            schema_version=RADIO_CONTEXT_SCHEMA_CURRENT)
        unversioned = _ruview_record(
            bssid=record["bssid"], context_id=current_hash)
        promoted, promote_error = (
            SensingSettingsStore.migrate_legacy_ruview_context(
                unversioned, receiver_id="receiver-a", runtime_node_id=7,
                effective_filter_mac=record["bssid"], channel=6,
                frame_layout=frame_layout))
        self.assertIsNone(promote_error)
        self.assertEqual(
            promoted["radio_context_schema_version"],
            RADIO_CONTEXT_SCHEMA_CURRENT)
        self.assertEqual(promoted["context_id"], current_hash)

    def test_legacy_context_migration_rejects_unproven_radio_or_identity(self):
        cases = (
            (
                "different source MAC",
                _legacy_ruview_record(
                    bssid="02:00:00:00:00:02"),
                {"effective_filter_mac": "02:00:00:00:00:01"},
                "radio_source_mismatch"),
            (
                "different channel",
                _legacy_ruview_record(channel=11),
                {"channel": 6},
                "radio_channel_mismatch"),
            (
                "different receiver identity",
                _legacy_ruview_record(receiver_id="receiver-b"),
                {"receiver_id": "receiver-a"},
                "stable_receiver_identity_mismatch"),
        )
        for label, record, overrides, expected_reason in cases:
            with self.subTest(label=label):
                args = {
                    "receiver_id": "receiver-a",
                    "runtime_node_id": 7,
                    "effective_filter_mac": "02:00:00:00:00:01",
                    "channel": 6,
                }
                args.update(overrides)
                _migrated, error = (
                    SensingSettingsStore.migrate_legacy_ruview_context(
                        record, **args))
                self.assertEqual(error, expected_reason)

        record = _legacy_ruview_record()
        wrong_layout = dict(record["calibration_context"]["frame_layout"])
        wrong_layout["frequency_mhz"] = 2412
        _migrated, error = (
            SensingSettingsStore.migrate_legacy_ruview_context(
                record, receiver_id="receiver-a", runtime_node_id=7,
                effective_filter_mac=record["bssid"], channel=6,
                frame_layout=wrong_layout))
        self.assertEqual(error, "calibration_frame_layout_mismatch")

        incompatible_algorithm = _legacy_ruview_record()
        incompatible_algorithm["algorithm_version"] = 2
        _migrated, error = (
            SensingSettingsStore.migrate_legacy_ruview_context(
                incompatible_algorithm, receiver_id="receiver-a",
                runtime_node_id=7,
                effective_filter_mac=incompatible_algorithm["bssid"],
                channel=6))
        self.assertEqual(error, "algorithm_version_unsupported")

        invalid_hash = _legacy_ruview_record()
        invalid_hash["context_id"] = "0000000000000000"
        _migrated, error = (
            SensingSettingsStore.migrate_legacy_ruview_context(
                invalid_hash, receiver_id="receiver-a", runtime_node_id=7,
                effective_filter_mac=invalid_hash["bssid"], channel=6))
        self.assertEqual(error, "legacy_radio_context_hash_mismatch")

        incompatible_node = _legacy_ruview_record(node_id=8)
        _migrated, error = (
            SensingSettingsStore.migrate_legacy_ruview_context(
                incompatible_node, receiver_id="receiver-a",
                runtime_node_id=7,
                effective_filter_mac=incompatible_node["bssid"], channel=6))
        self.assertEqual(error, "legacy_node_identity_mismatch")

    def test_settings_migration_preserves_rssi_records_and_other_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "sensing-settings.json")
            legacy = _legacy_ruview_record()
            rssi = {
                "receiver_id": "receiver-rssi",
                "bssid": "02:00:00:00:00:09",
                "measurement": "rssi",
                "algorithm": "rssi",
                "algorithm_version": 1,
                "baseline": -48.5,
                "noise_floor": 2.25,
                "context_id": None,
            }
            unrelated = {
                "mode": "csi",
                "fallback_priority": "RSSI_FIRST",
                "receiver_modes": {"receiver-rssi": "rssi"},
                "room_thresholds": {"csi": {"still_enter": 0.1}},
                "unrelated_setting": {"keep": True},
            }
            with open(path, "w", encoding="utf-8") as stream:
                json.dump({**unrelated, "calibrations": [legacy, rssi]}, stream)
            store = SensingSettingsStore(path)
            migrated, error = SensingSettingsStore.migrate_legacy_ruview_context(
                legacy, receiver_id="receiver-a", runtime_node_id=7,
                effective_filter_mac=legacy["bssid"], channel=6,
                frame_layout=legacy["calibration_context"]["frame_layout"])
            self.assertIsNone(error)
            store.save_calibration_record(migrated)
            with open(path, "r", encoding="utf-8") as stream:
                saved = json.load(stream)
            self.assertEqual(
                {key: saved[key] for key in unrelated}, unrelated)
            by_measurement = {
                row["measurement"]: row for row in saved["calibrations"]
            }
            self.assertEqual(by_measurement["rssi"], rssi)
            self.assertEqual(
                by_measurement["csi"]["radio_context_schema_version"],
                RADIO_CONTEXT_SCHEMA_CURRENT)

    def test_receiver_measurement_migration_is_ambiguous_safe_and_preserves_calibrations(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "sensing-settings.json")
            csi_records = [
                _ruview_record(receiver_id="esp-safe", context_id="csi-a"),
                _ruview_record(receiver_id="esp-safe", context_id="csi-b"),
            ]
            rssi_records = [
                {
                    "receiver_id": "linux",
                    "bssid": f"02:00:00:00:01:{index:02X}",
                    "measurement": "rssi",
                    "algorithm": "rssi",
                    "algorithm_version": 1,
                    "baseline": -45.0 - index,
                    "noise_floor": 2.0,
                    "context_id": None,
                }
                for index in range(11)
            ]
            calibrations = csi_records + rssi_records
            with open(path, "w", encoding="utf-8") as stream:
                json.dump({
                    "calibration_identity_schema_version": 2,
                    "mode": "csi",
                    "receiver_modes": {
                        "esp-ambiguous": "rssi",
                        "esp-safe": "csi",
                    },
                    "calibrations": calibrations,
                    "unrelated_setting": {"preserve": True},
                }, stream)

            store = SensingSettingsStore(path)
            # A new per-receiver write can precede migration of other legacy
            # receivers; loading must still report the unresolved conflict.
            store.save_receiver_measurements(
                "esp-explicit", rssi_enabled=True, csi_enabled=True)
            defaults = {
                "linux": {
                    "type": "linux_wifi",
                    "supported": {"rssi": True, "csi": False},
                    "default_measurement": "rssi",
                },
                "esp-ambiguous": {
                    "type": "esp32_csi",
                    "supported": {"rssi": True, "csi": True},
                    "default_measurement": "csi",
                },
                "esp-safe": {
                    "type": "esp32_csi",
                    "supported": {"rssi": True, "csi": True},
                    "default_measurement": "csi",
                },
                "esp-explicit": {
                    "type": "esp32_csi",
                    "supported": {"rssi": True, "csi": True},
                    "default_measurement": "csi",
                },
            }
            loaded = store.load(receiver_defaults=defaults)

            self.assertEqual(len(loaded["calibrations"]), 13)
            self.assertEqual(
                loaded["receiver_measurements"]["linux"],
                {"rssi_enabled": True, "csi_enabled": False})
            self.assertEqual(
                loaded["receiver_measurements"]["esp-safe"],
                {"rssi_enabled": False, "csi_enabled": True})
            self.assertEqual(
                loaded["receiver_measurements"]["esp-explicit"],
                {"rssi_enabled": True, "csi_enabled": True})
            self.assertNotIn(
                "esp-ambiguous", loaded["receiver_measurements"])
            self.assertEqual(
                loaded["receiver_measurement_migration"]["pending"],
                {"esp-ambiguous": "conflicting_global_and_receiver_mode"})
            with open(path, "r", encoding="utf-8") as stream:
                saved = json.load(stream)
            self.assertEqual(saved["calibrations"], calibrations)
            self.assertEqual(saved["unrelated_setting"], {"preserve": True})

    def test_calibrations_coexist_across_context_measurement_and_algorithm(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "sensing-settings.json")
            store = SensingSettingsStore(path)
            context_a = _ruview_record(context_id="context-a")
            context_a["radio_context_schema_version"] = (
                RADIO_CONTEXT_SCHEMA_CURRENT)
            context_b = _ruview_record(context_id="context-b")
            context_b["radio_context_schema_version"] = (
                RADIO_CONTEXT_SCHEMA_CURRENT)
            unsupported_context_schema = copy.deepcopy(context_a)
            unsupported_context_schema["radio_context_schema_version"] = 99
            newer_algorithm_version = copy.deepcopy(context_a)
            newer_algorithm_version["algorithm_version"] = 2
            other_algorithm = {
                "receiver_id": "receiver-a",
                "bssid": context_a["bssid"],
                "measurement": "csi",
                "algorithm": "ravenscope",
                "algorithm_version": 1,
                "baseline": 1.25,
                "noise_floor": 0.5,
                "context_id": "context-a",
                "radio_context_schema_version": RADIO_CONTEXT_SCHEMA_CURRENT,
            }
            rssi = {
                "receiver_id": "receiver-a",
                "bssid": context_a["bssid"],
                "measurement": "rssi",
                "algorithm": "rssi",
                "algorithm_version": 1,
                "baseline": -51.0,
                "noise_floor": 2.0,
                "context_id": None,
            }
            for record in (
                    context_a, context_b, unsupported_context_schema,
                    newer_algorithm_version, other_algorithm, rssi):
                store.save_calibration_record(record)

            saved = store.load()["calibrations"]
            self.assertEqual(len(saved), 6)
            identities = {
                SensingSettingsStore._calibration_key(record)
                for record in saved
            }
            self.assertEqual(len(identities), 6)
            self.assertEqual(
                {record["context_id"] for record in saved
                 if record["algorithm"] == "ruview_reference"},
                {"context-a", "context-b"})
            self.assertEqual(
                {record["algorithm_version"] for record in saved
                 if record["algorithm"] == "ruview_reference"},
                {1, 2})
            self.assertIn(
                99, {
                    record.get("radio_context_schema_version")
                    for record in saved
                })
            engine = object.__new__(SensingEngine)
            engine._config_lock = threading.RLock()
            engine.sensing_settings_store = store
            engine.csi_backend = None
            engine._csi_receiver_by_node = {}
            exported = engine.export_calibrations()
            self.assertEqual(len(exported["calibrations"]), 6)

    def test_calibration_identity_migration_is_idempotent_and_atomic(self):
        record = {
            "receiver_id": "receiver-a",
            "bssid": "02:00:00:00:00:09",
            "measurement": "rssi",
            "algorithm": "rssi",
            "algorithm_version": 1,
            "baseline": -48.5,
            "noise_floor": 2.25,
            "context_id": None,
        }
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "sensing-settings.json")
            original_data = {
                "mode": "csi",
                "protected_backup": {"keep": True},
                "calibrations": [record],
            }
            with open(path, "w", encoding="utf-8") as stream:
                json.dump(original_data, stream)
            store = SensingSettingsStore(path)

            self.assertEqual(
                store.migrate_calibration_storage(),
                {"migrated": True, "records": 1})
            with mock.patch.object(store, "_write") as write:
                self.assertEqual(
                    store.migrate_calibration_storage(),
                    {"migrated": False, "records": 1})
                write.assert_not_called()
            with open(path, "r", encoding="utf-8") as stream:
                migrated = json.load(stream)
            self.assertEqual(
                migrated["calibration_identity_schema_version"], 2)
            self.assertEqual(migrated["calibrations"], [record])
            self.assertEqual(
                migrated["protected_backup"], {"keep": True})

            atomic_path = os.path.join(directory, "atomic-settings.json")
            with open(atomic_path, "w", encoding="utf-8") as stream:
                json.dump(original_data, stream)
            with open(atomic_path, "rb") as stream:
                before = stream.read()
            atomic_store = SensingSettingsStore(atomic_path)
            with mock.patch(
                    "ravenscope.control.os.replace",
                    side_effect=OSError("replacement failed")):
                with self.assertRaisesRegex(OSError, "replacement failed"):
                    atomic_store.migrate_calibration_storage()
            with open(atomic_path, "rb") as stream:
                self.assertEqual(stream.read(), before)
            self.assertEqual(
                set(os.listdir(directory)),
                {"atomic-settings.json", "sensing-settings.json"})

    def test_ambiguous_identity_is_reported_and_not_migrated(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "sensing-settings.json")
            record = {
                "receiver_id": "receiver-a",
                "bssid": "02:00:00:00:00:09",
                "measurement": "rssi",
                "algorithm": "rssi",
                "algorithm_version": 1,
                "baseline": -48.5,
                "noise_floor": 2.25,
                "context_id": None,
            }
            with open(path, "w", encoding="utf-8") as stream:
                json.dump({"calibrations": [record, record]}, stream)
            with open(path, "rb") as stream:
                before = stream.read()

            loaded = SensingSettingsStore(path).load()
            self.assertEqual(loaded["calibrations"], [])
            self.assertTrue(any(
                row["reason"].startswith("calibration_identity_ambiguous")
                for row in loaded["calibration_errors"]))
            with open(path, "rb") as stream:
                self.assertEqual(stream.read(), before)

    def test_incomplete_csi_calibration_cannot_overwrite_validated_record(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "sensing-settings.json")
            store = SensingSettingsStore(path)
            valid = _legacy_ruview_record()
            store.save_calibration_record(valid)
            before = open(path, "rb").read()
            incomplete = _legacy_ruview_record()
            incomplete["processor_state"]["calibration_count"] = 1199
            with self.assertRaisesRegex(ValueError, "adaptive_baseline_invalid"):
                store.save_calibration_record(incomplete)
            self.assertEqual(open(path, "rb").read(), before)

    def test_only_active_unresolved_restore_blocks_csi_learning(self):
        engine = object.__new__(SensingEngine)
        key = ("receiver-a", "02:00:00:00:00:01", "csi")
        engine._persisted_calibrations = {
            key: _legacy_ruview_record(),
        }
        engine._calibration_restore_status = {}
        engine._receiver_by_id = {
            "receiver-a": {"csi_algorithm": "ruview_reference"},
        }
        self.assertFalse(engine._can_persist_csi_calibration(key))
        self.assertFalse(engine._has_pending_ruview_calibration_restores())
        engine._calibration_restore_status[key] = {"status": "pending"}
        self.assertFalse(engine._can_persist_csi_calibration(key))
        self.assertTrue(engine._has_pending_ruview_calibration_restores())
        engine._calibration_restore_status[key] = {
            "status": "waiting_for_frame_layout"}
        self.assertTrue(engine._has_pending_ruview_calibration_restores())
        engine._calibration_restore_status[key] = {"status": "rejected"}
        self.assertFalse(engine._can_persist_csi_calibration(key))
        self.assertFalse(engine._has_pending_ruview_calibration_restores())
        engine._receiver_by_id["receiver-a"]["csi_algorithm"] = "ravenscope"
        engine._calibration_restore_status[key] = {"status": "pending"}
        self.assertFalse(engine._has_pending_ruview_calibration_restores())
        engine._calibration_restore_status[key] = {"status": "restored"}
        self.assertTrue(engine._can_persist_csi_calibration(key))
        self.assertFalse(engine._has_pending_ruview_calibration_restores())

    def test_other_algorithm_record_is_retained_without_freezing_learning(self):
        engine = object.__new__(SensingEngine)
        record = _ruview_record()
        key = SensingSettingsStore._calibration_key(record)
        engine._persisted_calibrations = {key: record}
        engine._calibration_restore_status = {
            key: {
                "status": "rejected",
                "reason": "calibration_algorithm_mismatch",
            },
        }
        engine._receiver_by_id = {
            "receiver-a": {
                "type": "esp32_csi",
                "csi_algorithm": "ravenscope",
            },
        }
        engine._calibration_errors = []
        engine._receiver_identity_view = lambda _receiver_id: {
            "status": "legacy_configured",
        }
        engine._receiver_runtime_node_id = lambda _receiver_id: 7

        diagnostic = engine._calibration_restore_diagnostic("receiver-a")

        self.assertEqual(diagnostic["status"], "no_compatible_calibration")
        self.assertTrue(diagnostic["new_calibration_permitted"])
        self.assertEqual(diagnostic["incompatible_retained_count"], 1)
        self.assertEqual(
            diagnostic["incompatible_retained"][0]["algorithm"],
            "ruview_reference")
        self.assertFalse(engine._has_pending_ruview_calibration_restores())
        self.assertEqual(
            engine._pending_csi_calibration_restore_nodes(), set())

    def test_amplitude_calibration_reports_real_progress_and_completes(self):
        frames = [
            (str(sequence).encode(), ("192.0.2.10", 5005))
            for sequence in range(1, 6)
        ]
        fake_socket = _FakeSocket(frames)
        with mock.patch(
                "ravenscope.capture.csi.socket.socket",
                return_value=fake_socket):
            backend = CsiUdpBackend(node_configurations={7: {
                "allowed_sources": ["192.0.2.10/32"],
                "calibration_seconds": 30.0,
                "algorithm": "ravenscope",
            }})
        backend.parse_frame = lambda data: _frame(sequence=int(data))

        partial = backend.read().measurements[0]
        self.assertFalse(partial["calibrated"])
        self.assertEqual(partial["calibration_samples"], 4)
        self.assertEqual(partial["calibration_samples_remaining"], 1)
        backend._nodes[7].started_at -= 31.0
        fake_socket.pending = [(b"6", ("192.0.2.10", 5005))]
        observation = backend.read()

        progress = observation.measurements[0]
        self.assertTrue(progress["calibrated"])
        self.assertEqual(progress["calibration_samples"], 5)
        self.assertEqual(progress["calibration_required_samples"], 5)
        self.assertEqual(progress["calibration_samples_remaining"], 0)
        self.assertEqual(
            progress["calibration_progress_status"], "calibration_completed")
        completed = [
            event for event in backend.drain_calibration_lifecycle_events()
            if event["event"] == "calibration_completed"
        ]
        self.assertEqual(len(completed), 1)
        self.assertEqual(completed[0]["algorithm"], "ravenscope")
        self.assertEqual(completed[0]["sample_count"], 5)
        self.assertEqual(completed[0]["required_samples"], 5)
        self.assertIsNotNone(completed[0]["noise_floor"])
        backend.close()

    def test_amplitude_progress_and_blocker_diagnostics_are_actual(self):
        fake_socket = _FakeSocket([
            (b"1", ("192.0.2.10", 5005)),
            (b"2", ("192.0.2.10", 5005)),
        ])
        with mock.patch(
                "ravenscope.capture.csi.socket.socket",
                return_value=fake_socket):
            backend = CsiUdpBackend(node_configurations={7: {
                "allowed_sources": ["192.0.2.10/32"],
                "calibration_seconds": 60.0,
                "algorithm": "ravenscope",
            }})
        backend.parse_frame = lambda data: _frame(sequence=int(data))

        first = backend.read().measurements[0]
        self.assertEqual(first["calibration_samples"], 1)
        self.assertEqual(first["calibration_required_samples"], 5)
        self.assertEqual(first["calibration_samples_remaining"], 4)
        self.assertGreater(first["calibration_observation_remaining"], 0)
        self.assertEqual(
            first["calibration_progress_status"], "actively_learning")
        self.assertEqual(
            first["calibration_waiting_for"], "observation_duration")

        backend.set_calibration_frozen(
            True, reason="awaiting_saved_calibration_compatibility")
        fake_socket.pending = [(b"3", ("192.0.2.10", 5005))]
        blocked = backend.read().measurements[0]
        self.assertEqual(blocked["calibration_samples"], 1)
        self.assertEqual(
            blocked["calibration_progress_status"], "calibration_blocked")
        self.assertEqual(
            blocked["calibration_blocker_reason"],
            "awaiting_saved_calibration_compatibility")
        backend.close()

    def test_restore_diagnostics_separate_pending_incompatible_and_identity_blocked(self):
        engine = object.__new__(SensingEngine)
        record = _ruview_record()
        key = SensingSettingsStore._calibration_key(record)
        engine._persisted_calibrations = {key: record}
        engine._calibration_restore_status = {
            key: {
                "status": "waiting_for_context",
                "reason": "receiver_metadata_not_available",
            },
        }
        engine._receiver_by_id = {
            "receiver-a": {
                "type": "esp32_csi",
                "csi_algorithm": "ruview_reference",
            },
        }
        engine._calibration_errors = []
        engine._receiver_identity_view = lambda _receiver_id: {
            "status": "legacy_configured",
        }
        engine._receiver_runtime_node_id = lambda _receiver_id: 7

        pending = engine._calibration_restore_diagnostic("receiver-a")
        self.assertEqual(pending["status"], "waiting_for_metadata")
        self.assertFalse(pending["new_calibration_permitted"])

        engine._calibration_restore_status[key] = {
            "status": "waiting_for_frame_layout",
            "reason": "live_frame_layout_required",
        }
        frame_pending = engine._calibration_restore_diagnostic("receiver-a")
        self.assertEqual(frame_pending["status"], "waiting_for_frame_layout")

        engine._calibration_restore_status[key] = {
            "status": "rejected",
            "reason": "calibration_frame_layout_mismatch",
        }
        incompatible = engine._calibration_restore_diagnostic("receiver-a")
        self.assertEqual(
            incompatible["status"], "no_compatible_calibration")
        self.assertTrue(incompatible["new_calibration_permitted"])
        self.assertEqual(incompatible["incompatible_retained_count"], 1)

        engine._calibration_errors = [{
            "receiver_id": "receiver-a",
            "measurement": "csi",
            "reason": "calibration_identity_ambiguous",
        }]
        rejected = engine._calibration_restore_diagnostic("receiver-a")
        self.assertEqual(rejected["status"], "restoration_rejected")
        self.assertFalse(rejected["new_calibration_permitted"])

    def test_ambiguous_runtime_identity_is_not_applied(self):
        record = _ruview_record(bssid=None)
        key = SensingSettingsStore._calibration_key(record)
        engine = object.__new__(SensingEngine)
        engine._persisted_calibrations = {key: record}
        engine._calibration_restore_status = {}
        engine._calibration_loaded_paths = set()
        engine._calibration_errors = []
        engine._receiver_by_id = {
            "receiver-a": {
                "type": "esp32_csi",
                "csi_algorithm": "ruview_reference",
            },
        }
        engine._dynamic_csi_identity = True
        engine._receiver_identity_view = lambda _receiver_id: {
            "status": "conflict",
            "reason": "multiple receivers reported the runtime node ID",
        }
        engine._receiver_metadata_transition_pending = set()
        engine._disabled_receivers = set()
        engine._access_point_by_bssid = {}
        engine._links_by_id = {
            "csi-link": {
                "receiver": "receiver-a",
                "measurement": "csi",
                "enabled": True,
            },
        }
        engine._receiver_runtime_node_id = lambda _receiver_id: None
        engine.csi_backend = SimpleNamespace(called=False)
        engine.csi_backend.restore_calibration_record = (
            lambda *_args: setattr(engine.csi_backend, "called", True))

        engine._restore_persisted_calibrations()

        self.assertFalse(engine.csi_backend.called)
        self.assertEqual(
            engine._calibration_restore_status[key]["reason"],
            "calibration_identity_ambiguous")
        diagnostic = engine._calibration_restore_diagnostic("receiver-a")
        self.assertEqual(diagnostic["status"], "restoration_rejected")
        self.assertFalse(diagnostic["new_calibration_permitted"])

    def test_single_frame_layout_mismatch_is_retained_and_learning_can_start(self):
        record = _ruview_record(bssid=None)
        key = SensingSettingsStore._calibration_key(record)
        engine = object.__new__(SensingEngine)
        engine._persisted_calibrations = {key: record}
        engine._calibration_restore_status = {}
        engine._calibration_loaded_paths = set()
        engine._calibration_errors = []
        engine._receiver_by_id = {
            "receiver-a": {
                "type": "esp32_csi",
                "csi_algorithm": "ruview_reference",
            },
        }
        engine._csi_receiver_by_node = {7: "receiver-a"}
        engine._receiver_metadata_transition_pending = set()
        engine._disabled_receivers = set()
        engine._access_point_by_bssid = {}
        engine._links_by_id = {
            "csi-link": {
                "receiver": "receiver-a",
                "measurement": "csi",
                "enabled": True,
            },
        }
        engine._receiver_runtime_node_id = lambda _receiver_id: 7
        engine._receiver_identity_view = lambda _receiver_id: {
            "status": "legacy_configured",
        }
        engine.csi_backend = SimpleNamespace(called=False)
        engine.csi_backend.restore_calibration_record = (
            lambda *_args: setattr(engine.csi_backend, "called", True))
        observation = SimpleNamespace(measurements=[{
            "node_id": 7,
            "antennas": 1,
            "subcarriers": 64,
            "frequency_mhz": 2412,
            "ppdu_type": 0,
        }])

        engine._restore_persisted_calibrations(observation=observation)

        self.assertFalse(engine.csi_backend.called)
        self.assertEqual(
            engine._calibration_restore_status[key]["reason"],
            "calibration_frame_layout_mismatch")
        diagnostic = engine._calibration_restore_diagnostic("receiver-a")
        self.assertEqual(
            diagnostic["status"], "no_compatible_calibration")
        self.assertTrue(diagnostic["new_calibration_permitted"])

    def test_repeated_algorithm_switches_restore_coexisting_records_and_keep_rssi(self):
        ruview = _ruview_record(bssid=None)
        ruview["calibration_context"].update({
            "stable_receiver_id": "receiver-a",
            "runtime_node_id": 7,
        })
        amplitude = {
            "receiver_id": "receiver-a",
            "bssid": None,
            "measurement": "csi",
            "algorithm": "ravenscope",
            "algorithm_version": 1,
            "baseline": 0.125,
            "noise_floor": 0.125,
            "context_id": None,
        }
        topology = {
            "access_points": [{
                "id": "ap-a",
                "name": "AP A",
                "location": "Test room C",
                "bssids": ["02:00:00:00:00:01"],
            }],
            "receivers": [{
                "id": "receiver-a",
                "name": "Receiver A",
                "type": "esp32_csi",
                "location": "Test room C",
                "node_id": 7,
                "allowed_sources": ["192.0.2.0/24"],
                "bind_address": "127.0.0.1",
                "port": 5005,
                "calibration_seconds": 0.0,
                "csi_algorithm": "ruview_reference",
            }],
            "sensing_links": [
                {
                    "id": "receiver-a-csi",
                    "receiver": "receiver-a",
                    "measurement": "csi",
                    "enabled": True,
                },
            ],
        }

        with tempfile.TemporaryDirectory() as directory:
            topology_path = os.path.join(directory, "topology.yaml")
            settings = SensingSettingsStore(
                os.path.join(directory, "sensing-settings.json"))
            settings.save_calibration_record(ruview)
            settings.save_calibration_record(amplitude)
            with open(topology_path, "w", encoding="utf-8") as stream:
                stream.write("")
            save_topology(topology_path, topology)
            fake_socket = _FakeSocket()
            with mock.patch(
                    "ravenscope.capture.csi.socket.socket",
                    return_value=fake_socket):
                backend = CsiUdpBackend(node_configurations={7: {
                    "allowed_sources": ["192.0.2.0/24"],
                    "calibration_seconds": 0.0,
                    "algorithm": "ruview_reference",
                }})
            backend.set_receiver_configurations = None
            backend.parse_frame = lambda data: _frame(sequence=int(data))
            engine = SensingEngine(
                NoRssiBackend(), topology_config_path=topology_path,
                sensing_settings_store=settings, csi_backend=backend,
                control_enabled=True)
            rssi_processor = SimpleNamespace(
                baseline=-54.0, noise_floor=1.25)
            engine._receiver_rssi_processors["receiver-a"] = rssi_processor
            engine._receiver_rssi_calibrated.add("receiver-a")
            engine._last_receiver_rssi_measurements = [{
                "receiver_id": "receiver-a", "rssi_dbm": -54.0,
                "calibrated": True,
            }]
            sequence = 1
            try:
                self.assertEqual(
                    len(settings.load()["calibrations"]), 2)

                for selected in (
                        "ravenscope", "ruview_reference",
                        "ravenscope", "ruview_reference"):
                    engine.set_csi_algorithm("receiver-a", selected)
                    selected_record = (
                        amplitude if selected == "ravenscope" else ruview)
                    selected_key = SensingSettingsStore._calibration_key(
                        selected_record)
                    self.assertIn(
                        selected_key, engine._calibration_restore_status)
                    self.assertEqual(
                        engine._receiver_rssi_processors["receiver-a"],
                        rssi_processor)
                    self.assertIn(
                        "receiver-a", engine._receiver_rssi_calibrated)
                    self.assertEqual(
                        engine._last_receiver_rssi_measurements[0][
                            "rssi_dbm"], -54.0)

                    fake_socket.pending = [
                        (str(sequence).encode(), ("192.0.2.10", 5005)),
                    ]
                    sequence += 1
                    observation = backend.read()
                    engine._restore_persisted_calibrations(
                        observation=observation)
                    engine._sync_csi_calibration_restore_status()
                    self.assertEqual(
                        backend.calibration_restore_status(7)["status"],
                        "restored",
                        msg=(
                            f"algorithm={selected}, engine="
                            f"{engine._calibration_restore_status.get(selected_key)}, "
                            f"backend={backend.calibration_restore_status(7)}"))
                    lifecycle = backend.drain_calibration_lifecycle_events()
                    self.assertEqual(
                        sum(event["event"] == "calibration_restore_accepted"
                            for event in lifecycle),
                        1)
                    self.assertFalse(any(
                        event["event"] in (
                            "calibration_started", "calibration_completed")
                        for event in lifecycle))
                    if selected == "ruview_reference":
                        self.assertEqual(
                            backend._nodes[7].ruview.calibration_count, 1200)
                        self.assertEqual(
                            backend._nodes[7].ruview.calibration_mean, 0.2)
                        self.assertEqual(
                            backend._nodes[7].ruview.calibration_sigma, 0.1)
                    else:
                        self.assertEqual(
                            backend._nodes[7].noise_floor, 0.125)

                rows = settings.load()["calibrations"]
                self.assertEqual(len(rows), 2)
                self.assertEqual(
                    {row["algorithm"] for row in rows},
                    {"ravenscope", "ruview_reference"})
                persisted_ruview = next(
                    row for row in rows
                    if row["algorithm"] == "ruview_reference")
                self.assertEqual(
                    persisted_ruview["processor_state"]["calibration_count"],
                    1200)
            finally:
                backend.close()

    def test_engine_rejects_a_radio_context_mismatch(self):
        engine = object.__new__(SensingEngine)
        row = _ruview_record()
        key = (row["receiver_id"], row["bssid"], "csi")
        engine._persisted_calibrations = {key: row}
        engine._calibration_loaded_paths = set()
        engine._calibration_restore_status = {}
        engine._calibration_errors = []
        engine._receiver_by_id = {
            "receiver-a": {
                "type": "esp32_csi",
                "management_address": "192.0.2.20",
                "csi_algorithm": "ruview_reference",
            },
        }
        engine._receiver_metadata_transition_pending = set()
        engine._disabled_receivers = set()
        engine._access_point_by_bssid = {row["bssid"]: {}}
        engine._links_by_id = {
            "csi-link": {
                "receiver": "receiver-a",
                "measurement": "csi",
                "enabled": True,
            },
        }
        engine._rssi_receiver_id = None
        engine._receiver_metadata_state = lambda _receiver_id: {
            "metadata": {"channel": 6},
            "status": "fresh",
        }
        engine._receiver_metadata_view = lambda _receiver_id: {
            "metadata_freshness": "fresh",
            "source_context_id": "different-radio-context",
            "channel": 6,
        }
        engine._receiver_radio_link_context_id = (
            lambda _receiver_id, _view: "different-radio-context")
        engine._receiver_source_bssid = (
            lambda _receiver_id: row["bssid"])
        engine._receiver_runtime_node_id = lambda _receiver_id: 7

        class Backend:
            called = False

            def restore_calibration_record(self, _node_id, _record):
                self.called = True
                return {"status": "pending", "reason": None}

        engine.csi_backend = Backend()
        engine._restore_persisted_calibrations()
        self.assertFalse(engine.csi_backend.called)
        self.assertEqual(
            engine._calibration_restore_status[key]["reason"],
            "radio_context_mismatch")

        unsupported = copy.deepcopy(row)
        unsupported["algorithm_version"] = 99
        unsupported_key = SensingSettingsStore._calibration_key(unsupported)
        engine._persisted_calibrations = {unsupported_key: unsupported}
        engine._calibration_loaded_paths.clear()
        engine._calibration_restore_status.clear()
        engine.csi_backend.called = False
        engine._restore_persisted_calibrations()
        self.assertFalse(engine.csi_backend.called)
        self.assertEqual(
            engine._calibration_restore_status[unsupported_key]["reason"],
            "calibration_algorithm_version_unsupported")

        unsupported_schema = copy.deepcopy(row)
        unsupported_schema["radio_context_schema_version"] = 99
        unsupported_schema_key = SensingSettingsStore._calibration_key(
            unsupported_schema)
        engine._persisted_calibrations = {
            unsupported_schema_key: unsupported_schema}
        engine._calibration_loaded_paths.clear()
        engine._calibration_restore_status.clear()
        engine._restore_persisted_calibrations()
        self.assertFalse(engine.csi_backend.called)
        self.assertEqual(
            engine._calibration_restore_status[
                unsupported_schema_key]["reason"],
            "radio_context_schema_version_unsupported")

    def test_legacy_restore_waits_for_fresh_identity_and_layout_before_migration(self):
        bssid = "02:00:00:00:00:01"
        record = _legacy_ruview_record(bssid=bssid)
        topology = {
            "access_points": [{
                "id": "ap-a", "name": "AP A", "location": "Test room C",
                "bssids": [bssid],
            }],
            "receivers": [{
                "id": "receiver-a", "name": "Receiver A",
                "type": "esp32_csi", "location": "Test room C",
                "node_id": 7, "management_address": "192.0.2.10",
                "allowed_sources": ["192.0.2.10/32"],
                "calibration_seconds": 30.0,
                "csi_algorithm": "ruview_reference",
            }],
            "sensing_links": [{
                "id": "receiver-a-csi", "receiver": "receiver-a",
                "measurement": "csi", "enabled": True,
            }],
        }

        with tempfile.TemporaryDirectory() as directory:
            settings = SensingSettingsStore(
                os.path.join(directory, "sensing-settings.json"))
            event_store = Store(os.path.join(directory, "events.db"))
            settings.save_calibration_record(record)
            alternate_layout = copy.deepcopy(record)
            alternate_layout["calibration_context"]["frame_layout"][
                "frequency_mhz"] = 2412
            settings.save_calibration_record(alternate_layout)
            fake_socket = _FakeSocket([
                (b"first", ("192.0.2.10", 5005)),
            ])
            with mock.patch(
                    "ravenscope.capture.csi.socket.socket",
                    return_value=fake_socket):
                backend = CsiUdpBackend(receiver_configurations={
                    "receiver-a": {
                        "allowed_sources": ["192.0.2.10/32"],
                        "calibration_seconds": 30.0,
                        "algorithm": "ruview_reference",
                        "ruview_top_k": 8,
                        "ruview_presence_threshold": 0.0,
                        "ruview_max_subcarriers": 128,
                    }})
            backend.parse_frame = lambda _data: _frame(sequence=1)
            engine = SensingEngine(
                NoRssiBackend(), store=event_store, topology_config=topology,
                sensing_settings_store=settings, csi_backend=backend)
            key = SensingSettingsStore._calibration_key(record)
            try:
                self.assertEqual(
                    engine._calibration_restore_status[key],
                    {
                        "status": "waiting_for_context",
                        "reason": "receiver_metadata_not_available",
                    })
                metadata = {
                    "node_id": 7,
                    "filter_mac": bssid,
                    "effective_filter_mac": bssid,
                    "wifi_bssid": bssid,
                    "connected_bssid": bssid,
                    "channel": 6,
                    "wifi_connected": True,
                }
                state = {
                    "status": "stale",
                    "last_success_at": 1.0,
                    "last_attempt_at": 1.0,
                    "last_error": "",
                    "metadata": metadata,
                    "reported_fields": list(metadata),
                    "invalid_fields": [],
                }

                def publish_metadata():
                    with engine._receiver_metadata_poller._lock:
                        engine._receiver_metadata_poller._states[
                            "receiver-a"] = dict(state)
                    engine._metadata_updates.put(("receiver-a", dict(state)))
                    engine._apply_receiver_metadata_updates()

                publish_metadata()
                self.assertEqual(
                    engine._calibration_restore_status[key]["reason"],
                    "receiver_metadata_not_fresh")
                self.assertNotIn(7, backend._pending_calibration_records)

                state["status"] = "fresh"
                publish_metadata()
                self.assertNotIn(7, backend._pending_calibration_records)
                self.assertEqual(
                    engine._calibration_restore_status[key]["reason"],
                    "live_frame_layout_required")
                backend.set_calibration_frozen(True)
                observation = backend.read()
                engine._restore_persisted_calibrations(
                    observation=observation)
                self.assertTrue(
                    backend._nodes[7].ruview.calibrated)
                self.assertEqual(
                    backend._nodes[7].ruview.calibration_count, 1200)
                engine._record_csi_backend_lifecycle_events()
                engine._complete_csi_context_schema_updates(observation)

                saved_rows = settings.load()["calibrations"]
                saved = next(
                    row for row in saved_rows
                    if row["calibration_context"]["frame_layout"][
                        "frequency_mhz"] == 2437)
                self.assertEqual(
                    saved["radio_context_schema_version"],
                    RADIO_CONTEXT_SCHEMA_CURRENT)
                self.assertEqual(
                    saved["context_id"],
                    radio_context_hash(
                        bssid, 6,
                        schema_version=RADIO_CONTEXT_SCHEMA_CURRENT))
                self.assertEqual(
                    saved["processor_state"], record["processor_state"])
                retained_alternate = next(
                    row for row in saved_rows
                    if row["calibration_context"]["frame_layout"][
                        "frequency_mhz"] == 2412)
                self.assertEqual(
                    retained_alternate["radio_context_schema_version"],
                    RADIO_CONTEXT_SCHEMA_LEGACY)
                self.assertEqual(
                    retained_alternate["processor_state"],
                    alternate_layout["processor_state"])
                self.assertEqual(
                    backend.calibration_restore_status(7),
                    {"status": "restored", "reason": None})
                self.assertEqual(
                    engine._calibration_migration_pending, {})
                lifecycle = [
                    kind for _timestamp, kind, _detail
                    in event_store.recent_events(50)
                ]
                self.assertIn("calibration_restore_accepted", lifecycle)
                self.assertIn("calibration_persisted", lifecycle)
            finally:
                engine.stop()
                event_store.close()

    def test_same_context_csi_reconnect_restores_saved_ruview_calibration(self):
        bssid = "02:00:00:00:00:01"
        context_id = hashlib.sha256(json.dumps(
            {
                "effective_filter_mac": bssid,
                "channel": 6,
            },
            sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()[:16]
        record = _ruview_record(bssid=bssid, context_id=context_id)
        record["radio_context_schema_version"] = (
            RADIO_CONTEXT_SCHEMA_CURRENT)
        record["calibration_context"].update({
            "stable_receiver_id": "receiver-a",
            "runtime_node_id": 7,
            "effective_filter_mac": bssid,
        })
        topology = {
            "access_points": [{
                "id": "ap-a", "name": "AP A", "location": "Test room C",
                "bssids": [bssid],
            }],
            "receivers": [{
                "id": "receiver-a", "name": "Receiver A",
                "type": "esp32_csi", "location": "Test room C",
                "node_id": 7, "management_address": "192.0.2.10",
                "allowed_sources": ["192.0.2.10/32"],
                "calibration_seconds": 30.0,
                "csi_algorithm": "ruview_reference",
            }],
            "sensing_links": [{
                "id": "receiver-a-csi", "receiver": "receiver-a",
                "measurement": "csi", "enabled": True,
            }],
        }

        with tempfile.TemporaryDirectory() as directory:
            settings = SensingSettingsStore(
                os.path.join(directory, "sensing-settings.json"))
            settings.save_calibration_record(record)
            fake_socket = _FakeSocket([
                (b"first", ("192.0.2.10", 5005)),
            ])
            with mock.patch(
                    "ravenscope.capture.csi.socket.socket",
                    return_value=fake_socket):
                backend = CsiUdpBackend(receiver_configurations={
                    "receiver-a": {
                    "allowed_sources": ["192.0.2.10/32"],
                    "calibration_seconds": 30.0,
                    "algorithm": "ruview_reference",
                    "ruview_top_k": 8,
                    "ruview_presence_threshold": 0.0,
                    "ruview_max_subcarriers": 128,
                    }})
            backend.parse_frame = lambda _data: _frame(sequence=1)
            engine = SensingEngine(
                NoRssiBackend(), topology_config=topology,
                sensing_settings_store=settings, csi_backend=backend)
            try:
                self.assertEqual(
                    engine._calibration_restore_status[
                        SensingSettingsStore._calibration_key(
                            record)]["status"],
                    "waiting_for_context")
                metadata = {
                    "node_id": 7,
                    "filter_mac": bssid,
                    "effective_filter_mac": bssid,
                    "wifi_bssid": bssid,
                    "connected_bssid": bssid,
                    "channel": 6,
                    "wifi_connected": True,
                }
                state = {
                    "status": "fresh",
                    "last_success_at": 1.0,
                    "last_attempt_at": 1.0,
                    "last_error": "",
                    "metadata": metadata,
                    "reported_fields": list(metadata),
                    "invalid_fields": [],
                }

                def publish_fresh_metadata():
                    with engine._receiver_metadata_poller._lock:
                        engine._receiver_metadata_poller._states[
                            "receiver-a"] = state
                    engine._metadata_updates.put(("receiver-a", state))
                    engine._apply_receiver_metadata_updates()

                publish_fresh_metadata()
                first = backend.read()
                self.assertTrue(
                    first.measurements[0]["ruview_baseline_calibrated"])
                self.assertEqual(
                    first.measurements[0]["ruview_calibration_frames"], 1200)

                engine._request_metadata_for_csi_reconnect(
                    SimpleNamespace(measurements=[{
                        "node_id": 7, "connected": True,
                    }]))
                lost = engine._request_metadata_for_csi_reconnect(
                    SimpleNamespace(measurements=[{
                        "node_id": 7, "connected": False,
                    }]))
                self.assertEqual(lost, {"receiver-a"})
                self.assertNotIn(7, backend._nodes)

                resumed = engine._request_metadata_for_csi_reconnect(
                    SimpleNamespace(measurements=[{
                        "node_id": 7, "connected": True,
                    }]))
                self.assertEqual(resumed, {"receiver-a"})
                self.assertIn(
                    "receiver-a",
                    engine._receiver_metadata_transition_pending)
                publish_fresh_metadata()
                self.assertNotIn(
                    "receiver-a",
                    engine._receiver_metadata_transition_pending)
                self.assertIn(7, backend._pending_calibration_records)

                fake_socket.pending.append(
                    (b"resumed", ("192.0.2.10", 5005)))
                backend.parse_frame = lambda _data: _frame(sequence=2)
                after_reconnect = backend.read()
                self.assertTrue(
                    after_reconnect.measurements[0][
                        "ruview_baseline_calibrated"])
                self.assertEqual(
                    after_reconnect.measurements[0][
                        "ruview_calibration_frames"], 1200)
                self.assertEqual(
                    backend.calibration_restore_status(7),
                    {"status": "restored", "reason": None})
            finally:
                engine.stop()


if __name__ == "__main__":
    unittest.main()
