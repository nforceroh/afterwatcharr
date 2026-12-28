from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from tracker.clients import EmbyClient, RadarrClient, SonarrClient
from tracker.models import (
    ActivityLog,
    AppSettings,
    ArrInstance,
    ArrLibraryLink,
    EmbyUser,
    Episode,
    MediaItem,
    SyncLock,
    SyncRun,
    WatchRecord,
)
from tracker.scheduler import run_scheduled_sync
from tracker.services import (
    handle_emby_webhook,
    ingest_emby_core_backfill,
    ingest_playback_reporting_backfill,
    merge_duplicate_media_items,
    parse_episode_item_name,
    record_watch,
    relink_unmatched_records,
    resolve_emby_item,
    run_sync_all,
    sync_arr_instance,
)
from tracker.sync_lock import sync_lock


@pytest.mark.django_db
def test_emby_user_tag_slug_and_override():
    user = EmbyUser.objects.create(emby_user_id="u1", username="Café Bob!")
    assert user.managed_tag("watched-") == "watched-cafe-bob"

    user.tag_slug_override = "Bobby K"
    user.save()
    assert user.managed_tag("aw-") == "aw-bobby-k"


@pytest.mark.django_db
def test_record_watch_deduplicates_within_window():
    user = EmbyUser.objects.create(emby_user_id="u1", username="Alice")
    movie = MediaItem.objects.create(kind=MediaItem.Kind.MOVIE, title="Dune", tmdb_id="438631")
    t0 = datetime(2026, 12, 1, 20, 0, tzinfo=UTC)

    first = record_watch(
        user,
        source=WatchRecord.Source.WEBHOOK,
        watched_at=t0,
        media_item=movie,
        item_kind=WatchRecord.ItemKind.MOVIE,
        apply_tags=False,
    )
    dup = record_watch(
        user,
        source=WatchRecord.Source.EMBY_API,
        watched_at=t0 + timedelta(minutes=3),
        media_item=movie,
        item_kind=WatchRecord.ItemKind.MOVIE,
        apply_tags=False,
    )
    rewatch = record_watch(
        user,
        source=WatchRecord.Source.WEBHOOK,
        watched_at=t0 + timedelta(hours=2),
        media_item=movie,
        item_kind=WatchRecord.ItemKind.MOVIE,
        apply_tags=False,
    )

    assert first is not None
    assert dup is None
    assert rewatch is not None
    assert WatchRecord.objects.count() == 2


@pytest.mark.django_db
def test_multi_instance_radarr_tagging_and_append_only():
    user = EmbyUser.objects.create(emby_user_id="u1", username="Alice")
    radarr_hd = ArrInstance.objects.create(
        name="Radarr 1080p",
        kind=ArrInstance.Kind.RADARR,
        url="http://radarr-hd:7878",
        api_key="k1",
    )
    radarr_4k = ArrInstance.objects.create(
        name="Radarr 4K",
        kind=ArrInstance.Kind.RADARR,
        url="http://radarr-4k:7878",
        api_key="k2",
    )

    movie_payload = [
        {
            "id": 10,
            "title": "Inception",
            "year": 2010,
            "tmdbId": 27205,
            "imdbId": "tt1375666",
            "tags": [1],
            "images": [{"coverType": "poster", "remoteUrl": "https://img/inception.jpg"}],
        }
    ]
    for inst in (radarr_hd, radarr_4k):
        fake = MagicMock(spec=RadarrClient)
        fake.list_tags.return_value = {1: "manual-keep"}
        fake.list_movies.return_value = movie_payload
        sync_arr_instance(inst, client=fake)

    assert MediaItem.objects.filter(kind=MediaItem.Kind.MOVIE, tmdb_id="27205").count() == 1
    assert ArrLibraryLink.objects.count() == 2

    mock_client = MagicMock(spec=RadarrClient)
    mock_client.ensure_tag.return_value = 99

    with patch("tracker.services.build_arr_client", return_value=mock_client):
        rec = record_watch(
            user,
            source=WatchRecord.Source.WEBHOOK,
            watched_at=datetime(2026, 12, 1, 21, 0, tzinfo=UTC),
            media_item=MediaItem.objects.get(tmdb_id="27205"),
            item_kind=WatchRecord.ItemKind.MOVIE,
            apply_tags=True,
        )

    assert rec is not None
    assert rec.unmatched is False
    assert mock_client.add_tag.call_count == 2
    for link in ArrLibraryLink.objects.all():
        assert "manual-keep" in link.current_tags
        assert "watched-alice" in link.current_tags
        assert "watched-alice" in link.applied_managed_tags


