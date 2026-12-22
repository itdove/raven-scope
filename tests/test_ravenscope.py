"""Stdlib-only unit test suite for RavenScope."""

from __future__ import annotations

import ctypes
import errno
import io
import json
import os
import sqlite3
import struct
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from ravenscope.cli import main as cli_main
from ravenscope.capture import CaptureBackend, Sample, select_backend
from ravenscope.capture.base import NoRssiBackend
from ravenscope.capture.csi import CsiObservation, CsiUdpBackend
from ravenscope.capture.linux import LinuxBackend, _iw_scan_observations
from ravenscope.capture.macos import MacOSBackend
from ravenscope.capture.windows import (
    WindowsBackend,
    _DOT11_SSID,
    _ERROR_ACCESS_DENIED,
    _ERROR_SUCCESS,
    _GUID,
    _WLAN_BSS_ENTRY,
    _WLAN_BSS_LIST,
    _WLAN_CONNECTION_ATTRIBUTES,
    _WLAN_INTERFACE_INFO,
    _WLAN_INTERFACE_INFO_LIST,
    _WLAN_INTERFACE_STATE_CONNECTED,
    _WLAN_INTF_OPCODE_CURRENT_CONNECTION,
    _WLAN_INTF_OPCODE_RSSI,
)
from ravenscope.control import ArmStateStore
from ravenscope.dsp import Hampel, LinkProcessor
from ravenscope.engine import SensingEngine
from ravenscope.fusion import fuse_energy
from ravenscope.notify import format_motion_notification, validate_local_ntfy_url
from ravenscope.server import _Handler
from ravenscope.state import ACTIVE, EMPTY, MOTION, STILL, RoomState, StateConfig
from ravenscope.store import Store
from ravenscope.topology import (
    load_topology, save_topology, topology_capture_allowlist,
)


