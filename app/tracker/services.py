from __future__ import annotations

import logging
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from django.conf import settings
from django.db import transaction
from django.db.models import Count, Exists, OuterRef
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime

from tracker.clients import (
    ArrClient,
    ClientError,
    EmbyClient,
    RadarrClient,
    SonarrClient,
    build_arr_client,
    extract_remote_poster,
)
from tracker.diagnostics import http_status, log_event
from tracker.models import (
    ActivityLog,
    AppSettings,
    ArrInstance,
    ArrLibraryLink,
    EmbyUser,
    Episode,
    MediaItem,
    SyncRun,
    WatchRecord,
)
from tracker.sync_lock import sync_lock

logger = logging.getLogger("tracker")

EPISODE_NAME_RE = re.compile(
    r"^(?P<series>.+?)\s*-\s*s(?P<season>\d{1,3})\s*e(?P<episode>\d{1,4})(?:\s*-\s*(?P<title>.*))?$",
    re.IGNORECASE,
)


def normalize_provider_ids(raw: dict[str, Any] | None) -> dict[str, str]:
    """Extract normalized tmdb_id, imdb_id, and tvdb_id from Emby or *arr metadata."""
    if not raw:
        return {"tmdb_id": "", "imdb_id": "", "tvdb_id": ""}
    lowered = {str(k).lower(): str(v).strip() for k, v in raw.items() if v is not None}
    imdb = lowered.get("imdb", "") or lowered.get("imdbid", "")
    if imdb:
        imdb = imdb.lower()
    return {
        "tmdb_id": lowered.get("tmdb", "") or lowered.get("tmdbid", ""),
        "imdb_id": imdb,
        "tvdb_id": lowered.get("tvdb", "") or lowered.get("tvdbid", ""),
    }


def parse_emby_datetime(value: str | None) -> datetime:
    """Parse Emby ISO8601 or Playback Reporting timestamps into aware UTC datetimes."""
    if not value:
        return timezone.now()
    raw = str(value).strip()
    dt = parse_datetime(raw)
    if dt is None:
        dt = parse_datetime(raw.replace(" ", "T"))
    if dt is None:
        for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
            try:
                dt = datetime.strptime(raw[:26], fmt)
                break
            except ValueError:
                continue
    if dt is None:
        return timezone.now()
    if timezone.is_naive(dt):
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def parse_episode_item_name(item_name: str) -> tuple[str, int | None, int | None, str]:
    """Parse Playback Reporting ItemName like 'Show - s01e02 - Title'."""
    match = EPISODE_NAME_RE.match((item_name or "").strip())
    if not match:
        return (item_name or "").strip(), None, None, ""
    return (
        match.group("series").strip(),
        int(match.group("season")),
        int(match.group("episode")),
        (match.group("title") or "").strip(),
    )


def _find_media_item(
    kind: str,
    *,
    tmdb_id: str = "",
    imdb_id: str = "",
    tvdb_id: str = "",
    emby_item_id: str = "",
) -> MediaItem | None:
    qs = MediaItem.objects.filter(kind=kind)
    if kind == MediaItem.Kind.SERIES and tvdb_id:
        found = qs.filter(tvdb_id=tvdb_id).first()
        if found:
            return found
    if tmdb_id:
        found = qs.filter(tmdb_id=tmdb_id).first()
        if found:
            return found
    if imdb_id:
        found = qs.filter(imdb_id=imdb_id).first()
        if found:
            return found
    if tvdb_id:
        found = qs.filter(tvdb_id=tvdb_id).first()
        if found:
            return found
    if emby_item_id:
        found = qs.filter(emby_item_id=emby_item_id).first()
        if found:
            return found
    return None


def find_or_create_media_item(
    kind: str,
    title: str,
    *,
    year: int | None = None,
    tmdb_id: str = "",
    imdb_id: str = "",
    tvdb_id: str = "",
    emby_item_id: str = "",
    overview: str = "",
    poster_url: str = "",
    season_count: int = 0,
    episode_count: int = 0,
) -> MediaItem:
    item = _find_media_item(
        kind,
        tmdb_id=tmdb_id,
        imdb_id=imdb_id,
        tvdb_id=tvdb_id,
    )
    if emby_item_id:
        emby_item = _find_media_item(kind, emby_item_id=emby_item_id)
        if item is not None and emby_item is not None and item.pk != emby_item.pk:
            if not item.emby_item_id:
                item.emby_item_id = emby_item_id
                item.save(update_fields=["emby_item_id", "updated_at"])
                merge_duplicate_media_items()
                item = _find_media_item(kind, emby_item_id=emby_item_id)
        elif item is None:
            item = emby_item
    if item is None:
        return MediaItem.objects.create(
            kind=kind,
            title=title or "Unknown",
            year=year,
            tmdb_id=tmdb_id,
            imdb_id=imdb_id,
            tvdb_id=tvdb_id,
            emby_item_id=emby_item_id,
            overview=overview,
            poster_url=poster_url,
            season_count=season_count,
            episode_count=episode_count,
        )

    changed_fields: list[str] = []
    updates: dict[str, Any] = {
        "tmdb_id": tmdb_id,
        "imdb_id": imdb_id,
        "tvdb_id": tvdb_id,
        "emby_item_id": emby_item_id,
        "overview": overview,
        "poster_url": poster_url,
    }
    for field, value in updates.items():
        if value and not getattr(item, field):
            setattr(item, field, value)
            changed_fields.append(field)
    if year and not item.year:
        item.year = year
        changed_fields.append("year")
    if title and item.title in {"Unknown", "Unknown Movie", "Unknown Series"}:
        item.title = title
        changed_fields.append("title")
    if season_count and season_count > item.season_count:
        item.season_count = season_count
        changed_fields.append("season_count")
    if episode_count and episode_count > item.episode_count:
        item.episode_count = episode_count
        changed_fields.append("episode_count")
    if changed_fields:
        changed_fields.append("updated_at")
        item.save(update_fields=changed_fields)
    return item


