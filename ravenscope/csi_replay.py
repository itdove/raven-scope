"""Replay a recorded CSI I/Q stream through RavenScope and RuView reference DSP."""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from collections import defaultdict
from typing import Optional

from .capture.csi import (
    CsiFrame, RuViewReferenceProcessor, _CSI_FIRST_WORD_SANITIZED,
    _NodeCalibration,
)


_CAPTURE_FORMAT = "ravenscope-csi-iq-jsonl"
_LABEL_ALIASES = {
    "quiet": "quiet",
    "still": "quiet",
    "stillness": "quiet",
    "empty": "quiet",
    "movement": "movement",
    "walking": "movement",
    "motion": "movement",
}


def _percentile(values, fraction: float) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(float(value) for value in values)
    position = (len(ordered) - 1) * fraction
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[lower]
    return ordered[lower] * (upper - position) + ordered[upper] * (
        position - lower)


def _stats(values) -> dict:
    values = [float(value) for value in values if value is not None]
    if not values:
        return {
            "count": 0, "min": None, "mean": None, "p50": None,
            "p95": None, "max": None,
        }
    return {
        "count": len(values),
        "min": min(values),
        "mean": statistics.fmean(values),
        "p50": _percentile(values, 0.50),
        "p95": _percentile(values, 0.95),
        "max": max(values),
    }


def _frame_from_record(record: dict, line_number: int) -> CsiFrame:
    try:
        node_id = int(record["node_id"])
        antennas = int(record["antennas"])
        subcarriers = int(record["subcarriers"])
        frequency_mhz = int(record.get("frequency_mhz", 0))
        sequence = int(record["sequence"])
        rssi_dbm = int(record["rssi_dbm"])
        noise_floor_dbm = int(record["noise_floor_dbm"])
        ppdu_type = int(record.get("ppdu_type", 0))
        flags = int(record.get("flags", 0))
        raw_pairs = record["iq_pairs"]
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise ValueError(
            f"line {line_number}: invalid CSI frame metadata") from exc
    if (not isinstance(raw_pairs, list) or
            not 0 <= node_id <= 255 or not 1 <= antennas <= 4 or
            not 16 <= subcarriers <= 512 or
            len(raw_pairs) != antennas * subcarriers or
            not 0 <= sequence <= 0xFFFFFFFF or
            not -127 <= rssi_dbm <= 0 or
            not -127 <= noise_floor_dbm <= 0 or
            (frequency_mhz != 0 and not 2300 <= frequency_mhz <= 7125)):
        raise ValueError(f"line {line_number}: CSI frame metadata out of range")

    iq_pairs = []
    amplitudes = []
    phases = []
    try:
        for index, pair in enumerate(raw_pairs):
            if len(pair) != 2:
                raise ValueError
            in_phase, quadrature = int(pair[0]), int(pair[1])
            if not -128 <= in_phase <= 127 or not -128 <= quadrature <= 127:
                raise ValueError
            iq_pairs.append((in_phase, quadrature))
            if flags & _CSI_FIRST_WORD_SANITIZED and index < 2:
                phases.append(None)
                continue
            amplitudes.append(math.hypot(in_phase, quadrature))
            phases.append(
                math.atan2(quadrature, in_phase)
                if in_phase or quadrature else None)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"line {line_number}: invalid signed I/Q pairs") from exc
    if len(amplitudes) < 8:
        raise ValueError(f"line {line_number}: CSI frame has too few valid pairs")
    return CsiFrame(
        node_id=node_id, antennas=antennas, subcarriers=subcarriers,
        frequency_mhz=frequency_mhz, sequence=sequence,
        rssi_dbm=rssi_dbm, noise_floor_dbm=noise_floor_dbm,
        ppdu_type=ppdu_type, flags=flags, iq_pairs=tuple(iq_pairs),
        amplitudes=tuple(amplitudes), phases=tuple(phases))


