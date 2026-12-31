# Phase 3.2 — Receivers & Emitters information architecture proposal

**Status:** The visual design and Phase 3.2.1 implementation are approved.
Phase 3.2.1 and its corrective fixes were deployed locally, visually accepted,
investigated, and closed on 2026-12-30. The user found no need for further
corrective implementation. The action-based fixture checklist below was not
run against production. Phase 3.2.2 (navigation and common receiver cards) was
implemented, controlled-local verified, and user-accepted on 2026-12-30.
Phase 3.2.3 (emitter cards and BSSID details) was user-accepted on 2026-12-30
after automated and isolated Firefox checks. It is not deployed. The accepted
scope has no emitter-card content overflow at 390px; the existing Settings
`.tab-nav` may scroll horizontally and is a separate follow-up, not a blocker
or a change in this phase. Phase 3.2.4 is published and not deployed. Phase
3.2.5 was reviewed and user-accepted on 2026-12-31, then published via merged
PR #11; it is not deployed. Phases 3.2.6 and 3.3–3.4 have not started. See the
acceptance and validation record in
[`ui-ux-roadmap.md`](ui-ux-roadmap.md).

**Scope:** Reorganize information inside **Settings → Receivers & Emitters**
and make the smallest backend/API additions needed for independent receiver
and emitter administration. Phase 3.2.1 is implemented and deployed locally;
its completed outcome is recorded in the roadmap. Phase 3.2.2 added frontend
navigation and common receiver cards using existing controls and APIs. Keep the
main Dashboard navigation, other Settings sections, sensing algorithms,
calibration records, history, topology route definitions, firmware, and ADR-018
unchanged.

## 1. Design goals and data rules

- Reduce the long, repeated vertical page to three focused views:
  **Receivers**, **Emitters**, and **Radio links**.
- Show all receiver types with the same summary and status hierarchy. New
  ESP32 receivers add receiver rows/cards, not a new ESP32-only page section.
- Keep administration, measurement configuration, route configuration,
  communication, measurement freshness, calibration, detection eligibility,
  and active-update contribution visibly distinct.
- The global detection mode is not an administrative route gate. Preserve
  Phase 3.1 behavior that healthy configured technologies outside the selected
  mode may remain monitored for diagnostics/fallback.
- Receiver administration, technology preference, emitter administration,
  sensing-link preference, and receiver-specific BSSID preference are
  independent settings. A control must never silently write another setting.
- An enabled emitter may have no permitted or available monitoring receiver;
  that does not make the emitter administratively disabled.
- Keep configured routes visible when they have no samples. A missing sample is
  not proof that a receiver is disabled or unreachable.
- Use the Phase 3.1 canonical route model (`sensing_links`, `sensing_routes`,
  receiver measurements, calibration paths, and metadata). Do not infer
  management-IP reachability from RF or measurement health.
- Keep CSI receiver-level where frames do not provide emitter identity.
  A fresh `effective_filter_mac` may define the current receiver-level source
  context and gate that receiver-level CSI path, but is never per-frame
  attribution to an AP.
- Keep one editable control for each setting. Other views may link to the
  control's canonical location, but must not create a second copy of it.
- Retain RavenScope's dark glass panels, teal active/focus accent, existing
  typography, and status-color language.

## 2. Navigation evaluation

### Recommended: three local tabs

Add a three-item view selector immediately inside the existing **Receivers &
Emitters** Settings tab:

`Receivers | Emitters | Radio links`

These are mutually exclusive views of the same configuration, so tabs are a
better fit than adding three more top-level Dashboard/Settings tabs.

- **Desktop:** horizontal segmented tab row below the existing Settings
  navigation.
- **Tablet:** same three tabs; allow the labels/buttons to wrap if the
  available width is constrained.
- **Mobile:** three equal-width buttons with wrapped labels if needed; no
  horizontal scrolling.
- Default to **Receivers**. Persist the selected local view across refreshes
  without replacing or corrupting existing Settings-tab persistence.
- Keep keyboard tab behavior and visible focus; use ARIA tab/tabpanel
  relationships.
- Preserve open technical disclosures and active edits during live telemetry
  updates; preserve existing autosave behavior.

### Alternatives considered

| Option | Assessment |
|---|---|
| Keep all three sections stacked | Repeats the current long-scroll problem. |
| Put each view in a nested accordion | Hides primary navigation and adds more nesting to an already nested page. |
| Add three top-level Settings tabs | Makes the Settings tab row crowded and elevates receiver-specific views above unrelated Settings categories. |
| Three local tabs | Recommended: focused views, direct switching, and a natural mobile equivalent. |

Use expandable details *within* each view for technical depth, not to replace
the primary view selector.

## 3. Current page inventory and disposition

The inventory covers the current Receivers & Emitters subpanel and its adjacent
Calibration/Diagnostics surfaces where they own related controls.

| Existing section or control | Current contents / behavior | Proposed disposition |
|---|---|---|
| Settings navigation | Detection, Receivers & Emitters, Calibration, Alarms & Integrations, Diagnostics | **Remain directly visible.** Add local three-view navigation only inside Receivers & Emitters. Do not move or rename the other Settings tabs. |
| **Receiver availability** (`#sensor-cards`) | Receiver name/type, primary enable switch, per-supported-technology panels, location, interface or node ID, authorized BSSID count, sensing-link count, and ESP32 operating channel. | **Move to Receivers.** Keep the compact name/type/location/admin summary visible. Put low-frequency details in a receiver disclosure. Include configured receivers even when they have no sensing link; show a clear empty/unconfigured state instead of hiding them. |
| RSSI/CSI measurement toggles | Per-technology configured-enable control; current freshness, calibration, detection eligibility/contribution, signal, blocker, and CSI algorithm/runtime details. | **Remain directly visible** as independent technology rows in each receiver summary. Keep the distinct configured/enabled state and status fields. Do not use the selected global mode to hide a supported receiver technology. |
| CSI algorithm selector | Per-receiver algorithm selection and compatibility note. | **Move to Receivers → Details** for that receiver. Keep one selector; do not duplicate it in Emitters or Radio links. |
| Primary receiver enable switch | For multiple links it controls receiver administration. For one link it displays `receiver.enabled && link.configured_enabled` and its handler may call `/api/receiver` and/or `/api/sensing-link`; zero-link receivers are filtered out of the current receiver-card list. | **Remain in Receivers** as receiver administration only, for zero/one/multiple links alike. Never infer or change a sensing-link preference from this switch. |
| **Advanced Receiver & Emitter Configuration** (`#advanced-sensor-config`) | A closed disclosure containing receiver details, individual sensing links, calibration status, and RSSI emitter routes. | **Remove as one catch-all container** after its contents are placed in the three views. Keep focused disclosures for receiver details and BSSID details rather than nesting all technical information under one disclosure. |
| “Show all technologies (troubleshooting)” | View filter that exposes RSSI and CSI irrespective of the current monitoring filter. | **Remain directly visible** as a view/filter control, labelled as a display filter (not a sensing setting). Keep a single source of state. |
| “One pane per receiver” (`#receiver-list`) | Repeats receiver identity, location/type, status/metadata, route descriptions, RSSI emitter BSSID toggles, CSI channel candidates, and identity reconciliation. | **Split:** concise facts into Receivers; route configuration into Radio links; BSSID grouping into Emitters. Keep verbose metadata, runtime identity, source-filter diagnostics, and candidate details in receiver disclosures. Keep the identity-confirmation action available only in the receiver detail where it belongs. |
| Individual sensing links (`#radio-method-list`) | The backend has an independent link API, but the current UI renders a link toggle only when that receiver has multiple visible technology links; a one-link row says it is controlled by receiver availability. | **Move to Radio links** as an independent link preference. Render its own control for every configured link, including one-link receivers. |
| Per-path calibration status (`#sensor-calibration-paths`) | Read-only receiver/BSSID/technology calibration state. | **Move to Radio links** as a compact route detail. Keep the full calibration workflow in the existing Calibration Settings tab; use a link to that workflow instead of a second recalibration control. |
| RSSI emitter routes (`#measurement-list`) | One route row per configured AP/BSSID/receiver, with route status; separate receiver-level CSI/RSSI rows and attribution wording. | **Move AP/BSSID RSSI routes to Emitters** under each AP/BSSID; keep receiver-level RSSI/CSI details in Receivers. Radio links may show only a non-editable receiver-level CSI reference outside AP columns. Avoid a second parallel route list. |
| **Emitter & receiver measurements** (`#links`) | AP groups, BSSID aggregate state, per-receiver route detail, normalized RSSI/CSI gauges, receiver-level RSSI/CSI details, ESP32 receiver metadata, and an ESP32-specific heading. | **Split by meaning:** AP and BSSID facts/gauges into Emitters; receiver-specific technology and score summaries into Receivers; relationship/path state into Radio links. Remove the standalone ESP32-specific presentation only after all its information is available in the generic receiver view. |
| BSSID aggregate/detail | Aggregate “observed by N of M enabled routes,” per-route status, AP location, and RSSI motion gauge. | **Move to Emitters.** Keep the aggregate as a summary, but make per-receiver route facts available in expanded BSSID details. Never let the aggregate replace a stale/no-sample route's individual status. |
| Receiver-level CSI and RSSI row | ESP32 receiver status, channel, metadata freshness, selected-source context, physical frame RSSI, and normalized gauges. | **Move to Receivers** as ordinary technology rows. Keep CSI explicitly receiver-level and the configured source explicitly “not per-frame identity.” |
| CSI on-channel candidates | Read-only channel-match list with a warning that matching does not identify a CSI-frame emitter. | **Move to Receiver → CSI details.** Keep the caveat adjacent to the candidates. Do not place candidates in an AP's observed-route list. |
| Per-receiver BSSID controls | Existing persisted receiver/BSSID RSSI preference and `/api/bssid` control. The current API targets configured Linux RSSI receivers; ESP32 has no independent BSSID toggle and CSI is receiver-level. | **Move to the Radio links view** as the one canonical editable location. Emitters may link to that route row but must not duplicate the switch. Preserve receiver-specific scope and retain the preference while its link or RSSI technology is off. |
| `Recalibrate pair` and `Recalibrate all` | Existing calibration buttons and status in Settings → Calibration. | **Remain in Calibration.** Link to the relevant pair from route detail if useful; do not duplicate reset buttons in the three views. |
| Persistence/identity/low-level diagnostics | Runtime identity details, transport, source metadata, persistence reason, API incompatibility, and diagnostic messages. | Short useful states remain in the relevant summary. Keep detailed material **expandable**; consider moving only verbose/raw diagnostics to the existing Diagnostics tab in a later phase. Do not remove access during Phase 3.2. |
| Topology/API error messages | Configuration and control errors. | **Remain visible** as an inline page/view alert with `role=status` or `role=alert`; don't bury an error inside a collapsed disclosure. |
| Control authorization dialog | Shared unlock flow for protected writes. | **Remain unchanged** and shared by all views. |

