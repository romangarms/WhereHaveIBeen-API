# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Flask API for user registration and Traefik ForwardAuth, validating OwnTracks Basic Auth credentials against a SQLite database. Deployed via Docker on a Mac Mini homelab behind Traefik reverse proxy.

## Build and Run

```bash
# Install dependencies locally
pip install -r requirements.txt

# Run locally (uses waitress production server)
python app.py

# Build and run with Docker (from ~/owntracks, where docker-compose.yml lives)
docker compose up -d --build usermanagement-api
```

**Deploying changes:** the compose service builds directly from this working
tree — `~/owntracks/docker-compose.yml` sets
`build.context: /home/romangarms/Documents/GitHub/WhereHaveIBeen-API`. There is
**no separate clone in `~/owntracks` and no `git pull` step**; `--build` picks up
whatever is currently in this directory. So the deploy is:

```bash
# 1. ALWAYS back up the DB first (see warning below)
cp ~/owntracks/usermanagement-data/users.db \
   ~/owntracks/usermanagement-data/users.db.bak-$(date +%Y%m%d-%H%M%S)
# 2. Rebuild + restart (run on the Mini itself, or prefix with `ssh macmini`)
cd ~/owntracks && docker compose up -d --build usermanagement-api
```

Because the build reads the working tree rather than git, committing/pushing is
for record-keeping — it is not what deploys the code.

The app auto-creates the SQLite database on first run if it doesn't exist at the configured `DATABASE_PATH`.

## Testing Endpoints

```bash
# Health check
curl https://mini.romangarms.com/api/health

# Register a user
curl -X POST https://mini.romangarms.com/api/register \
  -H "Content-Type: application/json" \
  -d '{"username":"testuser","password":"SecurePass123!","device":"phone"}'

# Test ForwardAuth (via OwnTracks endpoint)
curl -u testuser:SecurePass123! https://mini.romangarms.com/api/0/last

# Per-user endpoints (Basic auth, validated in-handler; no ?user= is accepted)
curl -u testuser:SecurePass123! https://mini.romangarms.com/api/me/devices
# All-time track: first call returns 202 {"status":"computing"} + Retry-After; poll until 200
curl -si -u testuser:SecurePass123! https://mini.romangarms.com/api/me/track | head -20
# Closed 30-day range with a 250 m corridor (computed inline)
curl -u testuser:SecurePass123! "https://mini.romangarms.com/api/me/track?from=2026-08-01T00:00:00Z&to=2026-09-01T00:00:00Z&buffer_m=250" | jq .stats
# Open-ended range
curl -u testuser:SecurePass123! "https://mini.romangarms.com/api/me/track?from=2026-09-01T00:00:00Z" | jq '.flights.features | length'
# Heatmap grid, then force a recompute
curl -u testuser:SecurePass123! "https://mini.romangarms.com/api/me/heatmap?from=2026-09-01T00:00:00Z" | jq '.cells | length'
curl -u testuser:SecurePass123! "https://mini.romangarms.com/api/me/heatmap?from=2026-09-01T00:00:00Z&refresh=1" | jq .computed_at
# Auth paths: no credentials -> 401 with WWW-Authenticate, inactive account -> 403
curl -si https://mini.romangarms.com/api/me/devices | head -3
# Google Maps Timeline import: upload the raw export, list it, remove it
curl -u testuser:SecurePass123! -X PUT --data-binary @location-history.json \
  -H 'Content-Type: application/json' https://mini.romangarms.com/api/me/imports/google-timeline
curl -u testuser:SecurePass123! https://mini.romangarms.com/api/me/imports
curl -u testuser:SecurePass123! -X DELETE https://mini.romangarms.com/api/me/imports/google-timeline
```

Unit tests run without a recorder:

```bash
pip install -r requirements.txt -r requirements-dev.txt
pytest
```

They cover flight detection, segment grouping, buffer/union geometry, the
heatmap grid, incremental-vs-one-pass equivalence, and the auth/400 paths via
the Flask test client. Anything that touches the recorder is still checked
manually with the curl list above.

## Architecture

```
              mini.romangarms.com (HTTPS)
                        |
                     Traefik
                    /        \
        /api/*              /pub, /api/0/*
        (no auth)           (ForwardAuth)
            |                    |
  UserManagementAPI      OwnTracks Recorder
```

