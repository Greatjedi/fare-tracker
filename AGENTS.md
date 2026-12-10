# AGENTS.md — runbook for setting up flight-tracker

You are a coding agent helping a human self-host this fare tracker. Follow
the numbered steps **in order**; every step ends with a verify command that
must pass before you move on. Context: FastAPI + SQLite + a static PWA
frontend; all routes/carriers/thresholds live in `config.yaml`; all secrets
and cadence live in `.env`. Prices are SGD only.

Before starting, read `README.md` and skim `app/config.py` (the `Settings`
class lists every env var and its default).

## 1. Check the prerequisites

```bash
docker --version && docker compose version && docker info >/dev/null && echo OK
```

Verify: prints `OK`. If Docker is missing, stop and tell the human to install
Docker Engine + the Compose plugin.

## 2. Get the code

```bash
git clone <repo-url> flight-tracker && cd flight-tracker
```

Verify: `ls Dockerfile docker-compose.yml config.yaml .env.example` shows all
four.

## 3. Create `.env`

```bash
cp .env.example .env
```

Verify: `test -f .env && echo OK`.

**Never commit `.env`, never echo its contents into a shared transcript.**
The defaults work to start. `FLIGHT_PROVIDER=auto` uses Skiplagged first and
Google Flights (via the `flights` library) as fallback — no API key needed.
SerpApi stays inert unless `SERPAPI_API_KEY` is set.

## 4. Edit `config.yaml` for the human's cities

Set at minimum:

- `origin` / `origin_name` — the human's home airport code and display name.
- `destinations` — one entry per destination. Two accepted forms:
  - plain: `KUL: [KUL]` (display name = code)
  - rich: `TYO: {name: Tokyo, airports: [NRT, HND], ...}`
- For each destination decide:
  - **`full_service:`** (route → carrier codes) — which full-service airlines
    to price for that route; replaces `primary_carrier` for that route. These
    are the "is it worth it" fares the dashboard is about.
  - **`rivals:`** (route → cabin → codes) — the budget/LCC carriers to price
    alongside as the comparison floor, per route and cabin. An empty list
    means "primary only". Explain to the human: full-service fares include a
    checked bag; rivals are priced *plus* a bag (from `carriers:` baggage
    fees) so the comparison is honest.
- `range_scan:` / `budget_carriers:` — the bundled config scans every
  airline except the budget ones (`mode: all_airlines`), so `full_service:`
  matters only for the near-date check and for `mode: per_carrier`. Add any
  budget airline that serves the human's routes to `budget_carriers` so it is
  never counted as full-service.
- `carriers:` — one entry per carrier used anywhere above, with
  `is_full_service` (true/false) and a `baggage:` block (`checked_included`,
  `checked_kg`, `extra_bag_fee_sgd_per_leg`, ...). **If you cannot confirm a
  fee on the airline's own page, set `verified: false`** — the UI surfaces
  that flag so an unverified fee is never presented as fact.
- `thresholds:` — alert targets per route/cabin (SGD). Optional now; the
  human can also set their own in the page later.

Keep to **~20 destinations max** — more makes the daily check rude to the
data sources.

Verify: `python3 -c "import yaml,sys; d=yaml.safe_load(open('config.yaml')); print(sorted(d['destinations']))"` prints the destination codes.

