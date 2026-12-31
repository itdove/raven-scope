# RavenScope UI/UX redesign roadmap

**Tracking rule:** This file is the persistent phase checklist. Implement only a
phase explicitly requested by the user. Do not mark a phase complete until its
automated checks pass and the user has validated the interface.

**Master-spec issue:** `docs/ui-ux-redesign.md` is absent. The Phase 1 and Phase
2 checklists are based on the complete phase requests supplied in the
conversation. The remaining phases retain their supplied names and planned
dependencies, but their requirement-level checklists must be completed from the
master specification before those phases begin. Do not infer or omit their
requirements.

## Phase status

| Phase | Name | Status |
|---|---|---|
| 1 | Navigation reorganization | Complete — automated and manual validation passed |
| 2 | Receiver-centric signal graphs | Complete — officially accepted after deployed visual review and final manual validation |
| 2B | Receiver identity and calibration reliability | Complete — accepted; included in official Phase 2 closure |
| 2C | Independent receiver measurements and UI | Complete — accepted; included in official Phase 2 closure, with all 11 final manual checks passed |
| 2C.1 | Independent calibration storage | Complete — accepted; schema, identity/context, and compatible restore validation passed |
| 2C.2 | Algorithm switching and calibration lifecycle | Complete — accepted; switching, restore, and lifecycle validation passed |
| 2C.3 | Independent receiver RSSI/CSI configuration | Complete — accepted; independent settings and integrated live checks passed |
| 2C.4 | Independent receiver UI and telemetry | Complete — accepted; telemetry, responsive controls, and dropdown focus preservation passed |
| 2C.5 | ESP32 receiver independent RSSI/CSI deployment | Complete — accepted; protected baseline, integrated checks, and controlled restart passed |
| 2b.1 | Independent measurement persistence | Accepted — automated, live, and visual validation passed |
| 2b.2a | Dynamic receiver identity and routing | Complete — incorporated into Phase 2B |
| 2b.2b | Receiver capability and policy controls | Deferred — separate work, not required for Phase 2B completion |
| 2b.2c | Fusion, fallback, and confirmation | Deferred — separate work, not required for Phase 2B completion |
| 3 | Radar and independent receiver/emitter status | Phases 3.1 and 3.2.1–3.2.3 accepted; Phase 3.2.4 published, not deployed; Phase 3.2.5 user-accepted and published via PR #11, not deployed; Phases 3.2.6–3.4 not started |
| 3.1 | Unified receiver, emitter and radio-link status | Complete — accepted after user manual validation and deployment evidence |
| 3.2 | Receiver and emitter page reorganization | Phases 3.2.1–3.2.3 accepted; Phase 3.2.4 published, not deployed; Phase 3.2.5 user-accepted and published via PR #11, not deployed; Phase 3.2.6 not started |
| 3.3 | Multi-receiver radar | Roadmap only; not started |
| 3.4 | Integrated multi-receiver validation | Roadmap only; not started |
| 4 | Overview and motion cool-off presentation | Not started |
| 5 | Settings consolidation and calibration | Not started |
| 6 | Room fingerprint training interface | Not started |
| 7 | History and activity timeline | Not started |
| 8 | Diagnostics and performance metrics | Not started |
| 9 | Responsive design and accessibility | Not started |

## Phase 1: Navigation reorganization

**Status:** Complete. User confirmed that all nine pages were visually reviewed,
manual browser validation passed, and the navigation/component placement was
accepted.

### Implementation checklist

- [x] Replace the seven former main tabs with Overview, Signals, Rooms,
  History, and Settings.
- [x] Add Settings sub-tabs for Detection, Receivers & Emitters, Calibration,
  Alarms & Integrations, and Diagnostics.
- [x] Keep the secondary Settings navigation in the sticky application chrome.
- [x] Reuse the existing page sections and controls; retain their DOM IDs so
  existing rendering and control handlers continue to target the same elements.
- [x] Place the live dashboard in Overview.
- [x] Keep signal history and current measurement paths in Signals.
- [x] Keep the current room estimate and fingerprint capture in Rooms.
- [x] Move activity/arm history and the existing hourly activity heatmap to
  History without changing its data source or calculation.
- [x] Move sensing mode and room-state thresholds to Settings → Detection.
- [x] Move receiver availability, advanced receiver/emitter configuration, and
  measurements to Settings → Receivers & Emitters.
- [x] Move calibration controls to Settings → Calibration.
- [x] Move alarm trigger confirmation to Settings → Alarms & Integrations.
- [x] Move technology comparison, capabilities/integrations, fallback tests,
  runtime diagnostics, and diagnostic event log to Settings → Diagnostics.
- [x] Keep the global header status and arm/disarm control.
- [x] Keep Overview's sensing-health summary and consolidate the duplicate
  sensing-mode selector under Settings → Detection.
- [x] Keep the history heatmap neutrally labeled as activity history because it
  represents average motion energy, not independently verified occupancy.
- [x] Keep configuration controls mounted while changing tabs; navigation only
  changes panel visibility.
- [x] Preserve the former tab preference by migrating it to the new main and
  Settings sub-tab preferences.

### Automated tests

- [x] Confirm all five main and five Settings tabs are exposed.
- [x] Confirm mapped components remain in their new panels.
- [x] Confirm main and Settings selections restore after refresh.
- [x] Confirm legacy navigation preferences migrate correctly.
- [x] Confirm repeated navigation does not add handlers or polling loops.
- [x] Confirm both navigation rows retain keyboard tab behavior.
- [x] Confirm Signals refreshes its graph when revisited and History loads on
  entry.
- [x] Run the existing Python and frontend regression suites.
- [x] Run `git diff --check`.

**Results:** the Phase 1-only staged snapshot passed `python -m pytest -q` —
161 passed, 38 subtests — and `node --test tests/test_navigation.js` — 8
passed. The combined working tree also passed `python -m pytest -q` — 207
passed, 43 subtests — and `node --test tests/*.js` — 15 passed. Diff checks
were clean.

### Manual/live validation

- [x] Verify the live instance serves the updated navigation.
- [x] Verify sensing remains connected during navigation and existing receiver
  enable/disable, detection, calibration, room-capture, and alarm controls remain
  usable.
- [x] Verify no browser console errors and that graph/history/diagnostics render.
- [x] User reviews the interface and confirms Phase 1 acceptance.

**Live HTTP check:** the running RavenScope process responded healthy on
`192.0.2.10:8731`, reported RSSI mode with two receivers and two links, and
reported the visible RSSI receiver connected, fresh, and calibrated. It served
all five main and five Settings navigation entries. No browser executable is
available in this environment; the user has since confirmed manual browser
validation, including review of all nine pages and the required controls.

**Manual validation result:** User reviewed all nine pages, accepted the new
navigation and component placement, and confirmed the manual browser checks
passed.

### Acceptance criteria

- [x] Five main tabs and five Settings sub-tabs are present in the implementation.
- [x] Existing panels are reorganized without backend, database, sensing
  algorithm, device, or configuration changes.
- [x] Automated regression checks pass.
- [x] Live/manual validation passes.
- [x] User validation received; Phase 1 is complete.

### Remaining issues

- The master specification file is absent; restore or provide it before
  Phase 3 requirements are expanded.

## Phase 2: Receiver-centric signal graphs

**Status:** Complete and officially accepted by the user on 2026-12-29,
including Phases 2B and 2C. The normalized RSSI/CSI and global Hybrid
persistence/API/visualization implementation was deployed and passed controlled
restart checks, focused live visual review, and the final manual validation
listed below.

**Proposed dependencies:** Phase 1 (Signals location and navigation baseline).

### Implementation checklist

- [x] Organize signal history into dynamically discovered receiver cards while
  retaining each radio-link identity and keeping its series independent.
- [x] Support RSSI, CSI, and Hybrid graph filters and Absolute/Deviation RSSI
  display controls without changing detection mode or receiver/hardware settings.
- [x] Use one shared date, zoom, and time range across receiver graphs.
- [x] Show physical RSSI in dBm and signed RSSI-minus-baseline deviation in dB;
  keep normalized RSSI/CSI motion scores separate and labeled as scores.
- [x] Read downsampled physical RSSI from its explicit `mean_rssi_dbm`,
  `mean_rssi_baseline_dbm`, and `mean_rssi_deviation_db` fields; use current
  live raw fields when available, never the normalized score.
- [x] Hide Absolute/Deviation controls for CSI and label them RSSI-only in
  Hybrid mode.
- [x] Show dynamic receiver names and visible, individually selectable emitter
  legends below graphs; keep technical BSSID/channel/attribution details
  expandable.
- [x] Render existing explicit ESP32 normalized RSSI score rows separately and
  avoid a second CSI score chart when the CSI graph already displays that
  metric.
- [x] Persist and expose calibrated Linux normalized RSSI scores, then render
  them separately from physical RSSI without replacing missing history with
  zero. Historical rows remain null and secondary Linux paths without an
  existing score processor remain unavailable.
- [x] Expose only persisted global Hybrid fusion samples in the selected range
  and render them outside receiver panels on the shared graph range.
- [x] Draw consecutive valid measurements as line segments, breaking at missing
  values and retained history segment boundaries; do not interpolate or smooth.
- [x] Render the configured receiver name as the prominent card heading, with
  its dynamic location and receiver type directly underneath.
- [x] Apply RSSI/CSI/Hybrid selection to physical and normalized score graphs;
  keep the existing CSI score chart singular.
- [x] Format x-axis ticks for the selected window (seconds for short windows,
  minute/hour/date context for longer windows) in local time.
- [x] Use a readable, multi-line empty state and omit the zero-deviation
  reference line when there are no plotted values; retain actual zero values.
- [x] Discover configured receivers, emitters, and measurement paths from live
  topology plus retained history; show disabled receivers and inactive paths
  through explicit visibility options.
- [x] Represent disconnected receivers, unknown/receiver-level attribution, and
  historical paths without inventing measurements or emitter identity.
- [x] Attribute ADR-018 data to an emitter only when the effective monitored
  source is current; label it as runtime source context, not per-frame identity.
- [x] Keep the original graph-presentation change in the frontend and fixture
  regression coverage; it did not alter the backend history pipeline, sensing
  algorithms, firmware, or configuration. Historical score persistence/API work
  is tracked separately below.

### Automated and fixture regression checks

- [x] Verify independent radio-link series remain distinct inside receiver
  groups and each receiver chart draws only its own series.
- [x] Verify Absolute/Deviation units and baseline behavior, separate normalized
  scores, and shared graph time range.
- [x] Verify non-empty ESP32 physical RSSI series from aggregated history and
  live data, including baseline-free Absolute RSSI and unavailable Deviation.
- [x] Verify Linux Wi-Fi RSSI alongside ESP32 RSSI/CSI, Hybrid presentation,
  CSI control visibility, receiver names, visible series selection, normalized
  score history charts, and global Hybrid range/gap behavior.
- [x] Verify connected lines, missing-value/segment gaps, live/history
  continuity, multiple emitter series, short-window tick precision, consistent
  technology filters, and empty-state versus actual-zero behavior.
- [x] Verify historical RSSI history keeps persisted per-sample baselines and
  deviations through aggregation, including samples after a baseline change.
- [x] Verify effective-source versus unknown ADR-018 attribution, pending/stale
  source handling, and historical-path visibility.
- [x] Verify disabled and disconnected receiver presentation and that graph
  controls do not invoke sensing/configuration changes.
- [x] Run `python -m pytest -q` — 207 passed, 43 subtests.
- [x] Run `node --test tests/*.js` — 30 passed.
- [x] Parse the complete inline JavaScript and run `git diff --check`.

### Live and manual validation

- [x] Inspect live ESP32 receiver `/api/state` values and the fully paginated
  `/api/signal-history` response without changing sensing configuration.
- [x] Run the corrected frontend graph-series builder against the actual live
  ESP32 receiver API rows and verify a non-empty physical RSSI series and finite
  signed-deviation value.
- [x] User visually validates the RSSI, CSI, and Hybrid Signals graphs and
  confirms Phase 2 and Phase 2b.1 acceptance.

**Live ESP32 receiver evidence:** The live receiver is `ESP32 CSI receiver` (`node_id: 7`,
`receiver_id: esp32_receiver`), in RSSI mode, with current effective source
`02:00:00:00:01:04` and radio-link context `<synthetic-radio-context-1>`. The 5-minute
history response spanned three pages and contained 249 RSSI and 744 CSI rows
for ESP32 receiver. The latest RSSI history bucket at epoch `1798427000.198` contained
`mean_rssi_dbm: -73.0`, `mean_rssi_baseline_dbm: -74.0306`, and
`mean_rssi_deviation_db: +1.0306`; its normalized RSSI motion score was `0.0`
(a valid score, not a missing value). At the corresponding live sample
(`1798427000.197794`), `/api/state` reported raw RSSI `-73 dBm`, baseline
`-74.0306 dBm`, deviation `+1.0306 dB`, and normalized RSSI score `0.0`.
CSI reported normalized motion score `0.027015` at `1798427000.197801`;
CSI baseline/deviation were null because those are not CSI metrics. The source
attribution and radio-link identity matched the current ESP32 receiver link. Running
the corrected builder on those actual API rows produced 249 non-empty physical
RSSI points and the same `+1.0306 dB` deviation.

History is paginated at 2,000 rows; later pages must be included when counting
all receiver rows. Historical samples without explicit physical RSSI or
baseline fields remain unavailable rather than being reconstructed from motion
scores. Live API checks are not browser-level visual acceptance.

**Root cause:** ADR-018 already parses signed RSSI at byte offset 16 and the
receiver pipeline persists raw RSSI, baseline, and deviation alongside the
normalized RSSI score. The history API downsampler returns those physical
measurements under aggregate names (`mean_rssi_dbm`, etc.). The graph builder
looked only for the unaggregated `rssi_dbm` field when promoting a score row
into the physical series, leaving the raw graph series empty even though the
API had real measurements. The correction consumes explicit aggregate or live
physical fields and never infers dBm from the normalized score.

**Historical baseline behavior:** Each persisted RSSI sample stores the
measurement-time baseline in `baseline`; ESP32 receiver RSSI samples also store
`rssi_baseline_dbm` and `rssi_deviation_db`. History aggregation computes
generic RSSI deviation from each row's persisted `value - baseline`, and
averages the explicit ESP32 deviation fields. Recalibration does not rewrite
prior samples or apply the new baseline retroactively; aggregated buckets show
means of the historical values. The regression fixture verifies distinct
baseline/deviation values across a later baseline change. No baseline algorithm
was changed.

**Change boundary:** the original graph-presentation work was frontend-only.
The subsequent historical-score implementation is a bounded persistence/API/
visualization change; it does not alter sensing math, calibration identities,
firmware, topology, or receiver configuration.

### Acceptance criteria

- [x] Receiver-centric graphs preserve independent radio-link data and show
  physical RSSI, signed deviation, and normalized scores distinctly.