**ForwardAuth flow:** When a request hits OwnTracks endpoints (`/pub`, `/api/0/*`), Traefik calls `GET /auth/verify` on this API with the user's Basic Auth header. The API validates credentials against SQLite and returns 200 (with `X-Forwarded-User` header) or 401. Traefik then forwards or rejects the original request.

**Route priorities:** Traefik uses priority to resolve the `/api` prefix overlap — UserManagementAPI at priority 20 catches `/api/register` and `/api/health`, while OwnTracks at priority 10 handles `/api/0/*`.

## Server Access

The production server is a Mac Mini homelab:

- **SSH shortcut:** `ssh macmini` (configured in `~/.ssh/config`)
- **Host:** `romangos-mini-debian.local`, user `romangarms`
- **Deploy path:** `~/owntracks/` (contains `docker-compose.yml`). The API code
  is **not** cloned here — compose builds it from
  `~/Documents/GitHub/WhereHaveIBeen-API` via `build.context`.

**IMPORTANT: Always back up the SQLite database before deploying or making any changes on the server.** The database at `~/owntracks/usermanagement-data/users.db` contains all user accounts and is not replicated anywhere. A bad deployment or interrupted migration can corrupt or destroy it. Run this before every deploy:

```bash
ssh macmini "cp ~/owntracks/usermanagement-data/users.db \
  ~/owntracks/usermanagement-data/users.db.bak-\$(date +%Y%m%d-%H%M%S)"
```

```bash
# View logs
ssh macmini "cd ~/owntracks && docker compose logs -f usermanagement-api"

# Inspect database
ssh macmini "docker exec usermanagement-api python3 -c \"
from app import app, db
from models import User
with app.app_context():
    for u in User.query.all():
        print(f'{u.username}: active={u.is_active}')
\""
```

## Configuration

All via environment variables (see `.env.example`):

| Variable | Default | Notes |
|----------|---------|-------|
| `PORT` | `5002` | Waitress server port |
| `DATABASE_PATH` | `/data/users.db` | SQLite file path |
| `LOG_LEVEL` | `INFO` | Python logging level |
| `ENFORCE_USER_ISOLATION` | `true` (in compose) | **Now redundant** — per-user read isolation is enforced unconditionally in code (`/auth/verify`). The env var is no longer read; kept in compose only as documentation of intent. |
| `TRACK_CACHE_DIR` | `/data/tracks` | Per-user track/heatmap cache (`<dir>/<username>/<key>.pkl` + `index.json`). Lives on the `/data` volume so it survives restarts. |
| `TRACK_CLOSED_TTL_SECONDS` | `86400` | How long a closed-range (`to` given) entry is served before recompute. |
| `TRACK_MAX_ENTRIES_PER_USER` | `24` | LRU cap per user; open-ended all-time entries are evicted last. |
| `TRACK_INLINE_WINDOW_DAYS` | `31` | Fetch windows up to this long compute inline; longer ones run in a background thread behind a `202`. |
| `TRACK_MIN_REFRESH_SECONDS` | `15` | Open-ended entries validated this recently skip the `/api/0/last` freshness probe. Responses carry `ETag` + `Cache-Control: private, no-cache`; `If-None-Match` gets a `304`. |
| `IMPORT_DIR` | `/data/imports` | Imported history (`<dir>/<username>/<id>.pkl` + `.json` meta). On the `/data` volume. |
| `IMPORT_MAX_BYTES` | `64 MB` | Cap on one uploaded export; the body is decoded in memory. |
| `RECORDER_STORE_DIR` | `/recorder-store` | The recorder's `/store`, mounted read-write. Without it account deletion answers `500` rather than leave history behind. |
| `ADMIN_USERS` | *(empty)* | Comma-separated accounts allowed to read everyone's data through `/api/admin/*`. Empty means nobody. These names cannot be registered. |
| `ACTIVITY_DB_PATH` | `/data/activity.db` | Accepted and rejected sign-ins per username (`activity.py`). Safe to delete; it only loses troubleshooting history. |
| `WRAPPED_TZ` | `America/Los_Angeles` | Day/month/year boundaries for the year in review. |
| `WRAPPED_TTL_SECONDS` | `21600` | A summary of the current year is served this long, then refreshed in the background (stale served meanwhile). Past years never expire. |
| `WRAPPED_MIN_GROUP` | `3` | Group figures with fewer contributing accounts are withheld (`null`). |

## Key Design Decisions

