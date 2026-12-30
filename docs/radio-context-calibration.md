# CSI radio-context calibration compatibility

RavenScope keeps the stable configured receiver ID separate from the radio
context. The receiver ID selects the configured receiver and validates runtime
identity routing; the radio-context digest describes the monitored radio.

## Radio-context hash schemas

`radio_context_schema_version` is independent of the RuView calibration
`algorithm_version`, the calibration-export `version`, and the settings
`calibration_identity_schema_version`.

| Radio-context schema | Canonical fields |
| --- | --- |
| 1 (legacy) | `channel`, `effective_filter_mac`, `node_id` |
| 2 (current) | `channel`, `effective_filter_mac` |

Both schemas serialize the field object as UTF-8 JSON with sorted keys and
compact separators (`(",", ":")`), calculate SHA-256, and use the first 16
lowercase hexadecimal characters. Schema 2 deliberately omits `node_id`;
stable receiver identity is validated separately and dynamic runtime routing
continues to use the accepted receiver binding.

New CSI calibration records persist the schema version and the relevant
identity evidence alongside the existing frame layout and radio channel.
Older unversioned rows are not accepted by guessing: the current hash must
reproduce exactly, or a legacy migration must reproduce the legacy hash from
the stored source, channel, and runtime node identity.

## Independent calibration storage

Settings and calibration exports use calibration identity schema 2. A
calibration is stored independently by stable receiver ID, source BSSID,
measurement technology, radio-context schema and context ID, CSI algorithm and
algorithm version, plus the CSI frame layout and RuView configuration needed
to distinguish processor-compatible records. This allows a receiver/source to
retain calibrations for multiple radio contexts, CSI algorithms, algorithm
versions, and CSI layouts without replacing another context's statistics.
RSSI remains a distinct measurement technology even when receiver and BSSID
match a CSI record.

Legacy settings without an identity-schema marker are migrated atomically and
idempotently. Migration validates calibration identities before writing the
schema marker; it leaves calibration statistics, metadata, settings, and
protected backup fields untouched. Existing unsupported algorithm versions
and radio-context schemas remain stored for diagnosis/export but are rejected
for application. Duplicate records with the same composite identity are
reported as ambiguous and are not selected for restore. Failed or ambiguous
migrations do not rewrite the source settings file.

Restore continues to require the configured receiver, measurement technology,
active algorithm/version, current radio context, authorized source, and exact
CSI frame layout to match. Records for another context or incompatible
processor contract remain available but are never used as a fallback.

## Independent receiver measurement configuration (Phase 2C.3)

Sensing settings schema 1 stores `receiver_measurements` as a map from stable
receiver ID to exactly two booleans:

```json
{
  "receiver_measurement_schema_version": 1,
  "receiver_measurements": {
    "receiver-id": {
      "rssi_enabled": true,
      "csi_enabled": false
    }
  },
  "receiver_measurement_migration": {
    "pending": {}
  }
}
```

These flags control processing independently of global detection mode and
receiver enablement. Topology sensing links are a separate route/capability
gate: an explicitly enabled measurement still cannot process or contribute
without its enabled receiver-to-measurement link. ESP32 receivers may have
separate RSSI and CSI links. RSSI uses receiver-level attribution for ADR-018
frame RSSI; CSI uses its own motion processor and calibration.

Legacy `mode` and `receiver_modes` values migrate without enabling both
technologies by default. A receiver with one supported legacy technology keeps
that technology. An ESP32 with an explicit legacy receiver mode opposite a
global single-technology mode is ambiguous and is recorded in
`receiver_measurement_migration.pending`; its measurement flags remain
unresolved until an explicit per-receiver configuration. Linux Wi-Fi remains
RSSI-only even when the old global mode was CSI. A newer per-receiver record
does not prevent unresolved or missing legacy receiver records from being
migrated/reported on the next topology-aware load.

`POST /api/receiver-measurements` takes the exact body
`{"receiver_id":"…","rssi_enabled":true,"csi_enabled":false}`. Snapshot
receiver rows expose separate per-technology support, configuration, route,
runtime/freshness, calibration progress, detection eligibility, contribution,
and blocker status. The legacy `/api/receiver-mode` endpoint remains a
single-technology compatibility action; new independent configuration uses the
receiver-measurements endpoint.

Global mode is an additional intersection, not a configuration write. Thus a
receiver can retain both RSSI and CSI processing in settings and history while
global CSI admits only CSI to detection. Hybrid can admit both; it does not by
itself turn either measurement on. The approved Phase 2C.5 target is RSSI and
CSI enabled with global CSI, RuView reference selected, and the existing
receiver enabled.

