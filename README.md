# Afterwatcharr

Track which **Emby** users watched media in **Radarr** and **Sonarr**, apply append-only managed tags (e.g. `watched-alice`) across all matching `*arr` instances, and browse/export watch history and stats in a Radarr/Sonarr-style Django web UI.

See [CONTEXT.md](CONTEXT.md) for the domain glossary and [docs/adr/](docs/adr/) for architecture decisions.

## Key Features

- **Hybrid Emby ingestion** (`ADR-0002`):
  - Real-time Emby webhooks (`library.new`, `playback.stop`, `item.markplayed`, `item.markunplayed`) authenticated via shared secret (`X-Afterwatcharr-Token` header, `Authorization: Bearer ...`, or `?token=...`). Enable `library.new` to add movies, series, and episodes as they arrive; watches also add missing media immediately. If a webhook only supplies an Emby item ID, configure the Emby API in Settings so Afterwatcharr can fetch the missing metadata.
  - Core Emby API backfill for current `Played = true` items and latest `LastPlayedDate`.
  - Optional Emby **Playback Reporting** plugin import (configurable completion threshold, default 90%).
  - Built-in hourly Sync All: refreshes Radarr/Sonarr, backfills Emby, and relinks unmatched watches and retries managed tags. It runs shortly after startup if overdue, so it catches up after downtime; manual syncs reset the hourly timer.
  - 5-minute deduplication window across all sources.
- **Append-only watch records & managed tags** (`ADR-0001`):
  - Watch records are never deleted when an item is marked unplayed in Emby.
  - Uses Radarr/Sonarr v3 atomic tag-add editor endpoints (`applyTags: "add"`), never clobbering manual tags.
  - Sonarr series are tagged after ≥1 watched episode; full episode-level watch state is stored internally.
- **Multi-instance `*arr` support**: Link and tag multiple Radarr/Sonarr instances (e.g., 1080p and 4K) using TMDb/IMDb/TVDb provider IDs. Unmatched items remain in Afterwatcharr for complete stats.
- **Web UI**: Dashboard, Movies & Series (poster/table toggle + Series → Season → Episode drilldown), Users (ignorelist & tag slug override), History/Activity with CSV/JSON export and an auto-refreshing Activity Log, and Settings & Status with **Sync All**. Activity and sync status refresh every five seconds while visible and retry failed updates automatically.

For Emby Webhooks, use `application/json` if a request content type is offered. The endpoint also accepts form-encoded `data` containing JSON (`application/x-www-form-urlencoded` or `multipart/form-data`). Enable the event types above and include the shared secret in the URL or an authentication header.

## Bootstrap Environment Variables

Runtime configuration (Emby URL/API key, `*arr` instances, tag prefix, completion threshold, ignorelist) is stored in the database and managed via the Web UI. Only bootstrap settings live in env vars:

| Variable | Default | Purpose |
| --- | --- | --- |
| `DJANGO_SECRET_KEY` | random | Set a persistent value in Kubernetes |
| `DJANGO_ALLOWED_HOSTS` | `localhost,127.0.0.1,afterwatcharr` | Comma-separated allowed hosts |
| `DJANGO_CSRF_TRUSTED_ORIGINS` | *(empty)* | Comma-separated origins for HTTPS ingress |
| `WEBHOOK_SECRET` | *(empty)* | Required shared secret for `/webhooks/emby/` |
| `LOG_LEVEL` | `INFO` | Application log level: `DEBUG`, `INFO`, `WARNING`, `ERROR`, or `CRITICAL` |
| `AUTO_SYNC_ENABLED` | `true` | Set `false` to disable the built-in scheduler; manual syncs remain available |
| `AUTO_SYNC_INTERVAL_SECONDS` | `3600` | Interval between automatic syncs (minimum 60 seconds) |
| `ADMIN_USERNAME` / `ADMIN_PASSWORD` | *(empty)* | Optional idempotent initial admin bootstrap |
| `DB_ENGINE` | `sqlite` | `sqlite`, `mariadb`, `mysql`, or `postgres` |
| `SQLITE_PATH` | `/data/db.sqlite3` | Path when `DB_ENGINE=sqlite` |
| `DB_NAME` / `DB_USER` / `DB_PASSWORD` / `DB_HOST` / `DB_PORT` | — | Used for MariaDB / Postgres |
| `SESSION_COOKIE_SECURE` / `CSRF_COOKIE_SECURE` | `false` | Set `true` behind HTTPS |
| `TZ` | `UTC` | Display timezone |

Operational logs include sync run IDs and triggers, `*arr` instance names, and HTTP failure statuses without API keys or tokens. Expected missing Emby items return at `DEBUG`; set `LOG_LEVEL=DEBUG` to see them. The Activity Log remains focused on sync and media events rather than every diagnostic.

## Local Development

```bash
uv venv && source .venv/bin/activate
uv pip install -e '.[dev]'
export DJANGO_DEBUG=true
export WEBHOOK_SECRET=dev-secret
python app/manage.py migrate
python app/manage.py createsuperuser
python app/manage.py runserver
```

The built-in scheduler runs in the Django development server and in Gunicorn workers when started with `--config python:afterwatcharr.gunicorn`. The Docker image configures it automatically. Multiple workers or replicas share a database-backed lease so only one sync runs at a time; a crashed sync's lease expires after two minutes. The latest run and its trigger are shown in Settings & Status.

Run checks:

```bash
pytest
ruff check app
```

## Management Commands

- `python app/manage.py sync_all` — Run full `*arr` sync + Emby backfill + unmatched relink + managed tag reconciliation (also triggered from the Web UI **Sync All** button and the built-in scheduler).
- `python app/manage.py bootstrap_admin` — Create the initial admin account from `ADMIN_USERNAME`/`ADMIN_PASSWORD` if it does not already exist.
