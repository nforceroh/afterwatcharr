# ADR-0002: Hybrid Emby ingestion (webhooks, core API, and Playback Reporting)

Date: 2026-12-27

## Status

Accepted

## Context

Emby's Webhooks plugin (Emby Premiere) delivers real-time events (`playback.stop`, `item.markplayed`, `item.markunplayed`) but does not send a dedicated "auto-marked played" event when playback finishes, and webhooks cannot recover watches that occurred before afterwatcharr was deployed or while it was down. Emby's core API exposes each user's current `Played` state, `PlayCount`, and latest `LastPlayedDate`, while the installed Playback Reporting plugin retains historical play-event rows.

## Decision

Combine all three sources behind a unified ingestion pipeline:

1. **Webhooks** for real-time updates (authenticated with a shared secret via header or query parameter). On `playback.stop`, confirm completion against Emby before recording a watch record.
2. **Core Emby API** backfill to capture current `Played = true` items (including manual "mark played" toggles that Playback Reporting may not record) and each user's latest `LastPlayedDate`.
3. **Playback Reporting plugin** (`POST /user_usage_stats/submit_custom_query`) backfill to import historical play events meeting a configurable completion threshold (default 90% of runtime).
4. **Deduplication** across sources within a 5-minute window for the same Emby user ID and item.
5. **Manual "Sync All" in the Web UI** runs backfill and tag reconciliation on demand (implemented as a reusable management command so a scheduled Kubernetes `CronJob` can be added later without redesign).

## Considered Options

- **Core API polling only**: Simpler and avoids Emby Premiere/webhook ingress, but loses real-time tagging and cannot recover earlier rewatch timestamps.
- **Webhooks only**: Misses all pre-deployment history and any events dropped during pod restarts or upgrades.

## Consequences

- Complete historical stats from day one (including unmatched items whose media was already deleted).
- Slightly more ingestion complexity to reconcile and deduplicate overlapping sources idempotently.
- No automatic background scheduler runs inside the web pod in v1; catch-up after downtime relies on the Web UI "Sync All" action (until/unless a `CronJob` is added).