Disabling either measurement does not delete or rewrite its calibration
record, historical samples, or the other technology's state. Re-enabling it
restores only that measurement's compatible calibration through the existing
receiver/source/context/algorithm checks. ADR-018 validation and frame-RSSI
availability remain independent from CSI motion processing, so RSSI-only
operation does not create or advance a CSI calibration processor.

## Independent receiver configuration UI (Phase 2C.4)

The receiver cards render RSSI and CSI controls only when the receiver snapshot
marks that technology as supported. Each control reflects the persisted
`measurements[technology].configured_enabled` value and writes both measurement
flags through `POST /api/receiver-measurements`; changing receiver availability
or global detection mode does not rewrite those preferences.

Missing `measurements` capability fields are not interpreted as unsupported
hardware. When legacy receiver-mode fields identify the old snapshot shape, the
card reports a frontend/backend API incompatibility and withholds configuration
controls. If capability data is absent without an identifiable old shape, it
reports capability information unavailable. It reports no supported technology
only when the API explicitly marks both RSSI and CSI unsupported. Partial
capability reports expose controls only for measurements explicitly marked
supported. The card also rebuilds measurement panels when a compatible live
snapshot arrives after the page has loaded.

Telemetry is shown per technology rather than inferred from the selected global
mode. The UI presents configured state, route and runtime availability,
freshness, calibration state/progress, eligibility, actual contribution, and
the API-provided blocker/non-contribution reason separately. RSSI presents
physical dBm, baseline, and signed deviation from the current measurement row.
CSI presents the configured algorithm, active processor/status, and
algorithm-compatible calibration diagnostics when the snapshot includes them.
An unresolved `conflicting_global_and_receiver_mode` migration is explicitly
identified; choosing explicit receiver values resolves it without deleting
calibration records.

The ESP32 frame-RSSI card lookup is scoped by stable receiver ID and the
current RSSI radio-link context. When metadata is fresh it prefers a row
attributed to the effective monitored-source BSSID; when attribution is
withheld during a source transition it can show a receiver-level row from that
same context. It does not parse ADR-018 frames or change RSSI processing.

## Phase 2C.5 deployment procedure boundary

The approved ESP32 receiver target and deployment/rollback procedure are documented in
`docs/phase-2c5-deployment-procedure.md`. The user authorized execution, but the
actual preflight below found a missing ESP32 receiver RSSI route. Because that procedure
prohibits route changes and the route is a processing gate, execution stopped
before deployment, service restart, or live settings writes.

## Phase 2C.5 live preflight (2026-12-29)

The protected point-in-time preflight evidence was retained locally and is not
included in this repository.

The directory is mode `0700`; the settings, topology, API state/history,
calibration export, calibration inventory, process metadata, and Phase 2C.3
rollback source archive are covered by `SHA256SUMS`, and all entries verified.
The existing Phase 2B/2C backup manifests also verified; those backups were
not changed.

At capture, the settings file and calibration export each contained **13
unique calibration identities**: 9 Linux Wi-Fi receiver RSSI records and 4 ESP32 receiver
records, including distinct RavenScope and `ruview_reference` CSI calibration
identities. Both ESP32 receiver CSI records were present in the file and API export.
The current API reported ESP32 receiver bound to configured runtime node, fresh metadata, source
`02:00:00:00:01:04`, channel 6, context `<synthetic-radio-context-2>`, and RavenScope as
the selected algorithm. The active RavenScope calibration diagnostic reported
`compatible_calibration_restored`.

At capture, the global sensing mode was CSI and the receiver was enabled. The
settings still held the legacy ESP32 receiver mode `rssi`, while
`receiver_measurements` was empty; the approved explicit `{rssi: true, csi:
true}` ESP32 receiver migration had not been applied. No other receiver migration or
preference was changed.

The active topology configuration and API snapshot expose an enabled
ESP32 receiver CSI link but **no ESP32 receiver RSSI link**. The current topology was not
changed. This is a hard blocker for deploying Phase 2C.3 as written: an
explicit RSSI preference without an enabled RSSI route cannot be processed or
become detection-eligible. The old running process did report recent ESP32 receiver
RSSI samples, but those came from the pre-Phase-2C.3 runtime and are not proof
that the route-gated implementation can continue that path.

