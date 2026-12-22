# RavenScope

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: light)" srcset="docs/social-card.png">
    <source media="(prefers-color-scheme: dark)" srcset="docs/social-card-dark.png">
    <img src="docs/social-card-dark.png" alt="RavenScope — WiFi motion radar" width="100%">
  </picture>
</p>

<p align="center">
  <img alt="Python 3.8+" src="https://img.shields.io/badge/python-3.8%2B-3776AB?logo=python&logoColor=white">
  <img alt="Dependencies: none" src="https://img.shields.io/badge/dependencies-none-2fe3cf">
  <img alt="Platforms" src="https://img.shields.io/badge/platforms-macOS%20%7C%20Linux%20%7C%20Windows-8a7dff">
  <img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-22c55e">
</p>

> **Turn the WiFi you already have into a live motion, presence & through-wall radar — zero extra hardware, zero pip dependencies.**

RavenScope can watch Wi-Fi signal strength (RSSI) from authorized access points and validated Channel State Information (CSI) frames from explicitly authorized ESP32-S3/RuView receivers. Access points and receivers are independent: each accepted observation is attributed at runtime to its receiver, transmitter BSSID, sensing type, and timestamp. Receiver/type sensing policies can be enabled independently; no ESP32 is permanently assigned to an access point. RSSI needs no extra hardware. Unavailable selected sensors are reported as unknown/degraded, never as an empty room.

Because WiFi travels through interior walls, a body in the radio path registers even when it isn't in line of sight — so RavenScope picks up **coarse motion on the other side of an interior wall**, off the routers already in the building. That's the genuinely surprising part, and it's real. The capability section below explains exactly how far it goes, and where it stops.

It runs entirely on commodity hardware using only the Python standard library, and it's built to be forked and extended.

**See it running** — detecting movement, then escalating to continuous activity. macOS, built-in WiFi, a single live access point, no extra hardware:

![RavenScope detecting motion](docs/dashboard-motion.png)

![RavenScope escalating to continuous activity](docs/dashboard-active.png)

## Quick start

Requires Python 3.8+ and nothing else — no `pip install`, no compiler, no downloads.

```bash
git clone https://github.com/tmanish/raven-scope.git
cd raven-scope
python3 -m ravenscope
```

The dashboard opens at **http://localhost:8731**. To preview it on a machine with no WiFi (a physics simulator, not real sensing):

```bash
python3 -m ravenscope --simulate
```

## What it can and cannot do — honestly

RavenScope uses **commodity WiFi RSSI**, which is what's available with no extra hardware. RSSI is coarse. Here is the truthful capability table:

| Capability | Status | Notes |
|---|---|---|
| Presence (room empty vs occupied) | ✅ Live | RSSI variance rises when a body perturbs multipath |
| Motion energy (how much movement) | ✅ Live | Windowed RMS of detrended RSSI across all links |
| Activity level (still / moving / active) | ✅ Live | Hysteretic state machine over fused motion energy |
| Coarse through-wall motion | ✅ Live\* | WiFi passes through interior walls; a body in the path still shows up |
| Coarse direction (left / center / right) | ✅ Live\* | Needs several visible APs; meaningless on a single-AP link |
| Anomaly alarm (sudden change) | ✅ Live | Robust z-score with debounce + cooldown |
| Breathing / heart rate | 🔒 Locked | Requires fine-grained **CSI**, not available from commodity RSSI |
| Pose / skeleton | 🔒 Locked | Requires CSI + a trained model (e.g. an ESP32-S3 CSI feed) |
| Through-wall *imaging* / counting / ID | 🔒 Locked | Requires CSI hardware; RSSI can't localize, image, or identify |

**\* About the through-wall and direction rows.** What RavenScope detects is *coarse motion and presence* — "something moved," not "who, where, or how many." Reliability swings a lot with the environment: a body near the laptop↔AP path through a thin interior wall registers well; thick walls, distance, or movement that doesn't sit between the laptop and an access point fade into the noise fast. The strongest, most reliable case is movement that obstructs the line between the laptop and a router. Treat it as a coarse presence/motion sensor that happens to see through interior walls — not a through-wall camera.