def _read_capture(path: str):
    header = None
    frames = []
    capture_end = None
    try:
        stream = open(path, encoding="utf-8")
    except OSError:
        raise
    with stream:
        for line_number, line in enumerate(stream, start=1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise ValueError(
                    f"line {line_number}: invalid JSON") from exc
            if not isinstance(record, dict):
                raise ValueError(f"line {line_number}: expected a JSON object")
            kind = record.get("type")
            if header is None:
                if (kind != "capture" or
                        record.get("format") != _CAPTURE_FORMAT or
                        record.get("version") != 1):
                    raise ValueError(
                        "unsupported CSI I/Q capture header or version")
                header = record
            elif kind == "frame":
                frame = _frame_from_record(record, line_number)
                try:
                    elapsed = float(record["elapsed_seconds"])
                except (KeyError, TypeError, ValueError, OverflowError) as exc:
                    raise ValueError(
                        f"line {line_number}: invalid elapsed_seconds") from exc
                if not math.isfinite(elapsed) or elapsed < 0:
                    raise ValueError(
                        f"line {line_number}: elapsed_seconds must be finite and non-negative")
                raw_label = str(record.get("label", "")).strip().lower()
                frames.append({
                    "frame": frame,
                    "elapsed_seconds": elapsed,
                    "label": _LABEL_ALIASES.get(raw_label, "unknown"),
                })
            elif kind == "capture_end":
                capture_end = record
            else:
                raise ValueError(
                    f"line {line_number}: unsupported capture record type")
    if header is None:
        raise ValueError("capture file is empty")
    if not frames:
        raise ValueError("capture file contains no CSI frames")
    return header, frames, capture_end


def _evaluation(positive_by_phase: dict, times_by_phase: dict) -> dict:
    quiet_values = positive_by_phase["quiet"]
    movement_values = positive_by_phase["movement"]
    quiet_positives = sum(quiet_values)
    quiet_count = len(quiet_values)
    movement_positives = sum(movement_values)
    movement_count = len(movement_values)
    false_positive_events = 0
    previous = False
    for positive in quiet_values:
        if positive and not previous:
            false_positive_events += 1
        previous = positive

    movement_start = (
        times_by_phase["movement"][0]
        if times_by_phase["movement"] else None)
    detection_time = next(
        (timestamp for timestamp, positive in zip(
            times_by_phase["movement"], movement_values) if positive),
        None)
    latency = (
        max(0.0, detection_time - movement_start)
        if movement_start is not None and detection_time is not None else None)
    return {
        "quiet_frames": quiet_count,
        "quiet_positive_frames": quiet_positives,
        "quiet_false_positive_rate": (
            quiet_positives / quiet_count if quiet_count else None),
        "quiet_false_positive_events": false_positive_events,
        "movement_frames": movement_count,
        "movement_positive_frames": movement_positives,
        "movement_positive_rate": (
            movement_positives / movement_count if movement_count else None),
        "movement_detected": bool(movement_positives),
        "detection_latency_seconds": latency,
    }


def compare_capture(
        path: str, *, node_id: Optional[int] = None,
        ravenscope_calibration_seconds: Optional[float] = None,
        motion_enter: float = 0.28, ruview_top_k: int = 8,
        ruview_presence_threshold: float = 0.0,
        ruview_max_subcarriers: int = 128) -> dict:
    """Replay identical captured frames through both detector implementations."""
    if (not math.isfinite(motion_enter) or not 0.0 < motion_enter < 1.0):
        raise ValueError("motion_enter must be between 0 and 1")
    header, frame_records, capture_end = _read_capture(path)
    try:
        header_quiet_seconds = float(header.get("quiet_seconds", 30.0))
        sequence_stale_after = float(header.get("stale_after_seconds", 2.5))
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("capture timing settings are invalid") from exc
    if not math.isfinite(sequence_stale_after) or sequence_stale_after <= 0:
        raise ValueError("capture stale_after_seconds is invalid")
    if ravenscope_calibration_seconds is None:
        ravenscope_calibration_seconds = header_quiet_seconds
    if (not math.isfinite(ravenscope_calibration_seconds) or
            ravenscope_calibration_seconds < 0):
        raise ValueError(
            "RavenScope calibration time must be finite and non-negative")
    if node_id is not None and (isinstance(node_id, bool) or
                                not 0 <= node_id <= 255):
        raise ValueError("node_id must be between 0 and 255")

    states = {}
    skipped_nodes = 0
    for record in frame_records:
        frame = record["frame"]
        if node_id is not None and frame.node_id != node_id:
            skipped_nodes += 1
            continue
        state = states.get(frame.node_id)
        if state is None:
            raven = _NodeCalibration(
                ravenscope_calibration_seconds,
                start_time=record["elapsed_seconds"])
            ruview = RuViewReferenceProcessor(
                top_k_count=ruview_top_k,
                presence_threshold=ruview_presence_threshold,
                max_subcarriers=ruview_max_subcarriers)
            ruview.set_score_anchor(motion_enter)
            state = {
                "ravenscope": raven,
                "ruview": ruview,
                "calibration_seconds": ravenscope_calibration_seconds,
                "sequence_stale_after": sequence_stale_after,
                "frames": 0,
                "labels": defaultdict(lambda: {
                    "ravenscope_scores": [],
                    "ravenscope_deltas": [],
                    "ruview_energies": [],
                    "ruview_scores": [],
                    "ruview_thresholds": [],
                    "ravenscope_positive": [],
                    "ruview_positive": [],
                    "times": [],
                }),
                "sequence_gaps": 0,
                "sequence_missing": 0,
                "previous_sequence": None,
                "previous_sequence_elapsed": None,
                "last_record_elapsed": None,
                "sequence_rejected": 0,
                "sequence_restarts": 0,
                "sanitized_frames": 0,
            }
            states[frame.node_id] = state
        previous_record_elapsed = state.get("last_record_elapsed")
        if (previous_record_elapsed is not None and
                record["elapsed_seconds"] < previous_record_elapsed):
            raise ValueError(
                "capture elapsed_seconds must be nondecreasing per receiver")
        state["last_record_elapsed"] = record["elapsed_seconds"]
        previous_sequence = state["previous_sequence"]
        rebooted = False
        if previous_sequence is not None:
            advance = (frame.sequence - previous_sequence) & 0xFFFFFFFF
            elapsed_gap = (
                record["elapsed_seconds"] -
                state["previous_sequence_elapsed"])
            stale_gap = elapsed_gap > state["sequence_stale_after"]
            sequence_restarted = advance >= 0x80000000
            if advance == 0 or (sequence_restarted and not stale_gap):
                state["sequence_rejected"] += 1
                continue
            rebooted = stale_gap and sequence_restarted
            if not rebooted and advance > 1:
                state["sequence_gaps"] += 1
                state["sequence_missing"] += advance - 1
        if rebooted:
            state["ravenscope"] = _NodeCalibration(
                state["calibration_seconds"],
                start_time=record["elapsed_seconds"])
            state["ruview"] = RuViewReferenceProcessor(
                top_k_count=ruview_top_k,
                presence_threshold=ruview_presence_threshold,
                max_subcarriers=ruview_max_subcarriers)
            state["ruview"].set_score_anchor(motion_enter)
            state["sequence_restarts"] += 1
        state["previous_sequence"] = frame.sequence
        state["previous_sequence_elapsed"] = record["elapsed_seconds"]
        state["frames"] += 1
        state["sanitized_frames"] += int(
            bool(frame.flags & _CSI_FIRST_WORD_SANITIZED))

        elapsed = record["elapsed_seconds"]
        state["ravenscope"].push(frame, elapsed, update_calibration=True)
        state["ruview"].push(frame, update_calibration=True)
        label = record["label"]
        if label not in ("quiet", "movement"):
            continue
        values = state["labels"][label]
        raven_calibrated = state["ravenscope"].calibrated
        raven_score = (
            state["ravenscope"].motion_score if raven_calibrated else None)
        ruview = state["ruview"]
        values["ravenscope_scores"].append(raven_score)
        values["ravenscope_deltas"].append(
            state["ravenscope"].log_amplitude_delta)
        values["ruview_energies"].append(ruview.motion_energy)
        values["ruview_scores"].append(ruview.motion_score)
        values["ruview_thresholds"].append(ruview.presence_threshold)
        values["ravenscope_positive"].append(
            bool(raven_calibrated and raven_score >= motion_enter))
        values["ruview_positive"].append(bool(ruview.presence_detected))
        values["times"].append(elapsed)

    if not states:
        raise ValueError(
            f"capture contains no frames for node {node_id}")

    reports = {}
    for current_node_id, state in sorted(states.items()):
        by_phase = {}
        for phase in ("quiet", "movement"):
            values = state["labels"][phase]
            by_phase[phase] = {
                "frames": len(values["times"]),
                "ravenscope": {
                    "motion_score": _stats(values["ravenscope_scores"]),
                    "log_amplitude_delta": _stats(
                        values["ravenscope_deltas"]),
                    "positive_frames": sum(values["ravenscope_positive"]),
                    "positive_rate": (
                        sum(values["ravenscope_positive"]) /
                        len(values["ravenscope_positive"])
                        if values["ravenscope_positive"] else None),
                },
                "ruview_reference": {
                    "raw_motion_energy": _stats(values["ruview_energies"]),
                    "normalized_adapter_score": _stats(
                        values["ruview_scores"]),
                    "native_presence_threshold": _stats(
                        values["ruview_thresholds"]),
                    "positive_frames": sum(values["ruview_positive"]),
                    "positive_rate": (
                        sum(values["ruview_positive"]) /
                        len(values["ruview_positive"])
                        if values["ruview_positive"] else None),
                },
            }
        raven_positive = {
            phase: state["labels"][phase]["ravenscope_positive"]
            for phase in ("quiet", "movement")
        }
        ruview_positive = {
            phase: state["labels"][phase]["ruview_positive"]
            for phase in ("quiet", "movement")
        }
        times = {
            phase: state["labels"][phase]["times"]
            for phase in ("quiet", "movement")
        }
        reports[str(current_node_id)] = {
            "node_id": current_node_id,
            "frames": state["frames"],
            "labeled_frames": sum(
                len(state["labels"][phase]["times"])
                for phase in ("quiet", "movement")),
            "sanitized_first_word_frames": state["sanitized_frames"],
            "ruview_calibration_mode": (
                "fixed" if ruview_presence_threshold > 0 else "adaptive"),
            "ruview_adaptive_baseline_calibrated": (
                state["ruview"].baseline_calibrated),
            "ruview_threshold_ready": state["ruview"].calibrated,
            "ruview_fixed_presence_threshold": (
                ruview_presence_threshold
                if ruview_presence_threshold > 0 else None),
            "ruview_adaptive_calibration_frames": (
                state["ruview"].calibration_count),
            "ruview_adaptive_calibration_frames_remaining": (
                state["ruview"].calibration_frames_remaining),
            "ruview_effective_presence_threshold": (
                state["ruview"].presence_threshold),
            "sequence_gap_events": state["sequence_gaps"],
            "sequence_missing_frames": state["sequence_missing"],
            "sequence_rejected_frames": state["sequence_rejected"],
            "sequence_restart_events": state["sequence_restarts"],
            "by_phase": by_phase,
            "evaluation": {
                "ravenscope": _evaluation(raven_positive, times),
                "ruview_reference": _evaluation(ruview_positive, times),
            },
        }

    return {
        "format": "ravenscope-csi-replay-comparison",
        "version": 1,
        "capture": {
            "path": path,
            "declared_quiet_seconds": header_quiet_seconds,
            "declared_movement_seconds": header.get(
                "movement_seconds"),
            "complete": (
                bool(capture_end.get("complete"))
                if capture_end is not None else None),
            "capture_end_frames": (
                capture_end.get("frames") if capture_end else None),
            "skipped_other_node_frames": skipped_nodes,
        },
        "configuration": {
            "ravenscope_calibration_seconds": (
                ravenscope_calibration_seconds),
            "ravenscope_motion_enter": motion_enter,
            "ruview_top_k": ruview_top_k,
            "ruview_presence_threshold": ruview_presence_threshold,
            "ruview_max_subcarriers": ruview_max_subcarriers,
        },
        "score_semantics": {
            "ravenscope": (
                "Existing calibrated 0..1 amplitude-change score; "
                "positive when score >= motion_enter."),
            "ruview_reference": (
                "Raw motion energy and native hysteresis/debounce decision "
                "are authoritative. normalized_adapter_score is only a "
                "monotonic RavenScope UI mapping, not RuView's native score."),
            "latency": (
                "Frame-level latency from the first movement-labeled frame; "
                "does not include room-state dwell or alert confirmation."),
        },
        "nodes": reports,
    }


def _format_number(value, suffix: str = "") -> str:
    if value is None:
        return "n/a"
    return f"{value:.4g}{suffix}"


def _text_report(report: dict) -> str:
    lines = [
        "CSI raw-frame replay comparison",
        f"Capture: {report['capture']['path']}",
        "Same captured I/Q frames are replayed through both detectors.",
        "RuView raw phase variance/native presence are authoritative; its "
        "normalized UI adapter is not a native RuView score.",
    ]
    for key, node in report["nodes"].items():
        lines.extend([
            "",
            f"Receiver node {key}: {node['frames']} frames "
            f"({node['sanitized_first_word_frames']} with sanitized first I/Q word)",
            (
                f"RuView fixed threshold: "
                f"{_format_number(node['ruview_fixed_presence_threshold'])}"
                if node["ruview_calibration_mode"] == "fixed" else
                "RuView auto baseline: "
                f"{'ready' if node['ruview_adaptive_baseline_calibrated'] else 'not ready'} "
                f"({node['ruview_adaptive_calibration_frames']} / 1200 samples)"
            ),
        ])
        for phase in ("quiet", "movement"):
            values = node["by_phase"][phase]
            lines.append(
                f"  {phase}: {values['frames']} labeled frames")
            raven = values["ravenscope"]
            delta = raven["log_amplitude_delta"]
            score = raven["motion_score"]
            lines.append(
                "    RavenScope: delta p50/p95/max "
                f"{_format_number(delta['p50'])}/"
                f"{_format_number(delta['p95'])}/"
                f"{_format_number(delta['max'])}; score p50/p95 "
                f"{_format_number(score['p50'])}/"
                f"{_format_number(score['p95'])}; positive "
                f"{raven['positive_frames']}")
            ruview = values["ruview_reference"]
            energy = ruview["raw_motion_energy"]
            adapter = ruview["normalized_adapter_score"]
            lines.append(
                "    RuView ref: raw energy p50/p95/max "
                f"{_format_number(energy['p50'])}/"
                f"{_format_number(energy['p95'])}/"
                f"{_format_number(energy['max'])}; UI adapter score p50/p95 "
                f"{_format_number(adapter['p50'])}/"
                f"{_format_number(adapter['p95'])}; native positive "
                f"{ruview['positive_frames']}")
        for algorithm, name in (
                ("ravenscope", "RavenScope"),
                ("ruview_reference", "RuView reference")):
            evaluation = node["evaluation"][algorithm]
            false_rate = evaluation["quiet_false_positive_rate"]
            move_rate = evaluation["movement_positive_rate"]
            lines.append(
                f"  {name}: quiet false-positive frames "
                f"{evaluation['quiet_positive_frames']}/"
                f"{evaluation['quiet_frames']} "
                f"({_format_number(false_rate * 100 if false_rate is not None else None, '%')}); "
                f"movement-positive frames "
                f"{evaluation['movement_positive_frames']}/"
                f"{evaluation['movement_frames']} "
                f"({_format_number(move_rate * 100 if move_rate is not None else None, '%')}); "
                f"detection latency "
                f"{_format_number(evaluation['detection_latency_seconds'], ' s')}; "
                f"quiet FP episodes {evaluation['quiet_false_positive_events']}")
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="raven-scope-csi-replay",
        description=(
            "Replay one owner-created CSI I/Q capture through RavenScope "
            "and the RuView reference motion detector."))
    parser.add_argument("capture", metavar="PATH", help="CSI I/Q JSONL capture")
    parser.add_argument("--node-id", type=int, default=None,
                        help="compare only this receiver node (default: all)")
    parser.add_argument(
        "--ravenscope-calibration-seconds", type=float, default=None,
        help=("RavenScope amplitude baseline time (default: capture's quiet "
              "duration)"))
    parser.add_argument(
        "--motion-enter", type=float, default=0.28,
        help="RavenScope score threshold for positive-frame metrics (default 0.28)")
    parser.add_argument(
        "--ruview-top-k", type=int, default=8,
        help="RuView reference top-K count, capped by firmware at 8 (default 8)")
    parser.add_argument(
        "--ruview-presence-threshold", type=float, default=0.0,
        help=("RuView native fixed threshold; zero uses its 1200-frame "
              "adaptive calibration (default 0)"))
    parser.add_argument(
        "--ruview-max-subcarriers", type=int, choices=(128, 256), default=128,
        help="reference firmware processing cap (default 128)")
    parser.add_argument(
        "--format", choices=("text", "json"), default="text",
        help="report format (default text)")
    args = parser.parse_args(argv)
    try:
        report = compare_capture(
            args.capture,
            node_id=args.node_id,
            ravenscope_calibration_seconds=(
                args.ravenscope_calibration_seconds),
            motion_enter=args.motion_enter,
            ruview_top_k=args.ruview_top_k,
            ruview_presence_threshold=args.ruview_presence_threshold,
            ruview_max_subcarriers=args.ruview_max_subcarriers)
    except (OSError, ValueError) as exc:
        print(f"CSI replay: {exc}", file=sys.stderr)
        return 2
    if args.format == "json":
        print(json.dumps(report, indent=2, sort_keys=True, allow_nan=False))
    else:
        print(_text_report(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
