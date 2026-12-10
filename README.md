# flight-tracker

A self-hosted dashboard that answers one question: **is the full-service fare
from your city worth it?**

It tracks the cheapest full-service fares (checked bag included) from your
origin to a handful of destinations, benchmarked against the budget airlines
plus a checked bag — so you compare like with like, not headline fare vs
bare fare. It checks once a day, shows the cheapest dates over the next
10 months, and compares every fare against targets you set yourself — with a
price history per destination to help you pick those targets, and optional
phone alerts when a fare drops under one. Installable as an app (PWA) on your
phone.

![flight-tracker on a phone](docs/screenshot.png)

Prices are SGD only today (the tracker was built from Singapore); the
carrier/route data all lives in `config.yaml`, so retargeting it is a config
edit, not a code change.

## Quick start

Requires Docker with the Compose plugin.

```bash
git clone <this repo> && cd flight-tracker
cp .env.example .env          # defaults are fine to start
$EDITOR config.yaml           # your origin, your destinations (see below)
docker compose up -d --build
```

Open <http://127.0.0.1:8000>. The database is created on first run.

Seed it with real prices (each command takes minutes — run them one at a
time, not in parallel):

```bash
docker compose exec fare-tracker python -m app.cli poll --once        # today's fares
docker compose exec fare-tracker python -m app.cli scan-range         # 10-month calendar
```

## Configure your cities

Everything route- and carrier-specific lives in `config.yaml`. Minimal form:

```yaml
origin: SIN
origin_name: Singapore

destinations:
  KUL: [KUL]              # plain form: display name = code, no photo
  TYO:
    name: Tokyo           # rich form: display name + airports + photo
    airports: [NRT, HND]  # both airports count as one destination
    photo: photos/tyo.jpg
    thumb: photos/tyo-s.jpg
    photo_alt: Neon signs in Shinjuku, Tokyo, at blue hour
    photo_credit: "Basile Morin, CC BY-SA 4.0"
```

The photo fields are optional — omit them and you get the built-in fallback
banner. `primary_carrier` and `tracked_carriers` name the airlines you care
about; the bundled `config.yaml` is a worked SIN example you can replace
wholesale.

Adding a city later: add it to `destinations`, `full_service`, `rivals` and
`thresholds`, restart, then price just that city instead of waiting for the
next daily check — `python -m app.cli poll --once --routes PER`, then
`python -m app.cli scan-range --routes PER` (one at a time).

## Targets, price history and alerts

**Targets.** Set your own target per destination in the page (the target
button, top right). Per-visitor targets live in your browser only; the
`thresholds:` block in `config.yaml` sets the defaults everyone starts with.

**Price history.** Every destination has a *Price history* button: low,
typical and high fares over the next 10 months, a chart of the cheapest
full-service fare for every departure date with your target drawn on it, a
suggested target (roughly the cheapest fifth of dates) with a one-tap *Use*,
and a daily trend line that grows by one point per daily check. Served by
`GET /api/history?route=HKG&cabin=ECONOMY`.

**Phone alerts (web push).** Tap the bell next to a target in the targets
sheet and allow notifications. After each daily check the server sends one
notification per target that the cheapest fare is under, e.g. *"Hong Kong
economy under S$400 — Singapore Airlines S$342 · 2 Oct – 14 Oct"*; tapping it
opens the page at that city. It never repeats the same deal: it only sends
again for a further drop of S$10 or more, or after the fare has gone back
above the target. *Send a test* in the sheet checks the whole chain.

- Needs the page on **HTTPS** (or `http://127.0.0.1` on the same device) —
  browsers refuse push on plain HTTP.
- **iPhone/iPad:** iOS 16.4 or later, and the page must be added to the Home
  Screen and opened from there; Safari tabs cannot receive alerts.
- No account, email or third-party key: the server makes its own signing key
  (`data/vapid_private.pem`, created on first start — keep it with the
  database; losing it means everyone has to tap the bell again). Messages
  are end-to-end encrypted to the browser and only ever sent to the official
  push services (Google, Apple, Mozilla, Microsoft).
- Settings in `.env`: `PUSH_ENABLED`, `VAPID_SUBJECT`,
  `PUSH_MAX_SUBSCRIPTIONS`, `TRUST_PROXY_HEADERS`. Dry run:
  `python -m app.cli push-alerts --dry-run`.

