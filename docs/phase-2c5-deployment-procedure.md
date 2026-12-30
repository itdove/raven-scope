# Phase 2C.5 — ESP32 receiver deployment and rollback procedure

**Status:** Phase 2C is complete and accepted. The user confirmed all 11 final
manual acceptance checks for graph-event markers and automatic settings
persistence after the integrated live validation below. The implementation is
part of the accepted Phase 2 snapshot; protected deployment evidence remains
local and is not included in this repository.

The user-authorized ESP32 receiver RSSI route and RuView preference were deployed in
the original Phase 2C.5 validation. The fresh protected baseline was retained
locally and is not included in this repository.

**Execution record:** The pre-restart process (service process) was stopped
gracefully and replaced with one healthy RavenScope process (service process) using
the same launch arguments. After restart the API reported RuView reference,
global CSI, both ESP32 receiver flags enabled, fresh/runtime-available RSSI and
ready/eligible/contributing CSI. The accepted RuView restore event matched the
saved calibration sample count, mean, and sigma; no calibration-start or
calibration-completed event occurred. Both measurement histories advanced and
SQLite duplicate-row checks remained clear.

**Approved target:** Keep the existing ESP32 receiver enabled; enable both
RSSI and CSI in its independent receiver settings; select RuView reference as
the ESP32 receiver CSI algorithm; select global CSI; and enable the additional ESP32 receiver
RSSI route below. Preserve the existing CSI route. Do not change firmware,
ADR-018, calibration mathematics, emitters, or any other receiver's settings.

**Only authorized route delta:**

```yaml
- id: "esp32-receiver-rssi"
  receiver: "esp32_receiver"
  measurement: rssi
  enabled: true
```

This is a second, distinct measurement route for the existing ESP32 receiver,
not a new receiver or emitter-specific route. RSSI continues through the
existing ADR-018 path and effective monitored-source attribution. Do not add a
per-frame BSSID, duplicate route, or duplicate RSSI processor.

The user separately authorized RuView reference as the final ESP32 receiver CSI
algorithm preference. Apply that setting through the existing CSI algorithm
control; preserve the currently selected algorithm's calibration record.

The Phase 2C.4 implementation must first be accepted. Execution requires a
separate explicit authorization and a confirmed maintenance window. Do not
push, start Phase 3, reset calibration, or infer live paths or service names
from this document.

## 1. Preflight and protected baseline

1. Confirm the accepted Phase 2C.4 application artifact/revision and record its
   exact identifier and file hashes. Do not deploy an unreviewed or
   unaccepted working tree.
2. Identify, using read-only inspection, the actual RavenScope service or
   manual launch, service manager, application directory, topology path,
   `--sensing-settings` path, database/event store, and control-authentication
   method. Confirm which process writes each file. Stop if any path or service
   identity is uncertain.
3. Under the existing protected RavenScope backup area, create a new,
   uniquely named, owner-only directory. Never reuse or overwrite an existing
   backup. Record the UTC time, host, service revision, and operator.
4. Before deployment, make and verify protected copies of the complete
   sensing-settings file, topology file, and service/deployment configuration.
   Preserve owner and mode; record SHA-256 hashes. Back up the database only
   through a confirmed consistent method; it is not part of this configuration
   change and must not be restored casually.
5. Read the copied settings file without modifying it. Inventory every
   calibration record by its complete identity, canonical row hash, and
   statistics. Require exactly **13 unique identities** and compare the
   identity set with the previously accepted protected inventory. Record
   statistics that differ from an older snapshot; active RavenScope/RSSI
   processing may legitimately persist adaptive statistics. Do not treat a
   statistics-only change as identity loss, but do not overwrite it. Stop on
   missing, duplicate, invalid, or changed identities, and preserve the
   point-in-time row hashes/statistics for later restore-event comparison.
6. Capture a read-only API baseline for ESP32 receiver and all other receivers:
   receiver-enabled state, RSSI/CSI flags, route state, global mode, selected
   CSI algorithm, identity binding, metadata/source/channel, per-technology
   health, and available history. Record the existing settings for all other
   receivers. Do not make a test mode change or recalibrate to obtain a
   baseline.

