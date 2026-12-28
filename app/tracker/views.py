from __future__ import annotations

import hmac
import json
import logging

from django.conf import settings
from django.db import connection
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from tracker.diagnostics import log_event
from tracker.services import handle_emby_webhook

logger = logging.getLogger("tracker")


def _extract_webhook_token(request: HttpRequest) -> str:
    header_token = request.headers.get("X-Afterwatcharr-Token", "").strip()
    if header_token:
        return header_token
    auth_header = request.headers.get("Authorization", "").strip()
    if auth_header.lower().startswith("bearer "):
        return auth_header[7:].strip()
    return request.GET.get("token", "").strip()


@require_GET
def healthz(request: HttpRequest) -> HttpResponse:
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
    except Exception as exc:
        log_event(logger, logging.ERROR, "health_database_failed", error=exc)
        return JsonResponse({"status": "error", "database": "unreachable"}, status=503)
    return JsonResponse({"status": "ok"})


@csrf_exempt
@require_POST
def emby_webhook(request: HttpRequest) -> HttpResponse:
    expected = settings.WEBHOOK_SECRET
    if not expected:
        log_event(logger, logging.WARNING, "webhook_secret_unconfigured")
        return JsonResponse(
            {"error": "WEBHOOK_SECRET is not configured on the server."},
            status=503,
        )

    provided = _extract_webhook_token(request)
    if not provided or not hmac.compare_digest(provided, expected):
        log_event(logger, logging.WARNING, "webhook_auth_rejected")
        return JsonResponse({"error": "Invalid webhook token."}, status=403)

    payload: dict | None = None
    content_type = request.content_type or ""
    if "multipart/form-data" in content_type or "application/x-www-form-urlencoded" in content_type:
        raw_data = request.POST.get("data", "")
        if raw_data:
            try:
                payload = json.loads(raw_data)
            except json.JSONDecodeError:
                log_event(logger, logging.DEBUG, "webhook_invalid_json", format="form")
                return JsonResponse({"error": "Invalid JSON in 'data' field."}, status=400)
    else:
        try:
            payload = json.loads(request.body.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            log_event(logger, logging.DEBUG, "webhook_invalid_json", format="body")
            return JsonResponse({"error": "Invalid JSON body."}, status=400)

    if not isinstance(payload, dict):
        log_event(logger, logging.DEBUG, "webhook_invalid_payload")
        return JsonResponse({"error": "Webhook payload must be a JSON object."}, status=400)

    result = handle_emby_webhook(payload)
    if result.get("status") == "ignored":
        log_event(
            logger, logging.DEBUG, "webhook_ignored",
            event=payload.get("Event"), reason=result.get("reason"),
        )
    status_code = 202 if result.get("status") in {"ignored", "deduplicated"} else 200
    return JsonResponse(result, status=status_code)
