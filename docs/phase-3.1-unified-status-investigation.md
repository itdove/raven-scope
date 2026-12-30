# Phase 3.1 — Unified receiver, emitter and radio-link status investigation

**Status:** Investigation and design complete. Implementation has not started
and is not authorized by this document.

**Scope:** Read-only source/API investigation. No settings, topology,
calibration, sensing algorithms, firmware, or service state were changed.
RavenScope was not restarted.

## Evidence and reproduction

A read-only `GET /api/state` returned a latest snapshot timestamped
**2026-12-29 16:47:46.462 UTC** (response age about 0.41 seconds). This capture
was taken after the user reported moving the ESP32 receiver from the computer to a
wall power supply. At capture time, the ESP32 receiver was transmitting again: its metadata
was fresh, `wifi_connected` was true, and both RSSI and CSI UDP measurements
were fresh (about 0.41 seconds and 0.001 seconds old, respectively). A prior
post-update snapshot at 16:43 UTC also showed fresh ESP32 receiver traffic.

The current UI labels below are derived from the live API fields and checked
frontend logic, not from an attached browser session. In particular, the
frontend has a per-browser `localStorage` cache that the API does not expose;
exact cache-dependent labels cannot be confirmed without that browser state.

## 1. Current status architecture and authoritative sources

The API exposes several overlapping status views:

- `receivers[]` contains receiver administration and per-technology
  configuration, freshness, calibration, detection eligibility, and a
  `contributing` flag.
- `sensing_links[]` contains configured receiver/technology routes, their
  effective enablement, and (for ESP32) separately resolved metadata and radio
  context.
- `sensing_measurements[]` contains the latest per-receiver samples, their
  timestamps, sample freshness, calibration flag, and attribution context.
- `sensor_health` contains technology-wide health plus per-receiver health.
- `calibration_paths[]` and CSI calibration diagnostics describe saved,
  restored, and compatible calibration state.
- `configured_sensing_mode`, `active_technology`, and `mode_status` describe
  global detection selection and readiness. They are not receiver connectivity
  or measurement freshness.

`SensingEngine._configured_receivers()` and
`_receiver_measurement_statuses()` build the receiver/technology view;
`_configured_sensing_links()` builds link configuration and ESP32 metadata;
`_sensing_measurement_view()` ages RSSI samples; and `get_snapshot()` assembles
the API view (`ravenscope/engine.py:1182-1274, 1611-1818, 6022-6080`).
Receiver enablement and per-technology enablement are persisted independently
in the settings store. BSSID disablement is persisted per receiver
(`ravenscope/control.py:172-205, 305-399`).

The ESP32 metadata poller makes an independent HTTP GET to the receiver's
`/ota/status` endpoint, validates returned metadata, and distinguishes fresh,
stale, and unavailable metadata (`ravenscope/receiver_metadata.py:268-350`).
This is separate from UDP frames. `wifi_bssid`, `connected_bssid`,
`filter_mac`, and `effective_filter_mac` remain distinct API fields even when
their values happen to match (`ravenscope/engine.py:1001-1141`).

Linux RSSI is sourced from per-BSSID Wi-Fi observations; ESP32 RSSI/CSI is
sourced from receiver frames and is receiver-level under ADR-018. The ESP32's
effective monitored source is derived from fresh runtime metadata. It is not
evidence of a BSSID carried in each frame.

The frontend independently derives:

- A singular receiver badge from any fresh/cached measurement or health row,
  then metadata fallback (`receiverRuntimeStatus`,
  `ravenscope/web/index.html:2181-2209`).
- Per receiver/link route labels from a selected sample and health row
  (`receiverPathEntries`, `ravenscope/web/index.html:2722-2795`).
- Per-BSSID route status and a separate aggregate BSSID status
  (`configuredBssidInventory`, `ravenscope/web/index.html:6059-6137`).
- Measurement-panel labels from backend telemetry, with UI fallbacks
  (`receiverMeasurementTelemetry`, `ravenscope/web/index.html:4924-4995`).
- Calibration labels from current samples and persisted calibration paths
  (`ravenscope/web/index.html:5674-5751, 6375-6492`).

These calculations are not one canonical status model. The Overview also has a
legacy `links[]` fallback when there are no applicable configured BSSID routes.

## 2. Live read-only state

Global mode at capture: **configured RSSI, active RSSI, mode ready, no fallback**.