The locked rows are **physically impossible from RSSI alone** — no software can recover them without channel-state information (CSI). Installing RuView does not make CSI available: RavenScope requires a live, valid ADR-018 stream from an explicitly authorized source and node ID before marking CSI connected. The current CSI integration reports signal quality, calibration, and motion score; it does not claim that RuView vitals or pose extractors are producing verified results.

## Usage

```bash
# Auto-detect the WiFi backend, calibrate, open the dashboard
python3 -m ravenscope

# Preview with the built-in physics simulator (no radio needed)
python3 -m ravenscope --simulate

# Server box: don't open a browser, just serve the dashboard
python3 -m ravenscope --no-browser --host 0.0.0.0 --port 8731

# Terminal-only mode: no web server, print live state bar in the terminal
python3 -m ravenscope --headless

# Pick a backend explicitly
python3 -m ravenscope --backend linux       # nmcli / iw       (best multi-AP)
python3 -m ravenscope --backend windows     # wlanapi.dll / netsh (live dBm + scan)
python3 -m ravenscope --backend macos       # airport / wdutil / system_profiler
python3 -m ravenscope --backend ping        # universal fallback (gateway RTT jitter)

# Filter noisy neighbour or virtual APs
python3 -m ravenscope --only-connected
python3 -m ravenscope --ignore-bssid AA:BB:CC:DD:EE:FF

# Keep only BSSIDs with either of these exact, case-sensitive SSIDs
python3 -m ravenscope --allow-ssid HomeWiFi --allow-ssid Office-5G

# Privacy-first Linux mode without a topology file
python3 -m ravenscope --strict-own-network --allow-bssid AA:BB:CC:DD:EE:FF

# Configure independent APs, receivers, and sensing policies
cp topology.example.yaml my-topology.yaml
# Replace every example BSSID, receiver setting, and sender allowlist
python3 -m ravenscope --config my-topology.yaml

# Optional: require a password for the dashboard Arm/Disarm control
export RAVENSCOPE_CONTROL_PASSWORD='replace-with-a-long-random-password'
python3 -m ravenscope --no-browser --host 0.0.0.0 --exit-delay 60

# Keep 90 days of signal, motion, and event history (default 30 days; 7/30/90)
python3 -m ravenscope --history-retention-days 90

# Longer baseline calibration (default 30s)
python3 -m ravenscope --calibrate 45
```

### Independent sensing topology

`--config PATH` loads a topology with three independent sections:

- `access_points` is the authorized transmitter inventory. Each AP has a stable ID, display name, installation location, and one or more unique BSSIDs. These BSSIDs authorize RSSI and CSI transmitter observations.
- `receivers` describes collection hardware. Multiple `linux_wifi` receivers may use distinct local interfaces; an `esp32_csi` receiver has a stable RuView `node_id`, UDP sender allowlist, bind address/port, and calibration policy. Receiver settings are not stored on AP entries. RSSI/CSI observations enter the analysis layer through the same receiver/BSSID/type/timestamp measurement shape; remote RSSI transport is not implemented in this phase.
- `sensing_links` enables or disables one receiver/type policy (`rssi` or `csi`). A link does not select or bind to a transmitter. The observed route is derived from each accepted `(receiver, BSSID, sensing type)` measurement.

The dashboard can toggle configured sensing links; updates are validated and atomically written to the topology file. Start with [`topology.example.yaml`](topology.example.yaml), replace every example value, and keep local network details private. RavenScope validates duplicate IDs/BSSIDs, receiver capabilities, CSI node IDs, sender source networks, and link references. It uses no third-party YAML parser.

CSI arrives as RuView/ESP32-S3 ADR-018 UDP frames (default port 5005). The original ADR-018 payload and 20-byte frame header stay unchanged inside a versioned RavenScope `RSC1` envelope. The envelope carries the source MAC taken from ESP-IDF CSI receive metadata (`wifi_csi_info_t.mac`); RavenScope accepts it only if that MAC is in the authorized AP BSSID inventory, while separately validating the UDP sender IP/CIDR against the receiver policy. Raw ADR-018 frames without a transmitter MAC remain parseable for protocol compatibility but are not accepted as attributed measurements. See [`firmware/esp32-csi-envelope`](firmware/esp32-csi-envelope) for the small firmware helper and its host-side test.

