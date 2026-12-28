# ADR-0001: Append-only watch records and managed tags

Date: 2026-12-27

## Status

Accepted

## Context

Afterwatcharr's primary job is attributing what tracked Emby users watched so reports and stats remain trustworthy over time. A user may later mark a movie or episode unplayed in Emby (for example, before a rewatch or while resetting progress).

## Decision

Watch records and managed tags in Radarr and Sonarr are **append-only**:

1. Once a tracked user has a watch record for a movie or episode, it is never automatically removed when Emby reports the item as unplayed (`item.markunplayed` or `Played = false` during backfill).
2. Managed tags (`<prefix><slug>`, default `watched-<slug>`) are only added by afterwatcharr, never automatically removed.
3. Manual `item.markunplayed` events may be recorded in the activity log for visibility, with no effect on watch records or tags.

## Considered Options

- **Mirror current Emby state**: Remove tags and clear watched state whenever a user marks an item unplayed. Rejected because it erases historical attribution and makes reports shift retroactively.

## Consequences

- Stats and tags reflect "who has ever watched this," not "who currently has the checkmark enabled in Emby."
- Manual un-tagging remains possible directly inside Radarr/Sonarr if ever desired, though a subsequent sync will re-apply the managed tag if the watch record remains.
- A future manual deletion workflow in the web UI can rely on durable watch records without losing history to accidental unmarks.