- **Waitress** as WSGI server (not gunicorn) — runs in `app.py` directly, no separate process manager
- **In-memory rate limiting** — registration is limited to 10 attempts/hour per client IP; resets on container restart. The client IP is taken from the rightmost `X-Forwarded-For` entry (the address Traefik appends), since `request.remote_addr` behind the proxy is just Traefik's internal IP.
- **bcrypt** with cost factor 12 for password hashing
- **No auth on `/api/*`** — registration endpoint is open; ForwardAuth only protects OwnTracks routes. `/api/aggregate-roads` and `/api/me/*` validate Basic auth in-handler via `_require_user()`.
- **Per-user endpoints (`/api/me/devices`, `/api/me/track`, `/api/me/heatmap`)** — the recorder is only ever queried for the authenticated username. Geometry comes from `track.py` (episodic flight detection ported from the web app's `detectFlights`, buffer + dissolve in local AEQD projections); `track_cache.py` keeps one pickled entry per (user, devices, buffer, range) and extends open-ended entries incrementally by holding the streaming `DeviceTracker` state. `recorder.py` always passes `from`, because the recorder defaults an omitted `from` to six hours ago, and finds the start of history from the device's `YYYY-MM.rec` listing.
- **Stored recorder months** — `point_cache.py` keeps each device's fixes of finished UTC months in `<TRACK_CACHE_DIR>/<user>/points/`, so a new range or corridor width only downloads the current month. Only first builds read it; months expire after `TRACK_CLOSED_TTL_SECONDS`, when a lagging device reports again, and on `refresh=1` or a late-upload rebuild.
- **Single `users` table** — flat schema with `username`, `password_hash`, `owntracks_device`, `is_active`, timestamps
- **Photos (`google_photos.py`)** — `google-photos` imports (Google Photos or iCloud, same format) never join a tracker, Wrapped or all-roads. `payload()` merges it into the finished `/api/me/track` geometry, `flights` and `stats`, using photos on UTC days without an OwnTracks or Timeline fix (`entry.covered_days`), and adds one heatmap visit per cell and day. Links use the `PHOTOS_*` cutoffs in `config.py`, not the 100 km jump rule; changing one only needs a restart.
- **Imported history (`/api/me/imports/*`)** — `google_timeline.py` turns a Google Maps Timeline export into Fixes (timelinePath first; visit/activity places only for spans no path point covers, since those are often hundreds of km off; single-point spikes dropped). `imports.py` keeps each upload as its own file pair, so any one can be deleted without touching the rest, and combines them only in `load_fixes` (per source, the fullest file for each UTC day); `track_cache.update` feeds them as a pseudo-device `import:<source>` after the recorder fixes, skipping any UTC day the recorder has a fix on, so OwnTracks always wins on overlap. The import fingerprint is part of every cache key, so an upload or delete starts fresh entries; imported fixes carry no vel/alt and rely on the 100 km jump rule for flights.
- **Demo accounts (`DEMO_USERS`, default `appreview`)** — the App Store review account holds made-up history. It works like any account, but `aggregate.compute_union`, the Wrapped group totals and `/api/stats` skip it.
- **One device per hour, picked automatically** — an account's devices are usually several apps on one phone (the iOS app uploads as `whib-*`, OwnTracks as whatever the user chose), and any of them can go dark for hours. `recorder.pick_sources` uses, in each UTC hour, the device with the most distinct accurate fixes; `whib-*` only breaks ties. There is no `device` parameter (one sent by an old client is ignored). `track_cache.update`, `wrapped.compute_personal` and `aggregate.compute_union` all merge the winners into one timeline before drawing, because a tracker joins the fixes around a gap with a straight line: separate per-device trackers would draw one across every stretch another device covered. In an open-ended cache entry an hour is folded in once it has been over for `SETTLE_S` (30 min); newer fixes wait in `entry.pending`, chosen afresh on each update and drawn on top by `payload`. `entry.sources` keeps the winning rank per folded hour, and each device is re-read from its own newest fix, so a late backlog that changes a folded hour raises `StaleEntry` and the entry is rebuilt from scratch. Closed ranges decide immediately.

## Deleting an account

`account_data.delete` removes the user's folder from every kind of data in the
recorder store, plus imports, track cache and Wrapped; then the all-users shape
and group totals are recomputed. The account is deactivated first so its phone
cannot recreate the files, and the `users` row goes last so a failure can be
retried. Registration refuses a name that still has data on disk. Backups under
`~/owntracks/backups` are not touched.

## Admin endpoints

`/api/admin/*` is read-only and limited to `ADMIN_USERS` by `_require_admin()`.
Each view of positions is logged as `admin: <caller> viewed <what> of <account>`.

- `GET /api/admin/users` — each account's last report per device, sign-ins and
  `problems` (`admin.diagnose`), rejected sign-ins for unknown usernames with
  the closest real one, and `recorder_only` names (data without an account).
- `GET /api/admin/users/<name>` — the same for one account, plus its imports.
- `GET /api/admin/users/<name>/fixes?from&to` — data quality per device and day
  over at most 7 days. `rows=1` adds the newest raw fixes; it and `track` are the
  only admin responses with positions.
- `GET /api/admin/users/<name>/track` — that account's `/api/me/track`.

`activity.py` records one row per (username, outcome, upload/view) from
`/auth/verify` and `_require_user()`, because container logs are lost on every
deploy. Recording must never fail a request.

## Year in review ("Wrapped")

- `GET /api/me/wrapped?year=YYYY` — the authenticated account's year: distance by
  month/weekday/hour, longest drive, busiest day, top recorded road speed,
  highway traffic minutes, highest point, flights, towns/regions/countries,
  furthest point from home, route runs (Highway 9 to Skidpad), and "new roads"
  (this year's 500 m corridor minus the cached corridor of all earlier history).
  `202` + progress while computing (always in a background thread), `ranks`
  ("top N%") attached when the group stats exist and have ≥5 contributors.
- `GET /api/wrapped/group?year=YYYY` — totals over active accounts with ≥14 days
  and ≥50 km that year. Only sums/counts, each gated on `WRAPPED_MIN_GROUP`
  contributors; no usernames, no single-person maxima. The per-account values
  used for ranks are kept in the cache file and never served.
- Each highlight carries the map track behind it (`[[lon, lat], ...]` polylines,
  split at 20 min gaps / 50 km jumps, thinned to ≤500 points): longest drive,
  busiest day, the drive with the top speed (+ `top_point`), the worst traffic
  day (+ red `jams` segments), every route run (≤120 points each, + the route's
  `finish_point`), furthest-point day, the hour around the highest point, and the
  longest flight's line. `places.pins` (GeoNames town coordinates, aligned with
  `places.keys`), `places.top[].lat/lon` and `places.heat` (`[lon, lat, days]`
  per 0.01° cell, top 4,000) feed the pin and heat maps. ~170 KB per summary.
  The group's `top_cities` get town coordinates from those pins, and each group
  route carries its public road `line` + `finish_point` (no one's tracks).
- `coverage.first_year` (and `new_roads.first_year`) is true when the account has
  no recorder month file or imported fix before the year. Then "new roads" is the
  whole year's corridor (the prior-history track is not even fetched) and the page
  says "Every road was new" instead of a new-road figure, and outlines the days
  before the first fix. Accounts with <14 days or <50 km are left out of group
  totals and ranks but still get their own story.
- Code: `wrapped.py` (stats, route detection, cache), `places.py` (offline
  nearest-town lookup). Cache: `<TRACK_CACHE_DIR>/<user>/wrapped-<year>.json`
  and `<TRACK_CACHE_DIR>/_group/wrapped-<year>.json`.
- Data (in `geodata/`; `data/` is gitignored): `geodata/places.tsv.gz` (GeoNames cities1000, CC BY 4.0, rebuilt with
  `scripts/build_places.py`; towns under 5,000 people are skipped at load),
  `geodata/routes.json` + `geodata/hwy9.geojson` (Hwy 9 Santa Cruz–Saratoga from
  OpenStreetMap, ODbL). A run = an outing that reaches the finish (a fix within
  `touch_m`, or a straight hop between two corridor fixes passing within it) and
  drives ≥ `min_leg_km` of corridor up or down; touches merge unless the driver
  got `merge_km` away in between, so up one side and down the other is one run.
- Most phones report in iOS significant-change mode (~5 min / ~4 km between fixes
  while driving), which is why runs interpolate instead of using checkpoints,
  speeds are "fastest recorded" and must be corroborated by a neighbouring fix,
  speeds over 200 km/h (and anything within 30 min of one) count as a train, and
  traffic needs the phone's `motionactivities`. Imported history has no real
  speed, so it never feeds speed or traffic.
