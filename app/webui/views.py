from __future__ import annotations

import csv
import json
import logging
import threading
from collections import defaultdict

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login as auth_login
from django.contrib.auth import logout as auth_logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import AuthenticationForm
from django.core.paginator import Paginator
from django.db import close_old_connections
from django.db.models import Count, Q
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from tracker.clients import ClientError, EmbyClient, build_arr_client
from tracker.diagnostics import log_event
from tracker.models import (
    AppSettings,
    ArrInstance,
    EmbyUser,
    MediaItem,
    SyncRun,
    WatchRecord,
)
from tracker.services import run_sync_all
from tracker.sync_lock import sync_is_running
from webui.activity import get_activity_page, recent_activity
from webui.forms import AppSettingsForm, ArrInstanceForm, EmbyUserUpdateForm

logger = logging.getLogger("webui")


def _csv_safe(value: object) -> str:
    text = "" if value is None else str(value)
    if text and text[0] in {"=", "+", "-", "@"}:
        return f"'{text}"
    return text


def _run_sync_in_background(triggered_by: str) -> None:
    def _worker() -> None:
        close_old_connections()
        try:
            run = run_sync_all(triggered_by=triggered_by)
            if run is None:
                log_event(
                    logger, logging.DEBUG, "manual_sync_already_running", trigger=triggered_by
                )
        except Exception as exc:
            log_event(
                logger, logging.ERROR, "manual_sync_worker_failed",
                error=exc, trigger=triggered_by,
            )
        finally:
            close_old_connections()

    thread = threading.Thread(target=_worker, name="afterwatcharr-sync", daemon=True)
    thread.start()


def login_view(request: HttpRequest) -> HttpResponse:
    if request.user.is_authenticated:
        return redirect("webui:dashboard")
    form = AuthenticationForm(request, data=request.POST or None)
    if request.method == "POST" and form.is_valid():
        auth_login(request, form.get_user())
        return redirect(request.POST.get("next") or "webui:dashboard")
    return render(
        request,
        "webui/login.html",
        {"form": form, "next": request.GET.get("next", "")},
    )


@require_POST
def logout_view(request: HttpRequest) -> HttpResponse:
    auth_logout(request)
    return redirect("webui:login")


@login_required
@require_GET
def dashboard(request: HttpRequest) -> HttpResponse:
    app_settings = AppSettings.load()
    movie_total = MediaItem.objects.filter(kind=MediaItem.Kind.MOVIE).count()
    series_total = MediaItem.objects.filter(kind=MediaItem.Kind.SERIES).count()
    tracked_users_total = EmbyUser.objects.filter(ignored=False).count()
    watch_total = WatchRecord.objects.count()
    unmatched_total = WatchRecord.objects.filter(unmatched=True).count()
    arr_instances_total = ArrInstance.objects.filter(enabled=True).count()

    watched_movies_count = (
        MediaItem.objects.filter(kind=MediaItem.Kind.MOVIE, watch_records__isnull=False)
        .distinct()
        .count()
    )
    watched_series_count = (
        MediaItem.objects.filter(kind=MediaItem.Kind.SERIES, watch_records__isnull=False)
        .distinct()
        .count()
    )

    top_watchers = list(
        EmbyUser.objects.filter(ignored=False)
        .annotate(
            total_watches=Count("watch_records"),
            movie_watches=Count(
                "watch_records",
                filter=Q(watch_records__item_kind=WatchRecord.ItemKind.MOVIE),
            ),
            episode_watches=Count(
                "watch_records",
                filter=Q(watch_records__item_kind=WatchRecord.ItemKind.EPISODE),
            ),
        )
        .order_by("-total_watches", "username")[:8]
    )
    max_watches = max((u.total_watches for u in top_watchers), default=1) or 1
    for watcher in top_watchers:
        watcher.bar_percent = round((watcher.total_watches / max_watches) * 100)

    recent_watches = WatchRecord.objects.select_related("user", "media_item", "episode")[:12]
    latest_sync = SyncRun.objects.first()

    return render(
        request,
        "webui/dashboard.html",
        {
            "nav": "dashboard",
            "app_settings": app_settings,
            "movie_total": movie_total,
            "watched_movies_count": watched_movies_count,
            "series_total": series_total,
            "watched_series_count": watched_series_count,
            "tracked_users_total": tracked_users_total,
            "watch_total": watch_total,
            "unmatched_total": unmatched_total,
            "arr_instances_total": arr_instances_total,
            "top_watchers": top_watchers,
            "recent_watches": recent_watches,
            "recent_activity": recent_activity(),
            "latest_sync": latest_sync,
        },
    )


