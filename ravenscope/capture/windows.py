"""Windows WiFi RSSI capture via Native Wifi API (`wlanapi.dll`) with `netsh` fallback.

Why Native Wifi (`wlanapi.dll`) instead of `netsh wlan` alone:
  1. `netsh wlan show interfaces` and `show networks mode=bssid` read from the
     Windows `WlanSvc` cache, which freezes until something triggers a WiFi
     scan (such as manually opening the Windows taskbar Wi-Fi flyout — GitHub
     issue #2).
  2. `netsh` quantizes signal quality as a 0-100% integer and localizes field
     labels on non-English Windows (e.g. "Sygnał" in Polish, "Señal" in Spanish).

Using `ctypes` against `wlanapi.dll` (zero external dependencies):
  * queries live connected-AP RSSI in **true dBm** via `WlanQueryInterface`
    (`wlan_intf_opcode_rssi = 0x10000102`) directly from the NDIS driver;
  * triggers an asynchronous `WlanScan` every few seconds (matching what the
    Windows Wi-Fi menu does) so `WlanGetNetworkBssList` continuously refreshes
    all visible BSSIDs in true dBm;
  * degrades gracefully on Windows 11 24H2+ when Location Services is off
    (`ERROR_ACCESS_DENIED` on BSSID/scan enumeration, while live RSSI still works),
    and falls back to locale-independent `netsh` parsing if `wlanapi.dll` is
    unavailable.
"""

from __future__ import annotations

import ctypes
import re
import shutil
import subprocess
import sys
import time
from typing import Dict, Optional, Tuple

from .base import CaptureBackend, Sample, percent_to_pseudo_dbm

# --- Win32 Native Wifi constants (wlanapi.h) -------------------------------
_ERROR_SUCCESS = 0
_ERROR_ACCESS_DENIED = 5
_WLAN_API_VERSION_2_0 = 2
_WLAN_INTERFACE_STATE_CONNECTED = 1
_WLAN_INTF_OPCODE_CURRENT_CONNECTION = 7
_WLAN_INTF_OPCODE_RSSI = 0x10000102
_DOT11_BSS_TYPE_ANY = 3
_DOT11_SSID_MAX_LENGTH = 32
_DOT11_RATE_SET_MAX_LENGTH = 126


# --- Cross-platform ctypes structs matching LLP64 Win32 wlanapi.h ----------
class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class _WLAN_INTERFACE_INFO(ctypes.Structure):
    _fields_ = [
        ("InterfaceGuid", _GUID),
        # WCHAR[256] in Win32 is always 256 UTF-16LE code units (512 bytes)
        ("strInterfaceDescription", ctypes.c_uint16 * 256),
        ("isState", ctypes.c_uint32),
    ]


class _WLAN_INTERFACE_INFO_LIST(ctypes.Structure):
    _fields_ = [
        ("dwNumberOfItems", ctypes.c_uint32),
        ("dwIndex", ctypes.c_uint32),
        ("InterfaceInfo", _WLAN_INTERFACE_INFO * 1),
    ]


class _DOT11_SSID(ctypes.Structure):
    _fields_ = [
        ("uSSIDLength", ctypes.c_uint32),
        ("ucSSID", ctypes.c_ubyte * _DOT11_SSID_MAX_LENGTH),
    ]


class _WLAN_ASSOCIATION_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("dot11Ssid", _DOT11_SSID),
        ("dot11BssType", ctypes.c_uint32),
        ("dot11Bssid", ctypes.c_ubyte * 6),
        ("dot11PhyType", ctypes.c_uint32),
        ("uDot11PhyIndex", ctypes.c_uint32),
        ("wlanSignalQuality", ctypes.c_uint32),
        ("ulRxRate", ctypes.c_uint32),
        ("ulTxRate", ctypes.c_uint32),
    ]


class _WLAN_SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("bSecurityEnabled", ctypes.c_int32),
        ("bOneXEnabled", ctypes.c_int32),
        ("dot11AuthAlgorithm", ctypes.c_uint32),
        ("dot11CipherAlgorithm", ctypes.c_uint32),
    ]