def upsert_episode(
    media_item: MediaItem,
    season_number: int,
    episode_number: int,
    *,
    title: str = "",
    emby_item_id: str = "",
    air_date_str: str | None = None,
) -> Episode:
    parsed_air = parse_date(air_date_str[:10]) if air_date_str else None
    ep, created = Episode.objects.get_or_create(
        media_item=media_item,
        season_number=season_number,
        episode_number=episode_number,
        defaults={
            "title": title,
            "emby_item_id": emby_item_id,
            "air_date": parsed_air,
        },
    )
    if not created:
        changed: list[str] = []
        if title and not ep.title:
            ep.title = title
            changed.append("title")
        if emby_item_id and not ep.emby_item_id:
            ep.emby_item_id = emby_item_id
            changed.append("emby_item_id")
        if parsed_air and not ep.air_date:
            ep.air_date = parsed_air
            changed.append("air_date")
        if changed:
            ep.save(update_fields=changed)
    return ep


def sync_emby_users(client: EmbyClient) -> int:
    count = 0
    for raw in client.list_users():
        user_id = str(raw.get("Id", "")).strip()
        if not user_id:
            continue
        username = str(raw.get("Name", "")).strip() or user_id
        last_activity = raw.get("LastActivityDate")
        defaults: dict[str, Any] = {"username": username}
        if last_activity:
            defaults["last_seen_at"] = parse_emby_datetime(last_activity)
        user, created = EmbyUser.objects.get_or_create(
            emby_user_id=user_id,
            defaults=defaults,
        )
        if not created:
            changed = []
            if user.username != username:
                user.username = username
                changed.append("username")
            if last_activity:
                seen = parse_emby_datetime(last_activity)
                if not user.last_seen_at or seen > user.last_seen_at:
                    user.last_seen_at = seen
                    changed.append("last_seen_at")
            if changed:
                changed.append("updated_at")
                user.save(update_fields=changed)
        count += 1
    return count


def _upsert_arr_item(
    instance: ArrInstance,
    raw: dict[str, Any],
    tag_map: dict[int, str],
    media_kind: str,
    now: datetime,
) -> ArrLibraryLink:
    external_id = int(raw["id"])
    title = str(raw.get("title", "")).strip() or f"Item {external_id}"
    year = raw.get("year") or None
    stats = raw.get("statistics") or {}
    season_count = int(stats.get("seasonCount") or len(raw.get("seasons") or []) or 0)
    episode_count = int(stats.get("episodeCount") or stats.get("totalEpisodeCount") or 0)
    size_on_disk = int(raw.get("sizeOnDisk") or stats.get("sizeOnDisk") or 0)
    poster_url = extract_remote_poster(raw.get("images"))
    tag_labels = sorted(
        {tag_map[int(tid)] for tid in (raw.get("tags") or []) if int(tid) in tag_map}
    )

    media_item = find_or_create_media_item(
        media_kind,
        title,
        year=year,
        tmdb_id=str(raw.get("tmdbId") or ""),
        imdb_id=str(raw.get("imdbId") or "").lower(),
        tvdb_id=str(raw.get("tvdbId") or ""),
        overview=str(raw.get("overview") or ""),
        poster_url=poster_url,
        season_count=season_count,
        episode_count=episode_count,
    )

    link, created = ArrLibraryLink.objects.get_or_create(
        arr_instance=instance,
        external_id=external_id,
        defaults={
            "media_item": media_item,
            "title": title,
            "path": str(raw.get("path") or ""),
            "size_on_disk": size_on_disk,
            "current_tags": tag_labels,
            "poster_url": poster_url,
            "last_synced_at": now,
        },
    )
    if not created:
        link.media_item = media_item
        link.title = title
        link.path = str(raw.get("path") or "")
        link.size_on_disk = size_on_disk
        link.current_tags = tag_labels
        link.poster_url = poster_url
        link.last_synced_at = now
        link.save()
    return link


def link_media_item_to_arr(media_item: MediaItem) -> int:
    """Look up a MediaItem in matching enabled *arr instances that do not yet link it."""
    if media_item.kind == MediaItem.Kind.MOVIE:
        arr_kind = ArrInstance.Kind.RADARR
        if not media_item.tmdb_id:
            return 0
    elif media_item.kind == MediaItem.Kind.SERIES:
        arr_kind = ArrInstance.Kind.SONARR
        if not media_item.tvdb_id:
            return 0
    else:
        return 0

    now = timezone.now()
    linked_count = 0
    for instance in ArrInstance.objects.filter(kind=arr_kind, enabled=True).exclude(
        links__media_item=media_item
    ):
        try:
            with build_arr_client(
                instance.kind,
                instance.url,
                instance.api_key,
                timeout=settings.HTTP_TIMEOUT_SECONDS,
            ) as client:
                if isinstance(client, RadarrClient):
                    matches = client.find_movies_by_tmdb(media_item.tmdb_id)
                elif isinstance(client, SonarrClient):
                    matches = client.find_series_by_tvdb(media_item.tvdb_id)
                else:
                    matches = []
                if not matches:
                    continue
                tag_map = client.list_tags()
                for raw in matches:
                    link = _upsert_arr_item(instance, raw, tag_map, media_item.kind, now)
                    if link.media_item_id == media_item.pk:
                        linked_count += 1
                    else:
                        log_event(
                            logger, logging.WARNING, "arr_media_link_conflict",
                            media_item_id=media_item.pk, arr_instance=instance.name,
                        )
        except ClientError as exc:
            log_event(
                logger, logging.WARNING, "arr_media_lookup_failed", error=exc,
                media_item_id=media_item.pk, arr_instance=instance.name,
            )
    return linked_count