The Python process was still running and `/api/health` returned healthy. There
was no dedicated RavenScope systemd unit; the process was launched as
`python -m ravenscope` from the repository with the existing topology,
settings, and database arguments. The HTTP root served the accepted Phase
2C.4 HTML, while `/api/state` came from the older running engine and did not
expose per-measurement receiver fields. Therefore the live receiver card could
not be validated against the accepted API contract.

At the captured settings point there were no missing or duplicate calibration
identities. Compared with the prior final-stable settings snapshot, three
records had different statistics but the same complete identities. Subsequent
read-only comparison showed the same 13 identities; the running service
continued emitting `calibration_persisted` events and naturally updating
statistics. These changes were recorded, not treated as identity loss, and no
calibration reset or write was performed by this agent. The backup is a
point-in-time copy; if deployment is later authorized after the route blocker
is resolved, create and verify a fresh pre-deployment backup.

A recent five-minute signal-history capture returned a 2,000-row page (more
pages remained): 660 ESP32 receiver CSI rows, 20 ESP32 receiver RSSI rows, and 1,320
Linux Wi-Fi receiver RSSI rows. This is preflight history evidence only, not post-deploy
validation.

No RavenScope restart, configuration POST, sensing-mode change, receiver
setting change, topology change, calibration operation, firmware/ADR-018
change, or push was performed. The protected Phase 2C.3 rollback archive was
verified but not used. Phase 2C remains awaiting final user acceptance.

## Legacy migration safeguards

The legacy-to-current path applies only to complete adaptive
`ruview_reference` records with a supported algorithm version. It requires an
exact stable receiver ID, a fresh and independently accepted runtime receiver
binding, an exact runtime node ID, matching effective source MAC and channel,
and exact reproduction of both context hashes. The CSI backend must then
restore against an exactly matching live frame layout before the settings
record is atomically rewritten with schema 2. Calibration samples and
statistics are copied unchanged; migration does not learn or recalculate a
baseline. Any failed check leaves the saved record intact and exposes a
rejection reason.

An unversioned record is promoted only when its context ID exactly reproduces
the current schema-2 digest. A version-1 record must reproduce the schema-1
digest using its stored node ID, and that node ID must equal the freshly bound
runtime node. A supplied layout must match exactly; the startup path defers
the final layout check until the first accepted live CSI frame. Missing node
identity, incomplete baselines, unsupported algorithms, source/channel
mismatches, identity changes, and frame-layout mismatches are rejected rather
than repaired by inference.

## Startup restoration lifecycle

At startup, a managed ESP32 receiver's calibration remains pending until its
metadata is fresh and its runtime identity is bound to the configured receiver
and expected endpoint. The effective source MAC, radio channel, schema-2
context digest, configured route, and live CSI frame layout are then checked.
For a legacy record, the engine stages (but does not persist) a candidate
schema-2 row until the CSI backend reports successful application and the
first live frame confirms the stored layout.

Only the selected algorithm's unresolved compatible record can pause learning,
and that pause applies to its receiver/node rather than unrelated CSI nodes.
Missing metadata or frame-layout evidence keeps restoration pending. Once a
mismatch is confirmed, that record remains stored as incompatible and the
selected algorithm may begin its normal learning lifecycle. Invalid or
ambiguous receiver identity remains blocked. A validated record is never
replaced by incomplete learning; a new record is saved under its independent
algorithm/context/layout identity.

## Structured lifecycle diagnostics

Lifecycle transitions are persisted in the existing event history as compact
JSON in the event detail. The event kinds are:

- `calibration_restore_pending`
- `calibration_restore_accepted`
- `calibration_restore_rejected`
- `calibration_incompatible_retained`
- `calibration_started`
- `calibration_completed`
- `calibration_persisted`

Each record includes its event timestamp, stable receiver ID and runtime node
identity, measurement technology, radio-context ID and schema version, source
MAC, channel, frame layout, and a reason when applicable. The accepted event
captures applied calibration statistics immediately after restoration and
before the next frame is processed. Started and completed events are emitted
once per calibration cycle, not per frame. For RavenScope amplitude change,
those events include actual accumulated samples, required samples, and the
baseline/noise floor. The persisted event is written only after a successful
settings save. These records are available through RavenScope's event history
API.

CSI health also exposes per-receiver `calibration_diagnostics`. Restoration
status distinguishes metadata wait, frame-layout wait, restore in progress,
compatible restore, no compatible record, retained incompatible records, and
rejected identity evidence. Per-node progress reports active learning,
completion, exact amplitude-change sample counts, remaining observation
duration, and an explicit blocker reason where learning is paused. Values are
read from the active processor; no progress is inferred from elapsed time
alone.