RavenScope validates envelope version/size, ADR-018 magic/header/payload geometry, signal metadata, sequence progression, receiver node ID, sender address, and transmitter BSSID. A valid, recent frame is required for CSI to be considered connected; RuView package installation alone is not evidence of a live stream. UDP is not cryptographically authenticated, so use authorized nodes and transmitters on a trusted network.

CSI uses independent adaptive amplitude-change calibration. RSSI and CSI health are shown separately. If both policies are enabled, both sensors must be connected and calibrated; the default `max` fusion rule takes the stronger score. Choose `--hybrid-fusion mean` to average scores, or `--hybrid-fusion weighted --hybrid-rssi-weight 0.65` to assign a 65% RSSI share. Unavailable selected sensors report unknown/degraded status, never an empty-room claim.

`--allow-ssid` filters capture samples before they reach DSP/fusion, the dashboard, or SQLite. On Linux, both `nmcli` and the connected-AP `iw` fallback are filtered; missing or hidden SSIDs are excluded when an allow-list is active. `--ignore-bssid` exclusions take priority over the allow-list.

`--allow-bssid` is repeatable and filters BSSIDs in normal mode. Linux `--strict-own-network` requires at least one valid `--allow-bssid`; it reads only the current association and RSSI using `iw dev <iface> link`. It does not run `nmcli dev wifi list`, initiate a broad scan, or fall back to ping. If the interface is disconnected, the reported BSSID is invalid, or it is not allowlisted, no sample reaches DSP, storage, dashboard, or API processing. When association changes, old per-BSSID DSP history is dropped.

Strict mode controls RavenScope's own capture requests, not the radio stack: NetworkManager, the kernel driver, or firmware may still perform autonomous background scans or other connection-management activity. BSSID allowlisting is a software filter, not authentication of an access point; RSSI remains coarse telemetry reported by the OS/driver. The mode does not disable or alter an existing Wi-Fi connection.

### Access-point inventory, privacy, and history

With `--config`, the AP BSSID inventory is a strict privacy allowlist: unlisted RSSI or CSI transmitters are discarded before DSP, fusion, the dashboard/API, or SQLite. Linux groups authorized radio BSSIDs under their configured physical AP and band. `--allow-bssid` can further restrict Linux capture; `--allow-ssid` cannot be combined with a topology file.

The topology file is checked for edits while RavenScope runs. A valid external change takes effect automatically (normally within one second), without changing existing SQLite history. Unchanged receiver/AP definitions retain their state where applicable. Invalid edits leave the last valid topology in place and expose the validation error in the dashboard/API. Removed BSSIDs are removed from live state immediately.

In ordinary Linux discovery, `nmcli dev wifi list` may receive neighboring BSSIDs, frequencies, and signal readings as part of OS-level discovery. RavenScope drops every BSSID outside the explicit topology inventory before constructing a sample or sending data to DSP, storage, dashboard, or APIs. If no authorized BSSID is available, the filtered result is empty; RavenScope does not fall back to unrestricted capture or ping. For a mode that avoids RavenScope-initiated broad scans, use `--strict-own-network` with an allowlist; it can report only the currently associated allowed BSSID.

Linux `nmcli` RSSI is a percentage-derived pseudo-dBm value, not physical dBm. RavenScope reads `nmcli ... --rescan no` and matches each value to the kernel's cached per-BSSID `iw ... scan dump` last-seen timestamp; it does not request an active scan. A cached repeat does not advance DSP, calibration, motion state, or signal history. Observations older than three seconds are excluded from RSSI fusion. This age measures when the driver/kernel last saw the BSSID, not a guaranteed beacon or channel-sounding time; driver and NetworkManager scan cadence can still limit freshness. Without matching kernel age metadata, an `nmcli` value is reported unavailable rather than assumed live. The connected `iw link` path still reports driver-provided physical dBm.