def sync_arr_instance(instance: ArrInstance, client: ArrClient | None = None) -> int:
    owns_client = client is None
    if client is None:
        client = build_arr_client(
            instance.kind,
            instance.url,
            instance.api_key,
            timeout=settings.HTTP_TIMEOUT_SECONDS,
        )
    now = timezone.now()
    try:
        tag_map = client.list_tags()
        if instance.kind == ArrInstance.Kind.RADARR:
            assert isinstance(client, RadarrClient)
            raw_items = client.list_movies()
            media_kind = MediaItem.Kind.MOVIE
        else:
            assert isinstance(client, SonarrClient)
            raw_items = client.list_series()
            media_kind = MediaItem.Kind.SERIES

        synced = 0
        for raw in raw_items:
            _upsert_arr_item(instance, raw, tag_map, media_kind, now)
            synced += 1

        instance.last_synced_at = now
        instance.last_error = ""
        instance.save(update_fields=["last_synced_at", "last_error", "updated_at"])
        return synced
    except Exception as exc:
        instance.last_error = str(exc)
        instance.save(update_fields=["last_error", "updated_at"])
        raise
    finally:
        if owns_client:
            client.close()


def merge_duplicate_media_items(dedup_window_minutes: int = 5) -> int:
    """Merge duplicate MediaItem rows that share the same non-empty (kind, emby_item_id)."""
    dup_groups = list(
        MediaItem.objects.exclude(emby_item_id="")
        .values("kind", "emby_item_id")
        .annotate(count=Count("id"))
        .filter(count__gt=1)
    )
    merged_count = 0
    delta = timedelta(minutes=max(dedup_window_minutes, 0))

    for group in dup_groups:
        with transaction.atomic():
            candidates = list(
                MediaItem.objects.filter(
                    kind=group["kind"],
                    emby_item_id=group["emby_item_id"],
                )
                .annotate(link_count=Count("arr_links"))
                .order_by("-link_count", "-year", "id")
            )
            if len(candidates) < 2:
                continue
            winner, losers = candidates[0], candidates[1:]
            winner_has_links = winner.arr_links.exists()

            for loser in losers:
                changed_fields = []
                for field in ("tmdb_id", "imdb_id", "tvdb_id", "overview", "poster_url", "year"):
                    if not getattr(winner, field) and getattr(loser, field):
                        setattr(winner, field, getattr(loser, field))
                        changed_fields.append(field)
                if winner.title in {"Unknown", "Unknown Movie", "Unknown Series"} and loser.title:
                    winner.title = loser.title
                    changed_fields.append("title")
                for field in ("season_count", "episode_count"):
                    if getattr(loser, field) > getattr(winner, field):
                        setattr(winner, field, getattr(loser, field))
                        changed_fields.append(field)
                if changed_fields:
                    winner.save(update_fields=[*changed_fields, "updated_at"])

                # Move any ArrLibraryLinks not already present on the winner.
                for link in loser.arr_links.all():
                    link.media_item = winner
                    link.save(update_fields=["media_item"])
                    winner_has_links = True

                # Merge episodes by (season_number, episode_number).
                episode_map: dict[int, Episode] = {}
                for loser_ep in loser.episodes.all():
                    winner_ep = Episode.objects.filter(
                        media_item=winner,
                        season_number=loser_ep.season_number,
                        episode_number=loser_ep.episode_number,
                    ).first()
                    if winner_ep is None:
                        loser_ep.media_item = winner
                        loser_ep.save(update_fields=["media_item"])
                        episode_map[loser_ep.pk] = loser_ep
                    else:
                        changed_fields: list[str] = []
                        if loser_ep.title and not winner_ep.title:
                            winner_ep.title = loser_ep.title
                            changed_fields.append("title")
                        if loser_ep.emby_item_id and not winner_ep.emby_item_id:
                            winner_ep.emby_item_id = loser_ep.emby_item_id
                            changed_fields.append("emby_item_id")
                        if loser_ep.air_date and not winner_ep.air_date:
                            winner_ep.air_date = loser_ep.air_date
                            changed_fields.append("air_date")
                        if changed_fields:
                            winner_ep.save(update_fields=changed_fields)
                        episode_map[loser_ep.pk] = winner_ep

                # Reassign WatchRecords, dropping duplicates already on winner within dedup window.
                for rec in loser.watch_records.all():
                    target_ep = episode_map.get(rec.episode_id) if rec.episode_id else None
                    dup_qs = WatchRecord.objects.filter(
                        user_id=rec.user_id,
                        media_item=winner,
                        watched_at__gte=rec.watched_at - delta,
                        watched_at__lte=rec.watched_at + delta,
                    )
                    if target_ep is not None:
                        is_dup = dup_qs.filter(episode=target_ep).exists()
                    else:
                        is_dup = dup_qs.filter(episode__isnull=True).exists()
                    if is_dup:
                        rec.delete()
                    else:
                        rec.media_item = winner
                        rec.episode = target_ep
                        rec.unmatched = not winner_has_links
                        rec.save(update_fields=["media_item", "episode", "unmatched"])

                loser.activity_logs.update(media_item=winner)
                loser.delete()
                merged_count += 1

    return merged_count


def relink_unmatched_records(media_item: MediaItem | None = None) -> int:
    """Re-evaluate unmatched WatchRecords once *arr libraries are synced."""
    has_link = ArrLibraryLink.objects.filter(media_item=OuterRef("media_item_id"))
    records = WatchRecord.objects.filter(unmatched=True, media_item__isnull=False)
    if media_item is not None:
        records = records.filter(media_item=media_item)
    updated = (
        records.annotate(is_linked=Exists(has_link))
        .filter(is_linked=True)
        .update(unmatched=False)
    )
    return updated


