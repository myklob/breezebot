# BreezeBot

When the air outside is cooler than your house, free cooling is sitting
right outside. BreezeBot watches the local forecast and tells you when to
open the windows and when to close them, so the house reaches the
temperature you want without running the air conditioner.

It sends one message when it's time to open up and one when it's time to
close. The rest of the time it stays quiet.

(The Python package and command are still called `nightcool`, the
project's first name. `breezebot` works as a command too.)

## What it does

Every 15 minutes BreezeBot:

1. Gets the hourly forecast for your address from the National Weather
   Service (free, no key, US only).
2. Compares outdoor temperature with indoor temperature and with tonight's
   target from your weekly schedule.
3. Says **open** when outside is cool enough to help, **close** when it
   stops helping (it warms up, or the house reaches your comfort floor), and
   otherwise nothing. If it warms up shortly before you leave the house, it
   leaves you to close up on the way out.
4. If you've switched them on, also checks humid air (dew point), air
   quality, rain, wind gusts and wind direction before letting the outside
   in.

## Three ways to run it

| | Who it's for | Account |
|---|---|---|
| **Installer** (Windows, macOS, Linux) | You want it on your own computer and don't want to touch a terminal. See [docs/INSTALL.md](docs/INSTALL.md). | None |
| **Python** (any computer, a Raspberry Pi, a small server) | You're comfortable with `pip`. Quickstart below. | None |
| **Hosted** (Cloudflare Workers) | You want it on your phone with nothing running at home. Someone deploys it once ([docs/DEPLOY.md](docs/DEPLOY.md)); everyone else signs in with Google, Apple or an emailed link. | Yes |

Running it yourself never needs an account or a cloud service.

## Quickstart (Python)

Needs Python 3.11 or newer.

```bash
git clone https://github.com/myklob/breezebot
cd breezebot
python3 -m venv .venv && source .venv/bin/activate
pip install -e .

nightcool run --open-browser
```

The app opens at <http://127.0.0.1:8765> and walks you through setup:
address, a comfort preset, your week, notifications, and optional
warnings. It takes about two minutes. Your settings are kept in
`config.yaml` in the folder you ran the command from.

Prefer the terminal? `nightcool init --address "1234 Main St, Denver CO"
--preset energy_saver` writes that file for you first.

Useful commands:

```bash
nightcool check          # what would it say right now? (sends nothing)
nightcool forecast       # the hourly forecast as a table
nightcool set-indoor 74  # tell it the indoor temperature
nightcool test-notify    # send a test message
nightcool presets        # list the comfort presets
```

`nightcool run` is everything in one process. `nightcool daemon` (polling
only) and `nightcool serve` (app only) still exist if you want them
separate, and `nightcool poll-once` suits cron.

### On a Raspberry Pi or home server

`./install.sh --service` installs it for your user and keeps it running.
[docs/INSTALL.md](docs/INSTALL.md) also has the steps for a system-wide
service. To reach the app from your phone, set `web.host: 0.0.0.0` in
`config.yaml`. There is no login on a self-hosted
copy, so only do that on a network you trust.

## The app

- **Dashboard.** One headline (*Open the windows*, *Close the windows*,
  *Open at 10:00 PM*…), the reasons for it directly underneath, current
  readings, and a 24-hour chart of what the house is expected to do.
- **History.** Each time the advice changed, and how many nights the
  windows did the air conditioner's job.
- **Settings.** Address, comfort, weekly schedule, notifications,
  warnings, windows.

It installs to a phone's home screen like an app.

## Settings

Everything below can be changed in the app or in `config.yaml`, except where
the indoor temperature comes from, which is only in the file. The app writes
its changes back to the file, and edits to the file are picked up without a
restart (apart from `web.host`, `web.port` and `web.cors_origins`).
[`config.example.yaml`](config.example.yaml) shows every setting.

### Comfort presets

`nightcool init --preset <name>`, or pick one in the app.

| Preset | Night target | Close up below | Basis |
|---|---|---|---|
| `comfort_first` (default) | 72°F | 70°F | ASHRAE 55 comfort band, 70–74°F |
| `energy_saver` | 68°F | 64°F | DOE's 68°F / 78°F setpoints: bank as much cool as possible |
| `cool_sleeper` | 65°F | 62°F | For people who sleep cold |
| `custom` | yours | yours | Set every number yourself |

### Weekly schedule

Each day has a target temperature and either a time you usually leave or
"home all day". If the house warms up well before you leave, BreezeBot tells
you to close up. Otherwise, close the windows on your way out.

```yaml
schedule:
  mon: { target_f: 68, leave_at: "07:30" }
  fri: { target_f: 68, leave_at: "16:30" }
  sat: { target_f: 65, home_all_day: true }
```

```bash
nightcool set-target weekdays 68
nightcool set-leave-time fri 16:30
```

### Humid air and air quality

Off until you set a number. These apply to the whole house.

```yaml
gating:
  max_dew_point_f: 60   # keep closed when the outdoor dew point is above this
  max_aqi: 100          # keep closed when the US AQI is above this
```

A 70°F night sounds fine until the dew point is also 70°F: the air coming
in is saturated, it feels like a swamp, and the damp stays in the house.
A dew point of 60°F is comfortable, 65°F is sticky, 70°F is oppressive.

Air quality comes from the first of these that answers:

| Provider | Key | Notes |
|---|---|---|
| [AirNow](https://docs.airnowapi.org/) | free key, `gating.airnow_api_key` | The EPA's official readings |
| [PurpleAir](https://develop.purpleair.com/) | key, `gating.purpleair_api_key` | Neighbourhood sensors, with the EPA's correction applied; good during wildfire smoke |
| Open-Meteo | none | Works with no setup; modelled rather than measured |

With no keys BreezeBot uses Open-Meteo, so the air-quality check works out
of the box.

(`max_dew_point_f` used to live under `warnings`. Old config files that
have it there still load.)

### Warnings

Also off by default. These are per window, so a sheltered window can stay
open in rain that closes an exposed one.

```yaml
warnings:
  warn_on_rain: true
  max_rain_chance_pct: 20
  warn_on_gusts: true
  max_gust_mph: 18
  bad_wind_sector_deg: [225, 315]   # wind from this arc: smoke, a highway, a grill
```

### Windows

One entry is enough. List more if they differ:

```yaml
windows:
  - { id: bedroom, name: "Bedroom", exposure: exposed, security: secure }
  - { id: bath, name: "Bathroom", exposure: tiled, security: secure }
  - { id: office, name: "Office", exposure: covered, security: unsecure }
```

`exposure` is what rain does there (`exposed`, `covered` by an eave,
`tiled` where it doesn't matter). `security: unsecure` means loose papers
or light curtains that gusts would scatter. Set `on_bad_wind_sector: true`
on the windows that face your bad wind direction and only those are
skipped; set it on none and the whole house stays closed when the wind is
wrong.

### Indoor temperature

BreezeBot needs to know how warm it is inside. `indoor_temp.source`:

- `manual`: you enter it in the app or with `nightcool set-indoor`. You don't
  have to keep doing it: BreezeBot works out roughly where the house has got
  to since, and says "about" when it goes by that. Enter a new reading when
  the weather turns, or when the number in the app looks wrong.
- `sensor_file`: another program writes a number (°F) to a file.
- `nest`: a Nest thermostat through Google's Smart Device Management API.
- `ble`: a Bluetooth thermometer, through a cache file its reader keeps.

If the source fails, BreezeBot says so in the app and uses its last reading
for an hour, then the last temperature you entered. A sensor file that
hasn't been written for 12 hours counts as failed (`indoor_temp.max_age_hours`).

### Notifications

Choose any number of channels:

```yaml
notifications:
  services: [web_push, ntfy]
  ntfy_topic: "breezebot-some-long-random-string"
```

- `web_push`: browser notifications. Turn it on in the app; the keys are
  made for you. Browsers only allow push on `https://` addresses and on
  `localhost`, so a phone reaching a home server over plain `http://` can't
  use it. Use `ntfy` there, or put the server behind HTTPS.
- `ntfy`: the free [ntfy](https://ntfy.sh) app. No account.
- `pushover`: needs a user key and an app token.
- `email`: through a mail server you have an account on.
- `console`: prints to the terminal, or to the journal when it runs as a
  service. The default until you pick something.

Suggestions to open are held during quiet hours (22:30 to 06:00 unless you
change `prefs.quiet_hours_*`). Messages to close always come through.

## Savings

Every reading is logged to a small local database. After about a day the
dashboard shows a rough estimate of the air conditioning the open windows
replaced. It counts each time you were told to open as 6 hours of a 3.5 kW
air conditioner at $0.17 per kWh, whatever the house.

BreezeBot also fits a small thermal model to the log (`GET /api/savings`
returns it). It has no way to know when your air conditioner is running, and
without that the fit comes out as zeros, so the estimate doesn't use it.

## What it doesn't do

- Forecasts outside the United States (the National Weather Service is the
  only weather source).
- Open or close anything itself. It tells you; you do it.
- Know whether you actually opened the windows. It assumes you did what it
  said.

## How it's built

```
src/nightcool/engine.py      the decision: a pure function, no I/O
src/nightcool/providers/     weather (NWS), air quality, indoor temperature, geocoding
src/nightcool/notifiers/     web push, ntfy, Pushover, email, console
src/nightcool/web/           the REST API (FastAPI) and the web app (static/)
workers/                     the hosted backend: the same engine in TypeScript,
                             an API Worker and a 15-minute cron Worker
docs/API.md                  the REST contract both backends serve
```

The engine exists twice, in Python and in TypeScript. A shared set of about 600
recorded cases (`tests/fixtures/engine_corpus.json`) keeps them honest:
both test suites run every case and must give the same answer.

One known difference: the TypeScript engine treats the house's UTC offset
as fixed for the span of one forecast, so in the hours around a
daylight-saving change its leave-time arithmetic can be an hour off. The
Python engine uses full time-zone rules.

## Development

```bash
pip install -e ".[dev]"
pytest                               # Python
node --test "tests/web/*.test.mjs"   # web app logic
cd workers && npm install && npm test && npm run typecheck   # hosted backend
```

If you change the engine's behaviour, regenerate the shared cases with
`python -m tests.corpus --write` and make the TypeScript port agree.

The plan this work followed, and where each part stands, is in
[docs/IMPLEMENTATION_PLAN.md](docs/IMPLEMENTATION_PLAN.md).