- [x] Receiver/technology/history fixture regressions and all automated suites
  pass.
- [x] Live API and served-markup checks pass without changing runtime settings.
- [x] User visually validates the original RSSI, CSI, and Hybrid Signals graphs.
- [x] Persist and expose calibrated Linux RSSI scores and stored global Hybrid
  history, and verify separate receiver/global score rendering and synchronized
  navigation in automated tests.
- [x] Complete focused live visual review of the deployed RSSI, CSI, and Hybrid
  views, including current empty and retained populated Hybrid ranges and
  desktop/tablet/mobile layouts.
- [x] Receive final user acceptance, including acceptance of Phases 2B and 2C.

### Separate Phase 3 prerequisite

- The master specification is absent from this checkout and must be restored
  before Phase 3 implementation requirements are expanded. This does not block
  the user's acceptance and closure of Phase 2.

### Global application layout alignment correction (2026-12-28)

**Status:** Implemented and included in the user's accepted Phase 2 closure.
This correction does not include historical motion-score work.

**Root cause:** the header/navigation and `#dashboard-main` already share the
same `.wrap`, so they did not have separate outer containers. The wrapper's
`1240px` maximum left wide displays underused. More importantly, the shared
grid used fractional tracks with implicit min-content minimums, while nested
grid items/cards retained their automatic minimum widths. Content-dependent
minimum sizes could let Overview/page grids extend beyond their shared
container. `body { overflow-x: hidden }` then concealed horizontal overflow
instead of fixing it.

**Correction:** `.wrap` is now a centered, full-width responsive container
capped at `1600px`, with equal responsive gutters. Header, both navigation
rows, and `#dashboard-main` explicitly fill that shared width. Main grids use
shrinkable `minmax(0, …)` tracks and zero-minimum grid children; long event
text can wrap. Overview and Signals canvases are width/max-width constrained
to their graph hosts. The global horizontal-overflow hiding rule was removed.
Existing narrow-screen stacking and the radar presentation were preserved.

**Validation:** `tests/test_layout_responsive.js` adds three CSS/shell
regressions. `node --test tests/*.js` passed **39 tests**;
`python -m pytest -q tests/test_signal_history_frontend.py` passed **1 test**;
`git diff --check` passed. Firefox 162 headless DOM checks verified container
alignment, balanced margins, Overview/sidebar/radar containment, graph sizing,
and no document horizontal overflow at **1920, 1440, 1024, and 768px** across
Overview, Signals, Rooms, History, and all Settings sub-tabs. A temporary
Signals canvas was used to verify graph sizing inside its host. Firefox
headless screenshots of the running application were also rendered and
visually checked at the requested **1920, 1440, 1024, 768, and 390px** widths;
at 768px the Overview columns stack, and at 390px the header, navigation, and
cards remain within the viewport. Screenshot evidence was retained locally and
is not included in this repository. Firefox WebDriver enforces a
500px minimum viewport here, so exact 390px geometry was visually checked from
the live screenshot rather than WebDriver metrics. No RavenScope restart or
runtime/configuration change was made; the existing server serves the updated
HTML on subsequent requests.

**Manual validation result:** The user confirmed desktop, tablet, and 390px
mobile layouts, shared edges with live data, Overview radar-sidebar fit, Signals
graph resize after navigation, and no page-level horizontal scrolling. Each
Settings sub-tab was also checked at 390px. This correction is included in the
official Phase 2 acceptance below.

### Current Phase 2 requirement audit (2026-12-29)

The master UI/UX document, `docs/ui-ux-redesign.md`, is absent from this
checkout and is being restored separately. The user has confirmed that it
explicitly requires independent historical RSSI and CSI normalized motion
scores and a separate combined score where available. This audit checks those
requirements against the implementation and automated tests; it does not infer
other requirements from the missing document. No live API or runtime settings
were changed for this implementation pass.

**Evidence basis:** the signal-graph implementation is in
`ravenscope/web/index.html`; focused frontend regressions are in
`tests/test_signal_history_graph.js` and are exercised by
`tests/test_signal_history_frontend.py`. The implementation is covered by
full-suite Python and JavaScript tests; see the validation result below. The
previously recorded read-only API checks did not change sensing mode, settings,
calibration, or process state. The user has now completed and accepted the final
visual review, including simultaneous ESP32 RSSI/CSI history under the graph
Hybrid filter.

| Requirement | Status | Evidence / limitation |
|---|---|---|
| One panel per applicable receiver | Implemented and verified | Receiver models are built from configured receivers plus retained paths; regressions cover independent receiver groups. Live state exposes Linux Wi-Fi receiver and ESP32 CSI receiver. |
| Prominent configured receiver name | Implemented and verified | Receiver card heading uses the configured name; frontend regression checks the heading. |
| Receiver location, type, and runtime status | Implemented and verified | Card shows location/type and a status badge based on the snapshot. Live ESP32 receiver was bound to configured runtime node, endpoint-matched, connected, and fresh. |
| Independent emitter/radio-link series | Implemented and verified | Series retain receiver, link, technology, source, and context identity; a regression checks that one receiver chart cannot draw another receiver's link. |
| Visible emitter legends with friendly names and locations | Implemented and verified | Friendly AP name/location are shown in the per-series legend; BSSID and channel remain in expandable technical details. |
| Individual series selection | Implemented and verified | Each legend has an independent persisted selection; regressions cover per-series selection and refresh stability. |
| Collapsible receiver panels | Implemented and manually validated | Native `<details>` panels collapse/reopen correctly and retain the selected presentation preference. |
| Consistent emitter colors | Implemented and manually validated | BSSID-keyed colors were visually reviewed across independent series. |
| Linux Wi-Fi receiver absolute RSSI in dBm | Implemented and verified | Linux history carries physical `value`/`metric: rssi`; the RSSI graph labels Absolute as dBm. The live history window contained 708 such rows. |
| Linux Wi-Fi receiver baseline deviation in dB | Implemented and verified | Linux history carries per-sample `baseline` and signed `deviation`; the Deviation graph labels dB. All 708 Linux rows in the sampled window had both fields. |
| ESP32 absolute RSSI in dBm | Implemented and verified | ESP32 receiver history exposes `mean_rssi_dbm`; all 50 ESP32 RSSI buckets in the sampled window had a physical value. Current live API also supplied raw `rssi_dbm: -72`. |
| ESP32 baseline deviation in dB | Implemented and verified | The same 50 buckets had `mean_rssi_baseline_dbm` and `mean_rssi_deviation_db`. A live sample reported `-72 dBm`, baseline `-71.8532 dBm`, deviation `-0.1468 dB`. |
| Actual historical physical measurements | Implemented and verified | Physical values come from explicit raw or aggregated RSSI fields, not a normalized score. The sampled history had 708 Linux and 50 ESP32 RSSI rows. |
| Absolute RSSI available without a learned baseline | Implemented and verified | Fixture regression verifies raw RSSI remains drawable without a baseline while Deviation is unavailable. No value is inferred from a score. |
| Correct handling of missing measurements | Implemented and verified | Regressions verify gaps are not connected/interpolated, empty state is distinct from a true zero, and unavailable deviation is not fabricated. |
| CSI plotted as the existing CSI metric | Implemented and verified | CSI rows use the existing `motion_score` value; 120 such ESP32 receiver rows were present in the sampled minute. The graph does not relabel it as physical RSSI/CSI. |
| Clear normalized CSI labeling | Implemented and verified | CSI graph and tooltips identify a normalized motion score on a 0–1 scale. |
| No misleading physical units for CSI | Implemented and verified | CSI score graph uses score units and an independent score axis; it does not display dBm or dB. |
| Absolute/Deviation behavior when only normalized CSI is available | Implemented and verified | Controls are hidden for CSI; in Hybrid they are explicitly scoped to RSSI only. A focused regression covers both states. |
| Separate RSSI and CSI plots inside a receiver panel | Implemented and manually validated | Separate per-technology plots were confirmed with simultaneous ESP32 receiver RSSI and CSI history under the graph Hybrid filter; global sensing mode was not changed. |
| ESP32 RSSI data available in Hybrid | Implemented and manually validated | ESP32 receiver RSSI physical/score plots and CSI score plot appeared independently under the graph Hybrid filter. |
| Independent physical/score axes | Implemented and verified | RSSI physical graphs and normalized CSI/score graphs use separate canvases and independently computed extents; no mixed-unit axis is used. |
| Separate normalized motion evidence | Implemented and verified | Normalized score charts are separate from physical RSSI charts; CSI's existing score is not duplicated into a second CSI score chart. |
| Historical RSSI motion scores | Implemented; new history only | Calibrated primary Linux scores are persisted in nullable `motion_score`, separate from physical `value`; the history API exposes a uniform score field for Linux and explicit ESP32 score rows. Old rows are not backfilled; secondary Linux paths without a calculated processor remain null. |
| Historical CSI motion scores | Implemented and verified | Fresh calibrated ESP32 receiver CSI observations are persisted as independent `metric: motion_score` rows; the API returned 120 in the sampled minute. Uncalibrated, stale, or absent observations remain unavailable rather than being replaced with zero. |
| Combined motion scores where supported | Implemented and manually validated | A bounded time-range query returns only existing `samples.energy` rows with `sensing_mode='hybrid'`; the separate global chart was confirmed with retained samples and shares the selected graph range. Gaps remain segmented. |
| Score calculation versus active detection mode | Implemented and verified | Per-technology collection and score processors continue independently of the selected detection mode. The global combined output is calculated only for ready active Hybrid decisions; its stored sample is not a receiver/link score. |
| Score/physical separation | Implemented and verified | Score canvases are labeled `normalized motion score` / `score · 0–1`; physical RSSI retains dBm or signed-deviation dB labels. |
| Shared time navigation across graphs | Implemented and verified | Receiver, per-link score, and global Hybrid charts read the same `graphRange()`; range controls trigger the same history fetch. |
| Date selection and previous/next day navigation | Implemented and verified | Date, previous-day, and next-day controls use the shared graph range and retained-history bounds. |
| Return to live | Implemented and verified | The Live control returns the shared range to current time and re-enables live-follow behavior. |
| Persistent graph preferences | Implemented and verified | Filter, RSSI display mode, zoom, visibility, disabled/inactive options, collapsed receiver panels, and score-panel expansion are stored in browser local storage. |
| Stable controls during live refresh | Implemented and verified | Refreshes update graphs without overwriting a focused date input; request-ID regression prevents an older response from replacing newer data. |
| Disabled-receiver visibility option | Implemented and verified | A graph-only persisted checkbox controls disabled receiver panels; it does not alter receiver configuration. |
| Inactive historical-path visibility option | Implemented and verified | A separate graph-only persisted checkbox exposes disabled/inactive historical paths without enabling them. |
| Correct effective-source attribution | Implemented and verified | Live ESP32 receiver metadata was fresh and bound, endpoint-matched, channel 6, source `02:00:00:00:01:04`, context `<synthetic-radio-context-2>`; API rows label this `effective_monitored_source`, not per-frame identity. |
| Independent radio-link processing | Implemented and verified | RSSI and CSI remain separate API series and link identities. The current minute contained both ESP32 receiver types and nine configured Linux Wi-Fi receiver transmitters. |
| No duplicate processing | Implemented and verified | The sampled API window had zero duplicate `(ts, link_id)` groups; deduplication and persistence have automated regression coverage. |
| No retroactive attribution of unknown-source history | Implemented and verified | Regressions cover unknown/stale/pending ADR-018 sources and ensure old identity is not guessed or backfilled. Current attribution remains explicitly scoped to the fresh effective source. |
| Preservation of historical measurements and calibration | Implemented and verified | Live API showed 11 stored/loaded/calibrated calibration paths and recent historical rows for both receivers. The ESP32 RSSI calibration path currently reports `waiting_for_context` / `receiver_metadata_not_fresh` for persistence status even though its live measurement was fresh and calibrated; keep this diagnostic nuance visible rather than treating it as missing measurements. |

**Read-only live API history:** in the 60 seconds ending
`2026-12-28T18:47:33Z`, `/api/signal-history` returned 120 ESP32 receiver CSI score
rows, 50 ESP32 receiver RSSI score/physical rows, and 708 Linux Wi-Fi receiver physical RSSI
rows, with zero duplicate timestamp/link groups. Every ESP32 RSSI bucket had
explicit physical RSSI, baseline, and deviation fields; every Linux Wi-Fi receiver row
had physical value, baseline, and deviation.

**Read-only live API state:** at `2026-12-28T18:45:18Z`, RavenScope was ready
in configured/active CSI mode; no mode change was made. ESP32 receiver identity was
bound to configured runtime node, endpoint-matched, and fresh; its effective monitored
source was `02:00:00:00:01:04`, channel 6, context
`<synthetic-radio-context-2>`. The current ESP32 receiver sample was connected/fresh and reported
RSSI `-72 dBm`, baseline `-72.7236 dBm`, deviation `+0.7236 dB`, normalized
RSSI score `0.000`, and CSI score `0.0344`. This proves measurement
availability, not that a browser rendered the current Hybrid view.

At `2026-12-28T19:21:10Z`, the read-only
`/api/history?mode=hybrid` request returned zero samples in its fixed recent
15-minute window. This is consistent with the last observed active mode being
CSI; it does not establish that no older Hybrid samples exist.

### Historical motion-score findings

- **Linux RSSI:** `LinkProcessor.push()` in `ravenscope/dsp.py` computes the
  existing normalized per-link energy from detrended RSSI residual RMS and its
  calibrated noise floor:
  `1 - exp(-max(0, rms - floor) / (1.5 * floor))`. In the engine,
  `_process(..., publish=False, per_radio_calibration=True)` continues to
  update primary Linux RSSI processors even when CSI is the selected detection
  mode. `_persist_rssi_signals()` now stores a finite calibrated score in the
  nullable `motion_score` column while leaving `value`, `baseline`,
  `metric='rssi'`, and physical units unchanged. Rows before this change remain
  null; do not calculate scores retroactively from old RSSI. Secondary Linux
  paths without an existing score processor remain null.
- **ESP32 RSSI:** `_persist_receiver_rssi_signals()` calculates the existing
  receiver-level RSSI score using its `LinkProcessor`; fresh, calibrated score
  observations are persisted as `signal_type=rssi`, `metric=motion_score`,
  with score in `value` and physical frame RSSI/baseline/deviation in separate
  columns. Fresh uncalibrated observations are stored as raw RSSI, without a
  score. History is throttled to about one sample per second per link.
- **ESP32 CSI:** `_persist_csi_signals()` stores fresh, calibrated
  `_csi_score_value()` results as a separate `signal_type=csi`,
  `metric=motion_score` row. The RuView path converts its existing raw energy
  to RavenScope's normalized 0–1 score; this implementation does not change
  that mapping. CSI and frame-RSSI use distinct technology link IDs. Their history
  is complete for observations accepted by the existing fresh/calibrated
  persistence gates, not for calibration, outage, stale, or absent intervals.
  A persisted score of `0.0` is a valid score; missing score remains null/gap.