def _is_duplicate_watch(
    user: EmbyUser,
    *,
    media_item: MediaItem | None,
    episode: Episode | None,
    emby_item_id: str,
    watched_at: datetime,
    window_minutes: int,
) -> bool:
    delta = timedelta(minutes=max(window_minutes, 0))
    window_qs = WatchRecord.objects.filter(
        user=user,
        watched_at__gte=watched_at - delta,
        watched_at__lte=watched_at + delta,
    )
    if episode is not None:
        return window_qs.filter(episode=episode).exists()
    if media_item is not None and media_item.kind == MediaItem.Kind.MOVIE:
        return window_qs.filter(media_item=media_item, episode__isnull=True).exists()
    if emby_item_id:
        return window_qs.filter(emby_item_id=emby_item_id).exists()
    return False


def apply_managed_tags_for_media(
    user: EmbyUser,
    media_item: MediaItem,
    app_settings: AppSettings | None = None,
    *,
    arr_clients: dict[int, ArrClient] | None = None,
) -> int:
    """Append-only tag application across every matching *arr instance (ADR-0001)."""
    if user.ignored:
        return 0
    if app_settings is None:
        app_settings = AppSettings.load()
    tag_label = user.managed_tag(app_settings.tag_prefix)
    applied_count = 0

    links = ArrLibraryLink.objects.select_related("arr_instance").filter(
        media_item=media_item,
        arr_instance__enabled=True,
    )
    for link in links:
        current = {str(t).lower() for t in (link.current_tags or [])}
        if tag_label in current:
            if tag_label not in (link.applied_managed_tags or []):
                link.applied_managed_tags = sorted(
                    {*(link.applied_managed_tags or []), tag_label}
                )
                link.save(update_fields=["applied_managed_tags"])
            continue

        instance = link.arr_instance
        client = arr_clients.get(instance.pk) if arr_clients else None
        owns_client = client is None
        if client is None:
            client = build_arr_client(
                instance.kind,
                instance.url,
                instance.api_key,
                timeout=settings.HTTP_TIMEOUT_SECONDS,
            )
        try:
            tag_id = client.ensure_tag(tag_label)
            if isinstance(client, RadarrClient):
                client.add_tag(link.external_id, tag_id)
            elif isinstance(client, SonarrClient):
                client.add_tag(link.external_id, tag_id)
            link.current_tags = sorted({*current, tag_label})
            link.applied_managed_tags = sorted({*(link.applied_managed_tags or []), tag_label})
            link.save(update_fields=["current_tags", "applied_managed_tags"])
            ActivityLog.objects.create(
                event_type=ActivityLog.EventType.TAG_APPLIED,
                message=(
                    f"Applied tag '{tag_label}' to {media_item.title} on {instance.name}."
                ),
                user=user,
                media_item=media_item,
                arr_instance=instance,
                metadata={"tag": tag_label, "external_id": link.external_id},
            )
            applied_count += 1
        except ClientError as exc:
            log_event(
                logger, logging.WARNING, "managed_tag_failed", error=exc,
                tag=tag_label, arr_instance=instance.name, media_item_id=media_item.pk,
            )
            instance.last_error = str(exc)
            instance.save(update_fields=["last_error", "updated_at"])
        finally:
            if owns_client:
                client.close()
    return applied_count


def reconcile_all_tags(app_settings: AppSettings | None = None) -> int:
    """Ensure every tracked (user, media_item) with a watch record is tagged in *arr."""
    if app_settings is None:
        app_settings = AppSettings.load()
    pairs = (
        WatchRecord.objects.filter(
            user__ignored=False,
            media_item__isnull=False,
        )
        .values_list("user_id", "media_item_id")
        .distinct()
    )
    users = {u.pk: u for u in EmbyUser.objects.filter(ignored=False)}
    items = {m.pk: m for m in MediaItem.objects.all()}

    arr_clients: dict[int, ArrClient] = {}
    total_applied = 0
    try:
        for instance in ArrInstance.objects.filter(enabled=True):
            arr_clients[instance.pk] = build_arr_client(
                instance.kind,
                instance.url,
                instance.api_key,
                timeout=settings.HTTP_TIMEOUT_SECONDS,
            )
        for user_id, media_item_id in pairs:
            user = users.get(user_id)
            media_item = items.get(media_item_id)
            if user and media_item:
                total_applied += apply_managed_tags_for_media(
                    user,
                    media_item,
                    app_settings,
                    arr_clients=arr_clients,
                )
    finally:
        for client in arr_clients.values():
            client.close()
    return total_applied


def reconcile_media_watch_tags(
    media_item: MediaItem, app_settings: AppSettings | None = None
) -> int:
    """Retry tags for existing watches when new *arr links become available."""
    users = EmbyUser.objects.filter(
        ignored=False, watch_records__media_item=media_item
    ).distinct()
    return sum(apply_managed_tags_for_media(user, media_item, app_settings) for user in users)


def reconcile_watch_media(
    media_item: MediaItem,
    *,
    link: bool = False,
    apply_tags: bool = False,
    user: EmbyUser | None = None,
    app_settings: AppSettings | None = None,
) -> int:
    """Own matching and tag repair for an item across all ingestion entry points."""
    linked = link_media_item_to_arr(media_item) if link else 0
    if not media_item.arr_links.exists():
        return linked
    relinked = relink_unmatched_records(media_item)
    if apply_tags:
        if linked or relinked or user is None:
            reconcile_media_watch_tags(media_item, app_settings)
        else:
            apply_managed_tags_for_media(user, media_item, app_settings)
    return linked


