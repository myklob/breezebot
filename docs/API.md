# BreezeBot REST API

One contract, two backends:

| Backend | Where | Accounts |
|---|---|---|
| **Self-hosted** | `nightcool run` (Python, FastAPI) — `src/nightcool/web/app.py` | None. Whoever can reach the port can use the app. |
| **Hosted** | Cloudflare Worker — `workers/api/` | Google, Apple, or magic-link sign-in. Session cookie. |

The web app (`src/nightcool/web/static/`) talks to whichever backend
`window.BREEZEBOT_API_URL` (set in `config.js`) points at. An empty string
means "same origin", which is what both backends serve by default.

All bodies are JSON. Timestamps are ISO 8601 with a UTC offset. Temperatures
are °F, wind is mph. Errors are `{"detail": "<human-readable message>"}` with
a 4xx/5xx status; the hosted backend also adds a stable `"error"` code on
auth errors.

The self-hosted backend has no login, so it answers `403` to requests for a
host name it doesn't know (see `web.allowed_hosts` in `config.example.yaml`)
and to state-changing requests from another origin that aren't JSON.

The hosted Worker also answers every `/api/...` path without the `/api`
prefix (`/status`, `/preferences`, `/history`), matching the original plan.

## Session

### `GET /api/session`

Always 200, signed in or not.

```json
{
  "mode": "self_hosted",            // or "hosted"
  "authenticated": true,            // self-hosted: always true
  "user": null,                     // hosted: {"id", "email", "name", "methods": ["google"]}
  "needs_onboarding": false,        // true until a location is saved
  "version": "0.2.0",
  "auth": {                         // hosted only; self-hosted: {"methods": []}
    "methods": ["google", "apple", "magic_link"],
    "google_client_id": "…apps.googleusercontent.com",
    "apple_client_id": "app.breezebot.web"
  },
  "can_quit": false                 // self-hosted only: true in the desktop app
}
```

## Status

### `GET /api/status`

The current decision and everything behind it. `401` if not signed in
(hosted). Before setup it returns just `{"needs_onboarding": true, "version": …}`.

```json
{
  "needs_onboarding": false,
  "version": "0.2.0",
  "now": "2026-07-14T21:15:00-06:00",
  "timezone": "America/Denver",
  "indoor":  {"temperature_f": 76.0, "estimate_f": 75.2, "source": "ManualSource",
              "updated_at": "…"},
  "outdoor": {"ts": "…", "temp_f": 64.0, "dew_point_f": 48.2, "wind_mph": 6.0,
              "gust_mph": 11.0, "wind_dir_deg": 290.0, "rain_pct": 4.0,
              "aqi": 38.0, "aqi_source": "airnow", "aqi_category": "good"},
  "today":   {"weekday": "tue", "target_f": 72.0, "leave_at": "07:30", "home_all_day": false},
  "target_f": 72.0,
  "decision": {
    "action": "open",               // "open" | "close" | "wait_until"
    "cause": "cooling",             // see causes below
    "title": "Open the windows",
    "reason": "Outdoor 64.0°F at 21:00, indoor about 75°F (target 72°F). Close by 07:30.",
    "body": "…reason plus any warnings, as sent in the notification…",
    "windows": [{"id": "bedroom", "name": "Bedroom"}],
    "open_at": "…", "close_at": "…",
    "warnings": ["Close Bedroom by 02:00 — rain chance 40%."],
    "expected_indoor_f": 70.4
  },
  "windows_state": {"last_action": "open", "since": "…", "opens_at": null,
                    "open_windows": ["bedroom"]},
  "timeline": [{"ts": "…", "outdoor_f": 64.0, "indoor_f": 75.2, "windows_open": true}],
  "forecast": [{"ts": "…", "temp_f": 64.0, "dew_point_f": 48.2, "wind_mph": 6.0,
                "gust_mph": 11.0, "wind_dir_deg": 290.0, "rain_pct": 4.0, "aqi": 38.0}],
  "problems": [{"source": "air_quality", "message": "…"}],
  "location": {"address": "…", "latitude": 39.74, "longitude": -104.99}
}
```