@pytest.mark.django_db
def test_unmatched_watch_relinks_after_arr_sync():
    user = EmbyUser.objects.create(emby_user_id="u1", username="Alice")
    show = MediaItem.objects.create(kind=MediaItem.Kind.SERIES, title="Severance", tvdb_id="371980")
    ep = Episode.objects.create(
        media_item=show,
        season_number=1,
        episode_number=1,
        title="Good News",
    )
    rec = record_watch(
        user,
        source=WatchRecord.Source.EMBY_API,
        watched_at=datetime(2026, 12, 1, 20, 0, tzinfo=UTC),
        media_item=show,
        episode=ep,
        item_kind=WatchRecord.ItemKind.EPISODE,
        season_number=1,
        episode_number=1,
        apply_tags=False,
    )
    assert rec is not None and rec.unmatched is True

    sonarr = ArrInstance.objects.create(
        name="Sonarr", kind=ArrInstance.Kind.SONARR, url="http://sonarr:8989", api_key="k"
    )
    fake = MagicMock(spec=SonarrClient)
    fake.list_tags.return_value = {}
    fake.list_series.return_value = [
        {"id": 5, "title": "Severance", "year": 2022, "tvdbId": 371980, "tags": []}
    ]
    sync_arr_instance(sonarr, client=fake)

    assert relink_unmatched_records() == 1
    rec.refresh_from_db()
    assert rec.unmatched is False


@pytest.mark.django_db
def test_webhook_markunplayed_is_append_only():
    user = EmbyUser.objects.create(emby_user_id="u1", username="Alice")
    movie = MediaItem.objects.create(kind=MediaItem.Kind.MOVIE, title="Matrix", tmdb_id="603")
    record_watch(
        user,
        source=WatchRecord.Source.WEBHOOK,
        watched_at=datetime(2026, 12, 1, 20, 0, tzinfo=UTC),
        media_item=movie,
        item_kind=WatchRecord.ItemKind.MOVIE,
        apply_tags=False,
    )

    result = handle_emby_webhook(
        {
            "Event": "item.markunplayed",
            "User": {"Id": "u1", "Name": "Alice"},
            "Item": {"Id": "m1", "Name": "Matrix", "Type": "Movie"},
        }
    )

    assert result["status"] == "logged_unplayed"
    assert WatchRecord.objects.count() == 1
    assert ActivityLog.objects.filter(event_type=ActivityLog.EventType.MARK_UNPLAYED).exists()