def record_watch(
    user: EmbyUser,
    *,
    source: str,
    watched_at: datetime,
    media_item: MediaItem | None = None,
    episode: Episode | None = None,
    emby_item_id: str = "",
    item_title: str = "",
    item_kind: str = WatchRecord.ItemKind.UNKNOWN,
    season_number: int | None = None,
    episode_number: int | None = None,
    play_duration_seconds: int | None = None,
    completion_percent: float | None = None,
    app_settings: AppSettings | None = None,
    apply_tags: bool | None = None,
) -> WatchRecord | None:
    """Record an append-only watch event with deduplication and optional tagging."""
    if user.ignored:
        return None
    if app_settings is None:
        app_settings = AppSettings.load()
    if apply_tags is None:
        apply_tags = source == WatchRecord.Source.WEBHOOK

    if media_item is not None:
        reconcile_watch_media(
            media_item, link=apply_tags, apply_tags=apply_tags, user=user, app_settings=app_settings
        )
    if _is_duplicate_watch(
        user,
        media_item=media_item,
        episode=episode,
        emby_item_id=emby_item_id,
        watched_at=watched_at,
        window_minutes=app_settings.dedup_window_minutes,
    ):
        return None

    unmatched = True
    if media_item is not None:
        unmatched = not media_item.arr_links.exists()

    record = WatchRecord.objects.create(
        user=user,
        media_item=media_item,
        episode=episode,
        source=source,
        watched_at=watched_at,
        unmatched=unmatched,
        emby_item_id=emby_item_id,
        item_title=item_title or (media_item.title if media_item else "Unknown"),
        item_kind=item_kind,
        season_number=season_number,
        episode_number=episode_number,
        play_duration_seconds=play_duration_seconds,
        completion_percent=completion_percent,
    )

    if not user.last_seen_at or watched_at > user.last_seen_at:
        user.last_seen_at = watched_at
        user.save(update_fields=["last_seen_at", "updated_at"])

    ActivityLog.objects.create(
        event_type=ActivityLog.EventType.WATCH_RECORDED,
        message=f"{user.username} watched {record.display_title} ({record.get_source_display()}).",
        user=user,
        media_item=media_item,
        metadata={
            "source": source,
            "unmatched": unmatched,
            "watch_record_id": record.pk,
        },
    )

    if apply_tags and media_item is not None and not unmatched:
        apply_managed_tags_for_media(user, media_item, app_settings)
    return record


def _hydrate_emby_item(client: EmbyClient | None, raw_item: dict[str, Any]) -> dict[str, Any]:
    """Fill missing webhook fields from Emby so immediate watches can be linked and displayed."""
    item_id = str(raw_item.get("Id") or "").strip()
    if client is None or not item_id:
        return raw_item
    item_type = str(raw_item.get("Type") or "").lower()
    if item_type not in {"", "movie", "series", "episode"}:
        return raw_item
    if item_type == "movie" or item_type == "series":
        provider_ids = normalize_provider_ids(raw_item.get("ProviderIds"))
        provider_key = "tmdb_id" if item_type == "movie" else "tvdb_id"
        needs_lookup = not raw_item.get("Name") or not provider_ids[provider_key]
    elif item_type == "episode":
        needs_lookup = (
            not raw_item.get("SeriesId")
            or not raw_item.get("SeriesName")
            or raw_item.get("ParentIndexNumber") is None
            or raw_item.get("IndexNumber") is None
        )
    else:
        needs_lookup = True
    if not needs_lookup:
        return raw_item

    fetched = client.get_item_by_id(item_id)
    if not fetched:
        return raw_item
    return _merge_emby_item(fetched, raw_item)


def _merge_emby_item(fetched: dict[str, Any], raw_item: dict[str, Any]) -> dict[str, Any]:
    merged = {
        **fetched,
        **{key: value for key, value in raw_item.items() if value not in (None, "", {}, [])},
    }
    for key in ("ProviderIds", "UserData"):
        fetched_values = fetched.get(key)
        raw_values = raw_item.get(key)
        if isinstance(fetched_values, dict) and isinstance(raw_values, dict):
            merged[key] = {**fetched_values, **raw_values}
    return merged


def resolve_emby_item(
    client: EmbyClient | None,
    raw_item: dict[str, Any],
) -> tuple[MediaItem | None, Episode | None, str, str, int | None, int | None]:
    """Map an Emby Movie or Episode dict into (MediaItem, Episode, kind, title, S, E)."""
    emby_type = str(raw_item.get("Type") or "").lower()
    emby_item_id = str(raw_item.get("Id") or "").strip()
    name = str(raw_item.get("Name") or "").strip()
    year = raw_item.get("ProductionYear") or None

    if emby_type == "movie":
        ids = normalize_provider_ids(raw_item.get("ProviderIds"))
        media_item = find_or_create_media_item(
            MediaItem.Kind.MOVIE,
            name or "Unknown Movie",
            year=year,
            tmdb_id=ids["tmdb_id"],
            imdb_id=ids["imdb_id"],
            tvdb_id=ids["tvdb_id"],
            emby_item_id=emby_item_id,
            overview=str(raw_item.get("Overview") or ""),
        )
        return media_item, None, WatchRecord.ItemKind.MOVIE, name, None, None

    if emby_type == "series":
        ids = normalize_provider_ids(raw_item.get("ProviderIds"))
        media_item = find_or_create_media_item(
            MediaItem.Kind.SERIES,
            name or "Unknown Series",
            year=year,
            tmdb_id=ids["tmdb_id"],
            imdb_id=ids["imdb_id"],
            tvdb_id=ids["tvdb_id"],
            emby_item_id=emby_item_id,
            overview=str(raw_item.get("Overview") or ""),
        )
        return media_item, None, WatchRecord.ItemKind.UNKNOWN, name, None, None

    if emby_type == "episode":
        series_id = str(raw_item.get("SeriesId") or "").strip()
        series_name = str(raw_item.get("SeriesName") or "").strip()
        season_num = raw_item.get("ParentIndexNumber")
        episode_num = raw_item.get("IndexNumber")
        series_data = client.get_series(series_id) if (client and series_id) else None
        # Do NOT fall back to the episode's own ProviderIds (they are episode IDs, not series IDs).
        raw_series_ids = (series_data or {}).get("ProviderIds")
        ids = normalize_provider_ids(raw_series_ids)
        series_year = (series_data or {}).get("ProductionYear") or None
        series_overview = str((series_data or {}).get("Overview") or "")

        media_item = find_or_create_media_item(
            MediaItem.Kind.SERIES,
            series_name or (series_data or {}).get("Name") or "Unknown Series",
            year=series_year,
            tmdb_id=ids["tmdb_id"],
            imdb_id=ids["imdb_id"],
            tvdb_id=ids["tvdb_id"],
            emby_item_id=series_id,
            overview=series_overview,
        )
        ep_obj = None
        if season_num is not None and episode_num is not None:
            ep_obj = upsert_episode(
                media_item,
                int(season_num),
                int(episode_num),
                title=name,
                emby_item_id=emby_item_id,
                air_date_str=raw_item.get("PremiereDate"),
            )
        display = f"{media_item.title} - {name}" if name else media_item.title
        return (
            media_item,
            ep_obj,
            WatchRecord.ItemKind.EPISODE,
            display,
            int(season_num) if season_num is not None else None,
            int(episode_num) if episode_num is not None else None,
        )

    return None, None, WatchRecord.ItemKind.UNKNOWN, name or "Unknown", None, None