def _encode_utf16_field(arr, text: str) -> None:
    raw = text.encode("utf-16-le")
    n = min(len(raw) // 2, len(arr) - 1)
    for i in range(n):
        arr[i] = int.from_bytes(raw[2 * i : 2 * i + 2], "little")
    arr[n] = 0


def _fill_ssid(ssid_struct: _DOT11_SSID, name: str) -> None:
    raw = name.encode("utf-8")[:32]
    ssid_struct.uSSIDLength = len(raw)
    for i, b in enumerate(raw):
        ssid_struct.ucSSID[i] = b


class _FakeFn:
    """Mimics a ctypes foreign function accepting argtypes/restype."""

    def __init__(self, impl):
        self._impl = impl
        self.argtypes = None
        self.restype = None

    def __call__(self, *args):
        return self._impl(*args)


class _FakeWlanApi:
    """In-memory mock of Win32 `wlanapi.dll` using real ctypes structs/pointers."""

    def __init__(self, rssi_dbm: int = -54, location_denied: bool = False):
        self.rssi_dbm = rssi_dbm
        self.neighbor_rssi = -68
        self.location_denied = location_denied
        self.scans = 0
        self.closed = 0
        self._allocations = {}  # address -> ctypes buffer (keeps memory alive)

        self.WlanOpenHandle = _FakeFn(self._open_handle)
        self.WlanCloseHandle = _FakeFn(self._close_handle)
        self.WlanEnumInterfaces = _FakeFn(self._enum_interfaces)
        self.WlanScan = _FakeFn(self._scan)
        self.WlanQueryInterface = _FakeFn(self._query_interface)
        self.WlanGetNetworkBssList = _FakeFn(self._get_bss_list)
        self.WlanFreeMemory = _FakeFn(self._free_memory)

    @property
    def live_allocations(self) -> int:
        return len(self._allocations)

    def _keep(self, buf) -> int:
        addr = ctypes.addressof(buf)
        self._allocations[addr] = buf
        return addr

    def _open_handle(self, version, reserved, neg_ptr, handle_ptr):
        neg_ptr._obj.value = 2
        handle_ptr._obj.value = 0xBEEF
        return _ERROR_SUCCESS

    def _close_handle(self, handle, reserved):
        self.closed += 1
        return _ERROR_SUCCESS

    def _enum_interfaces(self, handle, reserved, pp_list):
        buf = _WLAN_INTERFACE_INFO_LIST()
        buf.dwNumberOfItems = 1
        buf.dwIndex = 0
        buf.InterfaceInfo[0].InterfaceGuid.Data1 = 0x12345678
        _encode_utf16_field(
            buf.InterfaceInfo[0].strInterfaceDescription,
            "Intel(R) Wi-Fi 6 AX201 160MHz",
        )
        buf.InterfaceInfo[0].isState = _WLAN_INTERFACE_STATE_CONNECTED
        addr = self._keep(buf)
        pp_list._obj.contents = _WLAN_INTERFACE_INFO_LIST.from_address(addr)
        return _ERROR_SUCCESS

    def _scan(self, handle, guid_ptr, ssid_ptr, ie_ptr, reserved):
        if self.location_denied:
            return _ERROR_ACCESS_DENIED
        self.scans += 1
        return _ERROR_SUCCESS

    def _query_interface(self, handle, guid_ptr, opcode, reserved,
                         dsize_ptr, pp_data, vtype_ptr):
        if opcode == _WLAN_INTF_OPCODE_CURRENT_CONNECTION:
            if self.location_denied:
                return _ERROR_ACCESS_DENIED
            conn = _WLAN_CONNECTION_ATTRIBUTES()
            conn.isState = _WLAN_INTERFACE_STATE_CONNECTED
            _fill_ssid(conn.wlanAssociationAttributes.dot11Ssid, "HomeWiFi")
            for i, b in enumerate((0xAA, 0xBB, 0xCC, 0x11, 0x22, 0x33)):
                conn.wlanAssociationAttributes.dot11Bssid[i] = b
            conn.wlanAssociationAttributes.wlanSignalQuality = 88
            addr = self._keep(conn)
            dsize_ptr._obj.value = ctypes.sizeof(conn)
            pp_data._obj.value = addr
            return _ERROR_SUCCESS

        if opcode == _WLAN_INTF_OPCODE_RSSI:
            val = ctypes.c_int32(self.rssi_dbm)
            addr = self._keep(val)
            dsize_ptr._obj.value = ctypes.sizeof(val)
            pp_data._obj.value = addr
            return _ERROR_SUCCESS

        return 1

    def _get_bss_list(self, handle, guid_ptr, ssid_ptr, bss_type,
                      sec_enabled, reserved, pp_bss):
        if self.location_denied:
            return _ERROR_ACCESS_DENIED

        class _TwoBss(ctypes.Structure):
            _fields_ = [
                ("dwTotalSize", ctypes.c_uint32),
                ("dwNumberOfItems", ctypes.c_uint32),
                ("entries", _WLAN_BSS_ENTRY * 2),
            ]

        bss = _TwoBss()
        bss.dwTotalSize = ctypes.sizeof(bss)
        bss.dwNumberOfItems = 2

        # Entry 0: connected AP (stale BSS cache value -60, should not override live -54)
        _fill_ssid(bss.entries[0].dot11Ssid, "HomeWiFi")
        for i, b in enumerate((0xAA, 0xBB, 0xCC, 0x11, 0x22, 0x33)):
            bss.entries[0].dot11Bssid[i] = b
        bss.entries[0].lRssi = -60
        bss.entries[0].uLinkQuality = 80

        # Entry 1: neighbor AP
        _fill_ssid(bss.entries[1].dot11Ssid, "NeighborMesh")
        for i, b in enumerate((0xDE, 0xAD, 0xBE, 0xEF, 0x00, 0x01)):
            bss.entries[1].dot11Bssid[i] = b
        bss.entries[1].lRssi = self.neighbor_rssi
        bss.entries[1].uLinkQuality = 64

        addr = self._keep(bss)
        pp_bss._obj.contents = _WLAN_BSS_LIST.from_address(addr)
        return _ERROR_SUCCESS

    def _free_memory(self, ptr):
        if isinstance(ptr, int):
            addr = ptr
        elif hasattr(ptr, "value"):
            addr = ptr.value
        else:
            addr = ctypes.cast(ptr, ctypes.c_void_p).value
        self._allocations.pop(addr, None)


class WindowsBackendTests(unittest.TestCase):
    def test_win32_struct_sizes_match_llp64_abi(self):
        self.assertEqual(ctypes.sizeof(_GUID), 16)
        self.assertEqual(ctypes.sizeof(_DOT11_SSID), 36)
        self.assertEqual(ctypes.sizeof(_WLAN_INTERFACE_INFO), 532)
        if ctypes.alignment(ctypes.c_uint64) == 8:
            self.assertEqual(ctypes.sizeof(_WLAN_BSS_ENTRY), 360)

    def test_wlanapi_live_rssi_and_periodic_scan_issue_2(self):
        fake = _FakeWlanApi(rssi_dbm=-54)
        b = WindowsBackend(scan_interval=3.5, wlanapi=fake)
        self.assertTrue(b.available())

        s1 = b.read()
        self.assertIsNotNone(s1)
        self.assertEqual(s1.primary, "AA:BB:CC:11:22:33")
        # Live opcode_rssi (-54 dBm) wins over cached BSS entry (-60 dBm)
        self.assertEqual(s1.links["AA:BB:CC:11:22:33"], -54.0)
        self.assertEqual(s1.links["DE:AD:BE:EF:00:01"], -68.0)
        self.assertEqual(s1.ssids["DE:AD:BE:EF:00:01"], "NeighborMesh")
        self.assertEqual(fake.scans, 1)
        self.assertEqual(fake.live_allocations, 0)

        # Immediate next tick: RSSI updates live without needing another scan
        fake.rssi_dbm = -47
        s2 = b.read()
        self.assertEqual(s2.links["AA:BB:CC:11:22:33"], -47.0)
        self.assertEqual(fake.scans, 1)  # throttled within 3.5s window
        self.assertEqual(fake.live_allocations, 0)

        # After scan_interval elapses, WlanScan triggers automatically
        b._last_scan -= 4.0
        fake.neighbor_rssi = -62
        s3 = b.read()
        self.assertEqual(fake.scans, 2)
        self.assertEqual(s3.links["DE:AD:BE:EF:00:01"], -62.0)
        self.assertEqual(fake.live_allocations, 0)

        b.close()
        self.assertEqual(fake.closed, 1)

    def test_wlanapi_graceful_degradation_when_location_services_denied(self):
        fake = _FakeWlanApi(rssi_dbm=-59, location_denied=True)
        b = WindowsBackend(wlanapi=fake)
        self.assertTrue(b.available())
        s = b.read()
        self.assertIsNotNone(s)
        self.assertEqual(s.primary, "connected")
        self.assertEqual(s.links["connected"], -59.0)
        self.assertIn("Location Services", b.description)
        self.assertEqual(fake.live_allocations, 0)
        b.close()

    def test_netsh_fallback_supports_non_english_windows_locales(self):
        # Polish Windows 10 netsh output ("Sygnał" instead of "Signal")
        polish_iface = """
Nazwa                  : Wi-Fi
Stan                   : połączono
Identyfikator SSID     : DomowyRouter
Identyfikator BSSID    : aa:bb:cc:dd:ee:01
Sygnał                 : 84%
"""
        polish_nets = """
SSID 1 : DomowyRouter
    Typ sieci               : Infrastruktura
    BSSID 1                 : aa:bb:cc:dd:ee:01
         Sygnał             : 80%
SSID 2 : Sasiad:5G
    BSSID 1                 : 11:22:33:44:55:66
         Sygnał             : 50%
"""
        bssid, pct, ssid = WindowsBackend._parse_interface(polish_iface)
        self.assertEqual(bssid, "AA:BB:CC:DD:EE:01")
        self.assertEqual(pct, 84.0)
        self.assertEqual(ssid, "DomowyRouter")

        nets = WindowsBackend._parse_networks(polish_nets)
        self.assertEqual(nets["AA:BB:CC:DD:EE:01"], (80.0, "DomowyRouter"))
        self.assertEqual(nets["11:22:33:44:55:66"], (50.0, "Sasiad:5G"))


class LinuxAndBackendSelectionTests(unittest.TestCase):
    def test_nmcli_parses_leading_space_neighbors_and_colon_ssids(self):
        sample_nmcli = "\n".join([
            "*:80:My:Office:5G:00:00:5E:00:53:01",
            " :62:neighbour-1:00:00:5e:00:53:02",
            " :44:neighbour-2:00:00:5E:00:53:03",
        ])
        b = LinuxBackend()
        b._mode = "nmcli"
        with mock.patch(
                "ravenscope.capture.linux._run",
                return_value=sample_nmcli) as run:
            s = b.read()
        self.assertIsNotNone(s)
        self.assertEqual(s.primary, "00:00:5E:00:53:01")
        self.assertEqual(len(s.links), 3)
        self.assertEqual(s.ssids["00:00:5E:00:53:01"], "My:Office:5G")
        self.assertIn("00:00:5E:00:53:02", s.links)
        self.assertIn("00:00:5E:00:53:03", s.links)
        self.assertEqual(
            run.call_args_list[0].args[0][-2:], ["--rescan", "no"])

    def test_nmcli_rssi_uses_kernel_source_age_and_is_labeled_as_proxy(self):
        bssid = "00:00:5E:00:53:01"
        nmcli = f"*:80:HomeWiFi:{bssid}\n"
        scan_dump = f"""BSS {bssid}(on wlan0)
\tfreq: 2412
\tsignal: -62.00 dBm
\tlast seen: 4998.250s [boottime]
\tlast seen: 1750 ms ago
"""
        backend = LinuxBackend(iface="wlan0")
        backend._mode = "nmcli"
        with mock.patch(
                "ravenscope.capture.linux._run",
                side_effect=[nmcli, scan_dump]), \
                mock.patch(
                    "ravenscope.capture.linux.shutil.which",
                    return_value="/usr/sbin/iw"), \
                mock.patch("ravenscope.capture.linux.time.time",
                           return_value=1_700_000_000.0), \
                mock.patch("ravenscope.capture.linux.time.clock_gettime",
                           return_value=5000.0):
            sample = backend.read()

        self.assertTrue(sample.source_age_required)
        self.assertEqual(sample.unit, "pseudo-dBm (NetworkManager SIGNAL %)")
        self.assertAlmostEqual(sample.link_ages[bssid], 1.75)
        self.assertAlmostEqual(
            sample.link_timestamps[bssid], 1_699_999_998.25)
        self.assertEqual(sample.links[bssid], -60.0)

    def test_iw_scan_age_without_boottime_is_supported(self):
        bssid = "00:00:5E:00:53:01"
        observations = _iw_scan_observations(
            f"BSS {bssid}(on wlan0)\n\tlast seen: 2250 ms ago\n",
            wall_now=1000.0, boot_now=None)
        self.assertEqual(observations[bssid], (997.75, 2.25))

    def test_physical_ap_prefers_recent_radio_over_stale_stronger_cache(self):
        stale = "AA:BB:CC:DD:EE:01"
        recent = "AA:BB:CC:DD:EE:02"
        nmcli = (
            f" :95:2412 MHz:{stale}\n"
            f" :60:2437 MHz:{recent}\n")
        scan_dump = (
            f"BSS {stale}(on wlan0)\n"
            "\tlast seen: 4990.000s [boottime]\n"
            f"BSS {recent}(on wlan0)\n"
            "\tlast seen: 4999.500s [boottime]\n")
        backend = LinuxBackend(
            iface="wlan0", access_points={"Home": [stale, recent]})
        backend._mode = "nmcli"
        with mock.patch(
                "ravenscope.capture.linux._run",
                side_effect=[nmcli, scan_dump]), \
                mock.patch(
                    "ravenscope.capture.linux.shutil.which",
                    return_value="/usr/sbin/iw"), \
                mock.patch("ravenscope.capture.linux.time.time",
                           return_value=1_700_000_000.0), \
                mock.patch("ravenscope.capture.linux.time.clock_gettime",
                           return_value=5000.0):
            sample = backend.read()
        self.assertEqual(set(sample.links), {recent})
        self.assertEqual(sample.link_ages[recent], 0.5)

    def test_linux_allow_ssid_keeps_multiple_exact_matches_and_ignores_bssid(self):
        sample_nmcli = "\n".join([
            "*:80:HomeWiFi:00:00:5E:00:53:01",
            " :72:Office-5G:00:00:5E:00:53:02",
            " :60:Neighbor:00:00:5E:00:53:03",
            " :55:HomeWiFi:00:00:5E:00:53:04",
            " :50:homewifi:00:00:5E:00:53:05",
        ])
        b = LinuxBackend(
            allow_ssids=["HomeWiFi", "Office-5G"],
            ignore_bssids=["00:00:5E:00:53:04"],
        )
        b._mode = "nmcli"
        with mock.patch("ravenscope.capture.linux._run", return_value=sample_nmcli):
            s = b.read()

        self.assertIsNotNone(s)
        self.assertEqual(set(s.links), {
            "00:00:5E:00:53:01",
            "00:00:5E:00:53:02",
        })
        self.assertEqual(s.ssids, {
            "00:00:5E:00:53:01": "HomeWiFi",
            "00:00:5E:00:53:02": "Office-5G",
        })

    def test_linux_allow_ssid_excludes_missing_and_hidden_names(self):
        sample_nmcli = "\n".join([
            "*:80:HomeWiFi:00:00:5E:00:53:01",
            " :70::00:00:5E:00:53:02",
            " :60:--:00:00:5E:00:53:03",
        ])
        b = LinuxBackend(allow_ssids=["HomeWiFi", "--"])
        b._mode = "nmcli"
        with mock.patch("ravenscope.capture.linux._run", return_value=sample_nmcli):
            s = b.read()

        self.assertIsNotNone(s)
        self.assertEqual(set(s.links), {"00:00:5E:00:53:01"})

    def test_linux_allow_ssid_filters_iw_fallback_and_empty_results(self):
        iw_neighbor = """Connected to 00:00:5E:00:53:03
        SSID: Neighbor
        signal: -61 dBm
"""
        nmcli_disallowed = ":60:Neighbor:00:00:5E:00:53:03"
        b = LinuxBackend(allow_ssids=["HomeWiFi"])
        b._mode = "nmcli"
        with mock.patch("ravenscope.capture.linux._run",
                        side_effect=[nmcli_disallowed, iw_neighbor]), \
                mock.patch.object(b, "_iface", return_value="wlan0"):
            self.assertIsNone(b.read())

        hidden = """Connected to 00:00:5E:00:53:04
        signal: -59 dBm
"""
        b._mode = "iw"
        with mock.patch("ravenscope.capture.linux._run", return_value=hidden), \
                mock.patch.object(b, "_iface", return_value="wlan0"):
            self.assertIsNone(b.read())

    def test_cli_forwards_repeated_capture_allowlists(self):
        with mock.patch("ravenscope.cli.select_backend",
                        side_effect=RuntimeError("stop")) as select:
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(
                    cli_main([
                        "--allow-ssid", "HomeWiFi", "--allow-ssid", "Office-5G",
                        "--allow-bssid", "aa:bb:cc:dd:ee:01",
                        "--allow-bssid", "AA:BB:CC:DD:EE:02",
                        "--strict-own-network",
                    ]),
                    2,
                )
        self.assertEqual(select.call_args.kwargs["allow_ssids"],
                         ["HomeWiFi", "Office-5G"])
        self.assertEqual(select.call_args.kwargs["allow_bssids"], [
            "AA:BB:CC:DD:EE:01",
            "AA:BB:CC:DD:EE:02",
        ])
        self.assertTrue(select.call_args.kwargs["strict_own_network"])

    def test_deprecated_physical_ap_cli_option_is_removed(self):
        with self.assertRaises(SystemExit) as caught, \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            cli_main(["--allow-ap", "LivingRoom=AA:BB:CC:DD:EE:01"])
        self.assertEqual(caught.exception.code, 2)

    def test_cli_explains_dashboard_host_must_be_local(self):
        with tempfile.TemporaryDirectory() as td:
            error = io.StringIO()
            with mock.patch(
                    "ravenscope.cli.make_server",
                    side_effect=OSError(
                        errno.EADDRNOTAVAIL, "Cannot assign requested address")), \
                    redirect_stdout(io.StringIO()), redirect_stderr(error):
                result = cli_main([
                    "--simulate", "--db", os.path.join(td, "test.db"),
                    "--host", "192.0.2.10", "--no-browser",
                ])
        self.assertEqual(result, 2)
        self.assertIn("must be assigned to this machine", error.getvalue())
        self.assertIn("--host 0.0.0.0", error.getvalue())

    def test_physical_ap_capture_keeps_one_authorized_bssid_per_band(self):
        ap_24_first = "AA:BB:CC:DD:EE:01"
        ap_24_best = "AA:BB:CC:DD:EE:02"
        ap_5 = "AA:BB:CC:DD:EE:03"
        office_24 = "AA:BB:CC:DD:EE:05"
        ap_6 = "AA:BB:CC:DD:EE:06"
        sample_nmcli = "\n".join([
            f"*:80:2412 MHz:{ap_24_first}",
            f" :95:2437 MHz:{ap_24_best}",
            f" :75:5180 MHz:{ap_5}",
            f" :99:2412 MHz:AA:BB:CC:DD:EE:04",  # unauthorized neighbor
            f" :60:2462 MHz:{office_24}",
            f" :90:5975 MHz:{ap_6}",  # authorized but unsupported 6 GHz
        ])
        backend = LinuxBackend(access_points={
            "Living room": [ap_24_first, ap_24_best, ap_5, ap_6],
            "Office": [office_24],
        })
        backend._mode = "nmcli"
        with mock.patch("ravenscope.capture.linux._run",
                        return_value=sample_nmcli) as run:
            sample = backend.read()

        self.assertEqual(set(sample.links), {ap_24_best, ap_5, office_24})
        self.assertEqual(sample.physical_aps, {
            ap_24_best: "Living room",
            ap_5: "Living room",
            office_24: "Office",
        })
        self.assertEqual(sample.bands, {
            ap_24_best: "2.4 GHz",
            ap_5: "5 GHz",
            office_24: "2.4 GHz",
        })
        self.assertEqual(sample.ap_locations, {
            ap_24_best: "", ap_5: "", office_24: "",
        })
        self.assertEqual(sample.ssids, {})
        self.assertEqual(
            run.call_args_list[0].args[0][5], "IN-USE,SIGNAL,FREQ,BSSID")
        self.assertEqual(
            run.call_args_list[0].args[0][-2:], ["--rescan", "no"])
        self.assertEqual(sample.primary, None)
        sample.source_age_required = False
        sample.link_timestamps = {
            bssid: sample.ts for bssid in sample.links
        }
        with tempfile.TemporaryDirectory() as td:
            store = Store(os.path.join(td, "physical-aps.db"))
            try:
                engine = SensingEngine(
                    backend, store=store, calibrate_seconds=30.0)
                engine._process(sample, calibrating=True)
                self.assertEqual(
                    {link["physical_ap"] for link in engine.get_snapshot()["links"]},
                    {"Living room", "Office"},
                )
                with store._lock:
                    logged_links = store._conn.execute(
                        "SELECT n_links FROM samples").fetchone()[0]
                self.assertEqual(logged_links, 3)
            finally:
                store.close()

    def test_physical_ap_capture_fails_closed_without_authorized_band_sample(self):
        authorized = "AA:BB:CC:DD:EE:01"
        neighbor_iw = """Connected to AA:BB:CC:DD:EE:02 (on wlan0)
\tSSID: NeighborSSID
\tfreq: 5180
\tsignal: -45 dBm
"""
        backend = LinuxBackend(
            iface="wlan0", access_points={"Own AP": [authorized]})
        backend._mode = "nmcli"
        with mock.patch("ravenscope.capture.linux._run",
                         side_effect=[
                             " :99:2412 MHz:AA:BB:CC:DD:EE:02\n"
                             " :90:5975 MHz:AA:BB:CC:DD:EE:01",
                             "",
                             neighbor_iw,
                         ]) as run:
            self.assertIsNone(backend.read())
        self.assertEqual(run.call_count, 3)
        self.assertEqual(run.call_args.args[0], ["iw", "dev", "wlan0", "link"])

    def test_physical_ap_selection_never_falls_back_to_ping(self):
        with mock.patch("ravenscope.capture.sys.platform", "linux"), \
                mock.patch.object(LinuxBackend, "available", return_value=False), \
                mock.patch("ravenscope.capture.PingBackend.available",
                           return_value=True) as ping_available:
            with self.assertRaisesRegex(RuntimeError, "configured access points require"):
                select_backend(
                    kind="auto",
                    access_points={"Home": ["AA:BB:CC:DD:EE:01"]},
                )
        ping_available.assert_not_called()

    def test_strict_linux_reads_only_allowlisted_association_without_scanning(self):
        allowed_bssid = "AA:BB:CC:DD:EE:01"
        output = """Connected to aa:bb:cc:dd:ee:01 (on wlan0)
\tSSID: HomeWiFi
\tfreq: 5180
\tsignal: -52 dBm
"""
        with mock.patch("ravenscope.capture.sys.platform", "linux"), \
                mock.patch("ravenscope.capture.linux.shutil.which",
                        side_effect=lambda name: "/usr/sbin/iw" if name == "iw" else None), \
                mock.patch("ravenscope.capture.linux._run", return_value=output) as run:
            b = select_backend(
                kind="linux", iface="wlan0", allow_bssids=[allowed_bssid],
                strict_own_network=True,
            )
            sample = b.read()

        self.assertTrue(b.strict_own_network)
        self.assertEqual(run.call_args.args[0], ["iw", "dev", "wlan0", "link"])
        self.assertEqual(set(sample.links), {allowed_bssid})
        self.assertEqual(sample.ssids, {allowed_bssid: "HomeWiFi"})

    def test_strict_linux_fails_closed_for_bad_or_unallowed_associations(self):
        b = LinuxBackend(
            iface="wlan0", allow_bssids=["AA:BB:CC:DD:EE:01"],
            strict_own_network=True,
        )
        invalid_outputs = [
            "Not connected.\n",
            "Connected to AA:BB:CC:DD:EE:02 (on wlan0)\n\tSSID: Neighbor\n"
            "\tsignal: -60 dBm\n",
            "Connected to AA:BB:CC:DD:EE:GG (on wlan0)\n\tSSID: Bad\n"
            "\tsignal: -60 dBm\n",
            "Connected to AA:BB:CC:DD:EE:01 (on wlan0)\n\tSSID: HomeWiFi\n",
        ]
        with mock.patch.object(b, "_iface", return_value="wlan0"):
            for output in invalid_outputs:
                with self.subTest(output=output), \
                        mock.patch("ravenscope.capture.linux._run",
                                   return_value=output):
                    self.assertIsNone(b.read())

    def test_strict_selection_requires_allowlist_and_never_falls_back_to_ping(self):
        with self.assertRaisesRegex(RuntimeError, "requires --allow-bssid or --config"):
            select_backend(kind="linux", strict_own_network=True)

        with mock.patch("ravenscope.capture.sys.platform", "linux"), \
                mock.patch.object(LinuxBackend, "available", return_value=False), \
                mock.patch("ravenscope.capture.PingBackend.available",
                           return_value=True) as ping_available:
            with self.assertRaisesRegex(RuntimeError, "requires the Linux `iw`"):
                select_backend(
                    kind="auto",
                    allow_bssids=["AA:BB:CC:DD:EE:01"],
                    strict_own_network=True,
                )
        ping_available.assert_not_called()

    def test_allow_bssid_filters_normal_mode_without_changing_default(self):
        b = select_backend(
            kind="simulate",
            allow_bssids=["02:00:00:00:00:01"],
        )
        sample = b.read()
        self.assertEqual(set(sample.links), {"02:00:00:00:00:01"})

        default = select_backend(kind="simulate").read()
        self.assertEqual(len(default.links), 5)

    def test_universal_ignore_bssid_and_only_connected_filters(self):
        b = select_backend(
            kind="simulate",
            ignore_bssids=["02:00:00:00:00:01", "02:00:00:00:00:02"],
        )
        s = b.read()
        self.assertIsNotNone(s)
        self.assertNotIn("02:00:00:00:00:01", s.links)
        self.assertNotIn("02:00:00:00:00:02", s.links)
        self.assertEqual(len(s.links), 3)

        b_only = select_backend(kind="simulate", only_connected=True)
        s_only = b_only.read()
        self.assertEqual(len(s_only.links), 1)
        self.assertEqual(list(s_only.links.keys()), [s_only.primary])

    def test_explicit_macos_backend_forwards_allow_sudo(self):
        with mock.patch.object(MacOSBackend, "available", return_value=True):
            b = select_backend(kind="macos", iface="en1", allow_sudo=True)
        self.assertIsInstance(b, MacOSBackend)
        self.assertTrue(b.allow_sudo)
        self.assertEqual(b.iface, "en1")


class TopologyAndCsiTests(unittest.TestCase):
    BSSID_A = "02:00:00:00:00:01"
    BSSID_B = "02:00:00:00:00:02"
    TOPOLOGY = """\
access_points:
  - id: ap-one
    name: AP one
    location: Study
    bssids:
      - "02:00:00:00:00:01"
      - "02:00:00:00:00:02"
receivers:
  - id: laptop
    name: Linux laptop
    type: linux_wifi
    location: Study
    interface: wlan0
  - id: esp-a
    name: ESP receiver A
    type: esp32_csi
    location: Hall
    node_id: 7
    allowed_sources:
      - "192.0.2.10/32"
    bind_address: "0.0.0.0"
    port: 5005
    calibration_seconds: 0
sensing_links:
  - id: laptop-rssi
    receiver: laptop
    measurement: rssi
    enabled: true
  - id: esp-csi
    receiver: esp-a
    measurement: csi
    enabled: true
"""

    @staticmethod
    def _frame(node_id=7, sequence=1, flags=0):
        values = []
        for index in range(32):
            values.extend((20 + (index % 7), -12 + (index % 5)))
        header = struct.pack(
            "<IBBHIIbbBB", 0xC5110001, node_id, 1, 32,
            2437, sequence, -45, -95, 0, flags)
        return header + struct.pack("<64b", *values)

    def _write(self, path, body=None):
        with open(path, "w", encoding="utf-8") as stream:
            stream.write(self.TOPOLOGY if body is None else body)

    def test_topology_keeps_transmitters_receivers_and_policies_independent(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "topology.yaml")
            self._write(path)
            config = load_topology(path)
            self.assertEqual([ap["id"] for ap in config["access_points"]], ["ap-one"])
            self.assertEqual(config["receivers"][1]["node_id"], 7)
            self.assertEqual(config["sensing_links"][1]["receiver"], "esp-a")
            self.assertNotIn("transmitter_bssid", config["sensing_links"][1])
            self.assertNotIn("access_point_id", config["sensing_links"][1])
            self.assertEqual(len(topology_capture_allowlist(config)["AP one"]["bssids"]), 2)

    def test_topology_accepts_multiple_distinct_local_rssi_receivers(self):
        two_receivers = self.TOPOLOGY.replace(
                "  - id: esp-a\n",
                "  - id: laptop-b\n"
                "    name: Linux laptop B\n"
                "    type: linux_wifi\n"
                "    location: Hall\n"
                "    interface: wlan1\n"
                "  - id: esp-a\n", 1).replace(
                    "  - id: esp-csi\n",
                    "  - id: laptop-b-rssi\n"
                    "    receiver: laptop-b\n"
                    "    measurement: rssi\n"
                    "    enabled: true\n"
                    "  - id: esp-csi\n", 1)
        config = load_topology_from_text(two_receivers)
        self.assertEqual(
            [receiver["id"] for receiver in config["receivers"]
             if receiver["type"] == "linux_wifi"],
            ["laptop", "laptop-b"])
        duplicate_interface = two_receivers.replace(
            "interface: wlan1", "interface: wlan0")
        with self.assertRaisesRegex(ValueError, "unique interface"):
            load_topology_from_text(duplicate_interface)

    def test_engine_keeps_local_rssi_receiver_measurements_independent(self):
        class FakeBackend:
            name = "fake-rssi"
            description = "fake local RSSI receiver"
            quantity = "rssi"

            def set_access_point_inventory(self, _inventory):
                pass

            def read(self):
                return None

            def close(self):
                pass

        two_receivers = self.TOPOLOGY.replace(
                "  - id: esp-a\n",
                "  - id: laptop-b\n"
                "    name: Linux laptop B\n"
                "    type: linux_wifi\n"
                "    location: Hall\n"
                "    interface: wlan1\n"
                "  - id: esp-a\n", 1).replace(
                    "  - id: esp-csi\n",
                    "  - id: laptop-b-rssi\n"
                    "    receiver: laptop-b\n"
                    "    measurement: rssi\n"
                    "    enabled: true\n"
                    "  - id: esp-csi\n", 1)
        config = load_topology_from_text(two_receivers)
        primary, secondary = FakeBackend(), FakeBackend()
        engine = SensingEngine(
            primary, topology_config=config,
            rssi_backends={"laptop": primary, "laptop-b": secondary})
        rows = engine._persist_rssi_signals(
            Sample(ts=time.time(), links={self.BSSID_A: -60.0}),
            "laptop-b")
        self.assertEqual(rows[0]["receiver_id"], "laptop-b")
        self.assertEqual(rows[0]["link_id"],
                         f"laptop-b|{self.BSSID_A}|rssi")
        self.assertIn(
            ("laptop-b", self.BSSID_A, "rssi"),
            engine._authorized_measurement_routes())

    def test_topology_rejects_unknown_receiver_duplicate_node_and_wrong_capability(self):
        wrong_receiver = self.TOPOLOGY.replace("receiver: esp-a", "receiver: absent")
        wrong_capability = self.TOPOLOGY.replace("measurement: csi", "measurement: rssi")
        unknown_field = self.TOPOLOGY.replace(
            "    measurement: csi\n",
            '    measurement: csi\n    transmitter_bssid: "02:00:00:00:00:01"\n')
        duplicate_node = self.TOPOLOGY.replace(
            "sensing_links:",
            "  - id: esp-b\n"
            "    name: ESP receiver B\n"
            "    type: esp32_csi\n"
            "    location: Hall\n"
            "    node_id: 7\n"
            "    allowed_sources:\n"
            '      - "192.0.2.11/32"\n'
            "sensing_links:", 1)
        for body in (wrong_receiver, wrong_capability, unknown_field, duplicate_node):
            with self.subTest(body=body), tempfile.TemporaryDirectory() as td:
                path = os.path.join(td, "invalid.yaml")
                self._write(path, body)
                with self.assertRaises(ValueError):
                    load_topology(path)

    def test_save_topology_round_trips_and_preserves_file_mode(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "topology.yaml")
            self._write(path)
            os.chmod(path, 0o640)
            config = load_topology(path)
            config["sensing_links"][1]["enabled"] = False
            save_topology(path, config)
            saved = load_topology(path)
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o640)
            self.assertFalse(saved["sensing_links"][1]["enabled"])
            self.assertNotIn("transmitter_bssid", saved["sensing_links"][1])

    def test_rssi_routing_uses_authorized_inventory_and_receiver_policy(self):
        config = load_topology_from_text(self.TOPOLOGY)
        backend = LinuxBackend(access_points=topology_capture_allowlist(config))
        engine = SensingEngine(backend, topology_config=config)
        sample = Sample(
            ts=time.time(),
            links={self.BSSID_A: -55.0, "02:00:00:00:00:09": -40.0},
            ssids={self.BSSID_A: "AP one"})
        routed = engine._route_rssi_sample(sample)
        self.assertEqual(set(routed.links), {self.BSSID_A})
        self.assertEqual(engine.get_snapshot()["sensing_mode"], "hybrid")
        self.assertEqual(engine._authorized_measurement_routes(), {
            ("laptop", self.BSSID_A, "rssi"),
            ("laptop", self.BSSID_B, "rssi"),
            ("esp-a", self.BSSID_A, "csi"),
            ("esp-a", self.BSSID_B, "csi"),
        })

    def test_rssi_measurements_expose_current_calibration_and_band_status(self):
        config = load_topology_from_text(self.TOPOLOGY)
        engine = SensingEngine(
            LinuxBackend(access_points=topology_capture_allowlist(config)),
            calibrate_seconds=30, topology_config=config)
        engine._process(Sample(
            ts=time.time(), links={self.BSSID_A: -55.0},
            physical_aps={self.BSSID_A: "AP one"},
            bands={self.BSSID_A: "2.4 GHz"}), calibrating=True,
            per_radio_calibration=True)
        measurement = engine.get_snapshot()["sensing_measurements"][0]
        self.assertEqual(measurement["bssid"], self.BSSID_A)
        self.assertEqual(measurement["band"], "2.4 GHz")
        self.assertTrue(measurement["connected"])
        self.assertTrue(measurement["fresh"])
        self.assertFalse(measurement["calibrated"])

    def test_rssi_cached_repeats_do_not_update_ema_or_history(self):
        config = load_topology_from_text(self.TOPOLOGY)
        backend = LinuxBackend(
            access_points=topology_capture_allowlist(config))
        with tempfile.TemporaryDirectory() as td:
            store = Store(os.path.join(td, "freshness.db"))
            try:
                engine = SensingEngine(
                    backend, store=store, calibrate_seconds=30,
                    topology_config=config)

                def sample(source_ts):
                    return Sample(
                        ts=time.time(),
                        links={self.BSSID_A: -57.0},
                        physical_aps={self.BSSID_A: "AP one"},
                        bands={self.BSSID_A: "2.4 GHz"},
                        unit="pseudo-dBm (NetworkManager SIGNAL %)",
                        link_timestamps={self.BSSID_A: source_ts},
                        link_ages={self.BSSID_A: max(
                            0.0, time.time() - source_ts)},
                        source_age_required=True)

                source_ts = time.time() - 0.1
                with mock.patch.object(
                        engine.room, "update",
                        wraps=engine.room.update) as state_update:
                    engine._process(sample(source_ts), calibrating=False,
                                    per_radio_calibration=True)
                processor = engine.procs[self.BSSID_A]
                first_baseline = processor.stats.baseline
                self.assertEqual(processor.stats.samples, 1)

                repeated = sample(source_ts)
                with mock.patch.object(
                        engine.room, "update",
                        wraps=engine.room.update) as state_update:
                    engine._process(repeated, calibrating=False,
                                    per_radio_calibration=True)
                    self.assertEqual(state_update.call_count, 0)
                self.assertEqual(processor.stats.samples, 1)
                self.assertEqual(processor.stats.baseline, first_baseline)
                self.assertEqual(
                    engine.get_snapshot()["sensing_measurements"][0]["freshness"],
                    "cached")

                fresh_ts = time.time() - 0.01
                fresh = sample(fresh_ts)  # same RSSI, newer source timestamp
                with mock.patch.object(
                        engine.room, "update",
                        wraps=engine.room.update) as state_update:
                    engine._process(fresh, calibrating=False,
                                    per_radio_calibration=True)
                    self.assertEqual(state_update.call_count, 1)
                self.assertEqual(processor.stats.samples, 2)
                self.assertEqual(processor.stats.baseline, first_baseline)
                with store._lock:
                    rows = store._conn.execute(
                        "SELECT ts,unit FROM signal_link_samples "
                        "WHERE signal_type='rssi' ORDER BY ts").fetchall()
                self.assertEqual(len(rows), 2)
                self.assertEqual(
                    rows[-1][1], "pseudo-dBm (NetworkManager SIGNAL %)")
                self.assertGreater(rows[-1][0], rows[0][0])
            finally:
                store.close()

    def test_synchronized_fresh_batch_updates_each_path_once(self):
        config = load_topology_from_text(self.TOPOLOGY)
        engine = SensingEngine(
            LinuxBackend(access_points=topology_capture_allowlist(config)),
            calibrate_seconds=30, topology_config=config)

        def sample(source_ts):
            return Sample(
                ts=time.time(),
                links={self.BSSID_A: -57.0, self.BSSID_B: -61.0},
                physical_aps={
                    self.BSSID_A: "AP one", self.BSSID_B: "AP one"},
                bands={
                    self.BSSID_A: "2.4 GHz", self.BSSID_B: "5 GHz"},
                link_timestamps={
                    self.BSSID_A: source_ts, self.BSSID_B: source_ts},
                source_age_required=True)

        initial_ts = time.time() - 0.1
        engine._process(sample(initial_ts), calibrating=True,
                        per_radio_calibration=True)
        engine._process(sample(initial_ts), calibrating=True,
                        per_radio_calibration=True)
        self.assertEqual(
            [engine.procs[bssid].stats.samples
             for bssid in (self.BSSID_A, self.BSSID_B)], [1, 1])

        next_ts = time.time() - 0.01
        engine._process(sample(next_ts), calibrating=True,
                        per_radio_calibration=True)
        self.assertEqual(
            [engine.procs[bssid].stats.samples
             for bssid in (self.BSSID_A, self.BSSID_B)], [2, 2])

    def test_one_path_can_go_stale_and_recover_independently(self):
        config = load_topology_from_text(self.TOPOLOGY)
        engine = SensingEngine(
            LinuxBackend(access_points=topology_capture_allowlist(config)),
            calibrate_seconds=30, topology_config=config)

        def sample(ts_a, ts_b):
            return Sample(
                ts=time.time(),
                links={self.BSSID_A: -57.0, self.BSSID_B: -61.0},
                physical_aps={
                    self.BSSID_A: "AP one", self.BSSID_B: "AP one"},
                bands={
                    self.BSSID_A: "2.4 GHz", self.BSSID_B: "5 GHz"},
                link_timestamps={
                    self.BSSID_A: ts_a, self.BSSID_B: ts_b},
                source_age_required=True)

        first_a = time.time() - 0.1
        first_b = first_a
        engine._process(sample(first_a, first_b), calibrating=True,
                        per_radio_calibration=True)
        engine._rssi_calibrated.add(self.BSSID_A)
        baseline = engine.procs[self.BSSID_A].stats.baseline
        engine.procs[self.BSSID_A].stats.last_observed_at = time.time() - 36.0
        second_b = time.time() - 0.01
        engine._process(sample(first_a, second_b), calibrating=True,
                        per_radio_calibration=True)
        self.assertEqual(engine.procs[self.BSSID_A].stats.samples, 1)
        self.assertIn(self.BSSID_A, engine._rssi_calibrated)
        self.assertEqual(engine.procs[self.BSSID_B].stats.samples, 2)
        self.assertEqual(engine.get_snapshot()["n_links"], 1)

        recovered_a = time.time() - 0.005
        engine._process(sample(recovered_a, second_b), calibrating=True,
                        per_radio_calibration=True)
        self.assertEqual(engine.procs[self.BSSID_A].stats.samples, 2)
        self.assertIn(self.BSSID_A, engine._rssi_calibrated)
        self.assertEqual(engine.procs[self.BSSID_A].stats.baseline, baseline)
        self.assertEqual(engine.procs[self.BSSID_B].stats.samples, 2)
        self.assertEqual(engine.get_snapshot()["n_links"], 2)

    def test_source_age_required_without_metadata_is_unavailable(self):
        config = load_topology_from_text(self.TOPOLOGY)
        engine = SensingEngine(
            LinuxBackend(access_points=topology_capture_allowlist(config)),
            calibrate_seconds=30, topology_config=config)
        engine._process(Sample(
            ts=time.time() + 0.01, links={self.BSSID_A: -57.0},
            source_age_required=True), calibrating=True,
            per_radio_calibration=True)
        self.assertNotIn(self.BSSID_A, engine.procs)
        measurement = engine.get_snapshot()["sensing_measurements"][0]
        self.assertFalse(measurement["fresh"])
        self.assertFalse(measurement["connected"])
        self.assertEqual(measurement["freshness"], "unavailable")

    def test_topology_reload_keeps_existing_history_and_reports_invalid_edit(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "topology.yaml")
            db = os.path.join(td, "history.db")
            self._write(path)
            config = load_topology(path)
            backend = LinuxBackend(access_points=topology_capture_allowlist(config))
            store = Store(db)
            try:
                engine = SensingEngine(
                    backend, store=store, topology_config_path=path)
                engine._process(Sample(
                    ts=time.time(), links={self.BSSID_A: -55.0},
                    physical_aps={self.BSSID_A: "AP one"},
                    ap_locations={self.BSSID_A: "Study"},
                    bands={self.BSSID_A: "5 GHz"}), calibrating=True)
                processor = engine.procs[self.BSSID_A]
                processor.noise_floor = 1.75
                count_before = store.signal_bounds()
                self._write(path, self.TOPOLOGY.replace("location: Study", "location: Office"))
                self.assertTrue(engine.reload_topology_config())
                self.assertIs(engine.procs[self.BSSID_A], processor)
                self.assertEqual(processor.stats.location, "Office")
                self.assertEqual(processor.noise_floor, 1.75)
                self._write(path, "access_points:\n")
                self.assertFalse(engine.reload_topology_config())
                self.assertTrue(engine.get_snapshot()["topology_config_error"])
                self.assertEqual(store.signal_bounds(), count_before)
            finally:
                store.close()

    def test_cli_loads_new_topology_inventory(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "topology.yaml")
            linux_topology = self.TOPOLOGY.replace(
                "  - id: esp-a\n"
                "    name: ESP receiver A\n"
                "    type: esp32_csi\n"
                "    location: Hall\n"
                "    node_id: 7\n"
                "    allowed_sources:\n"
                '      - "192.0.2.10/32"\n'
                '    bind_address: "0.0.0.0"\n'
                "    port: 5005\n"
                "    calibration_seconds: 0\n", "")
            linux_topology = linux_topology.replace(
                "  - id: esp-csi\n"
                "    receiver: esp-a\n"
                "    measurement: csi\n"
                "    enabled: true\n", "")
            self._write(path, linux_topology)
            with mock.patch("ravenscope.cli.select_backend",
                            side_effect=RuntimeError("stop")) as select:
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    self.assertEqual(cli_main(["--config", path]), 2)
            self.assertEqual(select.call_args.kwargs["access_points"], {
                "AP one": {
                    "id": "ap-one", "location": "Study",
                    "bssids": (self.BSSID_A, self.BSSID_B),
                },
            })

    def test_adr018_parser_and_versioned_envelope_preserve_inner_frame(self):
        raw = self._frame()
        parsed = CsiUdpBackend.parse_frame(raw)
        self.assertEqual(parsed.node_id, 7)
        self.assertEqual(parsed.transmitter_mac, None)
        envelope = CsiUdpBackend.envelope_frame(raw, self.BSSID_A)
        wrapped = CsiUdpBackend.parse_frame(envelope)
        self.assertEqual(wrapped.node_id, 7)
        self.assertEqual(wrapped.transmitter_mac, self.BSSID_A)
        self.assertEqual(wrapped.amplitudes, parsed.amplitudes)
        with self.assertRaisesRegex(ValueError, "payload size"):
            CsiUdpBackend.parse_frame(envelope[:-1])
        with self.assertRaisesRegex(ValueError, "unicast"):
            CsiUdpBackend.envelope_frame(raw, "01:00:00:00:00:01")

    def test_csi_targeted_recalibration_preserves_other_transmitter_pairs(self):
        backend = CsiUdpBackend.__new__(CsiUdpBackend)
        backend._nodes = {
            (7, self.BSSID_A): object(),
            (7, self.BSSID_B): object(),
            (8, self.BSSID_A): object(),
        }
        backend._fresh_measurement_keys = set(backend._nodes)

        backend.reset_measurement(7, self.BSSID_A.lower())

        self.assertEqual(set(backend._nodes), {
            (7, self.BSSID_B), (8, self.BSSID_A)})
        self.assertEqual(backend._fresh_measurement_keys, set(backend._nodes))

    def test_csi_receiver_rejects_unidentified_unknown_and_untrusted_routes(self):
        class FakeSocket:
            def __init__(self): self.pending = []
            def setsockopt(self, *_args): pass
            def bind(self, *_args): pass
            def setblocking(self, _value): pass
            def recvfrom(self, _size):
                if not self.pending: raise BlockingIOError()
                return self.pending.pop(0)
            def close(self): pass

        fake_socket = FakeSocket()
        with mock.patch("ravenscope.capture.csi.socket.socket", return_value=fake_socket):
            backend = CsiUdpBackend(
                node_configurations={7: {
                    "allowed_sources": ["192.0.2.10/32"],
                    "calibration_seconds": 0,
                }}, port=5005)
            backend.set_node_configurations({7: {
                "allowed_sources": ["192.0.2.10/32"],
                "calibration_seconds": 0,
            }}, [self.BSSID_A])
        frame = self._frame()
        fake_socket.pending.extend([
            (frame, ("192.0.2.10", 5005)),  # raw ADR-018 has no transmitter identity
            (CsiUdpBackend.envelope_frame(frame, self.BSSID_A), ("192.0.2.11", 5005)),
            (CsiUdpBackend.envelope_frame(self._frame(node_id=8), self.BSSID_A),
             ("192.0.2.10", 5005)),
            (CsiUdpBackend.envelope_frame(frame, self.BSSID_B), ("192.0.2.10", 5005)),
        ])
        for sequence in range(1, 7):
            fake_socket.pending.append((
                CsiUdpBackend.envelope_frame(self._frame(sequence=sequence), self.BSSID_A),
                ("192.0.2.10", 5005)))
        observation = backend.read()
        self.assertEqual(observation.accepted_frames, 6)
        self.assertTrue(observation.connected)
        self.assertTrue(observation.calibrated)
        self.assertEqual(observation.measurements[0]["transmitter_mac"], self.BSSID_A)
        self.assertEqual(observation.measurements[0]["node_id"], 7)
        last_sequences = dict(backend._last_sequences)
        backend.reset_calibration()
        self.assertEqual(backend._nodes, {})
        self.assertEqual(backend._last_sequences, last_sequences)
        self.assertFalse(backend.read().connected)
        backend.close()

    def test_csi_storage_uses_receiver_id_and_per_frame_transmitter_bssid(self):
        csi_topology = self.TOPOLOGY.replace(
            "  - id: laptop\n"
            "    name: Linux laptop\n"
            "    type: linux_wifi\n"
            "    location: Study\n"
            "    interface: wlan0\n", "")
        csi_topology = csi_topology.replace(
            "  - id: laptop-rssi\n"
            "    receiver: laptop\n"
            "    measurement: rssi\n"
            "    enabled: true\n", "")
        config = load_topology_from_text(csi_topology)
        with tempfile.TemporaryDirectory() as td:
            store = Store(os.path.join(td, "csi.db"))
            engine = SensingEngine(
                NoRssiBackend(), store=store, topology_config=config)
            sample_time = time.monotonic()
            observation = CsiObservation(
                configured=True, connected=True, fresh=True, calibrated=True,
                calibration_state="ready", signal_quality=0.8,
                motion_score=0.6, sample_age=0.01, node_count=1,
                subcarriers=32, accepted_frames=1,
                measurements=[{
                    "node_id": 7, "transmitter_mac": self.BSSID_B,
                    "connected": True, "fresh": True, "calibrated": True,
                    "motion_score": 0.6, "signal_quality": 0.8,
                    "sample_age": 0.01, "sample_time": sample_time,
                    "subcarriers": 32, "calibration_remaining": 0.0,
                }, {
                    "node_id": 7, "transmitter_mac": "02:00:00:00:00:09",
                    "connected": True, "fresh": True, "calibrated": True,
                    "motion_score": 0.7, "signal_quality": 0.8,
                    "sample_age": 0.01, "sample_time": sample_time,
                }])
            rows = engine._persist_csi_signals(observation, time.time())
            self.assertEqual(len(rows), 1)
            with store._lock:
                stored = store._conn.execute(
                    "SELECT receiver_id,bssid,signal_type FROM signal_link_samples").fetchone()
            self.assertEqual(stored, ("esp-a", self.BSSID_B, "csi"))
            store.close()

    def test_recalibrate_resets_active_rssi_and_csi_baselines(self):
        class FakeCsi:
            def __init__(self):
                self.reset_count = 0

            def reset_calibration(self):
                self.reset_count += 1

        config = load_topology_from_text(self.TOPOLOGY)
        csi = FakeCsi()
        engine = SensingEngine(
            LinuxBackend(access_points=topology_capture_allowlist(config)),
            calibrate_seconds=12, topology_config=config, csi_backend=csi)
        engine._process(Sample(
            ts=time.time(), links={self.BSSID_A: -57.0},
            physical_aps={self.BSSID_A: "AP one"},
            bands={self.BSSID_A: "2.4 GHz"}), calibrating=True)
        engine._rssi_calibration_started[self.BSSID_A] = time.monotonic() - 12
        engine._rssi_calibrated.add(self.BSSID_A)
        engine._last_rssi_measurements = [{"bssid": self.BSSID_A}]
        engine._last_csi_measurements = [{"bssid": self.BSSID_B}]

        snapshot = engine.recalibrate()
        self.assertEqual(csi.reset_count, 1)
        self.assertEqual(engine.procs, {})
        self.assertEqual(engine._rssi_calibration_started, {})
        self.assertEqual(engine._rssi_calibrated, set())
        self.assertEqual(snapshot["sensing_mode"], "hybrid")
        self.assertTrue(snapshot["calibrating"])
        self.assertEqual(snapshot["state"], "CALIBRATING")
        self.assertEqual(snapshot["calib_remaining"], 12)
        self.assertEqual(snapshot["sensing_measurements"], [])

    def test_targeted_recalibration_only_resets_one_authorized_bssid(self):
        class FakeCsi:
            def __init__(self):
                self.reset_routes = []

            def reset_measurement(self, node_id, bssid):
                self.reset_routes.append((node_id, bssid))

        config = load_topology_from_text(self.TOPOLOGY)
        csi = FakeCsi()
        engine = SensingEngine(
            LinuxBackend(access_points=topology_capture_allowlist(config)),
            calibrate_seconds=0, topology_config=config, csi_backend=csi)
        engine._process(Sample(
            ts=time.time(),
            links={self.BSSID_A: -57.0, self.BSSID_B: -61.0},
            physical_aps={
                self.BSSID_A: "AP one", self.BSSID_B: "AP one"},
            bands={self.BSSID_A: "2.4 GHz", self.BSSID_B: "5 GHz"}),
            calibrating=False, per_radio_calibration=True)
        self.assertEqual(engine._rssi_calibrated, {
            self.BSSID_A, self.BSSID_B})

        snapshot = engine.recalibrate(self.BSSID_A.lower())

        self.assertNotIn(self.BSSID_A, engine.procs)
        self.assertNotIn(self.BSSID_A, engine._rssi_calibrated)
        self.assertIn(self.BSSID_B, engine.procs)
        self.assertIn(self.BSSID_B, engine._rssi_calibrated)
        self.assertEqual(engine._snapshot_bssids, [self.BSSID_B])
        self.assertEqual(
            [row["bssid"] for row in snapshot["sensing_measurements"]],
            [self.BSSID_B])
        self.assertEqual(csi.reset_routes, [(7, self.BSSID_A)])
        with self.assertRaisesRegex(ValueError, "not configured"):
            engine.recalibrate("02:00:00:00:00:FF")

    def test_rssi_disconnect_hides_stale_links_but_retains_calibration(self):
        config = load_topology_from_text(self.TOPOLOGY)
        engine = SensingEngine(
            LinuxBackend(access_points=topology_capture_allowlist(config)),
            calibrate_seconds=30, topology_config=config)
        engine._process(Sample(
            ts=time.time(), links={self.BSSID_A: -57.0},
            physical_aps={self.BSSID_A: "AP one"},
            bands={self.BSSID_A: "2.4 GHz"}), calibrating=False,
            per_radio_calibration=True)
        engine._rssi_calibration_started[self.BSSID_A] = time.monotonic() - 31
        engine._process(Sample(
            ts=time.time() + 0.02, links={self.BSSID_A: -57.0},
            physical_aps={self.BSSID_A: "AP one"},
            bands={self.BSSID_A: "2.4 GHz"}), calibrating=False,
            per_radio_calibration=True)
        self.assertIn(self.BSSID_A, engine._rssi_calibrated)
        baseline = engine.procs[self.BSSID_A].stats.baseline

        engine._clear_private_capture(preserve_calibration=True)
        self.assertEqual(engine.get_snapshot()["links"], [])
        self.assertEqual(engine.procs, {})
        self.assertIn(self.BSSID_A, engine._rssi_calibrated)

        engine._process(Sample(
            ts=time.time() + 0.03, links={self.BSSID_A: -56.0},
            physical_aps={self.BSSID_A: "AP one"},
            bands={self.BSSID_A: "2.4 GHz"}), calibrating=False,
            per_radio_calibration=True)
        self.assertIn(self.BSSID_A, engine._rssi_calibrated)
        self.assertNotIn(self.BSSID_A, engine._rssi_calibration_started)
        self.assertAlmostEqual(
            engine.procs[self.BSSID_A].stats.baseline, baseline, delta=0.1)

        engine._clear_private_capture(preserve_calibration=True)
        engine._process(Sample(
            ts=time.time() + 0.04, links={self.BSSID_A: -56.5},
            physical_aps={self.BSSID_A: "AP one"},
            bands={self.BSSID_A: "2.4 GHz"}), calibrating=False,
            per_radio_calibration=True)
        self.assertIn(self.BSSID_A, engine._rssi_calibrated)
        self.assertNotIn(self.BSSID_A, engine._rssi_calibration_started)

    def test_new_rssi_link_calibrates_without_blocking_ready_links(self):
        rssi_topology = self.TOPOLOGY.replace(
            "  - id: esp-a\n"
            "    name: ESP receiver A\n"
            "    type: esp32_csi\n"
            "    location: Hall\n"
            "    node_id: 7\n"
            "    allowed_sources:\n"
            '      - "192.0.2.10/32"\n'
            '    bind_address: "0.0.0.0"\n'
            "    port: 5005\n"
            "    calibration_seconds: 0\n", "")
        rssi_topology = rssi_topology.replace(
            "  - id: esp-csi\n"
            "    receiver: esp-a\n"
            "    measurement: csi\n"
            "    enabled: true\n", "")
        config = load_topology_from_text(rssi_topology)
        engine = SensingEngine(
            LinuxBackend(access_points=topology_capture_allowlist(config)),
            calibrate_seconds=0, topology_config=config)
        engine._process(Sample(
            ts=time.time(), links={self.BSSID_A: -57.0},
            physical_aps={self.BSSID_A: "AP one"},
            bands={self.BSSID_A: "2.4 GHz"}), calibrating=False,
            per_radio_calibration=True)
        self.assertIn(self.BSSID_A, engine._rssi_calibrated)

        engine.calibrate_seconds = 30
        sample = Sample(
            ts=time.time(),
            links={self.BSSID_A: -56.0, self.BSSID_B: -61.0},
            physical_aps={self.BSSID_A: "AP one", self.BSSID_B: "AP one"},
            bands={self.BSSID_A: "2.4 GHz", self.BSSID_B: "5 GHz"})
        engine._process(
            sample, calibrating=True, publish=False,
            per_radio_calibration=True)
        usable_bssids = engine._calibrated_rssi_bssids(sample)
        self.assertEqual(usable_bssids, {self.BSSID_A})
        health = {
            "rssi": {
                "connected": True, "calibrated": True,
                "calibration_state": "ready", "calibration_remaining": 30,
                "calibrated_links": 1, "calibrating_links": 1,
            },
            "csi": engine._empty_sensor_health(),
        }
        engine._process(
            sample, calibrating=False, push_sample=False,
            sensor_health=health, sensing_mode="rssi",
            mode_status="ready", included_bssids=usable_bssids)
        snapshot = engine.get_snapshot()
        self.assertFalse(snapshot["calibrating"])
        self.assertEqual(snapshot["mode_status"], "ready")
        self.assertEqual(snapshot["n_links"], 1)
        self.assertEqual(len(snapshot["links"]), 1)


