# Afterwatcharr

Afterwatcharr records which Emby users have watched media in Radarr and Sonarr, applies corresponding tags for visibility and reporting, and provides a web UI for viewing watch stats (with manual media cleanup planned later).

## Language

**Tracked user**:
An Emby user not excluded by the ignorelist whose watch activity afterwatcharr records and attributes.
_Avoid_: account, viewer

**Watched**:
A media item's authoritative played state in Emby, whether reached through playback or manually marked played.
_Avoid_: viewed, seen, completed

**Watch event**:
A real-time notification from Emby reporting that a tracked user watched, unplayed, or finished playing a media item.
_Avoid_: webhook payload, ping

**Backfill**:
One-time or periodic reconciliation against Emby's stored library state to capture watches that occurred before webhook ingestion or while afterwatcharr was unavailable.
_Avoid_: initial import, scraping

**Playback history**:
Historical play-event records imported from Emby's Playback Reporting plugin, distinct from Emby's current library played state.
_Avoid_: playback log, audit dump

**Watch record**:
An append-only record that a tracked user watched a specific movie or episode, sourced from a watch event, backfill, or playback history. Once created, it is never removed automatically when an item is marked unplayed in Emby.
_Avoid_: scrobble, view entry

**Managed tag**:
A tag applied and owned by afterwatcharr in Radarr or Sonarr to reflect watch attribution. Managed tags are append-only and distinct from tags applied manually in the `*arr` app.
_Avoid_: user label, auto-tag

**`*arr` instance**:
A named Radarr or Sonarr deployment managed by afterwatcharr (for example, separate 1080p and 4K instances).
_Avoid_: server, host

**Unmatched watch record**:
A watch record for an Emby item that has no corresponding movie or series in any configured `*arr` instance (for example, deleted or unmanaged media). Retained for reporting and stats, with no managed tag applied.
_Avoid_: orphan, ignored watch