- **Combined Hybrid:** `_run()` computes per-technology evidence, and the
  active Hybrid decision passes the existing RSSI and CSI aggregate scores to
  `_fuse_hybrid()` (configured `max`, `mean`, or `weighted` policy). That
  result is the global `snapshot.energy`, not a score belonging to any one
  receiver or emitter. `Store.log_sample()` already persists it in
  `samples.energy` with `sensing_mode='hybrid'`, approximately once per second
  when the decision state advances and diagnostics are not suppressing writes.
  `GET /api/history?mode=hybrid` still exposes recent global samples. The
  range-based `GET /api/signal-history` now separately returns bounded,
  downsampled `global_hybrid_scores` from stored `samples` rows with
  `sensing_mode='hybrid'`. Segments preserve gaps; this series is not attributed
  to any receiver or emitter.
- **Detection-mode dependence:** per-technology DSP/score production and
  independent RSSI/CSI history persistence are separate from detection
  participation. The global fused score is mode-dependent: a global combined
  score is produced only for a ready active Hybrid decision. Existing
  unavailable, calibration, freshness, and mode-transition gaps must remain
  missing; they must not become zero.

### Focused implementation record (implemented, deployed, and accepted)

1. **Persist Linux RSSI scores without overloading physical values.** A nullable
   `motion_score` field is populated from the existing primary Linux
   `LinkProcessor.stats.energy` only when finite and calibrated. Physical RSSI,
   baseline, metric, and units are untouched. No score is invented for
   secondary Linux paths without an existing score processor.
2. **Preserve ESP32 score semantics and expose a uniform API field.** Existing
   ESP32 RSSI and CSI score rows remain independent and retain
   `metric='motion_score'`/`value`. History exposes `motion_score` using the
   new Linux field or explicitly score-typed existing values. `null` remains
   distinct from `0.0`.
3. **Expose global Hybrid history from existing storage.** A bounded Store
   query filters the selected UTC range strictly to
   `sensing_mode='hybrid'`. The endpoint returns it separately from receiver
   signals, with aggregate score and real gap boundaries. It never reconstructs
   a global score from RSSI/CSI rows.
4. **Render both levels separately.** Per-link scores have independent
   normalized-score plots, distinct from physical RSSI. The clearly labeled
   global Hybrid chart is outside receiver panels and uses the same graph
   range, date, zoom, and live controls. It is shown only for the Hybrid graph
   filter and retains the “not assigned to a receiver or emitter” label.

**Database/schema impact:** the implementation adds one nullable REAL
`motion_score` column with an idempotent migration and score-range validation.
Signal-history aggregation exposes score and score-range fields while
preserving physical `value`. The existing `samples.energy` and
`sensing_mode` columns supply global history; no global schema change or extra
sample writes are needed. Old Linux scores remain null and old ESP32 rows are
not rewritten. No live database was opened or migrated during this pass.

**Affected files:** `ravenscope/engine.py` (pass through the existing Linux
score), `ravenscope/store.py` (nullable score column, migration, validation,
aggregation, and global range query), `ravenscope/server.py` (range API
payload), and `ravenscope/web/index.html` (separate per-link and global charts
using the shared graph range). `ravenscope/dsp.py` and
`ravenscope/fusion.py` should remain unchanged.

**Automated regressions:** `tests/test_ravenscope.py` covers Linux score
persistence alongside unchanged physical RSSI, null/migration behavior,
valid zero, ESP32 score compatibility, and global Hybrid range/mode/gap
filtering. `tests/test_signal_history_graph.js` covers separate Linux
physical/score rendering, zero/null gaps, the global chart's shared range and
segment breaks, and existing ESP32 independence. The Python frontend wrapper
also runs the graph suite. No test reconstructs historical scores from raw
measurements.

**Automated validation (2026-12-29):** `python -m unittest discover -s tests`
passed **264 tests**; `node --test tests/*.js` passed **62 tests**. The Python
run emitted `ResourceWarning` notices from unchanged calibration-persistence
test code that uses unclosed file readers (`tests/test_calibration_persistence.py`);
these are unrelated to the score changes and are deferred as a separate test
hygiene follow-up.

### Phase 2 completion record

1. [x] Persist and render normalized Linux RSSI scores separately; old rows
   remain unavailable.
2. [x] Preserve existing ESP32 RSSI/CSI scores and expose global Hybrid
   samples from `samples.energy` in range-based history.
3. [x] Render per-link and global score charts on the shared range, preserving
   missing values and valid zeroes.
4. [x] Complete focused live visual validation and receive final Phase 2
   acceptance. The review did not switch sensing mode or change
   receiver/calibration settings.

The completed visual review did not change sensing mode, calibration, settings,
or firmware. Deployment and its controlled restart were separately authorized
before this review.

### Focused live validation

The user completed the deployed-app review using graph-only controls. The
results below are recorded without any sensing-mode, calibration, receiver,
topology, or firmware change during visual validation.

- [x] Open **Signals** and verify one card each for **Linux Wi-Fi receiver** and
  **ESP32 CSI receiver**, with location/type and a plausible current runtime badge.
- [x] In **RSSI**, inspect absolute dBm and signed deviation dB for the
  Linux Wi-Fi receiver emitters and ESP32 receiver. Confirm friendly emitter names/locations,
  independent series, stable colors, and that physical measurements and
  normalized RSSI scores remain in separate plots.
- [x] Exercise per-series selection and inspect graph tooltips; confirm a real
  zero remains visible while missing values show as gaps.
- [x] In **CSI**, confirm the ESP32 receiver plot is labeled as a normalized 0–1 score,
  not dBm/dB, and that Absolute/Deviation controls are hidden.
- [x] In the graph's **Hybrid** filter (not the sensing-mode control), confirm
  ESP32 receiver shows separate RSSI and CSI plots from the existing history. Verify
  RSSI mode labels affect only its physical RSSI plot and the normalized scores
  remain in their separate section.
- [x] Confirm the normalized RSSI score chart is distinct from physical RSSI.
  New calibrated Linux samples may show scores; retained samples from before
  this change must remain unavailable instead of being reconstructed.
  If the selected retained range contains Hybrid decision samples, confirm the
  global combined score chart is separate from all receiver cards and is
  explicitly not assigned to a receiver or emitter; if no such samples exist,
  verify the empty/missing state rather than expecting zeros. Both the current
  empty global range and a retained populated range were reviewed.
- [x] Collapse and reopen each receiver card; change one emitter selection,
  and verify those preferences survive a page refresh.
- [x] Select an earlier date, use previous/next day and Return to live, and
  confirm the shared range; verify zoom changes the common receiver/score window.
- [x] Verify graph filter, RSSI Absolute/Deviation, and zoom preferences survive
  a page refresh; observe a live refresh while controls remain stable.
- [x] Toggle disabled receiver, emitter, disabled measurement-technology, and
  disabled/inactive historical-path visibility. Confirm these options only
  change graph visibility and do not change receiver or sensing configuration.
- [x] Check the browser console for errors. Do not change sensing mode,
  receiver configuration, calibration, or firmware during this review.
- [x] Validate the 390px mobile layout and complete the final mobile review on
  iPhone/iPad.

**Deployed live visual review (2026-12-29):** Firefox headless Marionette
reviewed the served application at `192.0.2.10:8731`. `/api/health`
remained `ok`; the read-only state API continued to report global RSSI mode and
two receivers. No sensing, receiver, calibration, firmware, or topology setting
was changed. In a settled live five-minute window, the UI reported **4,575
radio-link buckets** and **0 global Hybrid score buckets**. The RSSI Absolute
view showed physical dBm separately from normalized 0–1 scores; Deviation
showed signed dB; CSI showed the normalized score and hid the RSSI-only mode
controls. The graph Hybrid filter showed separate ESP32 receiver CSI, physical RSSI,
and normalized RSSI plots without changing the live sensing mode.

The current Hybrid-filter range correctly had no global Hybrid samples. A
retained range on **2026-12-26, 9:53:27–9:58:27 PM local time** rendered **23
stored global Hybrid score buckets** in a separate chart labeled as fusion
output not assigned to a receiver or emitter. Receiver plots in that same
historical range correctly showed no measurements rather than fabricated
values. The event-marker checkbox was reviewed both on and off in a range with
activity markers. Previous/next-day navigation, Return to Live, and a 60-minute
zoom updated the shared graph range.

Screenshots were reviewed and retained outside the repository; they are not
included in this publication.

The responsive checks found no page-level horizontal overflow at **1440px**,
**768px**, or the browser's effective **500px** mobile viewport. Firefox
WebDriver clamps a requested 390px viewport to 500px, so that automated capture
is explicitly recorded at 500px; the user separately confirmed the actual
**390px** layout and all Settings sub-tabs manually. On iPhone and iPad, closing
the existing tab and opening a new one restored working Signals graphs; no
service restart was needed.

**Official final manual validation and acceptance (2026-12-29):** The user
confirmed that all remaining checks passed: 390px mobile layout; individual
series selection and tooltips; visualization preference persistence; disabled
receiver, emitter, and measurement-technology visibility; disabled/inactive
historical-path visibility; and clean browser-console checks. The user
officially accepted Phase 2, including Phases 2B and 2C. Phase 2 is closed.

**Non-blocking follow-ups (not part of Phase 2 acceptance):**

- Add HTTPS support before production deployment.
- Add the missing `favicon.ico`.

Phases 3.1–3.4 remain confirmed roadmap-only entries. No Phase 3 implementation
was started or authorized by this Phase 2 closure.

## Phase 2B — Receiver identity and calibration reliability

**Status:** Complete and accepted. Receiver identity routing, persisted RuView
calibration, schema compatibility/restoration, and the two controlled restart
validations are complete. RavenScope was left running after validation.

Receiver identity routing, calibration persistence, radio-context restoration,
and migration/restart validation are documented below.

See [`docs/radio-context-calibration.md`](radio-context-calibration.md) for
schema 1/2 compatibility, migration/restore checks, lifecycle diagnostics,
controlled-restart evidence, test results, and protected local evidence paths.

**Separate technical follow-up (not reopening Phase 2B):** a read-only API
state sample at `2026-12-28T18:45:18Z` showed the ESP32 RSSI calibration path
as `stored: true`, `loaded: true`, and `calibrated: true`, but with
`persistence_status: waiting_for_context` and
`persistence_reason: receiver_metadata_not_fresh`. In that same state, ESP32 receiver
metadata was fresh/bound and its live RSSI measurement was fresh/calibrated.
Track the discrepancy for a separate diagnostic investigation; do not change
calibration behavior or reopen Phase 2B as part of this assessment.

## Phase 2C.1 — Independent calibration storage

**Status:** Complete and accepted. The controlled settings migration check
found the live file already at identity schema 2; compatible live restore
validation passed as part of integrated Phase 2C.5 checks. Phase 2, including
Phase 2B, is now officially complete and accepted; the historical-score work is
also included in that closure.

**Scope:** Calibration persistence and deterministic restore identity across
stable receiver, source BSSID, measurement technology, radio-context schema and
context ID, CSI algorithm/version, and the existing CSI frame-layout/RuView
configuration compatibility evidence. Multiple contexts and incompatible
algorithm/layout variants can remain stored without replacing each other.
Duplicate composite identities are reported as ambiguous and are not selected.
Incompatible records remain stored but are not applied.

**Safety boundary:** Existing calibration statistics and metadata are retained;
legacy storage schema marking is atomic and idempotent. Phase 2C.1 does not
change algorithm-switch lifecycle, calibration guards, receiver technology
configuration or UI, historical scores, or Phase 3. The controlled migration
was a byte-identical no-op because storage was already schema 2. Subsequent
combined live validation added only the distinct RavenScope calibration record
and temporarily changed/restored the selected algorithm for the test receiver;
receiver/firmware configuration and sensing/calibration math were unchanged.

**Validation:** Automated migration, coexistence, ambiguity, atomicity,
idempotency, frame-layout selection, export preservation, and restore
compatibility pass. `python -m pytest -q` — 249 passed, 52 subtests;
`node --test tests/*.js` — 39 passed; `git diff --check` passed. Implementation
acceptance is recorded. Live migration check returned
`migrated: false`, `records: 12` because the file was already schema 2; all
rows and other settings remained byte-for-byte unchanged. Combined live
validation later confirmed ESP32 receiver's bound identity/radio context and restored
the original RuView record without changing its canonical contents.

## Phase 2C.2 — Algorithm switching and calibration deadlock correction

**Status:** Complete and accepted. Implementation and automated regression
validation passed.
Controlled live validation completed after ESP32 receiver naturally recovered from an
initial metadata/CSI outage. The configured amplitude learning, both algorithm
restores, the final restart, and repeated post-restart switch checks passed. No
calibration reset or push was performed.

**Restoration lifecycle:** The restoration guard is scoped to a compatible,
unresolved saved record for the currently selected algorithm. Metadata and
frame-layout uncertainty remain pending and block only the affected receiver
node. A confirmed algorithm, radio-context, version, RuView-configuration, or
frame-layout mismatch is retained as an incompatible record and no longer
freezes learning for the selected algorithm. Invalid or ambiguous receiver
identity remains fail-closed. Incomplete learning cannot replace a validated
record.

**Algorithm switching:** A CSI algorithm change clears that receiver's stale
backend node and pending restore state, reevaluates its saved records, and
restores the selected algorithm's compatible record when present. Otherwise
the selected algorithm starts its existing learning lifecycle. Stored
calibrations for other algorithms, radio contexts, frame layouts, and receivers
are preserved. The independent receiver RSSI processor and calibration state
are not reset.

**Diagnostics:** CSI health exposes restoration state, retained incompatible
records, whether new calibration is permitted, actual progress status, sample
counts, required sample counts, remaining observation duration, and explicit
blocker reasons. RavenScope amplitude-change progress is sourced from the
active processor. Lifecycle events include apply-time restore statistics and
amplitude calibration sample/baseline details.

**Controlled live validation:** The first start found a healthy application API
but an unreachable receiver metadata/CSI endpoint, so the sequence paused
without switching or restarting again. ESP32 receiver later resumed naturally; with
fresh bound metadata and live frames, the existing 30-second RavenScope
amplitude calibration completed from 874 actual samples (5 required). The
original 1200-frame RuView calibration restored with its exact mean and sigma,
and the saved RavenScope record restored on return. One graceful final restart
restored RavenScope again; both algorithm checks then passed once more.

