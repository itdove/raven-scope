"""RavenScope command-line entry point.

Examples
--------
    raven-scope                     # auto-detect WiFi, open dashboard
    raven-scope --simulate          # preview with the physics simulator
    raven-scope --backend ping      # universal gateway-jitter fallback
    raven-scope --calibrate 45      # longer baseline learning
    raven-scope --only-connected    # ignore neighbour/virtual APs
    raven-scope --port 9000 --no-browser
"""

from __future__ import annotations

import argparse
import errno
import math
import os
import sys
import threading
import time
import webbrowser

from .capture import select_backend
from .capture.base import NoRssiBackend, normalize_bssid
from .capture.csi import CsiUdpBackend
from .capture.ruview_csi import probe as probe_ruview
from .control import (
    AlarmSettingsStore, ArmStateStore, BssidSettingsStore,
    ReceiverSettingsStore, SensingSettingsStore,
)
from .engine import SensingEngine
from .server import make_server
from .state import StateConfig
from .store import Store
from .topology import (
    enabled_sensing_links, load_topology, topology_capture_allowlist,
)

_BANNER = r"""
 ___                   ___
| _ \__ ___ _____ _ _ / __| __ ___ _ __  ___   WiFi Motion Radar
|   / _` \ V / -_) ' \__ \/ _/ _ \ '_ \/ -_)  no camera · no extra hardware
|_|_\__,_|\_/\___|_||_|___/\__\___/ .__/\___|  RuView "$0 / Any WiFi" tier
                                  |_|
"""