| Receiver | Administration and supported technology | Connectivity evidence | Metadata | Technology status and detection |
|---|---|---|---|---|
| Linux Wi-Fi receiver (`linux_wifi`) | Receiver enabled. RSSI supported and enabled. CSI unsupported. | RSSI sensor health connected; latest per-BSSID samples fresh (about 0.41 s old). There is no separate receiver management/heartbeat field. | Not applicable; no ESP metadata endpoint. | RSSI: fresh, calibrated/ready, eligible, API `contributing=true`. CSI: unsupported/not applicable, not eligible. |
| ESP32 CSI receiver (`esp32_csi`) | Receiver enabled. RSSI and CSI both supported and enabled; both routes available. | RSSI and CSI UDP rows and per-node health connected/fresh; the RSSI row was about 0.41 s old and the CSI row about 0.001 s old. | Fresh, about 22.4 s since last successful metadata poll; `wifi_connected=true`; runtime identity bound to ESP32 receiver; no source transition pending. | RSSI: fresh, calibrated/ready, eligible, API `contributing=true`. CSI: fresh, calibrated/ready, **not eligible** and not contributing because global mode is RSSI. |

For ESP32 receiver, the current metadata reports the same BSSID value in each distinct
field: configured Wi-Fi association, connected AP, persisted source filter,
and effective source filter. The fields remain semantically distinct; this
does not upgrade the effective filter into per-frame source identity.

The Settings measurement panels are therefore source-derived as:

- **Linux Wi-Fi receiver RSSI:** Enabled; route/runtime available; Fresh; Ready;
  Eligible · Contributing.
- **ESP32 receiver RSSI:** Enabled; route/runtime available; Fresh; Ready;
  Eligible · Contributing.
- **ESP32 receiver CSI:** Enabled; route/runtime available; Fresh; Ready;
  Not eligible · Not contributing — global mode excludes CSI.

The graph receiver badge logic would classify both receivers as
**Connected · fresh**. This is a UI-derived badge, not a backend receiver
heartbeat. The per-receiver API `contributing` flag is also not per-tick
causality: it is computed from mode selection, technology-level readiness, and
the presence of a connected calibrated row. No API field identifies exactly
which receiver sample was consumed by a specific detection decision.

### Configured emitter/BSSID observations

Both receivers have an enabled RSSI sensing link, but that does not mean both
have observed each configured BSSID. Linux Wi-Fi receiver provides per-BSSID Wi-Fi
observations; the ESP32 receiver's current effective source filter selects
`02:00:00:00:01:04`, and its
frame attribution is not per-BSSID. The Linux Wi-Fi receiver route for two BSSIDs is
administratively disabled per receiver. “No current row” means no matching
sample was in this API snapshot; its UI label is cache-dependent as described
below.

| Configured emitter | BSSID | Linux Wi-Fi receiver RSSI | ESP32 receiver RSSI | ESP32 receiver CSI |
|---|---|---|---|---|
| AP A | `02:00:00:00:01:09` | Disabled for this receiver | No current row | Not attributable per BSSID |
| AP A | `02:00:00:00:01:07` | Disabled for this receiver | No current row | Not attributable per BSSID |
| AP B | `02:00:00:00:01:08` | Fresh; calibrated (~0.41 s) | No current row | Not attributable per BSSID |
| AP B | `02:00:00:00:01:06` | Fresh; calibrated (~0.41 s) | No current row | Not attributable per BSSID |
| AP C | `02:00:00:00:01:03` | Fresh; calibrated (~0.41 s) | No current row | Not attributable per BSSID |
| AP C | `02:00:00:00:01:01` | No current row | No current row | Not attributable per BSSID |
| AP C | `02:00:00:00:01:02` | Fresh; calibrated (~0.41 s) | No current row | Not attributable per BSSID |
| AP D | `02:00:00:00:01:04` | Fresh; calibrated (~0.41 s) | Fresh; calibrated (~0.41 s), effective-source context | Fresh receiver-level CSI (~0.001 s); effective-source context only |
| AP D | `02:00:00:00:01:05` | Fresh; calibrated (~0.41 s) | No current row | Not attributable per BSSID |

The AP labels and BSSIDs in this table are synthetic examples; the route and
freshness findings are preserved. The ESP32 receiver's live CSI row is
receiver-level. The `02:00:00:00:01:04` value shown on that row is the current
metadata-derived effective monitored source, not a source MAC
verified in the CSI frame. The same caution applies to source attribution on
its frame-derived RSSI row.