### Control ownership (no duplicate editable settings)

| Setting/action | Single canonical location in the proposal |
|---|---|
| Receiver administrative enablement | Receivers summary |
| RSSI and CSI configured-enable controls | Each receiver's technology rows in Receivers |
| AP/emitter administrative enablement | One control on the AP card in Emitters |
| CSI algorithm | Receiver → Details |
| Independent sensing-link configured state | Radio links; separate from receiver administration for every link count |
| Receiver-specific BSSID enablement | Radio links, on that receiver/BSSID route |
| Runtime identity reconciliation | Receiver → Details |
| Pair/global recalibration | Existing Settings → Calibration |
| Show all technologies | Shared display-filter area; not duplicated as a setting |

### Current implementation findings

The following are source findings, not live-system observations:

- `ravenscope/topology.py` validates AP identity/name/location/BSSIDs but has no
  AP administrative `enabled` field. `save_topology()` persists sensing-link
  `enabled` values, not AP administration.
- `ravenscope/engine.py::_configured_access_points()` exposes configured AP
  identity and BSSIDs only. The current AP/BSSID `enabled` summary is computed
  in `ravenscope/web/index.html::configuredBssidInventory()` from whether any
  route is effectively enabled. It is therefore not an AP preference. The
  current renderer also filters inventory to AP/BSSID entries with visible
  routes, so an AP with no active route is not a durable admin card.
- Receiver administration already has an independent backend state:
  `/api/receiver` calls `set_receiver_enabled()`, persisted by
  `ReceiverSettingsStore` in `receiver-settings.json`. The setter does not
  edit `sensing_links`.
- Link administration is separately persisted in topology YAML by
  `/api/sensing-link` → `set_sensing_link_enabled()`. The API is independent;
  the UI is not consistently independent. For one link, the card checkbox is
  the conjunction of receiver and link state and `saveSensorAvailability()`
  may call one or both APIs. A link's own control is rendered only when the
  receiver has multiple visible links. A configured receiver with no link is
  excluded from the current cards and its administrative control is disabled.
- RSSI/CSI processing preferences are persisted separately by
  `/api/receiver-measurements` in the sensing-settings store. Per-receiver
  BSSID RSSI preferences are persisted separately by `/api/bssid` in
  `bssid-settings.json`. These are additional gates, not synonyms for
  receiver or sensing-link administration.
- `engine.py::_configured_sensing_routes()` already exposes the conjunctive
  receiver, measurement, link, and BSSID state for RSSI route rows. It has no
  emitter-administration gate, and its current `disabled` status does not
  identify which preference is off.
- Linux capture receives the AP inventory through
  `topology_capture_allowlist()` and `LinuxBackend.set_access_point_inventory()`.
  The configured inventory and effective enabled inventory will need to be
  separated so a disabled AP remains listed/configured while its live RSSI
  paths are suspended.
- The current source also has a BSSID-preference retention hazard to cover:
  `_apply_topology_config()` rebuilds in-memory disabled-BSSID paths using
  currently configured RSSI receiver IDs, which depend on enabled links and
  measurement preferences. The sidecar is not deleted there, but a link or
  technology off/on cycle in one process may lose its in-memory preference.
  Phase 3.2.1 must retain those preferences independently of effective route
  availability and add a regression test.
- Two existing sidecar readers also collapse malformed/unreadable state to an
  empty disabled set: `ReceiverSettingsStore.load()` and
  `BssidSettingsStore.load_by_receiver()`. A missing legacy file may retain the
  current all-enabled default, but a present invalid file must not silently
  erase knowledge of previously disabled receivers/BSSID routes. Phase 3.2.1
  must distinguish not-yet-created from invalid/unreadable, expose an admin
  state error, and fail closed for the affected gate until explicit repair.

### Approved independent enablement and effective route model

Administrative and configured preferences remain separately stored:

| Layer | Existing or proposed source of truth | Meaning |
|---|---|---|
| Receiver administration | Existing `ReceiverSettingsStore` | Whether this receiver is administratively permitted to process any configured technology. |
| Measurement technology | Existing sensing-settings receiver measurement flags | Whether this receiver's RSSI and/or CSI processing preference is on. |
| Emitter/AP administration | **New** AP settings sidecar, keyed by stable AP ID | Whether AP-associated paths are administratively permitted. It is independent of receiver and route state. |
| Radio link | Existing topology `sensing_links[].enabled` | Whether this receiver/technology link is configured on. |
| Receiver-specific BSSID route | Existing BSSID settings sidecar | Whether this RSSI receiver/BSSID route is configured on. |

For a configured RSSI receiver/AP BSSID route:

```text
effective_permission =
  receiver_admin_enabled
  AND rssi_preference_enabled
  AND emitter_admin_enabled
  AND sensing_link_configured_enabled
  AND receiver_bssid_preference_enabled
```

For a Linux RSSI route, `effective_permission` is the permission to process
that receiver/BSSID path. For ESP32-derived RSSI, the AP gate applies only when
a fresh, valid `effective_filter_mac` exactly resolves to that configured AP;
the association is effective-source context, not a claim of per-frame identity.
There is no current ESP32-specific per-BSSID preference API; do not invent one
as part of AP administration. The global sensing/detection mode is not an
administrative permission gate: preserve the existing policy that a configured
healthy technology may remain monitored for diagnostics/fallback while not
selected for the current detection decision.

For CSI, receiver administration, CSI preference, and the CSI sensing link are
always separate. The AP gate applies to the receiver-level CSI processing path
only when fresh, valid `effective_filter_mac` identifies a BSSID belonging to a
disabled AP. This suspends that receiver-level path by source context; it does
not turn CSI into an AP/BSSID-attributed route. The receiver and its CSI
preference/link remain enabled and unchanged.

Administrative permission does not assert runtime availability, RF visibility,
sample freshness, calibration readiness, detection eligibility, or active
contribution. AP cards must separately show administration, configured/effective
route counts, receiver availability, and route freshness. An AP with zero
effective/available receivers remains **administratively enabled** if its
admin preference is on.

