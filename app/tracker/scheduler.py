import logging
import threading
from datetime import timedelta

from django.conf import settings
from django.db import close_old_connections
from django.utils import timezone

from tracker.diagnostics import log_event

logger = logging.getLogger("tracker")
_start_lock = threading.Lock()
_started = False


def run_scheduled_sync(now=None):
    from tracker.models import SyncLock, SyncRun
    from tracker.services import run_sync_all

    now = now or timezone.now()
    latest = SyncRun.objects.first()
    if latest and latest.status == SyncRun.Status.RUNNING:
        if SyncLock.objects.filter(pk=1, expires_at__gt=now).exists():
            return None
    elif latest and latest.started_at > now - timedelta(
        seconds=settings.AUTO_SYNC_INTERVAL_SECONDS
    ):
        return None
    return run_sync_all(triggered_by="scheduler")


def _loop() -> None:
    stop = threading.Event()
    # Give Gunicorn workers time to load Django and database migrations time to finish.
    if stop.wait(60):
        return
    while True:
        close_old_connections()
        try:
            run_scheduled_sync()
        except Exception as exc:
            log_event(
                logger, logging.ERROR, "scheduler_sync_check_failed", error=exc,
                interval_seconds=settings.AUTO_SYNC_INTERVAL_SECONDS,
            )
        finally:
            close_old_connections()
        if stop.wait(60):
            return


def start_scheduler() -> None:
    global _started
    if not settings.AUTO_SYNC_ENABLED:
        log_event(logger, logging.DEBUG, "scheduler_disabled")
        return
    with _start_lock:
        if _started:
            return
        _started = True
    thread = threading.Thread(target=_loop, name="afterwatcharr-scheduler", daemon=True)
    thread.start()
    log_event(
        logger, logging.INFO, "scheduler_started",
        interval_seconds=settings.AUTO_SYNC_INTERVAL_SECONDS,
    )