class _WLAN_CONNECTION_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("isState", ctypes.c_uint32),
        ("wlanConnectionMode", ctypes.c_uint32),
        ("strProfileName", ctypes.c_uint16 * 256),
        ("wlanAssociationAttributes", _WLAN_ASSOCIATION_ATTRIBUTES),
        ("wlanSecurityAttributes", _WLAN_SECURITY_ATTRIBUTES),
    ]


class _WLAN_RATE_SET(ctypes.Structure):
    _fields_ = [
        ("uRateSetLength", ctypes.c_uint32),
        ("usRateSet", ctypes.c_uint16 * _DOT11_RATE_SET_MAX_LENGTH),
    ]


class _WLAN_BSS_ENTRY(ctypes.Structure):
    _fields_ = [
        ("dot11Ssid", _DOT11_SSID),
        ("uPhyId", ctypes.c_uint32),
        ("dot11Bssid", ctypes.c_ubyte * 6),
        ("dot11BssType", ctypes.c_uint32),
        ("dot11BssPhyType", ctypes.c_uint32),
        ("lRssi", ctypes.c_int32),
        ("uLinkQuality", ctypes.c_uint32),
        ("bInRegDomain", ctypes.c_ubyte),
        ("usBeaconPeriod", ctypes.c_uint16),
        ("ullTimestamp", ctypes.c_uint64),
        ("ullHostTimestamp", ctypes.c_uint64),
        ("usCapabilityInformation", ctypes.c_uint16),
        ("ulChCenterFrequency", ctypes.c_uint32),
        ("wlanRateSet", _WLAN_RATE_SET),
        ("ulIeOffset", ctypes.c_uint32),
        ("ulIeSize", ctypes.c_uint32),
    ]


class _WLAN_BSS_LIST(ctypes.Structure):
    _fields_ = [
        ("dwTotalSize", ctypes.c_uint32),
        ("dwNumberOfItems", ctypes.c_uint32),
        ("wlanBssEntries", _WLAN_BSS_ENTRY * 1),
    ]


def _fmt_mac(mac_bytes) -> str:
    return ":".join(f"{int(b):02X}" for b in mac_bytes)


def _decode_ssid(ssid_struct: _DOT11_SSID) -> str:
    n = min(int(ssid_struct.uSSIDLength), _DOT11_SSID_MAX_LENGTH)
    if n <= 0:
        return ""
    return bytes(ssid_struct.ucSSID[:n]).decode("utf-8", errors="replace").strip()


def _decode_utf16_buf(u16_arr) -> str:
    raw = bytes(ctypes.string_at(ctypes.addressof(u16_arr), ctypes.sizeof(u16_arr)))
    return raw.decode("utf-16-le", errors="replace").split("\x00", 1)[0].strip()


def _valid_dbm(val: int) -> bool:
    # Reject sentinel / disconnected values like 0 or INT32_MIN (-2147483648).
    return -120 <= val <= -1


def _bind_wlanapi(dll):
    """Configure ctypes signatures on a loaded wlanapi DLL object."""
    dll.WlanOpenHandle.argtypes = [
        ctypes.c_uint32, ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_uint32), ctypes.POINTER(ctypes.c_void_p),
    ]
    dll.WlanOpenHandle.restype = ctypes.c_uint32

    dll.WlanCloseHandle.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    dll.WlanCloseHandle.restype = ctypes.c_uint32

    dll.WlanEnumInterfaces.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p,
        ctypes.POINTER(ctypes.POINTER(_WLAN_INTERFACE_INFO_LIST)),
    ]
    dll.WlanEnumInterfaces.restype = ctypes.c_uint32

    dll.WlanScan.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(_GUID),
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
    ]
    dll.WlanScan.restype = ctypes.c_uint32

    dll.WlanQueryInterface.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(_GUID), ctypes.c_uint32,
        ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32),
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_uint32),
    ]
    dll.WlanQueryInterface.restype = ctypes.c_uint32

    dll.WlanGetNetworkBssList.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(_GUID), ctypes.c_void_p,
        ctypes.c_uint32, ctypes.c_int32, ctypes.c_void_p,
        ctypes.POINTER(ctypes.POINTER(_WLAN_BSS_LIST)),
    ]
    dll.WlanGetNetworkBssList.restype = ctypes.c_uint32

    dll.WlanFreeMemory.argtypes = [ctypes.c_void_p]
    dll.WlanFreeMemory.restype = None
    return dll


