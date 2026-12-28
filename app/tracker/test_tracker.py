from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.test import Client
from django.urls import reverse

from tracker.clients import EmbyClient, RadarrClient, SonarrClient
from tracker.models import (
    ActivityLog,
    AppSettings,
    ArrInstance,
    ArrLibraryLink,
    EmbyUser,
    Episode,
    MediaItem,
    WatchRecord,
)
from tracker.services import (
    handle_emby_webhook,
    ingest_playback_reporting_backfill,
    merge_duplicate_media_items,
    parse_episode_item_name,
    record_watch,
    relink_unmatched_records,
    resolve_emby_item,
    sync_arr_instance,
)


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