AP names and BSSID-to-physical-AP assignments are supplied by the user; RavenScope cannot verify that a BSSID truly belongs to a physical device. BSSIDs can be spoofed, and ordinary discovery may still expose neighbor radio metadata transiently to the OS or driver.

SQLite stores aggregate motion/state samples and timestamped signal history attributed by receiver, BSSID, and sensing type. RSSI rows include the raw value and per-sample baseline; CSI motion scores are stored separately. AP and receiver display metadata is captured with each new measurement. The dashboard keeps up to 30 days by default; choose `--history-retention-days 7`, `30`, or `90` to change retention. Pruning covers signal, motion, and event rows. `--no-store` disables history. On startup, old signal rows without receiver attribution are removed; motion, events, and topology-aware signal history are kept.

The dashboard associates link-motion energy with its contributing APs and shows AP installation labels. These labels describe the access point, not a person or moving object. RSSI does **not** establish room-level human localization; the left/center/right indicator is only a relative signal-sector cue, not a validated movement location.

### Dashboard alarm control

The Arm/Disarm control works without a password by default. To require authentication, set `RAVENSCOPE_CONTROL_PASSWORD` to at least 12 visible ASCII characters. The dashboard then asks for it in a masked password dialog, with an eye button to reveal it; after successful authentication it is kept only for that tab's session. The live dashboard state is broadcast to all connected browsers, so another device's changes appear immediately.

Use **Re-calibrate** in the room-state card when the room is empty to discard the active RSSI/CSI noise baselines and learn fresh ones without restarting RavenScope. This resets the live detector state but keeps stored history. Keep people and other moving activity out of the room until calibration completes.

RSSI calibration is per BSSID: a newly observed AP radio calibrates independently while already-calibrated links remain live. Per-link source ages are reported as fresh, cached, stale, or unavailable. Cached repeats do not create samples; stale readings are excluded from motion fusion. During a receiver dropout, RavenScope retains completed calibrations for up to 30 seconds; transient DSP windows reset across longer gaps.

### Room fingerprint localization

Room localization is a separate, explicitly labelled model; it does not replace or train from the `EMPTY` / `STILL` / `MOTION` / `ACTIVE` heuristic activity state machine. Start a quiet whole-home `EMPTY` capture, then record labeled `MOTION` sessions in each user-named room for 60–120 seconds. Multiple sessions are supported. `STILL` and `ACTIVE` sessions are optional and are retained as labels for later model expansion. A path requires a quiet baseline and at least two motion sessions in each of at least two rooms before its independent leave-one-session-out validation can promote it.

Each stored feature is identified by receiver ID, transmitter BSSID, measurement type, and feature name, with the original timestamp and topology-path signature. Capture sessions and their labels are immutable after completion; short captures remain recorded as incomplete and are excluded from training. Receiver/AP position or relevant radio-configuration changes mark old path data **Stale** without deleting it. New paths show **Needs Calibration**; partially collected paths show **Partially Calibrated**. Existing validated paths remain eligible while new paths are calibrated incrementally.

The runtime classifier scores each validated sensing path independently and combines those path-level results only when actual measurements are fresh (5 seconds) and within a 2.5-second timestamp window; features within one path must also meet the same timestamp-skew bound. It requires at least 50% coverage of the currently validated path set and 75% of a path's expected features. Fusion uses only a validated path cohort trained for the same room set. It never invents synchronized samples or interpolates missing measurements; insufficient coverage or low confidence produces **Unknown** or **Ambiguous**. Signal recalibration does not delete or retrain fingerprint sessions. Database storage is required; `--no-store` disables fingerprint capture.

Sensing and analysis continue while disarmed. `/api/motion` continues to report raw detected motion, while `/api/monitoring` reports `detection.motion: false` whenever disarmed. When armed, `detection.motion` reflects sensed motion; `alarm_active` remains false until the configurable exit delay (`--exit-delay SECONDS`, default 60) ends, then becomes true for confirmed `MOTION` or `ACTIVE` state. Disarming clears the alarm immediately without resetting sensing or calibration.

