from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from tracker.clients import ClientError
from tracker.models import (
    ActivityLog,
    AppSettings,
    ArrInstance,
    EmbyUser,
    Episode,
    MediaItem,
    SyncRun,
    WatchRecord,
)


@pytest.fixture
def admin_client():
    user = get_user_model().objects.create_superuser("admin", "admin@example.com", "pw-12345")
    client = Client()
    client.force_login(user)
    return client


@pytest.mark.django_db
def test_webui_requires_login():
    client = Client()
    for name in (
        "webui:dashboard",
        "webui:movies",
        "webui:series",
        "webui:users",
        "webui:settings",
        "webui:activity_log",
    ):
        resp = client.get(reverse(name))
        assert resp.status_code == 302
        assert "/login/" in resp["Location"]


@pytest.mark.django_db
def test_pages_render_and_series_episode_drilldown(admin_client):
    alice = EmbyUser.objects.create(emby_user_id="u1", username="Alice")
    show = MediaItem.objects.create(
        kind=MediaItem.Kind.SERIES, title="Severance", year=2022, tvdb_id="371980"
    )
    ep = Episode.objects.create(
        media_item=show, season_number=1, episode_number=1, title="Good News About Hell"
    )
    WatchRecord.objects.create(
        user=alice,
        media_item=show,
        episode=ep,
        source=WatchRecord.Source.WEBHOOK,
        watched_at=datetime(2026, 12, 1, 20, 0, tzinfo=UTC),
        item_title="Severance - Good News About Hell",
        item_kind=WatchRecord.ItemKind.EPISODE,
        season_number=1,
        episode_number=1,
    )

    assert admin_client.get(reverse("webui:dashboard")).status_code == 200
    assert admin_client.get(reverse("webui:movies")).status_code == 200
    assert admin_client.get(f"{reverse('webui:series')}?view=table").status_code == 200

    detail = admin_client.get(reverse("webui:series_detail", args=[show.pk]))
    assert detail.status_code == 200
    assert b"S01E01" in detail.content
    assert b"Good News About Hell" in detail.content
    assert b"Alice" in detail.content


@pytest.mark.django_db
def test_settings_preserves_masked_api_key_and_manages_arr(admin_client):
    cfg = AppSettings.load()
    cfg.emby_url = "http://emby:8096"
    cfg.emby_api_key = "existing-secret-key"
    cfg.save()

    resp = admin_client.post(
        reverse("webui:settings"),
        {
            "emby_url": "http://emby:8096",
            "emby_api_key": "",
            "tag_prefix": "aw-",
            "completion_threshold_percent": 85,
            "dedup_window_minutes": 10,
            "playback_reporting_enabled": "on",
        },
    )
    assert resp.status_code == 302
    cfg.refresh_from_db()
    assert cfg.emby_api_key == "existing-secret-key"
    assert cfg.tag_prefix == "aw-"
    assert cfg.completion_threshold_percent == 85

    admin_client.post(
        reverse("webui:arr_add"),
        {
            "name": "Radarr 4K",
            "kind": "radarr",
            "url": "http://radarr-4k:7878",
            "api_key": "radarr-secret",
            "enabled": "on",
        },
    )
    assert ArrInstance.objects.filter(name="Radarr 4K").exists()


@pytest.mark.django_db
def test_user_update_and_history_export(admin_client):
    user = EmbyUser.objects.create(emby_user_id="u1", username="=EvilFormula")
    WatchRecord.objects.create(
        user=user,
        source=WatchRecord.Source.EMBY_API,
        watched_at=datetime(2026, 12, 2, 12, 0, tzinfo=UTC),
        item_title="Test Movie",
        item_kind=WatchRecord.ItemKind.MOVIE,
        unmatched=True,
    )

    resp_json = admin_client.get(reverse("webui:export_history", args=["json"]))
    assert resp_json.status_code == 200
    data = json.loads(resp_json.content)
    assert len(data) == 1
    assert data[0]["unmatched"] is True

    resp_csv = admin_client.get(reverse("webui:export_history", args=["csv"]))
    assert resp_csv.status_code == 200
    assert b"'=EvilFormula" in resp_csv.content

    admin_client.post(
        reverse("webui:user_update", args=[user.pk]),
        {"tag_slug_override": "safe-name", "ignored": "on"},
    )
    user.refresh_from_db()
    assert user.tag_slug_override == "safe-name"
    assert user.ignored is True


