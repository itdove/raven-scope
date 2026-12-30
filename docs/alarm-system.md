# Alarm and Uptime Kuma guide

RavenScope provides local arm/disarm control, a confirmed alarm status, and a
small monitor-facing activity API. It does **not** send notifications itself;
Uptime Kuma or another external monitor owns notification delivery.

## What the states mean

The room detector classifies observations as `EMPTY`, `STILL`, `MOTION`, or
`ACTIVE`. The separate monitor-facing endpoint is:

```text
GET /api/monitoring
```

Example while armed and moving in a confidently localized room:

```json
{
  "armed": true,
  "monitor_state": "MOTION",
  "motion_estimated_location": "Example room A"
}
```

That is the entire `/api/monitoring` response shape. The endpoint does not
return the larger `/api/state` snapshot or a field named `activity_state`;
consumers should use `monitor_state`. `alarm_active` is internal and is not
included in this response.

While disarmed, the endpoint returns `monitor_state: "DISARMED"` and
`motion_estimated_location: null`. The location is also `null` unless the
monitor is armed, `monitor_state` is `MOTION` or `ACTIVE`, and the fingerprint
localizer has a confident room estimate. `null` means “not available”; it is
not an empty string or a room named Unknown.

While armed, `monitor_state` uses the highest qualified tier in the rolling
window: `ACTIVE` before `MOTION`, then `STILL` and `EMPTY`. The window duration
and minimum sample count use `motion_confirmation_seconds` (default 3 seconds)
and `motion_confirmation_peaks` (default 3, allowed 1–100). Here a peak for
the monitor-facing state means a discrete room-state sample. The sensor alarm
confirmation is separate: RSSI keeps its consecutive fresh per-path policy;
CSI uses distinct qualifying observations distributed across the window plus
an evidence requirement. Hybrid evaluates each technology separately; it does
not combine RSSI and CSI confirmation evidence. If a higher raw activity tier
does not reach the minimum sample count, `MOTION`/`ACTIVE` falls back to
`STILL`; raw `STILL` or `EMPTY` can be reported without waiting for that count.

In the dashboard’s **Alarm trigger confirmation** settings, sensitivity maps
Low to the `ACTIVE` boundary, Medium to `MOTION`, and High to `STILL`. The
window and peak count can be updated through:

```http
POST /api/alarm-settings
Content-Type: application/json

{"sensitivity":"medium","motion_confirmation_seconds":30,"motion_confirmation_peaks":3}
```

This endpoint uses the configured optional Bearer control password.

`alarm_active` is RavenScope’s internal confirmed-alarm status. It requires
arming, the configured exit delay to expire, and sensor confirmation. The
monitor-facing state is not suppressed during the exit delay, so an external
activity monitor can report movement before `alarm_active` becomes true.

## Arming and checking the API

The dashboard Arm/Disarm control calls `POST /api/control`. The default exit
delay is 60 seconds; it can be changed with `--exit-delay SECONDS`. Arm state
is persisted in `~/.config/ravenscope/arm-state.json` (or the path supplied by
`--arm-state`).

Arm from the local machine:

```bash
curl -sS -X POST http://127.0.0.1:8731/api/control \
  -H 'Content-Type: application/json' \
  -d '{"armed":true}'
```

Disarm with the same request and `{"armed":false}`:

```bash
curl -sS -X POST http://127.0.0.1:8731/api/control \
  -H 'Content-Type: application/json' \
  -d '{"armed":false}'
```

If `RAVENSCOPE_CONTROL_PASSWORD` is configured, add:

```bash
-H "Authorization: Bearer $RAVENSCOPE_CONTROL_PASSWORD"
```

The control password is sent over HTTP unless RavenScope is placed behind an
HTTPS reverse proxy; use a trusted network and do not expose the control API
directly to the public internet.

### One-tap arm/disarm from an iPhone

Apple's built-in **Shortcuts** app can send these requests. Create separate
**Arm RavenScope** and **Disarm RavenScope** shortcuts so each action sets a
known state (rather than toggling state that may have changed since the phone
last checked).

The iPhone must be able to reach RavenScope over a trusted LAN. The default
localhost-only server is not reachable from another device; start RavenScope
with a LAN-accessible bind address, for example `--host 0.0.0.0`, and use the
server's LAN IP below. Restrict access with your network/firewall; do not
forward port 8731 directly to the internet.