`wind_dir_deg` is `null` for a calm hour, which has no direction.

`outdoor` is `null` and `forecast`/`timeline` are empty when the weather
service can't be reached; `problems` says why and `decision` is a
`wait_until` with cause `no_forecast`. One exception: if the windows are open
and the house is at its comfort floor, `decision` is still a `close`, since
that needs no forecast. When a refresh fails, the last forecast is used for a
few hours before it comes to that.

Other `problems` don't stop the advice. Their `source` is `weather`,
`location`, `air_quality`, or on the self-hosted backend also `indoor` (the
sensor can't be read, and `indoor.source` is `fallback` once a hand-entered
or default temperature is used instead), `config` (a mistake in
`config.yaml`) or `storage` (nothing can be written).

`indoor.temperature_f` is the reading itself. A typed-in reading is only true
when it is typed, so BreezeBot works out where the house has probably got to
since: down with the windows open, back up during the next day, never above
what was typed. That is `indoor.estimate_f`, and it is what the decision and
the timeline use. It is `null` when a sensor supplies the reading.

`target_f` is the target the decision uses: today's, and from 17:00 on
tomorrow's, because a day's target is the temperature wanted by that morning.

`windows_state.opens_at` is set when the last "open" named an hour that was
still ahead. Until then the windows are shut, even though `last_action` is
already `open`.

Decision causes — `open`: `cooling`. `close`: `comfort_floor`, `air_quality`,
`humidity`, `wind`, `too_cold`, `warmup`, `rain`, `gusts`. `wait_until`:
`no_forecast`, `not_yet` (has `open_at`), `at_target` (windows shut and the
house already as cool as wanted), `no_windows`, `windows_blocked`,
`not_useful`, `no_opportunity`. Treat the list as open: show `reason` for a
cause you don't recognise.