def _load_default_wlanapi():
    if sys.platform != "win32":
        return None
    windll = getattr(ctypes, "windll", None)
    if windll is None:
        return None
    try:
        return _bind_wlanapi(windll.wlanapi)
    except Exception:
        return None


def _run(cmd, timeout=6.0) -> str:
    kwargs = {"capture_output": True, "text": True, "timeout": timeout}
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        out = subprocess.run(cmd, **kwargs)
        return out.stdout or ""
    except Exception:
        return ""


_MAC_RE = re.compile(r"([0-9a-fA-F]{2}(?::[0-9a-fA-F]{2}){5})")
_PCT_RE = re.compile(r":\s*(\d+)\s*%")


class WindowsBackend(CaptureBackend):
    name = "windows"
    description = "Windows Native Wifi RSSI (dBm)"
    quantity = "rssi"

    def __init__(self, iface: Optional[str] = None, scan_interval: float = 3.5,
                 wlanapi=None):
        self.iface = iface
        # Windows certifies Wi-Fi drivers to complete scans within <=4s and
        # throttles overly aggressive scan requests; ~3.5s keeps neighbor and
        # driver RSSI caches fresh without disrupting throughput.
        self.scan_interval = max(1.0, float(scan_interval))
        self._wlan = _bind_wlanapi(wlanapi) if wlanapi is not None else _load_default_wlanapi()
        self._handle = ctypes.c_void_p(None)
        self._mode: Optional[str] = None  # "wlanapi" | "netsh"
        self._last_scan = 0.0
        self._location_denied = False

    def _ensure_handle(self) -> bool:
        if self._wlan is None:
            return False
        if self._handle.value:
            return True
        neg = ctypes.c_uint32(0)
        h = ctypes.c_void_p(None)
        rc = self._wlan.WlanOpenHandle(
            _WLAN_API_VERSION_2_0, None, ctypes.byref(neg), ctypes.byref(h)
        )
        if rc == _ERROR_SUCCESS and h.value:
            self._handle = h
            return True
        return False

    def available(self) -> bool:
        if self._ensure_handle():
            self._mode = "wlanapi"
            self.description = "Windows Native Wifi RSSI (dBm, live scan)"
            return True
        if shutil.which("netsh") is not None:
            self._mode = "netsh"
            self.description = "Windows netsh RSSI (signal %)"
            return True
        return False

    def close(self) -> None:
        if self._wlan is not None and self._handle.value:
            try:
                self._wlan.WlanCloseHandle(self._handle, None)
            except Exception:
                pass
            self._handle = ctypes.c_void_p(None)

    def read(self) -> Optional[Sample]:
        if self._mode is None:
            self.available()
        if self._mode == "wlanapi":
            sample = self._read_wlanapi()
            if sample is not None:
                return sample
        if shutil.which("netsh") is not None or self._mode == "netsh":
            return self._read_netsh()
        return None

    # ---- Native Wifi API path (wlanapi.dll) -------------------------------
    def _pick_interface(self) -> Optional[Tuple[_GUID, int]]:
        if not self._ensure_handle():
            return None
        p_list = ctypes.POINTER(_WLAN_INTERFACE_INFO_LIST)()
        rc = self._wlan.WlanEnumInterfaces(self._handle, None, ctypes.byref(p_list))
        if rc != _ERROR_SUCCESS or not p_list:
            # Handle may have gone stale if WlanSvc restarted; reset once.
            self.close()
            if not self._ensure_handle():
                return None
            rc = self._wlan.WlanEnumInterfaces(self._handle, None, ctypes.byref(p_list))
            if rc != _ERROR_SUCCESS or not p_list:
                return None
        try:
            n = int(p_list.contents.dwNumberOfItems)
            if n <= 0:
                return None
            arr_t = _WLAN_INTERFACE_INFO * n
            items = arr_t.from_address(ctypes.addressof(p_list.contents.InterfaceInfo))
            chosen = None
            want = (self.iface or "").strip().lower()
            for info in items:
                desc = _decode_utf16_buf(info.strInterfaceDescription).lower()
                if want and want not in desc:
                    continue
                # Copy GUID out before WlanFreeMemory releases p_list
                g = _GUID.from_buffer_copy(info.InterfaceGuid)
                state = int(info.isState)
                if state == _WLAN_INTERFACE_STATE_CONNECTED:
                    return g, state
                if chosen is None:
                    chosen = (g, state)
            return chosen
        finally:
            self._wlan.WlanFreeMemory(p_list)

    def _query_current_connection(self, guid: _GUID
                                  ) -> Tuple[Optional[str], str, Optional[float]]:
        """Return (bssid, ssid, fallback_pseudo_dbm) for the connected AP."""
        dsize = ctypes.c_uint32(0)
        pdata = ctypes.c_void_p(None)
        vtype = ctypes.c_uint32(0)
        rc = self._wlan.WlanQueryInterface(
            self._handle, ctypes.byref(guid),
            _WLAN_INTF_OPCODE_CURRENT_CONNECTION, None,
            ctypes.byref(dsize), ctypes.byref(pdata), ctypes.byref(vtype),
        )
        if rc == _ERROR_ACCESS_DENIED:
            self._location_denied = True
            return None, "", None
        if rc != _ERROR_SUCCESS or not pdata.value:
            return None, "", None
        try:
            conn = ctypes.cast(
                pdata, ctypes.POINTER(_WLAN_CONNECTION_ATTRIBUTES)
            ).contents
            if int(conn.isState) != _WLAN_INTERFACE_STATE_CONNECTED:
                return None, "", None
            assoc = conn.wlanAssociationAttributes
            bssid = _fmt_mac(assoc.dot11Bssid)
            ssid = _decode_ssid(assoc.dot11Ssid)
            qual = float(assoc.wlanSignalQuality)
            pseudo = percent_to_pseudo_dbm(qual) if 0.0 <= qual <= 100.0 else None
            return bssid, ssid, pseudo
        finally:
            self._wlan.WlanFreeMemory(pdata)

    def _query_live_rssi(self, guid: _GUID) -> Optional[float]:
        """Read live NDIS RSSI in dBm via wlan_intf_opcode_rssi."""
        dsize = ctypes.c_uint32(0)
        pdata = ctypes.c_void_p(None)
        vtype = ctypes.c_uint32(0)
        rc = self._wlan.WlanQueryInterface(
            self._handle, ctypes.byref(guid),
            _WLAN_INTF_OPCODE_RSSI, None,
            ctypes.byref(dsize), ctypes.byref(pdata), ctypes.byref(vtype),
        )
        if rc != _ERROR_SUCCESS or not pdata.value:
            return None
        try:
            val = int(ctypes.cast(pdata, ctypes.POINTER(ctypes.c_int32)).contents.value)
            return float(val) if _valid_dbm(val) else None
        finally:
            self._wlan.WlanFreeMemory(pdata)

    def _maybe_trigger_scan(self, guid: _GUID, now: float) -> None:
        if now - self._last_scan < self.scan_interval:
            return
        self._last_scan = now
        try:
            rc = self._wlan.WlanScan(self._handle, ctypes.byref(guid), None, None, None)
            if rc == _ERROR_ACCESS_DENIED:
                self._location_denied = True
        except Exception:
            pass

    def _query_bss_list(self, guid: _GUID) -> Dict[str, Tuple[float, str]]:
        """Return {bssid: (rssi_dbm, ssid)} for all visible APs."""
        p_bss = ctypes.POINTER(_WLAN_BSS_LIST)()
        rc = self._wlan.WlanGetNetworkBssList(
            self._handle, ctypes.byref(guid), None,
            _DOT11_BSS_TYPE_ANY, 0, None, ctypes.byref(p_bss),
        )
        if rc == _ERROR_ACCESS_DENIED:
            self._location_denied = True
            return {}
        if rc != _ERROR_SUCCESS or not p_bss:
            return {}
        out: Dict[str, Tuple[float, str]] = {}
        try:
            n = int(p_bss.contents.dwNumberOfItems)
            if n <= 0:
                return out
            arr_t = _WLAN_BSS_ENTRY * n
            entries = arr_t.from_address(ctypes.addressof(p_bss.contents.wlanBssEntries))
            for entry in entries:
                bssid = _fmt_mac(entry.dot11Bssid)
                if bssid == "00:00:00:00:00:00":
                    continue
                rssi = int(entry.lRssi)
                if _valid_dbm(rssi):
                    dbm = float(rssi)
                else:
                    dbm = percent_to_pseudo_dbm(float(entry.uLinkQuality))
                ssid = _decode_ssid(entry.dot11Ssid)
                # If duplicate entries appear for one BSSID, keep strongest
                if bssid not in out or dbm > out[bssid][0]:
                    out[bssid] = (dbm, ssid)
            return out
        finally:
            self._wlan.WlanFreeMemory(p_bss)

    def _read_wlanapi(self) -> Optional[Sample]:
        picked = self._pick_interface()
        if picked is None:
            return None
        guid, is_state = picked
        now = time.time()

        # Kick off periodic non-blocking background scan so Windows refreshes
        # both neighbor BSSIDs and driver RSSI without opening the Wi-Fi menu.
        self._maybe_trigger_scan(guid, now)

        s = Sample(ts=now, unit="dBm")
        if is_state == _WLAN_INTERFACE_STATE_CONNECTED:
            bssid, ssid, fallback_dbm = self._query_current_connection(guid)
            live_dbm = self._query_live_rssi(guid)
            key = bssid or "connected"
            val = live_dbm if live_dbm is not None else fallback_dbm
            if val is not None:
                s.primary = key
                s.links[key] = val
                if ssid:
                    s.ssids[key] = ssid

        for bssid, (dbm, ssid) in self._query_bss_list(guid).items():
            # Keep the direct NDIS RSSI query as authoritative for primary AP
            s.links.setdefault(bssid, dbm)
            if ssid:
                s.ssids.setdefault(bssid, ssid)

        if self._location_denied:
            self.description = (
                "Windows Native Wifi RSSI (dBm; enable Windows Location Services "
                "for multi-AP)"
            )
        else:
            self.description = "Windows Native Wifi RSSI (dBm, live scan)"

        return s if s.links else None

    # ---- Locale-independent netsh fallback --------------------------------
    def _read_netsh(self) -> Optional[Sample]:
        s = Sample(ts=time.time(), unit="dBm")

        # 1) connected AP (works regardless of UI language)
        itxt = _run(["netsh", "wlan", "show", "interfaces"])
        bssid, pct, ssid = self._parse_interface(itxt)
        if bssid and pct is not None:
            s.primary = bssid
            s.links[bssid] = percent_to_pseudo_dbm(pct)
            if ssid:
                s.ssids[bssid] = ssid

        # 2) all visible BSSIDs
        ntxt = _run(["netsh", "wlan", "show", "networks", "mode=bssid"])
        for b, (npct, ss) in self._parse_networks(ntxt).items():
            s.links.setdefault(b, percent_to_pseudo_dbm(npct))
            if ss:
                s.ssids.setdefault(b, ss)
        return s if s.links else None

    @staticmethod
    def _parse_interface(txt: str) -> Tuple[Optional[str], Optional[float], str]:
        """Parse connected BSSID, signal %, and SSID across any Windows locale."""
        bssid: Optional[str] = None
        pct: Optional[float] = None
        ssid = ""
        for line in txt.splitlines():
            if "BSSID" in line.upper():
                mm = _MAC_RE.search(line)
                if mm:
                    bssid = mm.group(1).upper()
                continue
            if "SSID" in line.upper() and not ssid:
                parts = line.split(":", 1)
                if len(parts) == 2:
                    ssid = parts[1].strip()
                continue
            pm = _PCT_RE.search(line)
            if pm and pct is None:
                pct = float(pm.group(1))
        return bssid, pct, ssid

    @staticmethod
    def _parse_networks(txt: str) -> Dict[str, Tuple[float, str]]:
        """Parse `netsh wlan show networks mode=bssid` across any Windows locale."""
        out: Dict[str, Tuple[float, str]] = {}
        cur_ssid = ""
        cur_bssid: Optional[str] = None
        for line in txt.splitlines():
            up = line.upper()
            if "BSSID" in up:
                mm = _MAC_RE.search(line)
                if mm:
                    cur_bssid = mm.group(1).upper()
                continue
            if "SSID" in up:
                ssm = re.search(r"SSID\s+\d+\s*:\s*(.*)$", line, re.IGNORECASE)
                if ssm:
                    cur_ssid = ssm.group(1).strip()
                    cur_bssid = None
                continue
            if cur_bssid:
                pm = _PCT_RE.search(line)
                if pm:
                    out[cur_bssid] = (float(pm.group(1)), cur_ssid)
                    cur_bssid = None
        return out