def _filtered_media_context(request: HttpRequest, kind: str) -> dict:
    app_settings = AppSettings.load()
    q = request.GET.get("q", "").strip()
    user_id = request.GET.get("user", "").strip()
    status = request.GET.get("status", "").strip()
    instance_id = request.GET.get("instance", "").strip()
    view_mode = request.GET.get("view", "posters")
    if view_mode not in {"posters", "table"}:
        view_mode = "posters"

    qs = (
        MediaItem.objects.filter(kind=kind)
        .prefetch_related("arr_links__arr_instance")
        .annotate(watch_count=Count("watch_records", distinct=True))
    )
    if q:
        qs = qs.filter(Q(title__icontains=q) | Q(tmdb_id=q) | Q(tvdb_id=q) | Q(imdb_id__iexact=q))
    if user_id.isdigit():
        qs = qs.filter(watch_records__user_id=int(user_id)).distinct()
    if status == "watched":
        qs = qs.filter(watch_records__isnull=False).distinct()
    elif status == "unwatched":
        qs = qs.filter(watch_records__isnull=True)
    if instance_id.isdigit():
        qs = qs.filter(arr_links__arr_instance_id=int(instance_id)).distinct()

    paginator = Paginator(qs.order_by("title", "year"), 48 if view_mode == "posters" else 50)
    page_obj = paginator.get_page(request.GET.get("page"))

    media_ids = [item.pk for item in page_obj.object_list]
    watchers_map: dict[int, list[EmbyUser]] = defaultdict(list)
    seen_pairs: set[tuple[int, int]] = set()
    for rec in (
        WatchRecord.objects.filter(media_item_id__in=media_ids)
        .select_related("user")
        .order_by("user__username")
    ):
        pair = (rec.media_item_id, rec.user_id)
        if pair not in seen_pairs:
            seen_pairs.add(pair)
            watchers_map[rec.media_item_id].append(rec.user)

    for item in page_obj.object_list:
        item.watchers = watchers_map.get(item.pk, [])
        item.all_tags = sorted(
            {tag for link in item.arr_links.all() for tag in (link.current_tags or [])}
        )

    arr_kind = ArrInstance.Kind.RADARR if kind == MediaItem.Kind.MOVIE else ArrInstance.Kind.SONARR
    return {
        "page_obj": page_obj,
        "users": EmbyUser.objects.order_by("username"),
        "instances": ArrInstance.objects.filter(kind=arr_kind).order_by("name"),
        "app_settings": app_settings,
        "q": q,
        "selected_user": user_id,
        "selected_status": status,
        "selected_instance": instance_id,
        "view_mode": view_mode,
    }


@login_required
@require_GET
def movies_list(request: HttpRequest) -> HttpResponse:
    ctx = _filtered_media_context(request, MediaItem.Kind.MOVIE)
    ctx["nav"] = "movies"
    return render(request, "webui/movies.html", ctx)


@login_required
@require_GET
def movie_detail(request: HttpRequest, media_id: int) -> HttpResponse:
    movie = get_object_or_404(
        MediaItem.objects.prefetch_related("arr_links__arr_instance"),
        pk=media_id,
        kind=MediaItem.Kind.MOVIE,
    )
    watches = WatchRecord.objects.filter(media_item=movie).select_related("user")
    watchers = sorted({w.user for w in watches}, key=lambda u: u.username.lower())
    return render(
        request,
        "webui/movie_detail.html",
        {
            "nav": "movies",
            "movie": movie,
            "watches": watches,
            "watchers": watchers,
            "app_settings": AppSettings.load(),
        },
    )


@login_required
@require_GET
def series_list(request: HttpRequest) -> HttpResponse:
    ctx = _filtered_media_context(request, MediaItem.Kind.SERIES)
    ctx["nav"] = "series"
    return render(request, "webui/series.html", ctx)


