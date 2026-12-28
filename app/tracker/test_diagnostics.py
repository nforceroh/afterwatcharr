import logging
from unittest.mock import patch

import httpx
import pytest
from django.test import Client
from django.urls import reverse

from tracker.clients import ClientError, EmbyClient, RadarrClient
from tracker.diagnostics import safe_value
from tracker.models import ArrInstance, SyncRun
from tracker.services import run_sync_all


@pytest.fixture
def tracker_logs(caplog, monkeypatch):
    logger = logging.getLogger("tracker")
    monkeypatch.setattr(logger, "propagate", True)
    caplog.set_level(logging.DEBUG, logger="tracker")
    return caplog


def test_diagnostics_redact_credentials_and_control_characters():
    value = "https://user:password@example.test/?token=secret&api_key=hidden\nnext"
    assert safe_value(value) == (
        "https://[redacted]@example.test/?token=[redacted]&api_key=[redacted] next"
    )


def test_http_lookup_distinguishes_missing_from_failed_and_never_logs_urls(tracker_logs):
    with EmbyClient("http://emby:8096", "private-key") as client:
        request = httpx.Request("GET", "https://user:password@example.test/?token=hidden")
        response = httpx.Response(404, request=request)
        with patch.object(client._client, "get", return_value=response):
            assert client.get_item("u1", "item-1") is None
        assert "http_lookup_missing" in tracker_logs.text
        assert tracker_logs.records[-1].levelno == logging.DEBUG
        tracker_logs.clear()

        response = httpx.Response(503, request=request)
        with patch.object(client._client, "get", return_value=response):
            assert client.get_item_by_id("item-1") is None
        assert "http_operation_failed" in tracker_logs.text
        assert "status=503" in tracker_logs.text
        assert "private-key" not in tracker_logs.text
        assert "hidden" not in tracker_logs.text
        assert "password" not in tracker_logs.text
        tracker_logs.clear()

        response = httpx.Response(500, request=request)
        with patch.object(client._client, "get", return_value=response):
            assert client.fetch_poster("item-1") is None
        assert "operation=fetch_poster" in tracker_logs.text
        assert tracker_logs.records[-1].levelno == logging.WARNING


def test_arr_http_errors_include_target_and_status_without_base_url(tracker_logs):
    with RadarrClient("https://user:password@example.test", "private-key") as client:
        request = httpx.Request("GET", "https://user:password@example.test/?token=hidden")
        with patch.object(
            client._client, "request", return_value=httpx.Response(401, request=request)
        ):
            with pytest.raises(ClientError) as error:
                client.list_movies()
    assert str(error.value) == "Radarr GET /api/v3/movie failed (HTTP 401)"
    assert "password" not in str(error.value)
    assert "hidden" not in str(error.value)


@pytest.mark.django_db
def test_health_database_failure_is_logged_without_changing_response(tracker_logs):
    with patch("tracker.views.connection.cursor", side_effect=RuntimeError("database down")):
        response = Client().get(reverse("tracker:healthz"))
    assert response.status_code == 503
    assert response.json() == {"status": "error", "database": "unreachable"}
    assert "health_database_failed" in tracker_logs.text
    assert "RuntimeError: database down" in tracker_logs.text


@pytest.mark.django_db
def test_sync_failure_logs_include_run_and_trigger(tracker_logs):
    ArrInstance.objects.create(
        name="Radarr", kind=ArrInstance.Kind.RADARR, url="http://radarr:7878", api_key="k"
    )
    with (
        patch("tracker.services.sync_arr_instance", side_effect=ClientError("offline")),
        patch("tracker.services.reconcile_all_tags", side_effect=RuntimeError("tag failure")),
    ):
        run = run_sync_all(triggered_by="scheduler")
    assert run is not None and run.status == SyncRun.Status.FAILED
    assert (
        f"arr_sync_failed run_id={run.pk} trigger=scheduler arr_instance=Radarr"
        in tracker_logs.text
    )
    assert f"sync_failed run_id={run.pk} trigger=scheduler" in tracker_logs.text


@pytest.mark.django_db
def test_webhook_rejected_auth_never_logs_token(settings, tracker_logs):
    settings.WEBHOOK_SECRET = "server-secret"
    response = Client().post(
        reverse("tracker:emby_webhook"), data="{}", content_type="application/json",
        HTTP_X_AFTERWATCHARR_TOKEN="invalid-secret",
    )
    assert response.status_code == 403
    assert "webhook_auth_rejected" in tracker_logs.text
    assert "invalid-secret" not in tracker_logs.text
