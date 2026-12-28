from django.core.paginator import Page, Paginator
from django.db.models import QuerySet

from tracker.models import ActivityLog


def _activity_entries() -> QuerySet[ActivityLog]:
    return ActivityLog.objects.order_by("-created_at", "-id")


def recent_activity() -> QuerySet[ActivityLog]:
    return _activity_entries()[:10]


def get_activity_page(page: str | None) -> Page[ActivityLog]:
    return Paginator(_activity_entries(), 50).get_page(page)