The API/snapshot should keep the following facts explicit:

- AP rows: `administrative_enabled` (never derived from route counts).
- Route rows: existing configured fields plus `receiver_enabled`,
  `measurement_enabled`, `emitter_enabled` when applicable,
  `bssid_enabled` when applicable, `effective_enabled`, and
  `disabled_by` for stored-off technology/link/BSSID preferences and
  `suspended_by` for receiver/emitter administrative gates.
- Keep existing `enabled` compatibility semantics as the effective permission
  alias until all consumers are migrated.
- Status distinctions: no matrix row means **unconfigured**; a technology,
  link, or BSSID preference off is **disabled**; an otherwise configured path
  blocked by receiver/emitter administration is **suspended** with an explicit
  `suspended_by`; an allowed path with no data is **no sample observed**;
  fresh/stale/cached/unavailable describe observations only.

### Implemented persistence and API change

The smallest safe persistence change is a separate, atomic AP settings
sidecar, not an `enabled` field in topology YAML. This avoids rewriting route
definitions or triggering topology reload behavior merely to change AP
administration:

```json
{
  "version": 1,
  "disabled_access_points": ["stable-ap-id"]
}
```

The new `AccessPointSettingsStore` and CLI path default to
`~/.config/ravenscope/access-point-settings.json`. Key state by the existing
stable `access_points[].id`; do not key by display name or BSSID. Keep disabled
IDs that are temporarily absent from topology so re-adding the same ID restores
its preference. A newly configured ID defaults enabled. A missing sidecar on
upgrade means all APs default enabled; this is safe because no previous
AP-global preference existed and all existing receiver, technology, link, and
BSSID preferences remain independent gates. A malformed/unsupported sidecar
must report an admin-state error and fail closed for AP-bound paths, not
silently become an empty/all-enabled set.

The protected `POST /api/access-point` accepts exactly
`{"access_point_id": string, "enabled": boolean}`. It validates a configured
AP ID, persists the AP preference, updates the runtime effective inventory and
snapshot, then broadcasts normal status. It must not rewrite topology, call
the receiver/link/BSSID setters, or delete any calibration/history. APs stay in
the configured inventory when disabled; only the active capture/processing
inventory is gated. Load the sidecar before the first capture sample and apply
the enabled inventory to every Linux backend before its first read, so a
previously disabled AP is never briefly treated as active at startup. Apply
state and runtime inventory under the engine's control/config synchronization;
do not publish a successful snapshot if persistence or inventory application
failed. If application fails after persistence, roll back to the prior
persisted/runtime state or remain safely suspended and surface the error.

### CSI and source-resolution rules

- Linux RSSI: exclude disabled AP BSSIDs from that receiver's effective
  capture/processing inventory; keep them in configured routes and Settings.
- ESP32 RSSI: apply AP administration only for a fresh, valid, exact
  `effective_filter_mac` match. Do not use `connected_ap`, persisted
  `filter_mac`, configured association, or channel matching as a substitute.
- ESP32 CSI: keep a receiver-level display and route. If fresh, valid
  `effective_filter_mac` maps to a disabled AP, suspend that receiver's CSI
  processor input at RavenScope's processing boundary. Do not alter firmware,
  ADR-018, receiver admin, CSI preference, link preference, or calibration
  records. The API must say `suspended_by: ["emitter"]` and explain that the
  gate used effective-source context, not per-frame identity.
- `CsiBackend.set_node_configurations()` excludes `csi_enabled`,
  `rssi_enabled`, and `processing_suspended` from its calibration-policy
  comparison. A processing-gate transition marks the prior sample stale but
  retains compatible calibration; static and dynamic identity paths use this
  runtime hook without changing the persisted CSI preference.
- `effective_filter_mac` missing/unfiltered, invalid, unresolved to the AP
  inventory, stale/unavailable, or in a metadata transition cannot safely
  identify an AP. Do not infer identity from the associated Wi-Fi BSSID or
  persisted/configured source filter. Such CSI remains receiver-level and is
  not represented as an AP route; show “emitter scope unknown” so the UI does
  not claim that a particular AP was suppressed. If the last *fresh effective*
  source was a disabled AP and metadata becomes stale/transition-pending, keep
  that receiver-level CSI suspended until fresh effective metadata confirms a
  different context. If no such verified context exists, source-specific
  suspension cannot be guaranteed with current telemetry; a requirement to
  identify/block individual frames would require a separately approved
  protocol change, outside this phase.
- A fresh configured/effective mismatch is resolved only from
  `effective_filter_mac` for gating. Keep mismatch and metadata-freshness
  visible. A persisted filter naming a disabled AP must not suppress a
  receiver whose fresh effective filter resolves elsewhere.
- CSI records remain receiver-level in presentation and route identity even
  when their calibration/source context includes a verified effective filter.
  Channel candidates and associated APs are never attribution.

### Calibration, history, Overview, and migration guarantees

- AP/receiver admin switches change only their own preference. They must not
  call BSSID/link/technology setters as a side effect. Keep saved calibration
  records in the sensing-settings store; retain compatible context on
  suspension, and restore/reuse it when gates reopen. Freshness still has to
  return before a path contributes. No reset/recalibration is implicit.
- Do not modify SQLite history or retention. Stop writing new measurements for
  effectively suspended paths, but keep old samples queryable. A currently
  disabled/suspended route may be inactive in the live overlay while its
  historical series remains selectable/visible through the existing inactive
  path affordance.
- Overview's current live radar must not render a disabled AP as a current
  monitored emitter. An enabled AP with no fresh route is not shown as
  reachable; it may be reported as enabled/no sample in Settings. CSI stays a
  receiver target, never an AP target. Do not expand or redesign the radar
  feature here; Phase 3.3 remains unstarted.
- Existing identities and topology routes are not migrated or regenerated.
  Existing receiver-disabled IDs, technology flags, sensing-link YAML, and
  receiver/BSSID disabled preferences remain as-is. The legacy AP aggregate
  was derived from route state, so it is not a recoverable AP-admin preference:
  do not infer AP-disabled from an AP with zero active routes. On upgrade,
  initialize AP administration enabled while retaining every old route gate;
  this must not make any previously disabled route effective.
- Preserve the current explicit receiver-measurement migration-pending/error
  state; do not resolve ambiguous legacy RSSI/CSI choices by enabling one.
  Preserve missing sensing-link `enabled` legacy default semantics (currently
  defaults to true) and test them. Do not create duplicate routes.
- Retain receiver/BSSID preferences in memory even while their technology or
  sensing link is off; do not prune or rewrite them based on effective-route
  availability. This corrects the retention hazard above without changing the
  persisted preference format.

## 4. Proposed information architecture

### A. Receivers

One consistent card per configured receiver, regardless of hardware type.

**Always visible**

- Friendly name, receiver type, and location.
- One receiver administrative state/control, independent of link count and
  still available with zero configured links.
- Communication status and transport, clearly separate from freshness.
- Supported RSSI/CSI technologies, each with its own configured-enable control.
  Keep those preferences visible and editable when the receiver is
  administratively disabled.
- Per-technology freshness, calibration readiness, eligibility, and—when
  reported—active-update contribution. Do not claim per-route final-score
  inclusion when the API does not expose it.
- A short monitored-emitter summary: unique AP/BSSID coverage for RSSI; a
  receiver-level label for CSI.

**Expandable receiver details**

- Receiver ID/interface or ESP32 node identity and reconciliation action.
- Metadata age/freshness, configured/persisted/effective source, channel, and
  transition/mismatch details.
- Detailed BSSID path list and eligibility/reason.
- CSI algorithm options and compatibility information.
- CSI on-channel candidates, always labelled as candidates rather than frame
  attribution.
- Configured sensing-link preferences, with a link to the Radio links view as
  their single editable location.
- Low-level communication and persistence diagnostics.

All supported technologies stay visible even if the global sensing mode does
not currently use them. Unsupported/API-incompatible capabilities remain
explicitly unavailable, not silently omitted. Disabled receivers remain
visible and accessible in Settings.

### B. Emitters

One top-level card per configured AP, including disabled APs and APs with no
configured monitoring routes; expand to individual BSSIDs. Do not repeat the AP
once per receiver or technology.

**AP summary**

- Friendly name and configured installation location.
- One persistent AP administrative switch. It is independent of receivers,
  route/link settings, and BSSID preferences.
