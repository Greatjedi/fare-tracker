# flight-tracker

A self-hosted dashboard that answers one question: **is the full-service fare
from your city worth it?**

It tracks the cheapest full-service fares (checked bag included) from your
origin to a handful of destinations, benchmarked against the budget airlines
plus a checked bag — so you compare like with like, not headline fare vs
bare fare. It checks once a day, shows the cheapest dates over the next
10 months, and compares every fare against targets you set yourself.
Installable as an app (PWA) on your phone.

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

## Targets and alerts

Price alerts are driven by the `thresholds:` block in `config.yaml`
(server-side), or set your own target per destination directly in the page —
per-visitor targets live in your browser. Optional notifications (ntfy or
Telegram) are configured in `.env`; with both fields empty you just get the
dashboard.

## How the daily check works — and its limits

- The container runs a scheduler (cron in `POLL_CRON`, default 09:00
  `Asia/Singapore`) that queries **Google Flights data through the
  open-source [`flights` library](https://github.com/punitarani/fli)** (via
  Skiplagged first, Google Flights as fallback when `FLIGHT_PROVIDER=auto`).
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
local-only, if you expose the dashboard.

## Credits

Photos (CC BY-SA, Wikimedia Commons), font, and library credits: see
[CREDITS.md](CREDITS.md).

## Licence

[AGPL-3.0](LICENSE). In short: you may run and modify this for yourself; if
you run a modified version as a public website or service, you must offer its
source code to your users.