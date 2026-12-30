"""Evidence-based validation for persisted CSI calibration restoration."""

from __future__ import annotations

import json


def _event_payload(row):
    if not isinstance(row, dict):
        return {}
    payload = dict(row)
    detail = payload.get("detail")
    if isinstance(detail, str):
        try:
            decoded = json.loads(detail)
        except (TypeError, ValueError):
            decoded = None
        if isinstance(decoded, dict):
            payload.update(decoded)
    payload.setdefault("event", payload.get("kind"))
    return payload


def _event_context(event):
    context = event.get("radio_context")
    return context if isinstance(context, dict) else {}


def _matches_expected(event, expected):
    receiver = event.get("receiver_identity")
    receiver_id = (
        receiver.get("receiver_id")
        if isinstance(receiver, dict) else event.get("receiver_id"))
    if receiver_id != expected.get("receiver_id"):
        return False
    context = _event_context(event)
    expected_context_id = expected.get("context_id")
    event_context_id = context.get("context_id", event.get("context_id"))
    return (
        expected_context_id is None or
        event_context_id == expected_context_id)


def _expected_state(record):
    state = record.get("processor_state")
    return state if isinstance(state, dict) else {}


def _observation_result(expected, observation):
    if not isinstance(observation, dict):
        return "pending", "api_state_incomplete"
    if (observation.get("metadata_freshness") != "fresh" or
            observation.get("identity_status") != "bound" or
            observation.get("endpoint_matches") is not True):
        return "pending", "runtime_identity_or_metadata_not_fresh"

    expected_context = expected.get("calibration_context")
    expected_context = (
        expected_context if isinstance(expected_context, dict) else {})
    expected_node_id = (
        expected_context.get("runtime_node_id") or
        expected_context.get("node_id"))
    if expected_node_id is not None:
        bound_node_id = observation.get("bound_node_id")
        reported_node_id = observation.get("reported_node_id")
        if bound_node_id is None or reported_node_id is None:
            return "pending", "api_identity_incomplete"
        if (bound_node_id != expected_node_id or
                reported_node_id != expected_node_id):
            return "failed", "runtime_receiver_identity_mismatch"
    expected_source = (
        expected_context.get("effective_filter_mac") or expected.get("bssid"))
    expected_channel = expected_context.get("radio_channel")
    checks = (
        ("source_mac", expected_source),
        ("channel", expected_channel),
        ("context_id", expected.get("context_id")),
    )
    for name, value in checks:
        observed = observation.get(name)
        if observed is None:
            return "pending", "api_state_incomplete"
        if value is not None and observed != value:
            return "failed", f"runtime_{name}_mismatch"

    health = observation.get("health")
    if not isinstance(health, dict):
        return "pending", "api_health_incomplete"
    if health.get("connected") is not True or health.get("fresh") is not True:
        return "pending", "live_csi_not_fresh"
    return None, None


def classify_calibration_restore(
        expected, lifecycle_events, observation, *, process_started_at=None):
    """Classify restoration without treating live adaptive values as proof.

    Exact statistics are required only in the restoration-accepted event,
    which records the values applied to the active processor. A later live API
    value may legitimately differ and is not itself evidence of relearning.
    """
    expected = expected if isinstance(expected, dict) else {}
    events = [
        _event_payload(row) for row in (lifecycle_events or ())
        if isinstance(_event_payload(row), dict)
    ]
    events = [
        event for event in events
        if _matches_expected(event, expected)
    ]
    if process_started_at is not None:
        events = [
            event for event in events
            if float(event.get("timestamp", 0) or 0) >=
            float(process_started_at)
        ]
    events.sort(key=lambda event: float(event.get("timestamp", 0) or 0))

    accepted = [
        event for event in events
        if event.get("event") == "calibration_restore_accepted"
    ]
    rejected = [
        event for event in events
        if event.get("event") == "calibration_restore_rejected"
    ]
    latest_accepted = accepted[-1] if accepted else None
    latest_rejected = rejected[-1] if rejected else None
    if (latest_rejected is not None and
            (latest_accepted is None or
             float(latest_rejected.get("timestamp", 0) or 0) >
             float(latest_accepted.get("timestamp", 0) or 0))):
        return {
            "status": "failed",
            "reason": "restore_rejected",
            "detail": latest_rejected.get("reason"),
        }
    if latest_accepted is None:
        return {"status": "pending", "reason": "restore_not_observed"}

    expected_state = _expected_state(expected)
    applied_context = _event_context(latest_accepted)
    expected_schema = expected.get("radio_context_schema_version")
    if (expected_schema is not None and
            applied_context.get("schema_version") != expected_schema):
        return {
            "status": "failed",
            "reason": "restored_context_schema_mismatch",
            "expected": expected_schema,
            "observed": applied_context.get("schema_version"),
        }
    expected_calibration_context = expected.get("calibration_context")
    expected_calibration_context = (
        expected_calibration_context
        if isinstance(expected_calibration_context, dict) else {})
    expected_source = (
        expected_calibration_context.get("effective_filter_mac") or
        expected.get("bssid"))
    expected_channel = expected_calibration_context.get("radio_channel")
    if ((expected_source is not None and
         applied_context.get("source_mac") != expected_source) or
            (expected_channel is not None and
             applied_context.get("channel") != expected_channel)):
        return {
            "status": "failed",
            "reason": "restored_radio_context_mismatch",
        }
    restored_statistics = {
        "calibration_count": latest_accepted.get("calibration_count"),
        "mean": latest_accepted.get("mean"),
        "sigma": latest_accepted.get("sigma"),
    }
    expected_statistics = {
        "calibration_count": expected_state.get("calibration_count"),
        "mean": expected_state.get("mean"),
        "sigma": expected_state.get("sigma"),
    }
    if restored_statistics != expected_statistics:
        return {
            "status": "failed",
            "reason": "restored_statistics_mismatch",
            "expected": expected_statistics,
            "observed": restored_statistics,
        }

    new_cycles = [
        event for event in events
        if event.get("event") in (
            "calibration_started", "calibration_completed")
    ]
    if new_cycles:
        return {
            "status": "failed",
            "reason": "replacement_calibration_cycle",
            "lifecycle_events": [
                event.get("event") for event in new_cycles
            ],
        }

    status, reason = _observation_result(expected, observation)
    if status is not None:
        return {"status": status, "reason": reason}
    return {
        "status": "restored",
        "reason": "expected_baseline_applied",
        "restored_statistics": restored_statistics,
    }