The final settings contain 11 RSSI rows and separate RuView/RavenScope CSI
rows (13 unique identities total); the original RuView row remains canonically
identical. RSSI hashes stayed unchanged across both switch rounds and RSSI
health remained fresh/calibrated. A brief metadata freshness gap after the
restart returned the saved RavenScope record to pending, then re-accepted it
when fresh metadata returned; no CSI calibration-start/completion or further
restart occurred. RavenScope remains selected and the API, ESP32 receiver metadata,
and CSI are healthy. Protected evidence, final hashes, and the full timeline
are recorded in `docs/radio-context-calibration.md`.

**Automated validation:** `python -m pytest -q` — 256 passed, 52 subtests;
`node --test tests/*.js` — 39 passed; `git diff --check` passed. Regression
coverage includes incompatible-algorithm unblocking, amplitude sample/duration
progress and completion, record coexistence, repeated switch/restore, RSSI
continuity, metadata/frame-layout waits, context and identity rejection, and
protection of validated records.

## Phase 2C.3 — Independent receiver RSSI/CSI configuration

**Status:** Complete and accepted. The Phase 2C.5 procedure records the
user-authorized ESP32 receiver RSSI route; that route and the independent ESP32 receiver
settings are live. Integrated deployment validation passed.

**Configuration model:** Each receiver has independent `rssi_enabled` and
`csi_enabled` flags in sensing settings. Receiver enablement, per-measurement
configuration, topology route enablement, and global detection mode remain
separate inputs. Detection eligibility is their intersection; changing the
global RSSI/CSI/Hybrid/Fallback mode never rewrites receiver flags. ESP32 RSSI
and CSI topology links are independent routes. Initial/default migration
selects at most one supported technology per ESP32 (using a compatible legacy
preference or a topology default); later route changes do not rewrite explicit
measurement flags. New/migrated settings do not enable both technologies on
every ESP32.

**Legacy migration:** Migration is atomic and idempotent. A single supported
legacy choice is retained. A Linux receiver with only RSSI support migrates to
RSSI even if the global mode was CSI. An ESP32 legacy receiver mode opposite a
global single-technology mode is unresolved and reported as
`conflicting_global_and_receiver_mode`; neither flag is enabled until an
explicit per-receiver write. Existing calibration rows and history are not
rewritten by the measurement-setting migration. A partial first write also
does not suppress migration/reporting for other legacy receivers.

**Collection and calibration:** ADR-018 transport validation and receiver RSSI
observation are independent of CSI motion processing. With CSI disabled, valid
frame RSSI remains available to the RSSI path without allocating or advancing a
CSI processor. Enabled RSSI and CSI paths keep independent baselines, history
rows, and calibration identities. Disabling a measurement retains its stored
calibration; it only prevents that path from processing/contributing. Global
CSI can therefore retain both enabled measurements while only CSI participates
in detection.

**API/status:** `POST /api/receiver-measurements` accepts
`receiver_id`, `rssi_enabled`, and `csi_enabled`. Receiver snapshots report each
technology's support, configured state, route availability, runtime
availability, freshness, calibration state/progress, detection eligibility,
contribution, and blocker/non-contribution reason. The former
`/api/receiver-mode` route remains a compatibility control that chooses exactly
one technology.

**Approved Phase 2C.5 ESP32 receiver target:** receiver enabled, RSSI enabled, CSI
enabled, RuView reference selected, and global mode CSI. Both ESP32 receiver
measurements may be eligible in Hybrid; only CSI contributes in global CSI
mode. The user explicitly authorized the missing ESP32 receiver RSSI route and then
changed the final CSI algorithm preference to RuView reference.

**Validation:** New regression coverage checks ambiguity-safe migration and
preservation of 13 calibration records, partial migration, independent
per-receiver toggles, global-mode intersection, API validation, RSSI-only
ADR-018 reception without CSI processing, and retained calibration/history.
`python -m pytest -q` — 260 passed, 52 subtests; `node --test tests/*.js` —
50 passed; `python -m compileall -q ravenscope tests` and `git diff --check`
passed. Integrated live validation and final manual acceptance are recorded
under Phase 2C.5.

## Phase 2C.4 — Independent receiver UI and telemetry

**Status:** Complete and accepted. Follow-up regressions cover capability-state
reconciliation, pending algorithm feedback, and stable CSI-panel DOM position
across streamed snapshots. Automated and headless-Firefox desktop/tablet/mobile
checks passed. No firmware or ADR-018 behavior changed, and integrated live
validation passed with both ESP32 receiver routes.

### Implementation checklist

- [x] Drive receiver RSSI/CSI toggles from each receiver's persisted API
  `measurements` object; submit both flags through
  `/api/receiver-measurements` while preserving the other flag.
- [x] Show controls only for technologies the receiver API marks supported.
  Keep these controls independent of global detection mode and receiver
  enablement; disabling a receiver does not rewrite measurement preferences.
- [x] Show RSSI and CSI route/runtime availability, freshness, calibration
  readiness/progress, eligibility, actual contribution, and blocker reasons
  separately using snapshot values.
- [x] Present current RSSI in physical dBm with the API's baseline and signed
  deviation fields; show the CSI algorithm, active processor/status, and
  algorithm-compatible calibration restore diagnostics when provided by the API.
- [x] Explain ambiguous legacy mode migration and require explicit per-receiver
  settings to resolve it.
- [x] Associate ESP32 frame-RSSI rows by stable receiver ID and current
  radio-link context; prefer the current monitored-source BSSID and accept a
  receiver-level row when attribution is withheld. Do not change ADR-018 parsing
  or RSSI processing.
- [x] Add desktop/tablet/mobile responsive CSS coverage and frontend regression
  cases for controls, failures, telemetry, calibration/migration, and RSSI
  attribution.
- [x] Distinguish explicitly unsupported measurements from unavailable
  capabilities and an identifiable older/incompatible backend; do not create
  controls unless the API explicitly marks the technology supported. Reconcile
  measurement panels when a compatible live snapshot arrives.
- [x] Preserve the requested CSI algorithm selection while its control request
  is pending; report that the compatible calibration is being restored, and
  reconcile the selection to the API result on success or failure.
- [x] Keep existing measurement panels in place during live telemetry
  reconciliation; only move a panel when its supported-measurement order
  changes, so streaming updates do not dismiss the native CSI selector.
- [x] Visually inspect an offline representative receiver-card fixture in
  headless Firefox at desktop (1440×1200), tablet (820×1050), and mobile
  (390×900) viewports; the measurement panels wrap without receiver-card
  horizontal overflow. This did not connect to the live API.
- [x] User accepted the implementation.

**Automated validation:** `python -m pytest -q` — 260 passed, 52 subtests;
`node --test tests/*.js` — 50 passed; `python -m compileall -q ravenscope
tests` and `git diff --check` passed. Frontend regressions cover supported
controls, persisted two-flag writes, API failure cleanup, global-mode
independence, per-technology status/progress, ambiguous legacy migration,
algorithm-compatible CSI calibration status, source-attributed and
receiver-level RSSI lookup, responsive CSS, and capability-unavailable,
backend/API-incompatible, partial, and explicitly unsupported receiver states.
They also verify that live telemetry leaves the focused CSI selector's panel
mounted and in place.

### Phase 2C.5 live validation boundary

`docs/phase-2c5-deployment-procedure.md` records the accepted preflight
and route amendment. The previous point-in-time baseline was retained locally;
its checksum manifest and the prior Phase 2B/2C manifests verified. The
preflight found 13 unique calibration identities, including the ESP32 receiver
RavenScope and RuView CSI records. Calibration statistics continued to adapt
while the existing process was running, without an identity change or reset.

The fresh protected baseline was retained locally; all 14 captured-file
checksums verified. Its normalized complete calibration
identity set matches the prior 13-record inventory and the API export. The
authorized RSSI route is active, and ESP32 receiver's independent flags and both
runtime paths are live. The global-mode and per-measurement matrices passed.
The dropdown issue was caused by streamed telemetry re-appending and moving the
already-mounted CSI panel; reconciliation now moves panels only when their
order changes. The focused regression and full automated suite pass. A
headless Firefox session against the live dashboard held selector focus across
streamed updates with zero panel mutations and used the actual control to
select RuView. After the controlled restart, service process was healthy with
RuView/global CSI, both ESP32 receiver flags enabled, fresh RSSI and ready/eligible
contributing CSI. Restore event 51712 matched the pre-restart RuView sample
count, mean, and sigma; no new calibration cycle occurred. The 13 full
calibration identities still match baseline, both RSSI and CSI history
continued after restart, and duplicate history groups remained zero.

Live desktop/tablet/mobile screenshots were retained locally and are not
included. The authorized topology remains local/ignored by Git.
The user has since confirmed all 11 final manual acceptance checks for the
graph-marker and automatic-settings-persistence corrections. Phase 2C is fully
accepted; the remaining Phase 2 score work below is separate.

### Phase 2C ordinary-settings and graph-marker follow-up

**Status:** Complete and accepted. The user confirmed all 11 final manual
acceptance checks.

- The signal-history API now projects only meaningful motion/state, alarm,
  arm/disarm, and calibration lifecycle events for graph overlays. Event IDs
  and receiver/technology attribution are retained, receiver-specific lifecycle
  markers are scoped to their receiver chart, and exact repeated event IDs are
  deduplicated. Routine `calibration_persisted`, mode-change, and diagnostic
  records remain intact in durable history but no longer flood the graph.
- **Confirmed marker root cause:** the previous graph drew every event returned
  by signal history, and unknown event kinds used a turquoise fallback marker.
  Read-only inspection found the newest 40 events were all distinct
  `calibration_persisted` records over roughly 17 seconds (about 2.3 per
  second) as adaptive CSI processor state was persisted. Each record became a
  vertical line; they were not duplicate inserts. Global
  `sensing_mode_changed` records were also drawn as purple mode markers, while
  other diagnostic kinds could hit the fallback color. These event types are
  now excluded from the graph projection without deleting or rewriting history.
- Signals has a persistent **Show event markers** toggle. It changes only graph
  presentation, not detection behavior or stored history.
- Sensing mode, the complete RSSI/CSI threshold set, and alarm confirmation
  settings autosave. Threshold groups are validated and sent atomically;
  requests serialize and coalesce to the newest edit while controls remain
  editable. Status feedback distinguishes saving, saved, failed, and invalid
  values. Unchanged settings do not cause redundant persistence or reset
  decision evidence.
- Live snapshots do not overwrite drafts or the focused control, preserving
  active edits, cursor position, and an open mode dropdown.
- Automated results: `python -m pytest -q` — 262 passed, 52 subtests;
  `node --test tests/*.js` — 60 passed; `python -m compileall -q ravenscope
  tests` and `git diff --check` passed.

### Phase 2C graph-marker/autosave deployment result

The accepted implementation was deployed and validated locally. The RavenScope
process was gracefully restarted once, served the expected dashboard, and
reported healthy. Protected preflight and postflight captures were retained
locally; their manifests verified, and the evidence is not included here.

The restart preserved global CSI, the live `ravenscope` CSI algorithm, ESP32 receiver's
enabled receiver and both configured measurement routes, and the configuration
of every receiver. Both ESP32 receiver paths remained fresh/ready; CSI was eligible and
contributing while RSSI was correctly excluded from detection by global CSI.
All 13 calibration identities still match the protected preflight and live
export. Three compatible ESP32 receiver CSI restore-accepted records reported zero new
calibration samples and matching saved processor statistics; no
`calibration_started` or `calibration_completed` event was recorded. The
aggregate calibration status briefly reported incomplete while fresh receiver
metadata/layout arrived, then returned to healthy/calibrated.

The live signal-history projection returned no routine/mode/diagnostic marker
kinds in its recent window while the durable history API and database retained
`calibration_persisted` records. History table counts did not decrease. A
reversible live alarm-settings API write (confirmation peaks 3 to 4, then back
to the protected value 3) was observed in both API state and the settings file;
the original alarm settings were restored exactly. Global mode remained CSI,
and topology plus other persisted settings were unchanged.

**Manual acceptance result:** The user confirmed all 11 manual checks for
meaningful versus routine markers, receiver attribution, marker-toggle
persistence, and mode/threshold/alarm autosave and feedback, including
responsive layouts and editing/focus behavior. Phase 2C is closed. No additional
calibration or disruptive sensing test was needed, and nothing was pushed.

## Phase 2b: Independent measurement persistence

### Phase 2b.1: Decouple persistence from detection selection

**Status:** Accepted. Implementation, automated checks, live
persistence/detection-mode validation, and user visual validation pass.

**Root cause:** `_authorized_measurement_routes()` granted ESP32 receiver-level
RSSI history only when `_receiver_rssi_enabled()` was true. That helper reflects
the effective detection technology, so fresh ADR-018 RSSI observations were
processed in memory but rejected by the store's authorization filter while
CSI-only detection was selected. Linux RSSI used a separate path and was
already persisted during CSI-only operation.

**Implementation:** `ravenscope/engine.py` now authorizes the independent RSSI
route for every active, enabled ESP32 CSI receiver. Receiver availability and
the existing authorized source identity still determine the route. Detection
participation remains mode-gated by the existing `_receiver_rssi_enabled()` and
`_receiver_csi_enabled()` logic; no fusion, threshold, calibration, alarm, or
fallback behavior changed. Existing fresh/calibrated/validity checks,
measurement timestamps, one-second RSSI history throttle, SQLite
`(ts, link_id)` deduplication, retention, and history aggregation remain intact.
No values are reconstructed from later baselines.

**Files changed for Phase 2b.1:** `ravenscope/engine.py`,
`tests/test_ravenscope.py`, and this roadmap. No server, store schema, API,
frontend, firmware, or runtime configuration changes were made.

**Automated coverage:** regressions cover ESP32 history in RSSI-only, CSI-only,
and Hybrid modes; Linux RSSI with CSI selected; mixed Linux/ESP32 and multiple
ESP32 receivers; disabled, disconnected, missing, invalid, cached, and
duplicate observations; source identities and timestamps; persisted RSSI
baseline, signed deviation, and score; and matching detection output with and
without persistence. Existing Signals graph regressions cover the RSSI, CSI,
and Hybrid filters.

**Results:** `python -m pytest -q` — 211 passed, 46 subtests;
`node --test tests/*.js` — 36 passed; `git diff --check` passed.

**Performance measurement:** A synthetic 1,000-observation ADR-018 benchmark
compared the old CSI-only authorization behavior with independent RSSI+CSI
persistence. The additional 1,000 RSSI rows increased the SQLite file by
323,584 bytes (about 324 bytes/row) and median elapsed processing by 50.2 ms
(about 0.050 ms/row; 0.1117 s to 0.1619 s total in this microbenchmark). This
is a local synthetic benchmark, not a live-load measurement. At one RSSI row
per second, the observed database growth extrapolates to about 28 MB/day per
enabled ESP32 receiver; actual growth follows the existing sample throttle and
retention policy. No sampling or retention changes were made.