For the remaining configured AP links, the Overview aggregate is source-derived
as **Live** when at least one receiver route is fresh. An ESP32 receiver route
with no current row
may appear in the route detail as **RSSI Not seen** if the browser has no
matching cache entry. This is exactly where the aggregate and route wording can
coexist; the missing route is not a management-IP failure.

**Emitter management reachability:** Not measured for any configured AP/BSSID.
Topology access points contain names, locations, and BSSIDs, not management
addresses. Observed RF data must not be presented as AP management-IP
reachability, and a missing RF row must not be presented as proof that an AP is
unreachable.

## 3. Confirmed defects and root causes

1. **A BSSID aggregate can say “Live” while one of its receiver routes says
   “Not seen.”** This is a real aggregation/provenance defect, not necessarily
   contradictory RF evidence. `configuredBssidInventory()` chooses the
   aggregate status by priority, so any live route makes the BSSID aggregate
   Live. It then includes details for every receiver route, but `routeDetail()`
   prints only the technology and state, not the receiver name
   (`ravenscope/web/index.html:6125-6136, 6500-6528`). The latest snapshot
   still has mixed route evidence: some AP links are fresh on Linux Wi-Fi
   receiver but have no ESP32 receiver row, while the synthetic BSSID
   `02:00:00:00:01:04` is fresh on both receivers. In the earlier 16:43 capture,
   that link was fresh only on the ESP32 receiver. Route coverage changed
   between captures; the aggregate hides which
   receiver supplied “Live.”

2. **“Not reachable” is not backed by a reachability check in the emitter
   path.** The BSSID route UI stores a local browser timestamp and
   `everCalibrated` bit. When there is no matching measurement row and the
   cached last-seen age exceeds its 30-second grace period, the route is called
   “Not reachable” if it was ever calibrated; otherwise “Not seen”
   (`ravenscope/web/index.html:5951-5985, 6091-6123`). The receiver
   graph path uses a `connected === false` sample/health flag for “not
   reachable” (`ravenscope/web/index.html:2760-2766`). Neither is an AP
   management-IP probe. Separately, a receiver badge maps ESP metadata
   `unavailable` or `error` to “Not reachable,” although unavailable can also
   mean not configured. The current poller reports invalid responses through
   `last_error` while metadata status is stale/unavailable
   (`ravenscope/web/index.html:2203-2208`,
   `ravenscope/receiver_metadata.py:268-329`).

3. **The backend collapses stale samples into “cached” in the receiver
   summary.** `_receiver_measurement_statuses()` reports `cached` whenever
   there is a connected row and no fresh row, before it checks whether rows
   are stale (`ravenscope/engine.py:1733-1752`). The raw measurement can
   correctly say `stale` while `receivers[].measurements[tech].freshness`
   says `cached`.

4. **The backend `contributing` flag does not itself prove a fresh sample was
   consumed.** Its per-receiver calculation checks for a connected calibrated
   row, but does not check `fresh_rows` (`ravenscope/engine.py:1733-1738,
   1780-1817`). A receiver can therefore be labelled “Contributing” from a
   stale calibrated row when technology-level health remains ready due to
   other inputs. This is a code-level defect; the current snapshot is fresh and
   does not demonstrate it live.

5. **Receiver connectivity is duplicated and inferred from measurement
   evidence.** The frontend’s singular receiver badge treats any fresh row as
   “Connected · fresh,” and treats metadata unavailability as “Not reachable.”
   That is a lossy summary when RSSI, CSI, and metadata have different states.
   Settings panels already have independent technology status fields, but
   graph path and emitter summaries recompute status separately.

## 4. Historical symptom disposition

- **ESP32 link “Not reachable” despite fresh metadata/frame RSSI/visible
  signals:** Not reproduced in the post-disconnect capture. ESP32 receiver metadata,
  RSSI, and CSI were all fresh. In the checked path renderer, a matched fresh
  measurement wins and is rendered Live. The old report cannot be assigned a
  single root cause without its contemporaneous snapshot and the exact
  receiver/technology/source row selected by the UI. Fresh metadata and
  receiver-level signal visibility do not prove that the exact displayed
  radio-link row matched the same source/context.