@login_required
@require_GET
def series_detail(request: HttpRequest, media_id: int) -> HttpResponse:
    show = get_object_or_404(
        MediaItem.objects.prefetch_related("arr_links__arr_instance"),
        pk=media_id,
        kind=MediaItem.Kind.SERIES,
    )
    episodes = list(show.episodes.order_by("season_number", "episode_number"))
    watch_records = list(
        WatchRecord.objects.filter(media_item=show)
        .select_related("user", "episode")
        .order_by("-watched_at")
    )

    watchers_by_episode: dict[int, list[dict]] = defaultdict(list)
    seen_ep_user: set[tuple[int, int]] = set()
    series_watchers: dict[int, EmbyUser] = {}
    for rec in watch_records:
        series_watchers[rec.user_id] = rec.user
        if rec.episode_id:
            pair = (rec.episode_id, rec.user_id)
            if pair not in seen_ep_user:
                seen_ep_user.add(pair)
                watchers_by_episode[rec.episode_id].append(
                    {"user": rec.user, "watched_at": rec.watched_at, "source": rec.source}
                )

    seasons_map: dict[int, list] = defaultdict(list)
    for ep in episodes:
        ep.watchers = watchers_by_episode.get(ep.pk, [])
        seasons_map[ep.season_number].append(ep)

    seasons = [
        {
            "number": number,
            "episodes": eps,
            "watched_count": sum(1 for e in eps if e.watchers),
        }
        for number, eps in sorted(seasons_map.items())
    ]

    return render(
        request,
        "webui/series_detail.html",
        {
            "nav": "series",
            "show": show,
            "seasons": seasons,
            "watchers": sorted(series_watchers.values(), key=lambda u: u.username.lower()),
            "total_records": len(watch_records),
            "app_settings": AppSettings.load(),
        },
    )


@login_required
@require_GET
def users_list(request: HttpRequest) -> HttpResponse:
    app_settings = AppSettings.load()
    users = list(
        EmbyUser.objects.annotate(
            total_watches=Count("watch_records"),
            movie_watches=Count(
                "watch_records",
                filter=Q(watch_records__item_kind=WatchRecord.ItemKind.MOVIE),
            ),
            episode_watches=Count(
                "watch_records",
                filter=Q(watch_records__item_kind=WatchRecord.ItemKind.EPISODE),
            ),
        ).order_by("ignored", "username")
    )
    for user in users:
        user.tag_preview = user.managed_tag(app_settings.tag_prefix)
    return render(
        request,
        "webui/users.html",
        {"nav": "users", "users": users, "app_settings": app_settings},
    )


@login_required
@require_POST
def user_update(request: HttpRequest, user_id: int) -> HttpResponse:
    emby_user = get_object_or_404(EmbyUser, pk=user_id)
    form = EmbyUserUpdateForm(request.POST, instance=emby_user)
    if form.is_valid():
        form.save()
        messages.success(request, f"Updated settings for {emby_user.username}.")
    else:
        messages.error(request, "Could not update user settings.")
    return redirect("webui:users")


def _search_unmatched_media_filter(queryset, query: str):
    term = query.strip()
    if not term:
        return queryset
    return queryset.filter(
        Q(item_title__icontains=term)
        | Q(user__username__icontains=term)
        | Q(media_item__title__icontains=term)
    )


def _filtered_history_queryset(request: HttpRequest):
    qs = WatchRecord.objects.select_related("user", "media_item", "episode")
    q = request.GET.get("q", "").strip()
    user_id = request.GET.get("user", "").strip()
    source = request.GET.get("source", "").strip()
    unmatched = request.GET.get("unmatched", "").strip()

    if q:
        qs = _search_unmatched_media_filter(qs, q)
    if user_id.isdigit():
        qs = qs.filter(user_id=int(user_id))
    if source in dict(WatchRecord.Source.choices):
        qs = qs.filter(source=source)
    if unmatched == "1":
        qs = qs.filter(unmatched=True)
    elif unmatched == "0":
        qs = qs.filter(unmatched=False)
    return qs


@login_required
@require_GET
def history_view(request: HttpRequest) -> HttpResponse:
    tab = request.GET.get("tab", "watches")
    if tab not in {"watches", "activity"}:
        tab = "watches"

    watch_page = activity_page = None
    if tab == "watches":
        watch_page = Paginator(_filtered_history_queryset(request), 50).get_page(
            request.GET.get("page")
        )
    else:
        activity_page = get_activity_page(request.GET.get("page"))

    return render(
        request,
        "webui/history.html",
        {
            "nav": "history",
            "tab": tab,
            "watch_page": watch_page,
            "activity_page": activity_page,
            "users": EmbyUser.objects.order_by("username") if tab == "watches" else [],
            "sources": WatchRecord.Source.choices,
            "q": request.GET.get("q", "").strip(),
            "selected_user": request.GET.get("user", "").strip(),
            "selected_source": request.GET.get("source", "").strip(),
            "selected_unmatched": request.GET.get("unmatched", "").strip(),
            "query_string": request.GET.urlencode(),
        },
    )