**Pre-change read-only live baseline:** Before the approved restart, the
deployment was still using the code loaded before this change and its
configured and active mode was RSSI. In a stable five-minute window, SQLite
contained 5,940 measurements: ESP32 receiver (`esp32_receiver`) 638 CSI and 250 RSSI; Linux
(`linux_wifi_receiver`) 5,052 RSSI. The history API returned the same grouped counts
across three pages (2,000 + 2,000 + 1,940 points). This confirms the existing
RSSI-mode history/API path and page counts, but does not validate the new route
under CSI-only mode. The prior CSI-only interval had no independent ESP32 receiver
RSSI rows.

**Post-change live validation (2026-12-28):** After approval, Raven-Scope was
restarted with its recorded launch command. The alarm stayed disarmed; both
receivers and their configured links remained enabled; Linux Wi-Fi receiver RSSI was
connected; and ESP32 receiver reported fresh metadata and Wi-Fi connectivity. Each
five-minute window was fully paginated through the history API. The API
measurement totals matched read-only SQLite raw-row counts exactly:

| Selected mode | UTC collection window | ESP32 receiver CSI | ESP32 receiver RSSI | Linux Wi-Fi receiver RSSI | API rows/pages |
| --- | --- | ---: | ---: | ---: | --- |
| CSI-only | 06:18:29.518–06:23:29.522 | 640 | 249 | 5,383 | 6,272; 2,000 + 2,000 + 2,000 + 272 |
| RSSI-only | 06:23:34.384–06:28:34.388 | 744 | 248 | 5,604 | 6,596; 2,000 + 2,000 + 2,000 + 596 |
| Hybrid selected | 06:28:39.410–06:33:39.414 | 746 | 248 | 5,222 | 6,216; 2,000 + 2,000 + 2,000 + 216 |

Both ESP32 receiver technologies remained independently present in history in all
three windows. In CSI-only, all 249 ESP32 receiver RSSI rows had RSSI, baseline, and
signed-deviation fields; 248 had a normalized motion score. The remaining row
was explicitly stored as a raw RSSI observation without a fabricated score.
The corresponding 248 RSSI rows in RSSI-only and Hybrid-selected windows had
the historical RSSI fields and scores. There were zero duplicate SQLite
`(ts, link_id)` groups in each window.

Detection participation stayed mode-gated once each transition settled: CSI
was active in CSI-only, and RSSI was active in RSSI-only. The immediate
RSSI-transition state response briefly carried stale technology-diagnostic
flags even though its active technology was already RSSI; the next (about
10-second) poll reported RSSI active and CSI inactive, and that state held
through the end of the window. During CSI-only, a 42.693-second ESP32 receiver CSI
history gap coincided with the recorded calibration interval
(06:21:22.567–06:22:04.717 UTC; calibration status said motion evidence was
suppressed). All other receiver/technology aggregate streams had no gaps over
three seconds. Longer per-link gaps on the Linux Wi-Fi receiver were isolated to
individual BSSIDs; its aggregate RSSI stream remained continuous.

Hybrid was selected for its interval but reported `unconfigured`, with neither
technology active in decisions. The saved ESP32 receiver mode is RSSI, so CSI
is not enabled as a detection input for Hybrid. Receiver configuration was
preserved; this interval validates persistence while Hybrid is selected, not
two-technology fusion. The served Signals page returned HTTP 200 and contained
the RSSI, CSI, and Hybrid filters. The original global RSSI mode was restored
and verified ready with the alarm disarmed. Detailed machine-readable results
were retained locally and are not included.

- [x] Implement independent persistence authorization without changing
  detection selection.
- [x] Pass automated persistence, mixed-receiver, deduplication, and detection
  parity regressions.
- [x] Measure synthetic persistence overhead and SQLite growth.
- [x] Confirm current live persistence/API counts read-only in RSSI mode.
- [x] Verify live CSI-only, RSSI-only, and Hybrid-selected persistence after an
  approved restart, including per-receiver/per-technology counts and the
  Signals RSSI/CSI/Hybrid filters.
- [x] User visually validates the RSSI, CSI, and Hybrid Signals graphs and
  confirms Phase 2b.1 acceptance.

### Phase 2b.2: Dynamic ESP32 identity, capabilities, and receiver policies

**Status:** The identity/routing work in 2b.2a is complete and is recorded in
the accepted Phase 2B above. Capabilities/policies (2b.2b) and fusion/fallback/
confirmation (2b.2c) remain separate deferred work. The following preflight
details are retained as historical evidence; their then-pending statements
were superseded by the controlled restart validations in
`docs/radio-context-calibration.md`.

#### Phase 2b.2a: Dynamic receiver identity and routing

**Status:** Complete and accepted as part of Phase 2B. This subphase ends at
stable receiver identity, dynamic runtime-ID routing, and conflict/mismatch
diagnostics. It does not add capability policy, new sensing modes, fusion,
fallback, confirmation changes, or live hardware configuration.

- Keep configured `receiver_id` as the RavenScope application/history key.
  Discover runtime ADR-018 `node_id` through `/ota/status`; the legacy
  topology `node_id` is optional and is not used as a dynamic runtime pin.
  `expected_node_id`, when deliberately configured, is an optional strict
  expectation.
- Persist accepted runtime bindings in private sensing settings, including a
  fingerprint of the configured management/source endpoints. A first unique,
  fresh ID may bind automatically. A changed runtime ID or endpoint requires
  explicit continuity reconciliation through the dashboard control endpoint
  (password-protected when dashboard authentication is configured); the UI
  confirmation states that firmware exposes no immutable hardware UUID.
- Retain a previously accepted route during a metadata outage as a **stale**
  binding, not a newly confirmed identity. New, invalid, or unavailable
  metadata without a previous binding does not authorize CSI packets.
- Quarantine duplicate runtime IDs, overlapping source-to-receiver allowlists,
  and an authorized UDP source whose packet ID disagrees with its validated
  binding. Packet-mismatch quarantine is persisted and remains until explicit
  reconciliation. Runtime IDs never bypass the independent UDP source
  allowlist.
- Keep CSI backend DSP state transiently keyed by runtime node ID, but route it
  to stable RavenScope receiver IDs only through the validated one-to-one
  binding. Persisted history, calibration, receiver metadata, and radio-link
  attribution remain receiver-ID/source-context based; runtime ID stays
  observation metadata and is not included in radio-link identity.
- Dynamic identity status, stale binding, conflict, mismatch, and reconciliation
  requirements are exposed in the receiver API/dashboard. The reconciliation
  action requires an explicit continuity confirmation and does not edit the
  topology or receiver firmware.
- Migration: remove legacy `node_id` from topology when convenient. Existing
  values remain readable but are not required for dynamic discovery. Set
  `expected_node_id` only when an operator intentionally wants a strict pin.
  Receivers without a directly inferable `/32` management address still need an
  explicit `management_address`; source allowlists are never broadened by
  discovery.

Automated coverage includes arbitrary IDs, optional topology IDs, unique and
duplicate binding, disabled-route collisions, stale metadata/recovery, changed
IDs/endpoints, explicit reconciliation, UDP source authorization, packet-ID
mismatch quarantine/persistence, stable receiver/history attribution, and
unchanged radio-source context across a reconciled runtime-ID change. The full
working-tree regression run passed `python -m pytest -q` — 226 passed, 49
subtests — and `node --test tests/*.js` — 36 passed; `git diff --check` was
clean at that implementation checkpoint. The subsequent accepted live
identity/restoration and controlled restart evidence is documented in
`docs/radio-context-calibration.md`. No live receiver was modified for the
implementation.

#### Live-validation preflight (2026-12-28)

**Status:** Archived pre-restart snapshot. At the time of this preflight,
restart was deferred because the active CSI calibration was not yet persisted.
The later calibration-persistence work and two approved controlled restarts
superseded this hold; see the Phase 2B completion record.

- `/api/health` returned `{"status":"ok","healthy":true}` and
  `/api/monitoring` returned `armed: false`, `monitor_state: "DISARMED"`.
  No restart had yet been attempted at this preflight point.
- At `2026-12-28T13:53:18Z`, the deployed API showed two enabled receiver
  identities: `linux_wifi_receiver` (Linux Wi-Fi, example-net) and `esp32_receiver`
  (ESP32 CSI, test room). Configured and active detection mode was RSSI,
  status `ready`; links `linux_wifi_receiver-rssi` and
  `esp32-receiver-csi` were enabled.
  - The ESP32 metadata reported synthetic `runtime_node_id: 42`, fresh metadata,
  `wifi_connected: true`, channel 6, and effective source filter
  `02:00:00:00:01:04`. The radio context was
  `<synthetic-radio-context-1>`. The deployed API is from the pre-2b.2a version: it
  exposed no dynamic identity status/binding fields, so this snapshot does
  not prove that packet routing was metadata-bound rather than using the
  existing configured node ID.
- Existing radio-link identities were:
  `esp32_receiver|02:00:00:00:01:04|csi|<synthetic-radio-context-1>`,
  `esp32_receiver|02:00:00:00:01:04|rssi|<synthetic-radio-context-1>`, and nine
  independent Linux Wi-Fi receiver RSSI links:
  `linux_wifi_receiver|02:00:00:00:01:01|rssi`,
  `linux_wifi_receiver|02:00:00:00:01:02|rssi`,
  `linux_wifi_receiver|02:00:00:00:01:03|rssi`,
  `linux_wifi_receiver|02:00:00:00:01:04|rssi`,
  `linux_wifi_receiver|02:00:00:00:01:05|rssi`,
  `linux_wifi_receiver|02:00:00:00:01:06|rssi`,
  `linux_wifi_receiver|02:00:00:00:01:07|rssi`,
  `linux_wifi_receiver|02:00:00:00:01:08|rssi`, and
  `linux_wifi_receiver|02:00:00:00:01:09|rssi`.
- Ten persisted calibration paths were reported calibrated, loaded, and
  stored: one ESP32 RSSI path and nine Linux Wi-Fi receiver RSSI paths. The current
  ESP32 CSI observation also reported its RuView baseline calibrated with
  1,200 calibration frames. At the later snapshot its frame-RSSI baseline was
  `-73.6153 dBm`; CSI RuView calibration mean/sigma were `6.5149`/`5.3371`
  with presence threshold `22.5261`. No calibration was reset.
- A fully paginated read-only five-minute history window
  (`13:51:30.630–13:56:30.630Z`, three API pages) contained 730 ESP32 CSI
  rows, 244 ESP32 RSSI rows, and 4,904 Linux Wi-Fi receiver RSSI rows. These are
  pre-change counts, not the requested post-restart collection. The detailed
  read-only baseline capture was retained locally and is not included.
- At this preflight point, persisted dynamic identity bindings were not exposed
  by the deployed API. The private settings file then had no
  `receiver_bindings`; it recorded
  RSSI mode, `esp32_receiver: rssi`, and 11 calibration records (two ESP32
  RSSI records and nine Linux Wi-Fi receiver RSSI records).

**Local deployment discovery:** A local Fedora host ran one RavenScope process,
listening only on the documentation-only address `192.0.2.10:8731` and UDP
port 5005; the private bind explains why a loopback probe failed. There was no
dedicated RavenScope service unit or container, and namespace isolation did
not block process inspection. Host, cgroup, configuration-path, and exact
launch-command details are omitted.

The existing SQLite history and topology remained local and were not included
in the repository. Neither file was changed. The existing direct-process restart procedure is a
graceful SIGINT to the RavenScope PID, followed by the exact command above from
that directory with output redirected. No service or deployment needs to be
created. This procedure was not run.

**Calibration constraint:** The ESP32's configured algorithm is
`ruview_reference`. Its active CSI baseline (1,200 frames, mean `6.5149`,
sigma `5.3371`, presence threshold `22.5261`) is transient process state, not
one of the persisted baseline records. `CsiUdpBackend.export_calibrations()`
exports only the `ravenscope` algorithm, and `restore_measurement()` does not
restore `ruview_reference`. Restarting would discard this baseline and require
it to be learned again. No supported in-scope snapshot/restore path was found,
so restart was deferred rather than violate calibration continuity.

The requested post-restart identity consistency, five-minute measurement
collection, calibration continuity, second restart, and live detection parity
were subsequently validated; the results are documented in
`docs/radio-context-calibration.md`.

#### Separate investigation item: intermittent CSI stream interruptions

Read-only history showed CSI frame gaps of approximately 45 seconds, followed by
new calibration cycles in the pre-persistence process. The available evidence
does not identify whether frames stopped at the ESP32 or were lost in the
network. Track the interruption origin as a separate investigation; do not
expand Phase 2b.2a or calibration-persistence implementation scope to diagnose
it. No receiver or network disruption should be induced for this investigation.

Automated tests cover arbitrary valid byte IDs, duplicate runtime IDs,
metadata/packet mismatches, stale metadata, changed IDs/endpoints, and explicit
reconciliation without inducing conflicts on the live deployment. A production
source search found no ESP32 receiver-specific logic. The Overview rendering
correction was implemented and validated separately. Phase 2B's development
history remains local and was not published as part of its completion.

#### Read-only architecture audit

- `topology.py` currently requires a configured `node_id` for each
  `esp32_csi` receiver and rejects duplicate configured IDs. The CLI builds
  CSI backend configuration by that ID. `receiver_metadata.py` polls
  `/ota/status` but requires its reported ID to equal the configured ID.
- ADR-018 parsing validates a packet before routing it, but
  `CsiUdpBackend` keeps live node, sequence, and CSI calibration state keyed by
  packet `node_id`. `SensingEngine` also routes and aggregates much of the
  receiver health, RSSI processing, calibration, and diagnostics through
  `_csi_receiver_by_node`. The packet ID is therefore doing double duty as
  runtime routing and receiver identity.
- The current metadata view already distinguishes a configured logical
  receiver ID from runtime metadata and detects some source-filter mismatches.
  Topology, measurement, calibration, and fingerprint records already carry a
  stable configured `receiver_id`; radio source/context is separately
  represented. These are useful foundations.
- The metadata poller currently reads node ID, association/source-filter,
  channel, and Wi-Fi status fields; it does not read a capability declaration.
  Capability must not be inferred from a node ID. Any capability declaration
  must come from a documented status field, or be observed from validated
  protocol data. The ADR-018 decoder currently reads an unsigned 8-bit node
  field; the exact protocol-valid/reserved ID domain must be confirmed against
  ADR-018 before changing validation, rather than narrowed to existing
  deployment or test IDs.
- Persisted receiver sensing modes are currently only `rssi` and `csi`, with
  CSI as the default. The global RSSI/CSI selector overrides those saved
  choices; the receiver selector only accepts two values and is hidden unless
  global Hybrid or fallback is selected. Its API is already receiver-ID scoped.
- The acquisition loop reads CSI frames and derives both frame-RSSI and CSI
  paths independently. Phase 2b.1 now authorizes independent history
  persistence for both technologies without changing detection participation.
  This is reusable: policy should govern decision eligibility, not whether
  measurement collection, processing, calibration, or persistence runs.
