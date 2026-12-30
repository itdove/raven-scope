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

RavenScope can watch Wi-Fi signal strength (RSSI) from authorized access points and validated Channel State Information (CSI) frames from explicitly authorized ESP32/RuView receivers. Access points and receivers are independent. RuView ADR-018 CSI identifies its receiver node and operating channel, but not a reliable transmitter BSSID, so CSI observations are always attributed to the receiver. Receiver/type sensing policies can be enabled independently; no ESP32 is permanently assigned to an access point. RSSI needs no extra hardware. Unavailable selected sensors are reported as unknown/degraded, never as an empty room.

Because WiFi travels through interior walls, a body in the radio path registers even when it isn't in line of sight — so RavenScope picks up **coarse motion on the other side of an interior wall**, off the routers already in the building. That's the genuinely surprising part, and it's real. The capability section below explains exactly how far it goes, and where it stops.

It runs entirely on commodity hardware using only the Python standard library, and it's built to be forked and extended.

**See the updated dashboard:** seven responsive tabs for live activity, signal history, room captures, sensor paths, calibration, settings, and diagnostics. The screenshots use the built-in simulator and generic `Demo AP` labels; they contain no real network names or BSSIDs.

**Alarm setup and Uptime Kuma:** see the [Alarm and Uptime Kuma guide](docs/alarm-system.md) for state semantics, templates, and API examples.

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

The locked rows are **physically impossible from RSSI alone** — no software can recover them without channel-state information (CSI). Installing the RuView Python package or host application does not make CSI available: RavenScope requires a live, valid ADR-018 UDP stream from an explicitly authorized source IP and node ID before marking CSI connected. The current integration reports receiver-level CSI signal quality, calibration, and motion score; it does not consume RuView vitals/pose packets or claim those extractors are producing verified results.

## Read-only RSSI diagnostic capture

For controlled evaluation, the diagnostic client polls a running RavenScope
instance without changing its calibration, detector settings, or fingerprint
training data. Capture a 15-minute quiet session with:

```bash
raven-scope-diagnostic capture --label EMPTY --duration 900 \
  --url http://127.0.0.1:8731/api/state \
  --output /tmp/ravenscope-empty.jsonl
```

`EMPTY` means no intentional human movement in the monitored area. For a
five-minute walking session, start the capture and mark each deliberate walking
interval from a second terminal with separate commands:

```bash
raven-scope-diagnostic capture --label MOTION --duration 300 \
  --url http://127.0.0.1:8731/api/state \
  --output /tmp/ravenscope-motion.jsonl
raven-scope-diagnostic annotate --capture /tmp/ravenscope-motion.jsonl \
  --event walking-start
raven-scope-diagnostic annotate --capture /tmp/ravenscope-motion.jsonl \
  --event walking-end
```

The `annotate` command is run at each interval boundary. Markers are written to
`<capture>.annotations.jsonl`, separate from the capture and fingerprint
classifier. The capture contains source timestamps and ages, raw RSSI and
baseline deviation with the backend's unit, per-path and aggregate energy,
state transitions, expected/missing paths, receiver health, poll errors, and
backend sample timestamps. `pseudo-dBm` values are explicitly identified and
must not be interpreted as physical dBm. The captured reference baseline is
the first adaptive baseline observed during that session; the existing API
does not separately expose the original calibration baseline.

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
python3 -m ravenscope --allow-ssid example-net --allow-ssid example-net-5g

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

- `access_points` is the optional authorized transmitter inventory. Each AP has a stable ID, display name, installation location, and one or more unique BSSIDs. BSSID entries can stay as MAC strings or use a mapping with optional `label`, `band`, and `channel`. When no label is supplied, RavenScope shows the AP name plus any configured band/channel. This `channel` is AP metadata for RSSI paths; it does not configure a CSI receiver. BSSIDs authorize RSSI paths; a CSI-only installation may leave this section empty.
- `receivers` describes collection hardware. Multiple `linux_wifi` receivers may use distinct local interfaces; an `esp32_csi` receiver has a stable RuView `node_id`, explicit UDP sender-IP/CIDR allowlist, bind address/port, and calibration policy. An optional `management_address` enables read-only polling of `GET http://DEVICE_IP:8032/ota/status`; when omitted, Raven-Scope infers it only from one unambiguous IPv4 `/32` `allowed_sources` entry. Receiver settings are not stored on AP entries. Linux RSSI measurements identify emitter BSSIDs; ESP32 frame RSSI and CSI remain receiver measurements and never claim a per-frame source MAC. Remote RSSI transport is not implemented in this phase.
- `sensing_links` enables or disables one receiver/type policy (`rssi` or `csi`). A link does not select a transmitter in topology. For ESP32 radio-link history and fingerprints, Raven-Scope uses only the runtime `effective_filter_mac` and radio channel, together with receiver identity. Persisted `filter_mac`, configured Wi-Fi association (`wifi_bssid`), and actual association (`connected_bssid`) are displayed independently and never substitute for the effective filter.