- Distinct summary fields, for example:
  `Admin enabled · 2 configured routes · 1 permitted · 1 receiver available ·
  1 fresh · 1 no sample`.
- An enabled AP with no route/receiver says `Admin enabled · Not currently
  monitored`, not disabled, unreachable, or down.
- Receiver names and available AP-associated technologies (currently RSSI
  routes); route freshness is per receiver/BSSID.
- Keep disabled AP cards and route details visible. Disabling hides/suspends
  live monitoring, not the configured AP or its control.
- Do not call the AP “reachable” or “unreachable” from RF samples. The UI has no
  management-IP probe.

**Expanded BSSID details**

- BSSID, band/channel metadata when configured, and each receiver's RSSI route
  as a separate row.
- Separate configured state from observed status: `Configured: on` is not the
  same as `Fresh`; `No sample observed` is not the same as `Disabled`.
- Show independent receiver, technology, AP, sensing-link, and BSSID preference
  facts, plus the effective suspension reason.
- Route detail includes receiver, measurement, freshness, communication,
  calibration, eligibility, and a clear blocker when available.
- Per-receiver BSSID enablement is read-only here with an **Edit in Radio
  links** action to the canonical control.
- AP-wide CSI attribution is never shown. A short note may say that CSI is
  receiver-level and not attributed to this AP.

### C. Radio links

Use a compact relationship matrix on wide screens and an equivalent grouped
list on smaller screens.

**Desktop matrix**

- Rows: receivers.
- Columns: configured APs (one column per AP, not per BSSID).
- A missing receiver/AP relationship is **Unconfigured**, not an empty/unknown
  status. A configured relationship shows **Disabled** for a stored link or
  BSSID preference off, **Suspended** for receiver/technology/emitter gates,
  or **No sample observed**, **Fresh**, **Stale**, **Cached**, or **Unavailable**
  for an effectively permitted route's observation state.
- Cell summary shows configured/permitted/available/fresh counts and a
  suspension reason; expand to see BSSID-level route states and the one
  canonical link/BSSID control.
- A separate, non-editable receiver-level CSI reference may sit beside the
  receiver row or outside the AP columns. Never put CSI in an AP cell or imply
  that a channel candidate is emitter attribution.
- Show configured paths even with no current observation. If an observation
  lacks a configured route, show it separately as an unconfigured observation;
  do not silently join it to the nearest AP.

**Additional receivers**

An added receiver creates another receiver row/card with the same route fields.
There is no ESP32-specific table or special section. Validate with at least 10
simulated receivers and additional APs. If AP columns exceed the available
width, fall back to the grouped receiver→emitter list instead of adding
horizontal scrolling.

## 5. Low-fidelity layout mockups

These are text wireframes, not application code. Labels in braces are
illustrative; status values remain live canonical values.

### Desktop (wide viewport)

**Receivers**

```text
┌ Settings: Detection | Receivers & Emitters | Calibration | ... ───────────┐
│ Receivers & Emitters     [ Receivers ] [ Emitters ] [ Radio links ]       │
│ 2 configured receivers · status legend · [All technologies ▾]            │
│ ┌ Receiver card: {friendly name} · {type} · {location} [Receiver: ON] ┐  │
│ │ Communication: {state} · {transport}                                │  │
│ │ RSSI [on]  {Freshness} · {Calibration} · {Eligibility}              │  │
│ │ CSI  [on]  {Freshness} · {Calibration} · {Eligibility}              │  │
│ │ Links: {independent preferences} · Monitors: {AP/BSSID summary}     │  │
│ │ CSI: receiver-level · disabled receiver remains editable             │  │
│ │ [Receiver details ▾]                                                │  │
│ └──────────────────────────────────────────────────────────────────────┘  │
│ ┌ Receiver card: {next receiver; same field order and controls} ────────┐  │
└───────────────────────────────────────────────────────────────────────────┘
```

**Emitters**

```text
┌ Receivers & Emitters     [ Receivers ] [ Emitters ] [ Radio links ]       │
│ [Search AP/BSSID] [Coverage filter ▾]                                     │
│ ┌ {AP name} · {location} · [Admin: ON] · {monitoring summary} ─────────┐ │
│ │ ▸ {BSSID A} · {configured/permitted/available/fresh counts}          │ │
│ │   expanded: {receiver} · RSSI · {link/BSSID pref} · {freshness/cal}  │ │
│ │              {receiver} · RSSI · {configured} · {freshness/calibration}│ │
│ │ ▸ {BSSID B} · {disabled/suspended/no sample/fresh/stale}             │ │
│ │ CSI is receiver-level; no AP-specific CSI attribution.                │ │
│ └───────────────────────────────────────────────────────────────────────┘ │
└───────────────────────────────────────────────────────────────────────────┘
```

**Radio links**

```text
┌ Receivers & Emitters     [ Receivers ] [ Emitters ] [ Radio links ]       │
│                         Link status legend                                │
│ Receiver       Example AP D     Example AP A       Example AP C        │
│ {receiver A}   RSSI {state}        RSSI {state}     RSSI {state}          │
│                ▸ BSSID details     ▸ BSSID details  ▸ BSSID details       │
│ {ESP32 receiver}       RSSI {state}        RSSI {state}     RSSI {state}          │
│                ▸ BSSID details     ▸ BSSID details  ▸ BSSID details       │
│                CSI · receiver-level · {freshness} · {calibration}         │
│ Cells: unconfigured | disabled | suspended | no sample | fresh | stale.  │
│ [Expand route] shows separate gates and the canonical route control.     │
└───────────────────────────────────────────────────────────────────────────┘
```

### Tablet (medium viewport)

```text
┌ Settings navigation (existing) ──────────────────────────────────────────┐
│ Receivers & Emitters                                                     │
│ [ Receivers ] [ Emitters ] [ Radio links ]                               │
│ Receivers: two-column cards when each has room; disabled still visible.  │
│ Emitters: one card per AP; admin separate from monitoring/freshness.      │
│ Radio links: receiver groups; AP/BSSID route rows stack within each.     │
│ No fixed matrix minimum width and no horizontal page/table scrolling.    │
└───────────────────────────────────────────────────────────────────────────┘
```

**Tablet receiver card**

```text
┌ {friendly name} · {type} · {location}       [Receiver admin: Enabled] ┐
│ Communication {state} · {transport}                               │
│ RSSI [on] · {status} · {calibration} · {eligible}                  │
│ CSI  [on] · {status} · {calibration} · {eligible}                  │
│ Links remain separate; monitored emitters {summary} [Details ▾]     │
└────────────────────────────────────────────────────────────────────┘
```

### Mobile (narrow viewport)

```text
┌ Settings: Receivers & Emitters ───────────────────┐
│ [Receivers] [Emitters] [Radio links]              │
│ (three equal buttons; labels wrap; no horizontal scroll)
│ ┌ {one full-width receiver/AP/receiver-link card} ┐
│ │ name · type · location / AP location            │
│ │ receiver/AP admin state (not aggregate-derived)  │
│ │ one technology/route per stacked row            │
│ │ configured/suspended state · freshness · cal     │
│ │ [Details ▾] / [BSSID details ▾]                 │
│ └─────────────────────────────────────────────────┘
└────────────────────────────────────────────────────┘
```

- **Mobile Receivers:** one full-width card per receiver; RSSI and CSI are
  stacked rows. Receiver admin is separate from technology/link preferences.
  Long metadata and algorithm details are collapsed.
- **Mobile Emitters:** one AP card at a time; BSSID disclosures contain
  receiver rows, not a wide table. AP admin, monitoring, availability, and
  freshness stay separate.
- **Mobile Radio links:** one receiver disclosure with stacked emitter/BSSID
  route rows and a separate receiver-level CSI row. Never render the desktop
  matrix with sideways scrolling.

## 6. Responsive behavior

| Target | Receivers | Emitters | Radio links |
|---|---|---|---|
| Desktop, roughly ≥1200 px | Two-column receiver cards when there are multiple cards; details remain within each card. | AP cards in a compact grid; expand BSSIDs vertically. | Matrix only while all columns fit at readable minimum widths; otherwise grouped list. |
| Tablet, roughly 701–1199 px | Two columns only where the card can preserve readable status rows; otherwise one. | One/two AP columns; no multi-column BSSID details. | Receiver-grouped list; avoid a table that requires sideways movement. |
| Mobile, ≤700 px | One column, short summary first, details collapsed. | One AP card per row, BSSID details stacked. | Per-receiver route list with CSI outside AP groups. |