For each shortcut:

1. In **Shortcuts**, tap **+**, create a shortcut, and add **Get Contents of
   URL**.
2. Set the URL to `http://<RavenScope-LAN-IP>:8731/api/control`.
3. Expand the action options and set **Method** to `POST`.
4. Set **Request Body** to **JSON** and add a Boolean field named `armed`.
   Set it to `true` for the Arm shortcut and `false` for the Disarm shortcut.
   Do not enter `"true"` or `"false"` as text.
5. If `RAVENSCOPE_CONTROL_PASSWORD` is configured, add the header
   `Authorization` with value `Bearer <your-control-password>`.
6. To show the result after the request, add **Get Dictionary Value** with key
   `armed`, then add **Show Result**. The control response is the updated
   snapshot, so it contains the state just applied.
7. Test each shortcut, then use its details/menu to choose **Add to Home
   Screen**, or add both to a Shortcuts widget.

The control password is sent over HTTP unless RavenScope is behind an HTTPS
reverse proxy. Keep these shortcuts and the server on a trusted network.

Because each control request returns the updated snapshot, a separate status
shortcut is not needed just to confirm an Arm or Disarm tap. If you also want
to check status without changing it, create a read-only **RavenScope Status**
shortcut with **Get Contents of URL** set to
`http://<RavenScope-LAN-IP>:8731/api/monitoring` and leave the method as `GET`.
Add **Show Result** after it to display `armed`, `monitor_state`, and
`motion_estimated_location`. It shows the status when tapped; it does not run
continuously or send a notification when the state changes.

### Android home-screen shortcuts