- **“RSSI Live” and “RSSI Not seen” together:** The mechanism is confirmed in
  current code, and mixed per-receiver observations exist in both live
  snapshots. The UI can produce the combination when one receiver's route is
  live and another has no row. The exact “Not seen” text in the user's browser
  remains unverified because its local cache may instead yield “Recently seen”
  or “Not reachable.” This is not evidence that the same receiver both
  measured and failed to measure one sample.

## 5. Proposed unified status model

Keep the dimensions independent and reuse the existing API fields wherever
possible:

| Dimension | Scope and proposed states | Existing authoritative data |
|---|---|---|
| **A. Administration** | Receiver enabled/disabled; technology enabled/disabled; receiver-to-emitter monitoring route enabled/disabled. An emitter's configured/monitored state is not the physical transmitter's power state. | `receivers[].enabled`; `measurements[tech].configured_enabled`; `sensing_links[].configured_enabled`/`receiver_enabled`; `disabled_bssids_by_receiver`. There is no global emitter-enabled property today. |
| **B. Receiver communication** | Communicating, no recent communication, or unknown/unavailable, with evidence labeled by transport (Linux capture, ESP32 UDP, metadata HTTP). Never infer this from the global sensing mode. | Existing sensor/receiver health and sample timestamps; ESP metadata poll status. Do not turn missing data for a disabled technology into receiver disconnection. |
| **C. Metadata freshness** | Fresh, stale, unavailable, or not applicable. Keep metadata endpoint status independent from UDP. | `receivers[].metadata.status`, age/last-success/error, and `sensing_links[]` metadata fields. |
| **D. Radio-link measurement** | Fresh, stale, no measurement observed, unavailable, or disabled, at receiver + technology + emitter/source scope. Do not use “reachable” for an unobserved RF path. | `sensing_measurements[]` timestamps/freshness plus route configuration and source-context fields. |
| **E. Calibration** | Not calibrated, calibrating, calibrated, restoration pending, blocked/incompatible, or not applicable. Stored calibration and current sample freshness must remain separate. | `calibration_paths[]`, current row `calibrated`, calibration diagnostics/errors, and migration/restore status. |
| **F. Detection participation** | Eligible or not eligible with reason; separately, currently feeding the detection update or not feeding it with reason. | Existing per-technology config, mode, health, and measurement fields. The current `contributing` flag needs stricter semantics or a more cautious label. |

**Implementation clarification:** The engine does not expose which individual
radio-link value wins or changes the final score aggregation. The implementation
therefore makes the legacy `contributing` flag require a fresh calibrated input
on an advancing update for an active, ready technology, and labels this as
active-update input readiness. It does not claim per-route final-score
inclusion.

Eligibility should remain a structural decision: supported, administratively
enabled, route available, and included by global mode. Freshness/calibration
readiness then determine whether an eligible technology can feed a current
decision. Global mode is not a connectivity state.

For ESP32 receiver, preserve all four source/association concepts as separate fields:
configured Wi-Fi BSSID, connected BSSID, persisted filter MAC, and effective
filter MAC. Keep ADR-018 source attribution receiver-level unless runtime
metadata establishes only an effective monitored source; never infer
per-frame identity.

## 6. Proposed labels and aggregation

- **Receiver:** Show administration separately from telemetry, e.g.
  `Enabled` plus `RSSI fresh` / `CSI stale`. For ESP32, show
  `UDP fresh · metadata stale` rather than one ambiguous Connected badge.
  Use `Unknown` when the evidence does not establish a transport state.
- **Emitter:** Use `Observed by 1 of 2 enabled receiver routes` or
  `No current observations`; expand to named receiver/technology rows. Never
  label a configured AP/BSSID “Not reachable” without an explicit management
  reachability measurement.
- **Radio link:** `RSSI · Fresh`, `CSI · Stale`, `No sample observed`,
  `Disabled`, or `Unavailable`, with receiver, source scope, and age available
  in details.
- **Measurement technology:** A concise sequence such as
  `Enabled · Fresh · Calibrated · Eligible · Fresh calibrated input on active
  update`, or `Enabled · Fresh · Calibrated · Excluded by global mode`. Do not
  imply that this input won final score aggregation; the engine does not expose
  that per-route fact.

Aggregate an emitter from its individual receiver routes, not the reverse:

1. Count fresh routes among enabled, supported routes and state the
   numerator/denominator (for example, “fresh on 1 of 2”).
2. Keep stale, never-observed, unavailable, and disabled routes individually
   visible. Exclude disabled/unsupported routes from the enabled-route
   denominator but show their administrative state.