Use `min-width: 0`, wrapping labels, and responsive grid tracks. Test at 320,
375/390, 768, 1024, 1280, and 1440+ CSS pixels with at least 10 simulated
receivers and additional APs/BSSIDs. Ordinary configuration and status
inspection must not require horizontal scrolling. Preserve visible focus,
semantic headings, touch targets, expanded details, and the active edit during
live updates.

## 7. Approved Phase 3.2 sequence

Implement and validate these subphases in order. **Do not automatically begin
the next subphase.** After each subphase, report its changes and evidence, wait
for user review/approval, then proceed only when explicitly authorized. Phase
3.2.1 is accepted and closed; the remaining subphases still require separate
approval.

### 3.2.1 — Independent receiver and emitter enablement

Separate current receiver admin state from one-link presentation and add
persistent AP admin state. Keep the present page layout for this subphase; do
not start the three-tab redesign yet.

**Implementation record — completed, reviewed, and accepted**

1. Add the versioned AP settings sidecar/store and CLI path. Load AP state by
   stable AP ID; preserve unknown IDs for same-ID re-add. Missing legacy store
   means all APs administratively enabled while preserving all existing route
   preferences. Malformed state is reported and fails closed for AP-bound
   paths.
2. Add protected `POST /api/access-point` and
   `SensingEngine.set_access_point_enabled()`. Persist only AP admin state.
   Return AP admin state and per-route gate facts in snapshots. Do not rewrite
   topology or call receiver, technology, link, BSSID, or calibration setters.
3. Centralize effective-route evaluation for
   receiver × technology × emitter × sensing link × receiver/BSSID preference.
   Keep configured fields separate from `effective_enabled`; include
   `suspended_by` and stable status reasons. Preserve the existing `enabled`
   field as a compatibility alias for effective permission while consumers
   migrate.
4. Keep configured AP inventory separate from active Linux RSSI capture and
   processing inventory. Gate ESP32-derived RSSI with a fresh, exact effective
   source match. For CSI, gate receiver-level processing only when the fresh
   effective filter resolves to a disabled AP; do not label CSI as an AP route.
   Hold a previously verified disabled source suspended during stale/transition
   metadata until fresh metadata resolves it. Unknown/unfiltered source stays
   receiver-level with an explicit unknown-scope warning.
5. Replace the current composite one-link receiver checkbox with a receiver
   admin-only control. Show it for zero, one, and multiple links. Render every
   sensing-link preference independently, including a single link. Leave
   RSSI/CSI and BSSID controls independent. In the existing AP summary, add a
   temporary AP-admin switch plus separate monitoring/availability/freshness
   facts; this is a state/control parity step, not the final card redesign.
6. Distinguish absent legacy settings stores from present malformed/unreadable
   stores for receiver, AP, and BSSID administration. Preserve missing-file
   defaults, but expose an error and fail closed for the affected gate on bad
   state; do not replace it with an empty disabled set.
7. Retain disabled BSSID preferences in engine memory even if their RSSI
   technology or sensing link is off. Re-enable must restore the original
   route preference without writing it or enabling another gate.
8. **Implemented:** add regression coverage with fixtures/mocks and isolated
   loopback UDP only; no live settings or physical device configuration is
   changed. Coverage includes persistence and invalid sidecars, independent AP
   controls, explicit-empty Linux deny-all behavior, source-specific CSI
   suspension, calibration/history preservation, source/layout compatibility,
   retained BSSID preferences, and existing regression paths.
9. **Acceptance:** the user completed visual review and accepted Phase 3.2.1
   on 2026-12-30 after the final RSSI investigation. The action-based fixture
   checks in Section 9 were not run against production and are not claimed as
   completed. Do not begin 3.2.2 without separate approval.

**3.2.1 acceptance gate:** receiver admin and AP admin persist independently;
zero/one/multiple-link receivers behave consistently; all five applicable
gates remain unchanged when another is toggled; known disabled effective CSI
source is suspended without changing the CSI preference/link or compatible
calibration; unknown CSI source remains receiver-level and is not falsely
attributed; saved calibration and historical graph series remain available; no
existing route is duplicated; automated tests and manual checks pass.

**Corrective review update (2026-12-29; local only):**

- An explicit empty AP inventory now remains distinct from no inventory and
  reaches Linux as deny-all. `LinuxBackend.read()` returns before invoking
  `nmcli`/`iw` when that inventory is empty; malformed live inventories also
  fail closed. Real-backend tests mock command output and verify no command is
  invoked and no unauthorized neighbor sample is produced.
- CSI administrative suspension now keeps validated UDP transport, receiver
  metadata freshness, processed-measurement freshness, and detection eligibility
  separate. It preserves compatible calibration/history, clears only transient
  motion evidence, and checks resumed frame layout before reusing a processor.
  A real loopback UDP backend under a running isolated engine covers repeated
  AP gate cycles, transport timeout while suspended, genuine disconnect after
  resume, and disabled-state restart/resume. Existing source-gate and metadata
  regressions cover stale, invalid, unknown/unfiltered, and changed-context
  inputs; receiver, technology, sensing-link, and BSSID independence regressions
  also remain green.
- Full automated validation passed: `python -m pytest -q` — 276 passed and 52
  subtests; `node --test tests/*.js` — 74 passed; Python compilation and
  `git diff --check` passed.
- Firefox headless source-page render smoke screenshots were captured at
  1440×900 and 390×844. These are offline rendering checks only; the API-backed
  interactive fixture checks in Section 9 were not run. The default Firefox
  profile reported an already-running unresponsive instance; a fresh isolated
  profile was used for screenshots. No WebDriver client/driver was available
  for API-backed interactive automation.

The final corrective code review passed. **At review time (2026-12-29),**
controlled deployment still required separate authorization. Physical-radio
validation and the API-backed fixture checks were not performed as part of that
review. The subsequent controlled deployment and user visual acceptance are
recorded in the roadmap.

### 3.2.2 — Navigation and common receiver cards

Implemented the approved local tabs with Receivers default and persisted
selection. Common Linux/ESP32 receiver cards keep disabled and zero-link
receivers visible. Telemetry refresh preserves card identity/order, disclosure
expansion, active edits, and keyboard focus while using the existing autosave
controls. User acceptance and validation are recorded in the roadmap.

### 3.2.3 — Emitter cards and BSSID details

Implemented locally. Emitters use one compact card per configured AP, including
configured APs with zero routes. AP administration, BSSID route coverage,
receiver availability/communication, and measurement freshness remain distinct.
Each BSSID expands to receiver-specific route details, including retained route
preferences when its AP is disabled. Route-control links lead to the existing
canonical receiver preference; no duplicate editable BSSID control was added,
and the duplicate flat emitter route list was removed. Expanded details and
focused AP controls survive telemetry refresh.

Receiver-level ESP32 CSI remains outside AP cards and is not assigned to an AP
using source or channel context. Receiver-level CSI-gap and per-BSSID
RSSI-provenance investigations remain separate follow-ups and are out of scope
here.

Review correction: each BSSID summary now visibly advertises its native
expand/collapse disclosure and shows configured, preference-permitted, effective
enabled, observed, fresh, and no-sample route counts separately. Expanded route
rows show eligibility, contribution, gate state, and source-attribution context;
receiver-level CSI is explicitly not attributed to the BSSID. Configured
band/channel and available frequency are visible beside a friendly BSSID label.
The counts use live `/api/state` route/sample fields, not signal-history data:
configured is one route fact per receiver/BSSID; preference-permitted requires
the measurement, sensing-link, and BSSID preference gates on; effective-enabled
uses `effective_enabled`; observed requires a matching sample record on an
effective-enabled route; fresh uses the route's `fresh` status; eligible and
contributing use their separate route API flags. Hybrid mode does not make a
missing RSSI/CSI sample fresh.

A synthetic route pattern showed one fresh Linux Wi-Fi RSSI route and no sample
on two ESP32 RSSI routes; all three were configured, preference-permitted, and
effectively enabled, with all three eligible and only the sampled route
contributing. This is a UI behavior example, not an assertion about a live
AP/BSSID. No backend or sensing-model changes were made.