On Android, the open-source [HTTP Shortcuts app](https://http-shortcuts.rmy.ch/)
can send HTTP requests and place shortcuts on the home screen as widgets. The
steps below follow the app's documented regular HTTP shortcut features; they
have not been tested on an Android device, so exact screen labels may vary.

Create a regular HTTP shortcut for each action:

| Shortcut | Method and URL | Request body |
|---|---|---|
| Arm RavenScope | `POST http://<RavenScope-LAN-IP>:8731/api/control` | `{"armed":true}` |
| Disarm RavenScope | `POST http://<RavenScope-LAN-IP>:8731/api/control` | `{"armed":false}` |
| RavenScope Status | `GET http://<RavenScope-LAN-IP>:8731/api/monitoring` | None |

For the Arm and Disarm requests, set the content type to `application/json`.
If `RAVENSCOPE_CONTROL_PASSWORD` is configured, add the header
`Authorization: Bearer <your-control-password>` to those POST shortcuts. The
POST response contains the updated snapshot, including `armed`; configure the
app to display that response or extract and display just `armed`. The Status
shortcut is read-only and returns `armed`, `monitor_state`, and
`motion_estimated_location`.

Add each shortcut to a home-screen widget using the app's widget flow. These
buttons run only when tapped; background notifications still need a separate
monitor or automation. The phone must be able to reach RavenScope on a trusted
LAN; if RavenScope is bound to localhost only, start it with a LAN-accessible
host such as `--host 0.0.0.0` and use its LAN IP. Do not port-forward the API to
the internet. The monitoring GET endpoint does not use the control password,
and the control password is sent over HTTP unless RavenScope is behind an HTTPS
reverse proxy.

### Monitoring arm/disarm status

`GET /api/monitoring` returns the current `armed` Boolean as well as the
monitor-facing activity state and optional location:

```json
{
  "armed": true,
  "monitor_state": "EMPTY",
  "motion_estimated_location": null
}
```

Poll this endpoint and compare `armed` with the previous response to detect an
arm/disarm transition. For a live connection, `GET /api/stream` sends
Server-Sent Events; arm/disarm event payloads use `_event: "armed"` or
`_event: "disarmed"`, followed by a state snapshot containing the current
`armed` value. A client using the event stream should reconnect if the
connection drops. `GET /api/alert-history` can also show retained past
transitions when storage is enabled.

The monitoring and event-stream GET endpoints do not require the control
password. Keep them on a trusted LAN; the password protects control requests,
not status reads. RavenScope exposes status and events but does not send iPhone
push notifications itself; an external monitor or notification service must
deliver those.

Read the exact values an external monitor sees with:

```bash
curl -sS http://127.0.0.1:8731/api/monitoring
```

This endpoint is read-only. RavenScope has no API that fabricates motion or a
room location; a real sensor observation and a trained room model are needed.
`GET /api/health` is independent of arm state and can be monitored separately
to detect whether the RavenScope process is running.

## Uptime Kuma activity monitor

Create a new **HTTP(s) - JSON Query** monitor:

- **URL:** `http://<RavenScope-host>:8731/api/monitoring`
- **JSON Query:**
  ```text
  $.monitor_state != "MOTION" and $.monitor_state != "ACTIVE"
  ```
- **Operator:** `==`
- **Expected value:** `true`

This makes Kuma **Down** for `MOTION` or `ACTIVE`; it stays **Up** for
`EMPTY`, `STILL`, `DISARMED`, and other non-motion/unavailable statuses. Save
the monitor, assign a notification provider, and enable notifications for both
**Down** and **Up**. The templates below label those transitions **Motion
detected** and **Motion cleared**. Since **Up** also includes disarmed or
unavailable states, the message includes the current state and armed flag; use
the separate sensor-health query below if you also want an unavailable-sensor
alert.

Use a polling interval compatible with the configured rolling window. For a
30-second window, 20 seconds is a practical Kuma interval; avoid polling more
frequently than Kuma recommends.

This rule is activity-only. It does not report sensor health: add a separate
monitor for `/api/health` if process availability matters. Location changes
while Kuma is already Down do not create another Down transition; RavenScope
records those changes in `/api/alert-history`.

Because `/api/health` only checks that the process responds, optionally create
a second JSON Query monitor if you want an alert for unavailable sensing:

```text
$.monitor_state == "UNKNOWN" or $.monitor_state == "DEGRADED" or $.monitor_state == "CALIBRATING"
```

Compare that query to `true`. It remains Up while RavenScope is disarmed, since
the activity endpoint then reports `DISARMED`.

### Notification templates

In the monitor settings, enable **Save HTTP Success Response for
Notifications**. In the selected notification provider's custom subject and
message fields, use the templates below. They assume your Kuma version exposes
the saved JSON response as `heartbeatJSON.response.requestJSON` and provides
the notification name as `name`.

**Subject**

```liquid
{{ name }}: {% if heartbeatJSON.status == 0 %}Motion detected{% else %}Motion cleared{% endif %} — {{ heartbeatJSON.response.requestJSON.motion_estimated_location | default: "Unknown" }}
```

**Message**

```liquid
{{ name }} — {% if heartbeatJSON.status == 0 %}Motion detected{% else %}Motion cleared{% endif %}. State: {{ heartbeatJSON.response.requestJSON.monitor_state | default: "UNKNOWN" }}. Estimated location: {{ heartbeatJSON.response.requestJSON.motion_estimated_location | default: "Unknown" }}. Armed: {{ heartbeatJSON.response.requestJSON.armed }}. URL: {{ hostnameOrURL }}
```

Both templates are single-line. The location fallback displays `Unknown` when
the API returns `null` or omits the estimate. Kuma sends notifications on
monitor status changes, not every changed JSON field, so a room change while
the monitor remains Down appears in RavenScope history but may not produce a
new Kuma notification.

## Activity and location history

`GET /api/alert-history` returns up to 100 recent retained activity-state,
location, and arm/disarm events. Activity transitions include the location
estimate at that time. Location changes are separate `location_transition`
events, including when a previous estimate becomes unavailable. The dashboard’s
Activity & Arm History view shows those estimates. If storage is disabled with
`--no-store`, the endpoint returns `503` and history is unavailable.

This history uses the normal event retention period: 30 days by default, or
7/30/90 days via `--history-retention-days`. Fingerprint training captures are
separate from event history and remain until reset. Use the Rooms tab’s
room-scoped reset control to delete all training captures for one room label.
Resetting a label that includes an `EMPTY` baseline can affect localization
for other rooms. CSI training is frequency-specific: earlier frequency
training is retained and reused if the ESP switches back; an untrained
frequency needs new captures.