@pytest.mark.django_db
def test_webhook_auth_and_multipart_payload(settings):
    settings.WEBHOOK_SECRET = "super-secret"
    client = Client()
    url = reverse("tracker:emby_webhook")

    assert client.post(url, data="{}", content_type="application/json").status_code == 403
    assert (
        client.post(f"{url}?token=wrong", data="{}", content_type="application/json").status_code
        == 403
    )

    payload = {
        "Event": "item.markplayed",
        "User": {"Id": "u2", "Name": "Bob"},
        "Item": {
            "Id": "emby-42",
            "Name": "Arrival",
            "Type": "Movie",
            "ProductionYear": 2016,
            "ProviderIds": {"Tmdb": "329865"},
        },
    }
    resp = client.post(
        f"{url}?token=super-secret",
        data={"data": json.dumps(payload)},
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "recorded"
    assert WatchRecord.objects.filter(user__username="Bob", unmatched=True).count() == 1

    # Header token works for playback.stop below threshold (ignored).
    stop_payload = {
        "Event": "playback.stop",
        "User": {"Id": "u2", "Name": "Bob"},
        "Item": {"Id": "emby-99", "Name": "Blade Runner", "Type": "Movie", "RunTimeTicks": 1000},
        "PlaybackInfo": {"PositionTicks": 200, "PlayedToCompletion": False},
    }
    resp2 = client.post(
        url,
        data=json.dumps(stop_payload),
        content_type="application/json",
        HTTP_X_AFTERWATCHARR_TOKEN="super-secret",
    )
    assert resp2.status_code == 202
    assert resp2.json()["reason"] == "not_completed"


@pytest.mark.django_db
def test_playback_reporting_threshold_and_parse():
    series, season, episode, title = parse_episode_item_name("Andor - s01e03 - Reckoning")
    assert (series, season, episode, title) == ("Andor", 1, 3, "Reckoning")

    EmbyUser.objects.create(emby_user_id="u1", username="Alice")
    app_settings = AppSettings.load()
    app_settings.completion_threshold_percent = 90
    app_settings.save()

    fake_emby = MagicMock()
    fake_emby.get_playback_reporting_history.return_value = [
        {
            "DateCreated": "2026-11-10 21:00:00.123456",
            "UserId": "u1",
            "ItemId": "ep-1",
            "ItemType": "Episode",
            "ItemName": "Andor - s01e03 - Reckoning",
            "PlayDuration": 300,  # 10% of 3000s -> skipped
        },
        {
            "DateCreated": "2026-11-10 22:00:00.123456",
            "UserId": "u1",
            "ItemId": "ep-1",
            "ItemType": "Episode",
            "ItemName": "Andor - s01e03 - Reckoning",
            "PlayDuration": 2800,  # 93.3% -> recorded
        },
    ]
    fake_emby.get_item.return_value = {
        "Id": "ep-1",
        "Type": "Episode",
        "Name": "Reckoning",
        "RunTimeTicks": 3000 * 10_000_000,
        "SeriesId": "ser-1",
        "SeriesName": "Andor",
        "ParentIndexNumber": 1,
        "IndexNumber": 3,
    }
    fake_emby.get_series.return_value = {
        "Id": "ser-1",
        "Name": "Andor",
        "ProviderIds": {"Tvdb": "393189"},
    }

    stats = ingest_playback_reporting_backfill(fake_emby, app_settings)
    assert stats["records_created"] == 1
    assert stats["skipped_below_threshold"] == 1
    assert WatchRecord.objects.count() == 1


@pytest.mark.django_db
def test_healthz():
    client = Client()
    resp = client.get(reverse("tracker:healthz"))
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


def test_emby_get_series_uses_ids_query_param():
    with EmbyClient("http://emby:8096", "tok") as client:
        mock_response = MagicMock()
        mock_response.json.return_value = {
            "Items": [{"Id": "139988", "Name": "Tulsa King", "ProviderIds": {"Tvdb": "413215"}}]
        }
        mock_response.raise_for_status.return_value = None
        with patch.object(client._client, "get", return_value=mock_response) as mock_get:
            series = client.get_series("139988")
            assert series is not None and series["Name"] == "Tulsa King"
            mock_get.assert_called_once()
            path_arg = mock_get.call_args.args[0]
            params_arg = mock_get.call_args.kwargs["params"]
            assert path_arg == "/Items"
            assert params_arg["Ids"] == "139988"


@pytest.mark.django_db
def test_resolve_episode_does_not_poison_series_with_episode_provider_ids():
    fake_emby = MagicMock()
    fake_emby.get_series.return_value = None  # simulate transient Emby failure
    raw_episode = {
        "Id": "ep-1",
        "Type": "Episode",
        "Name": "The End",
        "SeriesId": "series-108034",
        "SeriesName": "Fallout",
        "ParentIndexNumber": 1,
        "IndexNumber": 1,
        "ProviderIds": {"Tvdb": "11296159", "Imdb": "tt35270590"},
    }
    media_item, ep, *_ = resolve_emby_item(fake_emby, raw_episode)
    assert media_item is not None
    assert media_item.tvdb_id == ""
    assert media_item.imdb_id == ""
    assert media_item.emby_item_id == "series-108034"
    assert ep is not None and ep.season_number == 1 and ep.episode_number == 1


@pytest.mark.django_db
def test_merge_duplicate_media_items_merges_series_and_deduplicates_watches():
    alice = EmbyUser.objects.create(emby_user_id="u1", username="Alice")
    sonarr = ArrInstance.objects.create(
        name="Sonarr", kind=ArrInstance.Kind.SONARR, url="http://sonarr:8989", api_key="k"
    )
    winner = MediaItem.objects.create(
        kind=MediaItem.Kind.SERIES,
        title="Fallout",
        year=2024,
        tvdb_id="416744",
        emby_item_id="108034",
    )
    ArrLibraryLink.objects.create(arr_instance=sonarr, media_item=winner, external_id=10)
    loser = MediaItem.objects.create(
        kind=MediaItem.Kind.SERIES,
        title="Fallout",
        year=None,
        tvdb_id="11296159",
        emby_item_id="108034",
    )
    w_ep = Episode.objects.create(media_item=winner, season_number=1, episode_number=1)
    l_ep1 = Episode.objects.create(
        media_item=loser, season_number=1, episode_number=1, title="The End"
    )
    l_ep2 = Episode.objects.create(
        media_item=loser, season_number=1, episode_number=2, title="The Target"
    )
    t0 = datetime(2026, 12, 1, 20, 0, tzinfo=UTC)
    WatchRecord.objects.create(
        user=alice,
        media_item=winner,
        episode=w_ep,
        source=WatchRecord.Source.EMBY_API,
        watched_at=t0,
        item_kind=WatchRecord.ItemKind.EPISODE,
        season_number=1,
        episode_number=1,
    )
    WatchRecord.objects.create(
        user=alice,
        media_item=loser,
        episode=l_ep1,
        source=WatchRecord.Source.EMBY_API,
        watched_at=t0 + timedelta(minutes=1),
        item_kind=WatchRecord.ItemKind.EPISODE,
        season_number=1,
        episode_number=1,
        unmatched=True,
    )
    WatchRecord.objects.create(
        user=alice,
        media_item=loser,
        episode=l_ep2,
        source=WatchRecord.Source.EMBY_API,
        watched_at=t0 + timedelta(hours=1),
        item_kind=WatchRecord.ItemKind.EPISODE,
        season_number=1,
        episode_number=2,
        unmatched=True,
    )

    merged = merge_duplicate_media_items(dedup_window_minutes=5)
    assert merged == 1
    assert MediaItem.objects.filter(kind=MediaItem.Kind.SERIES).count() == 1
    assert MediaItem.objects.get().pk == winner.pk
    assert winner.episodes.count() == 2
    assert Episode.objects.get(media_item=winner, episode_number=1).title == "The End"
    assert winner.watch_records.count() == 2
    assert winner.watch_records.filter(unmatched=True).count() == 0


@pytest.mark.django_db
def test_library_new_webhook_adds_movie_and_links_radarr():
    radarr = ArrInstance.objects.create(
        name="Radarr",
        kind=ArrInstance.Kind.RADARR,
        url="http://radarr:7878",
        api_key="k",
    )
    fake_radarr = MagicMock(spec=RadarrClient)
    fake_radarr.__enter__.return_value = fake_radarr
    fake_radarr.__exit__.return_value = None
    fake_radarr.find_movies_by_tmdb.return_value = [
        {
            "id": 77,
            "title": "New Release",
            "year": 2026,
            "tmdbId": 555123,
            "imdbId": "tt5551234",
            "tags": [],
        }
    ]
    fake_radarr.list_tags.return_value = {}

    with patch("tracker.services.build_arr_client", return_value=fake_radarr):
        result = handle_emby_webhook(
            {
                "Event": "library.new",
                "Item": {
                    "Id": "emby-777",
                    "Name": "New Release",
                    "Type": "Movie",
                    "ProductionYear": 2026,
                    "ProviderIds": {"Tmdb": "555123", "Imdb": "tt5551234"},
                },
            }
        )

    assert result["status"] == "media_added"
    assert result["arr_links_added"] == 1
    movie = MediaItem.objects.get(tmdb_id="555123")
    assert ArrLibraryLink.objects.filter(arr_instance=radarr, media_item=movie).exists()
    assert ActivityLog.objects.filter(event_type=ActivityLog.EventType.MEDIA_ADDED).exists()


@pytest.mark.django_db
def test_library_new_webhook_episode_links_sonarr_and_records_episode():
    ArrInstance.objects.create(
        name="Sonarr",
        kind=ArrInstance.Kind.SONARR,
        url="http://sonarr:8989",
        api_key="k",
    )
    app_settings = AppSettings.load()
    app_settings.emby_url = "http://emby:8096"
    app_settings.emby_api_key = "emby-key"
    app_settings.save()

    fake_emby = MagicMock()
    fake_emby.__enter__.return_value = fake_emby
    fake_emby.__exit__.return_value = None
    fake_emby.get_series.return_value = {
        "Id": "ser-200",
        "Name": "New Show",
        "ProductionYear": 2026,
        "ProviderIds": {"Tvdb": "999888"},
    }

    fake_sonarr = MagicMock(spec=SonarrClient)
    fake_sonarr.__enter__.return_value = fake_sonarr
    fake_sonarr.__exit__.return_value = None
    fake_sonarr.find_series_by_tvdb.return_value = [
        {"id": 42, "title": "New Show", "year": 2026, "tvdbId": 999888, "tags": []}
    ]
    fake_sonarr.list_tags.return_value = {}

    with (
        patch("tracker.services.EmbyClient", return_value=fake_emby),
        patch("tracker.services.build_arr_client", return_value=fake_sonarr),
    ):
        result = handle_emby_webhook(
            {
                "Event": "library.new",
                "Item": {
                    "Id": "ep-201",
                    "Name": "Pilot",
                    "Type": "Episode",
                    "SeriesId": "ser-200",
                    "SeriesName": "New Show",
                    "ParentIndexNumber": 1,
                    "IndexNumber": 1,
                },
            }
        )

    assert result["status"] == "media_added"
    assert result["arr_links_added"] == 1
    show = MediaItem.objects.get(tvdb_id="999888")
    assert Episode.objects.filter(media_item=show, season_number=1, episode_number=1).exists()
    assert show.arr_links.count() == 1


@pytest.mark.django_db
def test_immediate_watch_hydrates_minimal_item_and_links_all_radarr_instances():
    cfg = AppSettings.load()
    cfg.emby_url = "http://emby:8096"
    cfg.emby_api_key = "key"
    cfg.save()
    for name in ("Radarr HD", "Radarr 4K"):
        ArrInstance.objects.create(
            name=name, kind=ArrInstance.Kind.RADARR, url="http://radarr:7878", api_key="k"
        )

    emby = MagicMock(spec=EmbyClient)
    emby.get_item_by_id.return_value = {
        "Id": "movie-1",
        "Type": "Movie",
        "Name": "New Movie",
        "ProviderIds": {"Tmdb": "12345"},
    }
    radarr = MagicMock(spec=RadarrClient)
    radarr.__enter__.return_value = radarr
    radarr.find_movies_by_tmdb.return_value = [
        {"id": 5, "title": "New Movie", "tmdbId": 12345, "tags": []}
    ]
    radarr.list_tags.return_value = {}
    radarr.ensure_tag.return_value = 7

    with (
        patch("tracker.services.EmbyClient", return_value=emby),
        patch("tracker.services.build_arr_client", return_value=radarr),
    ):
        result = handle_emby_webhook(
            {
                "Event": "item.markplayed",
                "User": {"Id": "user-1", "Name": "Alice"},
                "Item": {"Id": "movie-1"},
            }
        )

    assert result["status"] == "recorded"
    assert result["unmatched"] is False
    movie = MediaItem.objects.get()
    assert (movie.title, movie.tmdb_id, movie.emby_item_id) == ("New Movie", "12345", "movie-1")
    assert movie.arr_links.count() == 2
    assert movie.watch_records.get().user.username == "Alice"
    assert radarr.add_tag.call_count == 2
    emby.get_item_by_id.assert_called_once_with("movie-1")


@pytest.mark.django_db
def test_library_new_without_user_hydrates_episode_and_reconciles_earlier_watches():
    cfg = AppSettings.load()
    cfg.emby_url = "http://emby:8096"
    cfg.emby_api_key = "key"
    cfg.save()
    user = EmbyUser.objects.create(emby_user_id="user-1", username="Alice")
    show = MediaItem.objects.create(
        kind=MediaItem.Kind.SERIES, title="New Show", emby_item_id="series-1"
    )
    episode = Episode.objects.create(
        media_item=show, season_number=1, episode_number=2, emby_item_id="episode-2"
    )
    record = record_watch(
        user,
        source=WatchRecord.Source.WEBHOOK,
        watched_at=datetime(2026, 12, 1, 20, 0, tzinfo=UTC),
        media_item=show,
        episode=episode,
        emby_item_id="episode-2",
        item_kind=WatchRecord.ItemKind.EPISODE,
        apply_tags=False,
    )
    assert record is not None and record.unmatched
    sonarr = ArrInstance.objects.create(
        name="Sonarr", kind=ArrInstance.Kind.SONARR, url="http://sonarr:8989", api_key="k"
    )
    emby = MagicMock(spec=EmbyClient)
    emby.get_item_by_id.return_value = {
        "Id": "episode-2",
        "Type": "Episode",
        "Name": "Second Episode",
        "SeriesId": "series-1",
        "SeriesName": "New Show",
        "ParentIndexNumber": 1,
        "IndexNumber": 2,
    }
    emby.get_series.return_value = {"ProviderIds": {"Tvdb": "12345"}}
    sonarr_client = MagicMock(spec=SonarrClient)
    sonarr_client.__enter__.return_value = sonarr_client
    sonarr_client.find_series_by_tvdb.return_value = [
        {"id": 8, "title": "New Show", "tvdbId": 12345, "tags": []}
    ]
    sonarr_client.list_tags.return_value = {}
    sonarr_client.ensure_tag.return_value = 9

    with (
        patch("tracker.services.EmbyClient", return_value=emby),
        patch("tracker.services.build_arr_client", return_value=sonarr_client),
    ):
        result = handle_emby_webhook({"Event": "library.new", "Item": {"Id": "episode-2"}})

    assert result["status"] == "media_added"
    assert result["episode_id"] == episode.pk
    assert result["arr_links_added"] == 1
    assert sonarr.links.get().media_item_id == show.pk
    record.refresh_from_db()
    episode.refresh_from_db()
    assert record.unmatched is False
    assert episode.title == "Second Episode"
    assert sonarr_client.add_tag.call_args.args == (8, 9)
    assert WatchRecord.objects.count() == 1
    emby.get_item_by_id.assert_called_once_with("episode-2")


@pytest.mark.django_db
def test_hydrated_watch_merges_media_previously_added_without_provider_ids():
    cfg = AppSettings.load()
    cfg.emby_url = "http://emby:8096"
    cfg.emby_api_key = "key"
    cfg.save()
    user = EmbyUser.objects.create(emby_user_id="user-1", username="Alice")
    bare = MediaItem.objects.create(
        kind=MediaItem.Kind.MOVIE, title="Unknown Movie", emby_item_id="movie-1"
    )
    record = record_watch(
        user,
        source=WatchRecord.Source.WEBHOOK,
        watched_at=datetime(2026, 12, 1, 20, 0, tzinfo=UTC),
        media_item=bare,
        item_kind=WatchRecord.ItemKind.MOVIE,
        apply_tags=False,
    )
    assert record is not None
    radarr = ArrInstance.objects.create(
        name="Radarr", kind=ArrInstance.Kind.RADARR, url="http://radarr:7878", api_key="k"
    )
    arr_item = MediaItem.objects.create(
        kind=MediaItem.Kind.MOVIE, title="New Movie", tmdb_id="12345"
    )
    ArrLibraryLink.objects.create(arr_instance=radarr, media_item=arr_item, external_id=5)
    emby = MagicMock(spec=EmbyClient)
    emby.get_item_by_id.return_value = {
        "Id": "movie-1", "Type": "Movie", "Name": "New Movie", "ProviderIds": {"Tmdb": "12345"}
    }
    radarr_client = MagicMock(spec=RadarrClient)
    radarr_client.ensure_tag.return_value = 7

    with (
        patch("tracker.services.EmbyClient", return_value=emby),
        patch("tracker.services.build_arr_client", return_value=radarr_client),
    ):
        result = handle_emby_webhook(
            {
                "Event": "item.markplayed",
                "Date": "2026-12-01T20:02:00Z",
                "User": {"Id": "user-1"},
                "Item": {"Id": "movie-1"},
            }
        )

    assert result["status"] == "deduplicated"
    assert MediaItem.objects.count() == 1
    record.refresh_from_db()
    assert record.media_item_id == arr_item.pk
    assert record.unmatched is False
    radarr_client.add_tag.assert_called_once_with(5, 7)


def test_emby_get_item_by_id_uses_ids_query_param():
    with EmbyClient("http://emby:8096", "tok") as client:
        response = MagicMock()
        response.json.return_value = {"Items": [{"Id": "item-1", "Type": "Movie"}]}
        with patch.object(client._client, "get", return_value=response) as mock_get:
            assert client.get_item_by_id("item-1") == {"Id": "item-1", "Type": "Movie"}
        assert mock_get.call_args.args == ("/Items",)
        assert mock_get.call_args.kwargs["params"]["Ids"] == "item-1"
        assert "ProviderIds" in mock_get.call_args.kwargs["params"]["Fields"]


@pytest.mark.django_db
def test_json_library_new_merges_missing_provider_ids_and_preserves_event_fields(settings):
    settings.WEBHOOK_SECRET = "secret"
    cfg = AppSettings.load()
    cfg.emby_url = "http://emby:8096"
    cfg.emby_api_key = "key"
    cfg.save()
    emby = MagicMock(spec=EmbyClient)
    emby.get_item_by_id.return_value = {
        "Id": "movie-1",
        "Type": "Movie",
        "Name": "Fetched name",
        "ProviderIds": {"Tmdb": "12345", "Imdb": "tt12345"},
    }

    with patch("tracker.services.EmbyClient", return_value=emby):
        response = Client().post(
            reverse("tracker:emby_webhook"),
            data=json.dumps(
                {
                    "Event": "library.new",
                    "Item": {
                        "Id": "movie-1",
                        "Type": "Movie",
                        "Name": "Event name",
                        "ProviderIds": {"Imdb": "tt12345"},
                    },
                }
            ),
            content_type="application/json",
            HTTP_X_AFTERWATCHARR_TOKEN="secret",
        )

    assert response.status_code == 200
    movie = MediaItem.objects.get()
    assert (movie.title, movie.tmdb_id, movie.imdb_id) == ("Event name", "12345", "tt12345")
    emby.get_item_by_id.assert_called_once_with("movie-1")


@pytest.mark.django_db
def test_scheduler_runs_when_due_and_manual_sync_resets_timer(settings):
    settings.AUTO_SYNC_INTERVAL_SECONDS = 3600
    now = timezone.now()
    first = run_scheduled_sync(now)
    assert first is not None and first.triggered_by == "scheduler"
    assert run_scheduled_sync(now + timedelta(minutes=59)) is None
    assert SyncRun.objects.count() == 1

    manual = run_sync_all(triggered_by="webui:alice")
    assert manual is not None
    SyncRun.objects.filter(pk=manual.pk).update(started_at=now + timedelta(hours=1))
    assert run_scheduled_sync(now + timedelta(hours=1, minutes=59)) is None
    second = run_scheduled_sync(now + timedelta(hours=2))
    assert second is not None and second.triggered_by == "scheduler"
    assert SyncRun.objects.count() == 3


@pytest.mark.django_db
def test_sync_lease_prevents_overlap_and_marks_interrupted_runs_failed():
    now = timezone.now()
    stale = SyncRun.objects.create(status=SyncRun.Status.RUNNING, triggered_by="webui")
    SyncLock.objects.create(pk=1, owner="previous", expires_at=now + timedelta(seconds=30))
    with patch("tracker.scheduler.timezone.now", return_value=now):
        assert run_scheduled_sync() is None
    with patch("tracker.sync_lock.timezone.now", return_value=now):
        assert run_sync_all() is None
    assert SyncRun.objects.count() == 1

    SyncLock.objects.filter(pk=1).update(expires_at=now - timedelta(seconds=1))
    with patch("tracker.services.timezone.now", return_value=now):
        recovered = run_sync_all(triggered_by="scheduler")
    assert recovered is not None
    stale.refresh_from_db()
    assert stale.status == SyncRun.Status.FAILED
    assert "interrupted" in stale.error
    assert SyncRun.objects.count() == 2
    assert SyncLock.objects.get(pk=1).owner == ""


@pytest.mark.django_db
def test_sync_lease_releases_after_failure_and_blocks_concurrent_acquisition():
    with pytest.raises(ValueError, match="failure"), sync_lock() as acquired:
        assert acquired
        lock = SyncLock.objects.get(pk=1)
        assert lock.owner
        assert lock.expires_at is not None
        with sync_lock() as second:
            assert second is False
        raise ValueError("failure")
    lock.refresh_from_db()
    assert lock.owner == "" and lock.expires_at is None
    with sync_lock() as acquired:
        assert acquired


@pytest.mark.django_db
def test_backfill_defers_tags_and_full_sync_relinks_and_tags_existing_watches():
    user = EmbyUser.objects.create(emby_user_id="u1", username="Alice")
    settings = AppSettings.load()
    settings.emby_url = "http://emby:8096"
    settings.emby_api_key = "key"
    settings.playback_reporting_enabled = False
    settings.save()
    ArrInstance.objects.create(
        name="Radarr", kind=ArrInstance.Kind.RADARR, url="http://radarr:7878", api_key="k"
    )
    emby = MagicMock(spec=EmbyClient)
    emby.__enter__.return_value = emby
    emby.list_users.return_value = []
    emby.get_played_items.return_value = [{
        "Id": "movie-1", "Type": "Movie", "Name": "New Movie",
        "ProviderIds": {"Tmdb": "12345"}, "UserData": {"LastPlayedDate": "2026-12-01T20:00:00Z"},
    }]
    radarr = MagicMock(spec=RadarrClient)
    radarr.list_tags.return_value = {}
    radarr.list_movies.return_value = [
        {"id": 5, "title": "New Movie", "tmdbId": 12345, "tags": []}
    ]
    radarr.ensure_tag.return_value = 7

    assert ingest_emby_core_backfill(emby, settings)["records_created"] == 1
    watch = WatchRecord.objects.get(user=user)
    assert watch.unmatched
    radarr.ensure_tag.assert_not_called()

    with (
        patch("tracker.services.EmbyClient", return_value=emby),
        patch("tracker.services.build_arr_client", return_value=radarr),
    ):
        run = run_sync_all()

    assert run is not None and run.status == SyncRun.Status.COMPLETED
    assert run.summary["relinked_records"] == 1
    assert run.summary["tags_applied"] == 1
    watch.refresh_from_db()
    assert not watch.unmatched
    assert WatchRecord.objects.count() == 1
    radarr.add_tag.assert_called_once_with(5, 7)


@pytest.mark.django_db
def test_duplicate_webhook_reconciles_existing_link_and_all_unmatched_watches():
    alice = EmbyUser.objects.create(emby_user_id="alice", username="Alice")
    bob = EmbyUser.objects.create(emby_user_id="bob", username="Bob")
    movie = MediaItem.objects.create(
        kind=MediaItem.Kind.MOVIE, title="New Movie", emby_item_id="movie-1", tmdb_id="12345"
    )
    timestamp = datetime(2026, 12, 1, 20, 0, tzinfo=UTC)
    for user in (alice, bob):
        record_watch(
            user, source=WatchRecord.Source.WEBHOOK, watched_at=timestamp,
            media_item=movie, item_kind=WatchRecord.ItemKind.MOVIE, apply_tags=False,
        )
    instance = ArrInstance.objects.create(
        name="Radarr", kind=ArrInstance.Kind.RADARR, url="http://radarr:7878", api_key="k"
    )
    ArrLibraryLink.objects.create(arr_instance=instance, media_item=movie, external_id=5)
    radarr = MagicMock(spec=RadarrClient)
    radarr.ensure_tag.return_value = 7

    with patch("tracker.services.build_arr_client", return_value=radarr):
        result = handle_emby_webhook({
            "Event": "item.markplayed", "Date": "2026-12-01T20:01:00Z",
            "User": {"Id": "alice"}, "Item": {"Id": "movie-1", "Type": "Movie",
            "Name": "New Movie", "ProviderIds": {"Tmdb": "12345"}},
        })

    assert result["status"] == "deduplicated"
    assert WatchRecord.objects.count() == 2
    assert not WatchRecord.objects.filter(unmatched=True).exists()
    assert radarr.add_tag.call_count == 2
    assert {call.args[0] for call in radarr.ensure_tag.call_args_list} == {
        "watched-alice", "watched-bob"
    }
