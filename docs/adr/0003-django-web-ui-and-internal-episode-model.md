# ADR-0003: Django web UI, DB-backed config, and episode-level watch model

Date: 2026-12-27

## Status

Accepted

## Context

Afterwatcharr needs a Radarr/Sonarr-style web UI for viewing who watched what and generating reports, while keeping the repo consistent with sibling Python projects (such as `webhooked`). Sonarr only supports tags at the **series** level — not per season or per episode — and automated media deletion is intentionally deferred to a future manual web UI feature.

## Decision

1. **Stack**: Python + Django + server-rendered templates + HTMX (no Node/SPA build pipeline), served with `gunicorn` and `whitenoise`, mirroring `webhooked`.
2. **Database**: SQLite on a persistent volume by default, with optional MariaDB/Postgres via environment configuration (matching `webhooked`).
3. **Configuration**: Emby and `*arr` instance connections, ignorelist, tag prefix/overrides, and completion threshold live in the database and are managed through the Web UI (matching Radarr/Sonarr). Only bootstrap secrets (DB URL, `SECRET_KEY`, webhook secret, optional initial admin) live in environment variables / Kubernetes Secrets.
4. **Auth**: Admin-only Django login (no self-signup) for the Web UI; separate shared secret for the Emby webhook endpoint.
5. **Internal model vs. `*arr` tags**: Store watch records at full **movie and episode** granularity internally (keyed by Emby user ID and external provider IDs such as TMDb/IMDb/TVDb), even though Sonarr only receives series-level managed tags (applied after ≥1 watched episode across every matching `*arr` instance).
6. **Deletion deferred**: No automated or manual deletion in v1; the episode/season watch model keeps future manual cleanup straightforward.

## Considered Options

- **Headless CronJob (like `btmgr`)**: Smaller footprint, but cannot provide the requested `*arr`-style web UI or webhook receiver.
- **FastAPI + React SPA**: Closer to Radarr/Sonarr's React frontend, but adds a separate JS build/toolchain outside the repo's Python conventions.
- **Per-user + season tags in Sonarr** (`watched-alice-s01`): Encodes season data directly in Sonarr, but creates tag explosion without matching true episode-level state.

## Consequences

- Keeps the codebase Python-only with one deployable image and zero JS build tooling.
- Ready for episode- or season-level tagging if Sonarr ever adds it, and ready for future manual season/movie deletion from the web UI.
- DB backup/persistence matters more because runtime configuration (including API keys) is stored in the DB rather than GitOps manifests.