def load_topology_from_text(body):
    with tempfile.TemporaryDirectory() as td:
        path = os.path.join(td, "topology.yaml")
        with open(path, "w", encoding="utf-8") as stream:
            stream.write(body)
        return load_topology(path)


class NotificationTests(unittest.TestCase):
    def test_ntfy_accepts_only_local_network_topics(self):
        self.assertEqual(
            validate_local_ntfy_url("http://192.168.1.5:8080/ravenscope"),
            "http://192.168.1.5:8080/ravenscope")
        self.assertEqual(
            validate_local_ntfy_url("http://localhost:8080/ravenscope"),
            "http://localhost:8080/ravenscope")
        for url in (
                "https://ntfy.sh/ravenscope",
                "http://8.8.8.8/ravenscope",
                "http://192.168.1.5/"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                validate_local_ntfy_url(url)

    def test_notification_uses_named_ap_location_but_no_raw_measurements(self):
        bssid = "AA:BB:CC:DD:EE:01"
        event = {
            "_event": "transition",
            "detail": "STILL->MOTION",
            "most_relevant_ap": {
                "name": "Living room AP",
                "location": "Ceiling",
                "bssid": bssid,
                "rssi": -47.0,
                "energy": 0.8,
            },
        }
        state, title, message = format_motion_notification(event)
        self.assertEqual(state, "MOTION")
        self.assertIn("Ceiling", title)
        self.assertIn("Living room AP", title)
        self.assertIn("Living room AP", message)
        self.assertIn("AP installation location: Ceiling", message)
        self.assertIn("Movement location is not estimated", message)
        self.assertNotIn(bssid, message)
        self.assertNotIn("-47", message)
        self.assertIsNotNone(format_motion_notification({
            **event,
            "alarm_active": False,
        }))
        self.assertIsNone(format_motion_notification({
            "_event": "transition",
            "detail": "MOTION->STILL",
            "most_relevant_ap": event["most_relevant_ap"],
        }))
        self.assertIsNone(format_motion_notification({
            "_event": "transition",
            "detail": "EMPTY->MOTION",
            "most_relevant_ap": {"name": "AP without location"},
        }))


class ArmControlTests(unittest.TestCase):
    def test_arming_delay_alarm_clear_and_live_broadcast(self):
        backend = select_backend("simulate")
        engine = SensingEngine(
            backend,
            exit_delay_seconds=60,
            control_enabled=True,
        )
        engine._process(backend.read(), calibrating=True)
        self.assertTrue(engine.get_snapshot()["control_enabled"])
        self.assertEqual(engine.get_snapshot()["exit_delay_seconds"], 60)
        # Raw sensing state remains available while disarmed.
        with engine._lock:
            engine.snapshot.state = MOTION
        disarmed = engine.get_monitoring()
        self.assertFalse(disarmed["detection"]["motion"])
        self.assertFalse(disarmed["alarm_active"])
        self.assertIn("alarm disarmed", disarmed["detection"]["summary"])

        updates = []
        engine.add_listener(updates.append)
        armed = engine.set_armed(True)
        self.assertTrue(armed["armed"])
        self.assertGreater(armed["arming_remaining"], 0)
        self.assertFalse(armed["alarm_active"])
        self.assertTrue(updates[-1]["armed"])
        during_exit_delay = engine.get_monitoring()
        self.assertTrue(during_exit_delay["detection"]["motion"])
        self.assertFalse(during_exit_delay["alarm_active"])

        engine.armed_at = time.time() - 61
        engine._refresh_alarm_snapshot(time.time())
        active = engine.get_monitoring()
        self.assertTrue(active["detection"]["motion"])
        self.assertTrue(active["alarm_active"])
        self.assertTrue(active["detection"]["alarm_active"])

        disarmed = engine.set_armed(False)
        self.assertFalse(disarmed["armed"])
        self.assertFalse(disarmed["alarm_active"])
        self.assertEqual(disarmed["state"], MOTION)
        self.assertFalse(engine.get_monitoring()["detection"]["motion"])
        self.assertFalse(engine.get_monitoring()["alarm_active"])
        self.assertFalse(updates[-1]["armed"])

    def test_persisted_arm_state_restores_on_restart(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "arm-state.json")
            arm_store = ArmStateStore(path)
            first = SensingEngine(
                select_backend("simulate"), arm_state_store=arm_store,
                exit_delay_seconds=60, control_enabled=True)
            first.set_armed(True)
            second = SensingEngine(
                select_backend("simulate"), arm_state_store=arm_store,
                exit_delay_seconds=60, control_enabled=True)
            restored = second.get_snapshot()
            self.assertTrue(restored["armed"])
            self.assertGreater(restored["arming_remaining"], 0)
            self.assertFalse(restored["alarm_active"])
            if os.name == "posix":
                self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)

    def test_control_is_disabled_without_explicit_configuration(self):
        engine = SensingEngine(select_backend("simulate"))
        with self.assertRaises(PermissionError):
            engine.set_armed(True)
        self.assertFalse(engine.get_snapshot()["armed"])

    def test_exit_delay_must_be_finite_and_non_negative(self):
        for delay in (-1, float("nan"), float("inf")):
            with self.subTest(delay=delay), self.assertRaises(ValueError):
                SensingEngine(
                    select_backend("simulate"), exit_delay_seconds=delay)