ESP32 runtime metadata is polled independently of sensing (default every 30 seconds, configurable with `--receiver-metadata-interval`). The endpoint is read-only; Raven-Scope does not reboot or reconfigure the device. A null effective filter means explicitly unfiltered; an absent field, invalid field, stale response, and unavailable endpoint remain distinct states. A persisted/effective filter mismatch is shown without changing the runtime radio-link identity. Effective source or channel changes start isolated histories and require a confirming poll before the new monitored source is associated; ADR-018 still does not carry that source per packet.

The dashboard can toggle configured sensing links; updates are validated and atomically written to the topology file. Each receiver has its own pane and availability switch. RSSI emitter BSSIDs can be enabled or disabled separately for each RSSI receiver; those choices are saved in private settings, not written into the topology or fingerprint data. CSI panes show emitters with known matching channel evidence as candidates only; there are no per-emitter CSI controls because ADR-018 frames contain no emitter identity. Start with [`topology.example.yaml`](topology.example.yaml), replace every example value, and keep local network details private. ESP32 runtime node IDs are discovered from `/ota/status`; topology `node_id` is no longer required, and `expected_node_id` is an optional strict operator-managed expectation. RavenScope validates duplicate IDs/BSSIDs, receiver capabilities, runtime identity bindings, sender source networks, and link references. It uses no third-party YAML parser.

CSI arrives as standard RuView ADR-018 UDP frames (default port 5005). RavenScope accepts the unmodified 20-byte ADR-018 header followed by its declared I/Q payload directly. Every frame is attributed to its configured receiver/node, never to an emitter. The UDP sender IP/CIDR is validated independently.

RavenScope validates ADR-018 magic/header/payload geometry, signal metadata, sequence progression, configured receiver node ID, and sender address. The ADR-018 frequency field is carried into live receiver-level CSI measurements. A valid, recent frame is required for CSI to be considered connected; RuView package installation alone is not evidence of a live stream. Node ID and sender-IP allowlists are configuration filters, not cryptographic device identity: unauthenticated UDP can be spoofed by an attacker able to send from an allowed address. Use a trusted, appropriately segmented network.

ADR-018 byte 16 is frame RSSI and byte 17 is noise floor; both are signed 8-bit dBm values, validated in the `-127..0` range. Frame RSSI is the receiver driver's reading for the frame that supplied CSI, not an RSSI observation attributed to the node's associated AP. Only newly received frames advance a separate per-ESP32 `LinkProcessor`; packet gaps are not synthesized as readings. Each ESP32 keeps independent RSSI and CSI processing state. `wifi_bssid` is an association restriction, not packet identity; `connected_bssid` is the actual associated AP. Persisted `filter_mac` may differ from the currently applied `effective_filter_mac`. Only the effective value identifies the monitored radio link, and only when it is fresh; the channel is part of that link identity. ADR-018 does not report the source MAC per measurement, so graph and history labels describe the effective monitored source, not per-frame attribution. An unknown effective MAC is retained with unresolved AP identity.

For a one-off raw-pair comparison, `--csi-iq-capture PATH` writes a separate owner-only JSONL file labeled quiet, then movement. The default is 30 seconds per phase; use `--csi-iq-quiet-seconds` and `--csi-iq-movement-seconds` to set other positive lengths (up to 300 seconds total). For RuView's automatic 1,200-frame threshold calibration, make the quiet phase long enough to contain 1,200 accepted frames before walking; the needed time depends on the receiver's actual CSI rate. Start RavenScope when the quiet interval begins and move at the phase boundary. Keep the environment and channel consistent across both phases. The file is created only if the path does not already exist, finalized automatically, and is not added to SQLite. Replay the same frames through both host detectors:

```bash
raven-scope-csi-replay /path/to/csi-iq.jsonl
# Machine-readable details, or only one receiver when the capture has several:
raven-scope-csi-replay /path/to/csi-iq.jsonl --format json --node-id 7
```

The report includes quiet/movement raw-statistic distributions, positive-frame rates, quiet false-positive frames, and movement detection latency. RavenScope positives use its normalized amplitude-change score and `--motion-enter` (default 0.28); RuView positives use its native raw-energy threshold, hysteresis, and clear debounce. The RuView host adapter's 0–1 gauge is not a RuView score. With automatic thresholding, the report states whether all 1,200 calibration samples were observed; an incomplete calibration must not be treated as a calibrated threshold comparison. The replay uses only frames present in the capture, so UDP or firmware DSP drops cannot be reconstructed.

Configure the ESP32's CSI channel in RuView; RavenScope does not set it and instead reads the operating frequency from ADR-018 frames. Changing channels marks CSI fingerprints for the old frequency stale.

#### Adding an unmodified RuView CSI receiver