**Owner notifications (ntfy or Telegram)** for the server-side targets are
configured in `.env`; with both fields empty you just get the dashboard.

## How the daily check works — and its limits

- The container runs a scheduler (cron in `POLL_CRON`, default 09:00
  `Asia/Singapore`) that queries **Google Flights data through the
  open-source [`flights` library](https://github.com/punitarani/fli)** (via
  Skiplagged first, Google Flights as fallback when `FLIGHT_PROVIDER=auto`).
- After that it scans the next 10 months. With `range_scan.mode:
  all_airlines` (the default in the bundled config) it looks at **every
  airline except the budget ones** (`budget_carriers:` plus any carrier
  marked `is_full_service: false`), with at most one stop each way, so a
  cheaper full-service airline you never listed still shows up. It names the
  airline for the cheapest few dates and shows the connection ("via KUL").
  **Nonstop is preferred**: a one-stop fare only wins when it is at least
  S$50 and 10 % cheaper (`nonstop_min_saving_sgd` / `_pct`); otherwise the
  page shows the nonstop fare and mentions the cheaper one-stop. Searches
  that come back empty are retried (`empty_retry_passes`). Set `mode:
  per_carrier` to price only the airlines listed under `full_service:`.
- It scrapes politely: **keep to ~20 destinations max** and keep the 8-second
  spacing between provider calls (`FLI_CALL_SPACING_SECONDS`). **Never run
  checks in parallel** — two overlapping scans get you throttled, not faster
  data.
- **Empty results usually mean Google is throttling**, not that fares don't
  exist. Try again later; don't hammer it.
- The first `poll`/`scan-range` runs take minutes by design.

## Putting it online (optional)

The container only listens on `127.0.0.1:8000` — keep it that way. To reach
it from outside, tunnel it, e.g. with a Cloudflare Tunnel pointing at
`http://127.0.0.1:8000` (no open ports on your router), and set `SITE_URL` in
`.env` to the public origin so link previews work.

Note: not every route is read-only. `PUT /api/thresholds` and
`POST /api/poll/trigger` change server state — keep those behind auth, or
local-only, if you expose the dashboard. If visitors should be able to turn
on phone alerts, leave exactly these three public: `POST /api/push/subscribe`,
`/api/push/unsubscribe` and `/api/push/test`. They are built for it (8 KB
body cap, push-service host allowlist, per-IP rate limit, subscription cap,
3 tests a day per phone); behind a proxy or tunnel set
`TRUST_PROXY_HEADERS=true` so the rate limit sees real visitor IPs.

## Experimental: running it on an Android phone (Termux)

Tested on one Samsung Galaxy Note 8 (Android 9). It runs without Docker, but
treat it as a hobby setup: the phone must stay on, charging and online for
the 09:00 check.

1. Install **Termux** from F-Droid or its GitHub releases, then:
   ```bash
   pkg install git python python-cryptography rust binutils clang make cmake
   git clone <this repo> fare-tracker && cd fare-tracker
   export ANDROID_API_LEVEL=$(getprop ro.build.version.sdk)   # needed to build pydantic-core
   pip install -r requirements.txt     # ~10 min: some packages compile on the phone
   cp .env.example .env
   ```
2. Keep Android from putting it to sleep: run `termux-wake-lock` (or tap
   *Acquire wakelock* in the Termux notification), and set Termux's battery
   use to *Unrestricted* / *Don't optimise* in Android settings.
3. Start it and leave Termux open:
   ```bash
   python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
   ```
   Open <http://127.0.0.1:8000> in the phone's browser, then seed it with
   `python -m app.cli poll --once` and `python -m app.cli scan-range` in a
   second Termux session, one at a time.

Not yet proven: restarting by itself after a reboot (Termux:Boot), and other
phone brands, where battery savers are often more aggressive. iPhones cannot
self-host (iOS stops background apps); iPhone users can install someone's
hosted copy from the Home Screen instead.

## Credits

Photos (CC BY-SA, Wikimedia Commons), font, and library credits: see
[CREDITS.md](CREDITS.md).

## Licence

[AGPL-3.0](LICENSE). In short: you may run and modify this for yourself; if
you run a modified version as a public website or service, you must offer its
source code to your users.