class DspEngineAndStoreTests(unittest.TestCase):
    def test_hampel_rejects_isolated_spike(self):
        h = Hampel(window=7, k=3.0)
        for v in (-55.0, -55.2, -54.9, -55.1, -55.0):
            h.push(v)
        # Sudden -90 dBm rate-adaptation spike should be replaced by ~-55
        cleaned = h.push(-90.0)
        self.assertAlmostEqual(cleaned, -55.0, delta=0.5)

    def test_baseline_resists_washout_under_sustained_perturbation(self):
        lp = LinkProcessor("AA:BB:CC:00:00:01", "TestAP")
        for i in range(40):
            lp.push(-50.0 + (0.1 if i % 2 else -0.1), calibrating=True)
        lp.finalize_calibration()
        quiet_baseline = lp.stats.baseline

        # Person steps into link path (-56 dBm) for 30 samples (~12 seconds)
        for i in range(30):
            st = lp.push(-56.0 + (0.6 if i % 2 else -0.6), calibrating=False)
        # Baseline should stay close to -50 dBm instead of chasing -56 dBm
        self.assertGreater(lp.stats.baseline, quiet_baseline - 1.0)
        self.assertGreater(st.energy, 0.4)

    def test_stale_link_is_excluded_from_motion_fusion(self):
        now = time.time()
        stale = LinkProcessor("AA:BB:CC:DD:EE:01")
        fresh = LinkProcessor("AA:BB:CC:DD:EE:02")
        for _ in range(9):
            stale.push(-55.0, calibrating=False, observed_at=now - 10.0)
            fresh.push(-60.0, calibrating=False, observed_at=now)
        stale.stats.energy = 0.95
        fresh.stats.energy = 0.2
        fused, reliable = fuse_energy({
            stale.stats.bssid: stale.stats,
            fresh.stats.bssid: fresh.stats,
        }, now=now, stale_after=3.0)
        self.assertEqual(fused, 0.2)
        self.assertEqual(reliable, 1)

    def test_missing_rssi_evidence_reports_unknown_without_forcing_empty(self):
        engine = SensingEngine(select_backend("simulate"))
        engine.room.state = ACTIVE
        sensor_health = {
            "rssi": engine._empty_sensor_health(),
            "csi": engine._empty_sensor_health(),
        }

        with mock.patch.object(
                engine.room, "update", wraps=engine.room.update) as update:
            engine._set_unavailable_mode(
                "rssi", "unknown", sensor_health, time.time())

        self.assertEqual(engine.get_snapshot()["state"], "UNKNOWN")
        self.assertEqual(engine.room.state, ACTIVE)
        update.assert_not_called()

    def test_long_gap_resets_transient_dsp_but_retains_baseline(self):
        now = time.time()
        processor = LinkProcessor("AA:BB:CC:DD:EE:01")
        for index in range(9):
            processor.push(
                -60.0, calibrating=False,
                observed_at=now - 40.0 + index * 0.01)
        baseline = processor.stats.baseline
        self.assertGreater(len(processor.detrended), 1)
        processor.push(-60.0, calibrating=False, observed_at=now)
        self.assertEqual(processor.stats.baseline, baseline)
        self.assertEqual(len(processor.detrended), 1)

    def test_baseline_adaptation_is_elapsed_time_based_across_scan_gaps(self):
        def prepared_processor():
            processor = LinkProcessor("AA:BB:CC:DD:EE:01")
            processor._init = True
            processor.stats.baseline = -60.0
            processor.stats.last_observed_at = 0.0
            processor.stats.samples = 8
            processor._last_elapsed_at = 0.0
            processor.noise_floor = 0.3
            processor.hampel.buf.extend([-54.0] * processor.hampel.window)
            return processor

        # Both streams observe the same held RSSI for 360 seconds. A scan-cache
        # path may only produce one fresh sample every 36 seconds, while a live
        # path supplies the engine's nominal 0.4-second cadence.
        dense = prepared_processor()
        for index in range(1, 901):
            dense.push(-54.0, calibrating=False, observed_at=index * 0.4)

        sparse = prepared_processor()
        for index in range(1, 11):
            sparse.push(-54.0, calibrating=False, observed_at=index * 36.0)

        self.assertAlmostEqual(
            dense.stats.baseline, sparse.stats.baseline, delta=0.1)

        wall_clock_jump = prepared_processor()
        normal_clock = prepared_processor()
        for index in range(1, 11):
            normal_clock.push(
                -54.0, calibrating=False,
                observed_at=index * 0.4, elapsed_at=index * 0.4)
            wall_clock_jump.push(
                -54.0, calibrating=False,
                observed_at=index * 1000.0, elapsed_at=index * 0.4)
        self.assertAlmostEqual(
            normal_clock.stats.baseline,
            wall_clock_jump.stats.baseline,
            delta=1e-9)

    def test_calibration_suppresses_spurious_state_transitions(self):
        class _BurstBackend(CaptureBackend):
            name = "burst"
            description = "burst test"

            def __init__(self):
                self.i = 0

            def available(self):
                return True

            def read(self):
                self.i += 1
                # Noisy bursts during calibration, then quiet, then real motion
                val = -50.0 + (8.0 if self.i % 2 else -8.0)
                return Sample(
                    ts=time.time() + self.i * 0.001,
                    links={"AA:BB:CC:00:00:01": val},
                    ssids={"AA:BB:CC:00:00:01": "Test"},
                    primary="AA:BB:CC:00:00:01",
                )

        events = []
        eng = SensingEngine(_BurstBackend(), calibrate_seconds=30.0)
        eng.add_listener(lambda p: events.append(p) if "_event" in p else None)
        for _ in range(10):
            eng._process(eng.backend.read(), calibrating=True)
        self.assertEqual(eng.get_snapshot()["state"], EMPTY)
        self.assertEqual(
            [event["_event"] for event in events], ["calibration_start"])

    def test_strict_engine_drops_previous_bssid_dsp_history(self):
        class _StrictBackend(CaptureBackend):
            strict_own_network = True

            def available(self):
                return True

            def read(self):
                return None

        eng = SensingEngine(_StrictBackend(), calibrate_seconds=0.0)
        now = time.time()
        eng._process(Sample(
            ts=now,
            links={"AA:BB:CC:00:00:01": -55.0},
            ssids={"AA:BB:CC:00:00:01": "OwnA"},
            primary="AA:BB:CC:00:00:01",
        ), calibrating=False)
        eng._process(Sample(
            ts=now + 0.01,
            links={"AA:BB:CC:00:00:02": -57.0},
            ssids={"AA:BB:CC:00:00:02": "OwnB"},
            primary="AA:BB:CC:00:00:02",
        ), calibrating=False)
        self.assertEqual(eng.order, ["AA:BB:CC:00:00:02"])
        self.assertEqual(set(eng.procs), {"AA:BB:CC:00:00:02"})
        eng._clear_private_capture()
        self.assertEqual(eng.order, [])
        self.assertEqual(eng.get_snapshot()["links"], [])

    def test_physical_ap_metadata_is_present_in_engine_link_view(self):
        class _PhysicalApBackend(CaptureBackend):
            physical_ap_mode = True

            def available(self):
                return True

            def read(self):
                return None

        bssid = "AA:BB:CC:00:00:01"
        eng = SensingEngine(_PhysicalApBackend(), calibrate_seconds=30.0)
        now = time.time()
        eng._process(Sample(
            ts=now,
            links={bssid: -55.0},
            physical_aps={bssid: "Living room"},
            bands={bssid: "5 GHz"},
            frequencies_mhz={bssid: 5180},
            primary=bssid,
        ), calibrating=True)
        link = eng.get_snapshot()["links"][0]
        self.assertEqual(link["physical_ap"], "Living room")
        self.assertEqual(link["band"], "5 GHz")
        replacement = "AA:BB:CC:00:00:02"
        eng._process(Sample(
            ts=now + 0.01,
            links={replacement: -56.0},
            physical_aps={replacement: "Living room"},
            bands={replacement: "5 GHz"},
            frequencies_mhz={replacement: 5200},
            primary=replacement,
        ), calibrating=True)
        self.assertEqual(eng.order, [replacement])
        self.assertEqual(set(eng.procs), {replacement})

    def test_room_state_hysteresis_and_empty_hold(self):
        rs = RoomState(StateConfig(debounce=2, empty_hold=5.0))
        self.assertEqual(rs.update(0.35, now=10.0), (EMPTY, None))
        self.assertEqual(rs.update(0.35, now=10.4), (MOTION, "EMPTY->MOTION"))
        # Brief drop to 0 energy holds STILL until empty_hold elapses
        rs.update(0.0, now=11.0)
        self.assertEqual(rs.update(0.0, now=11.4), (STILL, "MOTION->STILL"))
        rs.update(0.0, now=16.5)
        self.assertEqual(rs.update(0.0, now=17.0), (EMPTY, "STILL->EMPTY"))

    def test_room_state_empty_hold_uses_monotonic_clock(self):
        clock = [100.0]
        with mock.patch(
                "ravenscope.state.time.monotonic",
                side_effect=lambda: clock[0]), mock.patch(
                    "ravenscope.state.time.time", return_value=1.0):
            room = RoomState(StateConfig(debounce=1, empty_hold=5.0))
            self.assertEqual(
                room.update(0.7), (ACTIVE, "EMPTY->ACTIVE"))
            clock[0] = 101.0
            self.assertEqual(
                room.update(0.0), (STILL, "ACTIVE->STILL"))
            # A large wall-clock change cannot elapse the empty hold.
            clock[0] = 103.0
            self.assertEqual(room.update(0.0), (STILL, None))
            clock[0] = 106.0
            self.assertEqual(
                room.update(0.0), (EMPTY, "STILL->EMPTY"))

    def test_store_retention_pruning(self):
        with tempfile.TemporaryDirectory() as td:
            db = os.path.join(td, "test.db")
            st = Store(db, retention_days=7.0)
            now = 1_800_000_000.0
            old = now - 10 * 86400
            st.log_sample(old, 0.5, MOTION, 2, 1.0)
            st.log_event(old, "transition", "EMPTY->MOTION")
            bssid = "02:00:00:00:00:01"
            receiver_id = "receiver-1"
            route = (receiver_id, bssid, "rssi")
            st.log_signal_measurements([{
                "ts": old, "bssid": bssid, "signal_type": "rssi",
                "value": -60.0, "baseline": -62.0, "quality": 0.8,
                "metric": "rssi", "unit": "dBm", "link_id": "receiver-1|bssid|rssi",
                "access_point_id": "ap-1", "receiver_id": receiver_id,
                "receiver_name": "Receiver", "receiver_location": "Room",
            }], [route])
            st.log_sample(now, 0.2, STILL, 2, 0.5)
            st.log_event(now, "transition", "MOTION->STILL")
            st.log_signal_measurements([{
                "ts": now, "bssid": bssid, "signal_type": "rssi",
                "value": -61.0, "baseline": -62.0, "quality": 0.78,
                "metric": "rssi", "unit": "dBm", "link_id": "receiver-1|bssid|rssi",
                "access_point_id": "ap-1", "receiver_id": receiver_id,
                "receiver_name": "Receiver", "receiver_location": "Room",
            }], [route])
            st.prune(now=now)

            with st._lock:
                n_samples = st._conn.execute("SELECT COUNT(*) FROM samples").fetchone()[0]
                n_events = st._conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
                n_signals = st._conn.execute(
                    "SELECT COUNT(*) FROM signal_link_samples").fetchone()[0]
            st.close()
            self.assertEqual(n_samples, 1)
            self.assertEqual(n_events, 1)
            self.assertEqual(n_signals, 1)

    def test_store_removes_unattributed_signal_history_but_keeps_other_data(self):
        with tempfile.TemporaryDirectory() as td:
            db = os.path.join(td, "upgrade.db")
            now = time.time()
            store = Store(db)
            bssid = "02:00:00:00:00:01"
            store.log_sample(now, 0.3, STILL, 1, 0.2)
            store.log_event(now, "transition", "EMPTY->STILL")
            store.log_signal_measurements([{
                "ts": now, "link_id": f"receiver-1|{bssid}|rssi",
                "access_point_id": "ap-1", "bssid": bssid,
                "receiver_id": "receiver-1", "receiver_name": "Receiver",
                "receiver_location": "Room", "signal_type": "rssi",
                "value": -55.0, "baseline": -57.0, "quality": 0.9,
                "metric": "rssi", "unit": "dBm",
            }], [("receiver-1", bssid, "rssi")])
            store.close()

            # Simulate a pre-topology database containing un-attributed rows.
            conn = sqlite3.connect(db)
            conn.execute(
                "CREATE TABLE signal_samples ("
                "ts REAL NOT NULL,bssid TEXT NOT NULL,signal_type TEXT NOT NULL,"
                "value REAL NOT NULL,baseline REAL,quality REAL,metric TEXT NOT NULL,"
                "unit TEXT NOT NULL,ap_name TEXT NOT NULL DEFAULT '',"
                "location TEXT NOT NULL DEFAULT '',"
                "PRIMARY KEY(ts,bssid,signal_type))")
            conn.execute(
                "INSERT INTO signal_samples VALUES (?,?,?,?,?,?,?,?,?,?)",
                (now, bssid, "rssi", -63.0, -65.0, 0.7, "rssi", "dBm",
                 "Old AP", "Old room"))
            conn.commit()
            conn.close()

            upgraded = Store(db)
            try:
                history = upgraded.signal_history(now - 1, now + 1)
                self.assertEqual(len(history), 1)
                self.assertEqual(history[0]["receiver_id"], "receiver-1")
                with upgraded._lock:
                    tables = {
                        row[0] for row in upgraded._conn.execute(
                            "SELECT name FROM sqlite_master WHERE type='table'")
                    }
                    samples = upgraded._conn.execute(
                        "SELECT COUNT(*) FROM samples").fetchone()[0]
                    events = upgraded._conn.execute(
                        "SELECT COUNT(*) FROM events").fetchone()[0]
                self.assertNotIn("signal_samples", tables)
                self.assertEqual(samples, 1)
                self.assertEqual(events, 1)
            finally:
                upgraded.close()

    def test_signal_history_uses_historical_baseline_and_preserves_gaps(self):
        with tempfile.TemporaryDirectory() as td:
            store = Store(os.path.join(td, "signals.db"))
            bssid = "02:00:00:00:00:01"
            measurements = []
            for ts, raw, baseline in (
                    (1000.0, -60.0, -62.0),
                    (1001.0, -59.0, -62.5),
                    (1010.0, -55.0, -61.0)):
                measurements.append({
                    "ts": ts, "bssid": bssid, "signal_type": "rssi",
                    "value": raw, "baseline": baseline, "quality": 0.8,
                    "metric": "rssi", "unit": "dBm",
                    "link_id": f"receiver-1|{bssid}|rssi",
                    "access_point_id": "ap-1",
                    "access_point_name": "Example AP",
                    "access_point_location": "Example location",
                    "receiver_id": "receiver-1", "receiver_name": "Receiver",
                    "receiver_location": "Receiver room",
                })
            inserted = store.log_signal_measurements(
                measurements, [("receiver-1", bssid, "rssi")])
            self.assertEqual(inserted, 3)
            points = store.signal_history(
                999, 1011, points=1, stale_after=2.5)
            self.assertEqual(len(points), 2)
            self.assertNotEqual(points[0]["segment_id"], points[1]["segment_id"])
            self.assertAlmostEqual(points[0]["baseline"], -62.25)
            self.assertAlmostEqual(points[0]["deviation"], 2.75)
            self.assertEqual(points[0]["unit"], "dBm")
            self.assertEqual(points[0]["ap_name"], "Example AP")
            self.assertEqual(points[0]["location"], "Example location")
            self.assertEqual(points[0]["receiver_id"], "receiver-1")
            store.close()

    def test_signal_history_is_separate_by_sensor_unit_and_paginates(self):
        with tempfile.TemporaryDirectory() as td:
            store = Store(os.path.join(td, "signals.db"))
            bssid = "02:00:00:00:00:02"
            rows = []
            for index in range(5):
                rows.extend([
                    {
                        "ts": 2000 + index * 5, "bssid": bssid,
                        "signal_type": "rssi", "value": -60 + index,
                        "baseline": -62, "quality": 0.7,
                        "metric": "rssi", "unit": "dBm",
                        "link_id": f"receiver-1|{bssid}|rssi",
                        "access_point_id": "ap-1",
                        "receiver_id": "receiver-1", "receiver_name": "Receiver",
                        "receiver_location": "Room",
                    },
                    {
                        "ts": 2000 + index * 5, "bssid": bssid,
                        "signal_type": "csi", "value": index / 5,
                        "baseline": None, "quality": 0.9,
                        "metric": "motion_score", "unit": "score (0–1)",
                        "link_id": f"receiver-1|{bssid}|csi",
                        "access_point_id": "ap-1",
                        "receiver_id": "receiver-1", "receiver_name": "Receiver",
                        "receiver_location": "Room",
                    },
                ])
            store.log_signal_measurements(rows, [
                ("receiver-1", bssid, "rssi"),
                ("receiver-1", bssid, "csi"),
            ])
            page1 = store.signal_history(
                1999, 2022, points=1, stale_after=2, limit=2)
            page2 = store.signal_history(
                1999, 2022, points=1, stale_after=2, offset=2, limit=2)
            self.assertEqual(len(page1), 3)  # includes one lookahead row
            self.assertGreater(len(page2), 0)
            self.assertTrue(
                {row["signal_type"] for row in page1 + page2}.issubset(
                    {"rssi", "csi"}))
            self.assertTrue(all(
                row["unit"] == ("dBm" if row["signal_type"] == "rssi"
                                else "score (0–1)")
                for row in page1 + page2))
            store.close()

    def test_signal_storage_requires_explicit_authorization_and_utc_epochs_survive_tz(self):
        with tempfile.TemporaryDirectory() as td:
            store = Store(os.path.join(td, "privacy.db"))
            allowed = "02:00:00:00:00:01"
            neighbor = "02:00:00:00:00:02"
            sample = {
                "ts": 1_800_000_000.0, "signal_type": "rssi",
                "value": -53, "baseline": -54, "quality": .9,
                "metric": "rssi", "unit": "dBm",
                "link_id": f"receiver-1|{allowed}|rssi",
                "access_point_id": "ap-1",
                "receiver_id": "receiver-1", "receiver_name": "Receiver",
                "receiver_location": "Room",
            }
            self.assertEqual(store.log_signal_measurements(
                [{**sample, "bssid": neighbor}], []), 0)
            self.assertEqual(store.log_signal_measurements(
                [{**sample, "bssid": neighbor}],
                [("receiver-1", allowed, "rssi")]), 0)
            self.assertEqual(store.log_signal_measurements(
                [{**sample, "bssid": allowed}],
                [("receiver-1", allowed, "rssi")]), 1)
            old_tz = os.environ.get("TZ")
            try:
                if hasattr(time, "tzset"):
                    for zone in ("UTC", "America/Los_Angeles"):
                        os.environ["TZ"] = zone
                        time.tzset()
                        points = store.signal_history(
                            1_799_999_999, 1_800_000_001, points=1)
                        self.assertEqual(points[0]["ts"], 1_800_000_000.0)
            finally:
                if hasattr(time, "tzset"):
                    if old_tz is None:
                        os.environ.pop("TZ", None)
                    else:
                        os.environ["TZ"] = old_tz
                    time.tzset()
            store.close()

    def test_store_accepts_23_and_25_hour_local_day_ranges(self):
        with tempfile.TemporaryDirectory() as td:
            store = Store(os.path.join(td, "dst.db"))
            if hasattr(time, "tzset"):
                old_tz = os.environ.get("TZ")
                try:
                    os.environ["TZ"] = "America/Los_Angeles"
                    time.tzset()
                    spring_start = time.mktime((2024, 3, 10, 0, 0, 0, 0, 0, -1))
                    spring_end = time.mktime((2024, 3, 11, 0, 0, 0, 0, 0, -1))
                    fall_start = time.mktime((2024, 11, 3, 0, 0, 0, 0, 0, -1))
                    fall_end = time.mktime((2024, 11, 4, 0, 0, 0, 0, 0, -1))
                    self.assertEqual(spring_end - spring_start, 23 * 3600)
                    self.assertEqual(fall_end - fall_start, 25 * 3600)
                    self.assertEqual(
                        store.signal_history(spring_start, spring_end), [])
                    self.assertEqual(
                        store.signal_history(fall_start, fall_end), [])
                finally:
                    if old_tz is None:
                        os.environ.pop("TZ", None)
                    else:
                        os.environ["TZ"] = old_tz
                    time.tzset()
            store.close()