- Existing calibration persistence is receiver-ID scoped, but CSI backend
  runtime calibration is node-ID keyed. Signal history stores stable receiver
  IDs and independent technology rows; the dynamic packet ID is also stored as
  measurement metadata. Preserve these independent technology baselines,
  histories, source attribution, and radio-link contexts.
- Existing Hybrid computes a global max/mean/weighted combination of RSSI and
  CSI scores. Both values can originate from the same ADR-018 frame and sample
  time; motion confirmation currently observes them as separate technology
  paths. A Both policy must not silently turn the same observation into two
  independent confirmation votes. Fusion and evidence independence need an
  explicit design and regression Example room C before implementation.
- Current diagnostics expose aggregate technology health and receiver
  metadata, but not a complete per-receiver view of capability evidence,
  policy eligibility, identity conflicts, or metadata/packet mismatches.

#### Recommended architecture

1. **Separate identity from routing and presentation.** Treat configured
   `receiver_id` as the stable RavenScope identity and persistence key.
   Treat the `node_id` reported by `/ota/status` as a runtime ADR-018 routing
   identifier, the management address and UDP source address as endpoint/
   transport data, and name/location/policy as mutable receiver attributes.
   None of those mutable fields should become the stable identity or imply a
   capability.
2. **Discover and validate runtime IDs.** Make `/ota/status` the source for
   each configured receiver's runtime node ID. Bind a fresh, protocol-valid,
   uniquely reported ID to its stable receiver ID, then require incoming
   ADR-018 packet IDs to agree with that binding. Keep the configured UDP
   source-network allowlist as an independent authorization boundary; a node
   ID alone must not authorize a datagram. Do not resolve conflicts by receiver
   registration order.
3. **Fail closed on ambiguous identity.** If two configured receivers report
   the same runtime ID, or a packet's ID disagrees with the fresh metadata for
   its authorized source, mark the affected binding conflicted/mismatched and
   do not attribute that packet to either receiver. Unknown, invalid, stale,
   and rejected cases should have distinct diagnostics. A metadata outage may
   retain a previously verified binding as explicitly stale, but must not
   silently adopt a new ID. The legacy topology `node_id` should not remain a
   required identity; migration behavior and any optional strict expectation
   need approval.
4. **Keep endpoint changes separate from receiver identity.** Updating a
   receiver's management/IP configuration while retaining its configured
   `receiver_id` must not create a new receiver or history identity. Continue
   to require the new UDP source to satisfy the configured allowlist; do not
   widen it automatically. The current status contract exposes a node ID but
   no independent immutable hardware UUID, so an unexpected node-ID change
   cannot by itself prove that the same physical device is present. Surface
   that uncertainty instead of silently moving calibration or history between
   devices. Automatic address discovery is not assumed by this proposal.
5. **Represent capability separately from health and policy.** Report
   capability evidence, current connection/freshness/calibration, configured
   policy, and actual decision participation as separate facts. Prefer
   documented status capability fields if available; otherwise base observed
   capabilities on valid ADR-018 measurements, never node ID. A temporary
   disconnect is not evidence that a capability is unsupported.
6. **Offer four per-ESP32 policies everywhere.** Add `Automatic`,
   `RSSI-only`, `CSI-only`, and `Both` to every ESP32 receiver card,
   independent of the global mode. `Automatic` should make all positively
   evidenced capabilities eligible; explicit single-technology policies are
   hard exclusions; `Both` makes both eligible and reports a degraded or
   unavailable state when a required path cannot participate. “Automatic”
   is a capability policy, distinct from the existing global automatic
   fallback strategy. Recommended composition: the global strategy may narrow
   a receiver's eligible set, but must never re-enable a technology excluded
   by that receiver's policy. Show the effective set and reason in diagnostics.
7. **Keep the live data path independent of policy.** Apply receiver policy
   atomically in the existing runtime without restarting RavenScope or
   reconfiguring/reflashing an ESP32. Continue collecting, processing,
   calibrating, and persisting enabled receiver technologies regardless of
   their current decision eligibility. A policy transition may invalidate
   only affected decision/confirmation evidence if required; it must not reset
   measurement processors, baselines, other receivers, or historical rows.
8. **Make “Both” explicit about evidence dependence.** Before enabling a
   fusion/confirmation behavior, trace paired ADR-018 frame provenance and
   timestamps through the score builder, Hybrid fusion, confirmation, alarms,
   and history. Define whether the paired values are features of one receiver
   evidence event or independent evidence. Do not count co-sampled RSSI and
   CSI as two independent votes without a justified model. No threshold,
   calibration, or detection-algorithm change is included in this proposal.
9. **Preserve history and calibration identity.** Continue to key data and
   calibration by stable `receiver_id`, technology, and the existing radio
   source/context identity; retain RSSI and CSI as separate series. Store
   runtime `node_id` as observation metadata, not as the receiver identity or
   the sole calibration key. Avoid adding a database migration unless the
   implementation proves one is necessary.
10. **Extend the existing API and diagnostics without hidden global coupling.**
    Keep mode updates receiver-ID scoped (or introduce an explicitly versioned
    policy field while preserving a compatibility path). Return policy,
    reported/observed capabilities, effective eligibility, runtime ID,
    binding status, and per-technology participation/reason. Show conflicts
    and mismatches in receiver cards and diagnostics; never display a stale ID
    as confirmed.

#### Compatibility and open decisions

- Migrate saved `rssi` and `csi` receiver choices to the corresponding explicit
  policies. A receiver with no saved choice should use `Automatic`; retain the
  existing global strategy setting and make its interaction with receiver
  exclusions explicit.
- Before implementation, confirm the ADR-018 valid/reserved node-ID domain
  and the available `/ota/status` capability contract. Existing parser
  acceptance of an 8-bit value is not, by itself, proof that every value is
  assigned and valid.
- Confirm the behavior of `Both` when only one technology is currently
  healthy, and the Automatic behavior when both capabilities are known but
  health differs. Recommended: keep capability and transient health distinct,
  report partial readiness, and allow a single technology to drive decisions
  only when the selected global strategy explicitly permits that behavior.
- Confirm how a changed runtime node ID is handled when no independent,
  immutable device identifier is available. Do not infer continuity solely
  from a changed IP, display name, registration order, or node ID.
- Complete the same-frame RSSI/CSI fusion and confirmation Example room C described
  above before selecting a Both evidence model.

#### Proposed regression and acceptance plan

- Exercise generic ESP32 fixtures across the ADR-018-valid ID domain,
  including non-default and boundary IDs; verify behavior is independent of
  node number and receiver registration order.
- Verify `/ota/status` discovery, invalid IDs, stale metadata, unique and
  duplicate bindings, packet/metadata mismatch, unknown packet IDs, source
  allowlist rejection, reconnects, endpoint/IP changes, and preservation of
  stable receiver IDs and radio-link attribution.
- Verify all four policies on every ESP32, explicit exclusion under every
  global strategy, capability unknown/unsupported versus temporarily
  unavailable, policy persistence/migration, and accurate UI/API/diagnostics.
- Verify policy changes do not restart capture or interrupt per-technology
  processing, calibration, persistence, history paging, or other receivers;
  RSSI/CSI baselines and source histories remain independent.
- Add paired-observation tests for RSSI/CSI from the same ADR-018 frame and
  assert the approved fusion/confirmation contract does not double-count
  correlated evidence. Confirm thresholds, calibration algorithms, and
  unrelated detection behavior are unchanged.
- Run Python and frontend regressions, full inline-JavaScript parsing, API
  contract checks, and live/manual receiver-card validation only after
  implementation approval. Acceptance also requires conflict/mismatch
  diagnostics and no node-specific production behavior.

#### Phase 2b.2b: Capabilities and per-receiver policies

**Status:** Not started; requires explicit acceptance of Phase 2b.2a.

Add documented/observed capability evidence independently from runtime health,
then add Automatic, RSSI-only, CSI-only, and Both policies to every ESP32
receiver. Keep collection, processing, calibration, and independent history
persistence separate from decision eligibility. Preserve hard exclusions and
show effective eligibility/reasons; do not change fusion or confirmation here.

#### Phase 2b.2c: Fusion, fallback, and confirmation

**Status:** Not started; requires explicit acceptance of Phase 2b.2b.

Trace paired RSSI/CSI provenance and timestamps through scoring, fusion,
confirmation, alarms, and history before implementing Both behavior. Define
whether co-sampled technologies are one evidence event or independent evidence;
do not double-count a shared ADR-018 frame. This subphase is the only one that
may propose fusion/fallback/confirmation changes, and it does not authorize
threshold, calibration-algorithm, firmware, or protocol changes.

## Independent Overview graph rendering correction

**Status:** Rendering-only correction and automated regressions are in place;
browser validation is pending. This does not start or complete Phase 4.

### Confirmed causes and correction

- A browser resize while Overview was hidden measured its mounted canvas as
  zero-sized, reset its backing store to 1×1, and left its cached drawing
  dimensions at zero. Returning to Overview did not necessarily measure it
  again. Hidden canvases now retain their last usable dimensions, and returning
  to Overview plus a `ResizeObserver` remeasures the canvas after it is visible.
  Backing dimensions are only reassigned when they actually change.
- Each live anomaly event also applied a pink translucent fill over the entire
  motion graph. Repeated events could renew that broad flash and obscure the
  activity trace. The full-canvas flash is removed; the existing narrow,
  sample-aligned z-score markers remain.

Anomaly and occupancy are separate outputs: an `EMPTY` room state does not
invalidate a z-score marker. The anomaly detector uses its own rolling
distribution, z-score threshold, debounce, and cooldown; none were changed.

### Automated regressions

- [x] Verify hidden resize preserves the usable Overview canvas dimensions and
  visible return remeasures for changed layout dimensions.
- [x] Verify device-pixel-ratio sizing does not reset an unchanged canvas.
- [x] Verify z-score markers remain aligned with their sample slot and no longer
  paint a full-canvas pink overlay.
- [x] Verify repeated tab navigation remeasures Overview without adding handlers.
- [x] Verify receiver-level ESP32 CSI history remains drawable under both CSI
  and Hybrid graph filters.
- [x] Verify a stale in-flight Signals history response cannot overwrite a
  newer request's graph data.

**Automated results:** `python -m pytest -q` — 207 passed, 43 subtests;
`node --test tests/*.js` — 36 passed; inline JavaScript parsing and
`git diff --check` passed.

### Live/API evidence and remaining validation

The captured one-minute history response contained 150 ESP32 receiver CSI rows and no
ESP32 receiver RSSI rows. The graph builder created the CSI series, and its chart
returned all 150 in-range history hits under both CSI and Hybrid; its extra
live point was outside that historical interval. Therefore this capture does
not reproduce a CSI/Hybrid rendering loss, and it cannot establish why RSSI
was absent from that interval. The saved live snapshot was CSI-only and showed
Linux Wi-Fi receiver disabled, unlike the reported earlier configuration. No RSSI
measurements are fabricated.

- [ ] Verify repeated Overview/Signals/Rooms/Settings navigation, hidden live
  updates, browser resize, and tablet orientation in a browser.
- [ ] User confirms the Overview rendering correction and rechecks the original
  ESP32 history case with a time window and receiver configuration that contain
  the expected measurements.


## Phase 3: Radar and independent receiver/emitter status

**Status:** The user confirmed the expanded Phase 3.1–3.4 roadmap and has
officially accepted Phase 3.1 based on manual validation and deployment
evidence. The corrective frontend follow-up is integrated and was verified
without a backend restart. Phase 3.2 is design only and awaits approval.
Phases 3.3–3.4 remain unstarted. See
[`phase-3.1-unified-status-investigation.md`](phase-3.1-unified-status-investigation.md).
Restore the master specification before beginning later phases.

**Proposed dependencies:** Phase 1 (Overview and Settings locations).

### Phase 3.1 — Unified receiver, emitter and radio-link status

**Status:** The deployed Phase 3.1 implementation was verified against the live
backend, served HTML, and read-only API. Its **Not reachable** label was absent,
but its “ESP32 monitored radio links” row still collapsed RSSI and CSI into one
status. The corrective frontend-only implementation was deployed without
restarting the live process or changing settings, calibration, history, or
topology. The updated row displays separate
canonical RSSI/CSI route facts and separate metadata freshness. User manual
acceptance is complete.

The read-only investigation verified current live API state after receiver
availability was restored, traced the status sources and frontend derivations,
identified the BSSID aggregate/provenance and “Not reachable” label problems,
and proposed a unified model, labels, changes, regression tests, and sequence.
The accepted implementation adds canonical backend receiver/technology/emitter
route facts, distinguishes communication, freshness, calibration, eligibility,
and active-update input readiness, and renders named partial-coverage details
without browser-cache reachability claims. It labels the presence of a fresh
calibrated input on an advancing active-technology update without implying that
the input won final score aggregation, which is not exposed per route. It
preserves receiver identity/source context and the existing graph filters. The
investigation and timestamped snapshot are documented in
[`phase-3.1-unified-status-investigation.md`](phase-3.1-unified-status-investigation.md).

### Controlled deployment and live validation (2026-12-29)

- [x] Create protected preflight evidence, verified database backups and Git
  bundle; confirm the topology digest and calibration inventory before stopping
  the existing process.
- [x] Gracefully stop the prior process and start the committed implementation
  with the existing launch arguments (current service process). The live process
  is healthy; the served dashboard HTML matches the committed
  `ravenscope/web/index.html`.
- [x] Verify the live API without changing settings: global CSI is ready; ESP32 receiver
  has fresh, ready, stored/loaded/calibrated receiver-level CSI. Fresh RSSI
  remains visible on both receivers but is excluded from detection by global
  CSI. Canonical route facts include receiver and measurement identity.
- [x] Cross-check configured BSSID aggregates against their RSSI routes. At the
  final capture, some aggregates had partial fresh coverage and another had no
  current observation. These RSSI observations are not CSI
  detection contributions. With global CSI selected, Overview explicitly says
  there is no AP-specific CSI emitter attribution and lists CSI at receiver
  level.
- [x] Confirm the dashboard route wording describes fresh calibrated input on
  an active update and explicitly leaves final-score inclusion unreported; no
  per-route final-score contribution is claimed. The former cache-derived
  “Not reachable” label is absent.
- [x] Compare the read-only post-restart calibration export with the protected
  post-stop inventory: all 15 calibration identities match. A ESP32 receiver
  RavenScope CSI restore-accepted event matches the saved radio context and
  pre-restart noise floor, and the live API reports that path stored, loaded,
  and calibrated. Generic calibration start/end events are mode-level and do
  not identify a receiver/technology, so this evidence does not support a
  “no calibration reset” claim.
- [x] Confirm topology stayed unchanged and retained history-table counts did
  not decrease across restart. Desktop, Signals, and mobile screenshots were
  reviewed and retained locally; the read-only live/API summary is also
  retained outside this repository.