Validation should use the accepted event for exact baseline statistics.
Subsequent live health values are not required to remain equal to the saved
baseline; a fresh, connected CSI observation plus the lifecycle events
distinguishes later state from a new full calibration cycle. Startup API
observations with missing or stale metadata/health are pending evidence, not
restoration failures.

## Controlled restart validation (2026-12-28)

Two consecutive controlled restarts restored the schema-2 record into the
active RuView processor. Both runs confirmed fresh metadata, the bound
receiver/endpoint, source MAC, channel 6, context
`<synthetic-radio-context-2>`, matching live frame layout, and connected/fresh CSI. Both
accepted events captured count `1200`, mean `7.62241792678833`, and persisted
sigma `5.4554290771484375`. No RuView-specific
`calibration_started`/`calibration_completed` event occurred during either
run. The general sensing `calibration_start`/`calibration_end` events emitted
at startup are separate status transitions and do not indicate a RuView
replacement cycle. All 11 RSSI calibration records were unchanged, and the
second RavenScope process was left running.

The earlier report used sigma `5.455429077881836`; it differs from the
persisted decimal by approximately `7.3e-10`, but both round to the same
float32 value used by the RuView processor. The apply-time event matched the
schema-2 settings record exactly.

Automated validation: `python -m pytest -q` — **246 passed, 52 subtests
passed**; the focused calibration persistence suite — **20 passed, 3
subtests passed**.

Protected local evidence and pre-restart settings backups were retained outside
this repository; the associated manifests verified.

## Phase 2C.1 validation boundary

Phase 2C.1 changes persisted identity and lookup only. It does not switch the
active CSI algorithm, alter calibration guard/lifecycle behavior, migrate live
settings, restart RavenScope, reset or retrain calibration, change receiver
technology configuration/UI, deploy, or push. Those operations remain outside
the Phase 2C.1 implementation. Its implementation is accepted. The later
controlled deployment attempt below found storage already at identity schema 2;
the migration check was a successful no-op. Live receiver identity/context
validation and calibration restoration were subsequently completed as part of
the combined Phase 2C.1/2C.2 sequence below.

## Phase 2C.1 + 2C.2 controlled live validation procedure

This procedure was authorized on 2026-12-28 and completed on 2026-12-29. The
first live attempt paused when the receiver metadata/CSI endpoint was
unreachable. ESP32 receiver later recovered without a restart or configuration change;
the user explicitly authorized resuming the remaining checks. The execution
record follows the procedure.

### Before the maintenance window

1. Identify the actual RavenScope service unit or manual launch command,
   working directory, topology file, database/event store, and
   `--sensing-settings` path. The CLI default is
   the per-user RavenScope settings file; use the configured path rather than
   assuming the default. Confirm that only the RavenScope service writes
   this file.
2. Create a new, uniquely named directory under the existing protected
   RavenScope backup area; never reuse or overwrite any existing backup. Create
   it owner-only (`umask 077`, directory mode `0700`), and record the timestamp
   and service revision.
3. Copy the complete live settings file, topology file, and any explicitly
   configured calibration export into that directory while preserving
   ownership and permissions. Record SHA-256 hashes and verify the copies.
   The settings copy is authoritative because it includes every calibration
   row and unrelated setting.
4. From a read-only parse of the backup, identify the original
   `ruview_reference` row by stable receiver ID and radio context. Save a
   separate owner-only copy of that row and record its canonical JSON hash,
   algorithm/version, context ID/schema, frame layout, calibration count,
   mean, sigma, and RuView configuration. Confirm exactly one matching
   composite identity exists. Stop if the row is missing, duplicated, invalid,
   or differs from the previously accepted calibration.
5. Record every RSSI calibration row and its canonical hash. Also capture the
   current selected CSI algorithm, receiver identity binding, active metadata,
   channel/source MAC, and service health. Do not reset or recalibrate anything
   to establish this baseline.

### Migration and first controlled restart

6. Enter the approved maintenance window. Stop the service and verify it is
   inactive so it cannot race the migration. Do not restart the service before
   the backup checks above pass.
7. With the service stopped, call
   `SensingSettingsStore(<confirmed-live-settings-path>).migrate_calibration_storage()`
   from the deployed RavenScope environment. Require a successful result and
   the expected record count. If the schema is already current, require
   `migrated: false` with that same count. An ambiguity, validation error, or
   unexpected count is a stop condition.
