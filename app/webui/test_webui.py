from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from django.contrib.auth import get_user_model
from django.test import Client
from django.urls import reverse

from tracker.models import (
    AppSettings,
    ArrInstance,
    EmbyUser,
    Episode,
    MediaItem,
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
