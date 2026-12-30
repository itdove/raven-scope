"""Local web server (stdlib only).

Serves the single-file dashboard and local JSON/SSE monitoring endpoints:
  GET /                -> dashboard
  GET /api/state       -> current snapshot (JSON)
  GET /api/history     -> recent motion track + events + occupancy heatmap
  GET /api/alert-history -> recent activity, location, and arm-state transitions
  GET /api/signal-history -> bounded RSSI/CSI and global Hybrid history + events
  GET /api/health      -> process health for Uptime Kuma
  GET /api/monitoring  -> armed-gated activity state and location estimate
  GET /api/stream      -> Server-Sent Events: live snapshots + discrete events

No framework, no websockets — just http.server + SSE so it runs anywhere Python
runs, on localhost, private to the machine.
"""

from __future__ import annotations

import json
import hmac
import os
import queue
import threading
import time
from datetime import datetime
from urllib.parse import parse_qs, urlsplit
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional

from .engine import SensingEngine
from .store import Store

_WEB_DIR = os.path.join(os.path.dirname(__file__), "web")


class _Handler(BaseHTTPRequestHandler):
    engine: SensingEngine = None       # set on the server class
    store: Optional[Store] = None
    control_password: Optional[str] = None

    def log_message(self, *args):       # silence default logging
        pass

    def _send(self, code, body: bytes, ctype="application/json", headers=None):
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)
        except ConnectionError:
            # Browsers can cancel a history fetch when navigating or refreshing.
            # The response is already abandoned; avoid a handler traceback.
            return

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/" or path == "/index.html":
            return self._serve_file("index.html", "text/html; charset=utf-8")
        if path == "/api/state":
            return self._send(200, json.dumps(self.engine.get_snapshot()).encode())
        if path == "/api/health":
            return self._send(200, b'{"status":"ok","healthy":true}')
        if path == "/api/monitoring":
            return self._send(200, json.dumps(self.engine.get_monitoring()).encode())
        if path == "/api/calibrations/export":
            try:
                payload = self.engine.export_calibrations()
            except (OSError, ValueError) as exc:
                return self._send(
                    409, json.dumps({"error": str(exc)}).encode("utf-8"))
            return self._send(
                200, json.dumps(
                    payload, allow_nan=False, sort_keys=True).encode("utf-8"))
        if path == "/api/history":
            return self._history()
        if path == "/api/alert-history":
            if not self.store:
                return self._send(
                    503, b'{"error":"history storage is disabled"}')
            alerts = []
            for row in self.store.recent_alert_events(100):
                ts = float(row["ts"])
                alerts.append({
                    "id": row["id"],
                    "ts": ts,
                    "timestamp": datetime.fromtimestamp(
                        ts).astimezone().isoformat(),
                    "kind": row["kind"],
                    "detail": row["detail"],
                    "armed": row["armed"],
                    "technology": row["technology"],
                    "receiver_id": row["receiver_id"],
                    "motion_score": row["motion_score"],
                    "sources": row["sources"],
                    "motion_estimated_location": (
                        row["motion_estimated_location"]),
                })
            return self._send(
                200, json.dumps({"alerts": alerts}).encode("utf-8"))
        if path == "/api/signal-history":
            return self._signal_history()
        if path == "/api/stream":
            return self._stream()
        self._send(404, b'{"error":"not found"}')

    def do_POST(self):
        path = self.path.split("?")[0]
        if path not in (
                "/api/control", "/api/sensing-link", "/api/recalibrate",
                "/api/fingerprint/session", "/api/fingerprint/reset",
                "/api/alarm-settings",
                "/api/bssid", "/api/receiver", "/api/receiver-mode",
                "/api/access-point",
                "/api/receiver-measurements",
                "/api/receiver-identity",
                "/api/csi-algorithm", "/api/sensing-mode",
                "/api/sensing-test", "/api/motion-thresholds"):
            return self._send(404, b'{"error":"not found"}')
        if (path in (
                "/api/control", "/api/alarm-settings", "/api/bssid",
                "/api/receiver", "/api/receiver-mode", "/api/sensing-mode",
                "/api/access-point",
                "/api/receiver-measurements",
                "/api/receiver-identity",
                "/api/csi-algorithm",
                "/api/sensing-test", "/api/motion-thresholds") and
                not self.engine.control_enabled):
            return self._send(403, b'{"error":"dashboard control is not configured"}')
        if self.control_password:
            authorization = self.headers.get("Authorization", "")
            scheme, separator, supplied = authorization.partition(" ")
            if (scheme.lower() != "bearer" or not separator or
                    not hmac.compare_digest(supplied, self.control_password)):
                return self._send(
                    401, b'{"error":"authentication required"}',
                    headers={"WWW-Authenticate": "Bearer"})

        if self.headers.get_content_type() != "application/json":
            return self._send(415, b'{"error":"expected application/json"}')
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return self._send(400, b'{"error":"invalid content length"}')
        if length <= 0 or length > 1024:
            return self._send(400, b'{"error":"invalid request body size"}')
        try:
            payload = json.loads(self.rfile.read(length))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return self._send(400, b'{"error":"invalid JSON"}')
        if path == "/api/alarm-settings":
            try:
                snapshot = self.engine.set_alarm_settings(payload)
            except PermissionError as exc:
                return self._send(403, json.dumps({"error": str(exc)}).encode())
            except ValueError as exc:
                return self._send(400, json.dumps({"error": str(exc)}).encode())
            except OSError as exc:
                return self._send(500, json.dumps({"error": str(exc)}).encode())
            return self._send(200, json.dumps(snapshot).encode("utf-8"))
        if path == "/api/motion-thresholds":
            try:
                snapshot = self.engine.set_motion_thresholds(payload)
            except PermissionError as exc:
                return self._send(403, json.dumps({"error": str(exc)}).encode())
            except ValueError as exc:
                return self._send(400, json.dumps({"error": str(exc)}).encode())
            except OSError as exc:
                return self._send(500, json.dumps({"error": str(exc)}).encode())
            return self._send(200, json.dumps(snapshot).encode("utf-8"))
        if path == "/api/bssid":
            if (not isinstance(payload, dict) or
                    not isinstance(payload.get("bssid"), str) or
                    type(payload.get("enabled")) is not bool or
                    set(payload) not in (
                        {"bssid", "enabled"},
                        {"receiver_id", "bssid", "enabled"}) or
                    ("receiver_id" in payload and
                     not isinstance(payload.get("receiver_id"), str))):
                return self._send(
                    400, b'{"error":"body needs bssid, boolean enabled, and optional receiver_id"}')
            try:
                snapshot = self.engine.set_bssid_enabled(
                    payload["bssid"], payload["enabled"],
                    payload.get("receiver_id"))
            except PermissionError as exc:
                return self._send(403, json.dumps({"error": str(exc)}).encode())
            except ValueError as exc:
                return self._send(400, json.dumps({"error": str(exc)}).encode())
            except OSError as exc:
                return self._send(500, json.dumps({"error": str(exc)}).encode())
            return self._send(200, json.dumps(snapshot).encode("utf-8"))
        if path == "/api/receiver":
            if (not isinstance(payload, dict) or
                    not isinstance(payload.get("receiver_id"), str) or
                    type(payload.get("enabled")) is not bool or
                    set(payload) != {"receiver_id", "enabled"}):
                return self._send(
                    400, b'{"error":"body needs receiver_id and boolean enabled"}')
            try:
                snapshot = self.engine.set_receiver_enabled(
                    payload["receiver_id"], payload["enabled"])
            except PermissionError as exc:
                return self._send(403, json.dumps({"error": str(exc)}).encode())
            except ValueError as exc:
                return self._send(400, json.dumps({"error": str(exc)}).encode())
            except OSError as exc:
                return self._send(500, json.dumps({"error": str(exc)}).encode())
            return self._send(200, json.dumps(snapshot).encode("utf-8"))
        if path == "/api/access-point":
            if (not isinstance(payload, dict) or
                    not isinstance(payload.get("access_point_id"), str) or
                    type(payload.get("enabled")) is not bool or
                    set(payload) != {"access_point_id", "enabled"}):
                return self._send(
                    400, b'{"error":"body needs access_point_id and boolean enabled"}')
            try:
                snapshot = self.engine.set_access_point_enabled(
                    payload["access_point_id"], payload["enabled"])
            except PermissionError as exc:
                return self._send(403, json.dumps({"error": str(exc)}).encode())
            except ValueError as exc:
                return self._send(400, json.dumps({"error": str(exc)}).encode())
            except OSError as exc:
                return self._send(500, json.dumps({"error": str(exc)}).encode())
            return self._send(200, json.dumps(snapshot).encode("utf-8"))
        if path == "/api/receiver-mode":
            if (not isinstance(payload, dict) or
                    not isinstance(payload.get("receiver_id"), str) or
                    not isinstance(payload.get("mode"), str) or
                    set(payload) != {"receiver_id", "mode"}):
                return self._send(
                    400, b'{"error":"body needs receiver_id and mode"}')
            try:
                snapshot = self.engine.set_receiver_sensing_mode(
                    payload["receiver_id"], payload["mode"])
            except PermissionError as exc:
                return self._send(403, json.dumps({"error": str(exc)}).encode())
            except ValueError as exc:
                return self._send(400, json.dumps({"error": str(exc)}).encode())
            except OSError as exc:
                return self._send(500, json.dumps({"error": str(exc)}).encode())
            return self._send(200, json.dumps(snapshot).encode("utf-8"))
        if path == "/api/receiver-measurements":
            if (not isinstance(payload, dict) or
                    not isinstance(payload.get("receiver_id"), str) or
                    type(payload.get("rssi_enabled")) is not bool or
                    type(payload.get("csi_enabled")) is not bool or
                    set(payload) != {
                        "receiver_id", "rssi_enabled", "csi_enabled"}):
                return self._send(
                    400, b'{"error":"body needs receiver_id and boolean rssi_enabled/csi_enabled"}')
            try:
                snapshot = self.engine.set_receiver_measurements(
                    payload["receiver_id"], payload["rssi_enabled"],
                    payload["csi_enabled"])
            except PermissionError as exc:
                return self._send(403, json.dumps({"error": str(exc)}).encode())
            except ValueError as exc:
                return self._send(400, json.dumps({"error": str(exc)}).encode())
            except OSError as exc:
                return self._send(500, json.dumps({"error": str(exc)}).encode())
            return self._send(200, json.dumps(snapshot).encode("utf-8"))
        if path == "/api/receiver-identity":
            if (not isinstance(payload, dict) or
                    not isinstance(payload.get("receiver_id"), str) or
                    isinstance(payload.get("node_id"), bool) or
                    not isinstance(payload.get("node_id"), int) or
                    type(payload.get("confirm_continuity")) is not bool or
                    set(payload) != {
                        "receiver_id", "node_id", "confirm_continuity"}):
                return self._send(
                    400, b'{"error":"body needs receiver_id, integer node_id, and boolean confirm_continuity"}')
            try:
                snapshot = self.engine.reconcile_receiver_identity(
                    payload["receiver_id"], payload["node_id"],
                    payload["confirm_continuity"])
            except PermissionError as exc:
                return self._send(403, json.dumps({"error": str(exc)}).encode())
            except ValueError as exc:
                return self._send(400, json.dumps({"error": str(exc)}).encode())
            except OSError as exc:
                return self._send(500, json.dumps({"error": str(exc)}).encode())
            return self._send(200, json.dumps(snapshot).encode("utf-8"))
        if path == "/api/csi-algorithm":
            if (not isinstance(payload, dict) or
                    not isinstance(payload.get("receiver_id"), str) or
                    not isinstance(payload.get("algorithm"), str) or
                    set(payload) != {"receiver_id", "algorithm"}):
                return self._send(
                    400, b'{"error":"body needs receiver_id and algorithm"}')
            try:
                snapshot = self.engine.set_csi_algorithm(
                    payload["receiver_id"], payload["algorithm"])
            except PermissionError as exc:
                return self._send(403, json.dumps({"error": str(exc)}).encode())
            except ValueError as exc:
                return self._send(400, json.dumps({"error": str(exc)}).encode())
            except OSError as exc:
                return self._send(500, json.dumps({"error": str(exc)}).encode())
            return self._send(200, json.dumps(snapshot).encode("utf-8"))
        if path == "/api/sensing-mode":
            if (not isinstance(payload, dict) or
                    not isinstance(payload.get("mode"), str) or
                    set(payload) - {"mode", "fallback_priority"} or
                    ("fallback_priority" in payload and
                     not isinstance(payload.get("fallback_priority"), str))):
                return self._send(
                    400, b'{"error":"body needs a mode and optional fallback_priority"}')
            try:
                snapshot = self.engine.set_sensing_mode(
                    payload["mode"], payload.get("fallback_priority"))
            except PermissionError as exc:
                return self._send(403, json.dumps({"error": str(exc)}).encode())
            except ValueError as exc:
                return self._send(400, json.dumps({"error": str(exc)}).encode())
            except OSError as exc:
                return self._send(500, json.dumps({"error": str(exc)}).encode())
            return self._send(200, json.dumps(snapshot).encode("utf-8"))
        if path == "/api/sensing-test":
            if (not isinstance(payload, dict) or
                    not isinstance(payload.get("action"), str) or
                    set(payload) - {"action", "unavailable"} or
                    ("unavailable" in payload and
                     not isinstance(payload.get("unavailable"), str))):
                return self._send(
                    400, b'{"error":"body needs action and optional unavailable technology"}')
            try:
                snapshot = self.engine.set_diagnostic_simulation(
                    payload["action"], payload.get("unavailable"))
            except PermissionError as exc:
                return self._send(403, json.dumps({"error": str(exc)}).encode())
            except ValueError as exc:
                return self._send(400, json.dumps({"error": str(exc)}).encode())
            except OSError as exc:
                return self._send(500, json.dumps({"error": str(exc)}).encode())
            return self._send(200, json.dumps(snapshot).encode("utf-8"))
        if path == "/api/sensing-link":
            if (not isinstance(payload, dict) or
                    not isinstance(payload.get("link_id"), str) or
                    type(payload.get("enabled")) is not bool or
                    set(payload) != {"link_id", "enabled"}):
                return self._send(
                    400, b'{"error":"body needs link_id and boolean enabled"}')
            try:
                snapshot = self.engine.set_sensing_link_enabled(
                    payload["link_id"], payload["enabled"])
            except PermissionError as exc:
                return self._send(403, json.dumps({"error": str(exc)}).encode())
            except ValueError as exc:
                return self._send(400, json.dumps({"error": str(exc)}).encode())
            except OSError as exc:
                return self._send(500, json.dumps({"error": str(exc)}).encode())
            return self._send(200, json.dumps(snapshot).encode("utf-8"))
        if path == "/api/recalibrate":
            if not isinstance(payload, dict):
                return self._send(
                    400, b'{"error":"body must be an object"}')
            try:
                if not payload:
                    snapshot = self.engine.recalibrate()
                elif (set(payload) == {"bssid"} and
                      isinstance(payload.get("bssid"), str)):
                    snapshot = self.engine.recalibrate(payload["bssid"])
                elif (set(payload) == {
                        "receiver_id", "bssid", "measurement"} and
                      isinstance(payload.get("receiver_id"), str) and
                      isinstance(payload.get("bssid"), str) and
                      isinstance(payload.get("measurement"), str)):
                    snapshot = self.engine.recalibrate_pair(
                        payload["receiver_id"], payload["bssid"],
                        payload["measurement"])
                elif (set(payload) == {
                        "receiver_id", "measurement", "attribution_level"} and
                      isinstance(payload.get("receiver_id"), str) and
                      payload.get("measurement") in ("csi", "rssi") and
                      payload.get("attribution_level") == "receiver"):
                    snapshot = self.engine.recalibrate_pair(
                        payload["receiver_id"], None, "csi")
                else:
                    return self._send(
                        400, b'{"error":"body must be {}, select an RSSI BSSID, identify a receiver/BSSID/measurement path, or select receiver-level calibration"}')
            except ValueError as exc:
                return self._send(400, json.dumps({"error": str(exc)}).encode())
            except OSError as exc:
                return self._send(500, json.dumps({"error": str(exc)}).encode())
            return self._send(200, json.dumps(snapshot).encode("utf-8"))
        if path == "/api/fingerprint/session":
            if not isinstance(payload, dict) or not isinstance(
                    payload.get("action"), str):
                return self._send(
                    400, b'{"error":"fingerprint session needs an action"}')
            action = payload["action"]
            try:
                if action == "start":
                    if (set(payload) != {"action", "room_id", "activity"} or
                            not isinstance(payload.get("room_id"), str) or
                            not isinstance(payload.get("activity"), str)):
                        return self._send(
                            400, b'{"error":"start needs room_id and activity"}')
                    snapshot = self.engine.start_fingerprint_session(
                        payload["room_id"], payload["activity"])
                elif action == "stop" and set(payload) == {"action"}:
                    snapshot = self.engine.stop_fingerprint_session()
                else:
                    return self._send(
                        400, b'{"error":"action must be start or stop"}')
            except ValueError as exc:
                return self._send(400, json.dumps({"error": str(exc)}).encode())
            return self._send(200, json.dumps(snapshot).encode("utf-8"))
        if path == "/api/fingerprint/reset":
            if (not isinstance(payload, dict) or
                    set(payload) != {"room_id"} or
                    not isinstance(payload.get("room_id"), str)):
                return self._send(
                    400, b'{"error":"body needs only a room_id string"}')
            try:
                snapshot = self.engine.reset_fingerprint_room(
                    payload["room_id"])
            except ValueError as exc:
                return self._send(400, json.dumps({"error": str(exc)}).encode())
            except OSError as exc:
                return self._send(500, json.dumps({"error": str(exc)}).encode())
            return self._send(200, json.dumps(snapshot).encode("utf-8"))
        if (not isinstance(payload, dict) or
                type(payload.get("armed")) is not bool or
                set(payload) != {"armed"}):
            return self._send(400, b'{"error":"body must contain only a boolean armed field"}')
        try:
            snapshot = self.engine.set_armed(payload["armed"])
        except PermissionError:
            return self._send(403, b'{"error":"arm control is not configured"}')
        except (OSError, ValueError) as exc:
            body = json.dumps({"error": str(exc)}).encode("utf-8")
            return self._send(500, body)
        self._send(200, json.dumps(snapshot).encode("utf-8"))

    def _serve_file(self, name, ctype):
        fp = os.path.join(_WEB_DIR, name)
        try:
            with open(fp, "rb") as f:
                self._send(200, f.read(), ctype)
        except OSError:
            self._send(404, b"missing asset")

    def _history(self):
        secs = 900
        query = parse_qs(urlsplit(self.path).query, strict_parsing=False)
        mode = query.get("mode", [None])[0]
        if mode is not None and mode not in ("rssi", "csi", "hybrid", "none"):
            return self._send(400, b'{"error":"invalid sensing mode"}')
        out = {"samples": [], "events": [], "occupancy": []}
        if self.store:
            if mode != "none":
                out["samples"] = [
                    {"ts": ts, "energy": e, "state": s, "z": z}
                    for (ts, e, s, z) in self.store.recent_samples(
                        secs, None if mode is None else mode)
                ]
            out["events"] = [
                {"ts": ts, "kind": k, "detail": d}
                for (ts, k, d) in self.store.recent_events(40)
            ]
            out["occupancy"] = (
                [0.0] * 24 if mode == "none" else
                self.store.occupancy_by_hour(
                    7, None if mode is None else mode))
        self._send(200, json.dumps(out).encode())

    def _signal_history(self):
        if not self.store:
            return self._send(503, b'{"error":"history storage is disabled"}')
        query = parse_qs(urlsplit(self.path).query, strict_parsing=False)
        try:
            start = float(query.get("start", [""])[0])
            end = float(query.get("end", [""])[0])
            points = int(query.get("points", ["1200"])[0])
            offset = int(query.get("offset", ["0"])[0])
        except (TypeError, ValueError, OverflowError):
            return self._send(
                400, b'{"error":"start and end must be UTC epoch timestamps"}')
        end = min(end, time.time())
        if start >= end:
            return self._send(400, b'{"error":"history range is empty or in the future"}')
        try:
            rows = self.store.signal_history(
                start, end, points=points, offset=offset, limit=2000)
            global_hybrid_scores = (
                self.store.global_hybrid_score_history(
                    start, end, points=points)
                if offset == 0 else [])
        except ValueError as exc:
            return self._send(
                400, json.dumps({"error": str(exc)}).encode("utf-8"))
        page_size = 2000
        has_more = len(rows) > page_size
        rows = rows[:page_size]
        oldest, newest = self.store.signal_bounds()
        hybrid_oldest, hybrid_newest = (
            self.store.global_hybrid_score_bounds())
        oldest_values = [
            value for value in (oldest, hybrid_oldest) if value is not None]
        newest_values = [
            value for value in (newest, hybrid_newest) if value is not None]
        event_rows = (
            self.store.graph_events_between(start, end)
            if offset == 0 else [])
        snapshot = self.engine.get_snapshot()
        sensing_links = snapshot.get("sensing_links", [])
        access_points = snapshot.get("access_points", [])
        receivers = snapshot.get("receivers", [])
        payload = {
            "start": start,
            "end": end,
            "oldest_ts": min(oldest_values) if oldest_values else None,
            "newest_ts": max(newest_values) if newest_values else None,
            "access_points": access_points if offset == 0 else [],
            "receivers": receivers if offset == 0 else [],
            "sensing_links": sensing_links if offset == 0 else [],
            "signals": rows,
            "global_hybrid_scores": global_hybrid_scores,
            "events": event_rows,
            "next_offset": offset + page_size if has_more else None,
        }
        return self._send(200, json.dumps(payload).encode("utf-8"))

    def _stream(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

        q: "queue.Queue[dict]" = queue.Queue(maxsize=100)

        def listener(payload: dict):
            try:
                q.put_nowait(payload)
            except queue.Full:
                pass

        self.engine.add_listener(listener)
        # prime with current state
        try:
            self._sse_write(self.engine.get_snapshot())
        except Exception:
            pass
        try:
            last_ping = time.time()
            while True:
                try:
                    payload = q.get(timeout=1.0)
                    self._sse_write(payload)
                except queue.Empty:
                    if time.time() - last_ping > 10:
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
                        last_ping = time.time()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            self.engine.remove_listener(listener)

    def _sse_write(self, payload: dict):
        ev = "event" if "_event" in payload else "state"
        data = json.dumps(payload)
        self.wfile.write(f"event: {ev}\ndata: {data}\n\n".encode())
        self.wfile.flush()


def make_server(engine: SensingEngine, store: Optional[Store],
                host: str = "127.0.0.1", port: int = 8731,
                control_password: Optional[str] = None) -> ThreadingHTTPServer:
    handler = type("BoundHandler", (_Handler,),
                   {"engine": engine, "store": store,
                    "control_password": control_password})
    httpd = ThreadingHTTPServer((host, port), handler)
    httpd.daemon_threads = True
    return httpd