Arm state gates the alarm-related fields in `/api/monitoring`; it does not mask `/api/motion` raw motion or change the existing optional RavenScope ntfy transition notifications. For exit-delay-aware alerts, have Uptime Kuma monitor `alarm_active`.

The armed flag and arming timestamp are persisted in `~/.config/ravenscope/arm-state.json` (override with `--arm-state PATH`). On POSIX systems the file is created with owner-only (`0600`) permissions. A restart preserves the state and remaining exit delay.

Use Uptime Kuma's **HTTP(s) – JSON Query** monitor against `/api/monitoring`, query `alarm_active`, and compare it to `false` to alert when the alarm activates. `/api/health` remains independent of armed state, and `/api/motion` remains the raw motion endpoint. RavenScope does not add a notification service for this control; configure Uptime Kuma's ntfy notification channel to deliver monitor alerts.

Without a password, any client that can reach RavenScope can change the arm state. With a password, the dashboard server still uses HTTP, so the password is not encrypted in transit. Use a trusted network or an HTTPS reverse proxy, and do not expose the control endpoint directly to the public internet.

### Monitoring API and Uptime Kuma

Monitoring endpoints stay separate:

- `GET /api/health` returns process health (`healthy: true`).
- `GET /api/motion` returns raw motion (`motion`) and current state. It is the focused endpoint for a Uptime Kuma HTTP JSON Query monitor when alarm arming is not needed.
- `GET /api/monitoring` sets `detection.motion` to `false` while disarmed and adds `armed`, `alarm_active`, and `arming_remaining` at the top level and under `detection`, plus `detection.summary`, scores, source certainty, and `detection.contributing_aps`. Each physical AP is represented once; its `radios` array carries BSSID, band, score, and receiver attribution where available. CSI transmitter attribution does not imply room or person localization.
- `GET /api/signal-history?start=UTC_EPOCH&end=UTC_EPOCH&points=1200&offset=0` returns downsampled authorized RSSI/CSI signal buckets and graph events for a range of at most 25 hours, allowing a full local day across daylight-saving changes. Timestamps are UTC epoch seconds; the dashboard displays them in browser-local time and pages bounded results. RSSI and CSI are returned with separate signal types/units; missing samples remain gaps rather than being interpolated.
- `POST /api/control` accepts `{"armed": true}` or `{"armed": false}`. It requires a matching `Bearer` password when `RAVENSCOPE_CONTROL_PASSWORD` is set; otherwise it is unauthenticated. It returns the updated dashboard snapshot.
- `POST /api/sensing-link` accepts a configured `link_id` and boolean `enabled`. It requires the same optional control-password authentication and atomically updates the `--config` topology YAML. `/api/state` includes the independent AP inventory, receiver definitions, sensing policies, and current validated measurements. `/api/monitoring` includes derived `sensing_mode`, `mode_status`, and separate `sensor_health.rssi` / `sensor_health.csi` objects.
- `POST /api/recalibrate` accepts `{}` to reset all currently enabled sensor baselines, or `{"bssid":"AA:BB:CC:DD:EE:FF"}` to reset only that configured transmitter's enabled RSSI/CSI baselines. A targeted reset leaves other BSSID baselines intact; if the BSSID is not currently observed, calibration begins when it is seen again. Both forms use the same optional control-password authentication and return the updated snapshot.
- `POST /api/fingerprint/session` accepts `{"action":"start","room_id":"Living Room","activity":"MOTION"}` or `{"action":"stop"}` to record a user-labeled fingerprint session. It uses the same optional control-password authentication. The current localization decision, path calibration statuses, path coverage, and timestamp skew are included in `/api/state`.

When selected evidence is unavailable or calibrating, monitoring reports `UNKNOWN`, `DEGRADED`, or `CALIBRATING` instead of `EMPTY`; `detection.motion` is `null` when its status is unknown (it remains `false` while disarmed). `/api/motion` remains a raw boolean endpoint and also includes the current state so callers can distinguish unknown from a verified quiet state.