@login_required
@never_cache
@require_GET
def activity_log(request: HttpRequest) -> HttpResponse:
    if request.GET.get("compact") == "1":
        return render(
            request, "webui/partials/recent_activity.html", {"recent_activity": recent_activity()}
        )
    return render(
        request, "webui/partials/activity_log.html",
        {"activity_page": get_activity_page(request.GET.get("page"))},
    )


@login_required
@require_GET
def export_history(request: HttpRequest, fmt: str) -> HttpResponse:
    records = _filtered_history_queryset(request)[:10_000]
    if fmt == "json":
        payload = [
            {
                "id": rec.pk,
                "user": rec.user.username,
                "emby_user_id": rec.user.emby_user_id,
                "item_title": rec.display_title,
                "item_kind": rec.item_kind,
                "season_number": rec.season_number,
                "episode_number": rec.episode_number,
                "source": rec.source,
                "unmatched": rec.unmatched,
                "watched_at": rec.watched_at.isoformat(),
                "play_duration_seconds": rec.play_duration_seconds,
                "completion_percent": rec.completion_percent,
                "tmdb_id": rec.media_item.tmdb_id if rec.media_item else "",
                "tvdb_id": rec.media_item.tvdb_id if rec.media_item else "",
                "imdb_id": rec.media_item.imdb_id if rec.media_item else "",
            }
            for rec in records
        ]
        response = HttpResponse(
            json.dumps(payload, indent=2),
            content_type="application/json",
        )
        response["Content-Disposition"] = 'attachment; filename="afterwatcharr-history.json"'
        return response

    if fmt == "csv":
        response = HttpResponse(content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = 'attachment; filename="afterwatcharr-history.csv"'
        writer = csv.writer(response)
        writer.writerow(
            [
                "watched_at",
                "user",
                "item_title",
                "item_kind",
                "season_number",
                "episode_number",
                "source",
                "unmatched",
                "play_duration_seconds",
                "completion_percent",
                "tmdb_id",
                "tvdb_id",
                "imdb_id",
            ]
        )
        for rec in records:
            writer.writerow(
                [
                    rec.watched_at.isoformat(),
                    _csv_safe(rec.user.username),
                    _csv_safe(rec.display_title),
                    rec.item_kind,
                    rec.season_number if rec.season_number is not None else "",
                    rec.episode_number if rec.episode_number is not None else "",
                    rec.source,
                    rec.unmatched,
                    rec.play_duration_seconds if rec.play_duration_seconds is not None else "",
                    rec.completion_percent if rec.completion_percent is not None else "",
                    rec.media_item.tmdb_id if rec.media_item else "",
                    rec.media_item.tvdb_id if rec.media_item else "",
                    rec.media_item.imdb_id if rec.media_item else "",
                ]
            )
        return response

    return HttpResponse("Unsupported export format.", status=400)


@login_required
@require_GET
def media_poster(request: HttpRequest, media_id: int) -> HttpResponse:
    """Proxy Emby primary poster without exposing the Emby API key to the browser."""
    media = get_object_or_404(MediaItem, pk=media_id)
    app_settings = AppSettings.load()
    if not app_settings.emby_configured or not media.emby_item_id:
        return HttpResponse(status=404)
    with EmbyClient(
        app_settings.emby_url,
        app_settings.emby_api_key,
        timeout=settings.HTTP_TIMEOUT_SECONDS,
    ) as client:
        result = client.fetch_poster(media.emby_item_id)
    if result is None:
        return HttpResponse(status=404)
    content, content_type = result
    response = HttpResponse(content, content_type=content_type)
    response["Cache-Control"] = "private, max-age=86400"
    return response


@login_required
def settings_view(request: HttpRequest) -> HttpResponse:
    app_settings = AppSettings.load()
    if request.method == "POST":
        form = AppSettingsForm(request.POST, instance=app_settings)
        if form.is_valid():
            form.save()
            messages.success(request, "Saved settings.")
            return redirect("webui:settings")
    else:
        form = AppSettingsForm(instance=app_settings)

    instances = ArrInstance.objects.annotate(link_count=Count("links")).order_by("kind", "name")
    sync_runs = SyncRun.objects.all()[:10]
    webhook_url = request.build_absolute_uri("/webhooks/emby/")

    return render(
        request,
        "webui/settings.html",
        {
            "nav": "settings",
            "form": form,
            "app_settings": app_settings,
            "instances": instances,
            "new_arr_form": ArrInstanceForm(),
            "sync_runs": sync_runs,
            "latest_sync": sync_runs[0] if sync_runs else None,
            "webhook_url": webhook_url,
            "webhook_secret_configured": bool(settings.WEBHOOK_SECRET),
            "auto_sync_enabled": settings.AUTO_SYNC_ENABLED,
            "auto_sync_interval_minutes": settings.AUTO_SYNC_INTERVAL_SECONDS // 60,
        },
    )


@login_required
@require_POST
def trigger_sync(request: HttpRequest) -> HttpResponse:
    if sync_is_running():
        log_event(logger, logging.DEBUG, "manual_sync_already_running")
        messages.info(request, "A Sync All run is already in progress.")
    else:
        trigger = f"webui:{request.user.username}"
        _run_sync_in_background(triggered_by=trigger)
        log_event(logger, logging.INFO, "manual_sync_requested", trigger=trigger)
        messages.success(request, "Sync All started in the background.")
    next_url = request.POST.get("next") or "webui:settings"
    if next_url.startswith("/"):
        return redirect(next_url)
    return redirect(next_url)


@login_required
@never_cache
@require_GET
def sync_status(request: HttpRequest) -> HttpResponse:
    latest = SyncRun.objects.first()
    if request.headers.get("Accept") == "application/json":
        return JsonResponse(
            {
                "running": sync_is_running(),
                "latest": {
                    "id": latest.pk,
                    "status": latest.status,
                    "summary": latest.summary,
                    "error": latest.error,
                    "started_at": latest.started_at.isoformat(),
                    "finished_at": latest.finished_at.isoformat() if latest.finished_at else None,
                }
                if latest
                else None,
            }
        )
    return render(request, "webui/partials/sync_status.html", {"latest_sync": latest})


@login_required
@require_POST
def test_emby(request: HttpRequest) -> HttpResponse:
    app_settings = AppSettings.load()
    if not app_settings.emby_configured:
        messages.error(request, "Configure Emby URL and API key first.")
        return redirect("webui:settings")
    try:
        with EmbyClient(
            app_settings.emby_url,
            app_settings.emby_api_key,
            timeout=settings.HTTP_TIMEOUT_SECONDS,
        ) as client:
            info = client.ping()
        messages.success(
            request,
            f"Connected to Emby: {info.get('ServerName', 'Emby')} v{info.get('Version', '?')}.",
        )
    except ClientError as exc:
        log_event(logger, logging.WARNING, "emby_connection_test_failed", error=exc)
        messages.error(request, f"Emby connection failed: {exc}")
    return redirect("webui:settings")


@login_required
@require_POST
def arr_instance_save(request: HttpRequest, instance_id: int | None = None) -> HttpResponse:
    instance = get_object_or_404(ArrInstance, pk=instance_id) if instance_id else None
    form = ArrInstanceForm(request.POST, instance=instance)
    if form.is_valid():
        saved = form.save()
        action = "Updated" if instance else "Added"
        messages.success(request, f"{action} {saved.name}.")
    else:
        error_text = "; ".join(
            f"{field}: {', '.join(errs)}" for field, errs in form.errors.items()
        )
        messages.error(request, f"Could not save *arr instance: {error_text}")
    return redirect("webui:settings")


@login_required
@require_POST
def arr_instance_delete(request: HttpRequest, instance_id: int) -> HttpResponse:
    instance = get_object_or_404(ArrInstance, pk=instance_id)
    name = instance.name
    instance.delete()
    messages.success(request, f"Removed {name}.")
    return redirect("webui:settings")


@login_required
@require_POST
def arr_instance_test(request: HttpRequest, instance_id: int) -> HttpResponse:
    instance = get_object_or_404(ArrInstance, pk=instance_id)
    try:
        with build_arr_client(
            instance.kind,
            instance.url,
            instance.api_key,
            timeout=settings.HTTP_TIMEOUT_SECONDS,
        ) as client:
            info = client.ping()
        messages.success(
            request,
            f"Connected to {instance.name} v{info.get('version', '?')}.",
        )
    except ClientError as exc:
        log_event(
            logger, logging.WARNING, "arr_connection_test_failed", error=exc,
            arr_instance=instance.name,
        )
        messages.error(request, f"{instance.name} connection failed: {exc}")
    return redirect("webui:settings")