def main(argv=None) -> int:
    def _bssid_arg(value):
        try:
            return normalize_bssid(value)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(str(exc))

    p = argparse.ArgumentParser(
        prog="raven-scope",
        description="Turn your laptop's WiFi into a live motion/presence radar.")
    p.add_argument("--backend", default="auto",
                   choices=["auto", "linux", "macos", "windows", "ping", "simulate"],
                   help="capture backend (default: auto-detect)")
    p.add_argument("--simulate", action="store_true",
                   help="run the built-in physics simulator (no radio needed)")
    p.add_argument("--ignore-bssid", action="append", default=[],
                   metavar="BSSID",
                   help="skip this AP/BSSID before fusion (repeatable)")
    p.add_argument("--allow-ssid", action="append", default=[],
                   metavar="SSID",
                   help=("only track BSSIDs with an exact, case-sensitive "
                         "SSID (repeatable)"))
    p.add_argument("--allow-bssid", action="append", type=_bssid_arg, default=[],
                   metavar="BSSID",
                   help="only track this validated BSSID (repeatable)")
    p.add_argument("--config", default=None, metavar="PATH",
                   help=("YAML access-point, receiver, and sensing-link topology; "
                         "dashboard link toggles are atomically saved"))
    p.add_argument("--strict-own-network", action="store_true",
                   help=("Linux: query only the associated BSSID via `iw link`; "
                         "requires --allow-bssid or --config; never scans"))
    p.add_argument("--only-connected", action="store_true",
                   help="track only the AP the interface is associated with")
    p.add_argument("--ping-host", default=None,
                   help="host for the ping fallback (default: gateway)")
    p.add_argument("--allow-sudo", action="store_true",
                   help="macOS: permit `sudo wdutil` for faster RSSI")
    p.add_argument("--interval", type=float, default=0.4,
                   help="seconds between samples (default 0.4)")
    p.add_argument("--calibrate", type=float, default=30.0,
                   help="baseline calibration seconds (default 30)")
    p.add_argument(
        "--hybrid-fusion", choices=["max", "mean", "weighted"], default="max",
        help="Hybrid evidence fusion rule (default: max)")
    p.add_argument(
        "--hybrid-rssi-weight", type=float, default=0.5,
        help="RSSI share for weighted Hybrid fusion, from 0 to 1 (default 0.5)")
    p.add_argument("--db", default="ravenscope.db", help="SQLite log path")
    p.add_argument("--no-store", action="store_true", help="disable logging")
    p.add_argument(
        "--history-retention-days", type=int, choices=(7, 30, 90), default=30,
        metavar="{7,30,90}",
        help="retain signal, motion, and event history for this many days (default 30)")
    p.add_argument("--exit-delay", type=float, default=60.0, metavar="SECONDS",
                   help="seconds before motion alarms activate after arming (default 60)")
    p.add_argument(
        "--arm-state", default="~/.config/ravenscope/arm-state.json",
        metavar="PATH",
        help=("private JSON file for persistent arm state "
              "(default ~/.config/ravenscope/arm-state.json)"))
    p.add_argument(
        "--alarm-settings", default="~/.config/ravenscope/alarm-settings.json",
        metavar="PATH",
        help="private JSON file for sensitivity and confirmation settings")
    p.add_argument(
        "--bssid-settings", default="~/.config/ravenscope/bssid-settings.json",
        metavar="PATH",
        help="private JSON file for dashboard BSSID enable/disable choices")
    p.add_argument(
        "--receiver-settings",
        default="~/.config/ravenscope/receiver-settings.json",
        metavar="PATH",
        help="private JSON file for dashboard receiver enable/disable choices")
    p.add_argument(
        "--sensing-settings",
        default="~/.config/ravenscope/sensing-settings.json",
        metavar="PATH",
        help=("private JSON file for sensing mode, technology-specific "
              "motion thresholds, and per-path baselines"))
    p.add_argument(
        "--host", default="127.0.0.1",
        help=("dashboard listen address; use 0.0.0.0 for all local interfaces "
              "(the address must belong to this machine)"))
    p.add_argument("--port", type=int, default=8731)
    p.add_argument("--no-browser", action="store_true")
    p.add_argument("--headless", action="store_true",
                   help="no server/UI; print state to the terminal")
    args = p.parse_args(argv)
    control_password = os.environ.get("RAVENSCOPE_CONTROL_PASSWORD")
    if control_password is not None and (
            len(control_password) < 12 or
            not all(0x21 <= ord(character) <= 0x7e
                    for character in control_password)):
        p.error(
            "RAVENSCOPE_CONTROL_PASSWORD must be at least 12 visible ASCII characters")
    if not math.isfinite(args.exit_delay) or args.exit_delay < 0:
        p.error("--exit-delay must be a finite, non-negative number")
    if not math.isfinite(args.calibrate) or args.calibrate < 0:
        p.error("--calibrate must be a finite, non-negative number")
    if (not math.isfinite(args.hybrid_rssi_weight) or
            not 0 <= args.hybrid_rssi_weight <= 1):
        p.error("--hybrid-rssi-weight must be between 0 and 1")
    topology = None
    if args.config:
        try:
            topology = load_topology(args.config)
        except ValueError as exc:
            print(f"  ✗ {exc}", file=sys.stderr)
            return 2
    if args.simulate and topology:
        p.error("--simulate cannot be combined with --config")
    if args.strict_own_network and not (
            args.allow_bssid or topology):
        p.error("--strict-own-network requires --allow-bssid or --config")
    if topology and args.allow_ssid:
        p.error("--allow-ssid cannot be combined with --config")

    print(_BANNER)
    rssi_backends = {}
    try:
        if topology:
            if args.backend not in ("auto", "linux"):
                p.error("receiver type in --config selects the capture backend")
            access_points = topology_capture_allowlist(topology)
            linux_receivers = [
                receiver for receiver in topology["receivers"]
                if receiver["type"] == "linux_wifi"]
            if linux_receivers:
                if not sys.platform.startswith("linux"):
                    p.error("linux_wifi receivers require RavenScope to run on Linux")
                for receiver in linux_receivers:
                    rssi_backends[receiver["id"]] = select_backend(
                        kind="linux", iface=receiver["interface"],
                        allow_sudo=args.allow_sudo,
                        ignore_bssids=args.ignore_bssid,
                        only_connected=args.only_connected,
                        allow_bssids=args.allow_bssid,
                        strict_own_network=args.strict_own_network,
                        access_points=access_points)
                backend = rssi_backends[linux_receivers[0]["id"]]
            else:
                if args.allow_bssid or args.only_connected or args.strict_own_network:
                    p.error("RSSI capture options require a linux_wifi receiver")
                backend = NoRssiBackend()
        else:
            kind = "simulate" if args.simulate else args.backend
            backend = select_backend(
                kind=kind, allow_sudo=args.allow_sudo,
                ping_host=args.ping_host, ignore_bssids=args.ignore_bssid,
                only_connected=args.only_connected, allow_ssids=args.allow_ssid,
                allow_bssids=args.allow_bssid,
                strict_own_network=args.strict_own_network)
    except RuntimeError as e:
        for opened_backend in rssi_backends.values():
            try:
                opened_backend.close()
            except Exception:
                pass
        print(f"  ✗ {e}", file=sys.stderr)
        return 2

    rv = probe_ruview()
    print(f"  capture backend : {backend.name} — {backend.description}")
    print(f"  RuView CSI core : {'detected v'+str(rv.version) if rv.installed else 'not installed'}")
    print(f"  sample interval : {args.interval:.2f}s   calibration: {args.calibrate:.0f}s")
    csi_backend = None
    csi_node_configurations = {}
    csi_receivers = {
        receiver["id"]: receiver
        for receiver in (topology or {}).get("receivers", ())
        if receiver["type"] == "esp32_csi"
    }
    linked_csi_receivers = {
        link["receiver"] for link in (topology or {}).get("sensing_links", ())
        if link["measurement"] == "csi" and link["enabled"]
    }
    if linked_csi_receivers:
        active_csi_receivers = [
            csi_receivers[receiver_id]
            for receiver_id in sorted(linked_csi_receivers)
        ]
        bind_values = {
            (receiver["bind_address"], receiver["port"])
            for receiver in active_csi_receivers
        }
        if len(bind_values) != 1:
            print(
                "  ✗ all ESP32 CSI receivers must share bind_address and port",
                file=sys.stderr)
            backend.close()
            return 2
        csi_bind, csi_port = next(iter(bind_values))
        for receiver in active_csi_receivers:
            csi_node_configurations[receiver["node_id"]] = {
                "allowed_sources": receiver["allowed_sources"],
                "calibration_seconds": receiver["calibration_seconds"],
            }
        try:
            csi_backend = CsiUdpBackend(
                node_configurations=csi_node_configurations,
                bind_address=csi_bind, port=csi_port,
                calibration_seconds=args.calibrate)
        except ValueError as exc:
            print(f"  ✗ CSI configuration: {exc}", file=sys.stderr)
            backend.close()
            return 2
        print(
            f"  CSI receivers   : UDP {csi_bind}:{csi_port} "
            f"({len(csi_node_configurations)} authorized node(s))")
    else:
        print("  CSI receiver    : not configured (RSSI remains available)")
    if backend.quantity == "proxy":
        print("  note            : using ping-jitter proxy (no RSSI tool found)")
    print()

    store = (None if args.no_store else Store(
        args.db, retention_days=args.history_retention_days))
    engine = SensingEngine(
        backend=backend, store=store, interval=args.interval,
        calibrate_seconds=args.calibrate, state_cfg=StateConfig(),
        ruview_note=rv.note, ruview_installed=rv.installed,
        topology_config_path=args.config,
        arm_state_store=ArmStateStore(args.arm_state),
        alarm_settings_store=AlarmSettingsStore(args.alarm_settings),
        bssid_settings_store=BssidSettingsStore(args.bssid_settings),
        receiver_settings_store=ReceiverSettingsStore(args.receiver_settings),
        sensing_settings_store=SensingSettingsStore(args.sensing_settings),
        exit_delay_seconds=args.exit_delay,
        control_enabled=True,
        control_auth_required=bool(control_password),
        csi_backend=csi_backend,
        rssi_backends=rssi_backends,
        rssi_backend_factory=(
            lambda receiver, allowlist: select_backend(
                kind="linux", iface=receiver["interface"],
                allow_sudo=args.allow_sudo,
                ignore_bssids=args.ignore_bssid,
                only_connected=args.only_connected,
                allow_bssids=args.allow_bssid,
                strict_own_network=args.strict_own_network,
                access_points=allowlist)
            if receiver.get("type") == "linux_wifi" else None),
        topology_config=topology or {},
        hybrid_fusion=args.hybrid_fusion,
        hybrid_rssi_weight=args.hybrid_rssi_weight)
    engine.start()

    if args.headless:
        try:
            return _headless_loop(engine)
        finally:
            if store:
                store.close()

    try:
        httpd = make_server(
            engine, store, host=args.host, port=args.port,
            control_password=control_password)
    except OSError as exc:
        engine.stop()
        if store:
            store.close()
        hint = (
            "the --host address must be assigned to this machine; use "
            "--host 0.0.0.0 to listen on all interfaces"
            if exc.errno == errno.EADDRNOTAVAIL else
            "the dashboard port may already be in use"
            if exc.errno == errno.EADDRINUSE else
            "check the dashboard bind address and port")
        print(
            f"  ✗ cannot start dashboard at {args.host}:{args.port}: "
            f"{exc}\n    {hint}",
            file=sys.stderr)
        return 2
    url = f"http://{args.host}:{args.port}/"
    print(f"  ▶ dashboard live at  {url}")
    if control_password:
        print("    arm/disarm control: enabled (password protected)")
    else:
        print("    arm/disarm control: enabled (no password configured)")
    print("    (Ctrl-C to stop)\n")
    if not args.no_browser:
        threading.Timer(0.8, lambda: _open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n  stopping…")
    finally:
        httpd.shutdown()
        engine.stop()
        if store:
            store.close()
    return 0


def _open(url):
    try:
        webbrowser.open(url)
    except Exception:
        pass


def _headless_loop(engine) -> int:
    try:
        while True:
            s = engine.get_snapshot()
            bar = "█" * int(min(1.0, s.get("energy", 0)) * 30)
            cal = " [calibrating]" if s.get("calibrating") else ""
            sys.stdout.write(
                f"\r{s.get('state','?'):>7}  energy {s.get('energy',0):.3f} "
                f"|{bar:<30}| links {s.get('n_links',0)}{cal}   ")
            sys.stdout.flush()
            time.sleep(0.5)
    except KeyboardInterrupt:
        print("\n  stopping…")
        engine.stop()
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