The dashboard signal graph has a graph-only **RSSI / CSI / Hybrid** filter, independent of sensing-link enablement. It groups dynamic receiver/BSSID/type series under the configured AP. RSSI can be shown as absolute dBm or deviation from the baseline recorded with each sample; CSI motion score is plotted separately on its 0–1 axis. The graph supports local-date navigation, 1/5/10/15/30-minute and 1/6/12/24-hour windows, drag panning, live follow, event overlays, and clicking an event in the dashboard feed to open its time range. The display mode, filter, zoom, and BSSID visibility are remembered in that browser.

With `--config`, records are restricted to configured AP BSSIDs and include AP installation metadata and receiver attribution. `location_type` is `ap_installation`; `movement_location` is always `null`. An installation label describes the AP/receiver placement, not where a person is. Without an AP topology, only explicitly allowed BSSIDs may be exposed; with no allowlist, RavenScope does not emit a BSSID. If a source cannot be attributed, the summary says so and location remains null. No unlisted BSSID is emitted.

The summary uses the configured AP name verbatim; for example, a configured name of `AP-1` appears as `Motion-related signal variation — AP-1`.

Optional motion notifications can be sent to a self-hosted ntfy topic on localhost or a private/link-local IP:

```sh
python3 -m ravenscope --config my-topology.yaml \
  --ntfy-url http://192.168.1.20:8080/ravenscope
```

Notifications are disabled by default. RavenScope rejects public ntfy hosts and bypasses configured HTTP proxies for this request. The notification title includes the most contributing configured AP name and its installation location; the body repeats both and says that movement location is not estimated. Messages do not contain BSSIDs, RSSI values, motion energy, or other raw Wi-Fi measurements.

It can also be installed as a console command with `pip install -e .`, after which `raven-scope` runs it directly.

### Calibration matters

For the first ~30 seconds RavenScope learns the room's *quiet* baseline. **Stay still or step out of the room during calibration.** A clean baseline is the difference between a crisp empty/occupied readout and a jumpy one — in testing, a clean calibration gave roughly a 5× separation between "quiet room" and "person moving" energy. If detection feels insensitive to gentle movement, recalibrate carefully, then consider lowering `StateConfig.motion_enter` in `state.py` (more sensitivity, more false triggers).

### A VPN can suppress detection

If RavenScope reads a signal but barely reacts to movement, **check whether a VPN is active** — it's a known confounder. A VPN doesn't touch the WiFi radio (so RSSI still reads), but it routes all IP traffic into a tunnel and adds a virtual interface (`utun` on macOS, `tun`/`tap` on Linux). That hurts sensing two ways: the `ping` backend's gateway round-trip now travels through the tunnel to a remote endpoint, so the local multipath jitter that encodes motion gets smoothed out; and the virtual interface can change which interface the OS reports as primary, leaving the reader with stale or empty data. Disabling the VPN restores normal behavior. (Observed on macOS: VPN on → muted/single-link; VPN off → full motion + neighbor signals.)

## How it works

```
WiFi RSSI (per access point)
   → Hampel despike (kill beacon-jitter outliers)
   → EMA baseline + detrend (remove slow drift, keep the wobble a body makes)
   → windowed RMS  → per-link motion energy
   → coherence gate (trust links that agree)
   → multi-AP trimmed fusion  → room motion energy + L/C/R sectors
   → hysteretic state machine  → EMPTY / STILL / MOTION / ACTIVE
   → robust z-score  → anomaly alarm
   → SQLite log + Server-Sent-Events → live browser dashboard
```

Every neighboring router or repeater is treated as a free radar illuminator: the more access points the laptop can see, the better the sectoring and the more robust the presence detection. RavenScope prefers backends that report **all** visible BSSIDs (`nmcli`, `netsh ... mode=bssid`) over ones that only see the connected AP.

### Per-OS notes

