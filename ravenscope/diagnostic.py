"""Read-only capture and ground-truth annotations for RSSI diagnostics.

This module only reads the running RavenScope state API. Ground-truth labels
are stored in capture metadata or a separate annotations sidecar; they are
never sent to the sensing engine or fingerprint classifier.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from urllib.error import URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


def _validate_state_api_url(url):
    """Reject non-HTTP(S) URLs before opening a diagnostic API endpoint."""
    if not isinstance(url, str):
        raise ValueError("state API URL must be an HTTP(S) URL")
    try:
        parsed = urlsplit(url)
        hostname = parsed.hostname
    except ValueError as exc:
        raise ValueError("state API URL must be a valid HTTP(S) URL") from exc
    if parsed.scheme.lower() not in ("http", "https") or not hostname:
        raise ValueError("state API URL must be an HTTP(S) URL with a host")
    return url


class _HttpOnlyRedirectHandler(HTTPRedirectHandler):
    """Keep redirects inside the same HTTP(S)-only URL policy."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved_url = urljoin(req.full_url, newurl)
        _validate_state_api_url(resolved_url)
        return super().redirect_request(
            req, fp, code, msg, headers, resolved_url)


_HTTP_OPENER = build_opener(_HttpOnlyRedirectHandler)


def _number(value):
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def _expected_paths(snapshot):
    receivers = {
        link.get("receiver")
        for link in snapshot.get("sensing_links", ())
        if link.get("enabled", True) and link.get("measurement") == "rssi"
        and link.get("receiver")
    }
    paths = set()
    for receiver_id in receivers:
        for access_point in snapshot.get("access_points", ()):
            for bssid in access_point.get("bssids", ()):
                if isinstance(bssid, str):
                    paths.add((receiver_id, bssid.upper()))
    if not paths:
        paths.update(
            (measurement.get("receiver_id"), measurement.get("bssid", "").upper())
            for measurement in snapshot.get("sensing_measurements", ())
            if measurement.get("signal_type") == "rssi"
            and measurement.get("receiver_id") and measurement.get("bssid")
        )
    return paths


def _link_by_path(snapshot, measurement):
    bssid = str(measurement.get("bssid", "")).upper()
    links = snapshot.get("links", ())
    for link in links:
        if str(link.get("bssid", "")).upper() == bssid and bssid:
            return link

    ap_names = {
        str(bssid_value).upper(): access_point.get("name")
        for access_point in snapshot.get("access_points", ())
        for bssid_value in access_point.get("bssids", ())
    }
    ap_name = ap_names.get(bssid) or measurement.get("access_point_name")
    band = measurement.get("band")
    for link in links:
        if ((link.get("physical_ap") or link.get("name")) == ap_name
                and link.get("band") == band):
            return link
    return None