- [x] Confirm authorized controlled deployment and read-only live validation
  completed; no push or live-setting change was made.

### Automated validation

- [x] Add canonical per-receiver/technology/emitter route facts to snapshots.
- [x] Correct stale-vs-cached precedence and require fresh calibrated input in
  an advancing active-technology update before marking input readiness; do not
  imply per-route final-score inclusion.
- [x] Keep receiver administration, communication evidence, metadata freshness,
  measurement freshness, calibration, eligibility, and actual participation
  independently represented.
- [x] Replace cache-derived **Not reachable** and unlabeled live aggregation
  with named route details and explicit enabled-route coverage.
- [x] Add backend and frontend regressions for stale calibrated inputs,
  non-advancing updates, ADR-018 receiver-level attribution, no-sample paths,
  mixed per-receiver coverage, and cautious detection-participation wording.
- [x] Preserve Phase 2 visualization filters and run the complete Python and
  JavaScript suites plus `git diff --check`.

**Results:** `python -m pytest -q` — 265 passed, 52 subtests;
`node --test tests/*.js` — 72 passed; `git diff --check` — clean.

### Corrective deployment investigation and implementation

- [x] Verify backend version and deployed source before changing application
  code. The service was healthy, backend/frontend source matched the accepted
  version, and the live API reported 19 canonical sensing routes.
- [x] Verify served HTML against the deployed source; it matched the dashboard
  exactly. The response is `Cache-Control:
  no-store`; the browser state itself cannot be inspected remotely, so an
  already-open old page remains a possible stale view.
- [x] Inspect live data without changing settings. At the check, global Hybrid
  was ready; ESP32 receiver metadata was fresh and its RSSI and CSI routes were fresh,
  calibrated, eligible, and reporting input on active updates. Linux Wi-Fi receiver RSSI
  was also fresh and ready. Metadata freshness and measurement freshness are
  separate API facts.
- [x] Trace the old **Not reachable** path in the pre-Phase-3.1 dashboard: its
  fallback used `sensor_health[technology].receiver_health[].connected` when a
  matching fresh measurement was not found. That measurement-health fallback
  was presented as reachability, despite not probing a management IP. The
  deployed Phase 3.1 HTML no longer contains that label and uses canonical
  `sensing_routes` for the affected route view. The user's exact old label
  therefore points to a stale/already-open browser page unless another browser
  context can reproduce it after a hard refresh.
- [x] Audit the latest route panel and fix its remaining aggregate ambiguity:
  “ESP32 monitored radio links” previously showed one status for the union of
  RSSI and CSI routes. The local correction now shows separate RSSI and CSI
  status rows sourced from canonical routes, with route communication,
  calibration readiness, and detection eligibility; receiver enablement and
  metadata freshness remain separate. Emitter RSSI rows retain receiver names;
  CSI remains explicitly receiver-level.
- [x] Add frontend regression tests for fresh metadata/measurements, fresh
  metadata with stale RSSI, fresh measurements with stale metadata, independent
  RSSI/CSI freshness, calibration readiness, global-mode exclusion, multiple
  receivers on one emitter, and receiver/technology labels.
- [x] Run complete suites: `python -m pytest -q` — 265 passed, 52 subtests;
  `node --test tests/*.js` — 72 passed; `git diff --check` — clean.

### Corrective frontend deployment and runtime verification (2026-12-29)

- [x] Integrate the correction into the accepted Phase 3.1 snapshot and
  preserve the pre-existing deployment record. No external publication occurred
  during the live validation.
- [x] Determine restart need from the actual server path:
  `RavenScopeHandler._serve_file` opens and reads `ravenscope/web/index.html`
  for each `/` request. This commit changes no backend code or API schema, so
  the frontend update required no backend restart. service process and its start
  time remained unchanged.
- [x] Verify actual served frontend after integration. A fresh GET returned
  HTTP 200 with `Cache-Control: no-store` and matched the active source. The
  served source contains the
  per-technology status renderer and contains no **Not reachable** label. The
  ESP32 receiver status lines render canonical `sensing_routes` fields; other
  `receiver_health[].connected` uses remain for their separate diagnostics and
  no longer generate a reachability label.
- [x] Verify backend compatibility and actual live state. `/api/health` returned
  healthy. The API remained Hybrid/ready with its configured AP and sensing
  routes and calibration paths. At the post-deployment capture, ESP32 receiver
  metadata was fresh; its effective-source RSSI route was fresh, communicating,
  calibrated/ready, eligible, and contributing. Receiver-level CSI was also
  fresh, communicating, calibrated/
  ready, eligible, and contributing. The UI showed these facts separately. These
  values describe the capture time and are not an assumption that routes remain
  fresh later.
- [x] Verify preservation without a restart or setting changes. Receiver
  enablement/modes, topology, and calibration-path inventory remained unchanged.
  ESP32 receiver's active RavenScope CSI record remains stored, loaded, and
  calibrated. Read-only database counts did not decrease while normal live
  ingestion continued.
  No restart occurred, so restart backups and calibration restoration were not
  applicable.
- [x] Capture and review post-deployment headless Firefox screenshots; retain
  them locally outside this repository.

**Live-file safety and brief exposure incident:** The running process served
the frontend from the active checkout, separate from the isolated investigation
worktree. Editing the investigation worktree could not change the served file
unless a change was explicitly integrated or copied into the active checkout.

During the earlier investigation, while a draft briefly occupied the active
checkout's `index.html`, one verification GET returned that draft. It was
restored, and subsequent GETs matched the accepted dashboard. The server does
not retain request-access logs, so it is unknown whether any other browser or
client fetched the transient HTML. An already-open browser tab could still
retain its previously rendered DOM until refreshed.

### Final manual acceptance — user accepted

**Acceptance:** The user officially accepted Phase 3.1 based on manual
validation of the deployed corrective UI and the recorded deployment evidence.
This closure records that user decision; it does not claim that the UI was
re-tested during this documentation-only update.

The accepted checks and their observed deployment-capture results are retained
below for traceability. No settings or technology controls were changed.

| Where | Action | Expected result | Failure condition |
|---|---|---|---|
| **Settings → Receivers & Emitters → Emitter & receiver measurements → ESP32 monitored radio links** | Hard-refresh, scroll to **ESP32 monitored radio links**, and inspect **ESP32 CSI receiver · ESP32 receiver**. | Two lines appear: **RSSI** and **CSI**, each with its own status, communication, calibration, and eligibility. **Metadata freshness** is separate. At the deployment capture both routes read **FRESH · COMMUNICATION COMMUNICATING · CALIBRATION READY · ELIGIBLE**, and metadata freshness read **fresh**; on a later check each line must match its current route/API state rather than assuming freshness. | A combined badge masks one technology, metadata freshness substitutes for route freshness, the two technology values are coupled, or a route status is labeled **NOT REACHABLE**. |
| **Settings → Receivers & Emitters → Advanced Receiver & Emitter Configuration → RSSI emitter routes**, then **Emitter & receiver measurements** | Inspect **AP D · RSSI** routes for BSSIDs `02:00:00:00:01:04` and `02:00:00:00:01:05`; then inspect the ESP32 receiver CSI row in **Emitter & receiver measurements**. | Each RSSI row identifies **Linux Wi-Fi receiver** or **ESP32 CSI receiver** separately. At capture, ESP32 receiver was **FRESH** for `02:00:00:00:01:04` and **NO SAMPLE OBSERVED** for `02:00:00:00:01:05`. CSI is **ESP32 CSI receiver · CSI · receiver-level** (captured **FRESH**, calibration ready, communication communicating), not AP-attributed. | Receiver names/statuses are aggregated or missing, a route label disagrees with current runtime data, or CSI is attributed to an AP. |

Manual checks of stale/fresh combinations are intentionally not requested:
those states are covered by automated fixtures, and changing live settings or
inducing device outages is outside this deployment-free check.

### Review, deployment approval, and acceptance

- [x] User authorized deployment; frontend-only update completed with no restart.
- [x] User confirmed Phase 3.1 official acceptance after manual validation and
  review of deployment evidence.
- [x] Automated, runtime, served-frontend, and screenshot evidence is recorded
  above. The user acceptance decision remains the acceptance authority.

### Phase 3.2 — Receiver and emitter page reorganization

**Status:** Phase 3.2.1 (independent receiver and AP administration) was
implemented, deployed, visually accepted, and closed on 2026-12-30. Phase 3.2.2
(navigation and common receiver cards) was implemented, controlled-local
verified, and user-accepted on 2026-12-30. Phase 3.2.3 is implemented locally
and was accepted by the user on 2026-12-30 after automated and isolated browser
checks. It is not deployed. Phase 3.2.4 is published and not deployed. Phase
3.2.5 was reviewed and user-accepted on 2026-12-31, then published via merged
PR #11; it is not deployed. Phase 3.2.6 remains unstarted and requires separate
approval. See the
[accepted design and validation record](phase-3.2-receivers-emitters-design.md).

#### Phase 3.2.1 — Independent receiver and AP administration

**Accepted scope:** independent receiver and AP administration; persistent
technology, sensing-link, and receiver-specific route preferences; fail-closed
handling of an empty AP inventory; and CSI suspension/resumption that preserves
saved preferences and compatible calibration/history. Later navigation and
receiver/emitter page reorganization are not included.

**Validation:** Python regression suite (276 tests and 52 subtests), JavaScript
suite (74 tests), compilation, and diff checks passed. Focused regressions cover
empty-inventory fail-closed behavior and CSI suspension/resumption without
creating an implicit calibration reset. Controlled deployment health and the
served application were verified; user visual acceptance and a read-only review
were completed. No topology, user preference, or calibration/history reset was
part of the accepted change.

**Limitations and evidence boundary:** the action-based isolated-fixture matrix
in the design document was not run as a production write exercise, and no
physical broad radio scan was performed. CSI remains receiver-level when frames
do not identify an emitter; route readiness is not a claim of final-score
participation. Private screenshots, backups, exports, runtime databases, and
raw live measurements are not included in this publication snapshot.

#### Phase 3.2.2 — Navigation and common receiver cards

**Accepted scope:** Frontend navigation among Receivers, Emitters, and Radio
links, plus common Linux Wi-Fi and ESP32 receiver cards. Existing administration
and preference controls continue to use their established APIs; no backend,
signal-processing, calibration, history, firmware, or live-setting change is
part of this phase.

- Receivers is the default local view, and the selected view persists across
  refreshes. Disabled and zero-link receivers remain visible.
- Receiver administration and RSSI/CSI preferences remain distinct. Status
  presentation keeps communication, measurement freshness, calibration, and
  detection eligibility separate.
- Telemetry refresh preserves card identity/order, open technical details,
  active control drafts, and keyboard focus.
- Flat ESP32 RSSI score presentation and a possible duplicate historical graph
  series remain separate follow-ups; Phase 3.2.2 changes neither calculations
  nor historical identities.

**Validation and acceptance:** Python tests (276 passed, plus 52 subtests),
JavaScript tests (77 passed), `python -m compileall -q ravenscope`, and
`git diff --check` passed. Desktop/mobile Firefox checks covered navigation,
refresh persistence, and focus/details retention. A controlled local
verification confirmed the accepted frontend was already being served, so no
file replacement or server restart was needed. The user accepted the visible
receiver presentation and responsive behavior. No live settings or topology
were changed.

**Evidence boundary:** private runtime records, configuration snapshots,
databases, screenshots, exports, device/network identifiers, and local evidence
paths are excluded from this publication.