8. Verify the migration changed only
   `calibration_identity_schema_version`. Compare all calibration rows
   semantically and by canonical row hash against the protected pre-migration
   copy; confirm the original RuView row and all RSSI rows are identical.
   Confirm file ownership/mode and that no backup file was replaced.
9. Start the accepted RavenScope build once. Verify there is a single healthy
   service process, the expected receiver identity is bound, metadata is fresh,
   and the live CSI layout/source/channel are reported. Do not proceed if
   identity evidence is ambiguous or the service is repeatedly restarting.

### Calibration and switching checks

10. Confirm RavenScope amplitude change is selected. In CSI health, confirm
    the old RuView record is explicitly retained as incompatible, the selected
    algorithm reports `new_calibration_permitted: true`, and amplitude-change
    progress is based on actual accumulated samples and its existing observation
    duration. Confirm it reaches its configured duration and required sample
    count, then inspect the `calibration_completed` event and verify its
    algorithm, sample count, required count, and persisted baseline/noise floor.
    Do not use changing live statistics as proof of saved calibration.
11. Verify both algorithm records coexist in the settings file under distinct
    identities. Confirm the original RuView row still matches the protected
    pre-migration copy exactly. Confirm RSSI row hashes remain unchanged and
    RSSI health/calibration did not restart.
12. Switch only the test receiver to `ruview_reference`. Wait for metadata and
    frame-layout checks to resolve. Require a
    `calibration_restore_accepted` lifecycle event with the original RuView
    count, mean, and sigma. Confirm no new RuView `calibration_started` or
    `calibration_completed` event occurs. Do not rely only on current adaptive
    health values.
13. Switch back to RavenScope amplitude change. Require its own saved record to
    restore and inspect its apply-time lifecycle event and recorded baseline
    statistics. Confirm no unnecessary new amplitude calibration cycle starts.
14. Confirm the RSSI calibration processor and persisted RSSI record remain
    unchanged through both CSI algorithm changes.

### Restart validation and rollback

15. Restart RavenScope once more with the accepted final selected algorithm.
    Verify the service is healthy and the selected algorithm restores its own
    saved record. Repeat steps 12–14 once after that restart to confirm both
    independent records remain available and RSSI remains continuous.
16. Preserve the event evidence, post-validation settings copy, topology copy,
    and hashes in a new protected directory. Mark migration/restart validation
    complete only after every acceptance check above passes.
17. On any mismatch, failed restore, identity conflict, settings-write error,
    missing lifecycle event, unexpected RSSI change, or service instability:
    stop the service; preserve the failed-run settings and event evidence in a
    separate protected directory; restore the exact pre-validation settings and
    topology backups with their original ownership/modes; verify their hashes;
    then start the prior accepted build. Confirm the original RuView record
    restores from the rollback copy. Never reset calibration or delete either
    record as a troubleshooting step.

### 2026-12-28–29 controlled deployment and validation — complete

- Phase 2C.2 was completed and validated locally.
  The pre-deployment RavenScope process was stopped once with SIGINT; its
  shutdown log records `stopping…`. The committed build was then started once
  with the original topology, settings path, database path, host, and port.
- The initial protected backups and outage evidence were retained in
  owner-only local storage. The authoritative stopped,
  pre-migration settings copy matched the live file before migration and in the
  first-start snapshot.
  A later runtime snapshot is preserved separately because ordinary RSSI
  adaptation continued.
  The topology backup was retained separately.
  A verified Git bundle, the prior accepted application source archive,
  calibration export, per-record copies, API state/history, and runtime logs
  are in the same directory. Earlier Phase 2B investigation backups were not
  changed.
- The settings file contained 12 unique records: 11 RSSI records and one
  `ruview_reference` record. The original RuView row matched the previously
  validated row exactly: context `<synthetic-radio-context-2>`, schema 2, 1200 frames,
  mean `7.62241792678833`, sigma `5.4554290771484375`, and the original
  frame-layout/configuration metadata.
  All 11 RSSI identities were present with no duplicate composite identity.
  Two Linux RSSI records had adaptive baseline changes relative to the older
  controlled-restart backup; identities were unchanged, and exact pre-migration
  statistics are retained in the protected inventory.
- Storage migration was successful and idempotent: schema 2 was already
  present, so the result was `migrated: false`, `records: 12`. All calibration
  rows and other settings remained byte-for-byte unchanged. The topology
  remained on RavenScope amplitude change for ESP32 receiver.