3. If no enabled route is fresh, summarize “No current observations” and
   preserve stale/never-observed detail. Do not infer AP reachability.
4. Do not aggregate ESP32 receiver-level CSI into an AP-specific observation.
   Show its current effective-source context with the ADR-018 caveat.

Technical context (sample age, transport, source-context ID, channel,
calibration compatibility, and detailed reasons) should remain available in
expanded details/tooltips rather than being flattened into the primary label.

## 7. Backend and frontend changes required

**Backend**

- Centralize status derivation for receiver, receiver/technology, and
  receiver/technology/emitter routes; make the UI consume those facts rather
  than recomputing status with different precedence rules.
- Correct stale-vs-cached precedence and make `contributing` require fresh
  calibrated input during an advancing update for an active, ready technology.
  Because per-route final-score inclusion is not exposed, describe this as
  active-update input readiness rather than actual contribution to the final
  score.
- Preserve independent administration and transport evidence. Do not add an
  AP reachability probe or persistent duplicate state as part of this status
  work.
- Keep source attribution and radio-context identifiers attached to ESP32
  rows; do not change sensing or calibration algorithms.

**Frontend**

- Remove or reduce the competing `receiverRuntimeStatus`,
  `receiverPathEntries`, and BSSID status derivations once canonical API facts
  exist.
- Include receiver and technology names in every route detail; make aggregate
  labels explicitly report coverage rather than silently inheriting one
  route's “Live.”
- Replace “Not reachable” with a measurement-observation label unless a
  separate, actual management reachability check is represented.
- Keep browser-local last-seen history as supplemental history, not as
  authoritative current reachability or detection status.
- Continue showing independent receiver, emitter-route, and measurement
  switches; do not conflate enabled receiver, enabled route, and global mode.

## 8. Proposed regression tests

1. Enabled receiver with fresh measurements reports fresh and eligible;
   active-update input readiness requires fresh calibrated input during an
   advancing update, without claiming per-route final-score inclusion.
2. Enabled receiver with all technologies disabled remains administratively
   enabled and is not shown disconnected.
3. Disabled receiver with retained historical measurements is Disabled and
   cannot contribute; history is not presented as current communication.
4. ESP32 fresh UDP with stale metadata shows UDP fresh and metadata stale
   independently; source attribution is guarded.
5. ESP32 fresh metadata with stale UDP shows metadata fresh and measurement
   stale independently.
6. RSSI fresh while CSI is stale produces separate technology states.
7. CSI fresh while RSSI is disabled does not make RSSI enabled or misstate
   receiver connectivity.
8. Calibrating receiver with fresh samples shows Fresh + Calibrating, not
   disconnected.
9. Calibrated technology excluded by global mode is not eligible/contributing
   and explains the mode exclusion.
10. Emitter observed by multiple receivers shows named per-receiver states and
    a coverage aggregate without hiding mixed freshness.
11. Emitter observed by only one of several receivers reports partial
    observation, not global reachability.
12. Disabled emitter-monitoring route remains Disabled even if the physical
    transmitter is still emitting; it is not treated as transmitter shutdown.
13. An unreachable management IP (where an explicit probe exists) plus fresh
    RF data keeps management and RF states separate. The current app has no AP
    management probe, so this scenario must not invent one.
14. Unknown/receiver-level ADR-018 source attribution never becomes
    per-frame emitter identity.
15. Receiver reconnection transitions communication and measurement freshness
    without changing administration or calibration records.
16. One live route plus one no-sample route aggregates as partial coverage,
    names both receivers, and never renders an unlabeled “Live · Not seen”
    pair. Browser-cache history cannot manufacture “Not reachable.”

## 9. Recommended implementation sequence

1. Review and approve the status semantics and labels in this investigation.
2. Add backend unit tests for the independent dimensions and the defects above,
   including mixed receiver routes and stale calibrated rows.
3. Implement one canonical derived status view using existing configuration,
   health, measurement, metadata, and calibration sources; do not change
   sensing algorithms or persist duplicate status.
4. Update frontend status consumers and route aggregation to use that view,
   retaining technical detail and removing reachability claims unsupported by
   an actual probe.
5. Run backend and frontend regression suites, then perform read-only live
   validation on Linux Wi-Fi receiver and ESP32 receiver, including mixed receiver routes and
   reconnection.
6. Stop for user review/acceptance. Phase 3.2 remains out of scope until
   separately authorized.