**Accepted pre-merge correction:** Review found that RSSI graph construction
seeded measurement-series entries from configured AP inventory, so routes with
no observations appeared in the normal legend. `buildGraphSeries()` now leaves
RSSI inventory in path/status details and the legend requires an actual
in-range measurement. ESP32 RSSI history is matched to the fresh effective
source and radio context; receiver-level and inactive historical identities
remain distinct. Regression coverage includes no-sample routes, disabled and
inactive history, source/context mismatch, receiver-level history, range
filtering, and real zero-valued scores. The correction is commit `29b4d92` in
[PR #7](https://github.com/itdove/raven-scope/pull/7). Its GitHub PR state and
merge commit are the canonical merge-status record. Focused graph tests passed
35/35; the complete JavaScript suite passed 82/82; Python passed 276 tests and
52 subtests; `compileall` and `git diff --check` passed.

#### Phase 3.2.3 — Emitter cards and BSSID details

**Status:** Accepted by the user on 2026-12-30 after automated and seven-width
isolated Firefox checks. Not deployed.

**Implemented scope:** Emitters now use one compact card per configured AP,
including APs with no routes. AP administration, BSSID route coverage, receiver
availability/communication, and measurement freshness remain distinct. Each
BSSID expands to its receiver-specific route details; disabled APs retain their
configured BSSID route preferences. The duplicate flat emitter-route list is
removed, and each BSSID links to the existing canonical receiver preference
instead of introducing a second editable control. Receiver-level CSI remains
separate from AP/BSSID cards and is not attributed to an emitter from source or
channel context. Refreshes preserve expanded BSSID disclosures and focused AP
controls.

**Validation:** Python tests (276 passed, plus 52 subtests), JavaScript tests
(95 passed), `python -m compileall -q ravenscope`, and `git diff --check` passed.
An isolated headless Firefox fixture covered 320, 375, 390, 768, 1024, 1280,
and 1440 px. It found no page-level or emitter-card content overflow; confirmed
one fresh RSSI route among three effective-enabled routes and separate
receiver-level CSI; and retained independent disclosure state, ordering, and
focused controls through refresh.
Its AP configuration write was mocked; no configuration write reached the
network and no live settings were changed. The accepted visual scope was the
emitter-card content; the existing Settings `.tab-nav` can scroll horizontally
at 390px. That whole-page navigation behavior is a separate, non-blocking
follow-up and was not changed in Phase 3.2.3.

**Scope boundary:** The Phase 3.2.3 acceptance and validation above did not cover
the Radio links matrix; its separate local implementation and review gate are
recorded below. The receiver-level CSI-gap and per-BSSID RSSI-provenance
investigations remain separate follow-ups and were not investigated in Phase
3.2.3. Deployment remains pending.

**Publication record:** The sanitized snapshot is in
[PR #8](https://github.com/itdove/raven-scope/pull/8), targeting
`itdove/raven-scope:main`. GitHub's PR state and resulting merge commit are the
canonical merge record. This publication does not authorize deployment.

#### Phase 3.2.4 — Radio-link matrix and responsive list

**Status:** Published via merged [PR #9](https://github.com/itdove/raven-scope/pull/9);
it is not deployed. Phase 3.2.5 was reviewed and user-accepted on 2026-12-31,
then published via merged PR #11; it is not deployed.

**Implemented scope:** Radio links show a receiver-by-emitter matrix on wide
screens and a grouped receiver/AP list on tablet and mobile, with a responsive
fallback when AP columns do not fit. The default scope is **Current active
relationships**; **Show configured/inactive relationships** is an explicit
inspection option. A relationship is current/active only when its route is
effectively enabled and has a fresh measurement. Linux receivers retain
multiple simultaneous fresh RSSI/BSSID paths. ESP32 RSSI is current/active
only when the route's effective-source BSSID exactly matches the receiver's
fresh, non-transitioning current source and its radio context matches. Other
configured, disabled, no-sample, stale, or historical ESP32 BSSIDs do not
appear as active relationships.

For ESP32s, source identity comes from `monitored_source_bssid` /
`effective_source_filter.mac`, never `wifi_bssid` or association BSSID. Runtime
channel comes from current receiver metadata (`radio_channel` /
`metadata.channel`); it is displayed and checked against route context and
configured BSSID channel metadata when available. Same-SSID AP radios remain
distinct by BSSID and channel. SSID is shown only when explicitly present in
the snapshot; the current status/topology schema does not report an SSID, so
the UI says **not reported** rather than substituting an AP label. No channel
control is added to the UI. CSI remains receiver-level; showing the ESP32's
monitored Wi-Fi context is not per-frame CSI attribution.

Unassigned RSSI routes and measurements remain outside AP columns. Route
configuration, receiver/emitter administration, sensing-link/measurement/BSSID
preferences, effective route enablement, measurement freshness, eligibility,
contribution, communication, calibration, and source context remain distinct.
Receiver/emitter selection and filters are presentation-only. Existing link
and BSSID controls remain canonical and are reached through links, not
duplicated in the matrix. Selection and open disclosures survive telemetry
refresh while route identity is stable.

**Validation:** `node --test tests/*.js` (121 passed), `python -m pytest -q`
(279 passed, 55 subtests), `python -m compileall -q ravenscope tests`, and
`git diff --check` passed. An isolated Firefox fixture used 10 simulated
receivers, 3 emitters, 6 configured BSSIDs, unassigned RSSI, and receiver-level
CSI at 320, 375, 390, 768, 1024, 1280, and 1440 px, plus a focused ESP32
receiver view at 390 px. The first five widths rendered the grouped list; both
desktop widths rendered the matrix. Firefox reported no page or visible
radio-link element overflow, no fixture errors, correct CSI separation, and
zero configuration-write attempts. The default view showed only three fresh
relationships in the mixed fixture; the focused ESP32 view showed only its
current source relationship.

Screenshots and the fixture script remain protected locally and are not part of
this publication.

**Publication hardening:** The implicit CSI UDP bind default is loopback; a
reachable interface must be configured explicitly. Diagnostic capture accepts
only HTTP(S) URLs and validates redirect targets. Signal-history migration uses
parameterized inserts with fixed columns. The requested Bandit categories
B104/B310/B608 now have zero findings; the 51 pre-existing findings in other
categories are unchanged.

**Limitations:** This is a synthetic, read-only browser fixture, not a live
hardware, device, topology, or settings validation. The manual checklist below
was not run. The pre-existing Settings `.tab-nav` horizontal-scroll behavior at
390 px remains a separate follow-up and was not changed here.

**Publication record:** The sanitized snapshot is in
[PR #9](https://github.com/itdove/raven-scope/pull/9), targeting
`itdove/raven-scope:main`. It merged on 2026-12-31 as
[`fb4dd65`](https://github.com/itdove/raven-scope/commit/fb4dd65b22e261d98a30e483996730553115932b).
Publication does not authorize deployment.

**Manual review checklist (not yet run):**

| Where | Action | Expected | Failure |
|---|---|---|---|
| Settings → Receivers & Emitters → Radio links at 1280/1440 px | In current-active scope inspect an ESP32 and Linux receiver; then enable configured/inactive scope. | ESP32 shows only a fresh current effective-source BSSID/channel match; Linux can show multiple fresh BSSIDs; same-SSID radios remain separate; stale/inactive routes are labeled only in opt-in scope. | Association BSSID, SSID alone, channel alone, or historical source makes a route appear current; CSI appears BSSID-attributed. |
| Same view at 1024/768/390/375/320 px | Inspect the grouped list and navigate every receiver/AP/BSSID. | No page or content horizontal overflow; names and BSSIDs wrap; every route remains reachable by keyboard and touch. | Horizontal scrolling is required to inspect status or a route/control is inaccessible. |
| ESP32 source context and association metadata | Compare effective source MAC, runtime channel, configured BSSID channel, and association BSSID. | Active context uses exact effective BSSID plus compatible runtime channel; association is identified separately; unknown/mismatch is not treated as active. | Association identity substitutes for effective source, or channel mismatch is silently accepted. |
| Any open route detail, then allow a telemetry refresh | Keep multiple route disclosures open and the selected relationship active. | The same route details remain open/selected and updated telemetry changes only its facts. | Refresh closes or moves an unchanged route disclosure or selection. |
| Route state filter | Filter for unconfigured, administratively disabled, source-gated, preference-disabled, fresh, no-sample, stale, eligible, and contributing. | Only matching presentation rows are shown; configuration and telemetry are not modified. | The filter changes a setting or conflates administration, source gating, freshness, eligibility, and contribution. |
| Receiver-level CSI row and Unassigned RSSI observations | Inspect fresh/stale CSI and an RSSI observation without a configured AP route. | CSI remains receiver-level with source context only; unassigned RSSI is shown separately without inferred AP attribution. | CSI is placed in an AP/BSSID cell or an unknown RSSI observation is silently joined to an AP. |
| Canonical sensing-link and receiver BSSID preference links | Open each preference from route details. | The existing canonical control is opened; no duplicate editable switch appears in the matrix/list. | A duplicate control is created or another setting changes. |

### Phase 3.2.5 — Control migration and redundancy removal

**Status:** Implemented and isolated-validated locally on
`phase-3.2.5-control-migration`; reviewed and user-accepted on 2026-12-31.
Published via merged PR #11; it is not deployed. Phase 3.2.6 has not started.

**Publication record:** [PR #11](https://github.com/itdove/raven-scope/pull/11)
merged as `934a174a6a10ea081a2649d1725cb198204b0d8e` into
`itdove/raven-scope:main`. Publication does not authorize deployment.

**Control ownership:** Receiver administration, RSSI/CSI measurement
preferences, and CSI algorithm selection remain editable in Receivers. The
single receiver-specific BSSID preference per receiver/BSSID and sensing-link
preference are editable in Radio links. Emitter cards retain AP administration;
their receiver/BSSID route details navigate to the canonical Radio links
preference instead of rendering another switch. Receiver technical identity,
metadata, route summaries, identity reconciliation, and CSI candidate context
remain available from receiver-card details. Pair and global recalibration
actions and per-path calibration status are in Calibration. The
all-technologies troubleshooting filter remains available there. Existing
authorization, pending states, visible errors, and write endpoints are retained;
CSI UDP binding and backend semantics are unchanged.

The legacy receiver-technical panel and duplicate Radio links calibration-status
rendering are removed only after receiver-card details and the Calibration pair
list retain their unique information. The receiver-to-BSSID preference is
shared across responsive layouts; matrix/list route details and receiver/
emitter summaries provide direct navigation to it.

**Scope boundary:** No backend, sensing, calibration, history, topology,
firmware, ADR-018, Home-Guardian, Phase 3.3, or production changes. Validation is
limited to automated suites and synthetic local browser fixtures. The separate
390px Settings `.tab-nav` horizontal-scroll follow-up is preserved.

**Radio Links readability correction:** The fixed table had been stretched to
`width: 100%` while `overflow-wrap: anywhere` permitted AP names and BSSIDs to
break at arbitrary characters. It now uses 190px receiver, 205px per-emitter,
and 280px receiver-technology minimums, and compares their total (including
spacing) with the measured workspace width. At desktop widths, the grouped
receiver → emitter list is used whenever all visible emitter columns cannot fit;
tablet/mobile always use the list. BSSID text remains exact and can break only
at colon separators, never inside an address segment.

**Long-status follow-up:** Screenshot review found that real relationship
labels can be much longer than short synthetic fixture labels. BSSID/emitter
identity, relationship status, route-gate status, measurement status, and the
disclosure cue now each occupy their own summary row, so long status text no
longer squeezes the BSSID.

**Validation:** `python -m pytest -q` passed (279 tests, 55 subtests);
`node --test tests/*.js` passed (130 tests); `python -m compileall -q
ravenscope tests` and `git diff --check` passed. Focused tests cover many
emitters at 1280/1440px, measured matrix/list fallback, exact BSSID rendering
and separator breaks, readable receiver-level technology width, 390px ESP32
relationships, Linux multi-link presentation, long status rows, and overflow.
One timing-sensitive Python UDP integration test failed once during a full run,
then passed independently and in the subsequent full-suite run.
GitHub reported no CI checks for PR #11.

An isolated headless Firefox fixture used the production Radio links CSS and
matrix sizing/BSSID formatting helpers with 10 synthetic receivers and four
emitters. It selected the grouped list at 320/375/390/768/1024/1280px and the
matrix at 1440px (1352px measured width, 1325px minimum for four emitter
columns). The fixture includes long “not the current monitored BSSID” and
“no sample for current monitored source” statuses; at all seven widths, status
and disclosure occupy separate rows and BSSID address groups stay on one
readable line. A 10-emitter test fell back to the grouped list at both 1280 and
1440px. All seven widths had no page overflow, clipped BSSID summaries,
character-wrapped address segments, overlapping matrix cells, or fixture
errors. Updated synthetic screenshots are retained locally and are not
publication artifacts or live-system validation. No live or production write
was performed. The user reviewed and accepted Phase 3.2.5 on 2026-12-31;
deployment has not occurred.

**Additional action-based checklist (not run; no deployment authorized):**

| Where | Action | Expected | Failure |
|---|---|---|---|
| Settings → Receivers → receiver card | Inspect receiver administration, each supported RSSI/CSI preference, CSI algorithm, technical details, and identity reconciliation when available. | Each setting has one control in Receivers; technical details and actions remain visible without duplicating Radio links controls. | A control is missing/duplicated, unsupported capabilities become actionable, or identity reconciliation is lost. |
| Receivers → technical details → BSSID/link navigation | Open receiver-specific BSSID and sensing-link preferences. | Radio links opens, expands canonical preferences, and focuses the matching receiver/BSSID or sensing-link control. | Navigation focuses the wrong route or creates an editable copy in Receivers. |
| Emitters → BSSID route details | Inspect multiple receiver routes, statuses, and the preference navigation action. | AP administration remains here; each route's receiver/status facts remain visible; preference navigation reaches the canonical Radio links control. | A receiver/BSSID toggle is editable in Emitters or route status/identity is lost. |
| Radio links at 320/375/390/768/1024/1280/1440px | Inspect matrix/list choice with many emitters; open route details and follow canonical BSSID/link navigation. | Matrix appears only when all visible columns fit their readable minima; otherwise use the grouped receiver → emitter list. Full BSSIDs do not wrap character-by-character or clip; no page overflow occurs; the canonical checkbox remains unique and receiver-specific. | A narrow matrix is squeezed into the viewport, a BSSID clips or wraps by character, a duplicate control appears, or receiver identity is wrong. |
| Settings → Calibration | Inspect pair/global recalibration and calibration statuses; enable the troubleshooting filter. Do not submit a recalibration. | Calibration actions and pair statuses are available in Calibration; the filter can show both technologies without changing configuration. | A calibration action remains in Receivers/Radio links, or filtering writes settings. |
| Mocked control writes | Exercise receiver admin, measurement/algorithm, sensing-link, BSSID, AP-admin, and identity-reconciliation paths; inject an API failure. | Existing authorization, pending state, error visibility, and independent write payloads remain intact; no real endpoint is written. | A mock is bypassed, another setting changes, or errors/pending indicators disappear. |

### Phase 3.3 — Multi-receiver radar

**Status:** Roadmap only; not started.

Retain one central radar on Overview and support an all-receivers view,
individual receiver selection, receiver names at or near the central point,
and the appropriate monitored emitters/radio links for the selected receiver.
Keep receiver and emitter status independent. Radar positions are schematic
and must not imply validated physical locations or measured distances.

### Phase 3.4 — Integrated multi-receiver validation

**Status:** Roadmap only; not started.

Validate status consistency, receiver/emitter relationships, radar selection,
independent enablement, and responsive presentation.

## Phase 4: Overview and motion cool-off presentation

**Status:** Not started.

**Proposed dependencies:** Phases 1 and 3 (navigation baseline and status
presentation).

- [ ] Implementation checklist — populate from the master specification before
  starting.
- [ ] Automated regression checklist — define before implementation.
- [ ] Manual validation checklist — define before implementation.
- [ ] Acceptance criteria — define from the master specification.

## Phase 5: Settings consolidation and calibration

**Status:** Not started.

**Proposed dependencies:** Phase 1 (Settings structure); coordinate with Phase
3 if receiver/emitter status is a prerequisite in the master specification.

- [ ] Implementation checklist — populate from the master specification before
  starting.
- [ ] Automated regression checklist — define before implementation.
- [ ] Manual validation checklist — define before implementation.
- [ ] Acceptance criteria — define from the master specification.

## Phase 6: Room fingerprint training interface

**Status:** Not started.

**Proposed dependencies:** Phase 1 (Rooms location) and Phase 2C.1 independent
calibration storage. No other backend/algorithm dependency is assumed.

**Technical prerequisite:** accept Phase 2C.1 before investing in room
fingerprint training.

- [ ] Implementation checklist — populate from the master specification before
  starting.
- [ ] Automated regression checklist — define before implementation.
- [ ] Manual validation checklist — define before implementation.
- [ ] Acceptance criteria — define from the master specification.

## Phase 7: History and activity timeline

**Status:** Not started.

**Proposed dependencies:** Phase 1 (History location); coordinate with Phase 2
if signal-graph navigation or event linking is required.

- [ ] Implementation checklist — populate from the master specification before
  starting.
- [ ] Automated regression checklist — define before implementation.
- [ ] Manual validation checklist — define before implementation.
- [ ] Acceptance criteria — define from the master specification.

## Phase 8: Diagnostics and performance metrics

**Status:** Not started.

**Proposed dependencies:** Phase 1 (Diagnostics location); coordinate with
Phase 3 if receiver/emitter status is a prerequisite.

- [ ] Implementation checklist — populate from the master specification before
  starting.
- [ ] Automated regression checklist — define before implementation.
- [ ] Manual validation checklist — define before implementation.
- [ ] Acceptance criteria — define from the master specification.

## Phase 9: Responsive design and accessibility

**Status:** Not started.

**Proposed dependencies:** Phases 1–8, so the final responsive/accessibility
pass covers the settled navigation and interfaces.

- [ ] Implementation checklist — populate from the master specification before
  starting.
- [ ] Automated regression checklist — define before implementation.
- [ ] Manual validation checklist — define before implementation.
- [ ] Acceptance criteria — define from the master specification.