An `open` can arrive up to two hours before `open_at` (so it lands before
bedtime, not in quiet hours). `title` is always the bare verb ("Open the
windows"); compare `open_at` with `now` to say "at 10 PM". Notifications do
this themselves: their title reads "Open the windows at 22:00".

A `close` with a non-empty `windows` list means "close just these".

## Preferences

### `GET /api/preferences`

```json
{
  "location": {"address": "…", "latitude": 39.74, "longitude": -104.99, "timezone": "America/Denver"},
  "preset": "comfort_first",        // comfort_first | energy_saver | cool_sleeper | custom
  "schedule": {"mon": {"target_f": 72.0, "leave_at": "07:30", "home_all_day": false}, "…": {}},
  "comfort_floor": {"min_indoor_f": 70.0},
  "prefs": {"hysteresis_f": 2.5, "min_tolerable_outdoor_f": 55.0,
            "quiet_hours_start": "22:30", "quiet_hours_end": "06:00"},
  "warnings": {"warn_on_rain": false, "max_rain_chance_pct": 20.0,
               "warn_on_gusts": false, "max_gust_mph": 18.0,
               "bad_wind_sector_deg": null},          // or [from°, to°]
  "gating": {"max_dew_point_f": null, "max_aqi": null, "aqi_provider": "auto",
             "airnow_key_set": false, "purpleair_key_set": false},
  "windows": [{"id": "all", "name": "All windows", "exposure": "exposed",
               "security": "secure", "on_bad_wind_sector": false}],
  "indoor": {"source": "manual", "temperature_f": 76.0, "updated_at": "…", "default_f": 72.0},
  "notifications": {
    "services": ["web_push"],
    "available": ["web_push", "ntfy", "pushover", "email", "console"],
    "ntfy_topic": null, "ntfy_server": "https://ntfy.sh",
    "pushover_configured": false,
    "email": {"to_addr": null, "from_addr": null, "smtp_host": null, "smtp_port": 587,
              "username": null, "starttls": true, "password_set": false},
    "web_push": {"public_key": "B…", "subscriptions": 1}
  },
  "onboarded": true,
  "can_save": true
}
```

`location` is `null` before setup. Secrets (API keys, tokens, passwords)
are write-only: the document only says whether they are set.

The hosted backend's `notifications.available` holds `web_push`, `ntfy`
and `email`, less any the deployment hasn't been set up to deliver; its
`email` object is just `{"to_addr": "<account email>"}`, and
`indoor.source` is always `manual`.

### `PUT /api/preferences`

A partial document. Only the sections you send change, and within a section
only the keys you send — except `windows`, which replaces the list, and
`location`, where sending an `address` or coordinates replaces the place
outright. Returns the full updated document. `422` with a readable
`detail` if anything doesn't validate; nothing is saved in that case. The
self-hosted backend answers `409` while `config.yaml` has a mistake in it,
rather than write over an edit someone is still making.

- `{"preset": "cool_sleeper"}` applies that preset's target, comfort floor
  and outdoor minimum. Editing those by hand afterwards flips `preset` to
  `custom` (or to whichever preset the numbers now match).
- `notifications.ntfy_topic` is up to 64 letters, digits, hyphens or
  underscores, which is what ntfy takes.
- `{"notifications": {"services": ["web_push"]}}` generates VAPID keys on
  the self-hosted backend if there aren't any yet.
- Writable secrets: `gating.airnow_api_key`, `gating.purpleair_api_key`,
  `notifications.pushover_user_key`, `notifications.pushover_app_token`,
  `notifications.email.password` (self-hosted only).
- `{"onboarded": true}` marks setup as finished.

### `GET /api/presets`

```json
{"presets": [{"key": "comfort_first", "name": "Comfort first",
              "tagline": "70–74°F, the ASHRAE 55 comfort band", "description": "…",
              "target_f": 72.0, "min_indoor_f": 70.0,
              "min_tolerable_outdoor_f": 55.0, "band_f": [70.0, 74.0]}]}
```

`custom` has `null` for every number.

## Location and readings

### `POST /api/location/lookup`  — body `{"address": "…"}`

Resolves a US address with the Census geocoder and checks the National
Weather Service covers it. Saves nothing; follow with `PUT /api/preferences`.

```json
{"matched_address": "…", "latitude": 39.74, "longitude": -104.99,
 "timezone": "America/Denver", "forecast_available": true, "detail": null}
```

`422` if the address can't be found.

### `POST /api/indoor-temp`  — body `{"temperature_f": 74.5}`

Sets the manually entered indoor temperature. → `{"ok": true, "indoor_f": 74.5}`

## History

### `GET /api/history?days=30`  (1–365)

One event per *change* in the recommendation, newest first, and at most the
newest 500. `indoor_f` is the number the decision was made with (see
`indoor.estimate_f` above). `outdoor_f` is `null` for a close that was sent
while the weather service was down.

```json
{"days": 30,
 "events": [{"ts": "…", "action": "open", "cause": "cooling", "title": "Open the windows",
             "reason": "…", "windows": ["bedroom"], "indoor_f": 76.0, "outdoor_f": 64.0,
             "notified": true}],
 "summary": {"days": 30, "open_notifications": 12, "close_notifications": 11,
             "nights_with_cooling": 12, "open_hours": 96.5}}
```

`summary` counts every notification of the period, including any past the 500
listed. `open_hours` runs from each opening to its close, or to the time the
household leaves if that comes first, since no close is sent then.

### `GET /api/savings`  (self-hosted)

The thermal model fitted from the local data log and the savings estimate.
`{"model": null, "reason": "…"}` until there is about a day of data. The
hosted backend always returns `{"model": null, "reason": "hosted"}`.

## Notifications

| Endpoint | Body | Result |
|---|---|---|
| `GET /api/push/public-key` | — | `{"public_key": "B…"}`, or `404` if web push isn't set up |
| `POST /api/push/subscribe` | a browser `PushSubscription` (`endpoint`, `keys.p256dh`, `keys.auth`) | `{"ok": true, "added": true, "total": 1}` |
| `POST /api/push/unsubscribe` | `{"endpoint": "…"}` | `{"ok": true, "removed": true}` |
| `POST /api/notifications/test` | — | `{"ok": true, "services": […]}`: the channels that took it. If some didn't, `problems` lists why. `502` if none did |

Push payloads are JSON: `{"title": "…", "body": "…"}`, optionally with
`"tag"` (messages with the same tag replace each other; default
`"breezebot"`) and `"url"` (the page to open when the notification is
tapped; default the app's start page).

## Hosted only: accounts

Sessions are an HTTP-only, `Secure` cookie (`bb_session`), valid 30 days and
renewed as it's used. Every state-changing request must carry
`Content-Type: application/json` and, when the app is served from a
different origin than the API, an `Origin` the Worker is configured to allow.
Over plain `http://` anywhere but on this computer it is refused with `403`
`https_required`.

| Endpoint | Body | Result |
|---|---|---|
| `POST /auth/google` | `{"credential": "<Google ID token>"}` | session |
| `POST /auth/apple` | `{"id_token": "<Apple ID token>", "nonce": "…", "name": "…"}` | session |
| `POST /auth/magic-link/send` | `{"email": "…"}` | `{"ok": true}`, whether or not the address is known. `429` after 5 an hour from one network, or 15 in all, to the same address; `502` if the mail service fails |
| `POST /auth/magic-link/verify` | `{"token": "…"}` | session |
| `POST /auth/link` | `{"link_token": "…"}` (signed in) | attaches the pending sign-in method to this account |
| `POST /auth/logout` | `{"endpoint": "…"}`, optional | `{"ok": true}`. `endpoint` is this browser's push subscription, which is forgotten along with the session |
| `DELETE /api/account` | — | deletes the account and everything stored for it (see "What is stored" in `DEPLOY.md`) |

These also answer `429`, counted per hour: 20 sign-in links and 60 sign-ins
from one network, 30 address lookups and 10 test notifications by one person.
`PUT /api/preferences` answers `409` if two saves keep colliding, and
`POST /api/notifications/test` answers `422` while no channel is switched on.

"session" means: sets the cookie and returns
`{"ok": true, "user": {"id", "email", "name", "methods": […]}, "needs_onboarding": bool}`.

**Linking.** If you sign in with Google or Apple and an account with the
same email already exists under a different method, no second account is
created. The response is

```json
409 {"error": "link_required", "detail": "…", "email": "you@example.com",
     "existing_methods": ["google"], "link_token": "…"}
```

Sign in with one of `existing_methods`, then `POST /auth/link` with the
`link_token` (valid 15 minutes) to attach the new method. A magic link
needs no prompt: clicking it proves you own the address, so it signs you
into the existing account.

Magic-link tokens are single-use and expire after 24 hours. Only a hash
of each token (and of each session id) is stored. The emailed link is the
app's own address with the token in the query string,
`https://<app>/?magic_token=<token>`; the app takes the token out of the
address bar and posts it to `/auth/magic-link/verify`.

For local development only, a Worker started with `DEV_MAGIC_LINKS="true"`
also returns the link in the send response (`{"ok": true, "dev_link":
"…"}`) so no mail has to be sent. It only works for requests to
`localhost`; on a deployed Worker it is ignored.

## Self-hosted only: endpoints from the first app

Still served for old installs and scripts: `GET /api/state`,
`GET /api/forecast`, `GET /api/schedule`, `POST /api/schedule/{day}`,
`POST /api/geocode` (looks up **and saves**), `GET /api/vapid-public`,
`POST /api/subscribe`, `POST /api/unsubscribe`, `GET /healthz`. They answer as
they used to, with some additions: `/api/forecast` covers 24 hours, and
`/api/state` lists `problems` and answers `409` until there is a location.

`POST /api/quit` stops the desktop app. It needs a JSON content type, and
answers `409` when BreezeBot runs as a service.