class _InMemorySocket:
    def __init__(self, raw_request: bytes):
        self._rfile = io.BytesIO(raw_request)
        self.wfile = io.BytesIO()

    def makefile(self, mode, *args, **kwargs):
        return self._rfile if "r" in mode else self.wfile

    def sendall(self, data: bytes):
        self.wfile.write(data)


class ServerAndDashboardTests(unittest.TestCase):
    @staticmethod
    def _dispatch_get(handler_cls, path: str) -> bytes:
        sock = _InMemorySocket(f"GET {path} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode())
        handler_cls(sock, ("127.0.0.1", 12345), None)
        return sock.wfile.getvalue()

    @staticmethod
    def _dispatch_post(handler_cls, path: str, payload: dict,
                       authorization: str = "") -> bytes:
        body = json.dumps(payload).encode("utf-8")
        headers = (
            f"POST {path} HTTP/1.1\r\nHost: localhost\r\n"
            "Content-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\n"
        )
        if authorization:
            headers += f"Authorization: {authorization}\r\n"
        sock = _InMemorySocket(
            headers.encode("utf-8") + b"\r\n" + body)
        handler_cls(sock, ("127.0.0.1", 12345), None)
        return sock.wfile.getvalue()

    def test_http_response_ignores_client_disconnect_during_write(self):
        handler = mock.Mock()
        handler.wfile.write.side_effect = BrokenPipeError("client disconnected")
        self.assertIsNone(_Handler._send(handler, 200, b"history payload"))

    def test_http_endpoints_and_dashboard_regressions(self):
        with tempfile.TemporaryDirectory() as td:
            store = Store(os.path.join(td, "srv.db"))
            try:
                b = select_backend("simulate")
                eng = SensingEngine(b, store=store, interval=0.05, calibrate_seconds=0.0)
                eng._process(b.read(), calibrating=False)
                handler_cls = type("BoundHandler", (_Handler,),
                                   {"engine": eng, "store": store})

                raw_root = self._dispatch_get(handler_cls, "/")
                self.assertIn(b"200 OK", raw_root.splitlines()[0])
                html = raw_root.split(b"\r\n\r\n", 1)[1].decode("utf-8")
                self.assertIn(".ev.transition .k", html)
                self.assertIn("loadHistory(true)", html)
                self.assertIn("loadHistory(false)", html)
                self.assertIn("ap-band-group", html)
                self.assertIn("AP installation location", html)
                self.assertIn("Movement location is not estimated", html)
                self.assertIn('id="arm-toggle"', html)
                self.assertIn("showArmControl", html)
                self.assertIn("fetch('/api/control'", html)
                self.assertIn('id="control-password" type="password"', html)
                self.assertIn('id="control-password-eye"', html)
                self.assertIn("Transmitter routes", html)
                self.assertIn('id="scope-bssid-status"', html)
                self.assertIn("configuredBssidInventory", html)
                self.assertIn("not-seen", html)
                self.assertIn("not-reachable", html)
                self.assertIn("everCalibrated", html)
                self.assertIn("requestBssidRecalibration", html)
                self.assertIn('id="fingerprint-status"', html)
                self.assertIn('id="fingerprint-start"', html)
                self.assertIn('id="fingerprint-stop"', html)
                self.assertIn("renderFingerprint", html)
                self.assertIn("timestamp skew", html)
                self.assertIn('value="1">1 minute', html)
                self.assertIn('value="5">5 minutes', html)
                self.assertIn('value="10">10 minutes', html)
                self.assertIn('value="15">15 minutes', html)
                self.assertIn('value="30">30 minutes', html)
                self.assertIn("renderRadioMethods", html)
                self.assertIn("renderMeasurements", html)
                self.assertIn("fetch('/api/sensing-link'", html)
                self.assertIn("fetch('/api/recalibrate'", html)
                self.assertIn('id="recalibrate-button"', html)
                self.assertIn('id="scope-tooltip"', html)
                self.assertIn("Motion energy:", html)
                self.assertLess(html.index(">Capabilities</div>"),
                                html.index(">Sensing links"))
                self.assertNotIn("legacy · receiver unknown", html)
                self.assertNotIn("graph-legacy-note", html)
                self.assertIn("All series", html)
                self.assertIn("calibrationDurationKnown", html)
                self.assertIn("calib-sweep", html)
                self.assertIn("waiting for enough samples", html)
                self.assertLess(html.index('id="calib"'),
                                html.index("Live motion activity"))
                self.assertIn('data-graph-mode="absolute"', html)
                self.assertIn('data-graph-mode="deviation"', html)
                self.assertIn('data-graph-filter="rssi"', html)
                self.assertIn('data-graph-filter="csi"', html)
                self.assertIn('data-graph-filter="hybrid"', html)
                self.assertIn('id="graph-prev-day"', html)
                self.assertIn('id="graph-next-day"', html)
                self.assertIn('id="graph-today"', html)
                self.assertIn('id="graph-live"', html)
                self.assertIn('id="graph-date"', html)
                self.assertIn('id="graph-zoom"', html)
                self.assertIn("fetch('/api/signal-history?'", html)
                self.assertIn("new Date(date.getFullYear(),date.getMonth(),date.getDate()+1)", html)
                self.assertIn("localStorage.setItem('ravenscopeGraphMode'", html)
                self.assertIn("localStorage.setItem('ravenscopeGraphFilter'", html)
                self.assertIn("graphFollowLive", html)
                self.assertNotIn('data-mode="hybrid"', html)
                self.assertNotIn("fetch('/api/sensing-mode'", html)

                raw_state = self._dispatch_get(handler_cls, "/api/state")
                state = json.loads(raw_state.split(b"\r\n\r\n", 1)[1].decode("utf-8"))
                self.assertEqual(state["backend"], "simulate")
                self.assertEqual(state["n_links"], 5)

                health_raw = self._dispatch_get(handler_cls, "/api/health")
                health = json.loads(
                    health_raw.split(b"\r\n\r\n", 1)[1].decode("utf-8"))
                self.assertEqual(health, {"status": "ok", "healthy": True})
                motion_raw = self._dispatch_get(handler_cls, "/api/motion")
                motion = json.loads(
                    motion_raw.split(b"\r\n\r\n", 1)[1].decode("utf-8"))
                self.assertIsInstance(motion["motion"], bool)
                monitoring_raw = self._dispatch_get(
                    handler_cls, "/api/monitoring")
                monitoring = json.loads(
                    monitoring_raw.split(b"\r\n\r\n", 1)[1].decode("utf-8"))
                self.assertEqual(
                    monitoring["detection"]["motion"], motion["motion"])
                self.assertIn("summary", monitoring["detection"])
                self.assertIn("sensing_mode", monitoring)
                self.assertIn("sensor_health", monitoring)

                raw_hist = self._dispatch_get(handler_cls, "/api/history")
                hist = json.loads(raw_hist.split(b"\r\n\r\n", 1)[1].decode("utf-8"))
                self.assertEqual(len(hist["occupancy"]), 24)
                self.assertGreaterEqual(len(hist["samples"]), 1)
            finally:
                store.close()

    def test_signal_history_api_is_range_bounded_and_uses_utc_epochs(self):
        with tempfile.TemporaryDirectory() as td:
            store = Store(os.path.join(td, "signal-api.db"))
            now = time.time()
            bssid = "02:00:00:00:00:01"
            route = ("receiver-1", bssid, "rssi")
            store.log_signal_measurements([{
                "ts": now - 5, "bssid": bssid, "signal_type": "rssi",
                "value": -54, "baseline": -56, "quality": 0.92,
                "metric": "rssi", "unit": "dBm",
                "link_id": f"receiver-1|{bssid}|rssi",
                "access_point_id": "ap-1",
                "access_point_name": "Example AP",
                "access_point_location": "Example location",
                "receiver_id": "receiver-1", "receiver_name": "Receiver",
                "receiver_location": "Receiver room",
            }], [route])
            engine = SensingEngine(select_backend("simulate"), store=store)
            handler_cls = type("SignalHistoryHandler", (_Handler,), {
                "engine": engine, "store": store,
            })
            response = self._dispatch_get(
                handler_cls,
                f"/api/signal-history?start={now-60}&end={now}&points=10")
            self.assertIn(b"200 OK", response.splitlines()[0])
            payload = json.loads(response.split(b"\r\n\r\n", 1)[1])
            self.assertEqual(payload["signals"][0]["bssid"], bssid)
            self.assertEqual(payload["signals"][0]["unit"], "dBm")
            self.assertEqual(payload["signals"][0]["receiver_id"], "receiver-1")
            self.assertLessEqual(payload["end"], time.time())
            self.assertEqual(payload["oldest_ts"], payload["signals"][0]["ts"])
            invalid = self._dispatch_get(
                handler_cls,
                f"/api/signal-history?start={now-90002}&end={now}&points=10")
            self.assertIn(b"400 Bad Request", invalid.splitlines()[0])
            store.close()

    def test_arm_api_requires_auth_persists_state_and_keeps_health_independent(self):
        with tempfile.TemporaryDirectory() as td:
            password = "a-strong-test-password"
            arm_store = ArmStateStore(os.path.join(td, "arm-state.json"))
            engine = SensingEngine(
                select_backend("simulate"), arm_state_store=arm_store,
                exit_delay_seconds=0, control_enabled=True,
                control_auth_required=True)
            with engine._lock:
                engine.snapshot.state = MOTION
            handler_cls = type("ControlledHandler", (_Handler,), {
                "engine": engine,
                "store": None,
                "control_password": password,
            })

            denied = self._dispatch_post(
                handler_cls, "/api/control", {"armed": True})
            self.assertIn(b"401 Unauthorized", denied.splitlines()[0])
            self.assertFalse(engine.get_snapshot()["armed"])

            invalid = self._dispatch_post(
                handler_cls, "/api/control", {"armed": True},
                authorization="Bearer incorrect-password")
            self.assertIn(b"401 Unauthorized", invalid.splitlines()[0])
            self.assertFalse(engine.get_snapshot()["armed"])

            monitoring = json.loads(self._dispatch_get(
                handler_cls, "/api/monitoring").split(
                    b"\r\n\r\n", 1)[1].decode("utf-8"))
            motion = json.loads(self._dispatch_get(
                handler_cls, "/api/motion").split(
                    b"\r\n\r\n", 1)[1].decode("utf-8"))
            self.assertFalse(monitoring["detection"]["motion"])
            self.assertTrue(motion["motion"])

            enabled = self._dispatch_post(
                handler_cls, "/api/control", {"armed": True},
                authorization="Bearer " + password)
            self.assertIn(b"200 OK", enabled.splitlines()[0])
            self.assertTrue(engine.get_snapshot()["alarm_active"])
            self.assertTrue(arm_store.load()[0])

            monitoring = json.loads(self._dispatch_get(
                handler_cls, "/api/monitoring").split(
                    b"\r\n\r\n", 1)[1].decode("utf-8"))
            self.assertTrue(monitoring["alarm_active"])

            health = json.loads(self._dispatch_get(
                handler_cls, "/api/health").split(
                    b"\r\n\r\n", 1)[1].decode("utf-8"))
            self.assertEqual(health, {"status": "ok", "healthy": True})

            invalid_body = self._dispatch_post(
                handler_cls, "/api/control", {"armed": "false"},
                authorization="Bearer " + password)
            self.assertIn(b"400 Bad Request", invalid_body.splitlines()[0])
            self.assertTrue(engine.get_snapshot()["armed"])

            disabled = self._dispatch_post(
                handler_cls, "/api/control", {"armed": False},
                authorization="Bearer " + password)
            self.assertIn(b"200 OK", disabled.splitlines()[0])
            self.assertFalse(engine.get_snapshot()["alarm_active"])
            self.assertFalse(arm_store.load()[0])

    def test_arm_api_allows_passwordless_control_when_unconfigured(self):
        engine = SensingEngine(
            select_backend("simulate"), control_enabled=True)
        handler_cls = type("OpenControlHandler", (_Handler,), {
            "engine": engine,
            "store": None,
            "control_password": None,
        })
        response = self._dispatch_post(
            handler_cls, "/api/control", {"armed": True})
        self.assertIn(b"200 OK", response.splitlines()[0])
        self.assertTrue(engine.get_snapshot()["armed"])
        self.assertFalse(engine.get_snapshot()["control_auth_required"])

    def test_recalibrate_api_requires_configured_auth_and_restarts_baseline(self):
        password = "a-strong-test-password"
        engine = SensingEngine(select_backend("simulate"), calibrate_seconds=9)
        handler_cls = type("RecalibrateHandler", (_Handler,), {
            "engine": engine,
            "store": None,
            "control_password": password,
        })
        denied = self._dispatch_post(handler_cls, "/api/recalibrate", {})
        self.assertIn(b"401 Unauthorized", denied.splitlines()[0])

        response = self._dispatch_post(
            handler_cls, "/api/recalibrate", {},
            authorization="Bearer " + password)
        self.assertIn(b"200 OK", response.splitlines()[0])
        payload = json.loads(response.split(b"\r\n\r\n", 1)[1])
        self.assertEqual(payload["state"], "CALIBRATING")
        self.assertEqual(payload["calib_remaining"], 9)
        self.assertFalse(engine.procs)

    def test_recalibrate_api_accepts_one_bssid_target(self):
        password = "a-strong-test-password"
        config = load_topology_from_text(TopologyAndCsiTests.TOPOLOGY)
        engine = SensingEngine(
            LinuxBackend(access_points=topology_capture_allowlist(config)),
            topology_config=config)
        handler_cls = type("TargetedRecalibrateHandler", (_Handler,), {
            "engine": engine,
            "store": None,
            "control_password": password,
        })
        response = self._dispatch_post(
            handler_cls, "/api/recalibrate",
            {"bssid": TopologyAndCsiTests.BSSID_A},
            authorization="Bearer " + password)
        self.assertIn(b"200 OK", response.splitlines()[0])
        invalid = self._dispatch_post(
            handler_cls, "/api/recalibrate", {"bssid": "02:00:00:00:00:FF"},
            authorization="Bearer " + password)
        self.assertIn(b"400 Bad Request", invalid.splitlines()[0])

    def test_fingerprint_session_api_uses_control_auth_and_preserves_labels(self):
        password = "a-strong-test-password"
        with tempfile.TemporaryDirectory() as td:
            store = Store(os.path.join(td, "fingerprint.db"))
            try:
                engine = SensingEngine(
                    select_backend("simulate"), store=store, calibrate_seconds=0)
                handler_cls = type("FingerprintHandler", (_Handler,), {
                    "engine": engine,
                    "store": store,
                    "control_password": password,
                })
                payload = {
                    "action": "start", "room_id": "Living Room",
                    "activity": "MOTION",
                }
                denied = self._dispatch_post(
                    handler_cls, "/api/fingerprint/session", payload)
                self.assertIn(b"401 Unauthorized", denied.splitlines()[0])
                started = self._dispatch_post(
                    handler_cls, "/api/fingerprint/session", payload,
                    authorization="Bearer " + password)
                self.assertIn(b"200 OK", started.splitlines()[0])
                state = json.loads(started.split(b"\r\n\r\n", 1)[1])
                self.assertEqual(
                    state["fingerprint"]["active_session"]["room_id"],
                    "Living Room")
                stopped = self._dispatch_post(
                    handler_cls, "/api/fingerprint/session", {"action": "stop"},
                    authorization="Bearer " + password)
                self.assertIn(b"200 OK", stopped.splitlines()[0])
                result = json.loads(stopped.split(b"\r\n\r\n", 1)[1])
                self.assertEqual(
                    result["fingerprint"]["last_session"]["activity"], "MOTION")
                self.assertEqual(
                    store.fingerprint_sessions()[0]["room_id"], "Living Room")
            finally:
                store.close()

    def test_sensing_link_api_uses_control_auth_and_updates_topology(self):
        password = "a-strong-test-password"
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "topology.yaml")
            with open(path, "w", encoding="utf-8") as stream:
                stream.write(TopologyAndCsiTests.TOPOLOGY)
            config = load_topology(path)
            engine = SensingEngine(
                LinuxBackend(access_points=topology_capture_allowlist(config)),
                topology_config_path=path,
                control_enabled=True, control_auth_required=True)
            handler_cls = type("SensingLinkHandler", (_Handler,), {
                "engine": engine,
                "store": None,
                "control_password": password,
            })
            denied = self._dispatch_post(
                handler_cls, "/api/sensing-link", {
                    "link_id": "laptop-rssi", "enabled": False})
            self.assertIn(b"401 Unauthorized", denied.splitlines()[0])
            changed = self._dispatch_post(
                handler_cls, "/api/sensing-link", {
                    "link_id": "laptop-rssi", "enabled": False},
                authorization="Bearer " + password)
            self.assertIn(b"200 OK", changed.splitlines()[0])
            saved = load_topology(path)
            self.assertFalse(saved["sensing_links"][0]["enabled"])
            self.assertEqual(engine.get_snapshot()["sensing_mode"], "csi")
            invalid = self._dispatch_post(
                handler_cls, "/api/sensing-link", {
                    "link_id": "laptop-rssi", "enabled": "false"},
                authorization="Bearer " + password)
            self.assertIn(b"400 Bad Request", invalid.splitlines()[0])


if __name__ == "__main__":
    unittest.main()
