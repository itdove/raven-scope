# Supporting a standalone RavenScope companion

**Status:** Proposal
**Scope:** Upstream RavenScope package and host-side integration boundaries
**Out of scope for now:** Firmware changes and die-temperature telemetry

## Goal

Allow a separate application to depend on the released `raven-scope` package
for sensing, calibration, and monitoring, while keeping application-specific
configuration, deployment, and presentation in that separate project. The
companion must not need to copy RavenScope source, patch an installed wheel, or
import undocumented internals.

RavenScope remains the owner of generic sensing behavior. The companion owns
product-specific assembly and deployment.

## Current starting point

RavenScope is already packaged as `raven-scope` and has a small import surface:
`SensingEngine`, `Snapshot`, `RoomState`, `StateConfig`, `select_backend`, and
`Sample`. The package has no required runtime dependencies.

The main gaps for a downstream application are:

- Application setup is still mostly assembled in the CLI. A consumer has to
  know which stores, capture backends, topology settings, and engine options to
  construct and in what order.
- The CSI backend and observation types are not exported from the supported
  capture API. Consumers can inject a CSI backend into `SensingEngine`, but
  there is no documented compatibility contract for doing so.
- The HTTP server serves RavenScope's bundled dashboard and routes together.
  The JSON and SSE surfaces are useful to other applications, but their
  schemas and compatibility expectations are not versioned.
- Generic behavior fixes made in a downstream copy would otherwise be easy to
  lose on package upgrades.

## Required upstream changes

### 1. Define and version a supported Python API

Document and export the types that a companion may use:

- Engine and lifecycle: `SensingEngine`, `Snapshot`, and a supported
  construction/close interface.
- Configuration: `StateConfig`, topology loading/validation, and settings
  paths or store factories.
- Capture: `Sample`, `CaptureBackend`, and the supported CSI backend and
  observation types.
- Monitoring: a documented way to obtain snapshots and subscribe/unsubscribe
  to state and event updates.

Add a public composition function (for example, `create_engine(config)` or a
small application factory) that performs the same validated assembly as the
CLI. It should accept injected backends and storage locations, and return
objects with documented ownership and shutdown behavior. Keep the CLI as a
thin caller of this API so CLI and library behavior cannot drift.

Use semantic-versioning rules for this public surface. Until a 1.0 release,
document that the API is provisional and identify which releases may break it.

### 2. Make capture integration explicit

Publish a stable backend contract covering:

- required methods and capabilities (`available`, `read`, `close`);
- sample timestamps, freshness, units, and receiver identity;
- error and unavailable-sensor behavior;
- who owns and closes injected backends.

Export the existing CSI backend and observation types through the supported
package surface. Keep the current injected-backend path, but validate it
through the same documented contract as built-in backends. Add an external
backend registration mechanism only if a real companion use case needs
discovery by name; dependency injection is sufficient for the first version.

### 3. Stabilize the monitoring contract

Document the snapshot and event shapes consumed by clients, including
calibration, receiver health, measurement identity, and timestamps. Add a
versioned HTTP API (for example, `/api/v1/...`) and preserve existing routes as
compatibility aliases during migration.

Keep JSON/SSE serialization independent from the dashboard. A companion should
be able to use the monitoring API or engine listener without replacing private
handler classes or editing `web/index.html`.

### 4. Separate server transport from presentation

Expose supported server options to:

- run the API without serving RavenScope's bundled dashboard;
- provide a different static UI directory, or mount the API into a host
  application's HTTP server where practical;
- configure host, port, authentication, and shutdown through public APIs.

The bundled dashboard remains the default for the standalone RavenScope CLI.
The companion can then own its branding and application-specific screens
without maintaining a modified copy of RavenScope's dashboard.

### 5. Upstream generic fixes; keep product integration downstream

Generic correctness and observability improvements should be proposed upstream
and tested there, rather than carried as downstream patches. For the changes
currently under discussion, this includes:

- treating an ordinary CSI packet gap as stale, not as a node reboot, unless
  the sequence actually restarts;
- keeping calibration progress monotonic within one calibration episode;
- recording useful calibration start/end context;
- exposing the configured sample interval in snapshots.

Application-specific deployment files, service definitions, local defaults,
branding, and home-specific UI belong in the companion project. Generic UI
bug fixes can still be upstreamed; custom presentation should use the public
monitoring contract.

## Companion project responsibilities

The companion should depend on a released RavenScope package version and own:

- product configuration and deployment/service packaging;
- application-specific orchestration and any custom UI;
- integrations that can be implemented through documented backend or
  monitoring interfaces;
- end-to-end tests against the installed package, not a sibling source
  checkout.

It should not monkey-patch RavenScope modules, import underscore-prefixed
symbols, rewrite package files after installation, or duplicate generic
sensing/calibration logic.

Firmware remains a separate concern. This proposal does not require firmware
changes and does not define a temperature telemetry path.

## Migration and acceptance criteria

1. Inventory each downstream change and classify it as a generic RavenScope
   fix, a public extension need, or companion-owned behavior.
2. Land generic fixes and the minimum public API work in RavenScope upstream.
3. Release a package version containing that contract.
4. Build the companion against that released version, removing direct source
   imports and local patches one area at a time.
5. In CI, install the companion and the pinned RavenScope release into a clean
   environment and verify:
   - engine creation and clean shutdown through the public API;
   - injected RSSI/CSI backend behavior and unavailable states;
   - stable snapshot and event payloads;
   - API-only operation and custom presentation without private server hooks.

The migration is complete when the companion can upgrade RavenScope by changing
its declared package version and passing contract tests, without copying or
patching RavenScope source.