## 2. Deploy and restart

1. Confirm the maintenance window and the exact service stop/start procedure
   with the operator. Stop the identified RavenScope process gracefully and
   verify it is inactive before editing topology or replacing application
   files. Do not let a live topology watcher apply the change against the old
   backend.
2. Add only the exact `esp32-receiver-rssi` entry shown above to the
   `sensing_links` list. Keep the existing `esp32-receiver-csi` entry,
   receiver definition, source allowlist, endpoint, and all access points and
   BSSIDs unchanged.
3. Validate the resulting topology with RavenScope's topology loader. Compare
   protected pre-change and post-change topology: the only semantic difference
   must be that one enabled ESP32 receiver RSSI link. Record the post-change hash and
   verify exactly one RSSI and one CSI link for `esp32_receiver`.
4. Deploy only the accepted Phase 2C.4 artifact using the confirmed local
   deployment mechanism. Do not change firmware, service configuration,
   calibration files, or unrelated topology as part of deployment.
5. Start one RavenScope process using the existing service configuration.
   Verify the process is healthy and singular; confirm the dashboard and API
   serve the accepted UI and the API exposes supported per-technology
   capability/configuration fields. Do not proceed through repeated restart
   attempts if startup or receiver identity is unstable.

## 3. Apply and check the approved configuration

Use the authenticated control API only after the application is healthy. The
following are the intended values, not commands to run now:

1. For the stable ESP32 receiver ID, submit the exact independent-settings
   body to `POST /api/receiver-measurements`:

   ```json
   {
     "receiver_id": "<confirmed ESP32 receiver ID>",
     "rssi_enabled": true,
     "csi_enabled": true
   }
   ```

2. Confirm the receiver remains enabled. Only if it is not already enabled,
   explicitly enable that same receiver through the receiver control endpoint.
   Do not toggle or rewrite its sensing-link routes during configuration tests.
3. Select global CSI through the existing sensing-mode control only if the
   reported global mode is not already CSI.
4. Re-read `/api/state`. Require the same stable receiver ID and identity
   binding, receiver enabled, both per-technology flags enabled, the existing
   RuView reference algorithm, and global CSI. Confirm no other
   receiver settings changed.
5. Confirm the API reports RSSI as configured independently while global CSI
   excludes RSSI from detection. RSSI's expected non-contribution reason is
   `global_mode_excludes_measurement`; this must not clear its configured flag.
   CSI eligibility and contribution must be read separately from the API and
   must not be inferred from configuration alone.

### 3A. Global-mode and independent-setting interaction tests

Run these tests only after the approved initial target is healthy and its
pre-test settings/history/calibration evidence is protected. Use only ESP32 receiver
receiver flags and the existing global sensing-mode endpoint; do not modify
another receiver or the Hybrid/fallback detection mathematics.

1. With both ESP32 receiver flags enabled, select global RSSI, global CSI, then global
   Hybrid. After each change, verify the two receiver flags remain true, both
   configured paths continue collecting, and eligibility/contribution/reasons
   match the API's active mode and health. Restore global CSI after this test.
2. At global CSI, test the ESP32 receiver RSSI-only (`true,false`), CSI-only (`false,true`),
   and both (`true,true`) through `/api/receiver-measurements`. For each, verify
   persisted flags, live processing, eligibility, separate history, card
   status, and compatible calibration. RSSI-only under global CSI is expected
   not to be detection-eligible; do not equate collection with contribution.
3. At global CSI, set both ESP32 receiver flags false and verify neither ESP32 receiver
   technology is eligible. Verify RSSI is also excluded from detection by
   global CSI, so there is no configured eligible technology; do not infer an
   alarm or contribution.
4. Re-enable both flags. Disable and re-enable the entire ESP32 receiver once;
   verify the two measurement preferences remain true while disabled and
   compatible calibrations are restored on re-enable. Do not toggle routes.
5. Verify every mode/flag transition creates at most one live measurement per
   radio-link/sample, adds no duplicate history rows, and leaves calibration
   identities intact. Restore the approved final settings before continuing.