def ingest_emby_core_backfill(
    client: EmbyClient,
    app_settings: AppSettings,
) -> dict[str, int]:
    """Import current Played=true items per tracked Emby user via the core API."""
    stats = {"items_seen": 0, "records_created": 0}
    for user in EmbyUser.objects.filter(ignored=False):
        played_items = client.get_played_items(user.emby_user_id)
        for raw_item in played_items:
            stats["items_seen"] += 1
            media_item, episode, item_kind, item_title, s_num, e_num = resolve_emby_item(
                client, raw_item
            )
            user_data = raw_item.get("UserData") or {}
            watched_at = parse_emby_datetime(user_data.get("LastPlayedDate"))
            record = record_watch(
                user,
                source=WatchRecord.Source.EMBY_API,
                watched_at=watched_at,
                media_item=media_item,
                episode=episode,
                emby_item_id=str(raw_item.get("Id") or "").strip(),
                item_title=item_title,
                item_kind=item_kind,
                season_number=s_num,
                episode_number=e_num,
                app_settings=app_settings,
            )
            if record is not None:
                stats["records_created"] += 1
    return stats


def ingest_playback_reporting_backfill(
    client: EmbyClient,
    app_settings: AppSettings,
) -> dict[str, Any]:
    """Import historical play events from Emby's Playback Reporting plugin."""
    stats: dict[str, Any] = {
        "rows_seen": 0,
        "records_created": 0,
        "skipped_below_threshold": 0,
        "plugin_available": True,
    }
    try:
        rows = client.get_playback_reporting_history()
    except ClientError as exc:
        log_event(
            logger, logging.DEBUG if http_status(exc) == 404 else logging.WARNING,
            "playback_reporting_backfill_unavailable", error=exc,
        )
        stats["plugin_available"] = False
        stats["error"] = str(exc)
        return stats

    users_by_emby_id = {u.emby_user_id: u for u in EmbyUser.objects.all()}
    runtime_cache: dict[str, int | None] = {}
    threshold = float(app_settings.completion_threshold_percent)

    for row in rows:
        stats["rows_seen"] += 1
        user_id = str(row.get("UserId") or "").strip()
        user = users_by_emby_id.get(user_id)
        if not user or user.ignored:
            continue

        emby_item_id = str(row.get("ItemId") or "").strip()
        item_type = str(row.get("ItemType") or "").lower()
        item_name = str(row.get("ItemName") or "").strip()
        play_duration = int(row.get("PlayDuration") or 0)
        watched_at = parse_emby_datetime(row.get("DateCreated"))

        # Resolve existing MediaItem/Episode via emby_item_id or fall back to Emby API lookup.
        episode = (
            Episode.objects.select_related("media_item").filter(emby_item_id=emby_item_id).first()
            if (emby_item_id and item_type == "episode")
            else None
        )
        media_item: MediaItem | None = episode.media_item if episode else None
        if media_item is None and emby_item_id and item_type == "movie":
            media_item = MediaItem.objects.filter(
                kind=MediaItem.Kind.MOVIE, emby_item_id=emby_item_id
            ).first()

        runtime_seconds: int | None = None
        if emby_item_id:
            if emby_item_id not in runtime_cache:
                raw_item = client.get_item(user_id, emby_item_id)
                if raw_item:
                    ticks = raw_item.get("RunTimeTicks")
                    runtime_cache[emby_item_id] = int(ticks) // 10_000_000 if ticks else None
                    if media_item is None:
                        media_item, episode, _, _, _, _ = resolve_emby_item(client, raw_item)
                else:
                    runtime_cache[emby_item_id] = None
            runtime_seconds = runtime_cache[emby_item_id]

        completion_percent: float | None = None
        if runtime_seconds and runtime_seconds > 0:
            completion_percent = min(100.0, round((play_duration / runtime_seconds) * 100.0, 1))
            if completion_percent < threshold:
                stats["skipped_below_threshold"] += 1
                continue
        elif play_duration <= 0:
            stats["skipped_below_threshold"] += 1
            continue

        s_num: int | None = None
        e_num: int | None = None
        if item_type == "episode":
            item_kind = WatchRecord.ItemKind.EPISODE
            if episode:
                s_num = episode.season_number
                e_num = episode.episode_number
            else:
                _, s_num, e_num, _ = parse_episode_item_name(item_name)
        elif item_type == "movie":
            item_kind = WatchRecord.ItemKind.MOVIE
        else:
            item_kind = WatchRecord.ItemKind.UNKNOWN

        record = record_watch(
            user,
            source=WatchRecord.Source.PLAYBACK_REPORTING,
            watched_at=watched_at,
            media_item=media_item,
            episode=episode,
            emby_item_id=emby_item_id,
            item_title=item_name or (media_item.title if media_item else "Unknown"),
            item_kind=item_kind,
            season_number=s_num,
            episode_number=e_num,
            play_duration_seconds=play_duration,
            completion_percent=completion_percent,
            app_settings=app_settings,
        )
        if record is not None:
            stats["records_created"] += 1

    return stats


