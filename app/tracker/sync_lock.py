import logging
import threading
import uuid
from contextlib import contextmanager
from datetime import timedelta

from django.db import close_old_connections
from django.db.models import Q
from django.utils import timezone

from tracker.diagnostics import log_event
from tracker.models import SyncLock, SyncRun

logger = logging.getLogger("tracker")
LEASE_SECONDS = 120
HEARTBEAT_SECONDS = 30


def sync_is_running() -> bool:
    return (
        SyncRun.objects.filter(status=SyncRun.Status.RUNNING).exists()
        and SyncLock.objects.filter(pk=1, expires_at__gt=timezone.now()).exists()
    )


@contextmanager
def sync_lock():
    SyncLock.objects.get_or_create(pk=1)
    token = uuid.uuid4().hex

    def renew() -> bool:
        now = timezone.now()
        return bool(
            SyncLock.objects.filter(pk=1, owner=token).update(
                expires_at=now + timedelta(seconds=LEASE_SECONDS)
            )
        )

    now = timezone.now()
    acquired = SyncLock.objects.filter(pk=1).filter(
        Q(expires_at__isnull=True) | Q(expires_at__lte=now)
    ).update(owner=token, expires_at=now + timedelta(seconds=LEASE_SECONDS))
    if not acquired:
        yield False
        return

    stop = threading.Event()

    def heartbeat() -> None:
        close_old_connections()
        try:
            while not stop.wait(HEARTBEAT_SECONDS):
                try:
                    if not renew():
                        log_event(logger, logging.WARNING, "sync_lease_lost")
                        return
                except Exception as exc:
                    log_event(
                        logger, logging.WARNING, "sync_lease_renew_failed", error=exc,
                        lease_seconds=LEASE_SECONDS,
                    )
                finally:
                    close_old_connections()
        finally:
            close_old_connections()

    thread = threading.Thread(target=heartbeat, name="afterwatcharr-sync-lease", daemon=True)
    thread.start()
    try:
        yield True
    finally:
        stop.set()
        SyncLock.objects.filter(pk=1, owner=token).update(owner="", expires_at=None)
        thread.join()