## 4. Telemetry, history, and calibration validation

1. Confirm both ESP32 receiver technologies report their actual support, configured
   state, route availability, runtime availability, freshness, calibration
   state/progress, eligibility, contribution, and blocker reason. Confirm from
   the Section 3A receiver-availability test that disabling the receiver left
   both measurement flags unchanged; do not repeat that test.
2. Confirm fresh ESP32 receiver metadata, accepted runtime identity, expected source
   and channel, and the current radio-link context. RSSI attribution must match
   the effective monitored source when fresh; a receiver-level row is valid
   only when the API withholds source attribution for the current context.
3. Confirm the RSSI telemetry shows actual physical dBm and the API-provided
   baseline and signed deviation. Confirm RSSI and CSI history remain separate
   series and that the returned history contains only persisted API values.
4. Confirm the configured CSI algorithm and active processor both report
   RuView reference. Inspect per-receiver diagnostics and require the
   compatible RuView record to be restored for the current receiver, source,
   radio context, and frame layout. Capture the
   `calibration_restore_accepted` lifecycle event and compare its applied
   processor statistics with the immediately preceding saved RuView record
   before judging later adaptive updates. Verify actual sample/progress fields
   and that no new `calibration_started`/`calibration_completed` cycle occurred.
   **Do not reset or retrain calibration** if restoration is absent, pending,
   rejected, or ambiguous; stop and request review.
5. With both ESP32 receiver measurements enabled, switch the CSI algorithm to
   RavenScope amplitude change. Require its matching record's successful
   restore event and compare applied statistics to the saved row. Confirm RSSI
   collection and its compatible calibration continue unchanged. Switch back
   to RuView reference and verify its own accepted restore event and saved
   statistics. Do not reset or retrain either algorithm.
6. Check event history for identity, calibration-restore, and calibration
   lifecycle changes. Any identity conflict, unexpected
   `calibration_started`/`calibration_completed` event, or calibration blocker
   inconsistent with the baseline is a stop condition.

## 5. Live receiver-card validation

Inspect the actual live dashboard against the running API after deployment.
Verify the Linux Wi-Fi receiver RSSI control and ESP32 receiver independent RSSI/CSI controls,
the selectable CSI algorithm selector with RuView reference selected, persisted
values, separate live/calibration statuses, and the API-reported
eligibility/contribution. Missing capability fields must
show unavailable/incompatible API state, never unsupported hardware. Verify
the false "No supported measurement" messages are gone for both receivers.
Keep the CSI selector open across multiple streamed status updates and confirm
the options remain selectable; changing telemetry must not dismiss or replace
the focused selector.
With fresh ESP32 receiver metadata, confirm the source-attributed physical RSSI, its
baseline, and signed deviation; verify stale/unavailable states remain
accurate. Capture screenshots from the live page at desktop, tablet, and mobile
viewports where practical. Confirm changing global mode leaves checkbox state
unchanged.

## 6. Persistence and final restart

1. Re-read the settings file using a read-only parser. Verify the ESP32 receiver
   receiver measurement flags and global CSI mode persisted.
2. Compare all calibration rows against the protected pre-deployment inventory:
   require exactly 13 records and the same complete identity set. Compare
   canonical row hashes and report each changed statistics field. For an
   actively selected adaptive calibration, use its accepted restore lifecycle
   event to verify the saved starting statistics; do not mistake subsequent
   adaptive updates for record loss. Require every non-selected compatible
   algorithm record and unrelated calibration identity to remain present.
   Verify all non-ESP32 receiver receiver settings and unrelated settings are unchanged.
3. Confirm the API still reports the target after the settings-file check.
   Save the post-deployment API evidence, history sample, event summary, and
   file hashes beside the protected pre-deployment copies.
4. Restore and verify the final target: ESP32 receiver enabled, RSSI+CSI enabled,
   RuView reference selected, global CSI, and exactly one enabled RSSI and
   CSI route. Preserve the existing topology other than the single authorized
   RSSI route.