1. Download and flash the official prebuilt RuView ESP32 CSI firmware bundle that matches the board target and flash size; use the [upstream ESP32 CSI guide](https://github.com/ruvnet/RuView/blob/main/firmware/esp32-csi-node/README.md) and [official releases](https://github.com/ruvnet/RuView/releases). Choose a release/configuration that emits raw ADR-018 CSI UDP frames. RavenScope does not require building a custom image or changing upstream firmware.
2. Use RuView's standard [`firmware/esp32-csi-node/provision.py`](https://github.com/ruvnet/RuView/blob/main/firmware/esp32-csi-node/provision.py) workflow to configure Wi-Fi, a unique `--node-id`, and RavenScope's LAN address with `--target-ip` (and `--target-port 5005` when not using the default). Follow the upstream tool's secure password-file guidance; provisioning configures NVS and is separate from flashing firmware.
3. The node streams raw ADR-018 UDP directly to RavenScope; a RuView host container/server is not in this data path. Reserve or record the receiver's LAN sender IP, then add an `esp32_csi` receiver with the matching `node_id` and a narrow `allowed_sources` CIDR. Add an enabled `csi` sensing link. For native ADR-018, no AP/BSSID entry is needed.
4. Confirm the dashboard reports a fresh ADR-018 receiver-level measurement and calibration. Do not interpret the node ID or source-IP match as cryptographic authentication.

Consult the [upstream RuView ESP32 CSI node guide](https://github.com/ruvnet/RuView/tree/main/firmware/esp32-csi-node) and its `provision.py` help for the current board-specific release and provisioning details. This workflow does not require or imply any change to an already deployed receiver.

Each ESP32 receiver can select its CSI algorithm independently in the dashboard: **RavenScope amplitude change** (the default) or **RuView reference phase variance**. The selection is saved in the topology YAML and resets that receiver's transient CSI evidence; it does not modify receiver firmware or RSSI processing. The RuView host reference follows upstream phase extraction and unwrap, Welford variance, periodic top-K selection, recent primary-phase variance, and native presence threshold/hysteresis. Configure optional `ruview_top_k`, `ruview_presence_threshold` (zero means adaptive), and `ruview_max_subcarriers` (128 or 256) on an ESP32 receiver. For RuView reference mode the raw, unbounded phase variance and native presence decision are exposed separately. RavenScope maps the native energy to a 0–1 gauge only to fit its existing room-state interface; that adapter is not RuView's native score.

Each ESP32's **Receiver sensing mode** is independently saved in private sensing settings and survives restart when the global sensing mode is **Hybrid** or **Automatic fallback**. Its choices are CSI-only or frame-RSSI-only. Global CSI-only or RSSI-only temporarily forces that technology on every ESP32 without erasing the saved per-receiver choices. Legacy saved `Combined` choices are treated as CSI-only. The CSI motion-algorithm control is shown only for receivers currently configured to use CSI. Receiver-level RSSI motion score remains separate from raw dBm, learned dBm baseline, and dB deviation. The RSSI graph shows raw frame RSSI in absolute mode or its baseline deviation in deviation mode; normalized receiver motion score remains in its own score panel.

RavenScope's original CSI algorithm continues to use calibrated log-amplitude deltas. At the top-level Hybrid mode, both technologies must be connected and calibrated. The default `max` fusion takes the stronger normalized technology score; choose `--hybrid-fusion mean` to average scores, or `--hybrid-fusion weighted --hybrid-rssi-weight 0.65` to assign a 65% RSSI share. The technology-level scores remain independently visible in health and history. A cached score can remain available during the short stale grace and combine with fresh evidence from the other technology until it ages out, but it does not count as a fresh motion-confirmation observation. Room-state advancement still requires fresh active evidence. Missing/stale selected technology reports degraded or unknown rather than a zero score or empty-room claim. Choose Automatic fallback when single-technology failover is desired.

The RuView reference is a host comparison, not exact device parity. ADR-018 does not carry RuView's NVS edge-processing settings, sanitized first-word I/Q bytes are unrecoverable, and UDP gaps can omit frames processed by device DSP. Replay reports sanitized frames and observed sequence gaps; use raw phase energy/native decisions rather than a saturated adapter score as evidence of detection. These limits also mean a replay cannot reconstruct firmware-side processing for missing or modified bytes.

`--allow-ssid` filters capture samples before they reach DSP/fusion, the dashboard, or SQLite. On Linux, both `nmcli` and the connected-AP `iw` fallback are filtered; missing or hidden SSIDs are excluded when an allow-list is active. `--ignore-bssid` exclusions take priority over the allow-list.

`--allow-bssid` is repeatable and filters BSSIDs in normal mode. Linux `--strict-own-network` requires at least one valid `--allow-bssid`; it reads only the current association and RSSI using `iw dev <iface> link`. It does not run `nmcli dev wifi list`, initiate a broad scan, or fall back to ping. If the interface is disconnected, the reported BSSID is invalid, or it is not allowlisted, no sample reaches DSP, storage, dashboard, or API processing. When association changes, old per-BSSID DSP history is dropped.

Strict mode controls RavenScope's own capture requests, not the radio stack: NetworkManager, the kernel driver, or firmware may still perform autonomous background scans or other connection-management activity. BSSID allowlisting is a software filter, not authentication of an access point; RSSI remains coarse telemetry reported by the OS/driver. The mode does not disable or alter an existing Wi-Fi connection.

### Access-point inventory, privacy, and history

With `--config`, the AP BSSID inventory is a strict privacy allowlist for observations that claim a transmitter: unlisted RSSI emitters are discarded before DSP, fusion, the dashboard/API, or SQLite. ADR-018 CSI has no transmitter BSSID to disclose and is authorized by its configured receiver node ID and UDP sender-IP allowlist instead. Linux groups authorized radio BSSIDs under their configured physical AP and band. `--allow-bssid` can further restrict Linux capture; `--allow-ssid` cannot be combined with a topology file.

The topology file is checked for edits while RavenScope runs. A valid external change takes effect automatically (normally within one second), without changing existing SQLite history. Unchanged receiver/AP definitions retain their state where applicable. Invalid edits leave the last valid topology in place and expose the validation error in the dashboard/API. Removed BSSIDs are removed from live state immediately.

In ordinary Linux discovery, `nmcli dev wifi list` may receive neighboring BSSIDs, frequencies, and signal readings as part of OS-level discovery. RavenScope drops every BSSID outside the explicit topology inventory before constructing a sample or sending data to DSP, storage, dashboard, or APIs. If no authorized BSSID is available, the filtered result is empty; RavenScope does not fall back to unrestricted capture or ping. For a mode that avoids RavenScope-initiated broad scans, use `--strict-own-network` with an allowlist; it can report only the currently associated allowed BSSID.

Linux `nmcli` RSSI is a percentage-derived pseudo-dBm value, not physical dBm. RavenScope reads `nmcli ... --rescan no` and matches each value to the kernel's cached per-BSSID `iw ... scan dump` last-seen timestamp; it does not request an active scan. A cached repeat does not advance DSP, calibration, motion state, or signal history. Observations older than three seconds are excluded from RSSI fusion. This age measures when the driver/kernel last saw the BSSID, not a guaranteed beacon or channel-sounding time; driver and NetworkManager scan cadence can still limit freshness. Without matching kernel age metadata, an `nmcli` value is reported unavailable rather than assumed live. Missing or stale observations are not treated as fresh. The connected `iw link` path still reports driver-provided physical dBm.

AP names and BSSID-to-physical-AP assignments are supplied by the user; RavenScope cannot verify that a BSSID truly belongs to a physical device. BSSIDs can be spoofed, and ordinary discovery may still expose neighbor radio metadata transiently to the OS or driver.

SQLite stores aggregate motion/state samples and timestamped signal history attributed by receiver and sensing type. ADR-018 rows may carry the effective monitored source MAC as a radio-link key (including an unresolved MAC), but never as per-frame identity; null, absent, stale, and unavailable effective filters use separately identified receiver-scoped routes. Linux RSSI keeps raw dBm/pseudo-dBm in `value` and its learned baseline separately. ESP32 frame-RSSI rows keep the normalized motion score in `value` for detection and store raw dBm, learned dBm baseline, and dB deviation in distinct fields. History aggregates retain raw/deviation minima and maxima so short excursions remain visible when a graph bucket averages multiple observations. CSI motion scores are stored separately with protocol and attribution level. AP and receiver display metadata is captured with each new measurement. The dashboard keeps up to 30 days by default; choose `--history-retention-days 7`, `30`, or `90` to change retention. Pruning covers signal, motion, and event rows. `--no-store` disables history. On startup, old signal rows without receiver attribution are removed; motion, events, and topology-aware signal history are kept.

The dashboard associates link-motion energy with its contributing APs and shows AP installation labels. These labels describe the access point, not a person or moving object. RSSI does **not** establish room-level human localization; the left/center/right indicator is only a relative signal-sector cue, not a validated movement location.

### Dashboard alarm control

The Arm/Disarm control works without a password by default. To require authentication, set `RAVENSCOPE_CONTROL_PASSWORD` to at least 12 visible ASCII characters. The dashboard then asks for it in a masked password dialog, with an eye button to reveal it; after successful authentication it is kept only for that tab's session. The live dashboard state is broadcast to all connected browsers, so another device's changes appear immediately.

The **Sensing** tab contains the sensing-mode selector and separate receiver availability controls. Choose **CSI-only**, **RSSI-only**, **Hybrid**, or **Automatic fallback**; fallback preference can be CSI first or RSSI first. Mode changes apply immediately, preserve the arm/disarm state, and do not reset baselines. Automatic fallback uses receiver connectivity, freshness, and calibration readiness—not motion scores. Defaults are a 1.5-second failover delay, 5-second primary recovery confirmation, and 10-second minimum dwell before returning to a technology. While the preferred technology recovers, the current healthy fallback stays selected. If neither technology is healthy and calibrated, RavenScope reports `UNKNOWN`.

### Technology-specific room-state thresholds

RSSI and CSI retain their existing, different score calculations. RSSI computes each link’s RMS of detrended RSSI residuals, subtracts its learned noise floor, applies a saturating response, then uses the strongest eligible reliable link as room energy. CSI compares adjacent log-amplitude subcarrier vectors, removes a calibrated noise threshold, normalizes the excess into `0–1`, and uses the strongest calibrated receiver score as room energy. These normalized scores are not assumed to be directly comparable, so each technology has an independent `still_enter`, `motion_enter`, and `active_enter` set. A score at or above a boundary enters that state. Each set must satisfy `0 <= still_enter < motion_enter < active_enter <= 1`.

RSSI-only and CSI-only use their own complete threshold sets. Automatic fallback uses the set for the currently active technology; a switch waits for fresh evidence and discards pending room-state debounce evidence. Hybrid preserves the score-fusion policy: it applies the configured `max`, `mean`, or weighted-mean operator independently to the RSSI and CSI STILL, MOTION, and ACTIVE boundaries. It does not select a set based on whichever live sensor score is larger. The existing absolute hysteresis band, debounce count, and empty hold remain shared and unchanged; the hysteresis band is applied to the selected set’s boundaries.

The Sensing tab shows both three-boundary sets and the effective set. “Use shared values” copies the current shared `StateConfig` triplet into both RSSI and CSI and saves all six values explicitly. Existing settings files remain loadable: prior per-technology `motion_enter` overrides are retained when valid, while missing STILL/ACTIVE values and missing motion overrides use the current shared `StateConfig` boundaries. Invalid legacy overrides fall back to the shared triplet. The API snapshot reports both technology sets and the complete effective set in `motion_thresholds`.

Alarm confirmation keeps its own sensitivity, window/duration, and minimum qualifying peak count (default 3). Sensitivity retains its established mapping—**Low** selects ACTIVE, **Medium** MOTION, and **High** STILL—but its effective cutoff comes from each applicable technology’s selected boundary. RSSI retains consecutive fresh per-path confirmation. CSI uses a rolling window: the configurable number of qualifying observations must be distributed across at least half of the window, and the time-integrated score excess above cutoff must reach `cutoff × half-window`; a lone peak does not confirm. For the monitor-facing activity state, qualified tiers are prioritized **ACTIVE > MOTION > STILL > EMPTY**, so enough ACTIVE observations win even when there are more MOTION observations. Hybrid evaluates each technology independently and does not combine their confirmation evidence. Cached readings do not count, and stale gaps or receiver outages clear the evidence. A technology switch requires fresh confirmation evidence from the newly active technology.

The **Alarm & Activity History** tab includes monitor-facing activity-state and estimated-location transitions plus arm/disarm transitions, with the arm state recorded for each row when known. History is local and subject to event-history retention. RavenScope does not deliver notifications or track notification-channel status; external monitoring tools own that responsibility.

Settings persist in private files under `~/.config/ravenscope/`: alarm confirmation, receiver-scoped RSSI emitter toggles, receiver availability, sensing mode, technology-specific room thresholds, and path baselines are stored separately. Existing global BSSID-disable settings migrate to each configured RSSI receiver on startup. Override the sensing settings and calibration path file with `--sensing-settings PATH`. The settings file stores RSSI baselines by receiver ID and BSSID, plus CSI baselines by receiver ID with no BSSID. Room fingerprints remain in the database and are separate.

Use the **Calibration** tab when the room is empty to discard active RSSI/CSI noise baselines and learn fresh ones without restarting RavenScope. You can recalibrate all enabled paths, one receiver-level CSI path, or one receiver/emitter RSSI path. Calibration resets the live detector state but keeps stored history and room fingerprints. A path can complete calibration only after fresh, authorized measurements arrive; offline or quiet emitters remain waiting rather than receiving synthetic observations. Keep people and other moving activity out of the room until calibration completes.

Linux RSSI calibration is independently learned per BSSID by the active RSSI receiver; a newly observed AP radio can calibrate without resetting already-calibrated links. Each ESP32 has an independent receiver-level frame-RSSI baseline keyed by receiver ID, with no BSSID. CSI calibration identity is likewise receiver-level. Additional Linux RSSI receivers currently expose measurements but do not have independent DSP baselines. Per-link source ages are reported as fresh, cached, stale, or unavailable. Cached repeats do not create samples; stale readings are excluded from fresh motion confirmation. During a receiver dropout, RavenScope retains completed calibrations for up to 30 seconds; transient DSP windows reset across longer gaps.

### Room fingerprint localization

Room localization is a separate, explicitly labelled model; it does not replace or train from the `EMPTY` / `STILL` / `MOTION` / `ACTIVE` heuristic activity state machine. Start a quiet whole-home `EMPTY` capture, then record labeled `MOTION` sessions in each user-named room for 60–120 seconds. Multiple sessions are supported. `STILL` and `ACTIVE` sessions are optional and are retained as labels for later model expansion. A path requires a quiet baseline and at least two motion sessions in each of at least two rooms before its independent leave-one-session-out validation can promote it.

Each stored feature is identified by receiver ID, optional transmitter BSSID, measurement type, and feature name, with the original timestamp and topology-path signature. Receiver-level ESP32 RSSI and CSI fingerprints use no transmitter BSSID. ESP32 RSSI fingerprints retain raw RSSI, baseline/deviation, signal quality, and normalized motion score as separate features; the score is never substituted for dBm. Completed capture sessions are not edited in place; short captures remain recorded as incomplete and are excluded from training. Use the room-scoped reset control to delete every saved capture and feature for one exact room label. Resetting a label that contains an `EMPTY` quiet-baseline capture can affect localization for all rooms. Receiver/AP position or relevant radio-configuration changes mark old path data **Stale** without deleting it. CSI fingerprints are receiver-level, and the ESP’s observed frame frequency is included in the path signature; changing channel marks that path stale, while training for an earlier frequency is retained and reused if the ESP switches back. CSI captures recorded before frequency tracking was added have no frequency attribution and need to be recaptured once on the current channel.

The runtime classifier scores each validated sensing path independently and combines those path-level results only when actual measurements are fresh (5 seconds) and within a 2.5-second timestamp window; features within one path must also meet the same timestamp-skew bound. It requires at least 50% coverage of the currently validated path set and 75% of a path's expected features. Fusion uses only a validated path cohort trained for the same room set. It never invents synchronized samples or interpolates missing measurements; insufficient coverage or low confidence produces **Unknown** or **Ambiguous**. Signal recalibration does not delete or retrain fingerprint sessions. Database storage is required; `--no-store` disables fingerprint capture.

Sensing and analysis continue while disarmed. Raw room-state samples and signal observations remain available in RavenScope’s local history and dashboard stream. The monitor-facing state is gated: `/api/monitoring` reports `monitor_state: "DISARMED"` and `motion_estimated_location: null` while disarmed. While armed, it holds the highest qualified activity tier while that tier’s required samples remain in the rolling window. Disarming clears the active alarm immediately without resetting sensing or calibration.

The armed flag and arming timestamp are persisted in `~/.config/ravenscope/arm-state.json` (override with `--arm-state PATH`). On POSIX systems the file is created with owner-only (`0600`) permissions. A restart preserves the state and remaining exit delay.

Use Uptime Kuma or another external monitor against `/api/monitoring` and query `monitor_state`. See the [alarm guide](docs/alarm-system.md) for the JSON Query rule and notification templates. `/api/health` remains independent of armed state.

Without a password, any client that can reach RavenScope can change the arm state. With a password, the dashboard server still uses HTTP, so the password is not encrypted in transit. Use a trusted network or an HTTPS reverse proxy, and do not expose the control endpoint directly to the public internet.

### Monitoring API and Uptime Kuma

The integration surface is intentionally small:

- `GET /api/health` returns process health (`{"status":"ok","healthy":true}`).
- `GET /api/monitoring` is the narrow external activity contract and returns exactly `armed`, `monitor_state`, and `motion_estimated_location`—not the full `/api/state` snapshot or an `activity_state` field. While disarmed, it returns `monitor_state: "DISARMED"` and a null location. While armed, it reports the highest tier with enough discrete room-state samples in the rolling window (`ACTIVE` before `MOTION`, then `STILL`, then `EMPTY`); if a raw `MOTION`/`ACTIVE` tier lacks enough samples, it falls back to `STILL`. Unavailable sensing can instead report `UNKNOWN`, `DEGRADED`, or `CALIBRATING`. The location is a room ID only when armed, the monitor state is `MOTION`/`ACTIVE`, and fingerprint localization is confident; otherwise it is JSON `null`. The internal confirmed `alarm_active` flag is not part of this response.
- `GET /api/alert-history` returns retained activity-state, estimated-location, and arm/disarm transitions (up to 100 recent events), with their arm state when known. Activity and location events include `motion_estimated_location` (a room ID or `null`). It has no notification-delivery fields and returns `503` when storage is disabled.
- `GET /api/state` remains the full local dashboard/diagnostic snapshot and includes raw detection data; external monitors should use the gated `/api/monitoring` endpoint. CSI receiver health and measurements include current/previous antenna and subcarrier counts, frequency, PPDU type and frame flags, comparison-change indicators, sequence advance/gap counts, per-element log-amplitude-delta percentiles, ESP-reported RSSI/noise floor, calibration noise floor, and score clamp bounds.
- `GET /api/signal-history?start=UTC_EPOCH&end=UTC_EPOCH&points=1200&offset=0` returns downsampled authorized RSSI/CSI signal buckets and graph events for a range of at most 25 hours, allowing a full local day across daylight-saving changes. Timestamps are UTC epoch seconds; the dashboard displays them in browser-local time and pages bounded results. RSSI and CSI are returned as separate series; missing samples remain gaps rather than being interpolated or fused into an aligned trace. CSI buckets include frequency, PPDU-type, frame-flag, antenna and subcarrier ranges; raw log-amplitude-delta percentiles, ESP RSSI/noise-floor ranges, calibration floor and score bounds; sequence-gap/missing-frame counts; and counts of adjacent frames whose layout or comparison metadata differed. The live snapshot also includes the latest and previous frame metadata plus the changed fields.
- `POST /api/control` accepts `{"armed": true}` or `{"armed": false}`. It requires a matching `Bearer` password when `RAVENSCOPE_CONTROL_PASSWORD` is set; otherwise it is unauthenticated. It returns the updated dashboard snapshot.
- `POST /api/sensing-link` accepts a configured `link_id` and boolean `enabled`. It requires the same optional control-password authentication and atomically updates the `--config` topology YAML. `/api/state` includes the independent AP inventory, receiver definitions, sensing policies, and current validated measurements.
- `POST /api/sensing-mode` accepts `{"mode":"rssi|csi|hybrid|fallback","fallback_priority":"CSI_FIRST|RSSI_FIRST"}`. The priority field is optional and keeps its existing value when omitted. The selected mode and priority persist across restarts.
- `POST /api/motion-thresholds` accepts all six finite normalized values: `rssi_still_enter`, `rssi_motion_enter`, `rssi_active_enter`, `csi_still_enter`, `csi_motion_enter`, and `csi_active_enter`. Each technology must satisfy `0 <= still_enter < motion_enter < active_enter <= 1`. Values persist in the sensing-settings file; snapshots report both complete sets, the effective set, selected mode, active technology, and Hybrid fusion policy.
- `POST /api/sensing-test` accepts `{"action":"start","unavailable":"csi|rssi"}` or `{"action":"clear"}`. This in-memory diagnostic simulation is off by default, does not disconnect hardware or rewrite sensor samples, freezes calibration learning for the simulated technology, and suppresses stored motion samples and fingerprint updates until cleared. It is automatically gone after application restart.
- `POST /api/alarm-settings` accepts `sensitivity`, `motion_confirmation_seconds`, and `motion_confirmation_peaks` (1–100, default 3).
- `POST /api/receiver` accepts a configured `receiver_id` and boolean `enabled`; `POST /api/bssid` accepts `receiver_id`, `bssid`, and boolean `enabled` to toggle one RSSI emitter path for that receiver. The legacy BSSID-only request applies to all configured RSSI receivers. Both use the same optional control-password authentication and preserve existing signal history and fingerprints.
- `POST /api/recalibrate` accepts `{}` to reset all currently enabled sensor baselines, `{"bssid":"AA:BB:CC:DD:EE:FF"}` to reset that configured emitter's active RSSI path, `{"receiver_id":"linux-receiver","bssid":"AA:BB:CC:DD:EE:FF","measurement":"rssi"}` to reset one RSSI receiver/emitter path, or `{"receiver_id":"esp32-receiver","measurement":"csi","attribution_level":"receiver"}` to reset one receiver-level ADR-018 path. Pair-specific recalibration leaves other receiver/technology baselines intact. If a target is not currently observed, calibration begins when it is seen again. All forms use the same optional control-password authentication and return the updated snapshot.
- `POST /api/fingerprint/session` accepts `{"action":"start","room_id":"Example room B","activity":"MOTION"}` or `{"action":"stop"}` to record a user-labeled fingerprint session. It uses the same optional control-password authentication. The current localization decision, path calibration statuses, path coverage, and timestamp skew are included in `/api/state`.
- `POST /api/fingerprint/reset` accepts `{"room_id":"Example room B"}` and permanently deletes that room label’s saved fingerprint sessions and features, then rebuilds the localization model. It refuses to reset a room with an active capture and uses the same optional control-password authentication.

When selected evidence is unavailable or calibrating while armed, `/api/monitoring` reports `UNKNOWN`, `DEGRADED`, or `CALIBRATING` instead of `EMPTY`. While disarmed it always reports `DISARMED`.

The Diagnostics tab compares RSSI and CSI receiver counts, freshness, calibrated paths, native motion scores, confirmation decisions, and active/exclusion reasons independently. The Signals tab's RSSI and CSI charts share event overlays and plot points at their actual timestamps; failover, recovery, and mode-switch events are marked without aligning non-simultaneous observations or merging the technologies' score scales. RSSI can be shown as absolute dBm or deviation from its recorded baseline; CSI motion score stays on its separate 0–1 axis. The graph supports local-date navigation, 1/5/10/15/30-minute and 1/6/12/24-hour windows, drag panning, and live follow.

### Trying the sensing modes

1. Open **Settings**, choose **CSI-only**, and apply. Watch the Live sensor health for fresh/calibrated CSI and the Diagnostics comparison for RSSI marked inactive. Walk through the monitored space to test ESP32 receiver.
2. Choose **RSSI-only** and apply. Confirm RSSI is fresh and calibrated; CSI remains visible for comparison but does not contribute to the decision.
3. Choose **Hybrid**. Both technologies must be configured, connected, fresh, and calibrated before the existing hybrid fusion is used.
4. Choose **Automatic fallback → CSI first**. In Diagnostics, start **CSI unavailable**. After the failover delay, confirm RSSI becomes active; clear the simulation and verify CSI returns only after health stabilization and the minimum dwell.
5. Repeat with **RSSI first** and **RSSI unavailable** to verify CSI takeover and recovery.

The diagnostic simulation never changes the physical receiver, calibration record, or stored signal samples. It suppresses alarms and stored motion/fingerprint updates while active; press **Clear** when finished. Use a quiet room for real baseline calibration, not during these motion tests.

With `--config`, RSSI transmitter records are restricted to configured AP BSSIDs and include AP installation metadata and receiver attribution. `location_type` is `ap_installation`; `movement_location` is always `null`. An installation label describes the AP/receiver placement, not where a person is. An ESP32 `effective_filter_mac` may be retained as an unresolved monitored radio-link key, but it is not assigned an AP or installation location unless it matches the configured inventory. If a source cannot be resolved, the summary says so and location remains null.

The summary uses the configured AP name verbatim; for example, a configured name of `AP-1` appears as `Motion-related signal variation — AP-1`.

It can also be installed as a console command with `pip install -e .`, after which `raven-scope` runs it directly.

### Calibration matters

For the first ~30 seconds RavenScope learns the room's *quiet* baseline. **Stay still or step out of the room during calibration.** A clean baseline is the difference between a crisp empty/occupied readout and a jumpy one — in testing, a clean calibration gave roughly a 5× separation between "quiet room" and "person moving" energy. If detection feels insensitive to gentle movement, recalibrate carefully, then consider lowering the active technology's `motion_enter` boundary in the Sensing tab (more sensitivity, more false triggers).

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

The self-contained dashboard has seven keyboard-accessible tabs under a persistent status and alarm header. It adapts to narrow screens, uses the system font stack without fetching web fonts, and respects `prefers-reduced-motion`. Live state and events arrive over Server-Sent Events.

| Tab | What it shows |
|---|---|
| **Live** | Room activity state and rolling energy, a compact sensing-mode control, an illuminator scope with a persistent short label for each emitter (hover still shows details), relative left/center/right signal-sector scores, contributing APs, recent events, fingerprint estimate, and RSSI/CSI health. The scope is a relative signal-sector view—not a room or person location. |
| **Signals** | Time-bounded RSSI/CSI history, with independent series per receiver, attribution identity (BSSID or receiver-level), and measurement type. Choose absolute RSSI or per-sample baseline deviation, filter RSSI/CSI/Hybrid, navigate dates and time windows, pan or follow live data, and inspect event overlays. Missing observations remain gaps; series are not fused into a synthetic trace. |
| **Rooms** | Current fingerprint-localization decision and per-room fingerprint status, plus explicit labeled capture controls, saved session history, and room-scoped training reset controls. A room is marked fingerprinted only when its labeled sessions validate on enough active fingerprint paths. **Capture again** selects that room for another motion session without deleting existing captures. Live predictions are never turned into training observations. |
| **Sensing** | Sensing strategy and thresholds, plus a compact card per physical receiver with one availability switch, technology, location/interface or node ID, connection/freshness/calibration status, and contribution or fallback-standby state. **Emitter & receiver measurements** show separate RSSI motion and CSI motion/quality meters. **Advanced Receiver & Emitter Configuration** has one pane per receiver: RSSI emitters can be toggled for that receiver, while CSI panes show on-channel emitter candidates without claiming CSI attribution or offering per-emitter controls. Sensing mode selects detection strategy rather than turning hardware on/off. |
| **Calibration** | RSSI receiver–BSSID paths plus receiver-level ADR-018 CSI paths, grouped by technology, with attribution labels, live signal and freshness, stored calibration state, and path-specific recalibration where supported. Recalibrate all resets active baselines for enabled paths and detector/confirmation state; it keeps signal history and room fingerprints. |
| **Alarm & Activity History** | Alarm sensitivity, confirmation window and peak count, arm/disarm controls, and retained activity/location history. CSI diagnostics include the score cutoff, qualifying observation count, time spread, accumulated evidence, and current reason. |
| **Diagnostics** | Independent RSSI/CSI comparison, diagnostic-only outage simulation, backend and update-rate details, recent events, and occupancy history. Occupancy is the **7-day average by clock hour**, labeled `7-day average · by hour`. |

The dashboard Arm/Disarm control remains in the header. If password protection is enabled, controls require the configured password; the dashboard continues sensing while disarmed.

### Dashboard screenshots

The screenshots use the built-in simulator with a synthetic topology: generic `Demo AP` labels and locally administered demo BSSIDs, never real network details. The Sensing capture shows the per-receiver RSSI BSSID selection controls. For the privacy allowlist and strict own-network options, see [Access-point inventory, privacy, and history](#access-point-inventory-privacy-and-history). Rooms shows the expected unknown localization result because no fingerprint captures have been saved.

#### Live

![Live tab](docs/dashboard-live.png)

#### Signals

![Signals tab](docs/dashboard-signals.png)

#### Rooms

![Rooms tab](docs/dashboard-rooms.png)

#### Sensors

![Sensing tab](docs/dashboard-sensors.png)

#### Calibration

![Calibration tab](docs/dashboard-calibration.png)

#### Alarm & Activity History

![Alarm & Activity History tab](docs/dashboard-settings.png)

#### Diagnostics

![Diagnostics tab](docs/dashboard-diagnostics.png)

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

Capture, analysis, dashboard, and optional SQLite logging run locally. RavenScope has no hosted service or external telemetry. The optional SQLite log lives in a file the user controls (`--db PATH`, or `--no-store` to disable it). By default, it records aggregate motion/state and authorized per-radio signal history, not packet contents or who is connected. Explicitly enabling `--csi-iq-capture` writes accepted signed CSI I/Q pairs and receiver/frame metadata to a separate owner-only file for one bounded 60-second capture; it is not stored in SQLite and should be deleted after analysis. No camera, no microphone, no wearable.

## Credits & acknowledgments

RavenScope was inspired by, and implements the RSSI sensing tier described in, the [**RuView**](https://github.com/ruvnet/ruview) WiFi-sensing project by [@ruvnet](https://github.com/ruvnet). RuView articulates the "any WiFi / no hardware" tier (coarse RSSI-based presence and motion) alongside its CSI-based tiers, and the idea of treating neighboring routers as free radar illuminators comes from that work.

For precision about what this repository contains: RavenScope's DSP pipeline, state machine, fusion, server, and dashboard are an **independent, from-scratch implementation using only the Python standard library** — no RuView source code is vendored or copied here. The only point of contact is the optional `ruview_csi.py` probe, which *imports* the `ruview` / `wifi-densepose` package **only if it has been installed separately**, to detect a CSI core; that package is not a dependency and is not bundled. Work that builds on the CSI tier via RuView should credit and follow the license of the RuView project for that portion.

## License

MIT — see [LICENSE](LICENSE).