- On the first committed-build start, the application API was healthy but
  receiver metadata timed out, identity remained `stale_binding` to ESP32 receiver,
  and the CSI backend received 0 datagrams/accepted frames. A read-only request
  to the configured metadata endpoint returned curl exit 7 (`Could not connect
  to server`, HTTP 000). No calibration or algorithm switch was attempted
  during this outage.
- The new CSI health diagnostic correctly showed the saved RuView row as
  `incompatible_retained` with `calibration_algorithm_mismatch` and
  `new_calibration_permitted: true` for the selected RavenScope algorithm.
  The corresponding event was recorded at
  `2026-12-28T23:00:26.685539Z`. At that point no amplitude calibration had
  started or completed and the original RuView record was not applied or
  changed.
- By the final runtime snapshot at `2026-12-28T23:10:54.270097Z`, two Linux
  RSSI records had legitimate adaptive baseline updates. All 12 record
  identities remained present, the RuView row still matched the
  pre-deployment row exactly, and the separate Linux RSSI health remained
  fresh/calibrated with five current RSSI measurements. The snapshot and exact
  per-record changes were retained in protected local evidence and are not
  included here.
- ESP32 receiver later resumed sending frames without an application restart or
  receiver/configuration change. Metadata and live frames bound it to the
  expected context: channel 6, source MAC `02:00:00:00:01:04`, 2437 MHz,
  1 antenna, and 64 subcarriers. After the user authorized resuming validation,
  RavenScope amplitude calibration started at `2026-12-28T23:13:43.822894Z`
  and completed at `2026-12-28T23:14:14.270556Z` (30.4477 seconds). The
  `calibration_completed` event reported 874 actual samples, 5 required, and
  noise floor `0.10459486468175272`. No samples were injected and the
  configured observation duration or sample requirement was not shortened.
- The final settings contain 13 unique identities: 11 RSSI records and one CSI
  record for each algorithm. The original RuView row remained canonically
  identical to the protected pre-deployment row.
  The new RavenScope row has a separate composite identity. RSSI identities
  remained intact, and RSSI record hashes were unchanged across each pair of
  algorithm switches. The two Linux RSSI baselines noted above had adapted
  normally earlier in the longer runtime window.
- First switch round: RuView was selected at `2026-12-29T00:10:30.385681Z`;
  `calibration_restore_accepted` followed at `00:10:30.417969Z` with the
  original 1200 frames, mean `7.62241792678833`, and sigma
  `5.4554290771484375`. No new RuView calibration-start or completion event
  occurred. RavenScope was selected again at `00:12:34.039082Z`; its saved
  record restored at `00:12:34.064780Z` with 0 new samples, 5 required, and
  apply-time noise floor `0.09919052300255331`.
- The final controlled restart stopped service process gracefully and started one
  committed-build process, service process, at `2026-12-29T00:16:36Z`. The API
  returned healthy and live CSI restored RavenScope's saved record at
  `00:16:37.470816Z` (0 new samples, 5 required; apply-time noise floor
  `0.10772941362571377`). The post-restart repeat of steps 12–14 passed:
  RuView restored the exact original statistics at `00:19:14.932149Z`, then
  RavenScope restored at `00:20:34.029296Z` (0 new samples, 5 required;
  apply-time noise floor `0.10671741444865694`). Neither switch initiated a
  new CSI calibration cycle.
- A brief receiver-metadata freshness gap occurred at `00:25:38.527437Z`.
  Restore became pending while metadata was stale, then the same saved
  RavenScope record was accepted again at `00:25:39.529189Z` and
  `00:25:40.337569Z` when identity was bound/fresh. This was not an algorithm
  switch or process restart and did not produce a CSI `calibration_started` or
  `calibration_completed` event. The final read-only state at
  `00:29:35.283556Z` showed ESP32 receiver bound, metadata fresh, CSI connected/fresh/
  calibrated, and RavenScope still selected.
- Final evidence and post-validation copies were retained in protected local
  storage and are not included here. At the final stable snapshot, settings and
  topology checksums matched their verified pre-deployment state. The single
  process/API remained healthy.
  The prior accepted application/settings rollback pair remains protected; no
  rollback was needed.
- No ESP32/firmware configuration, ADR-018 behavior, sensing/calibration math,
  or unrelated topology setting was changed. Only the per-receiver algorithm
  selection was changed through the authorized control endpoint and restored
  to its original value. No push, calibration reset, repeated restart, or
  workaround switch was performed.