@pytest.mark.django_db
def test_activity_log_refreshes_without_reloading_and_keeps_pagination(admin_client):
    url = reverse("webui:activity_log")
    history = reverse("webui:history")
    first = admin_client.get(f"{history}?tab=activity")
    assert b"data-activity-log-refresh" in first.content
    assert b"Updates every 5 seconds" in first.content
    assert b"No activity events yet" in first.content
    assert b"data-activity-log-refresh" not in admin_client.get(history).content

    ActivityLog.objects.create(event_type=ActivityLog.EventType.SYNC_STARTED, message="Started")
    response = admin_client.get(f"{url}?page=1")
    assert response.status_code == 200
    assert b"Started" in response.content
    assert b"<!DOCTYPE" not in response.content
    assert "no-store" in response["Cache-Control"]
    assert b"Started" in admin_client.get(f"{history}?tab=activity").content

    ActivityLog.objects.bulk_create(
        [
            ActivityLog(event_type=ActivityLog.EventType.WATCH_RECORDED, message=f"Event {i}")
            for i in range(51)
        ]
    )
    page = admin_client.get(f"{url}?page=2")
    assert b"Page 2 of 2" in page.content
    assert b"Started" in page.content
    assert b"Event 0" in page.content
    assert b"Event 50" not in page.content
    assert b"?tab=activity&page=1" in page.content
    assert b"data-activity-log-url=\"/history/activity/?page=2\"" in admin_client.get(
        f"{history}?tab=activity&page=2"
    ).content


@pytest.mark.django_db
def test_dashboard_compact_activity_refresh_shows_only_latest_ten(admin_client):
    url = reverse("webui:activity_log")
    dashboard = reverse("webui:dashboard")
    assert b"No activity logged yet" in admin_client.get(dashboard).content
    ActivityLog.objects.bulk_create(
        [
            ActivityLog(event_type=ActivityLog.EventType.MEDIA_ADDED, message=f"Media {i}")
            for i in range(11)
        ]
    )
    response = admin_client.get(f"{url}?compact=1")
    assert response.status_code == 200
    assert b"Media 10" in response.content
    assert b"Media 1" in response.content
    assert b"Media 0" not in response.content
    assert b"<th>" not in response.content
    assert b"data-activity-log-refresh" in admin_client.get(dashboard).content


@pytest.mark.django_db
def test_history_filter_searches_item_user_and_media_title(admin_client):
    user = EmbyUser.objects.create(emby_user_id="u1", username="Alice")
    movie = MediaItem.objects.create(kind=MediaItem.Kind.MOVIE, title="Linked Movie")
    for title, media in (("Unmatched item", None), ("Different title", movie)):
        WatchRecord.objects.create(
            user=user, source=WatchRecord.Source.WEBHOOK,
            watched_at=datetime(2026, 12, 1, 20, 0, tzinfo=UTC),
            item_title=title, media_item=media,
        )
    url = reverse("webui:history")
    for query in ("unmatched", "alice", "linked movie"):
        response = admin_client.get(url, {"q": query})
        assert response.status_code == 200
        assert len(response.context["watch_page"]) == (2 if query == "alice" else 1)


@pytest.mark.django_db
def test_activity_reads_are_compact_and_history_only_queries_the_active_tab(admin_client):
    url = reverse("webui:activity_log")
    with CaptureQueriesContext(connection) as queries:
        response = admin_client.get(url, {"compact": 1})
    assert response.status_code == 200
    activity_queries = [q["sql"] for q in queries if "tracker_activitylog" in q["sql"]]
    assert len(activity_queries) == 1
    assert "JOIN" not in activity_queries[0]
    assert "COUNT" not in activity_queries[0]

    with CaptureQueriesContext(connection) as queries:
        admin_client.get(reverse("webui:history"), {"tab": "watches"})
    assert not any("tracker_activitylog" in q["sql"] for q in queries)


@pytest.mark.django_db
def test_sync_status_refresh_discovers_new_runs_on_dashboard_and_settings(admin_client):
    dashboard = admin_client.get(reverse("webui:dashboard"))
    settings = admin_client.get(reverse("webui:settings"))
    assert b"data-sync-status-url" in dashboard.content
    assert b"data-sync-status-url" in settings.content
    assert b"data-sync-status-refresh" in dashboard.content
    assert b"No sync has run yet" in dashboard.content

    url = reverse("webui:sync_status")
    initial = admin_client.get(url, HTTP_ACCEPT="text/html")
    assert b"No sync has run yet" in initial.content
    assert "no-store" in initial["Cache-Control"]
    run = SyncRun.objects.create(status=SyncRun.Status.RUNNING, triggered_by="scheduler")
    running = admin_client.get(url, HTTP_ACCEPT="text/html")
    assert b'data-running="true"' in running.content
    assert b"scheduler" in running.content
    run.status = SyncRun.Status.COMPLETED
    run.save(update_fields=["status"])
    completed = admin_client.get(url, HTTP_ACCEPT="text/html")
    assert b'data-running="false"' in completed.content
    assert b"Completed" in completed.content


@pytest.mark.django_db
def test_connection_test_failure_is_logged_without_api_key(admin_client, caplog, monkeypatch):
    logger = logging.getLogger("webui")
    monkeypatch.setattr(logger, "propagate", True)
    caplog.set_level(logging.WARNING, logger="webui")
    cfg = AppSettings.load()
    cfg.emby_url = "http://emby:8096"
    cfg.emby_api_key = "private-key"
    cfg.save()
    client = MagicMock()
    client.__enter__.return_value = client
    client.ping.side_effect = ClientError("offline")
    with patch("webui.views.EmbyClient", return_value=client):
        response = admin_client.post(reverse("webui:test_emby"), follow=True)
    assert response.status_code == 200
    assert "emby_connection_test_failed" in caplog.text
    assert "private-key" not in caplog.text