def run_sync_all(triggered_by: str = "webui") -> SyncRun | None:
    """Run full backfill + *arr library sync + unmatched relink + append-only tag sync."""
    with sync_lock() as acquired:
        if not acquired:
            log_event(logger, logging.DEBUG, "sync_already_running", trigger=triggered_by)
            return None
        stale = SyncRun.objects.filter(status=SyncRun.Status.RUNNING)
        for old in stale:
            old.status = SyncRun.Status.FAILED
            old.finished_at = timezone.now()
            old.error = "Sync interrupted; its process did not release the sync lease."
            old.save(update_fields=["status", "finished_at", "error"])
            log_event(
                logger, logging.WARNING, "sync_interrupted",
                run_id=old.pk, trigger=old.triggered_by,
            )
        return _run_sync_all(triggered_by)


def _run_sync_all(triggered_by: str) -> SyncRun:
    app_settings = AppSettings.load()
    run = SyncRun.objects.create(status=SyncRun.Status.RUNNING, triggered_by=triggered_by)
    log_event(logger, logging.INFO, "sync_started", run_id=run.pk, trigger=triggered_by)
    ActivityLog.objects.create(
        event_type=ActivityLog.EventType.SYNC_STARTED,
        message=f"Sync All started ({triggered_by}).",
        metadata={"sync_run_id": run.pk},
    )
    summary: dict[str, Any] = {
        "arr_instances_synced": 0,
        "arr_items_synced": 0,
        "arr_errors": {},
        "emby_users_synced": 0,
        "core_api": {},
        "playback_reporting": {},
        "relinked_records": 0,
        "tags_applied": 0,
    }
    try:
        # 1. Sync all enabled *arr instances first so Emby items match cleanly.
        for instance in ArrInstance.objects.filter(enabled=True):
            try:
                count = sync_arr_instance(instance)
                summary["arr_instances_synced"] += 1
                summary["arr_items_synced"] += count
            except Exception as exc:
                log_event(
                    logger, logging.WARNING, "arr_sync_failed", error=exc,
                    run_id=run.pk, trigger=triggered_by, arr_instance=instance.name,
                )
                summary["arr_errors"][instance.name] = str(exc)

        summary["relinked_records"] = relink_unmatched_records()

        # 2. Sync Emby users + Core API + optional Playback Reporting backfill.
        if app_settings.emby_configured:
            with EmbyClient(
                app_settings.emby_url,
                app_settings.emby_api_key,
                timeout=settings.HTTP_TIMEOUT_SECONDS,
            ) as emby_client:
                summary["emby_users_synced"] = sync_emby_users(emby_client)
                summary["core_api"] = ingest_emby_core_backfill(emby_client, app_settings)
                if app_settings.playback_reporting_enabled:
                    summary["playback_reporting"] = ingest_playback_reporting_backfill(
                        emby_client, app_settings
                    )
        else:
            summary["emby_skipped"] = "Emby URL or API key not configured."

        # 3. Merge duplicate MediaItems sharing the same Emby item ID (e.g. from prior 404 runs).
        summary["merged_duplicates"] = merge_duplicate_media_items(
            app_settings.dedup_window_minutes
        )

        # 4. Relink any previously unmatched watch records that now match *arr.
        summary["relinked_records"] += relink_unmatched_records()

        # 5. Reconcile append-only managed tags across every matching *arr instance.
        summary["tags_applied"] = reconcile_all_tags(app_settings)

        run.status = SyncRun.Status.COMPLETED
        run.summary = summary
        run.finished_at = timezone.now()
        run.save(update_fields=["status", "summary", "finished_at"])

        log_event(
            logger, logging.INFO, "sync_completed", run_id=run.pk, trigger=triggered_by,
            arr_items=summary["arr_items_synced"], tags_applied=summary["tags_applied"],
            arr_errors=len(summary["arr_errors"]),
        )
        ActivityLog.objects.create(
            event_type=ActivityLog.EventType.SYNC_COMPLETED,
            message=(
                f"Sync All completed: {summary['arr_items_synced']} *arr items, "
                f"{summary['tags_applied']} tags applied."
            ),
            metadata={"sync_run_id": run.pk, **summary},
        )
        return run
    except Exception as exc:
        log_event(
            logger, logging.ERROR, "sync_failed", error=exc,
            run_id=run.pk, trigger=triggered_by,
        )
        run.status = SyncRun.Status.FAILED
        run.error = str(exc)
        run.summary = summary
        run.finished_at = timezone.now()
        run.save(update_fields=["status", "error", "summary", "finished_at"])
        ActivityLog.objects.create(
            event_type=ActivityLog.EventType.SYNC_FAILED,
            message=f"Sync All failed: {exc}",
            metadata={"sync_run_id": run.pk},
        )
        return run