- **Linux** — `nmcli` for multi-AP scans, falls back to `iw`. Best multi-AP support.
- **Windows** — queries the Win32 Native Wifi API (`wlanapi.dll`) directly via `ctypes` for live connected-AP RSSI in true dBm plus periodic background `WlanScan` refreshes of all visible BSSIDs (falling back to locale-independent `netsh wlan` parsing if needed). On Windows 11 24H2+, enabling **Privacy & security → Location** unlocks multi-AP neighbor BSSID enumeration; single-link connected RSSI still works without it.
- **macOS** — Apple removed the old `airport` tool and now **redacts the network name (SSID)** from `wdutil`/`system_profiler` unless the process has Location Services permission. RSSI still flows, so sensing works; if the SSID shows blank, grant the terminal app Location access, otherwise RavenScope shows the network as hidden. The no-sudo `system_profiler` path also parses the **"Other Local Wi-Fi Networks"** list, so several illuminators (connected AP + visible neighbours) are available without sudo and direction becomes meaningful — but those neighbour readings come from the periodic scan (slow to refresh), so the connected AP still does most of the live motion work. `--backend ping` remains a reliable universal alternative.
- **Anything** — `--backend ping` measures gateway round-trip-time jitter as a motion proxy. Lower fidelity, but works everywhere with no privileges.

## Dashboard

A single self-contained HTML page in an Apple-style frosted-glass idiom: translucent panels floating over an ambient aurora field, a live motion-energy waterfall, a circular "illuminator scope" showing each access point as a glowing blip with a radar sweep, per-AP signal sparkbars, a room-state panel, a left/center/right sector meter, an event log, a 24-hour occupancy heatmap, and capability chips showing which tiers are live vs locked. It consumes a live Server-Sent-Events stream, updates in real time with no polling, uses the system font stack (no web-font fetch), and respects `prefers-reduced-motion`.

## Extending RavenScope

RavenScope is built to be forked and extended. Two clean seams:

**Add a new radio or platform** — implement the `CaptureBackend` interface in `ravenscope/capture/base.py`. A backend's only job is to return a `Sample` (a `bssid → RSSI` dict, optionally with SSIDs and the primary BSSID) each time `read()` is called; the engine handles timing, DSP, fusion, and state. Register it in `ravenscope/capture/__init__.py`. Use `linux.py` / `windows.py` / `ping.py` as templates.

**Connect a live CSI source** — `ravenscope/capture/csi.py` validates the ESP32-S3/RuView ADR-018 UDP frame stream and provides a separately calibrated CSI motion score. The current integration does not produce breathing, heart-rate, pose, or through-wall imaging, so those capabilities remain locked. `ravenscope/capture/ruview_csi.py` only probes whether the optional RuView package is installed; that probe is not a live-stream check.

Other good places to tinker: thresholds and hysteresis in `state.py`, the despike/detrend/energy DSP in `dsp.py`, and the multi-AP fusion + sectoring in `fusion.py`.

Run the standard-library test suite from the repository root with:

```sh
PYTHONPATH=. python tests/test_ravenscope.py
```

## Privacy

Capture, analysis, dashboard, and optional SQLite logging run locally. RavenScope has no hosted service or external telemetry. The optional SQLite log lives in a file the user controls (`--db PATH`, or `--no-store` to disable it). It records aggregate motion/state and authorized per-radio signal history — never packet contents or who is connected. Optional ntfy messages go only to an explicitly configured localhost/private-network topic and contain no raw Wi-Fi measurements. No camera, no microphone, no wearable.

## Credits & acknowledgments

RavenScope was inspired by, and implements the RSSI sensing tier described in, the [**RuView**](https://github.com/ruvnet/ruview) WiFi-sensing project by [@ruvnet](https://github.com/ruvnet). RuView articulates the "any WiFi / no hardware" tier (coarse RSSI-based presence and motion) alongside its CSI-based tiers, and the idea of treating neighboring routers as free radar illuminators comes from that work.

For precision about what this repository contains: RavenScope's DSP pipeline, state machine, fusion, server, and dashboard are an **independent, from-scratch implementation using only the Python standard library** — no RuView source code is vendored or copied here. The only point of contact is the optional `ruview_csi.py` probe, which *imports* the `ruview` / `wifi-densepose` package **only if it has been installed separately**, to detect a CSI core; that package is not a dependency and is not bundled. Work that builds on the CSI tier via RuView should credit and follow the license of the RuView project for that portion.

## License

MIT — see [LICENSE](LICENSE).