Validation passed: 276 Python tests and 52 subtests, 95 JavaScript tests,
`python -m compileall -q ravenscope`, and `git diff --check`. An isolated
headless Firefox fixture at 320, 375, 390, 768, 1024, 1280, and 1440 px reported
no page-level or emitter-card content overflow, independently toggled and
retained multiple BSSID disclosures in order, preserved focus, and verified the
one-fresh-of-three route pattern and receiver-level CSI separation.
Configuration writes were mocked; no live settings were changed. The user
accepted the emitter-card scope
on 2026-12-30; this phase is not deployed. The existing `.tab-nav` horizontal
scroll at 390px is recorded as a separate follow-up. The Phase 3.2.4 local
implementation and review gate are recorded next.

### 3.2.4 — Radio-link matrix and responsive list

**Status:** Published via merged [PR #9](https://github.com/itdove/raven-scope/pull/9);
it is not deployed. Phase 3.2.5 is separately implemented locally as described
below.

The Radio links view now uses a desktop receiver/AP relationship matrix and a
grouped receiver/AP list at smaller widths or when AP columns do not fit. The
default **Current active relationships** scope shows only effectively enabled
routes with a fresh current measurement. The explicit **Show
configured/inactive relationships** scope is for configured, disabled,
no-sample, stale, and historical/inactive inspection; these states are not
styled or labeled as current active routes.

For an ESP32 RSSI relationship, the active source must match the receiver's
current `monitored_source_bssid` / `effective_source_filter.mac`; metadata must
be fresh and not transitioning; the route's radio context must match the
current `radio_link_context_id` / source context. Runtime `radio_channel` /
metadata channel is displayed and, when BSSID channel metadata is present,
must agree. `wifi_bssid`, configured association, and connected AP are
displayed only as separate association context and never select the monitored
source. A different BSSID is inactive even if it has the same SSID. Linux
receivers keep multiple simultaneous fresh RSSI/BSSID relationships; the ESP32
single-current-source rule is not applied to Linux.

The current status/topology data schema does not expose SSID. The UI shows SSID
only if the snapshot explicitly contains it and otherwise says **not reported**;
it never substitutes an AP label or association network name. There is no
manual channel control. CSI remains receiver-level and is not attributed to
the current BSSID at frame level; source/channel context is explanatory only.

Receiver and emitter selection, technology/state filters, BSSID details, and
unassigned RSSI observations are presentation-only. Configured-link,
administrative, preference/effective route, freshness, eligibility, contribution,
communication, calibration, and source facts remain separate. Existing
sensing-link and receiver/BSSID controls remain canonical and are reached from
route inspection rather than duplicated. Receiver/emitter selection and open
native disclosures survive telemetry refresh while route identity is stable.
Observations with no configured RSSI route remain in a separate unassigned
section instead of being joined to an AP by proximity or source context.
There is no matrix horizontal scroller.

**Validation:** `node --test tests/*.js` passed (121 tests); `python -m pytest
-q` passed (279 tests, 55 subtests); `python -m compileall -q ravenscope tests`
and `git diff --check` passed. Isolated headless Firefox checks used 10
simulated receivers, 3 emitters, 6 configured BSSIDs, unassigned RSSI
observations, and receiver-level CSI at 320, 375, 390, 768, 1024, 1280, and
1440 px, plus a 390px ESP32-selected view. The grouped list appeared at the
first five widths and the matrix at both desktop widths. The fixture reported
no page or visible Radio links content overflow, no JavaScript fixture errors,
correct CSI separation, and no configuration-write attempts. It verified that
the default scope exposed three fresh relationships in the mixed fixture and
only the selected ESP32's current relationship in the focused mobile view.

Screenshots and the fixture script remain protected locally and are not part of
this publication.

**Publication hardening:** The implicit CSI UDP bind default is loopback; a
reachable interface must be configured explicitly. Diagnostic capture accepts
only HTTP(S) URLs and validates redirect targets. Signal-history migration uses
parameterized inserts with fixed columns. The requested Bandit categories
B104/B310/B608 now have zero findings; the 51 pre-existing findings in other
categories are unchanged.

**Limitations:** This was synthetic isolated-fixture validation only; no
hardware, live topology, or live settings were changed. The existing
`.tab-nav` horizontal scroll at 390px remains separate and unchanged.

**Publication record:** The sanitized snapshot is in
[PR #9](https://github.com/itdove/raven-scope/pull/9), targeting
`itdove/raven-scope:main`. It merged on 2026-12-31 as
[`fb4dd65`](https://github.com/itdove/raven-scope/commit/fb4dd65b22e261d98a30e483996730553115932b).
Publication does not authorize deployment.

### 3.2.5 — Control migration and redundancy removal

**Status:** Implemented and isolated-validated locally on
`phase-3.2.5-control-migration`; reviewed and user-accepted on 2026-12-31.
Published via merged [PR #11](https://github.com/itdove/raven-scope/pull/11);
merge commit `934a174a6a10ea081a2649d1725cb198204b0d8e`. It is not deployed.
Phase 3.2.6 has not started.

**Canonical owners**

- **Receivers:** receiver administration, supported RSSI/CSI measurement
  preferences, and CSI algorithm. Receiver-card technical details retain
  identity, metadata, route summaries, CSI candidate context, and
  API-authorized identity reconciliation. BSSID and sensing-link navigation
  actions lead to Radio links instead of creating editable copies.
- **Radio links:** sensing-link preferences and one receiver-specific BSSID
  preference per receiver/BSSID. Both responsive route presentations link to
  these controls; they do not embed BSSID preference switches. The shared
  BSSID list remains receiver-specific and keeps receiver, emitter, technology,
  and sensing-link gates independent.
- **Emitters:** AP administration remains the existing canonical control.
  BSSID route details retain per-receiver route identity/status and navigate to
  the canonical Radio links preference.
- **Calibration:** pair/global recalibration actions and per-path calibration
  status remain in this view. The all-technologies troubleshooting filter was
  moved here from Radio links so it still exposes both technology groups
  without changing settings.

The legacy receiver-technical panel is removed after its unique details and
actions move into receiver cards. Duplicate Radio links calibration-status
rendering is removed after the Calibration pair list retains per-path status.
Existing API endpoints, shared authorization, pending state, visible errors,
and write payload ownership are preserved. No backend semantics, sensing,
calibration/history behavior, topology, firmware, ADR-018, Home-Guardian, Phase
3.3, or CSI UDP bind behavior is changed.

**Radio Links readability correction:** The original fixed-layout table had
`width: 100%` and allowed arbitrary wrapping, so its AP and technology columns
were compressed rather than triggering the approved grouped-list fallback.
The matrix now reserves 190px for receiver identity, 205px for each emitter,
and 280px for receiver-level technology state (plus table spacing). It is shown
only at desktop viewports when the measured workspace can fit every currently
visible emitter column at those minima; otherwise the grouped receiver →
emitter list is used. No horizontal scroller was added. BSSID text is preserved
and receives explicit break opportunities only after `:`; each address segment
is kept intact, preventing character-by-character wrapping.

**Long-status correction:** A follow-up screenshot review found that production
relationship labels can be much longer than the original fixture labels. Route
summaries now always stack the exact BSSID/emitter name, relationship label,
route-gate status, measurement status, and disclosure cue on separate rows.
Long labels wrap within their own status row instead of reducing the width
available to the BSSID.

**Validation:** `python -m pytest -q` passed (279 tests, 55 subtests);
`node --test tests/*.js` passed (130 tests); `python -m compileall -q
ravenscope tests` and `git diff --check` passed. Focused tests cover measured
matrix thresholds, many emitters at 1280/1440px, exact BSSID text and colon
breaks, receiver-level technology width, 390px ESP32 list presentation, Linux
multi-link list presentation, long status rows, and overflow.

An isolated headless Firefox fixture used the production Radio links CSS and
matrix sizing/BSSID formatting helpers with 10 synthetic receivers and four
emitters (Orbi RBR50, Orbi Satellite-1, TP-Link EAP650, and Linksys OpenWrt).
It includes the long “not the current monitored BSSID” relationship and
measurement labels. At every tested width the BSSID address stayed on one
readable line, with route state and disclosure cue in separate rows.
At 320/375/390/768/1024/1280px it selected the grouped list; at 1440px it used
the matrix because the measured 1352px workspace fit its 1325px minimum. A
10-emitter automated fixture fell back to the grouped list at both 1280 and
1440px. All seven browser widths reported no page overflow, clipped BSSID
summaries, character-wrapped address segments, overlapping matrix cells, or
fixture errors. Updated screenshots are retained locally as synthetic evidence,
not live device/topology/settings validation or publication artifacts. A
timing-sensitive Python UDP integration test failed once during a full run,
then passed independently and in the subsequent full-suite run. The user
reviewed and accepted Phase 3.2.5 on 2026-12-31. No live or production write
was performed; deployment has not occurred. The separate 390px `.tab-nav`
follow-up remains unchanged.

### 3.2.6 — Integrated deployment and acceptance

Run integrated regression, accessibility, responsiveness, and action-based
manual acceptance. Produce a deployment/rollback plan and obtain explicit
deployment authorization before touching a live instance. Do not include Phase
3.3 work.

## 8. Regression and acceptance test plan

### Navigation and accessibility

- Three local views have correct `tablist`/`tab`/`tabpanel` relationships,
  roving keyboard focus, selected-state announcements, and no duplicate IDs.
- Receivers is the default on first use; changing local tabs persists through
  refresh and does not corrupt existing Settings-tab state.
- View switching does not reset draft controls, graph updates, or Settings-tab
  state; live snapshots update whichever view is mounted without duplicate
  handlers or stale state.
- Expanded receiver/AP/BSSID/link disclosures remain open across telemetry
  updates. Updating telemetry does not replace a focused control, overwrite a
  user's in-progress edit, or trigger an extra save; existing autosave remains
  intact.
- Controls remain keyboard/touch operable; status is not encoded by color alone.

### Receiver summaries and controls

- Linux Wi-Fi and ESP32 receivers use the same card structure; a fixture with
  additional ESP32 receivers adds cards, not ESP32-specific layout.
- Configured receivers with zero, one, or multiple links remain visible.
  Disabled receivers remain accessible in Settings with their technology and
  route preferences unchanged.
- Receiver admin, RSSI/CSI configured-enable, sensing-link state, BSSID state,
  and CSI algorithm remain distinct and each action still calls its existing
  control path.
- Exercise independent receiver × technology × emitter × sensing-link × BSSID
  gate combinations. Toggling one setting never writes or changes another;
  all-on permits monitoring, any applicable off suspends it, and re-enable
  restores unchanged preferences.
- Changing the global sensing mode does not rewrite or suspend unrelated
  configured receiver/emitter/link preferences; healthy non-selected
  technologies remain available for their existing diagnostics/fallback
  behavior.
- An enabled emitter with zero configured/available receivers stays enabled
  and says not currently monitored. Disabling a receiver does not change AP
  admin state; disabling an AP does not change receiver admin state.
- Fresh/stale/cached/unavailable/no-sample states, communication, calibration,
  eligibility, contribution, and metadata freshness remain independent.
- CSI source/candidate details never turn into AP attribution.
- ESP32 source-gate fixtures cover fresh exact known effective filter,
  disabled/enabled AP, stale metadata, transition-pending metadata, invalid
  field, unfiltered source, unknown BSSID, and configured/effective mismatch.
  Only a fresh exact `effective_filter_mac` match can newly apply an AP gate;
  never use `connected_ap`, persisted `filter_mac`, or channel match.
- If a last verified fresh effective source belongs to a disabled AP, stale or
  transitioning metadata keeps that receiver-level CSI path suspended until a
  fresh effective source resolves. With no verified effective source, show
  unknown scope and make no emitter-specific attribution claim.
- Identity reconciliation remains available only when the API says it is.

### Emitter and route relationships

- Each AP appears once; all configured BSSIDs remain reachable by expansion.
- AP administration, configured/effective route counts, receiver availability,
  and freshness are separate. AP cards remain present when disabled or without
  active receiver routes.
- Each receiver/BSSID route retains receiver identity and independent state;
  aggregate coverage never hides a no-sample or stale route.
- Matrix cells distinguish unconfigured, technology/link/BSSID-disabled,
  receiver/emitter-suspended (with gate reason), no sample observed, fresh,
  stale, cached, and unavailable.
- Configured-on with no sample is not shown as disabled; administrative
  suspension is not shown as RF unavailability; RF sample state is never called
  management reachability.
- CSI stays a receiver-level row/card, including when its configured source
  matches an AP or channel.
- An observation without a configured route is not silently assigned to an AP.
- AP disable leaves receiver/link/BSSID/technology preferences unchanged and
  leaves calibration/history rows intact. Re-enable restores paths without
  implicit recalibration or route creation.
- Historical signal series remain queryable/selectable when their current
  route is disabled/suspended; current live radar excludes administratively
  disabled emitters without labelling them unreachable. CSI stays a
  receiver-level radar target.

### Responsive and regression coverage

- No horizontal overflow at 320/375/390 px mobile, 768/1024 px tablet, or
  1280/1440+ px desktop. Verify matrix-to-list fallback when AP columns grow.
- Exercise at least 10 simulated receivers and additional APs/BSSIDs at every
  target width; cards, tabs, names, statuses, and controls remain operable.
- BSSID details and route statuses wrap without obscuring receiver names or
  action controls.
- Existing tests for receiver/per-technology toggles, link controls, BSSID
  controls, identity reconciliation, calibration, canonical route statuses,
  stale/fresh combinations, and CSI attribution continue to pass.
- Add structural tests for the three views, AP de-duplication, summary/detail
  field ownership, no duplicate editable controls, responsive no-overflow
  behavior, and all actions remaining reachable.
## 9. Phase 3.2.1 action-based manual acceptance

These are action-based fixture checks for an isolated local fixture or staging
instance; they were not run. User visual acceptance and the final read-only
investigation are recorded in the roadmap.
Do not change live topology, calibration, history, or firmware as part of any
future fixture checks.

| Where | Action | Expected result | Failure condition |
|---|---|---|---|
| Settings → Receivers & Emitters → Receivers (current layout during 3.2.1) | With a receiver having zero links, turn receiver administration off, then on. | The receiver remains visible; only its administrative state changes; no link or RSSI/CSI preference is created or changed. | Receiver is hidden, switch unavailable, or a route/preference changes. |
| Same view, one-link receiver | Turn receiver off, inspect its link preference, then turn receiver on. Separately turn the link off/on. | Receiver admin and link preference have distinct state/control; each action changes only its own setting. | One control changes both, or the UI represents their conjunction as one state. |
| Same view, multi-link receiver | Toggle receiver admin, then each link independently. | Receiver suspension applies to all effective paths while all link preferences persist; individual link controls still work while receiver is off. | A link preference is overwritten or cannot be changed/accessed when receiver is off. |
| Settings → Receivers & Emitters → Emitters | Disable an AP that has multiple receiver/BSSID paths; inspect route settings; re-enable it. | AP admin changes alone; routes suspend/resume according to unchanged receiver, technology, link, and BSSID preferences. | Any other preference is rewritten, a route is duplicated, or re-enable loses prior route state. |
| Emitters, AP with no active receiver route | Turn the AP on and inspect its summary. | It remains administratively enabled and says not currently monitored; no RF or management reachability claim appears. | Admin state is derived as disabled from zero routes, or the AP is described as unreachable. |
| Radio-link fixture, Linux RSSI | Disable one emitter while another remains enabled; inspect the same receiver's BSSIDs. | Disabled emitter's paths suspend; other AP paths continue; per-receiver BSSID preferences remain unchanged. | Disabling one AP disables the receiver or unrelated AP routes. |
| Radio-link fixture, ESP32 source context | Set fixture metadata to fresh `effective_filter_mac` for a disabled AP, then test a different persisted/associated AP value. | Only the exact effective filter gates ESP32 RSSI and receiver-level CSI; mismatch remains visible and CSI is not called per-frame AP-attributed. | Gating follows association/persisted filter instead, or CSI is rendered as an AP route. |
| Radio-link fixture, unknown/unfiltered/stale CSI metadata | Remove/age `effective_filter_mac`; inspect CSI status and source label. | No AP identity is inferred; unknown scope is explicit. A last verified disabled effective source stays suspended through stale/transition until a fresh resolution. | UI claims a specific AP source or resumes a verified disabled source before fresh resolution. |
| Calibration and History | Record fixture calibration/history, toggle receiver/AP administration off/on, then open Calibration and historical graph. | Records remain present; compatible saved calibration is reused after gates reopen; historical series remains selectable; no reset is triggered. | Record deletion, implicit recalibration, or lost historical series. |
| Overview radar | Disable an AP with fixture live readings, then inspect radar and Settings. | It is absent from current live-emitter targets but remains visible in Settings as administratively disabled; it is not called unreachable. | Disabled AP continues as live radar target or disappears from Settings. |

## 9.2. Phase 3.2.3 action-based manual acceptance

Run these deterministic checks against an isolated fixture or staging snapshot.
Do not change production settings, topology, calibration, or history.

| Where | Action | Expected visible result | Failure condition |
|---|---|---|---|
| **Settings → Receivers & Emitters → Emitters → AP with multiple BSSIDs** | Tap one BSSID summary, tap a second summary, then allow a telemetry refresh. | Each summary has an obvious expand/collapse cue; each disclosure toggles independently; open state and focus survive refresh. Band/channel and available frequency remain visible while collapsed. | No visible disclosure cue, all details are permanently expanded, one click opens multiple BSSIDs, or refresh closes an open disclosure/loses focus. |
| **Same AP card → one BSSID with three deterministic receiver routes** | Use fixture A: one sampled/fresh route and two no-sample routes. Expand the BSSID; then refresh with fixture B: two sampled/fresh routes and one no-sample route. | Fixture A shows **3 configured · 3 permitted · 3 enabled · 1 observed · 1 fresh · 2 no sample** and **Fresh on 1 of 3 enabled routes**. Fixture B shows **3 configured · 3 permitted · 3 enabled · 2 observed · 2 fresh · 1 no sample** and **Fresh on 2 of 3 enabled routes**. Per-route eligibility, contribution, communication, gate, and source facts remain separate. | Any count disagrees with the listed receiver routes, no-sample appears observed/fresh, or an aggregate obscures a receiver's status. |
| **Detection → Hybrid, then Settings → Receivers & Emitters → Emitters** | Load a read-only snapshot with one fresh Linux Wi-Fi RSSI sample, ESP32 RSSI routes with no sample for the displayed BSSID, and separate receiver-level CSI rows. | The Linux Wi-Fi route is fresh only for its actual fresh sample; ESP32 routes remain no-sample for that BSSID. Hybrid does not promote missing measurements. CSI stays receiver-level and is not assigned to the BSSID by source filter/channel context. | Hybrid alone makes a route fresh, an API-fresh sample is shown as no-sample, or receiver-level CSI is presented as per-BSSID data. |

## 9.3. Phase 3.2.4 action-based manual review

**Status:** Not yet run. Review only the isolated UI; do not change live
topology, receiver/emitter administration, route preferences, calibration, or
history.

| Where | Action | Expected | Failure |
|---|---|---|---|
| **Settings → Receivers & Emitters → Radio links at 1280/1440px** | Inspect the matrix; select a receiver and emitter; expand two BSSID rows. | The receiver/AP relationship is clear; BSSID names and full addresses remain readable; selection is visible and disclosures toggle independently. | A BSSID is clipped, CSI appears under an AP, or selection changes configuration. |
| **Radio links at 1024/768/390/375/320px** | Inspect the grouped receiver/AP list; scroll vertically through every receiver and BSSID. | No page/content horizontal overflow; names and full BSSIDs wrap and remain accessible by keyboard/touch. | Horizontal scrolling is required to inspect a route or a name/control is clipped or inaccessible. |
| **Route disclosure and telemetry refresh** | Open multiple route details, select a relationship, then let a fixture telemetry refresh update status. | Unchanged route disclosures and selection remain in place while their live facts update. | Refresh closes or moves a stable route disclosure or loses the selected relationship. |
| **Route state and technology filters** | Filter for unconfigured, administratively disabled, source-gated, preference-disabled, enabled, fresh, no-sample, stale, eligible, contributing, RSSI, and CSI. | Only presentation changes; administration, source gating, route configuration, freshness, eligibility, contribution, and CSI scope remain distinct. | A filter writes configuration or conflates independent states. |
| **Unassigned RSSI observation** | Provide a BSSID observation with no configured AP route and inspect the separate section. | It is identified as unassigned and never joined to a neighboring AP. | The observation is hidden or attributed to an AP without a configured route. |
| **Receiver-level CSI** | Inspect a CSI route with source context matching an AP/BSSID. | CSI remains in the receiver-level technology row; source context is not called per-frame identity and no BSSID route is created. | CSI is attributed to a BSSID or shown in an AP matrix cell. |
| **Canonical sensing-link/BSSID preference navigation** | Open the existing link or receiver-specific BSSID preference from route details. | The canonical control is reached; there is no duplicate editable toggle in Radio links. | A duplicate control appears or another setting is modified. |

## 9.4. Phase 3.2.5 action-based local review

**Status:** Not yet run. Review only an isolated local fixture; do not change
live topology, receiver/emitter administration, route preferences, calibration,
or history. Do not deploy or publish from this checklist.

| Where | Action | Expected | Failure |
|---|---|---|---|
| **Settings → Receivers → receiver card** | Inspect receiver administration, each supported RSSI/CSI preference, CSI algorithm, technical details, and identity reconciliation when available. | Each receiver setting has one editable control here; metadata, route summaries, identity action, and CSI candidate caveat remain available. | A control is missing/duplicated, unsupported capability becomes actionable, or unique receiver detail is lost. |
| **Receivers → technical details → BSSID/link navigation** | Open a receiver-specific BSSID preference and sensing-link preference. | Radio links opens, the canonical preference disclosure expands, and the matching receiver/BSSID or link control receives focus. | A wrong route is focused or an editable copy appears in Receivers. |
| **Settings → Emitters → BSSID route details** | Expand routes with multiple receivers; inspect route status and follow the preference action. | AP administration remains in Emitters; per-receiver route identity/status remain readable; the action navigates to the canonical Radio links preference. | An editable receiver/BSSID switch remains in Emitters or route data is lost. |
| **Radio links at 320/375/390/768/1024/1280/1440px** | Inspect the measured matrix/list choice with many emitters, open route details, and navigate to the BSSID/link preference. | Matrix appears only when receiver, emitter, and technology columns fit their readable minima; otherwise the grouped list appears. Full BSSIDs remain intact and wrap only at separators; there is no page overflow. Exactly one receiver-specific BSSID checkbox remains in the canonical preference list. | A BSSID wraps character-by-character or is clipped, columns compress below their minima, a matrix is used when it cannot fit, or a duplicate preference control appears. |
| **Settings → Calibration** | Inspect pair/global recalibration and per-path status; enable the all-technologies troubleshooting filter without submitting recalibration. | Calibration actions/status are available here; the filter exposes both technology groups without writing settings. | A calibration action remains in Receivers/Radio links or filtering changes configuration. |
| **Mocked control writes** | Exercise receiver admin, measurement/algorithm, sensing-link, BSSID, AP-admin, and identity-reconciliation paths; inject a failure. | Existing shared authorization, pending state, visible errors, and independent write payloads remain intact; no real endpoint is written. | Mock is bypassed, an unrelated setting changes, or an error/pending indicator disappears. |

## 10. Approved decisions and implementation gate

**Approved by the user:** three local tabs in the order Receivers, Emitters,
Radio links; Receivers default; shared Linux/ESP32 receiver cards; independent
RSSI/CSI controls; one AP card per configured AP; persistent AP-global
administration; expandable BSSID details; desktop relationship matrix with
tablet/mobile grouped-list fallback; receiver-level CSI; centralized
calibration actions; one canonical editable control per setting; expandable
technical details; persistent local-tab selection; stable open disclosures and
non-interrupting edits during live updates; disabled devices remain accessible;
and the independent receiver/emitter architecture and effective-monitoring
rules in this document.

**Approved, implemented, deployed, and accepted:** Phase 3.2.1 independent
receiver and AP administration, safe settings persistence, effective route
gates, current-layout controls, and regression coverage. The user accepted
Phase 3.2.1 on 2026-12-30. Do not begin 3.2.2 without separate approval.

No firmware, ADR-018, live topology, live settings, calibration, history, or
Phase 3.3 change is included.

## 11. Controlled deployment and acceptance summary

The Phase 3.2.1 implementation and corrective fixes were deployed and reviewed
on 2026-12-30. Service health and the served application were verified, the
regression suites passed, and the user completed visual acceptance. The
accepted record reports preservation of settings, topology, and compatible
calibration/history without including raw live measurements or protected
artifacts.

The action-based isolated-fixture matrix in Section 9 was not executed as a
production write exercise. No physical broad radio scan was performed. Phase
3.2.2 and later work remains outside this acceptance and requires separate
approval. No private backups, screenshots, exports, runtime databases, or local
evidence paths are part of this publication snapshot.
