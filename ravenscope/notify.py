"""Optional notifications to a user-hosted, local-network ntfy server."""

from __future__ import annotations

import ipaddress
import queue
import threading
from urllib.parse import urlsplit
from urllib.request import (
    HTTPRedirectHandler, ProxyHandler, Request, build_opener,
)

_LOCAL_NETWORKS = tuple(ipaddress.ip_network(network) for network in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
    "fc00::/7",
))


class _NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def validate_local_ntfy_url(url: str) -> str:
    """Require a complete ntfy topic URL whose host is local/private."""
    if not isinstance(url, str):
        raise ValueError("ntfy URL must be a string")
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("ntfy URL must be an http(s) URL with a host")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("ntfy URL must not contain credentials, query, or fragment")
    try:
        parsed.port
    except ValueError as exc:
        raise ValueError("ntfy URL has an invalid port") from exc
    if not parsed.path.strip("/"):
        raise ValueError("ntfy URL must include a topic path")
    host = parsed.hostname.lower()
    if host == "localhost" or host.endswith(".localhost"):
        return url
    try:
        address = ipaddress.ip_address(host)
    except ValueError as exc:
        raise ValueError(
            "ntfy host must be localhost or a private, loopback, or link-local IP")
    private = any(
        address.version == network.version and address in network
        for network in _LOCAL_NETWORKS
    )
    if not (private or address.is_loopback or address.is_link_local):
        raise ValueError("ntfy host must be on a local/private network")
    return url


def format_motion_notification(event: dict):
    """Return ``(state, title, text)`` for a supported transition."""
    if event.get("_event") != "transition":
        return None
    detail = str(event.get("detail", ""))
    state = detail.partition("->")[2].strip()
    if state not in ("MOTION", "ACTIVE"):
        return None
    ap = event.get("most_relevant_ap") or {}
    name = ap.get("name")
    location = ap.get("location")
    # Only include AP metadata backed by a configured physical AP.
    if not isinstance(name, str) or not name.strip():
        return None
    if not isinstance(location, str) or not location.strip():
        return None
    title = (
        f"RavenScope {state.lower()} - {location.strip()} ({name.strip()})")
    message = (
        f"{state} detected. Most contributing AP: {name.strip()}. "
        f"AP installation location: {location.strip()}. "
        "Movement location is not estimated."
    )
    return state, title, message


class NtfyNotifier:
    """Send state-only messages asynchronously to a local ntfy topic.

    BSSIDs, RSSI, motion energy, and other raw measurements are never included.
    """

    def __init__(self, url: str):
        self.url = validate_local_ntfy_url(url)
        self._queue = queue.Queue(maxsize=16)
        self._stop = object()
        self._opener = build_opener(ProxyHandler({}), _NoRedirectHandler())
        self._thread = threading.Thread(
            target=self._run, name="ravenscope-ntfy", daemon=True)
        self._thread.start()

    def __call__(self, event: dict) -> None:
        formatted = format_motion_notification(event)
        if not formatted:
            return
        _state, title, message = formatted
        try:
            self._queue.put_nowait((title, message))
        except queue.Full:
            pass

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            if item is self._stop:
                return
            title, message = item
            request = Request(
                self.url,
                data=message.encode("utf-8"),
                headers={"Title": title},
                method="POST",
            )
            try:
                with self._opener.open(request, timeout=5.0):
                    pass
            except Exception:
                # Notifications are best-effort and must not interrupt sensing.
                pass

    def close(self) -> None:
        try:
            self._queue.put_nowait(self._stop)
        except queue.Full:
            pass
        self._thread.join(timeout=1.0)
