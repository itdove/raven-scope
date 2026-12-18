"""Stdlib-only unit test suite for RavenScope."""

from __future__ import annotations

import ctypes
import io
import json
import os
import tempfile
import unittest
from unittest import mock

from ravenscope.capture import CaptureBackend, Sample, select_backend
from ravenscope.capture.linux import LinuxBackend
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
from ravenscope.dsp import Hampel, LinkProcessor
from ravenscope.engine import SensingEngine
from ravenscope.server import _Handler
from ravenscope.state import ACTIVE, EMPTY, MOTION, STILL, RoomState, StateConfig
from ravenscope.store import Store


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
        with mock.patch("ravenscope.capture.linux._run", return_value=sample_nmcli):
            s = b.read()
        self.assertIsNotNone(s)
        self.assertEqual(s.primary, "00:00:5E:00:53:01")
        self.assertEqual(len(s.links), 3)
        self.assertEqual(s.ssids["00:00:5E:00:53:01"], "My:Office:5G")
        self.assertIn("00:00:5E:00:53:02", s.links)
        self.assertIn("00:00:5E:00:53:03", s.links)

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
                    ts=1000.0 + self.i,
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
        self.assertEqual(events, [])

    def test_room_state_hysteresis_and_empty_hold(self):
        rs = RoomState(StateConfig(debounce=2, empty_hold=5.0))
        self.assertEqual(rs.update(0.35, now=10.0), (EMPTY, None))
        self.assertEqual(rs.update(0.35, now=10.4), (MOTION, "EMPTY->MOTION"))
        # Brief drop to 0 energy holds STILL until empty_hold elapses
        rs.update(0.0, now=11.0)
        self.assertEqual(rs.update(0.0, now=11.4), (STILL, "MOTION->STILL"))
        rs.update(0.0, now=16.5)
        self.assertEqual(rs.update(0.0, now=17.0), (EMPTY, "STILL->EMPTY"))

    def test_store_retention_pruning(self):
        with tempfile.TemporaryDirectory() as td:
            db = os.path.join(td, "test.db")
            st = Store(db, retention_days=7.0)
            now = 1_800_000_000.0
            old = now - 10 * 86400
            st.log_sample(old, 0.5, MOTION, 2, 1.0)
            st.log_event(old, "transition", "EMPTY->MOTION")
            st.log_sample(now, 0.2, STILL, 2, 0.5)
            st.log_event(now, "transition", "MOTION->STILL")
            st.prune(now=now)

            with st._lock:
                n_samples = st._conn.execute("SELECT COUNT(*) FROM samples").fetchone()[0]
                n_events = st._conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            st.close()
            self.assertEqual(n_samples, 1)
            self.assertEqual(n_events, 1)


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

                raw_state = self._dispatch_get(handler_cls, "/api/state")
                state = json.loads(raw_state.split(b"\r\n\r\n", 1)[1].decode("utf-8"))
                self.assertEqual(state["backend"], "simulate")
                self.assertEqual(state["n_links"], 5)

                raw_hist = self._dispatch_get(handler_cls, "/api/history")
                hist = json.loads(raw_hist.split(b"\r\n\r\n", 1)[1].decode("utf-8"))
                self.assertEqual(len(hist["occupancy"]), 24)
                self.assertGreaterEqual(len(hist["samples"]), 1)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