5. Perform one controlled final restart. Verify API/settings persistence,
   identity and source recovery, both live measurement paths, restoration of
   compatible calibrations, no duplicate history processing, and accurate live
   receiver-card status. Leave RavenScope running in this final configuration.
6. Record pass/fail for every check, the final service revision, and any
   deviations. Acceptance is not implied by a successful restart. Do not push
   or begin Phase 3 as part of this procedure.

## 6. Stop conditions and rollback

Stop configuration writes and preserve diagnostic evidence if the service or
receiver identity is unstable, the expected route is absent, any calibration
identity is missing, duplicated, or changed, settings persistence fails, the
wrong algorithm/mode is reported, or live telemetry contradicts the API
contract. A statistics-only difference must be recorded and reconciled against
actual calibration lifecycle events; stop if it cannot be explained. Do not
try to make the system pass by resetting calibration, changing firmware,
editing unrelated topology, or repeatedly restarting.

For a configuration/application-only failure:

1. Record a protected copy and hashes of the current post-deployment settings
   before rollback. Compare its calibration inventory with the pre-deployment
   inventory. If any identity is missing, duplicated, or unparseable, **do not
   overwrite it**; stop and obtain an explicit recovery decision. If only
   statistics differ, preserve the post-deployment copy and do not restore a
   whole stale settings file over it. Undo only the explicitly changed
   receiver/mode fields through the supported API while retaining the current
   calibration rows; if that cannot be verified, stop for an explicit recovery
   decision.
2. Gracefully stop the confirmed RavenScope process and verify it is inactive.
3. Restore the accepted pre-deployment application artifact. Undo only the
   explicitly changed receiver/mode fields through the supported API while
   retaining current calibration rows. Restore the whole protected
   pre-deployment settings copy only if it is verified that no calibration
   statistics or other settings have legitimately changed since capture.
   Restore the protected pre-deployment topology to remove only the
   `esp32-receiver-rssi` route added by this procedure. Verify the original
   CSI route, receiver, access points, and emitters are unchanged, then verify
   the topology hash. Preserve original ownership/modes.
4. Start one process using the original service configuration. Verify the
   service and API are healthy and compare receiver settings, mode, identity,
   and the complete 13-record calibration identity set with the protected
   baseline. Explain any adaptive-statistics differences using actual lifecycle
   events; do not overwrite or relabel them as record loss.
5. If rollback verification fails, stop rather than attempting additional
   mutations. Keep both protected copies and report the exact discrepancy.
   Do not restore a database snapshot unless a separate recovery decision
   authorizes it; the database may contain unrelated newer history.

## Actual preflight outcome (2026-12-29)

Protected preflight evidence was retained locally and is not included in this
repository.

Its `SHA256SUMS` verified, as did the existing Phase 2B/2C backup manifests.
The preflight captured the current complete sensing-settings file, topology,
API state/history/calibration export, a 13-identity calibration inventory,
process metadata, and an archive of the rollback source. The archive contents
and checksum were verified. No existing backup was overwritten.

The live API was healthy and ESP32 receiver identity/metadata were fresh and bound.
However, both the live API and active topology configuration showed only an enabled CSI
route for ESP32 receiver; there is no RSSI route. The accepted Phase 2C.3 engine makes
an enabled route a hard gate for measurement processing. The currently running
process still returned recent ESP32 receiver RSSI rows, but those do not prove that
the accepted implementation can process RSSI without its route.
The user later explicitly authorized adding the single route documented above;
all other topology changes remain out of scope.

The HTTP root served the accepted Phase 2C.4 HTML, while the running API state
did not expose Phase 2C.3 per-measurement receiver fields. Live receiver-card validation
could not be performed against the accepted API contract. The settings/API
calibration inventories contained 13 unique identities, including both ESP32 receiver
CSI algorithms; statistics-only adaptive updates were recorded and not
interpreted as identity loss.

At that preflight point no application restart/deployment, receiver or mode
setting change, UI control operation, algorithm switch, calibration operation,
or rollback had been performed. The user has since explicitly authorized the
single route change above. Before resuming, take a fresh protected
pre-deployment snapshot because adaptive calibration statistics may continue
to change.