**Adding a city later** (the human asks for one more destination): add it to
`destinations`, `full_service`, `rivals` and `thresholds` (plus any new
carrier under `carriers:`), restart (`docker compose restart fare-tracker`,
which also creates the new city's default targets), then price just that city
instead of waiting for the next daily check, one command at a time:
`docker compose exec fare-tracker python -m app.cli poll --once --routes PER`
then `... scan-range --routes PER`. The other cities keep their data.

## 5. Photos (optional — skip for a plain setup)

Source CC-licensed photos from Wikimedia Commons (search
`commons.wikimedia.org` for city + subject; prefer authors who licence
CC BY / CC BY-SA). Save full size and a thumbnail under `frontend/photos/`,
then set per destination in `config.yaml`: `photo`, `thumb`, `photo_alt`
(describe the image for screen readers), `photo_credit` (author + licence,
e.g. `"Basile Morin, CC BY-SA 4.0"`). **Keep the credits** — the licences
require them. Omit all four fields and the page shows the built-in fallback
banner instead; that is a valid choice.

Verify: for each destination with photos, `ls frontend/photos/<files>` exists.

## 6. Build and start

```bash
docker compose up -d --build
```

Verify: `docker compose ps` shows `fare-tracker` running (give it ~15 s for
the healthcheck to go `healthy`).

## 7. Health check

```bash
curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:8000/
curl -s http://127.0.0.1:8000/api/health
```

Verify: the page returns `200`. `/api/health` returns `503 {"detail":"no data
yet"}` until the first check in step 8 has run — that is expected on a fresh
install. After step 8 it returns 200 JSON (`status` is `ok`, or `degraded`
when some routes came back empty).

## 8. First data pull — two commands, ONE AT A TIME

```bash
docker compose exec fare-tracker python -m app.cli poll --once
```

Verify: exits 0 and prints fare results. Then, once and only once it has
finished:

```bash
docker compose exec fare-tracker python -m app.cli scan-range
```

Verify: exits 0 and prints calendar results. **Each takes minutes** (8-second
spacing between Google Flights calls, by design). Never run them in parallel
with each other or with the scheduled poll — overlapping scans get throttled.

## 9. Open the page

Tell the human to open <http://127.0.0.1:8000> and check the destination
cards show fares, not just the fallback banner.

Verify: `curl -fsS http://127.0.0.1:8000/api/summary | head -c 300` returns
JSON with fare data.

## 10. Set targets

The human sets their own target per destination in the page (target button,
top right). Those are saved in that browser only; `config.yaml`
`thresholds:` are the server-side defaults everyone starts with, and they
drive the owner notifications (ntfy/Telegram). Phone alerts use each
visitor's own targets. The *Price history* button on each destination
suggests a target.

Verify: `curl -fsS http://127.0.0.1:8000/api/thresholds` shows the rows.

## 11. Notifications (optional)

**Phone alerts (web push)** are on by default (`PUSH_ENABLED=true`) and need
no keys: the server creates `data/vapid_private.pem` on first start. They
only work when the page is served over HTTPS (step 12) or opened at
`http://127.0.0.1:8000` on the same device; on iPhone the page must be added
to the Home Screen first (iOS 16.4+). The human taps the bell next to a
target, allows notifications, then taps *Send a test*.

Verify: `curl -fsS http://127.0.0.1:8000/api/push/key` returns
`{"publicKey": ...}`, and
`docker compose exec fare-tracker python -m app.cli push-alerts --dry-run`
prints JSON counts. **Never print or commit `data/vapid_private.pem`.**

**Owner notifications:** for ntfy, set `NTFY_TOPIC_URL` in `.env` (any unique
topic string, or a full ntfy server URL). For Telegram: set BOTH
`TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`. Then `docker compose up -d` to
apply. Leave empty for dashboard-only.

Verify: trigger a test poll (`docker compose exec fare-tracker python -m app.cli poll --once`) or send a test notification per the human's provider docs.

## 12. Public hosting (optional, human's call)

Tunnel `http://127.0.0.1:8000` (e.g. Cloudflare Tunnel — no open ports).
Set `SITE_URL` in `.env` to the public origin, then `docker compose up -d`.
**Keep the non-GET routes behind auth or local-only**: `PUT /api/thresholds`
and `POST /api/poll/trigger` change server state. The one exception, only if
the human wants visitors to use phone alerts: exactly
`POST /api/push/subscribe`, `/api/push/unsubscribe` and `/api/push/test` may
be public (they carry their own size cap, host allowlist and rate limits).
Behind a tunnel or proxy, set `TRUST_PROXY_HEADERS=true`. Ask the human
before opening them.

Verify: `curl -fsS https://<their-domain>/api/health` returns 200 (or auth
challenges it, if they put auth in front).

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| Empty fares / a route missing | Google or Skiplagged throttling | Wait a few hours; don't re-run in parallel; keep `FLI_CALL_SPACING_SECONDS=8` |
| `port is already allocated` / bind fails | Something else on 127.0.0.1:8000 | Change the host side in `docker-compose.yml` (e.g. `"127.0.0.1:8080:8000"`) and `up -d` |
| `Permission denied` writing `./data` | Host `data/` owned by another uid (container runs as uid 1000) | `chown -R 1000:1000 data/` on the host, then `docker compose restart fare-tracker` |
| Healthcheck `starting` forever | Container still booting (<15 s) or crash-loop | `docker compose logs fare-tracker --tail 50` |
| Bell shows "Notifications are blocked" | The human pressed Block earlier | Site settings in the browser → Notifications → Allow, then reload |
| No alerts on iPhone | Page opened in a Safari tab | Share → Add to Home Screen, open from there, tap the bell again |
| Android phone (Termux): `pip install` fails with "Failed to determine Android API level" | maturin needs the API level | `export ANDROID_API_LEVEL=$(getprop ro.build.version.sdk)` and re-run — full phone recipe in README |
| Fares look wrong (round trips priced as one-way) | Known `fli` quirk on long-haul | Cross-check on the airline site before trusting |

## Rules

- **Never commit `.env` or `data/`** (both are gitignored — keep it that way).
- **Keep checks sequential and polite**: one poll or scan at a time, ~20
  destinations max, 8 s provider spacing. Parallelism gets throttled, not
  faster.
- **Keep the photo credits** in `config.yaml` and `CREDITS.md` whenever
  Commons photos are used — the licences require attribution.