def handle_library_new(raw_item: dict[str, Any], app_settings: AppSettings) -> dict[str, Any]:
    """Ingest a newly added Movie, Series, or Episode from Emby's library.new webhook."""
    emby_type = str(raw_item.get("Type") or "").lower()
    if emby_type and emby_type not in {"movie", "series", "episode"}:
        return {"status": "ignored", "reason": f"unsupported_item_type:{emby_type}"}

    client_ctx: EmbyClient | None = None
    try:
        if app_settings.emby_configured:
            client_ctx = EmbyClient(
                app_settings.emby_url,
                app_settings.emby_api_key,
                timeout=settings.HTTP_TIMEOUT_SECONDS,
            )
        raw_item = _hydrate_emby_item(client_ctx, raw_item)
        emby_type = str(raw_item.get("Type") or "").lower()
        if emby_type not in {"movie", "series", "episode"}:
            return {"status": "ignored", "reason": f"unsupported_item_type:{emby_type}"}
        media_item, episode, _, item_title, _, _ = resolve_emby_item(
            client_ctx, raw_item
        )
    finally:
        if client_ctx is not None:
            client_ctx.close()

    if media_item is None:
        return {"status": "ignored", "reason": "unresolved_item"}

    linked = reconcile_watch_media(
        media_item, link=True, apply_tags=True, app_settings=app_settings
    )

    ActivityLog.objects.create(
        event_type=ActivityLog.EventType.MEDIA_ADDED,
        message=(
            f"Added {emby_type} '{item_title or media_item.title}' from Emby library.new "
            f"({linked} *arr link(s) added)."
        ),
        media_item=media_item,
        metadata={
            "emby_item_id": str(raw_item.get("Id") or "").strip(),
            "emby_type": emby_type,
            "arr_links_added": linked,
        },
    )
    return {
        "status": "media_added",
        "media_item_id": media_item.pk,
        "episode_id": episode.pk if episode else None,
        "arr_links_added": linked,
    }


def handle_emby_webhook(payload: dict[str, Any]) -> dict[str, Any]:
    """Process real-time Emby webhook events (library.new, playback.stop, item.mark*)."""
    event = str(payload.get("Event") or "").strip().lower()
    raw_user = payload.get("User") or {}
    raw_item = payload.get("Item") or {}
    raw_session = payload.get("Session") or {}
    playback_info = payload.get("PlaybackInfo") or {}

    if event == "library.new":
        if not raw_item:
            return {"status": "ignored", "reason": "missing_item"}
        return handle_library_new(raw_item, AppSettings.load())

    user_id = str(raw_user.get("Id") or raw_session.get("UserId") or "").strip()
    username = str(raw_user.get("Name") or raw_session.get("UserName") or user_id).strip()

    if event not in {"playback.stop", "item.markplayed", "item.markunplayed"}:
        return {"status": "ignored", "reason": f"unsupported_event:{event}"}

    if not user_id or not raw_item:
        return {"status": "ignored", "reason": "missing_user_or_item"}

    app_settings = AppSettings.load()
    user, _ = EmbyUser.objects.get_or_create(
        emby_user_id=user_id,
        defaults={"username": username or user_id},
    )
    if username and user.username != username:
        user.username = username
        user.save(update_fields=["username", "updated_at"])

    item_name = str(raw_item.get("Name") or "Unknown")
    emby_item_id = str(raw_item.get("Id") or "").strip()

    if event == "item.markunplayed":
        ActivityLog.objects.create(
            event_type=ActivityLog.EventType.MARK_UNPLAYED,
            message=(
                f"{user.username} marked '{item_name}' unplayed in Emby "
                "(ignored per append-only policy)."
            ),
            user=user,
            metadata={"emby_item_id": emby_item_id, "event": event},
        )
        return {"status": "logged_unplayed"}

    if user.ignored:
        return {"status": "ignored", "reason": "user_ignored"}

    # Check completion for playback.stop (Emby has no dedicated scrobble event).
    completion_percent: float | None = None
    play_duration_seconds: int | None = None
    if event == "playback.stop":
        played_to_completion = bool(playback_info.get("PlayedToCompletion"))
        pos_ticks = (
            playback_info.get("PositionTicks")
            or raw_session.get("PlayState", {}).get("PositionTicks")
            or 0
        )
        runtime_ticks = raw_item.get("RunTimeTicks") or 0
        if pos_ticks:
            play_duration_seconds = int(pos_ticks) // 10_000_000
        if runtime_ticks and pos_ticks:
            completion_percent = min(
                100.0,
                round((float(pos_ticks) / float(runtime_ticks)) * 100, 1),
            )

        confirmed_played = played_to_completion or (
            completion_percent is not None
            and completion_percent >= float(app_settings.completion_threshold_percent)
        )
        # Double-check Emby API UserData.Played when completion isn't clear in the payload.
        if not confirmed_played and app_settings.emby_configured and emby_item_id:
            with EmbyClient(
                app_settings.emby_url,
                app_settings.emby_api_key,
                timeout=settings.HTTP_TIMEOUT_SECONDS,
            ) as emby_client:
                fetched = emby_client.get_item(user_id, emby_item_id)
                if fetched:
                    raw_item = _merge_emby_item(fetched, raw_item)
                    confirmed_played = bool((fetched.get("UserData") or {}).get("Played"))
        if not confirmed_played:
            return {"status": "ignored", "reason": "not_completed"}

    client_ctx: EmbyClient | None = None
    try:
        if app_settings.emby_configured:
            client_ctx = EmbyClient(
                app_settings.emby_url,
                app_settings.emby_api_key,
                timeout=settings.HTTP_TIMEOUT_SECONDS,
            )
        media_item, episode, item_kind, item_title, s_num, e_num = resolve_emby_item(
            client_ctx, _hydrate_emby_item(client_ctx, raw_item)
        )
    finally:
        if client_ctx is not None:
            client_ctx.close()

    watched_at = parse_emby_datetime(
        payload.get("Date") or (raw_item.get("UserData") or {}).get("LastPlayedDate")
    )
    record = record_watch(
        user,
        source=WatchRecord.Source.WEBHOOK,
        watched_at=watched_at,
        media_item=media_item,
        episode=episode,
        emby_item_id=emby_item_id,
        item_title=item_title,
        item_kind=item_kind,
        season_number=s_num,
        episode_number=e_num,
        play_duration_seconds=play_duration_seconds,
        completion_percent=completion_percent,
        app_settings=app_settings,
    )
    if record is None:
        return {"status": "deduplicated"}
    return {
        "status": "recorded",
        "watch_record_id": record.pk,
        "unmatched": record.unmatched,
    }