def diagnostic_record(snapshot, label, request_started, response_received,
                      previous_baselines=None, previous_fresh=None,
                      gap_threshold=1.2, previous_snapshot_ts=None,
                      reference_baselines=None):
    """Convert an API snapshot into a timestamped, analysis-ready record."""
    previous_baselines = previous_baselines if previous_baselines is not None else {}
    previous_fresh = previous_fresh if previous_fresh is not None else {}
    reference_baselines = (
        reference_baselines if reference_baselines is not None else {})
    measurements = []
    observed_paths = set()

    for raw in snapshot.get("sensing_measurements", ()):
        if raw.get("signal_type") != "rssi":
            continue
        receiver = raw.get("receiver_id")
        bssid = str(raw.get("bssid", "")).upper()
        if not receiver or not bssid:
            continue
        path = (receiver, bssid)
        observed_paths.add(path)
        source_ts = _number(raw.get("ts"))
        value = _number(raw.get("value"))
        baseline = _number(raw.get("baseline"))
        key = receiver + "|" + bssid
        link = _link_by_path(snapshot, raw)
        sample_age = _number(raw.get("sample_age"))
        source_gap = None
        new_observation = False
        if raw.get("fresh") and source_ts is not None:
            previous_ts = previous_fresh.get(key)
            new_observation = (
                previous_ts is None or source_ts > previous_ts + 0.0002)
            if previous_ts is not None and new_observation:
                source_gap = source_ts - previous_ts
            if new_observation:
                previous_fresh[key] = source_ts

        previous_baseline = previous_baselines.get(key)
        if baseline is not None:
            reference_baselines.setdefault(key, baseline)
        baseline_delta = (
            baseline - previous_baseline
            if baseline is not None and previous_baseline is not None else None)
        if baseline is not None:
            previous_baselines[key] = baseline
        unit = raw.get("unit", snapshot.get("unit"))
        deviation_unit = (
            "dB" if unit == "dBm" else
            "pseudo-dB" if isinstance(unit, str) and unit.startswith("pseudo-dBm")
            else unit)

        measurements.append({
            "receiver_id": receiver,
            "bssid": bssid,
            "access_point_id": raw.get("access_point_id"),
            "access_point_name": raw.get("access_point_name"),
            "band": raw.get("band"),
            "source_observation_ts": source_ts,
            "reported_source_age_seconds": sample_age,
            "derived_source_age_seconds": (
                max(0.0, response_received - source_ts)
                if source_ts is not None else None),
            "fresh": bool(raw.get("fresh")),
            "freshness": raw.get("freshness", "unknown"),
            "connected": bool(raw.get("connected")),
            "rssi": value,
            "rssi_unit": unit,
            "baseline": baseline,
            "baseline_unit": unit,
            "adaptive_baseline": baseline,
            "session_reference_baseline": reference_baselines.get(key),
            "baseline_delta": baseline_delta,
            "baseline_delta_unit": deviation_unit,
            "deviation": (
                value - baseline
                if value is not None and baseline is not None else None),
            "deviation_unit": deviation_unit,
            "unit": unit,
            "motion_energy": _number(link.get("energy")) if link else None,
            "motion_energy_unit": "score (0-1)" if link else None,
            "coherence": _number(link.get("coherence")) if link else None,
            "reliable": link.get("reliable") if link else None,
            "link_sample_age_seconds": (
                _number(link.get("sample_age")) if link else None),
            "source_gap_seconds": source_gap,
            "gap_detected": (
                source_gap is not None and source_gap > gap_threshold),
            "new_observation": new_observation,
        })

    expected_paths = _expected_paths(snapshot)
    missing = expected_paths - observed_paths
    unavailable = {
        (item["receiver_id"], item["bssid"])
        for item in measurements
        if not item["connected"] or item["freshness"] == "unavailable"
    }
    nonfresh = {
        (item["receiver_id"], item["bssid"])
        for item in measurements if not item["fresh"]
    }
    sample_completion_ts = _number(snapshot.get("ts"))
    return {
        "record_type": "sample",
        "session_label": label,
        "request_started_at": request_started,
        "response_received_at": response_received,
        "request_duration_seconds": max(0.0, response_received - request_started),
        # Keep backend and HTTP timestamps separate so their relationship can
        # be checked rather than assuming they are identical.
        "backend_sample_completion_ts": sample_completion_ts,
        "backend_sample_advanced": (
            sample_completion_ts is not None and
            (previous_snapshot_ts is None or
             sample_completion_ts > previous_snapshot_ts + 0.0002)),
        "state": snapshot.get("state", "UNKNOWN"),
        "energy": _number(snapshot.get("energy")),
        "energy_unit": "score (0-1)",
        "mode_status": snapshot.get("mode_status"),
        "sensing_mode": snapshot.get("sensing_mode"),
        "active_technology": snapshot.get("active_technology"),
        "motion_thresholds": snapshot.get("motion_thresholds", {}),
        "unit": snapshot.get("unit"),
        "n_links": snapshot.get("n_links"),
        "n_reliable": snapshot.get("n_reliable"),
        "links": snapshot.get("links", []),
        "sensor_health": snapshot.get("sensor_health", {}),
        "receivers": snapshot.get("receivers", []),
        "measurements": measurements,
        "expected_path_count": len(expected_paths),
        "missing_paths": [
            {"receiver_id": receiver, "bssid": bssid}
            for receiver, bssid in sorted(missing)
        ],
        "unavailable_paths": [
            {"receiver_id": receiver, "bssid": bssid}
            for receiver, bssid in sorted(unavailable | missing)
        ],
        "nonfresh_paths": [
            {"receiver_id": receiver, "bssid": bssid}
            for receiver, bssid in sorted(nonfresh)
        ],
    }


