"""Stdlib-only unit test suite for RavenScope."""

from __future__ import annotations

import ctypes
import errno
import io
import json
import math
import os
import sqlite3
import socket
import struct
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from ravenscope.cli import main as cli_main
from ravenscope.capture import (
    CaptureBackend, Sample, normalize_ap_allowlist, select_backend,
)
from ravenscope.capture.base import NoRssiBackend
from ravenscope.capture.csi import (
    CsiIqCapture, CsiObservation, CsiUdpBackend,
    RuViewReferenceProcessor,
)
from ravenscope.csi_replay import compare_capture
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
from ravenscope.confirmation import ConfirmationSettings
from ravenscope.control import (
    AccessPointSettingsStore, AlarmSettingsStore, ArmStateStore,
    BssidSettingsStore, ReceiverSettingsStore, SensingSettingsStore,
)
from ravenscope.dsp import Hampel, LinkProcessor
from ravenscope.engine import SensingEngine
from ravenscope.fusion import fuse_energy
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
            _fill_ssid(conn.wlanAssociationAttributes.dot11Ssid, "example-net")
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
        _fill_ssid(bss.entries[0].dot11Ssid, "example-net")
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
    def test_ap_allowlist_preserves_unspecified_empty_and_invalid_states(self):
        self.assertIsNone(normalize_ap_allowlist(None))
        self.assertEqual(normalize_ap_allowlist({}), {})
        self.assertEqual(normalize_ap_allowlist({
            "Home": ["aa:bb:cc:dd:ee:01"],
        }), {"AA:BB:CC:DD:EE:01": "Home"})
        with self.assertRaisesRegex(ValueError, "BSSID must be"):
            normalize_ap_allowlist({"Home": ["not-a-bssid"]})
        with self.assertRaisesRegex(ValueError, "must be a mapping"):
            normalize_ap_allowlist([])

    def test_linux_explicit_empty_inventory_never_invokes_capture_commands(self):
        backend = LinuxBackend(iface="wlan0", access_points={})
        backend._mode = "nmcli"
        self.assertTrue(backend.physical_ap_mode)
        self.assertEqual(backend._allow_ap_by_bssid, {})

        with mock.patch(
                "ravenscope.capture.linux._run",
                return_value="*:99:Neighbor:AA:BB:CC:DD:EE:01") as run:
            self.assertIsNone(backend.read())
        run.assert_not_called()

    def test_empty_configured_inventory_selects_linux_deny_all_backend(self):
        with mock.patch("ravenscope.capture.sys.platform", "linux"), \
                mock.patch.object(LinuxBackend, "available", return_value=True):
            backend = select_backend(kind="auto", access_points={})

        self.assertTrue(backend.physical_ap_mode)
        with mock.patch(
                "ravenscope.capture.linux._run",
                return_value="*:99:Neighbor:AA:BB:CC:DD:EE:01") as run:
            self.assertIsNone(backend.read())
        run.assert_not_called()

    def test_invalid_live_inventory_fails_closed_before_capture(self):
        backend = LinuxBackend(iface="wlan0", access_points={
            "Home": ["AA:BB:CC:DD:EE:01"],
        })
        backend._mode = "nmcli"

        with self.assertRaisesRegex(ValueError, "BSSID must be"):
            backend.set_access_point_inventory({
                "Broken": ["not-a-bssid"],
            })

        self.assertTrue(backend.physical_ap_mode)
        self.assertEqual(backend._allow_ap_by_bssid, {})
        self.assertEqual(backend._rssi_bssids, set())
        with mock.patch(
                "ravenscope.capture.linux._run",
                return_value=" :99:Neighbor:AA:BB:CC:DD:EE:99") as run:
            self.assertIsNone(backend.read())
        run.assert_not_called()

    def test_nmcli_parses_leading_space_neighbors_and_colon_ssids(self):
        sample_nmcli = "\n".join([
            "*:80:My:Example area:5G:00:00:5E:00:53:01",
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
        self.assertEqual(s.ssids["00:00:5E:00:53:01"], "My:Example area:5G")
        self.assertIn("00:00:5E:00:53:02", s.links)
        self.assertIn("00:00:5E:00:53:03", s.links)
        self.assertEqual(
            run.call_args_list[0].args[0][-2:], ["--rescan", "no"])

    def test_nmcli_rssi_uses_kernel_source_age_and_is_labeled_as_proxy(self):
        bssid = "00:00:5E:00:53:01"
        nmcli = f"*:80:example-net:{bssid}\n"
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
            "*:80:example-net:00:00:5E:00:53:01",
            " :72:example-net-5g:00:00:5E:00:53:02",
            " :60:Neighbor:00:00:5E:00:53:03",
            " :55:example-net:00:00:5E:00:53:04",
            " :50:example-net-lower:00:00:5E:00:53:05",
        ])
        b = LinuxBackend(
            allow_ssids=["example-net", "example-net-5g"],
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
            "00:00:5E:00:53:01": "example-net",
            "00:00:5E:00:53:02": "example-net-5g",
        })

    def test_linux_allow_ssid_excludes_missing_and_hidden_names(self):
        sample_nmcli = "\n".join([
            "*:80:example-net:00:00:5E:00:53:01",
            " :70::00:00:5E:00:53:02",
            " :60:--:00:00:5E:00:53:03",
        ])
        b = LinuxBackend(allow_ssids=["example-net", "--"])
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
        b = LinuxBackend(allow_ssids=["example-net"])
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
                        "--allow-ssid", "example-net", "--allow-ssid", "example-net-5g",
                        "--allow-bssid", "aa:bb:cc:dd:ee:01",
                        "--allow-bssid", "AA:BB:CC:DD:EE:02",
                        "--strict-own-network",
                    ]),
                    2,
                )
        self.assertEqual(select.call_args.kwargs["allow_ssids"],
                         ["example-net", "example-net-5g"])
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
            "Example room B": [ap_24_first, ap_24_best, ap_5, ap_6],
            "Example area": [office_24],
        })
        backend._mode = "nmcli"
        with mock.patch("ravenscope.capture.linux._run",
                        return_value=sample_nmcli) as run:
            sample = backend.read()

        self.assertEqual(set(sample.links), {ap_24_best, ap_5, office_24})
        self.assertEqual(sample.physical_aps, {
            ap_24_best: "Example room B",
            ap_5: "Example room B",
            office_24: "Example area",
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
                    {"Example room B", "Example area"},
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
\tSSID: example-net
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
        self.assertEqual(sample.ssids, {allowed_bssid: "example-net"})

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
            "Connected to AA:BB:CC:DD:EE:01 (on wlan0)\n\tSSID: example-net\n",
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
    location: Example room C
    bssids:
      - "02:00:00:00:00:01"
      - "02:00:00:00:00:02"
receivers:
  - id: laptop
    name: Linux laptop
    type: linux_wifi
    location: Example room C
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
  - id: esp-rssi
    receiver: esp-a
    measurement: rssi
    enabled: true
"""

    @staticmethod
    def _frame(node_id=7, sequence=1, flags=0, ppdu_type=0,
               frequency_mhz=2437, value_shift=0, antennas=1,
               subcarriers=32, phase_offset=0.0, phase_slope=0.0,
               phase_bump=0.0):
        values = []
        for index in range(antennas * subcarriers):
            in_phase = 20 + (index % 7) + value_shift
            quadrature = -12 + (index % 5)
            amplitude = math.hypot(in_phase, quadrature)
            phase = (
                math.atan2(quadrature, in_phase) + phase_offset +
                phase_slope * index +
                (phase_bump if index % subcarriers >= subcarriers // 2 else 0))
            values.extend((
                round(amplitude * math.cos(phase)),
                round(amplitude * math.sin(phase))))
        header = struct.pack(
            "<IBBHIIbbBB", 0xC5110001, node_id, antennas, subcarriers,
            frequency_mhz, sequence, -45, -95, ppdu_type, flags)
        return header + struct.pack(f"<{len(values)}b", *values)

    @staticmethod
    def _observation(measurements):
        return CsiObservation(
            configured=True, connected=True, fresh=True, calibrated=True,
            calibration_state="ready", signal_quality=0.8,
            motion_score=0.3, sample_age=0.0, node_count=len(measurements),
            subcarriers=32, accepted_frames=len(measurements),
            measurements=measurements)

    @staticmethod
    def _adr018_measurement(node_id, sample_time, rssi_dbm=-55, **overrides):
        row = {
            "node_id": node_id,
            "connected": True,
            "fresh": True,
            "calibrated": True,
            "motion_score": 0.3,
            "signal_quality": 0.8,
            "sample_age": 0.0,
            "sample_time": sample_time,
            "rssi_dbm": rssi_dbm,
            "noise_floor_dbm": -94,
            "frequency_mhz": 2437,
            "subcarriers": 32,
        }
        row.update(overrides)
        return row

    def _write(self, path, body=None):
        with open(path, "w", encoding="utf-8") as stream:
            stream.write(self.TOPOLOGY if body is None else body)

    def test_esp32_udp_listener_defaults_to_loopback(self):
        topology_text = self.TOPOLOGY.replace(
            '    bind_address: "0.0.0.0"\n', "")
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "topology.yaml")
            self._write(path, topology_text)
            topology = load_topology(path)

        self.assertEqual(topology["receivers"][1]["bind_address"], "127.0.0.1")
        self.assertEqual(CsiUdpBackend().bind_address, "127.0.0.1")

    def _isolated_udp_engine(self, td):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        topology_text = self.TOPOLOGY.replace(
            '"192.0.2.10/32"', '"127.0.0.1/32"')
        topology_text = topology_text.replace(
            "    node_id: 7\n",
            '    node_id: 7\n    management_address: "127.0.0.1"\n')
        topology_text = topology_text.replace(
            '    bind_address: "0.0.0.0"\n',
            '    bind_address: "127.0.0.1"\n')
        topology_text = topology_text.replace(
            "    port: 5005\n", f"    port: {port}\n")
        topology = load_topology_from_text(topology_text)
        csi_backend = CsiUdpBackend(
            node_configurations={7: {
                "allowed_sources": ["127.0.0.1/32"],
                "calibration_seconds": 0,
                "csi_enabled": True,
                "rssi_enabled": True,
            }},
            bind_address="127.0.0.1", port=port, stale_after=0.5)

        class StaticRouteAdapter:
            """Use the real UDP backend with the legacy fixed-node engine path."""
            def __init__(self, inner):
                self.inner = inner

            def __getattr__(self, name):
                if name in ("set_receiver_configurations",
                            "set_identity_bindings"):
                    raise AttributeError(name)
                return getattr(self.inner, name)

        store = Store(os.path.join(td, "history.db"))
        calibration_store = SensingSettingsStore(
            os.path.join(td, "sensing-settings.json"))
        access_point_store = AccessPointSettingsStore(
            os.path.join(td, "access-points.json"))
        engine = SensingEngine(
            NoRssiBackend(), topology_config=topology,
            csi_backend=StaticRouteAdapter(csi_backend),
            store=store, interval=0.01,
            control_enabled=True,
            sensing_settings_store=calibration_store,
            access_point_settings_store=access_point_store,
            receiver_metadata_interval=0.05)
        return (
            engine, csi_backend, store, calibration_store,
            access_point_store, port)

    @staticmethod
    def _wait_until(predicate, timeout=2.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.01)
        return bool(predicate())

    @staticmethod
    def _stored_csi_calibration(calibration_store):
        records = calibration_store.export_calibrations()["calibrations"]
        return next(
            row for row in records
            if row.get("receiver_id") == "esp-a" and
            row.get("measurement") == "csi")

    @staticmethod
    def _csi_history_count(store):
        with store._lock:
            return store._conn.execute(
                "SELECT COUNT(*) FROM signal_link_samples "
                "WHERE receiver_id='esp-a' AND signal_type='csi'").fetchone()[0]

    @staticmethod
    def _calibration_lifecycle_events(store):
        with store._lock:
            return store._conn.execute(
                "SELECT kind, detail FROM events WHERE kind IN "
                "('calibration_started','calibration_completed',"
                "'calibration_restore_accepted') ORDER BY id").fetchall()

    def test_topology_keeps_transmitters_receivers_and_policies_independent(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "topology.yaml")
            body = self.TOPOLOGY.replace(
                "sensing_links:\n",
                "  - id: esp-b\n"
                "    name: ESP receiver B\n"
                "    type: esp32_csi\n"
                "    location: Example room A\n"
                "    node_id: 8\n"
                "    allowed_sources:\n"
                '      - "192.0.2.11/32"\n'
                '    bind_address: "0.0.0.0"\n'
                "    port: 5005\n"
                "    calibration_seconds: 0\n"
                "sensing_links:\n")
            body = body.replace(
                "  - id: esp-csi\n"
                "    receiver: esp-a\n"
                "    measurement: csi\n"
                "    enabled: true\n",
                "  - id: esp-csi\n"
                "    receiver: esp-a\n"
                "    measurement: csi\n"
                "    enabled: true\n"
                "  - id: esp-csi-b\n"
                "    receiver: esp-b\n"
                "    measurement: csi\n"
                "    enabled: true\n")
            self._write(path, body)
            config = load_topology(path)
            self.assertEqual([ap["id"] for ap in config["access_points"]], ["ap-one"])
            self.assertEqual(config["receivers"][1]["node_id"], 7)
            self.assertEqual(config["sensing_links"][1]["receiver"], "esp-a")
            self.assertNotIn("transmitter_bssid", config["sensing_links"][1])
            self.assertNotIn("access_point_id", config["sensing_links"][1])
            self.assertEqual(len(topology_capture_allowlist(config)["AP one"]["bssids"]), 2)

    def test_native_adr018_topology_does_not_require_an_ap_or_bssid(self):
        receiver_only = self.TOPOLOGY.replace(
            'access_points:\n'
            '  - id: ap-one\n'
            '    name: AP one\n'
            '    location: Example room C\n'
            '    bssids:\n'
            '      - "02:00:00:00:00:01"\n'
            '      - "02:00:00:00:00:02"\n',
            'access_points:\n')
        receiver_only = receiver_only.replace(
            "  - id: laptop\n"
            "    name: Linux laptop\n"
            "    type: linux_wifi\n"
            "    location: Example room C\n"
            "    interface: wlan0\n", "")
        receiver_only = receiver_only.replace(
            "  - id: laptop-rssi\n"
            "    receiver: laptop\n"
            "    measurement: rssi\n"
            "    enabled: true\n", "")
        config = load_topology_from_text(receiver_only)
        self.assertEqual(config["access_points"], [])
        self.assertEqual(topology_capture_allowlist(config), {})
        self.assertEqual(config["sensing_links"][0]["measurement"], "csi")

    def test_bssid_metadata_is_validated_and_round_trips(self):
        body = self.TOPOLOGY.replace(
            '      - "02:00:00:00:00:01"\n',
            '      - bssid: "02:00:00:00:00:01"\n'
            '        band: "5 GHz"\n'
            '        channel: 44\n', 1).replace(
                '      - "02:00:00:00:00:02"\n',
                '      - bssid: "02:00:00:00:00:02"\n'
                '        label: "Example room C west"\n', 1)
        config = load_topology_from_text(body)
        metadata = config["access_points"][0]["bssid_metadata"]
        self.assertEqual(metadata[self.BSSID_A], {
            "band": "5 GHz", "channel": 44,
        })
        self.assertEqual(metadata[self.BSSID_B], {"label": "Example room C west"})
        snapshot_ap = SensingEngine(
            select_backend("simulate"), topology_config=config
        ).get_snapshot()["access_points"][0]
        self.assertEqual(snapshot_ap["bssid_metadata"], metadata)

        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "topology.yaml")
            self._write(path, body)
            save_topology(path, load_topology(path))
            saved = load_topology(path)
        self.assertEqual(saved["access_points"][0]["bssid_metadata"], metadata)
        self.assertEqual(
            saved["access_points"][0]["bssids"], (self.BSSID_A, self.BSSID_B))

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
        self.assertIsNone(rows[0]["motion_score"])

    def test_dashboard_receiver_and_bssid_controls_persist_and_apply(self):
        class FakeBackend:
            name = "fake"
            description = "fake RSSI"
            quantity = "rssi"

            def set_access_point_inventory(self, _inventory):
                pass

            def read(self):
                return None

            def close(self):
                pass

        class FakeCsiBackend:
            def __init__(self):
                self.node_configurations = {}

            def set_node_configurations(self, configurations):
                self.node_configurations = dict(configurations)

        with tempfile.TemporaryDirectory() as td:
            receiver_store = ReceiverSettingsStore(
                os.path.join(td, "receivers.json"))
            bssid_store = BssidSettingsStore(os.path.join(td, "bssids.json"))
            csi_backend = FakeCsiBackend()
            engine = SensingEngine(
                FakeBackend(), topology_config=load_topology_from_text(
                    self.TOPOLOGY),
                csi_backend=csi_backend, control_enabled=True,
                receiver_settings_store=receiver_store,
                bssid_settings_store=bssid_store)
            initial_links = engine.get_snapshot()["sensing_links"]
            csi_link = next(
                link for link in initial_links if link["receiver"] == "esp-a")
            self.assertTrue(csi_link["configured_enabled"])
            self.assertTrue(csi_link["enabled"])
            self.assertTrue(csi_link["receiver_enabled"])
            self.assertFalse(csi_link["recalibration_supported"])
            self.assertEqual(csi_link["configured_transmitter_count"], 0)
            self.assertEqual(csi_link["transmitter_count"], 0)

            disabled_receiver = engine.set_receiver_enabled("esp-a", False)
            self.assertEqual(disabled_receiver["sensing_mode"], "rssi")
            self.assertEqual(disabled_receiver["disabled_receivers"], ["esp-a"])
            self.assertFalse(disabled_receiver["receivers"][1]["enabled"])
            csi_link = next(
                link for link in disabled_receiver["sensing_links"]
                if link["receiver"] == "esp-a")
            self.assertTrue(csi_link["configured_enabled"])
            self.assertFalse(csi_link["enabled"])
            self.assertFalse(csi_link["receiver_enabled"])
            self.assertTrue(
                csi_backend.node_configurations[7]["processing_suspended"])
            self.assertFalse(
                csi_backend.node_configurations[7]["csi_enabled"])
            self.assertEqual(receiver_store.load(), {"esp-a"})

            enabled_receiver = engine.set_receiver_enabled("esp-a", True)
            self.assertEqual(enabled_receiver["sensing_mode"], "hybrid")
            self.assertTrue(enabled_receiver["receivers"][1]["enabled"])
            csi_link = next(
                link for link in enabled_receiver["sensing_links"]
                if link["receiver"] == "esp-a")
            self.assertTrue(csi_link["configured_enabled"])
            self.assertTrue(csi_link["enabled"])
            self.assertIn(7, csi_backend.node_configurations)

            disabled_bssid = engine.set_bssid_enabled(
                self.BSSID_A, False, "laptop")
            self.assertEqual(disabled_bssid["disabled_bssids"], [self.BSSID_A])
            self.assertEqual(bssid_store.load(), {self.BSSID_A})
            self.assertIn(7, csi_backend.node_configurations)
            enabled_bssid = engine.set_bssid_enabled(
                self.BSSID_A, True, "laptop")
            self.assertEqual(enabled_bssid["disabled_bssids"], [])
            self.assertIn(7, csi_backend.node_configurations)

    def test_bssid_emitter_toggles_are_scoped_to_each_rssi_receiver(self):
        topology = self.TOPOLOGY.replace(
            "  - id: esp-a\n",
            "  - id: laptop-b\n"
            "    name: Linux receiver B\n"
            "    type: linux_wifi\n"
            "    location: Example area\n"
            "    interface: wlan1\n"
            "  - id: esp-a\n")
        topology = topology.replace(
            "sensing_links:\n",
            "sensing_links:\n"
            "  - id: laptop-b-rssi\n"
            "    receiver: laptop-b\n"
            "    measurement: rssi\n"
            "    enabled: true\n")
        config = load_topology_from_text(topology)
        with tempfile.TemporaryDirectory() as td:
            settings = BssidSettingsStore(os.path.join(td, "bssids.json"))
            receiver_settings = ReceiverSettingsStore(
                os.path.join(td, "receivers.json"))
            engine = SensingEngine(
                NoRssiBackend(), topology_config=config, control_enabled=True,
                bssid_settings_store=settings,
                receiver_settings_store=receiver_settings)

            updated = engine.set_bssid_enabled(
                self.BSSID_A, False, "laptop-b")
            self.assertEqual(
                updated["disabled_bssids_by_receiver"],
                {"laptop-b": [self.BSSID_A]})
            self.assertEqual(settings.load_by_receiver(), {
                "laptop-b": {self.BSSID_A}})
            self.assertIn(
                self.BSSID_A,
                engine._route_rssi_sample(
                    Sample(ts=time.time(), links={self.BSSID_A: -55}),
                    "laptop").links)
            self.assertIsNone(engine._route_rssi_sample(
                Sample(ts=time.time(), links={self.BSSID_A: -55}),
                "laptop-b"))
            engine.set_receiver_enabled("laptop-b", False)
            engine.set_receiver_enabled("laptop-b", True)
            self.assertEqual(
                engine._receiver_disabled_bssids("laptop-b"),
                {self.BSSID_A})

            engine.set_bssid_enabled(self.BSSID_A, False, "laptop")
            self.assertEqual(engine.get_snapshot()["disabled_bssids"], [
                self.BSSID_A])
            self.assertIsNone(engine._route_rssi_sample(
                Sample(ts=time.time(), links={self.BSSID_A: -55}), "laptop"))

    def test_access_point_admin_is_persistent_and_separate_from_topology(self):
        class FakeBackend:
            name = "fake"
            description = "fake RSSI"
            quantity = "rssi"

            def __init__(self):
                self.inventories = []

            def set_access_point_inventory(self, inventory):
                self.inventories.append(inventory)

            def close(self):
                pass

        class FakeCsiBackend:
            def __init__(self):
                self.node_configurations = {}

            def set_node_configurations(self, configurations):
                self.node_configurations = dict(configurations)

        with tempfile.TemporaryDirectory() as td:
            ap_store = AccessPointSettingsStore(
                os.path.join(td, "access-points.json"))
            receiver_store = ReceiverSettingsStore(
                os.path.join(td, "receivers.json"))
            backend = FakeBackend()
            csi_backend = FakeCsiBackend()
            config = load_topology_from_text(self.TOPOLOGY)
            engine = SensingEngine(
                backend, topology_config=config, csi_backend=csi_backend,
                control_enabled=True, receiver_settings_store=receiver_store,
                access_point_settings_store=ap_store)

            # A fresh effective source is the only ESP32 signal context used
            # for the AP-bound CSI gate.
            engine._receiver_metadata_poller._states["esp-a"] = {
                "status": "fresh",
                "last_success_at": time.time(),
                "last_attempt_at": time.time(),
                "last_error": "",
                "metadata": {"effective_filter_mac": self.BSSID_A},
                "reported_fields": ["effective_filter_mac"],
                "invalid_fields": [],
            }
            engine._sync_csi_processing_gates()
            self.assertFalse(
                csi_backend.node_configurations[7]["processing_suspended"])
            topology_before = engine.topology_config
            engine._last_csi_measurements = [{
                "receiver_id": "esp-a",
                "bssid": None,
                "source_filter_mac": self.BSSID_A,
                "signal_type": "csi",
                "motion_score": 0.9,
            }]

            disabled = engine.set_access_point_enabled("ap-one", False)
            self.assertFalse(disabled["access_points"][0]["administrative_enabled"])
            self.assertEqual(ap_store.load(), {"ap-one"})
            self.assertEqual(engine.topology_config, topology_before)
            self.assertTrue(
                csi_backend.node_configurations[7]["processing_suspended"])
            self.assertEqual(engine._last_csi_measurements, [])
            self.assertEqual(backend.inventories[-1], {})

            restarted_backend = FakeBackend()
            restarted_csi = FakeCsiBackend()
            restarted = SensingEngine(
                restarted_backend, topology_config=config,
                csi_backend=restarted_csi, control_enabled=True,
                access_point_settings_store=AccessPointSettingsStore(
                    os.path.join(td, "access-points.json")))
            self.assertFalse(
                restarted.get_snapshot()["access_points"][0][
                    "administrative_enabled"])
            self.assertEqual(restarted_backend.inventories[-1], {})
            enabled = restarted.set_access_point_enabled("ap-one", True)
            self.assertTrue(enabled["access_points"][0]["administrative_enabled"])
            self.assertEqual(ap_store.load(), set())
            self.assertEqual(
                set(restarted_backend.inventories[-1]["AP one"]["bssids"]),
                {self.BSSID_A, self.BSSID_B})

    def test_linux_ap_admin_empty_and_invalid_settings_never_capture_neighbors(self):
        config = load_topology_from_text(self.TOPOLOGY)
        authorized_output = (
            f"*:80:2412 MHz:{self.BSSID_A}\n"
            " :99:2437 MHz:AA:BB:CC:DD:EE:99\n")
        with tempfile.TemporaryDirectory() as td:
            ap_store = AccessPointSettingsStore(
                os.path.join(td, "access-points.json"))
            backend = LinuxBackend(
                iface="wlan0",
                access_points=topology_capture_allowlist(config))
            backend._mode = "nmcli"
            engine = SensingEngine(
                backend, topology_config=config, control_enabled=True,
                access_point_settings_store=ap_store)

            # The non-empty inventory captures only its authorized source.
            with mock.patch(
                    "ravenscope.capture.linux._run",
                    return_value=authorized_output) as run, \
                    mock.patch(
                        "ravenscope.capture.linux.shutil.which",
                        return_value=None):
                sample = engine._route_rssi_sample(
                    backend.read(), "laptop")
            self.assertEqual(set(sample.links), {self.BSSID_A})
            run.assert_called_once()

            # Disable every AP, re-enable it, and repeat. Empty means deny-all
            # and must not invoke even the general nmcli list command.
            for _cycle in range(2):
                engine.set_access_point_enabled("ap-one", False)
                self.assertTrue(backend.physical_ap_mode)
                self.assertEqual(backend._allow_ap_by_bssid, {})
                with mock.patch(
                        "ravenscope.capture.linux._run",
                        return_value=authorized_output) as run, \
                        mock.patch(
                            "ravenscope.capture.linux.shutil.which",
                            return_value=None):
                    self.assertIsNone(backend.read())
                    self.assertIsNone(
                        engine._route_rssi_sample(None, "laptop"))
                run.assert_not_called()
                self.assertEqual(engine.procs, {})

                engine.set_access_point_enabled("ap-one", True)
                self.assertEqual(
                    set(backend._allow_ap_by_bssid),
                    {self.BSSID_A, self.BSSID_B})
                with mock.patch(
                        "ravenscope.capture.linux._run",
                        return_value=authorized_output) as run, \
                        mock.patch(
                            "ravenscope.capture.linux.shutil.which",
                            return_value=None):
                    resumed = engine._route_rssi_sample(
                        backend.read(), "laptop")
                self.assertEqual(set(resumed.links), {self.BSSID_A})
                run.assert_called_once()

            # A malformed AP sidecar with no last-known-good state yields the
            # same explicit empty inventory instead of unrestricted capture.
            broken_path = os.path.join(td, "broken-access-points.json")
            with open(broken_path, "w", encoding="utf-8") as stream:
                stream.write("{ not json")
            broken_backend = LinuxBackend(
                iface="wlan0",
                access_points=topology_capture_allowlist(config))
            broken_backend._mode = "nmcli"
            broken_engine = SensingEngine(
                broken_backend, topology_config=config, control_enabled=True,
                access_point_settings_store=AccessPointSettingsStore(
                    broken_path))
            self.assertTrue(broken_engine._access_point_settings_error)
            self.assertTrue(broken_backend.physical_ap_mode)
            self.assertEqual(broken_backend._allow_ap_by_bssid, {})
            with mock.patch(
                    "ravenscope.capture.linux._run",
                    return_value=authorized_output) as run, \
                    mock.patch(
                        "ravenscope.capture.linux.shutil.which",
                        return_value=None):
                self.assertIsNone(broken_backend.read())
            run.assert_not_called()

    def test_real_udp_engine_preserves_calibration_across_ap_suspension(self):
        with tempfile.TemporaryDirectory() as td:
            (engine, backend, store, calibration_store, _ap_store,
             port) = self._isolated_udp_engine(td)
            send_stop = threading.Event()
            send_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            send_options = {
                "value_shift": 0,
                "phase_offset": 0.0,
                "phase_slope": 0.0,
                "phase_bump": 0.0,
            }
            sender = None
            engine_started = False
            fetch_calls = []
            sequence_number = [0]

            def fetch(_receiver_id, _receiver):
                fetch_calls.append(time.monotonic())
                return {
                    "metadata": {
                        "effective_filter_mac": self.BSSID_A,
                        "channel": 6,
                        "wifi_connected": True,
                    },
                    "reported_fields": [
                        "effective_filter_mac", "channel", "wifi_connected"],
                    "invalid_fields": [],
                }

            def send_frames():
                while not send_stop.is_set():
                    sequence_number[0] += 1
                    try:
                        send_socket.sendto(
                            self._frame(
                                sequence=sequence_number[0],
                                **dict(send_options)),
                            ("127.0.0.1", port))
                    except OSError:
                        return
                    time.sleep(0.01)

            try:
                with mock.patch.object(
                        engine._receiver_metadata_poller, "_fetch",
                        side_effect=fetch):
                    engine.start()
                    engine_started = True
                    self.assertTrue(self._wait_until(
                        lambda: (
                            engine._receiver_metadata_view(
                                "esp-a")["metadata_freshness"] == "fresh" and
                            bool(engine._receiver_metadata_contexts.get("esp-a")))))
                    sender = threading.Thread(
                        target=send_frames, name="test-adr018-sender",
                        daemon=True)
                    sender.start()
                    self.assertTrue(self._wait_until(
                        lambda: (
                            backend._nodes.get(7) is not None and
                            backend._nodes[7].calibrated and
                            self._csi_history_count(store) > 0)))

                    node = backend._nodes[7]
                    initial_calibration = node.export_calibration_record()
                    initial_noise_samples = tuple(node.noise_samples)
                    initial_noise_floor = node.noise_floor
                    initial_events = self._calibration_lifecycle_events(store)
                    self.assertEqual(
                        [kind for kind, _detail in initial_events],
                        ["calibration_started", "calibration_completed"])
                    persisted_before = self._stored_csi_calibration(
                        calibration_store)
                    persisted_identity = (
                        persisted_before["receiver_id"],
                        persisted_before["bssid"],
                        persisted_before["measurement"],
                        persisted_before["context_id"],
                        persisted_before["algorithm"],
                        persisted_before["algorithm_version"],
                        persisted_before["calibration_context"]["frame_layout"],
                    )
                    initial_row = next(
                        row for row in engine._last_csi_measurements
                        if row.get("receiver_id") == "esp-a")
                    self.assertTrue(initial_row["transport_connected"])
                    self.assertTrue(initial_row["measurement_fresh"])
                    self.assertTrue(initial_row["detection_eligible"])
                    self.assertTrue(initial_row["calibration_ready"])
                    self.assertEqual(
                        initial_row["source_context_id"],
                        persisted_before["context_id"])
                    self.assertEqual(
                        engine._receiver_metadata_view(
                            "esp-a")["metadata_freshness"],
                        "fresh")
                    initial_receiver_status = next(
                        row for row in engine.get_snapshot()["receivers"]
                        if row["id"] == "esp-a")["measurements"]["csi"]
                    self.assertEqual(
                        initial_receiver_status["communication_status"],
                        "communicating")
                    history_before_suspend = self._csi_history_count(store)
                    self.assertGreater(history_before_suspend, 0)
                    fetches_before_suspend = len(fetch_calls)

                    with mock.patch.object(
                            engine, "_reset_receiver_radio_context",
                            wraps=engine._reset_receiver_radio_context) as reset:
                        engine.set_access_point_enabled("ap-one", False)
                        self.assertTrue(self._wait_until(
                            lambda: (
                                backend.node_configurations[7][
                                    "processing_suspended"] is True and
                                bool(engine._last_csi_measurements))))
                        suspended_node = backend._nodes[7]
                        suspended_last_seen = suspended_node.last_seen
                        suspended_frames = suspended_node.frames
                        send_stop.set()
                        sender.join(timeout=1.0)
                        time.sleep(0.7)  # > CSI measurement/disconnect timeout

                        self.assertIs(backend._nodes[7], node)
                        self.assertEqual(suspended_node.last_seen,
                                         suspended_last_seen)
                        self.assertEqual(suspended_node.frames, suspended_frames)
                        self.assertTrue(suspended_node.calibrated)
                        self.assertEqual(suspended_node.frame_layout(),
                                         initial_calibration[
                                             "calibration_context"][
                                                 "frame_layout"])
                        self.assertEqual(
                            suspended_node.noise_floor, initial_noise_floor)
                        self.assertTrue(
                            backend._protocol_frames[7]["last_seen"] >
                            suspended_last_seen)
                        self.assertTrue(self._wait_until(
                            lambda: any(
                                row.get("receiver_id") == "esp-a" and
                                not row.get("transport_connected")
                                for row in engine._last_csi_measurements)))
                        status_row = next(
                            row for row in engine._last_csi_measurements
                            if row["receiver_id"] == "esp-a")
                        self.assertFalse(status_row["connected"])
                        self.assertFalse(status_row["transport_connected"])
                        self.assertTrue(status_row["metadata_connected"])
                        self.assertTrue(
                            status_row["administratively_suspended"])
                        self.assertFalse(status_row["measurement_fresh"])
                        self.assertFalse(status_row["detection_eligible"])
                        self.assertTrue(status_row["calibration_ready"])
                        self.assertEqual(
                            status_row["source_context_id"],
                            persisted_identity[3])
                        self.assertIsNone(status_row["value"])
                        self.assertEqual(
                            self._csi_history_count(store),
                            history_before_suspend)
                        self.assertEqual(
                            self._calibration_lifecycle_events(store),
                            initial_events)
                        self.assertEqual(
                            self._stored_csi_calibration(calibration_store),
                            persisted_before)
                        self.assertGreater(len(fetch_calls), fetches_before_suspend)
                        self.assertEqual(reset.call_count, 0)

                        receiver_status = next(
                            row for row in engine.get_snapshot()["receivers"]
                            if row["id"] == "esp-a")["measurements"]["csi"]
                        self.assertTrue(
                            receiver_status["administratively_suspended"])
                        self.assertEqual(
                            receiver_status["communication_status"],
                            "no_recent_communication")
                        self.assertEqual(
                            receiver_status["freshness"], "suspended")
                        self.assertFalse(receiver_status["fresh"])
                        self.assertTrue(receiver_status["calibration_ready"])
                        self.assertEqual(
                            engine._receiver_metadata_view(
                                "esp-a")["metadata_freshness"], "fresh")

                        # A changed signal level during suspension must not be
                        # compared against pre-suspension transient motion.
                        send_options["value_shift"] = 20
                        send_options["phase_offset"] = 1.0
                        send_stop.clear()
                        sender = threading.Thread(
                            target=send_frames, name="test-adr018-resume",
                            daemon=True)
                        sender.start()
                        self.assertTrue(self._wait_until(
                            lambda: any(
                                row.get("transport_connected")
                                for row in engine._last_csi_measurements)))
                        engine.set_access_point_enabled("ap-one", True)
                        self.assertTrue(self._wait_until(
                            lambda: any(
                                row.get("measurement_fresh") and
                                row.get("detection_eligible")
                                for row in engine._last_csi_measurements)))
                        resumed_node = backend._nodes[7]
                        self.assertIs(resumed_node, node)
                        self.assertTrue(resumed_node.calibrated)
                        self.assertEqual(tuple(resumed_node.noise_samples),
                                         initial_noise_samples)
                        self.assertTrue(math.isclose(
                            resumed_node.noise_floor, initial_noise_floor,
                            rel_tol=0.05, abs_tol=1e-6))
                        resumed_row = next(
                            row for row in engine._last_csi_measurements
                            if row.get("measurement_fresh"))
                        self.assertTrue(resumed_row["transport_connected"])
                        self.assertTrue(resumed_row["detection_eligible"])
                        self.assertEqual(
                            resumed_row["source_context_id"],
                            persisted_identity[3])
                        self.assertEqual(
                            engine._receiver_metadata_view(
                                "esp-a")["metadata_freshness"],
                            "fresh")
                        resumed_receiver_status = next(
                            row for row in engine.get_snapshot()["receivers"]
                            if row["id"] == "esp-a")["measurements"]["csi"]
                        self.assertEqual(
                            resumed_receiver_status["communication_status"],
                            "communicating")
                        resumed_events = self._calibration_lifecycle_events(
                            store)
                        self.assertEqual(
                            [kind for kind, _detail in resumed_events
                             if kind in (
                                 "calibration_started",
                                 "calibration_completed")],
                            ["calibration_started", "calibration_completed"])
                        resumed_row = next(
                            row for row in engine._last_csi_measurements
                            if row.get("measurement_fresh"))
                        self.assertLessEqual(
                            resumed_row["value"] or 0.0, 0.01)
                        self.assertGreater(
                            self._csi_history_count(store),
                            history_before_suspend)
                        persisted_after = self._stored_csi_calibration(
                            calibration_store)
                        self.assertEqual(
                            (
                                persisted_after["receiver_id"],
                                persisted_after["bssid"],
                                persisted_after["measurement"],
                                persisted_after["context_id"],
                                persisted_after["algorithm"],
                                persisted_after["algorithm_version"],
                                persisted_after["calibration_context"][
                                    "frame_layout"],
                            ),
                            persisted_identity)
                        self.assertEqual(reset.call_count, 0)

                        history_before_second_suspend = (
                            self._csi_history_count(store))
                        engine.set_access_point_enabled("ap-one", False)
                        self.assertTrue(self._wait_until(
                            lambda: backend.node_configurations[7][
                                "processing_suspended"] is True))
                        time.sleep(0.65)
                        self.assertIs(backend._nodes[7], node)
                        self.assertTrue(backend._nodes[7].calibrated)
                        self.assertEqual(
                            self._csi_history_count(store),
                            history_before_second_suspend)
                        self.assertEqual(reset.call_count, 0)
                        engine.set_access_point_enabled("ap-one", True)
                        self.assertTrue(self._wait_until(
                            lambda: any(
                                row.get("measurement_fresh") and
                                row.get("detection_eligible")
                                for row in engine._last_csi_measurements)))
                        self.assertIs(backend._nodes[7], node)
                        self.assertEqual(
                            self._calibration_lifecycle_events(store),
                            resumed_events)

                        # With the gate open, a real UDP timeout is still a
                        # genuine disconnect and still invalidates the context.
                        send_stop.set()
                        sender.join(timeout=1.0)
                        self.assertTrue(self._wait_until(
                            lambda: engine._receiver_csi_reachable.get(
                                "esp-a") is False, timeout=1.5))
                        self.assertGreater(reset.call_count, 0)
            finally:
                send_stop.set()
                if sender is not None:
                    sender.join(timeout=1.0)
                if engine_started:
                    engine.stop()
                send_socket.close()
                store.close()

    def test_real_udp_engine_disabled_ap_survives_restart_and_resumes_calibration(self):
        with tempfile.TemporaryDirectory() as td:
            (engine, backend, store, calibration_store, ap_store,
             port) = self._isolated_udp_engine(td)
            sender_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sender_stop = threading.Event()
            sender = None
            started = False

            def fetch(_receiver_id, _receiver):
                return {
                    "metadata": {
                        "effective_filter_mac": self.BSSID_A,
                        "channel": 6,
                        "wifi_connected": True,
                    },
                    "reported_fields": [
                        "effective_filter_mac", "channel", "wifi_connected"],
                    "invalid_fields": [],
                }

            def send_frames():
                sequence = 0
                while not sender_stop.is_set():
                    sequence += 1
                    try:
                        sender_socket.sendto(
                            self._frame(sequence=sequence),
                            ("127.0.0.1", port))
                    except OSError:
                        return
                    time.sleep(0.01)

            def stop_first_engine():
                nonlocal started
                sender_stop.set()
                if sender is not None:
                    sender.join(timeout=1.0)
                if started:
                    engine.stop()
                    started = False
                sender_socket.close()
                store.close()

            try:
                with mock.patch.object(
                        engine._receiver_metadata_poller, "_fetch",
                        side_effect=fetch):
                    engine.start()
                    started = True
                    self.assertTrue(self._wait_until(
                        lambda: (
                            engine._receiver_metadata_view(
                                "esp-a")["metadata_freshness"] == "fresh" and
                            bool(engine._receiver_metadata_contexts.get("esp-a")))))
                    sender = threading.Thread(
                        target=send_frames, name="test-adr018-first-run",
                        daemon=True)
                    sender.start()
                    self.assertTrue(self._wait_until(
                        lambda: (
                            backend._nodes.get(7) is not None and
                            backend._nodes[7].calibrated and
                            self._csi_history_count(store) > 0)))
                    first_record = self._stored_csi_calibration(
                        calibration_store)
                    first_events = self._calibration_lifecycle_events(store)
                    first_noise_floor = backend._nodes[7].noise_floor
                    self.assertEqual(
                        [kind for kind, _detail in first_events],
                        ["calibration_started", "calibration_completed"])

                    engine.set_access_point_enabled("ap-one", False)
                    self.assertTrue(self._wait_until(
                        lambda: (
                            backend.node_configurations[7][
                                "processing_suspended"] is True and
                            any(
                                row.get("administratively_suspended")
                                for row in engine._last_csi_measurements))))
                    self.assertTrue(backend._nodes[7].calibrated)
                    self.assertEqual(ap_store.load(), {"ap-one"})
                    history_before_stop = self._csi_history_count(store)
            finally:
                stop_first_engine()

            # A fresh engine/backend reads the persisted AP gate and saved CSI
            # calibration. UDP remains live while administrative processing is
            # suspended; reopening the gate reuses compatible calibration.
            (restarted, restarted_backend, restarted_store,
             restarted_calibration_store, restarted_ap_store,
             restarted_port) = self._isolated_udp_engine(td)
            restarted_sender_socket = socket.socket(
                socket.AF_INET, socket.SOCK_DGRAM)
            restarted_sender_stop = threading.Event()
            restarted_sender = None
            restarted_started = False

            def send_restarted_frames():
                sequence = 1000
                while not restarted_sender_stop.is_set():
                    sequence += 1
                    try:
                        restarted_sender_socket.sendto(
                            self._frame(sequence=sequence),
                            ("127.0.0.1", restarted_port))
                    except OSError:
                        return
                    time.sleep(0.01)

            try:
                self.assertEqual(restarted_ap_store.load(), {"ap-one"})
                self.assertEqual(
                    self._stored_csi_calibration(
                        restarted_calibration_store),
                    first_record)

                with mock.patch.object(
                        restarted._receiver_metadata_poller, "_fetch",
                        side_effect=fetch):
                    restarted.start()
                    restarted_started = True
                    self.assertTrue(self._wait_until(
                        lambda: (
                            restarted._receiver_metadata_view(
                                "esp-a")["metadata_freshness"] == "fresh" and
                            bool(restarted._receiver_metadata_contexts.get(
                                "esp-a")))))
                    self.assertTrue(
                        restarted_backend.node_configurations[7][
                            "processing_suspended"])
                    restarted_sender = threading.Thread(
                        target=send_restarted_frames,
                        name="test-adr018-second-run", daemon=True)
                    restarted_sender.start()
                    self.assertTrue(self._wait_until(
                        lambda: (
                            restarted_backend._protocol_frames.get(7) is not None and
                            any(
                                row.get("administratively_suspended")
                                for row in restarted._last_csi_measurements))))
                    time.sleep(0.15)
                    self.assertEqual(
                        self._csi_history_count(restarted_store),
                        history_before_stop)
                    self.assertEqual(restarted_backend._nodes, {})

                    restarted.set_access_point_enabled("ap-one", True)
                    self.assertTrue(self._wait_until(
                        lambda: (
                            restarted_backend._nodes.get(7) is not None and
                            restarted_backend._nodes[7].calibrated and
                            any(
                                row.get("detection_eligible")
                                for row in restarted._last_csi_measurements))))
                    resumed_record = self._stored_csi_calibration(
                        restarted_calibration_store)
                    self.assertEqual(
                        restarted._receiver_metadata_view(
                            "esp-a")["metadata_freshness"],
                        "fresh")
                    self.assertEqual(
                        resumed_record["context_id"],
                        first_record["context_id"])
                    self.assertEqual(
                        resumed_record["algorithm"],
                        first_record["algorithm"])
                    self.assertTrue(math.isclose(
                        restarted_backend._nodes[7].noise_floor,
                        first_noise_floor,
                        rel_tol=0.05, abs_tol=1e-6))
                    restarted_events = self._calibration_lifecycle_events(
                        restarted_store)
                    self.assertEqual(
                        [kind for kind, _detail in restarted_events],
                        [
                            "calibration_started",
                            "calibration_completed",
                            "calibration_restore_accepted",
                        ])
                    self.assertEqual(
                        [kind for kind, _detail in restarted_events
                         if kind in (
                             "calibration_started", "calibration_completed")],
                        ["calibration_started", "calibration_completed"])
                    self.assertGreater(
                        self._csi_history_count(restarted_store),
                        history_before_stop)
            finally:
                restarted_sender_stop.set()
                if restarted_sender is not None:
                    restarted_sender.join(timeout=1.0)
                if restarted_started:
                    restarted.stop()
                restarted_sender_socket.close()
                restarted_store.close()

    def test_admin_settings_distinguish_missing_valid_and_invalid_files(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "access-points.json")
            store = AccessPointSettingsStore(path)
            self.assertEqual(store.load(), set())
            self.assertEqual(store.load_status, "missing")
            store.save(set())
            self.assertEqual(store.load_status, "valid")
            self.assertEqual(store.load(), set())

            with open(path, "w", encoding="utf-8") as stream:
                stream.write("{ not json")
            self.assertEqual(store.load(), set())
            self.assertEqual(store.load_status, "malformed")
            self.assertTrue(store.has_validated_configuration)
            self.assertIsNotNone(store.load_error)

            invalid_path = os.path.join(td, "invalid-access-points.json")
            with open(invalid_path, "w", encoding="utf-8") as stream:
                stream.write('{"version":7,"disabled_access_points":[]}')
            invalid = AccessPointSettingsStore(invalid_path)
            self.assertEqual(invalid.load(), set())
            self.assertEqual(invalid.load_status, "malformed")
            self.assertFalse(invalid.has_validated_configuration)
            with self.assertRaises(OSError):
                invalid.save({"ap-one"})
            with open(invalid_path, "r", encoding="utf-8") as stream:
                self.assertEqual(
                    stream.read(),
                    '{"version":7,"disabled_access_points":[]}')

            unreadable = AccessPointSettingsStore(
                os.path.join(td, "unreadable.json"))
            original_open = open

            def fail_target(path_arg, *args, **kwargs):
                if path_arg == unreadable.path:
                    raise PermissionError("permission denied")
                return original_open(path_arg, *args, **kwargs)

            with mock.patch("builtins.open", side_effect=fail_target):
                self.assertEqual(unreadable.load(), set())
            self.assertEqual(unreadable.load_status, "unreadable")
            self.assertFalse(unreadable.has_validated_configuration)
            self.assertIsNotNone(unreadable.load_error)

            receiver_path = os.path.join(td, "invalid-receivers.json")
            with open(receiver_path, "w", encoding="utf-8") as stream:
                stream.write('{"disabled_receivers":[null]}')
            receiver_store = ReceiverSettingsStore(receiver_path)
            self.assertEqual(receiver_store.load(), set())
            self.assertEqual(receiver_store.load_status, "malformed")
            self.assertFalse(receiver_store.has_validated_configuration)

            bssid_path = os.path.join(td, "invalid-bssids.json")
            with open(bssid_path, "w", encoding="utf-8") as stream:
                stream.write(
                    '{"disabled_bssids_by_receiver":{"laptop":["bad"]}}')
            bssid_store = BssidSettingsStore(bssid_path)
            self.assertEqual(bssid_store.load_by_receiver(), {})
            self.assertEqual(bssid_store.load_status, "malformed")
            self.assertFalse(bssid_store.has_validated_configuration)

    def test_csi_ap_gate_uses_only_fresh_effective_filter_and_holds_verified_disable(self):
        with tempfile.TemporaryDirectory() as td:
            ap_store = AccessPointSettingsStore(
                os.path.join(td, "access-points.json"))
            ap_store.save({"ap-one"})
            engine = SensingEngine(
                NoRssiBackend(), topology_config=load_topology_from_text(
                    self.TOPOLOGY),
                access_point_settings_store=ap_store)
            state = {
                "status": "fresh",
                "last_success_at": time.time(),
                "last_attempt_at": time.time(),
                "last_error": "",
                "metadata": {"effective_filter_mac": self.BSSID_A},
                "reported_fields": ["effective_filter_mac"],
                "invalid_fields": [],
            }
            engine._receiver_metadata_poller._states["esp-a"] = state
            gate = engine._receiver_effective_source_gate("esp-a")
            self.assertTrue(gate["suspended"])
            self.assertEqual(gate["effective_filter_mac"], self.BSSID_A)

            state.update(status="stale")
            gate = engine._receiver_effective_source_gate("esp-a")
            self.assertTrue(gate["suspended"])
            self.assertEqual(gate["status"], "stale")

            state.update(status="fresh")
            engine._receiver_metadata_transition_pending.add("esp-a")
            gate = engine._receiver_effective_source_gate("esp-a")
            self.assertTrue(gate["suspended"])
            self.assertEqual(gate["status"], "transition_pending")

            engine._receiver_metadata_transition_pending.clear()
            state.update(
                status="fresh",
                metadata={
                    "filter_mac": self.BSSID_A,
                    "effective_filter_mac": "02:00:00:00:00:FF",
                },
                reported_fields=["filter_mac", "effective_filter_mac"],
                invalid_fields=[])
            gate = engine._receiver_effective_source_gate("esp-a")
            self.assertFalse(gate["suspended"])
            self.assertEqual(gate["status"], "unknown")
            self.assertIsNone(gate["access_point_id"])

            state.update(
                metadata={
                    "filter_mac": self.BSSID_A,
                    "effective_filter_mac": None,
                },
                reported_fields=["filter_mac", "effective_filter_mac"])
            gate = engine._receiver_effective_source_gate("esp-a")
            self.assertFalse(gate["suspended"])
            self.assertEqual(gate["status"], "unfiltered")

            state.update(
                metadata={"effective_filter_mac": self.BSSID_A},
                reported_fields=["effective_filter_mac"],
                invalid_fields=[])
            self.assertTrue(
                engine._receiver_effective_source_gate(
                    "esp-a")["suspended"])
            state.update(
                metadata={"effective_filter_mac": self.BSSID_A},
                reported_fields=["effective_filter_mac"],
                invalid_fields=["effective_filter_mac"])
            gate = engine._receiver_effective_source_gate("esp-a")
            self.assertTrue(gate["suspended"])
            self.assertEqual(gate["status"], "invalid")

    def test_sensor_toggles_preserve_receiver_path_calibrations(self):
        class FakeBackend:
            name = "fake"
            description = "fake RSSI"
            quantity = "rssi"

            def set_access_point_inventory(self, _inventory):
                pass

            def close(self):
                pass

        class FakeCsiBackend:
            def __init__(self):
                self.restored = []

            def set_node_configurations(self, *_args):
                pass

            def restore_measurement(self, node_id, noise_floor):
                self.restored.append((node_id, noise_floor))

        with tempfile.TemporaryDirectory() as td:
            settings = SensingSettingsStore(
                os.path.join(td, "sensing-settings.json"))
            settings.save_calibration(
                "laptop", self.BSSID_A, "rssi", -57.0, 1.5)
            settings.save_calibration(
                "esp-a", self.BSSID_A, "csi", 0.2, 0.1)
            settings.save_calibration(
                "esp-a", None, "csi", 0.3, 0.2)
            receiver_store = ReceiverSettingsStore(
                os.path.join(td, "receivers.json"))
            csi_backend = FakeCsiBackend()
            engine = SensingEngine(
                FakeBackend(), topology_config=load_topology_from_text(
                    self.TOPOLOGY),
                csi_backend=csi_backend, control_enabled=True,
                receiver_settings_store=receiver_store,
                sensing_settings_store=settings)

            self.assertIn(self.BSSID_A, engine._rssi_calibrated)
            self.assertIn((7, 0.2), csi_backend.restored)
            self.assertNotIn((7, 0.1), csi_backend.restored)
            paths = {
                (row["receiver_id"], row["bssid"], row["measurement"])
                for row in engine.get_snapshot()["calibration_paths"]
            }
            self.assertEqual(paths, {
                ("laptop", self.BSSID_A, "rssi"),
                ("esp-a", None, "csi"),
            })
            engine.set_receiver_enabled("laptop", False)
            engine.set_receiver_enabled("laptop", True)
            engine.set_receiver_enabled("esp-a", False)
            engine.set_receiver_enabled("esp-a", True)

            self.assertIn(self.BSSID_A, engine._rssi_calibrated)
            self.assertIn((7, 0.2), csi_backend.restored)
            self.assertNotIn((7, 0.1), csi_backend.restored)
            saved = settings.load()["calibrations"]
            self.assertEqual(len(saved), 3)
            self.assertEqual(receiver_store.load(), set())
            restarted_csi = FakeCsiBackend()
            restarted = SensingEngine(
                FakeBackend(), topology_config=load_topology_from_text(
                    self.TOPOLOGY),
                csi_backend=restarted_csi, control_enabled=True,
                receiver_settings_store=receiver_store,
                sensing_settings_store=settings)
            self.assertIn(self.BSSID_A, restarted._rssi_calibrated)
            self.assertIn((7, 0.2), restarted_csi.restored)
            self.assertNotIn((7, 0.1), restarted_csi.restored)

    def test_measurement_toggles_retain_independent_calibration_records(self):
        config = load_topology_from_text(self.TOPOLOGY)
        with tempfile.TemporaryDirectory() as td:
            settings = SensingSettingsStore(
                os.path.join(td, "sensing-settings.json"))
            history = Store(os.path.join(td, "history.db"))
            settings.save_calibration(
                "esp-a", None, "csi", 0.2, 0.1)
            settings.save_calibration(
                "esp-a", None, "rssi", -55.0, 2.0)
            history.log_signal_measurements([{
                "ts": 1000.0,
                "receiver_id": "esp-a",
                "receiver_name": "ESP receiver A",
                "receiver_location": "Hall",
                "signal_type": "csi",
                "value": 0.2,
                "baseline": None,
                "quality": 0.8,
                "metric": "motion_score",
                "unit": "score (0–1)",
                "link_id": "esp-a|receiver-level|csi",
            }], [("esp-a", None, "csi")])
            history_before = history.signal_history(999, 1001)
            engine = SensingEngine(
                NoRssiBackend(), store=history, topology_config=config,
                sensing_settings_store=settings, control_enabled=True)
            try:
                before = settings.load()["calibrations"]
                engine.set_receiver_measurements(
                    "esp-a", rssi_enabled=False, csi_enabled=False)
                self.assertEqual(settings.load()["calibrations"], before)
                self.assertEqual(
                    history.signal_history(999, 1001), history_before)
                self.assertFalse(engine._receiver_rssi_enabled("esp-a"))
                self.assertFalse(engine._receiver_csi_enabled("esp-a"))
                engine.set_receiver_measurements(
                    "esp-a", rssi_enabled=True, csi_enabled=True)
                self.assertEqual(settings.load()["calibrations"], before)
                self.assertEqual(
                    history.signal_history(999, 1001), history_before)
                self.assertTrue(engine._receiver_rssi_enabled("esp-a"))
                self.assertTrue(engine._receiver_csi_enabled("esp-a"))
            finally:
                engine.stop()
                history.close()

    def test_sensor_availability_is_independent_of_detection_mode(self):
        class FakeBackend:
            name = "fake"
            description = "fake RSSI"
            quantity = "rssi"

            def set_access_point_inventory(self, _inventory):
                pass

            def close(self):
                pass

        class FakeCsiBackend:
            def set_node_configurations(self, *_args):
                pass

        cases = (
            ("rssi", "laptop", "rssi"),
            ("csi", "esp-a", "csi"),
            ("hybrid", "laptop", "rssi"),
            ("fallback", "esp-a", "csi"),
        )
        for mode, receiver_id, technology in cases:
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as td:
                engine = SensingEngine(
                    FakeBackend(),
                    topology_config=load_topology_from_text(self.TOPOLOGY),
                    csi_backend=FakeCsiBackend(), control_enabled=True,
                    receiver_settings_store=ReceiverSettingsStore(
                        os.path.join(td, "receivers.json")))
                engine.set_sensing_mode(mode)
                disabled = engine.set_receiver_enabled(receiver_id, False)
                self.assertEqual(disabled["configured_sensing_mode"], mode)
                self.assertFalse(
                    engine._configured_technology_state()[technology])
                self.assertIsNone(disabled["active_technology"])
                link = next(
                    row for row in disabled["sensing_links"]
                    if row["receiver"] == receiver_id)
                self.assertFalse(link["enabled"])
                self.assertTrue(link["configured_enabled"])
                self.assertFalse(link["receiver_enabled"])
                enabled = engine.set_receiver_enabled(receiver_id, True)
                self.assertEqual(enabled["configured_sensing_mode"], mode)
                self.assertTrue(engine._configured_technology_state()[technology])

    def test_disabling_preferred_fallback_sensor_uses_other_enabled_sensor(self):
        class FakeBackend:
            name = "fake"
            description = "fake RSSI"
            quantity = "rssi"

            def set_access_point_inventory(self, _inventory):
                pass

            def close(self):
                pass

        class FakeCsiBackend:
            def set_node_configurations(self, *_args):
                pass

        with tempfile.TemporaryDirectory() as td:
            engine = SensingEngine(
                FakeBackend(),
                topology_config=load_topology_from_text(self.TOPOLOGY),
                csi_backend=FakeCsiBackend(), control_enabled=True,
                receiver_settings_store=ReceiverSettingsStore(
                    os.path.join(td, "receivers.json")))
            engine.snapshot.sensor_health = {
                "rssi": {"connected": True, "calibrated": True},
                "csi": {"connected": True, "calibrated": True},
            }
            engine.set_sensing_mode("fallback", "CSI_FIRST")
            self.assertEqual(engine.get_snapshot()["active_technology"], "csi")

            changed = engine.set_receiver_enabled("esp-a", False)
            configured = engine._configured_technology_state()
            self.assertEqual(changed["configured_sensing_mode"], "fallback")
            self.assertIsNone(changed["active_technology"])
            self.assertFalse(configured["csi"])
            self.assertTrue(configured["rssi"])

            ready = {"rssi": True, "csi": False}
            active, _, _ = engine._resolve_fallback(
                ready, configured, now=10.0)
            self.assertIsNone(active)
            active, _, changed = engine._resolve_fallback(
                ready, configured, now=11.5)
            self.assertEqual(active, "rssi")
            self.assertTrue(changed)

    def test_receiver_and_bssid_toggles_resume_on_next_fresh_read(self):
        class ReadBackend:
            name = "fake"
            description = "fake RSSI"
            quantity = "rssi"

            def __init__(self):
                self.reads = 0

            def set_access_point_inventory(self, _inventory):
                pass

            def read(self):
                self.reads += 1
                return Sample(
                    ts=time.time(),
                    links={TopologyAndCsiTests.BSSID_A: -55.0})

            def close(self):
                pass

        class FakeCsiBackend:
            def set_node_configurations(self, _configurations):
                pass

        backend = ReadBackend()
        engine = SensingEngine(
            backend, topology_config=load_topology_from_text(self.TOPOLOGY),
            rssi_backends={"laptop": backend},
            csi_backend=FakeCsiBackend(), control_enabled=True,
            calibrate_seconds=0)

        sample = engine._route_rssi_sample(backend.read(), "laptop")
        engine._process(sample, calibrating=True)
        self.assertEqual(engine.get_snapshot()["n_links"], 1)

        disabled_receiver = engine.set_receiver_enabled("laptop", False)
        self.assertEqual(disabled_receiver["sensing_mode"], "csi")
        self.assertEqual(disabled_receiver["links"], [])
        enabled_receiver = engine.set_receiver_enabled("laptop", True)
        self.assertEqual(enabled_receiver["sensing_mode"], "hybrid")
        self.assertEqual(engine._rssi_receiver_ids, ["laptop"])

        disabled_bssid = engine.set_bssid_enabled(self.BSSID_A, False)
        self.assertEqual(disabled_bssid["links"], [])
        engine.set_bssid_enabled(self.BSSID_A, True)

        sample = engine._route_rssi_sample(backend.read(), "laptop")
        self.assertIsNotNone(sample)
        engine._process(sample, calibrating=True)
        resumed = engine.get_snapshot()
        self.assertEqual(resumed["n_links"], 1)
        self.assertEqual(resumed["links"][0]["bssid"], self.BSSID_A)
        self.assertGreaterEqual(backend.reads, 2)

    def test_sensing_link_toggle_recreates_rssi_source_and_resumes(self):
        class ReadBackend:
            name = "fake"
            description = "fake RSSI"
            quantity = "rssi"

            def __init__(self):
                self.closed = False

            def set_access_point_inventory(self, _inventory):
                pass

            def read(self):
                return Sample(
                    ts=time.time(),
                    links={TopologyAndCsiTests.BSSID_A: -55.0})

            def close(self):
                self.closed = True

        class FakeCsiBackend:
            def set_node_configurations(self, _configurations):
                pass

        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "topology.yaml")
            self._write(path)
            bssid_store = BssidSettingsStore(
                os.path.join(td, "bssids.json"))
            original = ReadBackend()
            created = []

            def factory(_receiver, _allowlist):
                source = ReadBackend()
                created.append(source)
                return source

            engine = SensingEngine(
                original, topology_config_path=path,
                rssi_backend_factory=factory, csi_backend=FakeCsiBackend(),
                control_enabled=True, calibrate_seconds=0,
                bssid_settings_store=bssid_store)
            engine.set_bssid_enabled(
                TopologyAndCsiTests.BSSID_A, False, "laptop")
            disabled = engine.set_sensing_link_enabled("laptop-rssi", False)
            self.assertEqual(disabled["sensing_mode"], "csi")
            self.assertTrue(original.closed)
            self.assertEqual(engine._receiver_disabled_bssids("laptop"), {
                TopologyAndCsiTests.BSSID_A})

            enabled = engine.set_sensing_link_enabled("laptop-rssi", True)
            self.assertEqual(enabled["sensing_mode"], "hybrid")
            link = next(
                row for row in enabled["sensing_links"]
                if row["id"] == "laptop-rssi")
            self.assertTrue(link["configured_enabled"])
            self.assertTrue(link["receiver_enabled"])
            self.assertTrue(link["enabled"])
            self.assertEqual(len(created), 1)
            self.assertIs(engine.backend, created[0])
            self.assertEqual(engine._receiver_disabled_bssids("laptop"), {
                TopologyAndCsiTests.BSSID_A})
            sample = engine._route_rssi_sample(created[0].read(), "laptop")
            self.assertIsNone(sample)
            engine.set_bssid_enabled(
                TopologyAndCsiTests.BSSID_A, True, "laptop")
            sample = engine._route_rssi_sample(created[0].read(), "laptop")
            engine._process(sample, calibrating=True)
            self.assertEqual(engine.get_snapshot()["n_links"], 1)

    def test_topology_rejects_bad_routes_and_defers_duplicate_runtime_ids(self):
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
        for body in (wrong_receiver, wrong_capability, unknown_field):
            with self.subTest(body=body), tempfile.TemporaryDirectory() as td:
                path = os.path.join(td, "invalid.yaml")
                self._write(path, body)
                with self.assertRaises(ValueError):
                    load_topology(path)
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "duplicate-runtime-id.yaml")
            self._write(path, duplicate_node)
            config = load_topology(path)
            self.assertEqual(
                [receiver.get("node_id") for receiver in config["receivers"]
                 if receiver["type"] == "esp32_csi"],
                [7, 7])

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
            ("esp-a", None, "csi"),
        })

    def test_linux_rssi_score_persists_separately_from_physical_value(self):
        config = load_topology_from_text(self.TOPOLOGY)
        with tempfile.TemporaryDirectory() as td:
            store = Store(os.path.join(td, "linux-score.db"))
            engine = SensingEngine(
                select_backend("simulate"), store=store,
                topology_config=config, calibrate_seconds=0)
            now = time.time()
            sample = Sample(ts=now, links={self.BSSID_A: -55.0})
            try:
                engine._process(
                    sample, calibrating=False, sensing_mode="csi",
                    per_radio_calibration=True, advance_state=False)
                processor = engine.procs[self.BSSID_A]
                self.assertIn(self.BSSID_A, engine._rssi_calibrated)
                self.assertEqual(processor.stats.energy, 0.0)

                processor.stats.energy = 0.37
                second = Sample(
                    ts=now + 1, links={self.BSSID_A: -54.0})
                rows = engine._persist_rssi_signals(second)
                self.assertEqual(rows[0]["value"], -54.0)
                self.assertAlmostEqual(rows[0]["motion_score"], 0.37)
                stale = engine._persist_rssi_signals(
                    Sample(ts=now + 2, links={self.BSSID_A: -53.0}),
                    statuses={self.BSSID_A: {"fresh": False}})
                self.assertIsNone(stale[0]["motion_score"])

                with store._lock:
                    saved = store._conn.execute(
                        "SELECT value,motion_score,metric,unit "
                        "FROM signal_link_samples ORDER BY ts").fetchall()
                self.assertEqual(saved[0], (-55.0, 0.0, "rssi", "dBm"))
                self.assertEqual(saved[1], (-54.0, 0.37, "rssi", "dBm"))
                history = store.signal_history(now - 1, now + 2, points=10)
                self.assertEqual(
                    [row["motion_score"] for row in history], [0.0, 0.37])
                self.assertEqual(
                    [row["min_motion_score"] for row in history], [0.0, 0.37])
                self.assertEqual(
                    [row["value"] for row in history], [-55.0, -54.0])
                invalid_score = {
                    "ts": now + 2, "link_id": f"laptop|{self.BSSID_A}|rssi",
                    "access_point_id": "ap-one", "bssid": self.BSSID_A,
                    "receiver_id": "laptop", "receiver_name": "Linux laptop",
                    "receiver_location": "Example room C", "signal_type": "rssi",
                    "value": -53.0, "motion_score": 1.01, "metric": "rssi",
                    "unit": "dBm",
                }
                self.assertEqual(
                    store.log_signal_measurements(
                        [invalid_score],
                        [("laptop", self.BSSID_A, "rssi")]), 0)
            finally:
                store.close()

    def test_esp32_history_is_persisted_in_every_detection_mode(self):
        config = load_topology_from_text(self.TOPOLOGY)
        with tempfile.TemporaryDirectory() as td:
            store = Store(os.path.join(td, "independent-measurements.db"))
            settings = SensingSettingsStore(
                os.path.join(td, "sensing-settings.json"))
            settings.save_receiver_measurements(
                "esp-a", rssi_enabled=True, csi_enabled=True)
            engine = SensingEngine(
                NoRssiBackend(), store=store, topology_config=config,
                sensing_settings_store=settings, control_enabled=True,
                calibrate_seconds=0)
            base_mono = time.monotonic() - 10.0
            expected_times = []

            for index, mode in enumerate(("rssi", "csi", "hybrid")):
                with self.subTest(mode=mode):
                    engine.set_sensing_mode(mode)
                    sample_time = base_mono + index * 2.0
                    observation = self._observation([
                        self._adr018_measurement(
                            7, sample_time,
                            rssi_dbm=(-55, -60, -58)[index])
                    ])
                    wall_now = time.time()
                    expected_times.append(
                        wall_now + sample_time - time.monotonic())
                    csi_rows = engine._persist_csi_signals(
                        observation, wall_now)
                    rssi_rows = engine._persist_receiver_rssi_signals(
                        observation, wall_now)
                    self.assertEqual(len(csi_rows), 1)
                    self.assertEqual(len(rssi_rows), 1)
                    self.assertEqual(csi_rows[0]["signal_type"], "csi")
                    self.assertEqual(rssi_rows[0]["signal_type"], "rssi")

            with store._lock:
                persisted = store._conn.execute(
                    "SELECT receiver_id,signal_type,COUNT(*) "
                    "FROM signal_link_samples GROUP BY receiver_id,signal_type "
                    "ORDER BY receiver_id,signal_type").fetchall()
                rssi_fields = store._conn.execute(
                    "SELECT ts,rssi_dbm,rssi_baseline_dbm,"
                    "rssi_deviation_db,value FROM signal_link_samples "
                    "WHERE receiver_id='esp-a' AND signal_type='rssi' "
                    "ORDER BY ts").fetchall()
                csi_times = store._conn.execute(
                    "SELECT ts FROM signal_link_samples "
                    "WHERE receiver_id='esp-a' AND signal_type='csi' "
                    "ORDER BY ts").fetchall()
            self.assertEqual(persisted, [
                ("esp-a", "csi", 3),
                ("esp-a", "rssi", 3),
            ])
            for rows in (rssi_fields, csi_times):
                for row, expected in zip(rows, expected_times):
                    self.assertAlmostEqual(row[0], expected, delta=0.1)
            self.assertEqual(len(rssi_fields), 3)
            for _ts, rssi_dbm, baseline, deviation, score in rssi_fields:
                self.assertIsNotNone(baseline)
                self.assertAlmostEqual(deviation, rssi_dbm - baseline)
                self.assertIsNotNone(score)
                self.assertTrue(math.isfinite(score))

            start, end = time.time() - 12, time.time() + 1
            history = store.signal_history(start, end, points=1200)
            history_counts = {}
            for row in history:
                key = (row["receiver_id"], row["signal_type"])
                history_counts[key] = history_counts.get(key, 0) + 1
            self.assertEqual(history_counts, {
                ("esp-a", "csi"): 3,
                ("esp-a", "rssi"): 3,
            })
            for row in history:
                self.assertAlmostEqual(row["motion_score"], row["value"])
            store.close()

    def test_linux_rssi_and_esp32_measurements_persist_in_csi_mode(self):
        config = load_topology_from_text(self.TOPOLOGY)
        with tempfile.TemporaryDirectory() as td:
            store = Store(os.path.join(td, "mixed-receivers.db"))
            settings = SensingSettingsStore(
                os.path.join(td, "sensing-settings.json"))
            settings.save_mode("csi", "CSI_FIRST")
            settings.save_receiver_measurements(
                "esp-a", rssi_enabled=True, csi_enabled=True)
            engine = SensingEngine(
                NoRssiBackend(), store=store, topology_config=config,
                sensing_settings_store=settings, control_enabled=True,
                calibrate_seconds=0)
            wall_now = time.time()
            sample = Sample(
                ts=wall_now, links={self.BSSID_A: -54.0},
                ssids={self.BSSID_A: "AP one"})
            engine._process(
                sample, calibrating=True, publish=False,
                sensing_mode="csi", per_radio_calibration=True)

            observation = self._observation([
                self._adr018_measurement(
                    7, time.monotonic(), rssi_dbm=-57)
            ])
            engine._persist_csi_signals(observation, time.time())
            engine._persist_receiver_rssi_signals(observation, time.time())

            with store._lock:
                counts = store._conn.execute(
                    "SELECT receiver_id,signal_type,COUNT(*) "
                    "FROM signal_link_samples GROUP BY receiver_id,signal_type "
                    "ORDER BY receiver_id,signal_type").fetchall()
            self.assertEqual(counts, [
                ("esp-a", "csi", 1),
                ("esp-a", "rssi", 1),
                ("laptop", "rssi", 1),
            ])
            self.assertEqual(engine._requested_mode(), "csi")
            self.assertTrue(engine._receiver_rssi_enabled("esp-a"))
            self.assertTrue(engine._receiver_csi_enabled("esp-a"))
            store.close()

    def test_history_persistence_does_not_change_detection_output(self):
        config = load_topology_from_text(self.TOPOLOGY)
        with tempfile.TemporaryDirectory() as td:
            store = Store(os.path.join(td, "detection-comparison.db"))
            engines = (
                SensingEngine(
                    NoRssiBackend(), store=store, topology_config=config,
                    calibrate_seconds=0),
                SensingEngine(
                    NoRssiBackend(), topology_config=config,
                    calibrate_seconds=0),
            )
            sample = Sample(
                ts=time.time(),
                links={self.BSSID_A: -55.0, self.BSSID_B: -58.0},
                ssids={self.BSSID_A: "AP one", self.BSSID_B: "AP one"})

            for engine in engines:
                engine._process(
                    sample, calibrating=True, sensing_mode="csi",
                    per_radio_calibration=True)

            snapshots = [engine.get_snapshot() for engine in engines]
            for key in (
                    "energy", "z", "state", "sensing_mode", "mode_status",
                    "active_technology", "calibrating"):
                self.assertEqual(snapshots[0][key], snapshots[1][key])
            store.close()

    def test_multiple_esp_routes_respect_disabled_and_invalid_observations(self):
        config = load_topology_from_text(self.TOPOLOGY)
        config["receivers"].append({
            "id": "esp-b",
            "name": "ESP receiver B",
            "type": "esp32_csi",
            "location": "Example room A",
            "node_id": 8,
            "allowed_sources": ["192.0.2.11/32"],
            "bind_address": "127.0.0.1",
            "port": 5006,
            "calibration_seconds": 0,
        })
        config["sensing_links"].append({
            "id": "esp-b-csi", "receiver": "esp-b",
            "measurement": "csi", "enabled": True,
        })
        config["sensing_links"].append({
            "id": "esp-b-rssi", "receiver": "esp-b",
            "measurement": "rssi", "enabled": True,
        })

        with tempfile.TemporaryDirectory() as td:
            store = Store(os.path.join(td, "multiple-esp.db"))
            settings = SensingSettingsStore(
                os.path.join(td, "multiple-esp-settings.json"))
            settings.save_receiver_measurements(
                "esp-a", rssi_enabled=True, csi_enabled=True)
            settings.save_receiver_measurements(
                "esp-b", rssi_enabled=True, csi_enabled=True)
            base_mono = time.monotonic() - 10
            active_engine = SensingEngine(
                NoRssiBackend(), store=store, topology_config=config,
                sensing_settings_store=settings, calibrate_seconds=0)
            observation = self._observation([
                self._adr018_measurement(7, base_mono, rssi_dbm=-55),
                self._adr018_measurement(8, base_mono, rssi_dbm=-62),
                self._adr018_measurement(7, base_mono, rssi_dbm=-55),
                self._adr018_measurement(8, base_mono, rssi_dbm=-62),
            ])
            active_engine._persist_csi_signals(observation, time.time())
            active_engine._persist_receiver_rssi_signals(
                observation, time.time())

            with store._lock:
                initial_counts = store._conn.execute(
                    "SELECT receiver_id,signal_type,COUNT(*) "
                    "FROM signal_link_samples GROUP BY receiver_id,signal_type "
                    "ORDER BY receiver_id,signal_type").fetchall()
            self.assertEqual(initial_counts, [
                ("esp-a", "csi", 1),
                ("esp-a", "rssi", 1),
                ("esp-b", "csi", 1),
                ("esp-b", "rssi", 1),
            ])
            unavailable_observation = self._observation([
                self._adr018_measurement(
                    7, base_mono + 1.0, rssi_dbm=-55, fresh=False),
                self._adr018_measurement(
                    8, base_mono + 1.0, rssi_dbm=-62, connected=False),
            ])
            active_engine._persist_csi_signals(
                unavailable_observation, time.time())
            active_engine._persist_receiver_rssi_signals(
                unavailable_observation, time.time())
            with store._lock:
                unchanged_counts = store._conn.execute(
                    "SELECT receiver_id,signal_type,COUNT(*) "
                    "FROM signal_link_samples GROUP BY receiver_id,signal_type "
                    "ORDER BY receiver_id,signal_type").fetchall()
            self.assertEqual(unchanged_counts, initial_counts)

            self.assertEqual(
                {row["link_id"] for row in
                 active_engine._persist_receiver_rssi_signals(
                     self._observation([
                         self._adr018_measurement(
                             7, base_mono, rssi_dbm=-55),
                         self._adr018_measurement(
                             8, base_mono, rssi_dbm=-62),
                     ]), time.time())},
                {"esp-a|receiver-level|rssi", "esp-b|receiver-level|rssi"})
            with store._lock:
                deduplicated_count = store._conn.execute(
                    "SELECT COUNT(*) FROM signal_link_samples "
                    "WHERE signal_type='rssi'").fetchone()[0]
            self.assertEqual(deduplicated_count, 2)

            receiver_settings = ReceiverSettingsStore(
                os.path.join(td, "disabled-receivers.json"))
            receiver_settings.save({"esp-b"})
            disabled_engine = SensingEngine(
                NoRssiBackend(), store=store, topology_config=config,
                receiver_settings_store=receiver_settings,
                sensing_settings_store=settings,
                calibrate_seconds=0)
            next_time = base_mono + 2.0
            disabled_observation = self._observation([
                self._adr018_measurement(7, next_time, rssi_dbm=-56),
                self._adr018_measurement(8, next_time, rssi_dbm=-61),
            ])
            disabled_engine._persist_csi_signals(
                disabled_observation, time.time())
            disabled_engine._persist_receiver_rssi_signals(
                disabled_observation, time.time())
            self.assertFalse(disabled_engine._receiver_csi_enabled("esp-b"))
            self.assertFalse(disabled_engine._receiver_rssi_enabled("esp-b"))

            invalid_observation = self._observation([
                self._adr018_measurement(
                    7, next_time + 2, rssi_dbm=-130),
                self._adr018_measurement(
                    8, next_time + 2, rssi_dbm=-60,
                    connected=False),
                self._adr018_measurement(
                    7, None, rssi_dbm=None, sample_age=None),
                self._adr018_measurement(
                    7, next_time + 4, rssi_dbm=-57, fresh=False),
                self._adr018_measurement(
                    7, "invalid-timestamp", rssi_dbm=-57),
            ])
            disabled_engine._persist_csi_signals(
                invalid_observation, time.time())
            disabled_engine._persist_receiver_rssi_signals(
                invalid_observation, time.time())
            with store._lock:
                final_counts = store._conn.execute(
                    "SELECT receiver_id,signal_type,COUNT(*) "
                    "FROM signal_link_samples GROUP BY receiver_id,signal_type "
                    "ORDER BY receiver_id,signal_type").fetchall()
            self.assertEqual(final_counts, [
                ("esp-a", "csi", 3),
                ("esp-a", "rssi", 2),
                ("esp-b", "csi", 1),
                ("esp-b", "rssi", 1),
            ])
            store.close()

    def test_rssi_measurements_expose_current_calibration_and_band_status(self):
        config = load_topology_from_text(self.TOPOLOGY)
        engine = SensingEngine(
            LinuxBackend(access_points=topology_capture_allowlist(config)),
            calibrate_seconds=30, topology_config=config)
        engine._process(Sample(
            ts=time.time(), links={self.BSSID_A: -55.0},
            physical_aps={self.BSSID_A: "AP one"},
            bands={self.BSSID_A: "2.4 GHz"},
            frequencies_mhz={self.BSSID_A: 2437}), calibrating=True,
            per_radio_calibration=True)
        measurement = engine.get_snapshot()["sensing_measurements"][0]
        self.assertEqual(measurement["bssid"], self.BSSID_A)
        self.assertEqual(measurement["band"], "2.4 GHz")
        self.assertEqual(measurement["frequency_mhz"], 2437)
        self.assertTrue(measurement["connected"])
        self.assertTrue(measurement["fresh"])
        self.assertFalse(measurement["calibrated"])

    def test_rssi_measurement_becomes_stale_when_observation_disappears(self):
        config = load_topology_from_text(self.TOPOLOGY)
        engine = SensingEngine(
            LinuxBackend(access_points=topology_capture_allowlist(config)),
            topology_config=config)
        observed_at = time.time()
        engine._last_rssi_measurements = [{
            "ts": observed_at,
            "bssid": self.BSSID_A,
            "signal_type": "rssi",
            "fresh": True,
            "freshness": "fresh",
            "sample_age": 0.0,
        }]

        with mock.patch("ravenscope.engine.time.time",
                        return_value=observed_at + 4.0):
            measurement = engine.get_snapshot()["sensing_measurements"][0]

        self.assertEqual(measurement["freshness"], "stale")
        self.assertFalse(measurement["fresh"])
        self.assertGreater(measurement["sample_age"], 3.0)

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
                self.assertFalse(engine.get_snapshot()["links"][0]["fresh"])

                fresh_ts = time.time() - 0.01
                fresh = sample(fresh_ts)  # same RSSI, newer source timestamp
                with mock.patch.object(
                        engine.room, "update",
                        wraps=engine.room.update) as state_update:
                    engine._process(fresh, calibrating=False,
                                    per_radio_calibration=True)
                    self.assertEqual(state_update.call_count, 1)
                self.assertTrue(engine.get_snapshot()["links"][0]["fresh"])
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
                    ap_locations={self.BSSID_A: "Example room C"},
                    bands={self.BSSID_A: "5 GHz"}), calibrating=True)
                processor = engine.procs[self.BSSID_A]
                processor.noise_floor = 1.75
                count_before = store.signal_bounds()
                self._write(path, self.TOPOLOGY.replace("location: Example room C", "location: Example area"))
                self.assertTrue(engine.reload_topology_config())
                self.assertIs(engine.procs[self.BSSID_A], processor)
                self.assertEqual(processor.stats.location, "Example area")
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
            linux_topology = linux_topology.replace(
                "  - id: esp-rssi\n"
                "    receiver: esp-a\n"
                "    measurement: rssi\n"
                "    enabled: true\n", "")
            self._write(path, linux_topology)
            with mock.patch("ravenscope.cli.select_backend",
                            side_effect=RuntimeError("stop")) as select:
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    self.assertEqual(cli_main(["--config", path]), 2)
            self.assertEqual(select.call_args.kwargs["access_points"], {
                "AP one": {
                    "id": "ap-one", "location": "Example room C",
                    "bssids": (self.BSSID_A, self.BSSID_B),
                },
            })

    def test_cli_does_not_bind_disabled_csi_receivers(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "topology.yaml")
            disabled_topology = self.TOPOLOGY.replace(
                "    measurement: csi\n    enabled: true\n",
                "    measurement: csi\n    enabled: false\n", 1)
            disabled_topology = disabled_topology.replace(
                "  - id: esp-rssi\n"
                "    receiver: esp-a\n"
                "    measurement: rssi\n"
                "    enabled: true\n",
                "  - id: esp-rssi\n"
                "    receiver: esp-a\n"
                "    measurement: rssi\n"
                "    enabled: false\n")
            self._write(path, disabled_topology)

            class FakeRssiBackend:
                name = "fake-rssi"
                description = "test receiver"
                quantity = "rssi"

                def close(self):
                    pass

            class FakeEngine:
                def __init__(self, **_kwargs):
                    pass

                def start(self):
                    pass

                def stop(self):
                    pass

            with (
                mock.patch("ravenscope.cli.select_backend",
                           return_value=FakeRssiBackend()),
                mock.patch("ravenscope.cli.CsiUdpBackend") as csi_backend,
                mock.patch("ravenscope.cli.SensingEngine", FakeEngine),
                mock.patch("ravenscope.cli.make_server",
                           side_effect=OSError(errno.EADDRINUSE, "busy")),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(cli_main([
                    "--config", path, "--no-store", "--no-browser"]), 2)
            csi_backend.assert_not_called()

    def test_adr018_parser_preserves_receiver_level_frame(self):
        raw = self._frame()
        parsed = CsiUdpBackend.parse_frame(raw)
        self.assertEqual(parsed.node_id, 7)
        self.assertEqual(parsed.frequency_mhz, 2437)
        self.assertEqual(parsed.rssi_dbm, -45)
        self.assertEqual(parsed.noise_floor_dbm, -95)
        self.assertEqual(parsed.ppdu_type, 0)
        self.assertEqual(len(parsed.amplitudes), 32)
        self.assertEqual(parsed.iq_pairs[0], (20, -12))
        self.assertEqual(len(parsed.iq_pairs), 32)
        for rssi_dbm in (-127, -62, 0):
            with self.subTest(rssi_dbm=rssi_dbm):
                packet = bytearray(raw)
                struct.pack_into("<b", packet, 16, rssi_dbm)
                parsed = CsiUdpBackend.parse_frame(bytes(packet))
                self.assertEqual(parsed.rssi_dbm, rssi_dbm)
                self.assertEqual(len(parsed.iq_pairs), 32)
        for invalid_rssi in (-128, 1):
            with self.subTest(invalid_rssi=invalid_rssi):
                packet = bytearray(raw)
                struct.pack_into("<b", packet, 16, invalid_rssi)
                with self.assertRaisesRegex(ValueError, "signal metadata"):
                    CsiUdpBackend.parse_frame(bytes(packet))
        with self.assertRaisesRegex(ValueError, "size"):
            CsiUdpBackend.parse_frame(raw[:-1])
        invalid_frequency = bytearray(raw)
        struct.pack_into("<I", invalid_frequency, 8, 100)
        with self.assertRaisesRegex(ValueError, "frequency"):
            CsiUdpBackend.parse_frame(bytes(invalid_frequency))

    def test_source_mac_diagnostic_parser_and_receiver_allowlist(self):
        header = struct.pack("<4sBBBBI", b"RSMD", 1, 7, 2, 0, 3)
        first = struct.pack("<6sI", bytes.fromhex("001122334455"), 120)
        second = struct.pack("<6sI", bytes.fromhex("AABBCCDDEEFF"), 8)
        packet = header + first + second
        parsed = CsiUdpBackend.parse_source_mac_diagnostic(packet)
        self.assertEqual(parsed, {
            "node_id": 7,
            "untracked_callbacks": 3,
            "sources": [
                {"mac": "00:11:22:33:44:55", "callbacks": 120},
                {"mac": "AA:BB:CC:DD:EE:FF", "callbacks": 8},
            ],
        })
        with self.assertRaisesRegex(ValueError, "size"):
            CsiUdpBackend.parse_source_mac_diagnostic(packet[:-1])
        duplicate = header + first + first
        with self.assertRaisesRegex(ValueError, "duplicate"):
            CsiUdpBackend.parse_source_mac_diagnostic(duplicate)

        class FakeSocket:
            def __init__(self):
                self.pending = []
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

        fake_socket = FakeSocket()
        with mock.patch(
                "ravenscope.capture.csi.socket.socket",
                return_value=fake_socket):
            backend = CsiUdpBackend(node_configurations={7: {
                "allowed_sources": ["192.0.2.10/32"],
                "calibration_seconds": 0,
            }}, port=5005)
        fake_socket.pending.extend([
            (packet, ("192.0.2.10", 5005)),
            (packet, ("192.0.2.11", 5005)),
            (packet[:-1], ("192.0.2.10", 5005)),
        ])
        observation = backend.read()
        self.assertEqual(observation.source_mac_diagnostic_packets, 3)
        self.assertEqual(observation.malformed_source_mac_diagnostics, 1)
        self.assertEqual(observation.rejected_source_mac_diagnostics, 1)
        self.assertEqual(
            observation.source_mac_diagnostics[7]["untracked_callbacks"], 3)
        self.assertEqual(
            observation.source_mac_diagnostics[7]["sources"][0]["callbacks"],
            120)
        self.assertEqual(observation.unsupported_datagrams, 0)
        backend.close()

    def test_csi_iq_capture_preserves_pairs_and_quiet_movement_labels(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "csi-iq.jsonl")
            monotonic = [0.0]
            capture = CsiIqCapture(
                path, quiet_seconds=1, movement_seconds=1,
                monotonic_clock=lambda: monotonic[0],
                wall_clock=lambda: 100 + monotonic[0])
            quiet = CsiUdpBackend.parse_frame(
                self._frame(sequence=10, flags=0x20))
            movement = CsiUdpBackend.parse_frame(
                self._frame(sequence=11, flags=0x20, phase_offset=0.4))

            self.assertTrue(capture.record(quiet))
            monotonic[0] = 1.0
            self.assertTrue(capture.record(movement))
            monotonic[0] = 2.0
            self.assertFalse(capture.record(movement))

            with open(path, encoding="utf-8") as stream:
                records = [json.loads(line) for line in stream]
            self.assertEqual(records[0]["format"], "ravenscope-csi-iq-jsonl")
            self.assertEqual(
                [row["label"] for row in records if row["type"] == "frame"],
                ["quiet", "movement"])
            self.assertEqual(
                records[1]["iq_pairs"], [list(pair) for pair in quiet.iq_pairs])
            self.assertEqual(
                records[2]["iq_pairs"],
                [list(pair) for pair in movement.iq_pairs])
            self.assertTrue(records[-1]["complete"])
            self.assertEqual(records[-1]["frames"], 2)
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)

    def test_csi_iq_capture_stops_at_byte_and_free_space_caps(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "bounded-iq.jsonl")
            monotonic = [0.0]
            capture = CsiIqCapture(
                path, quiet_seconds=20, movement_seconds=20,
                monotonic_clock=lambda: monotonic[0],
                max_bytes=1400, min_free_bytes=0)
            frame = CsiUdpBackend.parse_frame(self._frame(sequence=1))
            for sequence in range(1, 10):
                frame = CsiUdpBackend.parse_frame(
                    self._frame(sequence=sequence))
                if not capture.record(frame):
                    break
            self.assertTrue(capture.closed)
            self.assertLessEqual(os.path.getsize(path), 1400)
            with open(path, encoding="utf-8") as stream:
                records = [json.loads(line) for line in stream]
            self.assertEqual(records[-1]["type"], "capture_end")
            self.assertEqual(
                records[-1]["stop_reason"], "maximum_bytes_reached")
            self.assertFalse(records[-1]["complete"])

            free_bytes = [10**9]
            free_path = os.path.join(td, "low-free-space.jsonl")
            low_space_capture = CsiIqCapture(
                free_path, quiet_seconds=20, movement_seconds=20,
                monotonic_clock=lambda: monotonic[0],
                min_free_bytes=1024, free_space_check_interval=0,
                disk_usage=lambda _path: type(
                    "DiskUsage", (), {"free": free_bytes[0]})())
            free_bytes[0] = 0
            self.assertFalse(low_space_capture.record(frame))
            with open(free_path, encoding="utf-8") as stream:
                low_space_records = [json.loads(line) for line in stream]
            self.assertEqual(
                low_space_records[-1]["stop_reason"],
                "minimum_free_space_reached")

    def test_csi_replay_resets_calibration_on_stale_sequence_restart(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "reboot.jsonl")
            records = [{
                "type": "capture",
                "format": "ravenscope-csi-iq-jsonl",
                "version": 1,
                "quiet_seconds": 10,
                "movement_seconds": 10,
                "stale_after_seconds": 2.5,
            }]
            for index, sequence in enumerate((100, 101, 102, 103, 104, 105)):
                records.append({
                    "type": "frame", "label": "quiet",
                    "elapsed_seconds": index * 0.1,
                    "node_id": 7, "sequence": sequence,
                    "antennas": 1, "subcarriers": 32,
                    "frequency_mhz": 2437, "rssi_dbm": -45,
                    "noise_floor_dbm": -95, "ppdu_type": 0, "flags": 0,
                    "iq_pairs": [
                        [20 + (slot % 7), -12 + (slot % 5)]
                        for slot in range(32)
                    ],
                })
            for index, sequence in enumerate((1, 2)):
                records.append({
                    "type": "frame", "label": "quiet",
                    "elapsed_seconds": 3.2 + index * 0.1,
                    "node_id": 7, "sequence": sequence,
                    "antennas": 1, "subcarriers": 32,
                    "frequency_mhz": 2437, "rssi_dbm": -45,
                    "noise_floor_dbm": -95, "ppdu_type": 0, "flags": 0,
                    "iq_pairs": [
                        [20 + (slot % 7), -12 + (slot % 5)]
                        for slot in range(32)
                    ],
                })
            for sequence, elapsed in ((106, 6.5), (1, 6.6), (107, 6.7)):
                records.append({
                    "type": "frame", "label": "quiet",
                    "elapsed_seconds": elapsed,
                    "node_id": 7, "sequence": sequence,
                    "antennas": 1, "subcarriers": 32,
                    "frequency_mhz": 2437, "rssi_dbm": -45,
                    "noise_floor_dbm": -95, "ppdu_type": 0, "flags": 0,
                    "iq_pairs": [
                        [20 + (slot % 7), -12 + (slot % 5)]
                        for slot in range(32)
                    ],
                })
            with open(path, "w", encoding="utf-8") as stream:
                for record in records:
                    stream.write(json.dumps(record) + "\n")

            report = compare_capture(path, ravenscope_calibration_seconds=0)
            node = report["nodes"]["7"]
            self.assertEqual(node["sequence_restart_events"], 1)
            self.assertEqual(node["sequence_rejected_frames"], 1)
            self.assertEqual(node["sequence_gap_events"], 1)
            self.assertEqual(node["sequence_missing_frames"], 103)
            self.assertEqual(node["frames"], 10)
            # Calibration from the first boot is not reused by the restart.
            self.assertEqual(
                node["by_phase"]["quiet"]["ravenscope"]["motion_score"]["count"],
                1)

    def test_ruview_reference_uses_raw_phase_energy_and_native_presence(self):
        processor = RuViewReferenceProcessor(
            top_k_count=8, presence_threshold=0.1)
        for sequence in range(16):
            frame = CsiUdpBackend.parse_frame(self._frame(
                sequence=sequence + 1, phase_offset=sequence * 0.65))
            processor.push(frame)

        self.assertEqual(len(processor.top_k_indices), 8)
        self.assertIsNotNone(processor.primary_subcarrier)
        self.assertEqual(processor.phase_window_count, 16)
        self.assertGreater(processor.motion_energy, 0.1)
        self.assertTrue(processor.presence_detected)
        self.assertTrue(processor.calibrated)
        self.assertGreaterEqual(processor.motion_score, 0.28)

    def test_ruview_reference_auto_threshold_uses_1200_samples(self):
        processor = RuViewReferenceProcessor()
        frame = CsiUdpBackend.parse_frame(self._frame())
        for _ in range(1199):
            processor.push(frame)
        self.assertFalse(processor.baseline_calibrated)
        self.assertEqual(processor.calibration_frames_remaining, 1)
        processor.push(frame)
        self.assertTrue(processor.baseline_calibrated)
        self.assertEqual(processor.calibration_count, 1200)
        self.assertGreaterEqual(processor.presence_threshold, 0.01)

    def test_topology_round_trips_per_receiver_csi_algorithm_settings(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "topology.yaml")
            self._write(path)
            config = load_topology(path)
            receiver = config["receivers"][1]
            receiver["csi_algorithm"] = "ruview_reference"
            receiver["ruview_top_k"] = 6
            receiver["ruview_presence_threshold"] = 0.125
            receiver["ruview_max_subcarriers"] = 256
            save_topology(path, config)

            saved = load_topology(path)["receivers"][1]
            self.assertEqual(saved["csi_algorithm"], "ruview_reference")
            self.assertEqual(saved["ruview_top_k"], 6)
            self.assertEqual(saved["ruview_presence_threshold"], 0.125)
            self.assertEqual(saved["ruview_max_subcarriers"], 256)

    def test_dashboard_algorithm_change_updates_one_receiver_topology(self):
        class FakeCsiBackend:
            def __init__(self):
                self.configurations = {}
                self.restore_calls = []

            def set_node_configurations(self, configurations):
                self.configurations = configurations

            def restore_measurement(self, node_id, noise_floor):
                self.restore_calls.append((node_id, noise_floor))

        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "topology.yaml")
            body = self.TOPOLOGY.replace(
                "sensing_links:\n",
                "  - id: esp-b\n"
                "    name: ESP receiver B\n"
                "    type: esp32_csi\n"
                "    location: Example room A\n"
                "    node_id: 8\n"
                "    allowed_sources:\n"
                '      - "192.0.2.11/32"\n'
                '    bind_address: "0.0.0.0"\n'
                "    port: 5005\n"
                "    calibration_seconds: 0\n"
                "sensing_links:\n")
            body = body.replace(
                "  - id: esp-csi\n"
                "    receiver: esp-a\n"
                "    measurement: csi\n"
                "    enabled: true\n",
                "  - id: esp-csi\n"
                "    receiver: esp-a\n"
                "    measurement: csi\n"
                "    enabled: true\n"
                "  - id: esp-csi-b\n"
                "    receiver: esp-b\n"
                "    measurement: csi\n"
                "    enabled: true\n")
            self._write(path, body)
            csi = FakeCsiBackend()
            engine = SensingEngine(
                NoRssiBackend(), csi_backend=csi,
                topology_config_path=path, control_enabled=True)
            initial_mode = engine.get_snapshot()["sensing_mode"]

            snapshot = engine.set_csi_algorithm(
                "esp-a", "ruview_reference")

            self.assertEqual(
                load_topology(path)["receivers"][1]["csi_algorithm"],
                "ruview_reference")
            self.assertEqual(
                csi.configurations[7]["algorithm"], "ruview_reference")
            self.assertEqual(csi.configurations[8]["algorithm"], "ravenscope")
            self.assertEqual(
                next(row for row in snapshot["receivers"]
                     if row["id"] == "esp-a")["csi_algorithm"],
                "ruview_reference")
            self.assertEqual(snapshot["sensing_mode"], initial_mode)
            self.assertEqual(csi.restore_calls, [])

    def test_csi_replay_compares_the_same_quiet_and_movement_frames(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "comparison.jsonl")
            with open(path, "w", encoding="utf-8") as stream:
                stream.write(json.dumps({
                    "type": "capture",
                    "format": "ravenscope-csi-iq-jsonl",
                    "version": 1,
                    "quiet_seconds": 60,
                    "movement_seconds": 1,
                }) + "\n")
                sequence = 0
                for index in range(1200):
                    sequence += 1
                    frame = CsiUdpBackend.parse_frame(
                        self._frame(sequence=sequence))
                    stream.write(json.dumps({
                        "type": "frame",
                        "elapsed_seconds": index * 0.05,
                        "label": "quiet",
                        "node_id": frame.node_id,
                        "sequence": frame.sequence,
                        "antennas": frame.antennas,
                        "subcarriers": frame.subcarriers,
                        "frequency_mhz": frame.frequency_mhz,
                        "rssi_dbm": frame.rssi_dbm,
                        "noise_floor_dbm": frame.noise_floor_dbm,
                        "ppdu_type": frame.ppdu_type,
                        "flags": frame.flags,
                        "iq_pairs": frame.iq_pairs,
                    }) + "\n")
                for index in range(20):
                    sequence += 1
                    frame = CsiUdpBackend.parse_frame(self._frame(
                        sequence=sequence, phase_offset=(index + 1) * 0.55))
                    stream.write(json.dumps({
                        "type": "frame",
                        "elapsed_seconds": 60 + index * 0.05,
                        "label": "movement",
                        "node_id": frame.node_id,
                        "sequence": frame.sequence,
                        "antennas": frame.antennas,
                        "subcarriers": frame.subcarriers,
                        "frequency_mhz": frame.frequency_mhz,
                        "rssi_dbm": frame.rssi_dbm,
                        "noise_floor_dbm": frame.noise_floor_dbm,
                        "ppdu_type": frame.ppdu_type,
                        "flags": frame.flags,
                        "iq_pairs": frame.iq_pairs,
                    }) + "\n")
                stream.write(json.dumps({
                    "type": "capture_end", "complete": True, "frames": 1220,
                }) + "\n")

            report = compare_capture(path)
            node = report["nodes"]["7"]
            self.assertEqual(node["frames"], 1220)
            self.assertTrue(node["ruview_adaptive_baseline_calibrated"])
            self.assertEqual(node["by_phase"]["quiet"]["frames"], 1200)
            self.assertEqual(node["by_phase"]["movement"]["frames"], 20)
            self.assertIn(
                "raw_motion_energy",
                node["by_phase"]["movement"]["ruview_reference"])
            self.assertIsNotNone(
                node["evaluation"]["ruview_reference"][
                    "detection_latency_seconds"])

    def test_csi_targeted_recalibration_resets_one_receiver(self):
        backend = CsiUdpBackend.__new__(CsiUdpBackend)
        backend._nodes = {
            7: object(),
            8: object(),
        }
        backend._fresh_measurement_keys = set(backend._nodes)

        backend.reset_measurement(7)

        self.assertEqual(set(backend._nodes), {8})
        self.assertEqual(backend._fresh_measurement_keys, set(backend._nodes))

    def test_csi_receiver_validates_node_source_and_receiver_only_frames(self):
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
            }})
        frame = self._frame()
        fake_socket.pending.extend([
            (frame, ("192.0.2.11", 5005)),
            (self._frame(node_id=8), ("192.0.2.10", 5005)),
        ])
        for sequence in range(1, 7):
            fake_socket.pending.append((
                self._frame(sequence=sequence),
                ("192.0.2.10", 5005)))
        fake_socket.pending.extend([
            (self._frame(sequence=6), ("192.0.2.10", 5005)),
            (frame[:20], ("192.0.2.10", 5005)),
            (bytes.fromhex("10a111c5") + bytes(28), ("192.0.2.10", 5005)),
        ])
        observation = backend.read()
        self.assertEqual(observation.accepted_frames, 6)
        self.assertEqual(observation.datagrams_received, 11)
        self.assertEqual(observation.protocol_valid_frames, 9)
        self.assertEqual(observation.malformed_csi_datagrams, 1)
        self.assertEqual(observation.unsupported_datagrams, 1)
        self.assertEqual(observation.rejected_frames, {
            "node_id": 1,
            "source_ip": 1,
            "sequence": 1,
        })
        self.assertTrue(observation.connected)
        self.assertTrue(observation.calibrated)
        receiver = next(
            row for row in observation.measurements if row["node_id"] == 7)
        self.assertEqual(receiver["protocol"], "ADR-018")
        self.assertEqual(receiver["attribution_level"], "receiver")
        self.assertEqual(receiver["frequency_mhz"], 2437)
        self.assertEqual(receiver["rssi_dbm"], -45)
        self.assertNotIn("bssid", receiver)
        backend.reset_measurement(7)
        fake_socket.pending.extend((
            self._frame(sequence=sequence),
            ("192.0.2.10", 5005))
            for sequence in range(7, 13))
        observation = backend.read()
        receiver = next(
            row for row in observation.measurements if row["node_id"] == 7)
        self.assertTrue(receiver["fresh"])
        self.assertTrue(receiver["calibrated"])
        last_sequences = dict(backend._last_sequences)
        backend.reset_calibration()
        self.assertEqual(backend._nodes, {})
        self.assertEqual(backend._last_sequences, last_sequences)
        reset = backend.read()
        self.assertTrue(reset.connected)
        self.assertFalse(reset.measurement_fresh)
        self.assertEqual(reset.node_count, 0)
        backend.close()

    def test_rssi_only_receiver_keeps_validated_adr018_without_csi_processor(self):
        class FakeSocket:
            def __init__(self):
                self.pending = []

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

        fake_socket = FakeSocket()
        with mock.patch(
                "ravenscope.capture.csi.socket.socket",
                return_value=fake_socket):
            backend = CsiUdpBackend(node_configurations={7: {
                "allowed_sources": ["192.0.2.10/32"],
                "calibration_seconds": 0,
                "csi_enabled": False,
                "rssi_enabled": True,
            }}, port=5005)
        fake_socket.pending.append((
            self._frame(sequence=1), ("192.0.2.10", 5005)))

        observation = backend.read()

        self.assertEqual(observation.accepted_frames, 1)
        self.assertEqual(backend._nodes, {})
        receiver = next(
            row for row in observation.measurements if row["node_id"] == 7)
        self.assertTrue(receiver["connected"])
        self.assertFalse(receiver["calibrated"])
        self.assertFalse(receiver["csi_processing_enabled"])
        self.assertEqual(receiver["rssi_dbm"], -45)
        backend.close()

    def test_csi_gap_preserves_calibration_unless_sequence_restarts(self):
        class FakeSocket:
            def __init__(self):
                self.pending = []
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

        fake_socket = FakeSocket()
        with mock.patch(
                "ravenscope.capture.csi.socket.socket",
                return_value=fake_socket):
            backend = CsiUdpBackend(node_configurations={7: {
                "allowed_sources": ["192.0.2.10/32"],
                "calibration_seconds": 0,
            }}, port=5005, stale_after=2.5)

        fake_socket.pending.extend(
            (self._frame(sequence=sequence), ("192.0.2.10", 5005))
            for sequence in range(1, 11))
        observation = backend.read()
        self.assertTrue(observation.calibrated)
        calibrated_node = backend._nodes[7]

        # A long packet gap followed by a forward sequence is not a reboot.
        backend._last_sequence_at[7] = (
            time.monotonic() - backend.stale_after - 1.0)
        fake_socket.pending.append((
            self._frame(sequence=11), ("192.0.2.10", 5005)))
        observation = backend.read()
        self.assertIs(backend._nodes[7], calibrated_node)
        self.assertTrue(observation.calibrated)

        # A stale node that resumes from an earlier sequence did reboot.
        backend._last_sequences[7] = 100
        backend._last_sequence_at[7] = (
            time.monotonic() - backend.stale_after - 1.0)
        fake_socket.pending.append((
            self._frame(sequence=1), ("192.0.2.10", 5005)))
        observation = backend.read()
        self.assertIsNot(backend._nodes[7], calibrated_node)
        self.assertFalse(observation.calibrated)
        backend.close()

    def test_csi_reports_delta_saturation_and_per_frame_frequency_changes(self):
        class FakeSocket:
            def __init__(self):
                self.pending = []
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

        fake_socket = FakeSocket()
        with mock.patch(
                "ravenscope.capture.csi.socket.socket",
                return_value=fake_socket):
            backend = CsiUdpBackend(node_configurations={7: {
                "allowed_sources": ["192.0.2.10/32"],
                "calibration_seconds": 0,
            }}, port=5005)

        fake_socket.pending.extend(
            (self._frame(sequence=sequence, frequency_mhz=2437),
             ("192.0.2.10", 5005))
            for sequence in range(1, 11))
        observation = backend.read()
        self.assertTrue(observation.calibrated)

        # Record the last processed frame even when the poll drains a batch.
        fake_socket.pending.append((
            self._frame(
                sequence=13, flags=0x01, ppdu_type=2,
                frequency_mhz=2462, value_shift=20),
            ("192.0.2.10", 5005)))
        observation = backend.read()
        node = observation.measurements[0]
        self.assertEqual(node["frequency_mhz"], 2462)
        self.assertEqual(node["ppdu_type"], 2)
        self.assertEqual(node["frame_sequence"], 13)
        self.assertEqual(node["rssi_dbm"], -45)
        self.assertEqual(node["noise_floor_dbm"], -95)
        self.assertLessEqual(
            node["log_amplitude_delta_p10"], node["log_amplitude_delta"])
        self.assertLessEqual(
            node["log_amplitude_delta"], node["log_amplitude_delta_p90"])
        self.assertLessEqual(
            node["log_amplitude_delta_p90"], node["log_amplitude_delta_max"])
        self.assertEqual(node["antennas"], 1)
        self.assertEqual(node["subcarriers"], 32)
        self.assertEqual(node["previous_antennas"], 1)
        self.assertEqual(node["previous_subcarriers"], 32)
        self.assertTrue(node["comparison_metadata_changed"])
        self.assertFalse(node["comparison_shape_changed"])
        self.assertEqual(
            node["comparison_change_fields"],
            ["frequency_mhz", "ppdu_type", "frame_flags"])
        self.assertEqual(node["frequency_change_count"], 1)
        self.assertEqual(node["last_frequency_change_from_mhz"], 2437)
        self.assertEqual(node["last_frequency_change_to_mhz"], 2462)
        self.assertEqual(node["last_frequency_change_sequence"], 13)
        self.assertEqual(node["frame_flags"], 0x01)
        self.assertEqual(node["last_sequence_advance"], 3)
        self.assertEqual(node["sequence_gap_events"], 1)
        self.assertEqual(node["sequence_missing_frames"], 2)
        self.assertGreater(node["log_amplitude_delta"], 0)
        self.assertGreater(node["calibration_noise_floor"], 0)
        self.assertGreater(node["motion_delta_threshold"], 0)
        self.assertGreater(node["motion_delta_saturation"],
                           node["motion_delta_threshold"])
        self.assertEqual(node["motion_score"], 1.0)

        fake_socket.pending.append((
            self._frame(
                sequence=14, flags=0x01, ppdu_type=2,
                frequency_mhz=2462, antennas=2, subcarriers=16),
            ("192.0.2.10", 5005)))
        observation = backend.read()
        node = observation.measurements[0]
        self.assertEqual(node["antennas"], 2)
        self.assertEqual(node["subcarriers"], 16)
        self.assertEqual(node["previous_antennas"], 1)
        self.assertEqual(node["previous_subcarriers"], 32)
        self.assertTrue(node["comparison_shape_changed"])
        self.assertTrue(node["comparison_metadata_changed"])
        self.assertEqual(
            node["comparison_change_fields"],
            ["antenna_count", "subcarriers"])
        backend.close()

    def test_csi_shadow_features_require_a_full_compatible_window(self):
        class FakeSocket:
            def __init__(self):
                self.pending = []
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

        fake_socket = FakeSocket()
        with mock.patch(
                "ravenscope.capture.csi.socket.socket",
                return_value=fake_socket):
            backend = CsiUdpBackend(node_configurations={7: {
                "allowed_sources": ["192.0.2.10/32"],
                "calibration_seconds": 0,
            }}, port=5005)

        fake_socket.pending.extend(
            (self._frame(
                sequence=sequence,
                value_shift=12 if sequence % 2 else 0),
             ("192.0.2.10", 5005))
            for sequence in range(1, 33))
        observation = backend.read()
        node = observation.measurements[0]
        self.assertEqual(node["shadow_history_frames"], 32)
        self.assertGreater(node["shadow_log_amplitude_variance"], 0)
        self.assertGreater(node["shadow_normalized_change"], 0)

        # Per-frame flags can vary without changing the sample grid.
        fake_socket.pending.append((
            self._frame(
                sequence=33, flags=0x10, value_shift=12),
            ("192.0.2.10", 5005)))
        node = backend.read().measurements[0]
        self.assertEqual(node["shadow_history_frames"], 32)
        self.assertIsNotNone(node["shadow_log_amplitude_variance"])

        # A same-length but different PHY grid cannot inherit the old window.
        fake_socket.pending.append((
            self._frame(
                sequence=34, frequency_mhz=2462, ppdu_type=2,
                value_shift=12),
            ("192.0.2.10", 5005)))
        node = backend.read().measurements[0]
        self.assertEqual(node["shadow_history_frames"], 1)
        self.assertIsNone(node["shadow_log_amplitude_variance"])
        self.assertIsNone(node["shadow_normalized_change"])
        backend.close()

    def test_csi_shadow_phase_removes_packet_offset_and_tracks_changes(self):
        class FakeSocket:
            def __init__(self):
                self.pending = []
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

        fake_socket = FakeSocket()
        with mock.patch(
                "ravenscope.capture.csi.socket.socket",
                return_value=fake_socket):
            backend = CsiUdpBackend(node_configurations={7: {
                "allowed_sources": ["192.0.2.10/32"],
                "calibration_seconds": 0,
            }}, port=5005)

        # Packet-global phase offset and linear slope should be removed.
        fake_socket.pending.extend(
            (self._frame(
                sequence=sequence,
                phase_offset=(sequence % 5) * 0.2,
                phase_slope=(sequence % 3 - 1) * 0.01),
             ("192.0.2.10", 5005))
            for sequence in range(1, 33))
        node = backend.read().measurements[0]
        self.assertEqual(node["shadow_phase_valid_subcarriers"], 32)
        quiet_variance = node["shadow_phase_circular_variance"]
        self.assertIsNotNone(quiet_variance)
        self.assertLess(quiet_variance, 0.03)

        # A persistent subcarrier-localized phase shift should separate from
        # the offset/slope-only baseline in both shadow features.
        fake_socket.pending.append((
            self._frame(
                sequence=33, phase_offset=0.6, phase_slope=-0.02,
                phase_bump=0.8),
            ("192.0.2.10", 5005)))
        node = backend.read().measurements[0]
        self.assertGreater(node["shadow_phase_change_rms"], 0.03)

        fake_socket.pending.extend(
            (self._frame(
                sequence=sequence, phase_offset=0.6, phase_slope=-0.02,
                phase_bump=0.8),
             ("192.0.2.10", 5005))
            for sequence in range(34, 41))
        node = backend.read().measurements[0]
        self.assertGreater(
            node["shadow_phase_circular_variance"], quiet_variance)
        backend.close()

    def test_native_adr018_is_receiver_scoped_and_calibrates_without_bssid(self):
        class FakeSocket:
            def __init__(self):
                self.pending = []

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

        fake_socket = FakeSocket()
        with mock.patch(
                "ravenscope.capture.csi.socket.socket",
                return_value=fake_socket):
            backend = CsiUdpBackend(node_configurations={7: {
                "allowed_sources": ["192.0.2.10/32"],
                "calibration_seconds": 0,
            }}, port=5005)
            backend.set_node_configurations({7: {
                "allowed_sources": ["192.0.2.10/32"],
                "calibration_seconds": 0,
            }})

        fake_socket.pending.append((
            self._frame(node_id=7, sequence=1), ("192.0.2.11", 5005)))
        fake_socket.pending.extend(
            (self._frame(node_id=7, sequence=sequence),
             ("192.0.2.10", 5005))
            for sequence in range(1, 10))

        observation = backend.read()
        self.assertEqual(observation.accepted_frames, 9)
        self.assertEqual(observation.rejected_frames["source_ip"], 1)
        self.assertTrue(observation.connected)
        self.assertTrue(observation.calibrated)
        self.assertEqual(len(observation.measurements), 1)
        row = observation.measurements[0]
        self.assertNotIn("bssid", row)
        self.assertEqual(row["protocol"], "ADR-018")
        self.assertEqual(row["attribution_level"], "receiver")
        self.assertTrue(row["calibrated"])
        self.assertEqual(set(backend.export_calibrations()), {7})

        backend.reset_measurement(7)
        self.assertEqual(backend.export_calibrations(), {})
        backend.close()

    def test_csi_storage_is_receiver_scoped_and_has_no_emitter_identity(self):
        csi_topology = self.TOPOLOGY.replace(
            "  - id: laptop\n"
            "    name: Linux laptop\n"
            "    type: linux_wifi\n"
            "    location: Example room C\n"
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
                    "node_id": 7,
                    "connected": True, "fresh": True, "calibrated": True,
                    "motion_score": 0.6, "signal_quality": 0.8,
                    "sample_age": 0.01, "sample_time": sample_time,
                    "antennas": 1, "subcarriers": 32,
                    "frequency_mhz": 2437,
                    "rssi_dbm": -51,
                    "noise_floor_dbm": -94,
                    "log_amplitude_delta": 0.12,
                    "log_amplitude_delta_p10": 0.03,
                    "log_amplitude_delta_p90": 0.24,
                    "log_amplitude_delta_max": 0.41,
                    "shadow_history_frames": 32,
                    "shadow_log_amplitude_variance": 0.025,
                    "shadow_normalized_change": 0.15,
                    "shadow_phase_circular_variance": 0.02,
                    "shadow_phase_change_rms": 0.04,
                    "shadow_phase_valid_subcarriers": 31,
                    "ppdu_type": 3,
                    "previous_antennas": 1,
                    "previous_subcarriers": 32,
                    "previous_frequency_mhz": 2437,
                    "previous_ppdu_type": 0,
                    "previous_frame_flags": 16,
                    "comparison_shape_changed": False,
                    "comparison_metadata_changed": True,
                    "comparison_change_fields": ["frame_flags", "ppdu_type"],
                    "frame_flags": 2, "last_sequence_advance": 4,
                    "sequence_gap_events": 1, "sequence_missing_frames": 3,
                    "calibration_remaining": 0.0,
                }])
            rows = engine._persist_csi_signals(observation, time.time())
            self.assertEqual(len(rows), 1)
            self.assertIsNone(rows[0]["bssid"])
            self.assertEqual(rows[0]["subcarriers"], 32)
            self.assertEqual(rows[0]["antennas"], 1)
            self.assertEqual(rows[0]["previous_subcarriers"], 32)
            self.assertTrue(rows[0]["comparison_metadata_changed"])
            self.assertEqual(
                rows[0]["comparison_change_fields"],
                ["frame_flags", "ppdu_type"])
            self.assertEqual(rows[0]["frequency_mhz"], 2437)
            self.assertEqual(rows[0]["rssi_dbm"], -51)
            self.assertEqual(rows[0]["noise_floor_dbm"], -94)
            self.assertEqual(rows[0]["log_amplitude_delta_p10"], 0.03)
            self.assertEqual(rows[0]["log_amplitude_delta_p90"], 0.24)
            self.assertEqual(rows[0]["log_amplitude_delta_max"], 0.41)
            self.assertEqual(rows[0]["shadow_history_frames"], 32)
            self.assertEqual(rows[0]["shadow_log_amplitude_variance"], 0.025)
            self.assertEqual(rows[0]["shadow_normalized_change"], 0.15)
            self.assertEqual(rows[0]["shadow_phase_circular_variance"], 0.02)
            self.assertEqual(rows[0]["shadow_phase_change_rms"], 0.04)
            self.assertEqual(rows[0]["shadow_phase_valid_subcarriers"], 31)
            self.assertEqual(rows[0]["ppdu_type"], 3)
            self.assertEqual(rows[0]["frame_flags"], 2)
            self.assertEqual(rows[0]["last_sequence_advance"], 4)
            self.assertEqual(rows[0]["sequence_gap_events"], 1)
            self.assertEqual(rows[0]["sequence_missing_frames"], 3)
            with store._lock:
                stored = store._conn.execute(
                    "SELECT receiver_id,bssid,signal_type,frame_flags,"
                    "ppdu_type,antennas,previous_subcarriers,"
                    "comparison_shape_changed,comparison_metadata_changed,"
                    "comparison_change_fields,"
                    "rssi_dbm,noise_floor_dbm,log_amplitude_delta_p10,"
                    "log_amplitude_delta_p90,log_amplitude_delta_max,"
                    "shadow_history_frames,shadow_log_amplitude_variance,"
                    "shadow_normalized_change,shadow_phase_circular_variance,"
                    "shadow_phase_change_rms,shadow_phase_valid_subcarriers,"
                    "last_sequence_advance,sequence_gap_events,"
                    "sequence_missing_frames FROM signal_link_samples"
                ).fetchone()
            self.assertEqual(
                stored,
                ("esp-a", None, "csi", 2, 3, 1, 32, 0, 1,
                  '["frame_flags","ppdu_type"]', -51, -94,
                  0.03, 0.24, 0.41, 32, 0.025, 0.15, 0.02, 0.04, 31,
                  4, 1, 3))
            store.close()

    def test_receiver_level_csi_is_persisted_without_synthetic_ap_identity(self):
        receiver_only = self.TOPOLOGY.replace(
            'access_points:\n'
            '  - id: ap-one\n'
            '    name: AP one\n'
            '    location: Example room C\n'
            '    bssids:\n'
            '      - "02:00:00:00:00:01"\n'
            '      - "02:00:00:00:00:02"\n',
            'access_points:\n')
        receiver_only = receiver_only.replace(
            "  - id: laptop\n"
            "    name: Linux laptop\n"
            "    type: linux_wifi\n"
            "    location: Example room C\n"
            "    interface: wlan0\n", "")
        receiver_only = receiver_only.replace(
            "  - id: laptop-rssi\n"
            "    receiver: laptop\n"
            "    measurement: rssi\n"
            "    enabled: true\n", "")
        config = load_topology_from_text(receiver_only)
        with tempfile.TemporaryDirectory() as td:
            store = Store(os.path.join(td, "receiver-csi.db"))
            engine = SensingEngine(
                NoRssiBackend(), store=store, topology_config=config)
            now_mono = time.monotonic()
            wall_now = time.time()
            observation = CsiObservation(
                configured=True, connected=True, fresh=True, calibrated=True,
                calibration_state="ready", signal_quality=0.8,
                motion_score=0.4, sample_age=0.01, node_count=1,
                subcarriers=32, accepted_frames=8,
                measurements=[{
                    "node_id": 7,
                    "protocol": "ADR-018",
                    "attribution_level": "receiver",
                    "connected": True, "fresh": True, "calibrated": True,
                    "motion_score": 0.4, "signal_quality": 0.8,
                    "sample_age": 0.01, "sample_time": now_mono,
                    "subcarriers": 32, "frequency_mhz": 2437,
                    "rssi_dbm": -51,
                }])

            rows = engine._persist_csi_signals(observation, wall_now)

            self.assertEqual(len(rows), 1)
            self.assertIsNone(rows[0]["bssid"])
            self.assertIsNone(rows[0]["access_point_id"])
            self.assertEqual(rows[0]["link_id"], "esp-a|receiver-level|csi")
            self.assertEqual(rows[0]["protocol"], "ADR-018")
            self.assertEqual(rows[0]["attribution_level"], "receiver")
            with store._lock:
                stored = store._conn.execute(
                    "SELECT receiver_id,bssid,access_point_id,signal_type,"
                    "attribution_level,protocol,node_id "
                    "FROM signal_link_samples").fetchone()
            self.assertEqual(
                stored, ("esp-a", None, None, "csi", "receiver", "ADR-018", 7))
            history = store.signal_history(
                wall_now - 1, wall_now + 1, points=2)
            self.assertEqual(len(history), 1)
            self.assertIsNone(history[0]["bssid"])
            self.assertEqual(history[0]["attribution_level"], "receiver")
            self.assertEqual(history[0]["protocol"], "ADR-018")
            store.close()

    def test_receiver_mode_defaults_to_csi_and_persists_only_csi_or_rssi(self):
        receiver_only = self.TOPOLOGY.replace(
            'access_points:\n'
            '  - id: ap-one\n'
            '    name: AP one\n'
            '    location: Example room C\n'
            '    bssids:\n'
            '      - "02:00:00:00:00:01"\n'
            '      - "02:00:00:00:00:02"\n',
            'access_points:\n')
        receiver_only = receiver_only.replace(
            "  - id: laptop\n"
            "    name: Linux laptop\n"
            "    type: linux_wifi\n"
            "    location: Example room C\n"
            "    interface: wlan0\n", "")
        receiver_only = receiver_only.replace(
            "  - id: laptop-rssi\n"
            "    receiver: laptop\n"
            "    measurement: rssi\n"
            "    enabled: true\n", "")
        config = load_topology_from_text(receiver_only)
        with tempfile.TemporaryDirectory() as td:
            settings = SensingSettingsStore(
                os.path.join(td, "sensing-settings.json"))
            engine = SensingEngine(
                NoRssiBackend(), topology_config=config,
                sensing_settings_store=settings, control_enabled=True)
            self.assertEqual(engine.get_snapshot()["sensing_mode"], "csi")
            self.assertEqual(
                engine.get_snapshot()["receivers"][0]["sensing_mode"], "csi")

            with self.assertRaisesRegex(ValueError, "hybrid or fallback"):
                engine.set_receiver_sensing_mode("esp-a", "rssi")
            engine.set_sensing_mode("hybrid")
            rssi = engine.set_receiver_sensing_mode("esp-a", "rssi")
            self.assertEqual(rssi["configured_sensing_mode"], "hybrid")
            self.assertEqual(rssi["receivers"][0]["sensing_mode"], "rssi")
            csi = engine.set_receiver_sensing_mode("esp-a", "csi")
            self.assertEqual(csi["configured_sensing_mode"], "hybrid")
            self.assertEqual(csi["receivers"][0]["sensing_mode"], "csi")
            with self.assertRaisesRegex(ValueError, "must be csi or rssi"):
                engine.set_receiver_sensing_mode("esp-a", "combined")
            self.assertEqual(
                settings.load()["receiver_measurements"]["esp-a"],
                {"rssi_enabled": False, "csi_enabled": True})

            restarted = SensingEngine(
                NoRssiBackend(), topology_config=config,
                sensing_settings_store=settings, control_enabled=True)
            snapshot = restarted.get_snapshot()
            self.assertEqual(snapshot["configured_sensing_mode"], "hybrid")
            self.assertEqual(snapshot["receivers"][0]["sensing_mode"], "csi")
            self.assertEqual(snapshot["receivers"][0]["sensing_mode_options"],
                             ["csi", "rssi"])

    def test_ambiguous_legacy_receiver_mode_stays_pending(self):
        receiver_only = self.TOPOLOGY.replace(
            'access_points:\n'
            '  - id: ap-one\n'
            '    name: AP one\n'
            '    location: Example room C\n'
            '    bssids:\n'
            '      - "02:00:00:00:00:01"\n'
            '      - "02:00:00:00:00:02"\n',
            'access_points:\n')
        receiver_only = receiver_only.replace(
            "  - id: laptop\n"
            "    name: Linux laptop\n"
            "    type: linux_wifi\n"
            "    location: Example room C\n"
            "    interface: wlan0\n", "")
        receiver_only = receiver_only.replace(
            "  - id: laptop-rssi\n"
            "    receiver: laptop\n"
            "    measurement: rssi\n"
            "    enabled: true\n", "")
        config = load_topology_from_text(receiver_only)
        esp_b = dict(config["receivers"][0], id="esp-b",
                     name="ESP receiver B", location="Example area", node_id=8)
        config["receivers"].append(esp_b)
        config["sensing_links"].append({
            "id": "esp-b-csi", "receiver": "esp-b",
            "measurement": "csi", "enabled": True,
        })
        config["sensing_links"].append({
            "id": "esp-b-rssi", "receiver": "esp-b",
            "measurement": "rssi", "enabled": True,
        })
        with tempfile.TemporaryDirectory() as td:
            settings = SensingSettingsStore(
                os.path.join(td, "sensing-settings.json"))
            settings.save_mode("csi", "CSI_FIRST")
            settings.save_receiver_mode("esp-a", "rssi")
            settings.save_receiver_mode("esp-b", "csi")
            engine = SensingEngine(
                NoRssiBackend(), topology_config=config,
                sensing_settings_store=settings, control_enabled=True)

            self.assertEqual(
                {row["id"]: row["sensing_mode"]
                 for row in engine.get_snapshot()["receivers"]},
                {"esp-a": "none", "esp-b": "csi"})
            receiver_a = next(
                row for row in engine.get_snapshot()["receivers"]
                if row["id"] == "esp-a")
            self.assertEqual(
                receiver_a["measurement_configuration_status"],
                "migration_pending")
            self.assertEqual(
                receiver_a["measurements"]["rssi"]["blocker_reason"],
                "conflicting_global_and_receiver_mode")
            self.assertFalse(engine._receiver_rssi_enabled("esp-a"))
            engine.set_sensing_mode("rssi")
            self.assertEqual(
                {row["id"]: row["sensing_mode"]
                 for row in engine.get_snapshot()["receivers"]},
                {"esp-a": "none", "esp-b": "csi"})
            self.assertTrue(engine._receiver_csi_enabled("esp-b"))
            with self.assertRaisesRegex(ValueError, "hybrid or fallback"):
                engine.set_receiver_sensing_mode("esp-a", "rssi")

            engine.set_sensing_mode("hybrid")
            engine.set_receiver_measurements(
                "esp-a", rssi_enabled=True, csi_enabled=True)
            self.assertEqual(
                {row["id"]: row["sensing_mode"]
                 for row in engine.get_snapshot()["receivers"]},
                {"esp-a": "combined", "esp-b": "csi"})
            self.assertTrue(engine._receiver_rssi_enabled("esp-a"))
            self.assertTrue(engine._receiver_csi_enabled("esp-a"))
            self.assertEqual(
                settings.load()["receiver_measurement_migration"]["pending"],
                {})
            engine.set_sensing_mode("fallback")
            engine.set_receiver_sensing_mode("esp-b", "rssi")
            self.assertEqual(
                {row["id"]: row["sensing_mode"]
                 for row in engine.get_snapshot()["receivers"]},
                {"esp-a": "combined", "esp-b": "rssi"})

    def test_legacy_combined_esp_mode_defaults_to_csi(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "sensing-settings.json")
            with open(path, "w", encoding="utf-8") as stream:
                json.dump({"receiver_modes": {"esp-a": "combined"}}, stream)
            settings = SensingSettingsStore(path)
            self.assertEqual(settings.load()["receiver_modes"], {})
            engine = SensingEngine(
                NoRssiBackend(), topology_config=load_topology_from_text(
                    self.TOPOLOGY),
                sensing_settings_store=settings, control_enabled=True)
            receiver = next(
                row for row in engine.get_snapshot()["receivers"]
                if row["id"] == "esp-a")
            self.assertEqual(receiver["sensing_mode"], "csi")

    def test_receiver_level_frame_rssi_has_separate_score_and_history(self):
        receiver_only = self.TOPOLOGY.replace(
            'access_points:\n'
            '  - id: ap-one\n'
            '    name: AP one\n'
            '    location: Example room C\n'
            '    bssids:\n'
            '      - "02:00:00:00:00:01"\n'
            '      - "02:00:00:00:00:02"\n',
            'access_points:\n')
        receiver_only = receiver_only.replace(
            "  - id: laptop\n"
            "    name: Linux laptop\n"
            "    type: linux_wifi\n"
            "    location: Example room C\n"
            "    interface: wlan0\n", "")
        receiver_only = receiver_only.replace(
            "  - id: laptop-rssi\n"
            "    receiver: laptop\n"
            "    measurement: rssi\n"
            "    enabled: true\n", "")
        config = load_topology_from_text(receiver_only)
        with tempfile.TemporaryDirectory() as td:
            settings = SensingSettingsStore(
                os.path.join(td, "sensing-settings.json"))
            settings.save_receiver_mode("esp-a", "rssi")
            store = Store(os.path.join(td, "receiver-rssi.db"))
            engine = SensingEngine(
                NoRssiBackend(), store=store, topology_config=config,
                sensing_settings_store=settings, calibrate_seconds=0)
            now_mono = time.monotonic()
            wall_now = time.time()
            first = CsiObservation(
                configured=True, connected=True, fresh=True, calibrated=True,
                calibration_state="ready", signal_quality=0.8,
                motion_score=0.3, sample_age=0.0, node_count=1,
                subcarriers=32, accepted_frames=1,
                measurements=[{
                    "node_id": 7, "connected": True, "fresh": True,
                    "calibrated": True, "sample_time": now_mono,
                    "sample_age": 0.0, "rssi_dbm": -45,
                    "noise_floor_dbm": -95, "signal_quality": 0.8,
                    "frequency_mhz": 2437,
                }])
            first_rows = engine._persist_receiver_rssi_signals(
                first, wall_now)
            self.assertEqual(len(first_rows), 1)
            self.assertEqual(first_rows[0]["signal_type"], "rssi")
            self.assertEqual(first_rows[0]["attribution_level"], "receiver")
            self.assertEqual(first_rows[0]["link_id"],
                             "esp-a|receiver-level|rssi")
            self.assertIsNone(first_rows[0]["bssid"])
            self.assertIsNone(first_rows[0]["access_point_id"])
            self.assertTrue(first_rows[0]["calibrated"])
            self.assertEqual(first_rows[0]["value"], 0.0)
            self.assertEqual(first_rows[0]["rssi_dbm"], -45)
            self.assertEqual(first_rows[0]["rssi_baseline_dbm"], -45)
            self.assertEqual(first_rows[0]["rssi_deviation_db"], 0)
            self.assertIn(
                ("esp-a", None, "rssi"),
                engine._authorized_measurement_routes())

            later = CsiObservation(
                configured=True, connected=True, fresh=True, calibrated=True,
                calibration_state="ready", signal_quality=0.8,
                motion_score=0.3, sample_age=0.0, node_count=1,
                subcarriers=32, accepted_frames=2,
                measurements=[{
                    "node_id": 7, "connected": True, "fresh": True,
                    "calibrated": True, "sample_time": now_mono + 0.4,
                    "sample_age": 0.0, "rssi_dbm": -60,
                    "noise_floor_dbm": -95, "signal_quality": 0.8,
                    "frequency_mhz": 2437,
                }])
            second_rows = engine._persist_receiver_rssi_signals(
                later, wall_now + 0.4)
            self.assertGreater(second_rows[0]["value"], 0.8)
            self.assertEqual(second_rows[0]["rssi_dbm"], -60)
            self.assertLess(second_rows[0]["rssi_baseline_dbm"], -45)
            self.assertLess(second_rows[0]["rssi_deviation_db"], -14)
            with store._lock:
                throttled_count = store._conn.execute(
                    "SELECT COUNT(*) FROM signal_link_samples").fetchone()[0]
            self.assertEqual(throttled_count, 1)

            latest = CsiObservation(
                configured=True, connected=True, fresh=True, calibrated=True,
                calibration_state="ready", signal_quality=0.8,
                motion_score=0.3, sample_age=0.0, node_count=1,
                subcarriers=32, accepted_frames=3,
                measurements=[{
                    "node_id": 7, "connected": True, "fresh": True,
                    "calibrated": True, "sample_time": now_mono + 1.2,
                    "sample_age": 0.0, "rssi_dbm": -60,
                    "noise_floor_dbm": -95, "signal_quality": 0.8,
                    "frequency_mhz": 2437,
                }])
            second_rows = engine._persist_receiver_rssi_signals(
                latest, wall_now + 1.2)
            with store._lock:
                stored = store._conn.execute(
                    "SELECT receiver_id,bssid,access_point_id,signal_type,"
                    "attribution_level,metric,value,rssi_dbm,"
                    "rssi_baseline_dbm,rssi_deviation_db "
                    "FROM signal_link_samples ORDER BY ts").fetchall()
            self.assertEqual(len(stored), 2)
            self.assertEqual(stored[0][0:6], (
                "esp-a", None, None, "rssi", "receiver", "motion_score"))
            self.assertEqual(stored[-1][7], -60)
            self.assertLess(stored[-1][9], -14)
            history = store.signal_history(
                wall_now - 1, wall_now + 2, points=20)
            self.assertEqual(len(history), 2)
            self.assertEqual(history[-1]["signal_type"], "rssi")
            self.assertEqual(history[-1]["attribution_level"], "receiver")
            self.assertEqual(history[-1]["mean_rssi_dbm"], -60)
            self.assertLess(history[-1]["mean_rssi_deviation_db"], -14)
            self.assertEqual(history[-1]["mean_rssi_baseline_dbm"],
                             second_rows[0]["rssi_baseline_dbm"])

            processor = engine._receiver_rssi_processors["esp-a"]
            samples_before_gap = processor.stats.samples
            score_before_gap = processor.stats.energy
            cached = CsiObservation(
                configured=True, connected=True, fresh=False,
                calibrated=True, calibration_state="ready",
                signal_quality=0.8, motion_score=0.3, sample_age=0.5,
                node_count=1, subcarriers=32, accepted_frames=2,
                measurements=[{
                    "node_id": 7, "connected": True, "fresh": False,
                    "calibrated": True, "sample_time": now_mono + 0.4,
                    "sample_age": 0.5, "rssi_dbm": -5,
                    "noise_floor_dbm": -95, "signal_quality": 0.8,
                    "frequency_mhz": 2437,
                }])
            cached_rows = engine._persist_receiver_rssi_signals(
                cached, wall_now + 0.5)
            self.assertFalse(cached_rows[0]["fresh"])
            self.assertEqual(processor.stats.samples, samples_before_gap)
            self.assertEqual(processor.stats.last_rssi, -60)
            self.assertEqual(processor.stats.energy, score_before_gap)
            with store._lock:
                stored_count = store._conn.execute(
                    "SELECT COUNT(*) FROM signal_link_samples").fetchone()[0]
            self.assertEqual(stored_count, 2)
            store.close()

    def test_multiple_esp32_receivers_keep_modes_and_rssi_processors_separate(self):
        receiver_only = self.TOPOLOGY.replace(
            'access_points:\n'
            '  - id: ap-one\n'
            '    name: AP one\n'
            '    location: Example room C\n'
            '    bssids:\n'
            '      - "02:00:00:00:00:01"\n'
            '      - "02:00:00:00:00:02"\n',
            'access_points:\n')
        receiver_only = receiver_only.replace(
            "  - id: laptop\n"
            "    name: Linux laptop\n"
            "    type: linux_wifi\n"
            "    location: Example room C\n"
            "    interface: wlan0\n", "")
        receiver_only = receiver_only.replace(
            "  - id: laptop-rssi\n"
            "    receiver: laptop\n"
            "    measurement: rssi\n"
            "    enabled: true\n", "")
        config = load_topology_from_text(receiver_only)
        esp_a = config["receivers"][0]
        esp_b = dict(esp_a, id="esp-b", name="ESP receiver B",
                     location="Example area", node_id=8)
        config["receivers"].append(esp_b)
        config["sensing_links"].append({
            "id": "esp-b-csi", "receiver": "esp-b",
            "measurement": "csi", "enabled": True,
        })
        config["sensing_links"].append({
            "id": "esp-b-rssi", "receiver": "esp-b",
            "measurement": "rssi", "enabled": True,
        })
        with tempfile.TemporaryDirectory() as td:
            settings = SensingSettingsStore(
                os.path.join(td, "sensing-settings.json"))
            settings.save_receiver_measurements(
                "esp-a", rssi_enabled=True, csi_enabled=True)
            settings.save_receiver_measurements(
                "esp-b", rssi_enabled=True, csi_enabled=True)
            engine = SensingEngine(
                NoRssiBackend(), topology_config=config,
                sensing_settings_store=settings, control_enabled=True,
                calibrate_seconds=0)
            snapshot = engine.get_snapshot()
            modes = {
                row["id"]: row["sensing_mode"]
                for row in snapshot["receivers"]
            }
            self.assertEqual(
                modes, {"esp-a": "combined", "esp-b": "combined"})

            now_mono = time.monotonic()
            observation = CsiObservation(
                configured=True, connected=True, fresh=True,
                calibrated=True, calibration_state="ready",
                signal_quality=0.8, motion_score=0.2, sample_age=0,
                node_count=2, subcarriers=32, accepted_frames=2,
                measurements=[
                    {
                        "node_id": 7, "connected": True, "fresh": True,
                        "calibrated": True, "sample_time": now_mono,
                        "sample_age": 0, "rssi_dbm": -45,
                        "noise_floor_dbm": -95, "signal_quality": 0.8,
                    },
                    {
                        "node_id": 8, "connected": True, "fresh": True,
                        "calibrated": True, "sample_time": now_mono,
                        "sample_age": 0, "rssi_dbm": -70,
                        "noise_floor_dbm": -95, "signal_quality": 0.8,
                    },
                ])
            rows = engine._persist_receiver_rssi_signals(
                observation, time.time())
            self.assertEqual(
                {row["receiver_id"] for row in rows}, {"esp-a", "esp-b"})
            proc_a = engine._receiver_rssi_processors["esp-a"]
            proc_b = engine._receiver_rssi_processors["esp-b"]
            self.assertIsNot(proc_a, proc_b)
            self.assertEqual(proc_a.stats.baseline, -45)
            self.assertEqual(proc_b.stats.baseline, -70)

            engine.set_sensing_mode("hybrid")
            engine.set_receiver_measurements(
                "esp-a", rssi_enabled=False, csi_enabled=True)
            engine.set_receiver_measurements(
                "esp-b", rssi_enabled=True, csi_enabled=False)
            self.assertIs(engine._receiver_rssi_processors["esp-a"], proc_a)
            self.assertIs(engine._receiver_rssi_processors["esp-b"], proc_b)
            self.assertFalse(engine._receiver_rssi_enabled("esp-a"))
            self.assertTrue(engine._receiver_rssi_enabled("esp-b"))
            self.assertEqual(
                settings.load()["receiver_measurements"], {
                    "esp-a": {
                        "rssi_enabled": False, "csi_enabled": True},
                    "esp-b": {
                        "rssi_enabled": True, "csi_enabled": False},
                })

    def test_rssi_only_esp_first_frame_during_calibration_keeps_worker_alive(self):
        receiver_only = self.TOPOLOGY.replace(
            'access_points:\n'
            '  - id: ap-one\n'
            '    name: AP one\n'
            '    location: Example room C\n'
            '    bssids:\n'
            '      - "02:00:00:00:00:01"\n'
            '      - "02:00:00:00:00:02"\n',
            'access_points:\n')
        receiver_only = receiver_only.replace(
            "  - id: laptop\n"
            "    name: Linux laptop\n"
            "    type: linux_wifi\n"
            "    location: Example room C\n"
            "    interface: wlan0\n", "")
        receiver_only = receiver_only.replace(
            "  - id: laptop-rssi\n"
            "    receiver: laptop\n"
            "    measurement: rssi\n"
            "    enabled: true\n", "")
        receiver_only = receiver_only.replace(
            "    calibration_seconds: 0\n",
            "    calibration_seconds: 30\n")
        config = load_topology_from_text(receiver_only)

        class OneFrameCsi:
            def __init__(self):
                self.stop_event = None

            def read(self):
                self.stop_event.set()
                return CsiObservation(
                    configured=True, connected=True, fresh=True,
                    calibrated=False, calibration_state="calibrating",
                    signal_quality=0.8, motion_score=None, sample_age=0.0,
                    node_count=1, subcarriers=32, accepted_frames=1,
                    measurements=[{
                        "node_id": 7, "connected": True, "fresh": True,
                        "calibrated": False,
                        "calibration_state": "calibrating",
                        "sample_time": time.monotonic(),
                        "sample_age": 0.0, "rssi_dbm": -58,
                        "noise_floor_dbm": -95, "signal_quality": 0.8,
                        "frequency_mhz": 2437,
                    }])

        csi = OneFrameCsi()
        with tempfile.TemporaryDirectory() as td:
            settings = SensingSettingsStore(
                os.path.join(td, "sensing-settings.json"))
            settings.save_receiver_mode("esp-a", "rssi")
            engine = SensingEngine(
                NoRssiBackend(), topology_config=config, csi_backend=csi,
                sensing_settings_store=settings, calibrate_seconds=30)
            csi.stop_event = engine._stop

            engine._run()

            self.assertEqual(engine.snapshot.mode_status, "calibrating")
            self.assertEqual(
                engine._receiver_rssi_processors["esp-a"].stats.samples, 1)

    def test_receiver_frame_rssi_confirmation_alert_keeps_receiver_attribution(self):
        receiver_only = self.TOPOLOGY.replace(
            'access_points:\n'
            '  - id: ap-one\n'
            '    name: AP one\n'
            '    location: Example room C\n'
            '    bssids:\n'
            '      - "02:00:00:00:00:01"\n'
            '      - "02:00:00:00:00:02"\n',
            'access_points:\n')
        receiver_only = receiver_only.replace(
            "  - id: laptop\n"
            "    name: Linux laptop\n"
            "    type: linux_wifi\n"
            "    location: Example room C\n"
            "    interface: wlan0\n", "")
        receiver_only = receiver_only.replace(
            "  - id: laptop-rssi\n"
            "    receiver: laptop\n"
            "    measurement: rssi\n"
            "    enabled: true\n", "")
        config = load_topology_from_text(receiver_only)
        with tempfile.TemporaryDirectory() as td:
            settings = SensingSettingsStore(
                os.path.join(td, "sensing-settings.json"))
            settings.save_receiver_mode("esp-a", "rssi")
            store = Store(os.path.join(td, "receiver-rssi-alert.db"))
            engine = SensingEngine(
                NoRssiBackend(), store=store, topology_config=config,
                sensing_settings_store=settings, control_enabled=True,
                calibrate_seconds=0, exit_delay_seconds=0,
                alarm_settings=ConfirmationSettings(
                    sensitivity="low",
                    motion_confirmation_seconds=0.5,
                    motion_confirmation_peaks=3))
            now = time.time()
            engine.armed = True
            engine.armed_at = now - 1
            engine.snapshot.armed = True
            engine._receiver_rssi_calibrated.add("esp-a")
            health = {
                "rssi": {"connected": True, "calibrated": True},
                "csi": {"connected": False, "calibrated": False},
            }
            for index in range(3):
                timestamp = now + index * 0.25
                row = {
                    "receiver_id": "esp-a",
                    "bssid": None,
                    "signal_type": "rssi",
                    "value": 0.95,
                    "rssi_dbm": -58,
                    "connected": True,
                    "fresh": True,
                    "calibrated": True,
                    "ts": timestamp,
                }
                engine._last_receiver_rssi_measurements = [row]
                engine._update_motion_confirmation(
                    health, [], timestamp, active_sensors={"rssi"})

            self.assertIn(
                "rssi", engine._confirmation_snapshot["confirmed_sensors"])
            self.assertIsNone(engine._alarm_notification_ap())
            engine._refresh_alarm_snapshot(now + 0.6)
            self.assertTrue(engine.snapshot.alarm_active)
            alert = next(
                row for row in store.recent_alert_events()
                if row["kind"] == "alarm_trigger")
            self.assertEqual(alert["technology"], "RSSI")
            self.assertEqual(alert["receiver_id"], "esp-a")
            self.assertAlmostEqual(alert["motion_score"], 0.95)
            self.assertIsNone(alert["motion_estimated_location"])
            store.close()

    def test_recalibrate_resets_active_rssi_and_csi_baselines(self):
        class FakeCsi:
            def __init__(self):
                self.reset_count = 0

            def reset_calibration(self):
                self.reset_count += 1

        config = load_topology_from_text(self.TOPOLOGY)
        csi = FakeCsi()
        with tempfile.TemporaryDirectory() as td:
            settings = SensingSettingsStore(
                os.path.join(td, "sensing-settings.json"))
            settings.save_calibration(
                "laptop", self.BSSID_A, "rssi", -57.0, 1.0)
            settings.save_calibration(
                "esp-a", self.BSSID_B, "csi", 0.2, 0.1)
            engine = SensingEngine(
                LinuxBackend(access_points=topology_capture_allowlist(config)),
                calibrate_seconds=12, topology_config=config, csi_backend=csi,
                sensing_settings_store=settings)
            engine._process(Sample(
                ts=time.time(), links={self.BSSID_A: -57.0},
                physical_aps={self.BSSID_A: "AP one"},
                bands={self.BSSID_A: "2.4 GHz"}), calibrating=True)
            engine._rssi_calibration_started[self.BSSID_A] = (
                time.monotonic() - 12)
            engine._rssi_calibrated.add(self.BSSID_A)
            engine._last_rssi_measurements = [{"bssid": self.BSSID_A}]
            engine._last_csi_measurements = [{"bssid": self.BSSID_B}]
            engine._calibration_saved_values = {
                ("laptop", self.BSSID_A, "rssi"): -57.0,
                ("esp-a", self.BSSID_B, "csi"): 0.2,
            }

            snapshot = engine.recalibrate()

            self.assertEqual(csi.reset_count, 1)
            self.assertEqual(engine.procs, {})
            self.assertEqual(engine._rssi_calibration_started, {})
            self.assertEqual(engine._rssi_calibrated, set())
            self.assertEqual(engine._calibration_saved_values, {})
            self.assertEqual(settings.load()["calibrations"], [])
            self.assertEqual(snapshot["calibration_paths"], [])
            self.assertEqual(snapshot["sensing_mode"], "hybrid")
            self.assertTrue(snapshot["calibrating"])
            self.assertEqual(snapshot["state"], "CALIBRATING")
            self.assertEqual(snapshot["calib_remaining"], 12)
            self.assertEqual(snapshot["sensing_measurements"], [])

    def test_targeted_recalibration_only_resets_one_rssi_bssid(self):
        class FakeCsi:
            def __init__(self):
                self.reset_routes = []

            def reset_measurement(self, node_id):
                self.reset_routes.append((node_id,))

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
        self.assertEqual(csi.reset_routes, [])
        with self.assertRaisesRegex(ValueError, "not configured"):
            engine.recalibrate("02:00:00:00:00:FF")

    def test_pair_recalibration_only_resets_selected_csi_receiver(self):
        class FakeCsi:
            def __init__(self):
                self.reset_routes = []

            def set_node_configurations(self, *_args):
                pass

            def reset_measurement(self, node_id):
                self.reset_routes.append((node_id,))

        topology_text = self.TOPOLOGY.replace(
            "    calibration_seconds: 0\nsensing_links:\n",
            "    calibration_seconds: 0\n"
            "  - id: esp-b\n"
            "    name: ESP receiver B\n"
            "    type: esp32_csi\n"
            "    location: Example area\n"
            "    node_id: 8\n"
            "    allowed_sources:\n"
            '      - "192.0.2.11/32"\n'
            '    bind_address: "0.0.0.0"\n'
            "    port: 5005\n"
            "    calibration_seconds: 0\n"
            "sensing_links:\n"
            "  - id: esp-csi-b\n"
            "    receiver: esp-b\n"
            "    measurement: csi\n"
            "    enabled: true\n")
        config = load_topology_from_text(topology_text)
        csi = FakeCsi()
        engine = SensingEngine(
            LinuxBackend(access_points=topology_capture_allowlist(config)),
            topology_config=config, csi_backend=csi, control_enabled=False)
        self.assertEqual(
            {row["receiver"]: row["recalibration_supported"]
             for row in engine.get_snapshot()["sensing_links"]},
            {"laptop": True, "esp-a": True, "esp-b": True})
        engine._last_csi_measurements = [
            {"receiver_id": "esp-a", "node_id": 7,
             "bssid": None, "signal_type": "csi"},
            {"receiver_id": "esp-b", "node_id": 8,
             "bssid": None, "signal_type": "csi"},
        ]
        engine._last_rssi_measurements = [
            {"receiver_id": "laptop", "bssid": self.BSSID_A,
             "signal_type": "rssi"},
        ]

        snapshot = engine.recalibrate_pair("esp-a", None, "csi")

        self.assertEqual(csi.reset_routes, [(7,)])
        self.assertEqual(snapshot["sensing_measurements"], [
            {"receiver_id": "laptop", "bssid": self.BSSID_A,
             "signal_type": "rssi"},
            {"receiver_id": "esp-b", "node_id": 8,
             "bssid": None, "signal_type": "csi"},
        ])
        with self.assertRaisesRegex(ValueError, "configured CSI receiver"):
            engine.recalibrate_pair("esp-missing", None, "csi")

    def test_receiver_level_csi_recalibration_ignores_old_emitter_path(self):
        class FakeCsi:
            def __init__(self):
                self.reset_routes = []

            def set_node_configurations(self, *_args):
                pass

            def reset_measurement(self, node_id):
                self.reset_routes.append((node_id,))

        config = load_topology_from_text(self.TOPOLOGY)
        csi = FakeCsi()
        with tempfile.TemporaryDirectory() as td:
            settings = SensingSettingsStore(
                os.path.join(td, "sensing-settings.json"))
            settings.save_calibration(
                "esp-a", self.BSSID_A, "csi", 0.2, 0.1)
            settings.save_calibration(
                "esp-a", None, "csi", 0.3, 0.2)
            engine = SensingEngine(
                NoRssiBackend(), topology_config=config, csi_backend=csi,
                sensing_settings_store=settings)
            engine._last_csi_measurements = [
                {"receiver_id": "esp-a", "node_id": 7, "bssid": None,
                 "signal_type": "csi", "attribution_level": "receiver"},
            ]

            snapshot = engine.recalibrate_pair("esp-a", None, "csi")

            self.assertEqual(csi.reset_routes, [(7,)])
            self.assertEqual(snapshot["sensing_measurements"], [])
            self.assertEqual(
                [(row["bssid"], row["measurement"])
                 for row in settings.load()["calibrations"]],
                [(self.BSSID_A, "csi")])

    def test_pair_recalibration_resets_only_selected_rssi_path(self):
        class FakeCsi:
            def __init__(self):
                self.reset_routes = []

            def set_node_configurations(self, *_args):
                pass

            def reset_measurement(self, node_id):
                self.reset_routes.append((node_id,))

        config = load_topology_from_text(self.TOPOLOGY)
        csi = FakeCsi()
        engine = SensingEngine(
            LinuxBackend(access_points=topology_capture_allowlist(config)),
            topology_config=config, csi_backend=csi,
            calibrate_seconds=0)
        for bssid in (self.BSSID_A, self.BSSID_B):
            processor = LinkProcessor(bssid)
            processor.restore_calibration(-57.0, 1.0)
            engine.procs[bssid] = processor
            engine.order.append(bssid)
            engine._rssi_calibrated.add(bssid)

        engine.recalibrate_pair("laptop", self.BSSID_A, "rssi")

        self.assertNotIn(self.BSSID_A, engine.procs)
        self.assertIn(self.BSSID_B, engine.procs)
        self.assertEqual(csi.reset_routes, [])

    def test_pair_recalibration_isolated_and_persistent_for_rssi_and_csi(self):
        class FakeCsi:
            def __init__(self):
                self.calibrations = {}
                self.reset_routes = []

            def set_node_configurations(self, *_args):
                pass

            def restore_measurement(self, node_id, noise_floor):
                self.calibrations[node_id] = noise_floor

            def reset_measurement(self, node_id):
                self.reset_routes.append((node_id,))
                self.calibrations.pop(node_id, None)

            def export_calibrations(self):
                return dict(self.calibrations)

        with tempfile.TemporaryDirectory() as td:
            settings = SensingSettingsStore(
                os.path.join(td, "sensing-settings.json"))
            for receiver_id, measurement in (
                    ("laptop", "rssi"), ("esp-a", "csi")):
                for bssid in (
                        (self.BSSID_A, self.BSSID_B)
                        if measurement == "rssi" else (None,)):
                    settings.save_calibration(
                        receiver_id, bssid, measurement,
                        -57.0 if measurement == "rssi" else 0.2,
                        1.0 if measurement == "rssi" else 0.1)
            csi = FakeCsi()
            engine = SensingEngine(
                LinuxBackend(access_points=topology_capture_allowlist(
                    load_topology_from_text(self.TOPOLOGY))),
                topology_config=load_topology_from_text(self.TOPOLOGY),
                csi_backend=csi, sensing_settings_store=settings,
                control_enabled=True)

            initial_paths = {
                (row["receiver_id"], row["bssid"], row["measurement"])
                for row in engine.get_snapshot()["calibration_paths"]
            }
            self.assertEqual(initial_paths, {
                ("laptop", self.BSSID_A, "rssi"),
                ("laptop", self.BSSID_B, "rssi"),
                ("esp-a", None, "csi"),
            })
            self.assertTrue(all(
                row["stored"] for row in engine.get_snapshot()["calibration_paths"]))

            engine.recalibrate_pair("laptop", self.BSSID_A, "rssi")
            after_rssi = {
                (row["receiver_id"], row["bssid"], row["measurement"])
                for row in engine.get_snapshot()["calibration_paths"]
            }
            self.assertEqual(after_rssi, initial_paths - {
                ("laptop", self.BSSID_A, "rssi")})
            self.assertIn(self.BSSID_B, engine._rssi_calibrated)
            self.assertNotIn(self.BSSID_A, engine._rssi_calibrated)

            engine.recalibrate_pair("esp-a", None, "csi")
            final_paths = {
                (row["receiver_id"], row["bssid"], row["measurement"])
                for row in engine.get_snapshot()["calibration_paths"]
            }
            self.assertEqual(final_paths, initial_paths - {
                ("laptop", self.BSSID_A, "rssi"),
                ("esp-a", None, "csi"),
            })
            self.assertEqual(csi.reset_routes, [(7,)])
            saved = {
                (row["receiver_id"], row["bssid"], row["measurement"])
                for row in settings.load()["calibrations"]
            }
            self.assertEqual(saved, final_paths)

            restarted_csi = FakeCsi()
            restarted = SensingEngine(
                LinuxBackend(access_points=topology_capture_allowlist(
                    load_topology_from_text(self.TOPOLOGY))),
                topology_config=load_topology_from_text(self.TOPOLOGY),
                csi_backend=restarted_csi, sensing_settings_store=settings)
            self.assertEqual(
                {
                    (row["receiver_id"], row["bssid"], row["measurement"])
                    for row in restarted.get_snapshot()["calibration_paths"]
                },
                final_paths)
            self.assertIn(self.BSSID_B, restarted._rssi_calibrated)
            self.assertNotIn(self.BSSID_A, restarted._rssi_calibrated)
            self.assertEqual(
                set(restarted_csi.calibrations),
                set())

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
        rssi_topology = rssi_topology.replace(
            "  - id: esp-rssi\n"
            "    receiver: esp-a\n"
            "    measurement: rssi\n"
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


class SensingModeTests(unittest.TestCase):
    class _ReadBackend:
        name = "test-rssi"
        description = "deterministic RSSI test receiver"
        quantity = "rssi"

        def __init__(self):
            self.sample = Sample(
                ts=time.time(),
                links={TopologyAndCsiTests.BSSID_A: -56.0},
                physical_aps={TopologyAndCsiTests.BSSID_A: "AP one"},
                bands={TopologyAndCsiTests.BSSID_A: "2.4 GHz"})

        def set_access_point_inventory(self, _inventory):
            pass

        def read(self):
            self.sample = Sample(
                ts=time.time(),
                links={TopologyAndCsiTests.BSSID_A: -56.0},
                physical_aps={TopologyAndCsiTests.BSSID_A: "AP one"},
                bands={TopologyAndCsiTests.BSSID_A: "2.4 GHz"})
            return self.sample

        def close(self):
            pass

    class _HealthyCsi:
        def __init__(self):
            self.sequence = 0

        def set_node_configurations(self, *_args):
            pass

        def read(self):
            self.sequence += 1
            now = time.monotonic()
            row = {
                "node_id": 7,
                "connected": True,
                "fresh": True,
                "calibrated": True,
                "calibration_state": "ready",
                "calibration_remaining": 0.0,
                "signal_quality": 0.8,
                "motion_score": 0.0,
                "sample_age": 0.0,
                "sample_time": now,
                "subcarriers": 32,
                "frequency_mhz": 2437,
                "ppdu_type": 2,
                "frame_flags": 2,
                "last_sequence_advance": 4,
                "sequence_gap_events": 1,
                "sequence_missing_frames": 3,
                "shadow_history_frames": 32,
                "shadow_log_amplitude_variance": 0.025,
                "shadow_normalized_change": 0.15,
            }
            return CsiObservation(
                configured=True, connected=True, fresh=True,
                calibrated=True, calibration_state="ready",
                signal_quality=0.8, motion_score=0.0, sample_age=0.0,
                node_count=1, subcarriers=32, accepted_frames=self.sequence,
                measurements=[row])

    class _OneTick:
        def __init__(self):
            self.calls = 0

        def is_set(self):
            self.calls += 1
            return self.calls > 1

    def test_mode_selection_persists_and_preserves_arm_and_calibration(self):
        class FakeCsi:
            def __init__(self):
                self.restored = []
                self.resets = []

            def set_node_configurations(self, *_args):
                pass

            def restore_measurement(self, node_id, noise_floor):
                self.restored.append((node_id, noise_floor))

            def reset_calibration(self):
                self.resets.append("all")

        with tempfile.TemporaryDirectory() as td:
            settings = SensingSettingsStore(
                os.path.join(td, "sensing-settings.json"))
            settings.save_mode("fallback", "RSSI_FIRST")
            settings.save_calibration(
                "laptop", TopologyAndCsiTests.BSSID_A, "rssi", -59.0, 1.2)
            settings.save_calibration(
                "esp-a", None, "csi", 0.03, 0.03)
            config = load_topology_from_text(TopologyAndCsiTests.TOPOLOGY)
            csi = FakeCsi()
            engine = SensingEngine(
                LinuxBackend(access_points=topology_capture_allowlist(config)),
                topology_config=config, csi_backend=csi,
                rssi_backends={"laptop": LinuxBackend(
                    access_points=topology_capture_allowlist(config))},
                sensing_settings_store=settings, control_enabled=True)

            self.assertEqual(engine.get_snapshot()["configured_sensing_mode"],
                             "fallback")
            self.assertEqual(engine.fallback_priority, "RSSI_FIRST")
            self.assertIn((7, 0.03), csi.restored)
            self.assertIn(TopologyAndCsiTests.BSSID_A, engine._rssi_calibrated)
            self.assertEqual(
                engine._rssi_retained_calibration[TopologyAndCsiTests.BSSID_A],
                (-59.0, 1.2))

            engine.set_armed(True)
            changed = engine.set_sensing_mode("csi")
            self.assertTrue(changed["armed"])
            self.assertEqual(changed["configured_sensing_mode"], "csi")
            self.assertEqual(settings.load()["mode"], "csi")
            self.assertEqual(len(settings.load()["calibrations"]), 2)
            self.assertEqual(csi.resets, [])

    def test_runtime_mode_selection_and_independent_technology_diagnostics(self):
        config = load_topology_from_text(TopologyAndCsiTests.TOPOLOGY)
        for selected in ("rssi", "csi", "hybrid", "fallback"):
            with self.subTest(mode=selected):
                backend = self._ReadBackend()
                engine = SensingEngine(
                    backend, topology_config=config,
                    rssi_backends={"laptop": backend},
                    csi_backend=self._HealthyCsi(),
                    calibrate_seconds=0, control_enabled=True)
                if selected == "fallback":
                    engine.set_sensing_mode(selected, "CSI_FIRST")
                else:
                    engine.set_sensing_mode(selected)
                engine._stop = self._OneTick()
                with mock.patch("ravenscope.engine.time.sleep"):
                    engine._run()
                snapshot = engine.get_snapshot()
                expected = "csi" if selected == "fallback" else selected
                self.assertEqual(snapshot["sensing_mode"], expected)
                self.assertEqual(snapshot["mode_status"], "ready")
                self.assertEqual(snapshot["active_technology"], expected)
                self.assertIn("rssi", snapshot["technology_diagnostics"])
                self.assertIn("csi", snapshot["technology_diagnostics"])
                if selected == "rssi":
                    self.assertEqual(
                        snapshot["technology_diagnostics"]["csi"][
                            "healthy_receivers"], 1)
                    self.assertEqual(
                        len(snapshot["sensor_health"]["csi"]["receiver_health"]),
                        1)
                    continue
                else:
                    self.assertGreater(
                        snapshot["technology_diagnostics"]["csi"][
                            "healthy_receivers"], 0)
                node_health = snapshot["sensor_health"]["csi"][
                    "receiver_health"][0]
                self.assertEqual(node_health["receiver_id"], "esp-a")
                self.assertEqual(node_health["frequency_mhz"], 2437)
                self.assertEqual(node_health["ppdu_type"], 2)
                self.assertEqual(node_health["frame_flags"], 2)
                self.assertEqual(node_health["last_sequence_advance"], 4)
                self.assertEqual(node_health["sequence_gap_events"], 1)
                self.assertEqual(node_health["sequence_missing_frames"], 3)
                self.assertEqual(node_health["shadow_history_frames"], 32)
                self.assertEqual(
                    node_health["shadow_log_amplitude_variance"], 0.025)
                self.assertEqual(node_health["shadow_normalized_change"], 0.15)
                self.assertTrue(node_health["fresh"])
                self.assertTrue(node_health["calibrated"])

    def test_esp32_rssi_processes_without_a_linux_rssi_receiver(self):
        receiver_only = TopologyAndCsiTests.TOPOLOGY.replace(
            'access_points:\n'
            '  - id: ap-one\n'
            '    name: AP one\n'
            '    location: Example room C\n'
            '    bssids:\n'
            '      - "02:00:00:00:00:01"\n'
            '      - "02:00:00:00:00:02"\n',
            'access_points:\n')
        receiver_only = receiver_only.replace(
            "  - id: laptop\n"
            "    name: Linux laptop\n"
            "    type: linux_wifi\n"
            "    location: Example room C\n"
            "    interface: wlan0\n", "")
        receiver_only = receiver_only.replace(
            "  - id: laptop-rssi\n"
            "    receiver: laptop\n"
            "    measurement: rssi\n"
            "    enabled: true\n", "")
        config = load_topology_from_text(receiver_only)

        class EspRssiOnly:
            def set_node_configurations(self, *_args):
                pass

            def read(self):
                return CsiObservation(
                    configured=True, connected=True, fresh=True,
                    calibrated=True, calibration_state="ready",
                    signal_quality=0.8, motion_score=0.0,
                    sample_age=0.0, node_count=1, subcarriers=32,
                    accepted_frames=1,
                    measurements=[{
                        "node_id": 7,
                        "connected": True,
                        "fresh": True,
                        "calibrated": True,
                        "sample_time": time.monotonic(),
                        "sample_age": 0.0,
                        "rssi_dbm": -61,
                        "noise_floor_dbm": -96,
                        "signal_quality": 0.8,
                        "frequency_mhz": 2437,
                    }])

        with tempfile.TemporaryDirectory() as directory:
            settings = SensingSettingsStore(
                os.path.join(directory, "sensing-settings.json"))
            settings.save_receiver_mode("esp-a", "rssi")
            store = Store(os.path.join(directory, "signals.db"))
            engine = SensingEngine(
                NoRssiBackend(), store=store, topology_config=config,
                sensing_settings_store=settings, csi_backend=EspRssiOnly(),
                calibrate_seconds=0, control_enabled=True)
            engine.set_sensing_mode("rssi")
            engine._stop = self._OneTick()
            try:
                with mock.patch("ravenscope.engine.time.sleep"):
                    engine._run()
                snapshot = engine.get_snapshot()
                self.assertEqual(engine._rssi_receiver_ids, [])
                self.assertEqual(snapshot["active_technology"], "rssi")
                self.assertTrue(snapshot["sensor_health"]["rssi"]["connected"])
                self.assertEqual(
                    snapshot["sensor_health"]["rssi"]["receiver_health"][0][
                        "rssi_dbm"], -61)
                history = store.signal_history(
                    time.time() - 10, time.time() + 1, points=20)
                self.assertEqual(len(history), 1)
                self.assertEqual(history[0]["signal_type"], "rssi")
                self.assertEqual(history[0]["attribution_level"], "receiver")
                self.assertEqual(history[0]["mean_rssi_dbm"], -61)
            finally:
                store.close()

    def test_process_confirmation_ignores_inactive_sensor_evidence(self):
        engine = SensingEngine(select_backend("simulate"), control_enabled=True)
        now = time.time()
        for index in range(9):
            engine.motion_confirmation.observe(
                "rssi", "inactive-rssi-path", now - 3.2 + index * 0.4,
                0.9, True, 0.28)
        self.assertTrue(engine.motion_confirmation.snapshot(
            now=now, active_sensors={"rssi"})["confirmed"])

        engine._process(
            Sample(ts=now, links={}, unit="dBm"), calibrating=False,
            push_sample=False, sensing_mode="csi",
            configured_mode="csi", active_technology="csi",
            advance_state=False)

        confirmation = engine.get_snapshot()["confirmation"]
        self.assertFalse(confirmation["confirmed"])
        self.assertEqual(confirmation["confirmed_sensors"], [])
        self.assertTrue(confirmation["sensors"]["rssi"]["confirmed"])

    def test_hybrid_reports_calibration_while_one_technology_is_unseen(self):
        class WaitingCsi:
            def set_node_configurations(self, *_args):
                pass

            def read(self):
                return CsiObservation(
                    configured=True, connected=False, fresh=False,
                    calibrated=False, calibration_state="unavailable",
                    signal_quality=None, motion_score=None, sample_age=None,
                    node_count=0, subcarriers=0, accepted_frames=0)

        config = load_topology_from_text(TopologyAndCsiTests.TOPOLOGY)
        backend = self._ReadBackend()
        engine = SensingEngine(
            backend, topology_config=config,
            rssi_backends={"laptop": backend}, csi_backend=WaitingCsi(),
            calibrate_seconds=30)
        engine._stop = self._OneTick()
        with mock.patch("ravenscope.engine.time.sleep"):
            engine._run()

        snapshot = engine.get_snapshot()
        self.assertEqual(snapshot["configured_sensing_mode"], "hybrid")
        self.assertEqual(snapshot["mode_status"], "calibrating")
        self.assertEqual(snapshot["state"], "CALIBRATING")
        self.assertTrue(snapshot["sensor_health"]["rssi"]["connected"])
        self.assertFalse(snapshot["sensor_health"]["rssi"]["calibrated"])
        self.assertFalse(snapshot["sensor_health"]["csi"]["connected"])

    def test_legacy_single_backend_remains_a_configured_rssi_path(self):
        backend = self._ReadBackend()
        engine = SensingEngine(
            backend, calibrate_seconds=0.0, control_enabled=True)
        engine._stop = self._OneTick()
        with mock.patch("ravenscope.engine.time.sleep"):
            engine._run()

        snapshot = engine.get_snapshot()
        self.assertEqual(snapshot["configured_sensing_mode"], "rssi")
        self.assertEqual(snapshot["mode_status"], "ready")
        self.assertEqual(snapshot["active_technology"], "rssi")
        self.assertEqual(
            snapshot["technology_diagnostics"]["rssi"]["configured_receivers"],
            1)
        self.assertEqual(
            snapshot["technology_diagnostics"]["rssi"]["calibrated_paths"], 1)

    def test_all_modes_are_accepted_and_mode_switch_clears_confirmation(self):
        engine = SensingEngine(select_backend("simulate"), control_enabled=True)
        for mode in ("csi", "rssi", "hybrid", "fallback"):
            with self.subTest(mode=mode):
                changed = engine.set_sensing_mode(mode)
                self.assertEqual(changed["configured_sensing_mode"], mode)
                if mode != "fallback":
                    self.assertIsNone(changed["active_technology"])
                    self.assertIn(
                        changed["mode_status"], ("unconfigured", "unknown"))
                self.assertFalse(changed["motion_confirmed"])
        self.assertTrue(engine.control_enabled)

    def test_unavailable_transition_tick_preserves_unknown_state(self):
        engine = SensingEngine(
            select_backend("simulate"), calibrate_seconds=0.0,
            control_enabled=True)
        engine._reset_decision_state("test transition", time.time())
        self.assertEqual(engine.get_snapshot()["state"], "UNKNOWN")

        engine._process(
            Sample(
                ts=time.time(),
                links={TopologyAndCsiTests.BSSID_A: -55.0}),
            calibrating=False, advance_state=False)

        self.assertEqual(engine.get_snapshot()["state"], "UNKNOWN")

    def test_csi_first_and_rssi_first_fallback_hysteresis(self):
        for priority, primary, secondary in (
                ("CSI_FIRST", "csi", "rssi"),
                ("RSSI_FIRST", "rssi", "csi")):
            with self.subTest(priority=priority):
                engine = SensingEngine(select_backend("simulate"))
                engine.fallback_priority = priority
                configured = {"rssi": True, "csi": True}
                healthy = {"rssi": True, "csi": True}
                active, _, _ = engine._resolve_fallback(
                    healthy, configured, now=0.0)
                self.assertEqual(active, primary)

                unhealthy = dict(healthy, **{primary: False})
                active, _, _ = engine._resolve_fallback(
                    unhealthy, configured, now=1.0)
                self.assertIsNone(active)
                active, _, _ = engine._resolve_fallback(
                    unhealthy, configured, now=2.49)
                self.assertIsNone(active)
                active, reason, changed = engine._resolve_fallback(
                    unhealthy, configured, now=2.5)
                self.assertEqual(active, secondary)
                self.assertTrue(changed)
                self.assertIn("Fallback active", reason)

                active, _, _ = engine._resolve_fallback(
                    healthy, configured, now=3.0)
                self.assertEqual(active, secondary)
                active, reason, _ = engine._resolve_fallback(
                    healthy, configured, now=8.0)
                self.assertEqual(active, secondary)
                self.assertIn("Restoring primary", reason)
                active, reason, changed = engine._resolve_fallback(
                    healthy, configured, now=12.5)
                self.assertEqual(active, primary)
                self.assertTrue(changed)
                self.assertIn("primary restored", reason)
                # A renewed primary outage fails over after its activation
                # delay; return-to-primary dwell must not delay failover.
                active, _, _ = engine._resolve_fallback(
                    unhealthy, configured, now=13.0)
                self.assertIsNone(active)
                active, _, changed = engine._resolve_fallback(
                    unhealthy, configured, now=14.5)
                self.assertEqual(active, secondary)
                self.assertTrue(changed)

    def test_fallback_both_unhealthy_and_intermittent_primary_recovery(self):
        engine = SensingEngine(select_backend("simulate"))
        engine.fallback_priority = "CSI_FIRST"
        configured = {"rssi": True, "csi": True}
        healthy = {"rssi": True, "csi": True}
        engine._resolve_fallback(healthy, configured, now=0.0)

        unhealthy = {"rssi": True, "csi": False}
        engine._resolve_fallback(unhealthy, configured, now=1.0)
        active, _, _ = engine._resolve_fallback(
            healthy, configured, now=1.8)
        self.assertEqual(active, "csi")
        engine._resolve_fallback(unhealthy, configured, now=2.0)
        active, _, _ = engine._resolve_fallback(
            unhealthy, configured, now=3.49)
        self.assertIsNone(active)
        active, _, _ = engine._resolve_fallback(
            unhealthy, configured, now=3.5)
        self.assertEqual(active, "rssi")

        both_unhealthy = {"rssi": False, "csi": False}
        active, reason, _ = engine._resolve_fallback(
            both_unhealthy, configured, now=4.0)
        self.assertIsNone(active)
        self.assertIn("not ready", reason)

    def test_simulation_suppresses_alarm_and_does_not_update_fingerprint(self):
        class FakeCsi:
            def set_node_configurations(self, *_args):
                pass

        config = load_topology_from_text(TopologyAndCsiTests.TOPOLOGY)
        engine = SensingEngine(
            LinuxBackend(access_points=topology_capture_allowlist(config)),
            topology_config=config, csi_backend=FakeCsi(),
            control_enabled=True)
        engine.armed = True
        engine.armed_at = time.time() - 100
        engine._confirmation_snapshot["confirmed"] = True
        engine.set_diagnostic_simulation("start", "csi")
        self.assertFalse(engine._alarm_status(MOTION, time.time())[1])
        with mock.patch.object(
                engine.fingerprint_manager, "observe",
                wraps=engine.fingerprint_manager.observe) as observe:
            engine._process(
                Sample(ts=time.time(), links={
                    TopologyAndCsiTests.BSSID_A: -50.0}),
                calibrating=True)
            observe.assert_not_called()
        self.assertTrue(engine.get_snapshot()["diagnostic_simulation"]["active"])
        engine.set_diagnostic_simulation("clear")
        self.assertFalse(engine.get_snapshot()["diagnostic_simulation"]["active"])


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
        # The monitor-facing activity state is gated while disarmed.
        with engine._lock:
            engine.snapshot.state = MOTION
            engine.snapshot.motion_confirmed = True
            engine._confirmation_snapshot["confirmed"] = True
            now = time.time()
            for timestamp in (now - 0.8, now - 0.4, now):
                engine.activity_state_window.observe(timestamp, MOTION)
        disarmed = engine.get_monitoring()
        self.assertEqual(
            disarmed, {
                "armed": False,
                "monitor_state": "DISARMED",
                "motion_estimated_location": None,
            })

        updates = []
        engine.add_listener(updates.append)
        armed = engine.set_armed(True)
        self.assertTrue(armed["armed"])
        self.assertGreater(armed["arming_remaining"], 0)
        self.assertFalse(armed["alarm_active"])
        self.assertTrue(updates[-1]["armed"])
        during_exit_delay = engine.get_monitoring()
        self.assertEqual(
            during_exit_delay, {
                "armed": True,
                "monitor_state": MOTION,
                "motion_estimated_location": None,
            })

        engine.armed_at = time.time() - 61
        engine._refresh_alarm_snapshot(time.time())
        active = engine.get_monitoring()
        self.assertEqual(
            active, {
                "armed": True,
                "monitor_state": MOTION,
                "motion_estimated_location": None,
            })

        disarmed = engine.set_armed(False)
        self.assertFalse(disarmed["armed"])
        self.assertFalse(disarmed["alarm_active"])
        self.assertEqual(disarmed["state"], MOTION)
        self.assertEqual(
            engine.get_monitoring(),
            {
                "armed": False,
                "monitor_state": "DISARMED",
                "motion_estimated_location": None,
            })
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


class AlarmHistoryTests(unittest.TestCase):
    def test_state_transitions_capture_armed_state_and_survive_reopen(self):
        with tempfile.TemporaryDirectory() as td:
            db = os.path.join(td, "activity-history.db")
            store = Store(db, retention_days=0)
            store.log_event(
                10.0, "activity_transition", "EMPTY->STILL", armed=False)
            store.log_event(11.0, "armed", "Alarm armed", armed=True)
            store.log_event(
                12.0, "activity_transition", "STILL->MOTION", armed=True)
            store.log_event(13.0, "disarmed", "Alarm disarmed", armed=False)
            store.log_event(
                14.0, "activity_transition", "MOTION->EMPTY", armed=False)

            rows = store.recent_alert_events()
            self.assertEqual(
                [(row["detail"], row["armed"]) for row in reversed(rows)],
                [
                    ("EMPTY->STILL", False),
                    ("Alarm armed", True),
                    ("STILL->MOTION", True),
                    ("Alarm disarmed", False),
                    ("MOTION->EMPTY", False),
                ],
            )
            self.assertTrue(all(
                "sent" not in row and "delivery_reason" not in row
                for row in rows))
            store.close()

            reopened = Store(db, retention_days=0)
            try:
                persisted = reopened.recent_alert_events()
                self.assertEqual(len(persisted), 5)
                self.assertEqual(persisted[0]["detail"], "MOTION->EMPTY")
            finally:
                reopened.close()

    def test_engine_records_arm_and_disarm_context(self):
        with tempfile.TemporaryDirectory() as td:
            store = Store(os.path.join(td, "arm-history.db"), retention_days=0)
            engine = SensingEngine(
                select_backend("simulate"), store=store,
                control_enabled=True, exit_delay_seconds=0)
            engine.set_armed(True)
            engine.set_armed(False)

            rows = store.recent_alert_events()
            self.assertEqual(
                [(row["kind"], row["armed"]) for row in reversed(rows)],
                [("armed", True), ("disarmed", False)],
            )
            store.close()

    def test_engine_room_transitions_record_arm_status(self):
        with tempfile.TemporaryDirectory() as td:
            store = Store(
                os.path.join(td, "transition-arm-history.db"),
                retention_days=0)
            engine = SensingEngine(
                select_backend("simulate"), store=store,
                control_enabled=True,
                state_cfg=StateConfig(debounce=1, empty_hold=0.0))
            engine.room.state = EMPTY
            engine.snapshot.state = EMPTY
            engine._monitoring_activity_state = EMPTY

            def process(energy):
                engine._process(
                    Sample(ts=time.time() + len(store.recent_events()) * 0.01),
                    calibrating=False,
                    energy_override=energy, push_sample=False,
                    sensing_mode="rssi", active_technology="rssi",
                    configured_mode="rssi", advance_state=True)

            for _ in range(3):
                process(0.4)
            engine.set_armed(True)
            for _ in range(3):
                process(0.9)

            rows = [
                row for row in reversed(store.recent_alert_events())
                if (row["kind"] == "activity_transition" and
                    row["detail"].endswith(("->MOTION", "->ACTIVE")))
            ]
            self.assertEqual(
                [(row["detail"], row["armed"]) for row in rows],
                [("STILL->MOTION", False), ("MOTION->ACTIVE", True)],
            )
            store.close()

    def test_legacy_state_transitions_keep_unknown_arm_context(self):
        with tempfile.TemporaryDirectory() as td:
            db = os.path.join(td, "legacy-history.db")
            conn = sqlite3.connect(db)
            conn.execute(
                "CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "ts REAL NOT NULL, kind TEXT NOT NULL, detail TEXT)")
            conn.executemany(
                "INSERT INTO events (ts,kind,detail) VALUES (?,?,?)",
                [
                    (time.time() - 4, "transition", "EMPTY->STILL"),
                    (time.time() - 3, "armed", "Alarm armed"),
                    (time.time() - 2, "transition", "STILL->MOTION"),
                    (time.time() - 1, "disarmed", "Alarm disarmed"),
                    (time.time(), "transition", "MOTION->EMPTY"),
                ],
            )
            conn.commit()
            conn.close()

            store = Store(db, retention_days=0)
            try:
                rows = [
                    row for row in reversed(store.recent_alert_events())
                    if row["kind"] == "transition"
                ]
                self.assertEqual(
                    [(row["detail"], row["armed"]) for row in rows],
                    [
                        ("EMPTY->STILL", None),
                        ("STILL->MOTION", None),
                        ("MOTION->EMPTY", None),
                    ],
                )
            finally:
                store.close()


class DspEngineAndStoreTests(unittest.TestCase):
    def test_snapshot_exposes_configured_sample_interval(self):
        engine = SensingEngine(select_backend("simulate"), interval=2.5)

        self.assertEqual(
            engine.get_snapshot()["sample_interval_seconds"], 2.5)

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
            physical_aps={bssid: "Example room B"},
            bands={bssid: "5 GHz"},
            frequencies_mhz={bssid: 5180},
            primary=bssid,
        ), calibrating=True)
        link = eng.get_snapshot()["links"][0]
        self.assertEqual(link["physical_ap"], "Example room B")
        self.assertEqual(link["band"], "5 GHz")
        replacement = "AA:BB:CC:00:00:02"
        eng._process(Sample(
            ts=now + 0.01,
            links={replacement: -56.0},
            physical_aps={replacement: "Example room B"},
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

    def test_room_state_motion_override_keeps_other_boundaries(self):
        room = RoomState(StateConfig(debounce=1, empty_hold=0.0))
        self.assertEqual(
            room.update(0.25, now=1.0, motion_enter=0.20),
            (MOTION, "EMPTY->MOTION"))
        room = RoomState(StateConfig(debounce=1, empty_hold=0.0))
        self.assertEqual(
            room.update(0.25, now=1.0, motion_enter=0.30),
            (STILL, "EMPTY->STILL"))
        self.assertEqual(
            room.update(0.70, now=2.0, motion_enter=0.30),
            (ACTIVE, "STILL->ACTIVE"))
        room = RoomState(StateConfig(debounce=1, empty_hold=0.0))
        self.assertEqual(
            room.update(0.25, now=1.0, motion_enter=0.20),
            (MOTION, "EMPTY->MOTION"))
        self.assertEqual(
            room.update(0.17, now=2.0, motion_enter=0.20), (MOTION, None))
        self.assertEqual(
            room.update(0.13, now=3.0, motion_enter=0.20),
            (STILL, "MOTION->STILL"))

    def test_room_state_uses_complete_thresholds_with_hysteresis_and_debounce(self):
        for thresholds in (
                {"still_enter": 0.10, "motion_enter": 0.30,
                 "active_enter": 0.70},
                {"still_enter": 0.20, "motion_enter": 0.45,
                 "active_enter": 0.85}):
            with self.subTest(thresholds=thresholds):
                room = RoomState(StateConfig(
                    hysteresis=0.05, debounce=2, empty_hold=0.0))
                self.assertEqual(room.update(
                    thresholds["still_enter"], now=1.0,
                    thresholds=thresholds), (EMPTY, None))
                self.assertEqual(room.update(
                    thresholds["still_enter"], now=1.1,
                    thresholds=thresholds), (STILL, "EMPTY->STILL"))
                self.assertEqual(room.update(
                    thresholds["motion_enter"], now=1.2,
                    thresholds=thresholds), (STILL, None))
                self.assertEqual(room.update(
                    thresholds["motion_enter"], now=1.3,
                    thresholds=thresholds), (MOTION, "STILL->MOTION"))
                self.assertEqual(room.update(
                    thresholds["active_enter"], now=1.4,
                    thresholds=thresholds), (MOTION, None))
                self.assertEqual(room.update(
                    thresholds["active_enter"], now=1.5,
                    thresholds=thresholds), (ACTIVE, "MOTION->ACTIVE"))

                active_exit = thresholds["active_enter"] - 0.05
                self.assertEqual(room.update(
                    active_exit + 0.01, now=1.6,
                    thresholds=thresholds), (ACTIVE, None))
                self.assertEqual(room.update(
                    active_exit - 0.01, now=1.7,
                    thresholds=thresholds), (ACTIVE, None))
                self.assertEqual(room.update(
                    active_exit - 0.01, now=1.8,
                    thresholds=thresholds), (MOTION, "ACTIVE->MOTION"))

                motion_exit = thresholds["motion_enter"] - 0.05
                self.assertEqual(room.update(
                    motion_exit - 0.01, now=1.9,
                    thresholds=thresholds), (MOTION, None))
                self.assertEqual(room.update(
                    motion_exit - 0.01, now=2.0,
                    thresholds=thresholds), (STILL, "MOTION->STILL"))

                still_exit = max(0.0, thresholds["still_enter"] - 0.05)
                below_still = max(0.0, still_exit - 0.01)
                self.assertEqual(room.update(
                    below_still, now=2.1, thresholds=thresholds),
                    (STILL, None))
                self.assertEqual(room.update(
                    below_still, now=2.2, thresholds=thresholds),
                    (EMPTY, "STILL->EMPTY"))

    def test_room_state_rejects_invalid_complete_thresholds(self):
        room = RoomState()
        for thresholds in (
                {"still_enter": 0.2, "motion_enter": 0.2,
                 "active_enter": 0.8},
                {"still_enter": -0.1, "motion_enter": 0.2,
                 "active_enter": 0.8},
                {"still_enter": 0.1, "motion_enter": 1.0,
                 "active_enter": 1.0}):
            with self.subTest(thresholds=thresholds):
                with self.assertRaises(ValueError):
                    room.update(0.3, thresholds=thresholds)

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

    def test_occupancy_by_hour_averages_activity_over_seven_days(self):
        with tempfile.TemporaryDirectory() as td:
            store = Store(os.path.join(td, "occupancy.db"))
            try:
                now = time.time()
                samples = [
                    (now - 8 * 86400, 1.0),
                    (now - 2 * 86400, 0.2),
                    (now - 86400, 0.6),
                ]
                for ts, energy in samples:
                    store.log_sample(ts, energy, MOTION, 1)
                expected = [[] for _ in range(24)]
                for ts, energy in samples[1:]:
                    expected[time.localtime(ts).tm_hour].append(energy)
                with mock.patch("ravenscope.store.time.time", return_value=now):
                    buckets = store.occupancy_by_hour(7)
            finally:
                store.close()

        self.assertEqual(len(buckets), 24)
        for hour, energies in enumerate(expected):
            average = sum(energies) / len(energies) if energies else 0.0
            self.assertAlmostEqual(buckets[hour], average)

    def test_motion_history_and_occupancy_filter_by_sensing_mode(self):
        with tempfile.TemporaryDirectory() as td:
            store = Store(os.path.join(td, "mode-history.db"))
            try:
                now = time.time()
                store.log_sample(
                    now, 0.2, STILL, 1, sensing_mode="rssi", min_interval=0)
                store.log_sample(
                    now + 2, 0.8, MOTION, 1,
                    sensing_mode="csi", min_interval=0)
                store.log_sample(
                    now + 4, 0.6, MOTION, 1,
                    sensing_mode="hybrid", min_interval=0)
                self.assertEqual(
                    len(store.recent_samples(60, sensing_mode="rssi")), 1)
                self.assertEqual(
                    len(store.recent_samples(60, sensing_mode="csi")), 1)
                self.assertEqual(
                    len(store.recent_samples(60, sensing_mode="hybrid")), 1)
                with mock.patch("ravenscope.store.time.time", return_value=now):
                    rssi_occupancy = store.occupancy_by_hour(
                        7, sensing_mode="rssi")
                    csi_occupancy = store.occupancy_by_hour(
                        7, sensing_mode="csi")
                hour = time.localtime(now).tm_hour
                self.assertAlmostEqual(rssi_occupancy[hour], 0.2)
                self.assertAlmostEqual(csi_occupancy[hour], 0.8)
            finally:
                store.close()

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

    def test_store_migrates_signal_rows_to_nullable_receiver_identity(self):
        with tempfile.TemporaryDirectory() as td:
            db = os.path.join(td, "receiver-scope-migration.db")
            conn = sqlite3.connect(db)
            conn.execute("""
                CREATE TABLE signal_link_samples (
                    ts REAL NOT NULL,
                    link_id TEXT NOT NULL,
                    access_point_id TEXT NOT NULL,
                    bssid TEXT NOT NULL,
                    receiver_id TEXT NOT NULL,
                    receiver_name TEXT NOT NULL,
                    receiver_location TEXT NOT NULL,
                    signal_type TEXT NOT NULL,
                    value REAL NOT NULL,
                    baseline REAL,
                    quality REAL,
                    metric TEXT NOT NULL,
                    unit TEXT NOT NULL,
                    PRIMARY KEY (ts, link_id)
                )
            """)
            conn.execute(
                "INSERT INTO signal_link_samples VALUES "
                "(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (1000.0, "receiver|02:00:00:00:00:01|csi", "ap-1",
                 "02:00:00:00:00:01", "receiver", "Receiver", "Room",
                 "csi", 0.2, 0.1, 0.8, "motion_score", "score"))
            conn.commit()
            conn.close()

            store = Store(db, retention_days=0)
            try:
                with store._lock:
                    columns = {
                        row[1]: row
                        for row in store._conn.execute(
                            "PRAGMA table_info(signal_link_samples)")
                    }
                    migrated = store._conn.execute(
                        "SELECT attribution_level,protocol,node_id,motion_score "
                        "FROM signal_link_samples").fetchone()
                self.assertEqual(columns["bssid"][3], 0)
                self.assertEqual(columns["access_point_id"][3], 0)
                self.assertEqual(
                    migrated, ("transmitter", "", None, None))
                history = store.signal_history(999, 1001)
                self.assertEqual(len(history), 1)
                self.assertEqual(history[0]["motion_score"], 0.2)
                self.assertIsNone(history[0]["min_frequency_mhz"])
                self.assertIsNone(history[0]["mean_log_amplitude_delta"])
                self.assertIsNone(history[0]["min_ppdu_type"])
                self.assertIsNone(history[0]["min_frame_flags"])
                self.assertEqual(history[0]["sequence_diagnostic_samples"], 0)
            finally:
                store.close()

    def test_store_prunes_expired_signal_history_before_rebuild_migration(self):
        with tempfile.TemporaryDirectory() as td:
            db = os.path.join(td, "pruned-migration.db")
            now = time.time()
            conn = sqlite3.connect(db)
            conn.execute("""
                CREATE TABLE signal_link_samples (
                    ts REAL NOT NULL,
                    link_id TEXT NOT NULL,
                    access_point_id TEXT NOT NULL,
                    bssid TEXT NOT NULL,
                    receiver_id TEXT NOT NULL,
                    receiver_name TEXT NOT NULL,
                    receiver_location TEXT NOT NULL,
                    signal_type TEXT NOT NULL,
                    value REAL NOT NULL,
                    baseline REAL,
                    quality REAL,
                    metric TEXT NOT NULL,
                    unit TEXT NOT NULL,
                    PRIMARY KEY (ts, link_id)
                )
            """)
            for ts in (now - 2 * 86400, now - 3600):
                conn.execute(
                    "INSERT INTO signal_link_samples VALUES "
                    "(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (ts, f"receiver|{ts}", "ap-1",
                     "02:00:00:00:00:01", "receiver", "Receiver", "Room",
                     "csi", 0.2, 0.1, 0.8, "motion_score", "score"))
            conn.commit()
            conn.close()

            store = Store(db, retention_days=1)
            try:
                with store._lock:
                    rows = store._conn.execute(
                        "SELECT ts FROM signal_link_samples").fetchall()
                self.assertEqual(len(rows), 1)
                self.assertAlmostEqual(rows[0][0], now - 3600)
            finally:
                store.close()

    def test_store_marks_legacy_fingerprint_signatures_as_version_one(self):
        with tempfile.TemporaryDirectory() as td:
            db = os.path.join(td, "legacy-fingerprint-schema.db")
            conn = sqlite3.connect(db)
            conn.executescript("""
                CREATE TABLE fingerprint_sessions (
                    session_id TEXT PRIMARY KEY,
                    room_id TEXT NOT NULL,
                    activity TEXT NOT NULL,
                    started_at REAL NOT NULL,
                    ended_at REAL,
                    status TEXT NOT NULL
                );
                CREATE TABLE fingerprint_features (
                    session_id TEXT NOT NULL,
                    ts REAL NOT NULL,
                    receiver_id TEXT NOT NULL,
                    transmitter_bssid TEXT NOT NULL,
                    measurement_type TEXT NOT NULL,
                    feature_name TEXT NOT NULL,
                    value REAL NOT NULL,
                    path_signature TEXT NOT NULL,
                    PRIMARY KEY (
                        session_id, ts, receiver_id, transmitter_bssid,
                        measurement_type, feature_name
                    )
                );
                INSERT INTO fingerprint_sessions VALUES
                    ('legacy', 'Example room C', 'MOTION', 1000, 1100, 'complete');
                INSERT INTO fingerprint_features VALUES
                    ('legacy', 1050, 'esp-a', '02:00:00:00:00:01',
                     'csi', 'motion_score', 0.4, 'legacy-signature');
            """)
            conn.commit()
            conn.close()

            store = Store(db, retention_days=0)
            try:
                rows = store.fingerprint_feature_rows()
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["path_signature"],
                                 "legacy-signature")
                self.assertEqual(rows[0]["path_signature_version"], 1)
            finally:
                store.close()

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
                    "rssi_dbm": int(raw),
                    "rssi_baseline_dbm": baseline,
                    "rssi_deviation_db": raw - baseline,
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
            self.assertAlmostEqual(
                points[0]["mean_rssi_baseline_dbm"], -62.25)
            self.assertAlmostEqual(points[0]["mean_rssi_deviation_db"], 2.75)
            self.assertAlmostEqual(
                points[1]["mean_rssi_baseline_dbm"], -61.0)
            self.assertAlmostEqual(points[1]["mean_rssi_deviation_db"], 6.0)
            self.assertEqual(points[0]["unit"], "dBm")
            self.assertEqual(points[0]["ap_name"], "Example AP")
            self.assertEqual(points[0]["location"], "Example location")
            self.assertEqual(points[0]["receiver_id"], "receiver-1")
            store.close()

    def test_csi_history_preserves_score_diagnostics_and_frequency_changes(self):
        with tempfile.TemporaryDirectory() as td:
            store = Store(os.path.join(td, "csi-diagnostics.db"))
            rows = []
            for ts, frequency, delta, changes in (
                    (3000.0, 2437, 0.05, 4),
                    (3000.5, 2462, 0.50, 5)):
                rows.append({
                    "ts": ts,
                    "link_id": "esp-a|receiver-level|csi",
                    "access_point_id": None,
                    "bssid": None,
                    "receiver_id": "esp-a",
                    "receiver_name": "ESP receiver",
                    "receiver_location": "Room",
                    "signal_type": "csi",
                    "attribution_level": "receiver",
                    "protocol": "ADR-018",
                    "node_id": 7,
                    "value": 0.0 if delta < 0.1 else 1.0,
                    "baseline": None,
                    "quality": 0.9,
                    "metric": "motion_score",
                    "unit": "score (0–1)",
                    "frequency_mhz": frequency,
                    "rssi_dbm": -45 if ts == 3000.0 else -49,
                    "noise_floor_dbm": -95 if ts == 3000.0 else -96,
                    "log_amplitude_delta_p10": (
                        0.01 if ts == 3000.0 else 0.20),
                    "log_amplitude_delta_p90": (
                        0.10 if ts == 3000.0 else 0.60),
                    "log_amplitude_delta_max": (
                        0.20 if ts == 3000.0 else 0.80),
                    "shadow_history_frames": (
                        32 if ts == 3000.0 else 1),
                    "shadow_log_amplitude_variance": (
                        0.04 if ts == 3000.0 else None),
                    "shadow_normalized_change": (
                        0.12 if ts == 3000.0 else None),
                    "shadow_phase_circular_variance": (
                        0.02 if ts == 3000.0 else None),
                    "shadow_phase_change_rms": (
                        0.03 if ts == 3000.0 else None),
                    "shadow_phase_valid_subcarriers": (
                        32 if ts == 3000.0 else 31),
                    "ppdu_type": 0 if ts == 3000.0 else 2,
                    "antennas": 1 if ts == 3000.0 else 2,
                    "subcarriers": 32 if ts == 3000.0 else 16,
                    "previous_antennas": None if ts == 3000.0 else 1,
                    "previous_subcarriers": None if ts == 3000.0 else 32,
                    "previous_frequency_mhz": (
                        None if ts == 3000.0 else 2437),
                    "previous_ppdu_type": None if ts == 3000.0 else 0,
                    "previous_frame_flags": None if ts == 3000.0 else 0,
                    "comparison_shape_changed": (
                        None if ts == 3000.0 else True),
                    "comparison_metadata_changed": (
                        None if ts == 3000.0 else True),
                    "comparison_change_fields": (
                        None if ts == 3000.0 else
                        ["antenna_count", "subcarriers"]),
                    "log_amplitude_delta": delta,
                    "calibration_noise_floor": 0.04,
                    "motion_delta_threshold": 0.071,
                    "motion_delta_saturation": 0.411,
                    "frequency_change_count": changes,
                    "frame_flags": 0 if ts == 3000.0 else 0x01,
                    "last_sequence_advance": (
                        None if ts == 3000.0 else 3),
                    "sequence_gap_events": 0 if ts == 3000.0 else 1,
                    "sequence_missing_frames": 0 if ts == 3000.0 else 2,
                })
            inserted = store.log_signal_measurements(
                rows, [("esp-a", None, "csi")])
            self.assertEqual(inserted, 2)

            history = store.signal_history(
                2999, 3001, points=1, stale_after=2)
            self.assertEqual(len(history), 1)
            row = history[0]
            self.assertEqual(row["min_frequency_mhz"], 2437)
            self.assertEqual(row["max_frequency_mhz"], 2462)
            self.assertEqual(row["frequency_change_count"], 5)
            self.assertEqual(row["frequency_changes"], 1)
            self.assertAlmostEqual(row["mean_log_amplitude_delta"], 0.275)
            self.assertAlmostEqual(row["mean_log_amplitude_delta_p10"], 0.105)
            self.assertAlmostEqual(row["mean_log_amplitude_delta_p90"], 0.35)
            self.assertAlmostEqual(row["max_log_amplitude_delta_max"], 0.80)
            self.assertEqual(row["max_shadow_history_frames"], 32)
            self.assertAlmostEqual(
                row["mean_shadow_log_amplitude_variance"], 0.04)
            self.assertAlmostEqual(
                row["max_shadow_log_amplitude_variance"], 0.04)
            self.assertEqual(row["shadow_variance_samples"], 1)
            self.assertAlmostEqual(row["mean_shadow_normalized_change"], 0.12)
            self.assertAlmostEqual(row["max_shadow_normalized_change"], 0.12)
            self.assertAlmostEqual(
                row["mean_shadow_phase_circular_variance"], 0.02)
            self.assertAlmostEqual(
                row["max_shadow_phase_circular_variance"], 0.02)
            self.assertEqual(row["shadow_phase_variance_samples"], 1)
            self.assertAlmostEqual(row["mean_shadow_phase_change_rms"], 0.03)
            self.assertAlmostEqual(row["max_shadow_phase_change_rms"], 0.03)
            self.assertEqual(row["mean_shadow_phase_valid_subcarriers"], 31.5)
            self.assertEqual(row["max_shadow_phase_valid_subcarriers"], 32)
            self.assertEqual(row["min_csi_rssi_dbm"], -49)
            self.assertEqual(row["max_csi_rssi_dbm"], -45)
            self.assertEqual(row["min_csi_noise_floor_dbm"], -96)
            self.assertEqual(row["max_csi_noise_floor_dbm"], -95)
            self.assertAlmostEqual(row["mean_calibration_noise_floor"], 0.04)
            self.assertAlmostEqual(row["mean_motion_delta_threshold"], 0.071)
            self.assertAlmostEqual(row["mean_motion_delta_saturation"], 0.411)
            self.assertEqual(row["min_frame_flags"], 0)
            self.assertEqual(row["max_frame_flags"], 0x01)
            self.assertEqual(row["frame_flag_samples"], 2)
            self.assertEqual(row["nonzero_frame_flag_samples"], 1)
            self.assertEqual(row["min_ppdu_type"], 0)
            self.assertEqual(row["max_ppdu_type"], 2)
            self.assertEqual(row["ppdu_type_samples"], 2)
            self.assertEqual(row["min_antenna_count"], 1)
            self.assertEqual(row["max_antenna_count"], 2)
            self.assertEqual(row["min_subcarriers"], 16)
            self.assertEqual(row["max_subcarriers"], 32)
            self.assertEqual(row["min_previous_antennas"], 1)
            self.assertEqual(row["max_previous_antennas"], 1)
            self.assertEqual(row["min_previous_subcarriers"], 32)
            self.assertEqual(row["max_previous_subcarriers"], 32)
            self.assertEqual(row["min_previous_frequency_mhz"], 2437)
            self.assertEqual(row["max_previous_frequency_mhz"], 2437)
            self.assertEqual(row["comparison_shape_changes"], 1)
            self.assertEqual(row["comparison_metadata_changes"], 1)
            self.assertEqual(row["comparison_metadata_samples"], 1)
            self.assertEqual(
                row["comparison_change_fields"],
                '["antenna_count","subcarriers"]')
            self.assertEqual(row["min_sequence_advance"], 3)
            self.assertEqual(row["max_sequence_advance"], 3)
            self.assertEqual(row["sequence_diagnostic_samples"], 2)
            self.assertEqual(row["sequence_gap_events"], 1)
            self.assertEqual(row["sequence_missing_frames"], 2)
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

    def test_monitoring_api_exposes_arm_gated_state_and_location(self):
        engine = SensingEngine(
            select_backend("simulate"), control_enabled=True)
        with engine._lock:
            engine.snapshot.state = MOTION
            engine.snapshot.motion_confirmed = True
            now = time.time()
            for timestamp in (now - 0.8, now - 0.4, now):
                engine.activity_state_window.observe(timestamp, MOTION)
        handler_cls = type("MonitoringHandler", (_Handler,), {
            "engine": engine,
            "store": None,
        })

        raw = self._dispatch_get(handler_cls, "/api/monitoring")
        payload = json.loads(raw.split(b"\r\n\r\n", 1)[1])
        self.assertEqual(payload, {
            "armed": False,
            "monitor_state": "DISARMED",
            "motion_estimated_location": None,
        })
        removed = self._dispatch_get(handler_cls, "/api/motion")
        self.assertIn(b"404 Not Found", removed.splitlines()[0])

        with engine._lock:
            engine.snapshot.armed = True
            engine.snapshot.fingerprint = {
                "decision": "localized", "room_id": "Example room A",
            }
        armed = json.loads(self._dispatch_get(
            handler_cls, "/api/monitoring").split(b"\r\n\r\n", 1)[1])
        self.assertEqual(armed, {
            "armed": True,
            "monitor_state": MOTION,
            "motion_estimated_location": "Example room A",
        })

        with engine._lock:
            engine.snapshot.state = STILL
            engine.activity_state_window.configure(3, 3)
        still = engine.get_monitoring()
        self.assertIsNone(still["motion_estimated_location"])

    def test_activity_history_api_has_transition_arm_context_not_delivery(self):
        with tempfile.TemporaryDirectory() as td:
            store = Store(os.path.join(td, "activity-api.db"), retention_days=0)
            engine = SensingEngine(select_backend("simulate"), store=store)
            store.log_event(
                time.time(), "activity_transition",
                "EMPTY->MOTION", armed=True,
                motion_estimated_location="Example room A")
            store.log_event(
                time.time() + 1, "location_transition",
                "UNKNOWN->Example room A", armed=True,
                motion_estimated_location="Example room A")
            store.log_event(
                time.time() + 2, "transition", "ACTIVE->STILL",
                armed=False)
            handler_cls = type("ActivityHistoryHandler", (_Handler,), {
                "engine": engine, "store": store,
            })
            response = self._dispatch_get(handler_cls, "/api/alert-history")
            payload = json.loads(response.split(b"\r\n\r\n", 1)[1])
            by_kind = {row["kind"]: row for row in payload["alerts"]}
            row = by_kind["activity_transition"]
            location = by_kind["location_transition"]
            room_state = by_kind["transition"]
            self.assertEqual(row["detail"], "EMPTY->MOTION")
            self.assertIs(row["armed"], True)
            self.assertEqual(row["motion_estimated_location"], "Example room A")
            self.assertEqual(room_state["detail"], "ACTIVE->STILL")
            self.assertIs(room_state["armed"], False)
            self.assertEqual(
                location["motion_estimated_location"], "Example room A")
            self.assertEqual(location["detail"], "UNKNOWN->Example room A")
            self.assertNotIn("sent", row)
            self.assertNotIn("delivery_reason", row)
            self.assertIn("T", row["timestamp"])
            store.close()

    def test_motion_location_changes_are_recorded_while_state_stays_motion(self):
        with tempfile.TemporaryDirectory() as td:
            store = Store(
                os.path.join(td, "motion-location-history.db"),
                retention_days=0)
            engine = SensingEngine(
                select_backend("simulate"), store=store,
                control_enabled=True)
            now = time.time()
            with engine._lock:
                engine.armed = True
                engine.snapshot.armed = True
                engine.snapshot.state = MOTION
                engine.room.state = MOTION
                engine._monitoring_activity_state = MOTION
                for timestamp in (now - 0.8, now - 0.4, now):
                    engine.activity_state_window.observe(timestamp, MOTION)

            def process(room, timestamp):
                with mock.patch.object(
                        engine.fingerprint_manager, "observe",
                        return_value={
                            "decision": "localized", "room_id": room,
                        }):
                    engine._process(
                        Sample(ts=timestamp), calibrating=False,
                        push_sample=False, advance_state=False,
                        sensing_mode="rssi", active_technology="rssi",
                        configured_mode="rssi")

            process("Example room A", now)
            process("Example room A", now + 0.4)
            process("Example room B", now + 0.8)

            location_events = [
                row for row in reversed(store.recent_alert_events())
                if row["kind"] == "location_transition"
            ]
            self.assertEqual(
                [row["detail"] for row in location_events],
                ["UNKNOWN->Example room A", "Example room A->Example room B"])
            self.assertEqual(
                [row["motion_estimated_location"] for row in location_events],
                ["Example room A", "Example room B"])
            self.assertEqual(
                engine.get_monitoring()["motion_estimated_location"],
                "Example room B")
            store.close()

    def test_recalibrate_pair_api_accepts_rssi_and_receiver_level_csi(self):
        class FakeCsi:
            def __init__(self):
                self.reset_routes = []

            def set_node_configurations(self, *_args):
                pass

            def reset_measurement(self, node_id):
                self.reset_routes.append((node_id,))

        config = load_topology_from_text(TopologyAndCsiTests.TOPOLOGY)
        csi = FakeCsi()
        engine = SensingEngine(
            LinuxBackend(access_points=topology_capture_allowlist(config)),
            topology_config=config, csi_backend=csi, control_enabled=True)
        handler_cls = type("PairCalibrationHandler", (_Handler,), {
            "engine": engine,
            "store": None,
            "control_password": None,
        })
        for payload in (
                {
                    "receiver_id": "laptop",
                    "bssid": TopologyAndCsiTests.BSSID_A,
                    "measurement": "rssi",
                },
                {
                    "receiver_id": "esp-a",
                    "measurement": "csi",
                    "attribution_level": "receiver",
                }):
            response = self._dispatch_post(
                handler_cls, "/api/recalibrate", payload)
            self.assertIn(b"200 OK", response.splitlines()[0])
        self.assertEqual(csi.reset_routes, [(7,)])

    def test_csi_algorithm_api_validates_and_forwards_receiver_selection(self):
        class FakeEngine:
            control_enabled = True

            def __init__(self):
                self.calls = []

            def set_csi_algorithm(self, receiver_id, algorithm):
                if algorithm not in ("ravenscope", "ruview_reference"):
                    raise ValueError(
                        "CSI algorithm must be ravenscope or ruview_reference")
                self.calls.append((receiver_id, algorithm))
                return {"receiver_id": receiver_id, "csi_algorithm": algorithm}

        engine = FakeEngine()
        handler_cls = type("CsiAlgorithmHandler", (_Handler,), {
            "engine": engine, "store": None, "control_password": None,
        })
        response = self._dispatch_post(
            handler_cls, "/api/csi-algorithm", {
                "receiver_id": "esp-a",
                "algorithm": "ruview_reference",
            })
        self.assertIn(b"200 OK", response.splitlines()[0])
        self.assertEqual(engine.calls, [("esp-a", "ruview_reference")])

        invalid = self._dispatch_post(
            handler_cls, "/api/csi-algorithm", {
                "receiver_id": "esp-a",
                "algorithm": "unknown",
            })
        self.assertIn(b"400 Bad Request", invalid.splitlines()[0])
        self.assertEqual(engine.calls, [("esp-a", "ruview_reference")])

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
                self.assertIn(".emitter-card-grid", html)
                self.assertIn("bssid-details", html)
                self.assertIn("AP installation location", html)
                self.assertIn("Movement location is not estimated", html)
                self.assertIn(
                    "receiver-level CSI spots represent CSI receivers",
                    html)
                self.assertIn(
                    "do not triangulate movement",
                    html)
                self.assertIn('id="arm-toggle"', html)
                self.assertIn("showArmControl", html)
                self.assertIn("fetchControlled('/api/control'", html)
                self.assertIn("CSI motion algorithm", html)
                self.assertIn("/api/csi-algorithm", html)
                self.assertIn("const existing=new Map([...sensorCards.querySelectorAll(", html)
                self.assertIn("existing.delete(receiver.id)", html)
                self.assertIn("updateSensorCardTelemetry", html)
                self.assertIn("const visibleReceivers=receivers;", html)
                self.assertIn("const receiverLinks=allLinks.filter(", html)
                self.assertIn("rssi_baseline_dbm", html)
                self.assertIn("mean_rssi_deviation_db", html)
                self.assertIn("raw_rssi_dbm", html)
                self.assertIn("Frame RSSI", html)
                self.assertIn("ruview_reference", html)
                self.assertIn('id="control-password" type="password"', html)
                self.assertIn('id="control-password-eye"', html)
                self.assertIn("Incorrect password. Please try again.", html)
                self.assertIn("Configured emitters", html)
                self.assertIn("Edit BSSID preference", html)
                self.assertIn("Receiver-specific BSSID preferences", html)
                self.assertNotIn("Open receiver BSSID control", html)
                self.assertIn(
                    "Receiver-level ESP32 measurements · separate from emitter routes",
                    html)
                for tab in (
                        "overview", "signals", "rooms", "history", "settings"):
                    self.assertIn(f'id="tab-button-{tab}"', html)
                    self.assertIn(f'id="tab-{tab}"', html)
                for tab in (
                        "detection", "receivers", "calibration", "alarms",
                        "diagnostics"):
                    self.assertIn(f'id="settings-tab-button-{tab}"', html)
                    self.assertIn(f'id="settings-tab-{tab}"', html)
                self.assertIn('id="scope-bssid-status"', html)
                self.assertIn("configuredBssidInventory", html)
                self.assertIn("function radarLinksForSnapshot", html)
                self.assertIn("function radarDotIntensity", html)
                self.assertIn("function radarRssiValue(row)", html)
                self.assertIn("radio_readings:radioReadings", html)
                self.assertIn("RSSI by radio:", html)
                self.assertIn("frameRssiContext", html)
                self.assertIn(
                    "receiver-level; not assigned to this AP", html)
                self.assertIn("activeMode==='rssi'?[]", html)
                self.assertIn(
                    "no fresh AP-specific RSSI measurement", html)
                self.assertIn("function receiverSupportedMeasurements(receiver)", html)
                self.assertIn(
                    "receiver.measurements?.[measurement]?.supported===true",
                    html)
                self.assertIn("/api/receiver-measurements", html)
                self.assertIn(
                    "saveReceiverMeasurement(receiver.id,measurement,toggle.checked)",
                    html)
                self.assertIn("receiverCsiCalibrationDiagnostic(receiver,d)", html)
                self.assertNotIn('data-control-kind="receiver-mode"', html)
                self.assertNotIn("Combined · CSI + RSSI", html)
                startup = html.split(
                    "renderHeat(new Array(24).fill(0));", 1)[1]
                self.assertLess(
                    startup.index("connect();"),
                    startup.index("loadHistory(true);"))
                self.assertNotIn("loadHistory(true).finally", html)
                self.assertIn("monitoringTechnologies(snapshot)", html)
                self.assertIn("const receiverRows=rows;", html)
                csi_scope = html.split("const csiLinks=", 1)[1].split(
                    "return result;", 1)[0]
                self.assertLess(
                    csi_scope.index("const best=receiverRows.reduce"),
                    csi_scope.index("if(!best&&!hasRecentLiveEvidence(nodeHealth))"))
                self.assertIn("if(technologies.includes('rssi'))", html)
                self.assertIn("if(technologies.includes('csi'))", html)
                self.assertIn("function hasRecentLiveEvidence(row)", html)
                self.assertIn("age<=3", html)
                self.assertIn("freshRssiNames", html)
                self.assertIn("hasRecentLiveEvidence(node)", html)
                self.assertIn(
                    "receiver-level only; no per-emitter CSI score", html)
                self.assertNotIn(
                    "if(snapshot.sensing_mode!=='csi')return snapshot.links||[];",
                    html)
                self.assertIn(
                    "showAll?['rssi','csi']:monitoringTechnologies(d)",
                    html)
                self.assertIn("(rssi+95)/55", html)
                self.assertIn("Operating channel:", html)
                self.assertIn("Show all technologies (troubleshooting)", html)
                self.assertIn("historyMode", html)
                self.assertIn("row.signal_type==='csi'", html)
                self.assertIn("CSI motion score:", html)
                self.assertIn("not-seen", html)
                self.assertIn("sensing_routes", html)
                self.assertIn(
                    "observedRoutes:enabledRoutes.filter", html)
                self.assertIn(
                    "freshRoutes:enabledRoutes.filter", html)
                self.assertNotIn("Observed by", html)
                self.assertIn("No sample observed", html)
                self.assertNotIn("not-reachable", html)
                self.assertNotIn("everCalibrated", html)
                self.assertNotIn("requestBssidRecalibration", html)
                self.assertIn("requestPairRecalibration", html)
                self.assertIn('id="calibration-pair-list"', html)
                self.assertIn("calibration_paths", html)
                self.assertIn("receiver-level · emitter unknown", html)
                self.assertIn("ADR-018 · emitter BSSID unknown", html)
                self.assertIn("recalibration_supported", html)
                self.assertIn("Recalibrate pair", html)
                self.assertIn("button.disabled=!pair.enabled||!pair.supported", html)
                self.assertNotIn("button.disabled=!d.control_enabled||!pair.enabled", html)
                self.assertIn("if(renderKey===calibrationPairsRenderKey)", html)
                self.assertIn("calibrationPairPointerActive", html)
                self.assertIn("waiting for a fresh CSI frame for", html)
                self.assertIn("w<20||h<20", html)
                self.assertIn("new ResizeObserver", html)
                self.assertIn("RSSI · Wi-Fi signal strength", html)
                self.assertIn("CSI · channel-state information", html)
                self.assertIn("(d.sensing_links||[]).forEach(link=>", html)
                self.assertIn("secondary RSSI receivers currently provide measurements", html)
                self.assertNotIn("navigate to Sensors", html)
                self.assertIn('id="fingerprint-status"', html)
                self.assertIn('id="fingerprint-start"', html)
                self.assertIn('id="fingerprint-stop"', html)
                self.assertIn('id="fingerprint-reset-list"', html)
                self.assertIn("requestFingerprintReset", html)
                self.assertIn("renderFingerprint", html)
                self.assertIn("timestamp skew", html)
                self.assertIn('value="1">1 minute', html)
                self.assertIn('value="5">5 minutes', html)
                self.assertIn('value="10">10 minutes', html)
                self.assertIn('value="15">15 minutes', html)
                self.assertIn('value="30">30 minutes', html)
                self.assertIn("renderRadioMethods", html)
                self.assertIn("renderBssidStatuses", html)
                self.assertIn("function createBssidGauge", html)
                self.assertIn("'RSSI motion'", html)
                self.assertIn("`${name} receiver-level CSI motion score`", html)
                self.assertIn("'CSI quality'", html)
                self.assertIn("function csiOnChannelCandidates", html)
                self.assertIn(
                    "Candidate only; this does not identify a CSI-frame emitter.",
                    html)
                self.assertIn(
                    "receiver-level and is not assigned to an AP by source context or",
                    html)
                self.assertIn("showAlarmSettings", html)
                self.assertIn(
                    ">Alarms &amp; Integrations</button>", html)
                self.assertIn("Alarm trigger confirmation", html)
                self.assertIn(
                    "separate from Room-state thresholds", html)
                self.assertIn('id="alert-history-list"', html)
                self.assertIn("fetch('/api/alert-history')", html)
                self.assertNotIn("notification-cooldown-seconds", html)
                self.assertNotIn("delivery_reason", html)
                self.assertIn('id="live-confirmation-window"', html)
                self.assertIn('id="wf-tooltip"', html)
                self.assertIn("LIVE_GRAPH_HOVER_RADIUS=18", html)
                self.assertIn("Motion energy", html)
                self.assertIn("MOTION threshold", html)
                self.assertIn("Anomaly · Z ≥ 4", html)
                self.assertIn("Anomaly marker · Z-score", html)
                self.assertIn(
                    "Left/center/right values require at least two active RSSI AP paths",
                    html)
                self.assertIn(
                    "Confirmation window / duration (seconds)", html)
                self.assertIn("qualifying", html)
                self.assertIn(
                    "required_coverage_seconds", html)
                self.assertIn("showSensingMode", html)
                self.assertIn("showMotionThresholdSettings", html)
                self.assertIn("autosaveMotionThresholds", html)
                self.assertIn("resetMotionThresholds", html)
                for field in (
                        "rssi-still-enter", "rssi-motion-enter",
                        "rssi-active-enter", "csi-still-enter",
                        "csi-motion-enter", "csi-active-enter"):
                    self.assertIn(f'id="{field}"', html)
                self.assertIn(
                    "RSSI motion energy and CSI motion scores are calculated differently",
                    html)
                self.assertIn(
                    "fusion rule to each boundary",
                    html)
                self.assertIn("normalized score · 0–1", html)
                self.assertIn("Effective set (", html)
                self.assertIn("renderTechnologyComparison", html)
                apply_mode = html.split(
                    "function autosaveSensingMode(){", 1)[1].split(
                        "\n}", 1)[0]
                self.assertLess(
                    apply_mode.index("const requestedMode="),
                    apply_mode.index("sensingModeDraft=payload"))
                self.assertIn("mode:requestedMode", apply_mode)
                self.assertIn("fallback_priority:requestedPriority", apply_mode)
                self.assertIn("schedule(payload,{immediate:true})", apply_mode)
                self.assertIn('id="sensing-mode-select"', html)
                self.assertIn('id="technology-comparison"', html)
                self.assertIn('id="simulate-failure"', html)
                self.assertIn('id="sensor-cards"', html)
                self.assertNotIn('id="advanced-sensor-config"', html)
                self.assertNotIn("Receiver technical configuration", html)
                self.assertIn("Technical details", html)
                self.assertIn("Configured receivers", html)
                self.assertIn(
                    'data-settings-tab="receivers">Receivers &amp; Emitters</button>',
                    html)
                self.assertIn("saveSensorAvailability", html)
                self.assertIn("saveAccessPointEnabled", html)
                self.assertIn("access_point_id:accessPointId", html)
                self.assertIn("sensingLinkPending.has(link.id)", html)
                self.assertIn("configured_transmitter_count", html)
                self.assertNotIn("sensor-calibration-paths", html)
                self.assertIn('id="calibration-show-all-technologies"', html)
                self.assertIn(".sensor-card-grid{display:grid;", html)
                self.assertIn("minmax(min(100%,360px),1fr)", html)
                self.assertIn(".sensor-card-route-nav", html)
                self.assertIn('id="radio-link-bssid-preference-list"', html)
                self.assertIn("async function saveReceiverMeasurement", html)
                self.assertIn("sensor-measurement-panel", html)
                self.assertIn("saveBssidEnabled", html)
                self.assertIn("postControlledJson", html)
                self.assertIn("renderReceiverMeasurementPanel", html)
                self.assertIn("fetchControlled('/api/sensing-link'", html)
                self.assertIn('id="sensing-mode-select"', html)
                self.assertIn("fetchControlled('/api/recalibrate'", html)
                self.assertIn('id="recalibrate-button"', html)
                self.assertIn("bssid_metadata", html)
                self.assertIn("bssidLabelByMac", html)
                self.assertIn('id="scope-tooltip"', html)
                self.assertIn("Motion energy:", html)
                self.assertIn("Capabilities and integrations", html)
                self.assertIn("Configured sensing links", html)
                self.assertIn("does not identify a CSI-frame emitter", html)
                self.assertIn("7-day average · by hour", html)
                self.assertLess(html.index('id="tab-button-overview"'),
                                html.index('id="tab-button-signals"'))
                self.assertLess(html.index('id="tab-button-rooms"'),
                                html.index('id="tab-button-history"'))
                self.assertLess(html.index('id="tab-button-history"'),
                                html.index('id="tab-button-settings"'))
                self.assertNotIn("legacy · receiver unknown", html)
                self.assertNotIn("graph-legacy-note", html)
                self.assertIn("Select all series", html)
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
                self.assertIn("postControlledJson('/api/sensing-mode'", html)

                raw_state = self._dispatch_get(handler_cls, "/api/state")
                state = json.loads(raw_state.split(b"\r\n\r\n", 1)[1].decode("utf-8"))
                self.assertEqual(state["backend"], "simulate")
                self.assertEqual(state["n_links"], 5)

                health_raw = self._dispatch_get(handler_cls, "/api/health")
                health = json.loads(
                    health_raw.split(b"\r\n\r\n", 1)[1].decode("utf-8"))
                self.assertEqual(health, {"status": "ok", "healthy": True})
                monitoring_raw = self._dispatch_get(
                    handler_cls, "/api/monitoring")
                monitoring = json.loads(
                    monitoring_raw.split(b"\r\n\r\n", 1)[1].decode("utf-8"))
                self.assertEqual(
                    monitoring,
                    {
                        "armed": False,
                        "monitor_state": "DISARMED",
                        "motion_estimated_location": None,
                    })

                raw_hist = self._dispatch_get(handler_cls, "/api/history")
                hist = json.loads(raw_hist.split(b"\r\n\r\n", 1)[1].decode("utf-8"))
                self.assertEqual(len(hist["occupancy"]), 24)
                self.assertTrue(all(
                    isinstance(value, (int, float))
                    for value in hist["occupancy"]))
                self.assertGreaterEqual(len(hist["samples"]), 1)
                for timestamp, kind in (
                        (10.0, "alarm_trigger"),
                        (11.0, "alarm_clear"),
                        (12.0, "armed"),
                        (13.0, "disarmed"),
                        (14.0, "anomaly")):
                    store.log_event(timestamp, kind, f"test {kind}")
                alerts_raw = self._dispatch_get(
                    handler_cls, "/api/alert-history")
                alerts = json.loads(
                    alerts_raw.split(b"\r\n\r\n", 1)[1].decode("utf-8"))
                self.assertEqual(
                    [item["kind"] for item in alerts["alerts"]],
                    [
                        "activity_transition", "disarmed", "armed",
                        "alarm_clear", "alarm_trigger",
                    ])
                disarmed = next(
                    item for item in alerts["alerts"]
                    if item["kind"] == "disarmed")
                self.assertEqual(disarmed["detail"], "test disarmed")
                no_store_handler = type(
                    "NoHistoryHandler", (_Handler,),
                    {"engine": eng, "store": None})
                unavailable = self._dispatch_get(
                    no_store_handler, "/api/alert-history")
                self.assertIn(
                    b"503 Service Unavailable", unavailable.splitlines()[0])
                no_active_raw = self._dispatch_get(
                    handler_cls, "/api/history?mode=none")
                no_active = json.loads(
                    no_active_raw.split(b"\r\n\r\n", 1)[1].decode("utf-8"))
                self.assertEqual(no_active["samples"], [])
                self.assertEqual(no_active["occupancy"], [0.0] * 24)
                invalid_mode = self._dispatch_get(
                    handler_cls, "/api/history?mode=unknown")
                self.assertIn(
                    b"400 Bad Request", invalid_mode.splitlines()[0])
            finally:
                store.close()

    def test_global_hybrid_score_history_is_range_bounded_and_gap_aware(self):
        with tempfile.TemporaryDirectory() as td:
            store = Store(os.path.join(td, "global-hybrid.db"))
            try:
                for ts, energy, mode in (
                        (1000.0, 0.0, "hybrid"),
                        (1001.0, 0.4, "hybrid"),
                        (1004.0, 0.9, "rssi"),
                        (1010.0, 0.8, "hybrid"),
                        (1011.0, 0.3, "csi")):
                    store.log_sample(
                        ts, energy, "MOTION", 1, sensing_mode=mode,
                        min_interval=0)

                self.assertEqual(
                    store.global_hybrid_score_bounds(), (1000.0, 1010.0))
                rows = store.global_hybrid_score_history(
                    999, 1012, points=20)
                self.assertEqual(
                    [row["motion_score"] for row in rows], [0.0, 0.4, 0.8])
                self.assertEqual(
                    [row["segment_id"] for row in rows], [1, 1, 2])
                self.assertEqual(
                    [row["count"] for row in rows], [1, 1, 1])
                self.assertEqual(
                    [row["motion_score"] for row in
                     store.global_hybrid_score_history(999, 1002, points=20)],
                    [0.0, 0.4])
                self.assertEqual(
                    store.global_hybrid_score_history(1002, 1008, points=20),
                    [])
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
            store.log_sample(
                now - 4, 0.43, "MOTION", 2, sensing_mode="hybrid",
                min_interval=0)
            store.log_sample(
                now - 3, 0.81, "MOTION", 2, sensing_mode="csi",
                min_interval=0)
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
            self.assertEqual(
                [row["motion_score"] for row in
                 payload["global_hybrid_scores"]], [0.43])
            self.assertLessEqual(payload["end"], time.time())
            self.assertEqual(payload["oldest_ts"], payload["signals"][0]["ts"])
            self.assertAlmostEqual(payload["newest_ts"], now - 4, delta=0.01)
            invalid = self._dispatch_get(
                handler_cls,
                f"/api/signal-history?start={now-90002}&end={now}&points=10")
            self.assertIn(b"400 Bad Request", invalid.splitlines()[0])
            store.close()

    def test_signal_graph_event_projection_keeps_diagnostics_and_receiver_scope(self):
        with tempfile.TemporaryDirectory() as td:
            store = Store(os.path.join(td, "graph-events.db"))
            now = time.time()
            store.log_event(
                now - 0.4, "calibration_persisted",
                json.dumps({
                    "event": "calibration_persisted",
                    "receiver_identity": {"receiver_id": "receiver-a"},
                }))
            store.log_event(
                now - 0.3, "calibration_started",
                json.dumps({
                    "event": "calibration_started",
                    "receiver_identity": {"receiver_id": "receiver-a"},
                    "measurement_technology": "csi",
                }))
            store.log_event(
                now - 0.2, "sensing_mode_changed",
                "CSI-only selected")
            store.log_event(
                now - 0.1, "alarm_trigger",
                json.dumps({"receiver_id": "receiver-b"}))
            store.log_event(now, "transition", "EMPTY->MOTION")

            graph_events = store.graph_events_between(now - 1, now + 1)
            self.assertEqual(
                [event["kind"] for event in graph_events],
                ["calibration_started", "alarm_trigger", "transition"])
            self.assertEqual(
                graph_events[0]["receiver_id"], "receiver-a")
            self.assertEqual(
                graph_events[0]["technology"], "csi")
            self.assertEqual(
                graph_events[1]["receiver_id"], "receiver-b")
            self.assertEqual(len({event["id"] for event in graph_events}), 3)

            # Internal persistence and mode diagnostics remain in durable
            # history; only the graph projection omits them.
            stored_kinds = [
                row[1] for row in store.events_between(now - 1, now + 1)
            ]
            self.assertIn("calibration_persisted", stored_kinds)
            self.assertIn("sensing_mode_changed", stored_kinds)

            engine = SensingEngine(select_backend("simulate"), store=store)
            handler_cls = type("GraphEventHandler", (_Handler,), {
                "engine": engine, "store": store,
            })
            response = self._dispatch_get(
                handler_cls,
                f"/api/signal-history?start={now-1}&end={now}&points=10")
            self.assertIn(b"200 OK", response.splitlines()[0])
            payload = json.loads(response.split(b"\r\n\r\n", 1)[1])
            self.assertEqual(
                [event["kind"] for event in payload["events"]],
                ["calibration_started", "alarm_trigger", "transition"])
            self.assertEqual(
                payload["events"][0]["receiver_id"], "receiver-a")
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
                engine.snapshot.motion_confirmed = True
                engine._confirmation_snapshot["confirmed"] = True
                now = time.time()
                for timestamp in (now - 0.8, now - 0.4, now):
                    engine.activity_state_window.observe(timestamp, MOTION)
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
            self.assertEqual(
                monitoring, {
                    "armed": False,
                    "monitor_state": "DISARMED",
                    "motion_estimated_location": None,
                })

            enabled = self._dispatch_post(
                handler_cls, "/api/control", {"armed": True},
                authorization="Bearer " + password)
            self.assertIn(b"200 OK", enabled.splitlines()[0])
            self.assertTrue(engine.get_snapshot()["alarm_active"])
            self.assertTrue(arm_store.load()[0])

            monitoring = json.loads(self._dispatch_get(
                handler_cls, "/api/monitoring").split(
                    b"\r\n\r\n", 1)[1].decode("utf-8"))
            self.assertEqual(
                monitoring, {
                    "armed": True,
                    "monitor_state": MOTION,
                    "motion_estimated_location": None,
                })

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

    def test_alarm_settings_api_persists_confirmation_policy(self):
        with tempfile.TemporaryDirectory() as td:
            settings_store = AlarmSettingsStore(
                os.path.join(td, "alarm-settings.json"))
            engine = SensingEngine(
                select_backend("simulate"), control_enabled=True,
                alarm_settings_store=settings_store)
            handler_cls = type("AlarmSettingsHandler", (_Handler,), {
                "engine": engine,
                "store": None,
                "control_password": None,
            })
            response = self._dispatch_post(
                handler_cls, "/api/alarm-settings", {
                    "sensitivity": "high",
                    "motion_confirmation_seconds": 4.5,
                    "motion_confirmation_peaks": 5,
                })
            self.assertIn(b"200 OK", response.splitlines()[0])
            payload = json.loads(response.split(b"\r\n\r\n", 1)[1])
            self.assertEqual(payload["alarm_settings"]["sensitivity"], "high")
            self.assertEqual(
                payload["alarm_settings"]["motion_confirmation_seconds"], 4.5)
            self.assertEqual(
                payload["alarm_settings"]["motion_confirmation_peaks"], 5)
            self.assertEqual(settings_store.load().sensitivity, "high")

            invalid = self._dispatch_post(
                handler_cls, "/api/alarm-settings", {
                    "sensitivity": "extreme",
                    "motion_confirmation_seconds": 4.5,
                    "motion_confirmation_peaks": 5,
                })
            self.assertIn(b"400 Bad Request", invalid.splitlines()[0])

    def test_motion_threshold_selection_matches_each_sensing_mode(self):
        engine = SensingEngine(
            select_backend("simulate"), hybrid_fusion="max",
            hybrid_rssi_weight=0.75)
        engine._room_thresholds = {
            "rssi": {
                "still_enter": 0.08, "motion_enter": 0.22,
                "active_enter": 0.58,
            },
            "csi": {
                "still_enter": 0.18, "motion_enter": 0.44,
                "active_enter": 0.78,
            },
        }
        self.assertEqual(engine._effective_motion_enter("rssi"), 0.22)
        self.assertEqual(engine._effective_motion_enter("csi"), 0.44)
        self.assertEqual(
            engine._effective_motion_enter("fallback", "rssi"), 0.22)
        self.assertEqual(
            engine._effective_motion_enter("fallback", "csi", "fallback"),
            0.44)
        self.assertEqual(engine._effective_motion_enter("hybrid"), 0.44)
        self.assertEqual(
            engine._effective_room_thresholds(
                "fallback", "csi", "fallback"),
            engine._room_thresholds["csi"])

        engine.hybrid_fusion = "mean"
        self.assertAlmostEqual(engine._effective_motion_enter("hybrid"), 0.33)
        mean = engine._effective_room_thresholds("hybrid")
        for boundary, expected in (
                ("still_enter", 0.13), ("motion_enter", 0.33),
                ("active_enter", 0.68)):
            self.assertAlmostEqual(mean[boundary], expected)
        engine.hybrid_fusion = "weighted"
        self.assertAlmostEqual(engine._effective_motion_enter("hybrid"), 0.275)
        weighted = engine._effective_room_thresholds("hybrid")
        for boundary, expected in (
                ("still_enter", 0.105), ("motion_enter", 0.275),
                ("active_enter", 0.63)):
            self.assertAlmostEqual(weighted[boundary], expected)
        view = engine._motion_threshold_view(
            "csi", "csi", "fallback")
        self.assertEqual(view["effective_motion_enter"], 0.44)
        self.assertEqual(
            view["effective_thresholds"], engine._room_thresholds["csi"])
        self.assertEqual(view["effective_technology"], "csi")
        self.assertEqual(view["active_technology"], "csi")

    def test_selected_motion_threshold_is_used_by_room_state(self):
        def run_mode(mode, active_technology, configured_mode=None,
                     energy=0.25):
            engine = SensingEngine(
                select_backend("simulate"),
                state_cfg=StateConfig(debounce=1, empty_hold=0.0),
                control_enabled=True)
            engine._room_thresholds = {
                "rssi": {
                    "still_enter": 0.08, "motion_enter": 0.22,
                    "active_enter": 0.58,
                },
                "csi": {
                    "still_enter": 0.18, "motion_enter": 0.44,
                    "active_enter": 0.78,
                },
            }
            engine._process(
                Sample(ts=time.time()), calibrating=False,
                energy_override=energy, push_sample=False,
            sensing_mode=mode, active_technology=active_technology,
            configured_mode=configured_mode or mode,
                advance_state=True)
            snapshot = engine.get_snapshot()
            return snapshot["state"], snapshot["motion_thresholds"]

        rssi_state, rssi_threshold = run_mode("rssi", "rssi")
        csi_state, csi_threshold = run_mode("csi", "csi")
        fallback_state, fallback_threshold = run_mode(
            "csi", "csi", configured_mode="fallback")
        hybrid_state, hybrid_threshold = run_mode("hybrid", "hybrid")
        self.assertEqual(rssi_state, MOTION)
        self.assertEqual(csi_state, STILL)
        self.assertEqual(fallback_state, STILL)
        self.assertEqual(hybrid_state, STILL)
        self.assertEqual(rssi_threshold["effective_motion_enter"], 0.22)
        self.assertEqual(csi_threshold["effective_motion_enter"], 0.44)
        self.assertEqual(hybrid_threshold["effective_motion_enter"], 0.44)
        self.assertEqual(
            rssi_threshold["effective_thresholds"],
            {"still_enter": 0.08, "motion_enter": 0.22, "active_enter": 0.58})
        self.assertEqual(
            csi_threshold["effective_thresholds"],
            {"still_enter": 0.18, "motion_enter": 0.44, "active_enter": 0.78})
        self.assertEqual(
            fallback_threshold["effective_thresholds"],
            {"still_enter": 0.18, "motion_enter": 0.44, "active_enter": 0.78})
        self.assertEqual(
            hybrid_threshold["effective_thresholds"],
            {"still_enter": 0.18, "motion_enter": 0.44, "active_enter": 0.78})
        rssi_active, _ = run_mode("rssi", "rssi", energy=0.60)
        csi_active, _ = run_mode("csi", "csi", energy=0.60)
        hybrid_active, _ = run_mode("hybrid", "hybrid", energy=0.80)
        self.assertEqual(rssi_active, ACTIVE)
        self.assertEqual(csi_active, MOTION)
        self.assertEqual(hybrid_active, ACTIVE)

    def test_technology_switch_discards_pending_room_transition(self):
        engine = SensingEngine(
            select_backend("simulate"),
            state_cfg=StateConfig(debounce=2, empty_hold=0.0),
            control_enabled=True)
        engine._room_thresholds = {
            "rssi": {
                "still_enter": 0.10, "motion_enter": 0.30,
                "active_enter": 0.70,
            },
            "csi": {
                "still_enter": 0.20, "motion_enter": 0.45,
                "active_enter": 0.85,
            },
        }
        self.assertEqual(
            engine.room.update(
                0.15, now=1.0, thresholds=engine._room_thresholds["rssi"]),
            (EMPTY, None))
        self.assertEqual(engine.room._pending, STILL)

        engine.set_sensing_mode("csi")
        self.assertIsNone(engine.room._pending)
        engine._process(
            Sample(ts=time.time()), calibrating=False,
            energy_override=0.25, push_sample=False,
            sensing_mode="csi", active_technology="csi",
            configured_mode="csi", advance_state=True)
        self.assertEqual(engine.get_snapshot()["state"], EMPTY)
        self.assertEqual(engine.room._pending, STILL)

    def test_motion_threshold_settings_keep_legacy_defaults_and_persist(self):
        with tempfile.TemporaryDirectory() as td:
            settings = SensingSettingsStore(
                os.path.join(td, "sensing-settings.json"))
            settings.save_mode("rssi", "CSI_FIRST")
            settings.save_calibration(
                "legacy-rx", "02:00:00:00:00:01", "rssi", -55.0, 1.2)
            self.assertEqual(
                settings.load()["motion_enter"], {"rssi": None, "csi": None})
            engine = SensingEngine(
                select_backend("simulate"), control_enabled=True,
                sensing_settings_store=settings)
            initial = engine.get_snapshot()["motion_thresholds"]
            self.assertEqual(initial["rssi_motion_enter"], 0.28)
            self.assertEqual(initial["csi_motion_enter"], 0.28)
            self.assertEqual(initial["effective_motion_enter"], 0.28)
            self.assertEqual(
                initial["technology_thresholds"]["rssi"],
                {"still_enter": 0.10, "motion_enter": 0.28,
                 "active_enter": 0.62})

            handler_cls = type("MotionThresholdHandler", (_Handler,), {
                "engine": engine,
                "store": None,
                "control_password": None,
            })
            response = self._dispatch_post(
                handler_cls, "/api/motion-thresholds", {
                    "rssi_still_enter": 0.08,
                    "rssi_motion_enter": 0.22,
                    "rssi_active_enter": 0.64,
                    "csi_still_enter": 0.12,
                    "csi_motion_enter": 0.44,
                    "csi_active_enter": 0.82,
                })
            self.assertIn(b"200 OK", response.splitlines()[0])
            payload = json.loads(response.split(b"\r\n\r\n", 1)[1])
            self.assertEqual(
                payload["motion_thresholds"]["effective_motion_enter"], 0.22)
            self.assertEqual(
                payload["motion_thresholds"]["effective_thresholds"],
                {"still_enter": 0.08, "motion_enter": 0.22,
                 "active_enter": 0.64})
            self.assertEqual(
                settings.load()["room_thresholds"], {
                    "rssi": {"still_enter": 0.08, "motion_enter": 0.22,
                             "active_enter": 0.64},
                    "csi": {"still_enter": 0.12, "motion_enter": 0.44,
                            "active_enter": 0.82},
                })
            self.assertEqual(settings.load()["motion_enter"], {
                "rssi": 0.22, "csi": 0.44})
            self.assertEqual(settings.load()["mode"], "rssi")
            self.assertEqual(len(settings.load()["calibrations"]), 1)

            restarted = SensingEngine(
                select_backend("simulate"), sensing_settings_store=settings)
            self.assertEqual(
                restarted.get_snapshot()["motion_thresholds"][
                    "rssi_motion_enter"], 0.22)
            self.assertEqual(
                restarted.get_snapshot()["motion_thresholds"][
                    "csi_motion_enter"], 0.44)
            reset = self._dispatch_post(
                handler_cls, "/api/motion-thresholds", {
                    "rssi_still_enter": 0.10,
                    "rssi_motion_enter": 0.28,
                    "rssi_active_enter": 0.62,
                    "csi_still_enter": 0.10,
                    "csi_motion_enter": 0.28,
                    "csi_active_enter": 0.62,
                })
            self.assertIn(b"200 OK", reset.splitlines()[0])
            reset_payload = json.loads(reset.split(b"\r\n\r\n", 1)[1])
            self.assertEqual(
                reset_payload["motion_thresholds"]["effective_motion_enter"],
                0.28)
            self.assertEqual(settings.load()["motion_enter"], {
                "rssi": None, "csi": None})
            self.assertEqual(
                settings.load()["room_thresholds"]["rssi"],
                {"still_enter": 0.10, "motion_enter": 0.28,
                 "active_enter": 0.62})

    def test_old_settings_migrate_motion_overrides_and_shared_boundaries(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "sensing-settings.json")
            with open(path, "w", encoding="utf-8") as stream:
                json.dump({
                    "mode": "rssi",
                    "motion_enter": {"rssi": 0.24, "csi": None},
                }, stream)
            settings = SensingSettingsStore(path)
            config = StateConfig(
                still_enter=0.12, motion_enter=0.31, active_enter=0.76)
            engine = SensingEngine(
                select_backend("simulate"), state_cfg=config,
                sensing_settings_store=settings)
            values = engine.get_snapshot()["motion_thresholds"][
                "technology_thresholds"]
            self.assertEqual(values["rssi"], {
                "still_enter": 0.12, "motion_enter": 0.24,
                "active_enter": 0.76})
            self.assertEqual(values["csi"], {
                "still_enter": 0.12, "motion_enter": 0.31,
                "active_enter": 0.76})
            self.assertEqual(
                settings.load(engine._shared_room_thresholds)["room_thresholds"],
                values)

    def test_motion_threshold_validation_and_alarm_settings_are_independent(self):
        engine = SensingEngine(select_backend("simulate"), control_enabled=True)
        handler_cls = type("MotionThresholdHandler", (_Handler,), {
            "engine": engine,
            "store": None,
            "control_password": None,
        })
        valid = {
            "rssi_still_enter": 0.10,
            "rssi_motion_enter": 0.28,
            "rssi_active_enter": 0.62,
            "csi_still_enter": 0.10,
            "csi_motion_enter": 0.28,
            "csi_active_enter": 0.62,
        }
        invalid_sets = []
        for field, value in (
                ("rssi_motion_enter", 0.10),
                ("rssi_active_enter", 0.28),
                ("rssi_still_enter", -0.1),
                ("csi_active_enter", 1.1),
                ("csi_motion_enter", float("nan")),
                ("csi_still_enter", True)):
            invalid_sets.append(dict(valid, **{field: value}))
        invalid_sets.append(dict(
            valid, rssi_still_enter=0.30, rssi_motion_enter=0.29))
        for invalid in invalid_sets:
            response = self._dispatch_post(
                handler_cls, "/api/motion-thresholds", invalid)
            self.assertIn(b"400 Bad Request", response.splitlines()[0])
            self.assertIn(b"must", response.lower())

        changed = engine.set_motion_thresholds({
            "rssi_still_enter": 0.08,
            "rssi_motion_enter": 0.22,
            "rssi_active_enter": 0.64,
            "csi_still_enter": 0.12,
            "csi_motion_enter": 0.44,
            "csi_active_enter": 0.82,
        })
        self.assertEqual(engine.room.cfg.motion_enter, 0.28)
        self.assertEqual(
            changed["alarm_settings"]["sensitivity"], "medium")
        self.assertEqual(
            changed["alarm_settings"]["sensitivity_threshold"], 0.22)
        self.assertEqual(changed["confirmation"]["threshold"], 0.22)

        engine.set_alarm_settings({
            "sensitivity": "low",
            "motion_confirmation_seconds": 3,
            "motion_confirmation_peaks": 3,
        })
        snapshot = engine.get_snapshot()
        self.assertEqual(
            snapshot["alarm_settings"]["sensitivity_threshold"], 0.64)
        self.assertEqual(
            snapshot["alarm_settings"]["effective_sensitivity_thresholds"],
            {"rssi": 0.64})
        self.assertEqual(
            snapshot["motion_thresholds"]["rssi_motion_enter"], 0.22)
        self.assertEqual(
            snapshot["motion_thresholds"]["csi_motion_enter"], 0.44)

    def test_unchanged_ordinary_settings_do_not_save_or_reset_state(self):
        class Settings:
            def __init__(self):
                self.mode_saves = 0
                self.threshold_saves = 0
                self.alarm_saves = 0

            def save_mode(self, *_args):
                self.mode_saves += 1

            def save_room_thresholds(self, *_args):
                self.threshold_saves += 1

            def save(self, *_args):
                self.alarm_saves += 1

        class EventStore:
            def __init__(self):
                self.events = []

            def log_event(self, *event, **_kwargs):
                self.events.append(event)

        settings = Settings()
        event_store = EventStore()
        engine = SensingEngine(select_backend("simulate"), control_enabled=True)
        engine.sensing_settings_store = settings
        engine.alarm_settings_store = settings
        engine.store = event_store

        engine.set_sensing_mode("rssi", engine.fallback_priority)
        saved_counts = (
            settings.mode_saves, settings.threshold_saves,
            settings.alarm_saves)
        event_count = len(event_store.events)
        resets = []
        original_reset = engine._reset_decision_state
        engine._reset_decision_state = lambda *args, **kwargs: (
            resets.append(args), original_reset(*args, **kwargs))[1]
        engine.set_sensing_mode("rssi", engine.fallback_priority)
        self.assertEqual(settings.mode_saves, saved_counts[0])
        self.assertEqual(len(event_store.events), event_count)
        self.assertEqual(resets, [])

        thresholds = engine.get_snapshot()["motion_thresholds"][
            "technology_thresholds"]
        payload = {
            f"{technology}_{boundary}": thresholds[technology][boundary]
            for technology in ("rssi", "csi")
            for boundary in ("still_enter", "motion_enter", "active_enter")
        }
        engine.room._pending = "preserve-this-state"
        event_count = len(event_store.events)
        engine.set_motion_thresholds(payload)
        self.assertEqual(engine.room._pending, "preserve-this-state")
        self.assertEqual(settings.threshold_saves, saved_counts[1])
        self.assertEqual(len(event_store.events), event_count)

        alarm = engine.get_snapshot()["alarm_settings"]
        event_count = len(event_store.events)
        engine.set_alarm_settings({
            "sensitivity": alarm["sensitivity"],
            "motion_confirmation_seconds":
                alarm["motion_confirmation_seconds"],
            "motion_confirmation_peaks": alarm["motion_confirmation_peaks"],
        })
        self.assertEqual(settings.alarm_saves, saved_counts[2])
        self.assertEqual(len(event_store.events), event_count)

    def test_sensing_mode_and_diagnostic_simulation_api(self):
        class FakeCsi:
            def set_node_configurations(self, *_args):
                pass

        config = load_topology_from_text(TopologyAndCsiTests.TOPOLOGY)
        engine = SensingEngine(
            LinuxBackend(access_points=topology_capture_allowlist(config)),
            topology_config=config, csi_backend=FakeCsi(),
            control_enabled=True)
        handler_cls = type("SensingModeHandler", (_Handler,), {
            "engine": engine,
            "store": None,
            "control_password": None,
        })
        response = self._dispatch_post(
            handler_cls, "/api/sensing-mode", {
                "mode": "fallback", "fallback_priority": "RSSI_FIRST"})
        self.assertIn(b"200 OK", response.splitlines()[0])
        self.assertEqual(engine.get_snapshot()["configured_sensing_mode"],
                         "fallback")
        self.assertEqual(engine.get_snapshot()["fallback_priority"],
                         "RSSI_FIRST")

        simulated = self._dispatch_post(
            handler_cls, "/api/sensing-test", {
                "action": "start", "unavailable": "csi"})
        self.assertIn(b"200 OK", simulated.splitlines()[0])
        self.assertEqual(
            engine.get_snapshot()["diagnostic_simulation"]["unavailable"],
            ["csi"])
        cleared = self._dispatch_post(
            handler_cls, "/api/sensing-test", {"action": "clear"})
        self.assertIn(b"200 OK", cleared.splitlines()[0])
        self.assertFalse(
            engine.get_snapshot()["diagnostic_simulation"]["active"])
        invalid = self._dispatch_post(
            handler_cls, "/api/sensing-mode", {"mode": "magic"})
        self.assertIn(b"400 Bad Request", invalid.splitlines()[0])

    def test_receiver_measurements_api_and_global_mode_intersection(self):
        config = load_topology_from_text(TopologyAndCsiTests.TOPOLOGY)
        with tempfile.TemporaryDirectory() as td:
            settings = SensingSettingsStore(
                os.path.join(td, "sensing-settings.json"))
            engine = SensingEngine(
                NoRssiBackend(), topology_config=config,
                sensing_settings_store=settings, control_enabled=True)
            engine.set_sensing_mode("csi")
            handler_cls = type("ReceiverMeasurementsHandler", (_Handler,), {
                "engine": engine,
                "store": None,
                "control_password": None,
            })
            response = self._dispatch_post(
                handler_cls, "/api/receiver-measurements", {
                    "receiver_id": "esp-a",
                    "rssi_enabled": True,
                    "csi_enabled": True,
                })
            self.assertIn(b"200 OK", response.splitlines()[0])
            payload = json.loads(response.split(b"\r\n\r\n", 1)[1])
            receiver = next(
                row for row in payload["receivers"]
                if row["id"] == "esp-a")
            self.assertEqual(payload["configured_sensing_mode"], "csi")
            self.assertTrue(receiver["measurements"]["rssi"]["configured_enabled"])
            self.assertTrue(receiver["measurements"]["csi"]["configured_enabled"])
            self.assertFalse(
                receiver["measurements"]["rssi"]["eligible_for_detection"])
            self.assertTrue(
                receiver["measurements"]["csi"]["eligible_for_detection"])
            self.assertEqual(
                receiver["measurements"]["rssi"]["not_contributing_reason"],
                "global_mode_excludes_measurement")

            rows = [
                {
                    "receiver_id": "esp-a",
                    "signal_type": technology,
                    "connected": True,
                    "fresh": True,
                    "calibrated": True,
                    "ts": time.time(),
                    "value": 0.5,
                }
                for technology in ("rssi", "csi")
            ]
            csi_only = engine._receiver_measurement_statuses(
                configured_mode="csi", active_sensors={"csi"},
                technology_ready={"rssi": True, "csi": True},
                measurement_rows=rows)
            receiver = next(row for row in csi_only if row["id"] == "esp-a")
            self.assertTrue(
                receiver["measurements"]["csi"]["contributing"])
            self.assertFalse(
                receiver["measurements"]["rssi"]["contributing"])
            hybrid = engine._receiver_measurement_statuses(
                configured_mode="hybrid", active_sensors={"rssi", "csi"},
                technology_ready={"rssi": True, "csi": True},
                measurement_rows=rows)
            receiver = next(row for row in hybrid if row["id"] == "esp-a")
            self.assertTrue(
                receiver["measurements"]["rssi"]["contributing"])
            self.assertTrue(
                receiver["measurements"]["csi"]["contributing"])

            stale_rows = [
                {
                    **row,
                    "fresh": False,
                    "freshness": "stale",
                    "sample_age": 8.0,
                }
                if row["signal_type"] == "rssi" else row
                for row in rows
            ]
            stale_status = engine._receiver_measurement_statuses(
                configured_mode="rssi", active_sensors={"rssi"},
                technology_ready={"rssi": True, "csi": True},
                measurement_rows=stale_rows)
            rssi_status = next(
                row for row in stale_status if row["id"] == "esp-a"
            )["measurements"]["rssi"]
            self.assertEqual(rssi_status["freshness"], "stale")
            self.assertFalse(rssi_status["contributing"])
            self.assertEqual(
                rssi_status["not_contributing_reason"], "measurement_stale")
            mixed_freshness_rows = stale_rows + [{
                **rows[0],
                "bssid": "02:00:00:00:00:03",
                "fresh": False,
                "freshness": "cached",
                "sample_age": 1.0,
            }]
            mixed_status = engine._receiver_measurement_statuses(
                configured_mode="rssi", active_sensors={"rssi"},
                technology_ready={"rssi": True, "csi": True},
                measurement_rows=mixed_freshness_rows)
            rssi_status = next(
                row for row in mixed_status if row["id"] == "esp-a"
            )["measurements"]["rssi"]
            self.assertEqual(rssi_status["freshness"], "stale")

            paused_status = engine._receiver_measurement_statuses(
                configured_mode="rssi", active_sensors={"rssi"},
                technology_ready={"rssi": True, "csi": True},
                measurement_rows=rows, detection_update_advanced=False)
            rssi_status = next(
                row for row in paused_status if row["id"] == "esp-a"
            )["measurements"]["rssi"]
            self.assertFalse(rssi_status["contributing"])
            self.assertEqual(
                rssi_status["not_contributing_reason"],
                "detection_update_not_advanced")

            engine.set_sensing_mode("rssi")
            receiver = next(
                row for row in engine.get_snapshot()["receivers"]
                if row["id"] == "esp-a")
            self.assertTrue(
                receiver["measurements"]["rssi"]["configured_enabled"])
            self.assertTrue(
                receiver["measurements"]["csi"]["configured_enabled"])
            self.assertEqual(
                settings.load()["receiver_measurements"]["esp-a"],
                {"rssi_enabled": True, "csi_enabled": True})
            invalid = self._dispatch_post(
                handler_cls, "/api/receiver-measurements", {
                    "receiver_id": "esp-a",
                    "rssi_enabled": 1,
                    "csi_enabled": True,
                })
            self.assertIn(b"400 Bad Request", invalid.splitlines()[0])

    def test_sensing_routes_preserve_receiver_and_emitter_provenance(self):
        config = load_topology_from_text(TopologyAndCsiTests.TOPOLOGY)
        engine = SensingEngine(
            NoRssiBackend(), topology_config=config, control_enabled=True)
        engine.set_receiver_measurements("laptop", True, False)
        engine.set_receiver_measurements("esp-a", True, True)
        measurements = [{
            "receiver_id": "laptop",
            "signal_type": "rssi",
            "bssid": TopologyAndCsiTests.BSSID_A,
            "connected": True,
            "fresh": True,
            "freshness": "fresh",
            "calibrated": True,
            "sample_age": 0.2,
            "ts": time.time(),
            "value": 0.42,
        }]
        receiver_rows = engine._receiver_measurement_statuses(
            configured_mode="rssi",
            active_sensors={"rssi"},
            technology_ready={"rssi": True, "csi": False},
            measurement_rows=measurements,
            detection_update_advanced=True)
        routes = engine._configured_sensing_routes(
            receiver_rows=receiver_rows,
            measurement_rows=measurements,
            sensing_links=engine._configured_sensing_links())
        laptop_route = next(
            route for route in routes
            if route["receiver_id"] == "laptop" and
            route["measurement"] == "rssi" and
            route["bssid"] == TopologyAndCsiTests.BSSID_A)
        esp_route = next(
            route for route in routes
            if route["receiver_id"] == "esp-a" and
            route["measurement"] == "rssi" and
            route["bssid"] == TopologyAndCsiTests.BSSID_A)
        csi_route = next(
            route for route in routes
            if route["receiver_id"] == "esp-a" and
            route["measurement"] == "csi")
        self.assertEqual(laptop_route["status"], "fresh")
        self.assertTrue(laptop_route["contributing"])
        self.assertEqual(laptop_route["transport"], "linux_wifi_capture")
        self.assertEqual(esp_route["status"], "no_sample")
        self.assertTrue(esp_route["enabled"])
        self.assertEqual(esp_route["transport"], "esp32_udp")
        self.assertFalse(esp_route["contributing"])
        self.assertIsNone(csi_route["bssid"])
        self.assertEqual(csi_route["attribution_level"], "receiver")
        engine._disabled_bssids_by_receiver["laptop"] = {
            TopologyAndCsiTests.BSSID_A,
        }
        disabled_routes = engine._configured_sensing_routes(
            receiver_rows=receiver_rows,
            measurement_rows=measurements,
            sensing_links=engine._configured_sensing_links())
        disabled_route = next(
            route for route in disabled_routes
            if route["receiver_id"] == "laptop" and
            route["measurement"] == "rssi" and
            route["bssid"] == TopologyAndCsiTests.BSSID_A)
        self.assertEqual(disabled_route["status"], "disabled")
        self.assertFalse(disabled_route["enabled"])
        engine._last_rssi_measurements = measurements
        snapshot = engine.get_snapshot()
        self.assertTrue(snapshot["sensing_routes"])
        self.assertIn("sensing_routes", snapshot)

    def test_receiver_api_disables_receiver_without_editing_topology(self):
        config = load_topology_from_text(TopologyAndCsiTests.TOPOLOGY)
        engine = SensingEngine(
            NoRssiBackend(), topology_config=config, control_enabled=True)
        handler_cls = type("ReceiverHandler", (_Handler,), {
            "engine": engine,
            "store": None,
            "control_password": None,
        })
        response = self._dispatch_post(
            handler_cls, "/api/receiver",
            {"receiver_id": "esp-a", "enabled": False})
        self.assertIn(b"200 OK", response.splitlines()[0])
        payload = json.loads(response.split(b"\r\n\r\n", 1)[1])
        self.assertEqual(payload["sensing_mode"], "rssi")
        self.assertEqual(payload["disabled_receivers"], ["esp-a"])
        self.assertFalse(payload["receivers"][1]["enabled"])

    def test_bssid_api_scopes_emitter_toggle_to_rssi_receiver(self):
        config = load_topology_from_text(TopologyAndCsiTests.TOPOLOGY)
        engine = SensingEngine(
            NoRssiBackend(), topology_config=config, control_enabled=True)
        handler_cls = type("BssidHandler", (_Handler,), {
            "engine": engine, "store": None, "control_password": None,
        })
        response = self._dispatch_post(handler_cls, "/api/bssid", {
            "receiver_id": "laptop",
            "bssid": TopologyAndCsiTests.BSSID_A,
            "enabled": False,
        })
        self.assertIn(b"200 OK", response.splitlines()[0])
        payload = json.loads(response.split(b"\r\n\r\n", 1)[1])
        self.assertEqual(payload["disabled_bssids_by_receiver"], {
            "laptop": [TopologyAndCsiTests.BSSID_A]})

        invalid = self._dispatch_post(handler_cls, "/api/bssid", {
            "receiver_id": "esp-a",
            "bssid": TopologyAndCsiTests.BSSID_A,
            "enabled": False,
        })
        self.assertIn(b"400 Bad Request", invalid.splitlines()[0])

    def test_access_point_api_accepts_only_stable_id_and_boolean(self):
        config = load_topology_from_text(TopologyAndCsiTests.TOPOLOGY)
        engine = SensingEngine(
            NoRssiBackend(), topology_config=config, control_enabled=True)
        handler_cls = type("AccessPointHandler", (_Handler,), {
            "engine": engine, "store": None, "control_password": None,
        })
        response = self._dispatch_post(handler_cls, "/api/access-point", {
            "access_point_id": "ap-one", "enabled": False,
        })
        self.assertIn(b"200 OK", response.splitlines()[0])
        payload = json.loads(response.split(b"\r\n\r\n", 1)[1])
        self.assertFalse(payload["access_points"][0]["administrative_enabled"])

        invalid_id = self._dispatch_post(handler_cls, "/api/access-point", {
            "access_point_id": "not-configured", "enabled": False,
        })
        self.assertIn(b"400 Bad Request", invalid_id.splitlines()[0])
        invalid_extra = self._dispatch_post(handler_cls, "/api/access-point", {
            "access_point_id": "ap-one", "enabled": True, "name": "mutate",
        })
        self.assertIn(b"400 Bad Request", invalid_extra.splitlines()[0])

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

    def test_recalibrate_api_accepts_receiver_specific_csi_pair(self):
        class FakeCsi:
            def __init__(self):
                self.reset_routes = []

            def reset_measurement(self, node_id):
                self.reset_routes.append((node_id,))

        config = load_topology_from_text(TopologyAndCsiTests.TOPOLOGY)
        csi = FakeCsi()
        engine = SensingEngine(
            LinuxBackend(access_points=topology_capture_allowlist(config)),
            topology_config=config, csi_backend=csi, control_enabled=True)
        handler_cls = type("PairRecalibrateHandler", (_Handler,), {
            "engine": engine,
            "store": None,
            "control_password": None,
        })
        response = self._dispatch_post(
            handler_cls, "/api/recalibrate", {
                "receiver_id": "esp-a",
                "measurement": "csi",
                "attribution_level": "receiver",
            })
        self.assertIn(b"200 OK", response.splitlines()[0])
        self.assertEqual(csi.reset_routes, [(7,)])

        transmitter_path = self._dispatch_post(
            handler_cls, "/api/recalibrate", {
                "receiver_id": "esp-a",
                "bssid": TopologyAndCsiTests.BSSID_A,
                "measurement": "csi",
            })
        self.assertIn(b"400 Bad Request", transmitter_path.splitlines()[0])

        malformed = self._dispatch_post(
            handler_cls, "/api/recalibrate", {
                "receiver_id": "esp-a",
                "bssid": TopologyAndCsiTests.BSSID_A,
            })
        self.assertIn(b"400 Bad Request", malformed.splitlines()[0])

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
                    "action": "start", "room_id": "Example room B",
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
                    "Example room B")
                stopped = self._dispatch_post(
                    handler_cls, "/api/fingerprint/session", {"action": "stop"},
                    authorization="Bearer " + password)
                self.assertIn(b"200 OK", stopped.splitlines()[0])
                result = json.loads(stopped.split(b"\r\n\r\n", 1)[1])
                self.assertEqual(
                    result["fingerprint"]["last_session"]["activity"], "MOTION")
                self.assertEqual(
                    result["fingerprint"]["sessions"][0]["room_id"],
                    "Example room B")
                self.assertEqual(
                    store.fingerprint_sessions()[0]["room_id"], "Example room B")
                denied_reset = self._dispatch_post(
                    handler_cls, "/api/fingerprint/reset", {
                        "room_id": "Example room B",
                    })
                self.assertIn(
                    b"401 Unauthorized", denied_reset.splitlines()[0])
                reset = self._dispatch_post(
                    handler_cls, "/api/fingerprint/reset", {
                        "room_id": "Example room B",
                    }, authorization="Bearer " + password)
                self.assertIn(b"200 OK", reset.splitlines()[0])
                reset_state = json.loads(reset.split(b"\r\n\r\n", 1)[1])
                self.assertEqual(
                    reset_state["fingerprint"]["last_reset"]["room_id"],
                    "Example room B")
                self.assertEqual(
                    reset_state["fingerprint"]["last_reset"][
                        "sessions_removed"], 1)
                self.assertEqual(reset_state["fingerprint"]["sessions"], [])
                self.assertEqual(store.fingerprint_sessions(), [])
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