def _write_record(output, record):
    output.write(json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n")
    output.flush()


def capture(url, label, duration, output_path, poll_interval=0.2,
            gap_threshold=1.2, timeout=5.0):
    url = _validate_state_api_url(url)
    if label not in ("EMPTY", "MOTION"):
        raise ValueError("label must be EMPTY or MOTION")
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError("duration must be finite and positive")
    if not math.isfinite(poll_interval) or poll_interval <= 0:
        raise ValueError("poll interval must be finite and positive")

    started_wall = time.time()
    started_mono = time.monotonic()
    previous_baselines = {}
    previous_fresh = {}
    reference_baselines = {}
    previous_snapshot_ts = None
    previous_state = None
    errors = 0
    polls = 0
    next_poll = started_mono

    with open(output_path, "x", encoding="utf-8") as output:
        _write_record(output, {
            "record_type": "session_start",
            "session_label": label,
            "started_at": started_wall,
            "duration_seconds": duration,
            "poll_interval_seconds": poll_interval,
            "gap_threshold_seconds": gap_threshold,
            "api_url": url,
            "ground_truth_note": (
                "EMPTY means no intentional movement; MOTION walking intervals "
                "must be recorded in the separate .annotations.jsonl sidecar."),
            "reference_baseline_kind": (
                "session-start observed adaptive baseline; the API does not "
                "expose the original calibration baseline separately."),
        })
        deadline = started_mono + duration
        while time.monotonic() < deadline:
            request_started = time.time()
            try:
                with _HTTP_OPENER.open(Request(url), timeout=timeout) as response:
                    snapshot = json.loads(response.read().decode("utf-8"))
                response_received = time.time()
                if not isinstance(snapshot, dict):
                    raise ValueError("state API response must be a JSON object")
                record = diagnostic_record(
                    snapshot, label, request_started, response_received,
                    previous_baselines, previous_fresh, gap_threshold,
                    previous_snapshot_ts, reference_baselines)
                previous_snapshot_ts = record["backend_sample_completion_ts"]
                _write_record(output, record)
                current_state = record["state"]
                if previous_state is None:
                    _write_record(output, {
                        "record_type": "state_observed",
                        "session_label": label,
                        "ts": response_received,
                        "to": current_state,
                        "source": "first diagnostic poll",
                    })
                elif current_state != previous_state:
                    _write_record(output, {
                        "record_type": "state_transition",
                        "session_label": label,
                        "ts": response_received,
                        "from": previous_state,
                        "to": current_state,
                        "source": "diagnostic polling",
                    })
                previous_state = current_state
            except (OSError, URLError, ValueError, json.JSONDecodeError) as exc:
                errors += 1
                _write_record(output, {
                    "record_type": "poll_error",
                    "session_label": label,
                    "request_started_at": request_started,
                    "response_received_at": time.time(),
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                })
            polls += 1
            next_poll += poll_interval
            time.sleep(max(0.0, next_poll - time.monotonic()))

        finished_wall = time.time()
        _write_record(output, {
            "record_type": "session_end",
            "session_label": label,
            "finished_at": finished_wall,
            "elapsed_seconds": time.monotonic() - started_mono,
            "polls": polls,
            "api_errors": errors,
            "annotation_file": os.path.basename(output_path) + ".annotations.jsonl",
        })
    return polls, errors


def annotate(output_path, event, note=""):
    events = {
        "walking-start": "walking_start",
        "walking-end": "walking_end",
        "unplanned-movement-start": "unplanned_movement_start",
        "unplanned-movement-end": "unplanned_movement_end",
        "note": "note",
    }
    if event not in events:
        raise ValueError("unknown annotation event")
    if not os.path.isfile(output_path):
        raise ValueError("capture file does not exist")
    annotation_path = output_path + ".annotations.jsonl"
    record = {
        "record_type": "ground_truth_event",
        "event": events[event],
        "ts": time.time(),
        "monotonic_ts": time.monotonic(),
        "note": note,
    }
    encoded = json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n"
    descriptor = os.open(
        annotation_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(descriptor, encoded.encode("utf-8"))
    finally:
        os.close(descriptor)
    return annotation_path


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="raven-scope-diagnostic",
        description="Capture read-only RSSI evidence and separate ground-truth labels.")
    commands = parser.add_subparsers(dest="command", required=True)
    capture_parser = commands.add_parser("capture", help="capture state API data")
    capture_parser.add_argument("--url", default="http://127.0.0.1:8731/api/state")
    capture_parser.add_argument("--label", choices=("EMPTY", "MOTION"), required=True)
    capture_parser.add_argument(
        "--duration", type=float, default=None,
        help="seconds (defaults to 900 for EMPTY or 300 for MOTION)")
    capture_parser.add_argument("--poll-interval", type=float, default=0.2)
    capture_parser.add_argument("--gap-threshold", type=float, default=1.2)
    capture_parser.add_argument("--timeout", type=float, default=5.0)
    capture_parser.add_argument("--output", required=True)

    annotation_parser = commands.add_parser(
        "annotate", help="append a ground-truth marker to a sidecar")
    annotation_parser.add_argument("--capture", required=True)
    annotation_parser.add_argument(
        "--event", choices=(
            "walking-start", "walking-end",
            "unplanned-movement-start", "unplanned-movement-end", "note"),
        required=True)
    annotation_parser.add_argument("--note", default="")
    args = parser.parse_args(argv)

    try:
        if args.command == "capture":
            duration = args.duration
            if duration is None:
                duration = 900.0 if args.label == "EMPTY" else 300.0
            polls, errors = capture(
                args.url, args.label, duration, args.output,
                args.poll_interval, args.gap_threshold, args.timeout)
            print(f"Captured {polls} polls with {errors} API errors to {args.output}")
            return 0
        path = annotate(args.capture, args.event, args.note)
        print(f"Ground-truth marker appended to {path}")
        return 0
    except (OSError, ValueError) as exc:
        print(f"diagnostic capture failed: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
