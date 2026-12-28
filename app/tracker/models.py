import re
import unicodedata

from django.db import models
from django.utils import timezone


def slugify_tag_part(value: str, max_length: int = 50) -> str:
    """Normalize a string to Radarr/Sonarr's tag rules: lowercase [a-z0-9-]."""
    normalized = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-z0-9]+", "-", normalized.lower()).strip("-")
    return slug[:max_length].strip("-") or "user"


class AppSettings(models.Model):
    """Singleton DB-backed runtime configuration (bootstrap secrets live in env vars)."""

    emby_url = models.CharField(max_length=500, blank=True)
    emby_api_key = models.CharField(max_length=500, blank=True)
    tag_prefix = models.CharField(max_length=40, default="watched-")
    completion_threshold_percent = models.PositiveSmallIntegerField(default=90)
    dedup_window_minutes = models.PositiveSmallIntegerField(default=5)
    playback_reporting_enabled = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "App settings"
        verbose_name_plural = "App settings"

    def __str__(self) -> str:
        return "Afterwatcharr Settings"

    def save(self, *args, **kwargs):
        self.pk = 1
        self.emby_url = self.emby_url.strip().rstrip("/")
        prefix = self.tag_prefix.strip().lower()
        if prefix:
            cleaned = re.sub(r"[^a-z0-9-]+", "-", prefix).lstrip("-")
            self.tag_prefix = cleaned
        else:
            self.tag_prefix = ""
        super().save(*args, **kwargs)

    @classmethod
    def load(cls) -> "AppSettings":
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    @property
    def emby_configured(self) -> bool:
        return bool(self.emby_url and self.emby_api_key)


class ArrInstance(models.Model):
    """A named Radarr or Sonarr deployment managed by afterwatcharr."""

    class Kind(models.TextChoices):
        RADARR = "radarr", "Radarr"
        SONARR = "sonarr", "Sonarr"

    name = models.CharField(max_length=100, unique=True)
    kind = models.CharField(max_length=16, choices=Kind.choices)
    url = models.CharField(max_length=500)
    api_key = models.CharField(max_length=500)
    enabled = models.BooleanField(default=True)
    last_synced_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["kind", "name"]

    def __str__(self) -> str:
        return f"{self.name} ({self.get_kind_display()})"

    def save(self, *args, **kwargs):
        self.url = self.url.strip().rstrip("/")
        super().save(*args, **kwargs)


class EmbyUser(models.Model):
    """An Emby user keyed by Emby user ID so renames never split history."""

    emby_user_id = models.CharField(max_length=128, unique=True)
    username = models.CharField(max_length=200)
    tag_slug_override = models.CharField(max_length=60, blank=True)
    ignored = models.BooleanField(default=False)
    last_seen_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["username"]

    def __str__(self) -> str:
        return self.username

    @property
    def effective_tag_slug(self) -> str:
        raw = self.tag_slug_override.strip() or self.username
        return slugify_tag_part(raw)

    def managed_tag(self, prefix: str | None = None) -> str:
        if prefix is None:
            prefix = AppSettings.load().tag_prefix
        return slugify_tag_part(f"{prefix}{self.effective_tag_slug}", max_length=64)


class MediaItem(models.Model):
    """A movie or TV series tracked across Emby and one or more *arr instances."""

    class Kind(models.TextChoices):
        MOVIE = "movie", "Movie"
        SERIES = "series", "Series"

    kind = models.CharField(max_length=16, choices=Kind.choices, db_index=True)
    title = models.CharField(max_length=500, db_index=True)
    year = models.PositiveIntegerField(null=True, blank=True)
    tmdb_id = models.CharField(max_length=64, blank=True, db_index=True)
    imdb_id = models.CharField(max_length=64, blank=True, db_index=True)
    tvdb_id = models.CharField(max_length=64, blank=True, db_index=True)
    emby_item_id = models.CharField(max_length=128, blank=True, db_index=True)
    overview = models.TextField(blank=True)
    poster_url = models.CharField(max_length=1000, blank=True)
    season_count = models.PositiveIntegerField(default=0)
    episode_count = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["title", "year"]
        indexes = [
            models.Index(fields=["kind", "title"]),
        ]

    def __str__(self) -> str:
        return f"{self.title} ({self.year})" if self.year else self.title


class Episode(models.Model):
    """An episode within a series MediaItem for granular watch tracking."""

    media_item = models.ForeignKey(MediaItem, on_delete=models.CASCADE, related_name="episodes")
    season_number = models.IntegerField()
    episode_number = models.IntegerField()
    title = models.CharField(max_length=500, blank=True)
    emby_item_id = models.CharField(max_length=128, blank=True, db_index=True)
    air_date = models.DateField(null=True, blank=True)

    class Meta:
        ordering = ["season_number", "episode_number"]
        constraints = [
            models.UniqueConstraint(
                fields=["media_item", "season_number", "episode_number"],
                name="unique_episode_per_series",
            )
        ]

    def __str__(self) -> str:
        label = f" - {self.title}" if self.title else ""
        return f"{self.media_item.title} {self.code}{label}"

    @property
    def code(self) -> str:
        return f"S{self.season_number:02d}E{self.episode_number:02d}"


class ArrLibraryLink(models.Model):
    """Links a MediaItem to its record inside a specific Radarr or Sonarr instance."""

    arr_instance = models.ForeignKey(ArrInstance, on_delete=models.CASCADE, related_name="links")
    media_item = models.ForeignKey(MediaItem, on_delete=models.CASCADE, related_name="arr_links")
    external_id = models.IntegerField()
    title = models.CharField(max_length=500, blank=True)
    path = models.CharField(max_length=1000, blank=True)
    size_on_disk = models.BigIntegerField(default=0)
    current_tags = models.JSONField(default=list)
    applied_managed_tags = models.JSONField(default=list)
    poster_url = models.CharField(max_length=1000, blank=True)
    last_synced_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["arr_instance", "external_id"],
                name="unique_external_id_per_arr_instance",
            )
        ]

    def __str__(self) -> str:
        return f"{self.arr_instance.name}: {self.title or self.media_item.title}"


class WatchRecord(models.Model):
    """Append-only record that a tracked user watched a movie or episode (ADR-0001)."""

    class Source(models.TextChoices):
        WEBHOOK = "webhook", "Webhook"
        EMBY_API = "emby_api", "Emby API"
        PLAYBACK_REPORTING = "playback_reporting", "Playback Reporting"

    class ItemKind(models.TextChoices):
        MOVIE = "movie", "Movie"
        EPISODE = "episode", "Episode"
        UNKNOWN = "unknown", "Unknown"

    user = models.ForeignKey(EmbyUser, on_delete=models.CASCADE, related_name="watch_records")
    media_item = models.ForeignKey(
        MediaItem,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="watch_records",
    )
    episode = models.ForeignKey(
        Episode,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="watch_records",
    )
    source = models.CharField(max_length=32, choices=Source.choices, db_index=True)
    watched_at = models.DateTimeField(db_index=True)
    unmatched = models.BooleanField(default=False, db_index=True)
    emby_item_id = models.CharField(max_length=128, blank=True, db_index=True)
    item_title = models.CharField(max_length=500, blank=True)
    item_kind = models.CharField(max_length=16, choices=ItemKind.choices, default=ItemKind.UNKNOWN)
    season_number = models.IntegerField(null=True, blank=True)
    episode_number = models.IntegerField(null=True, blank=True)
    play_duration_seconds = models.PositiveIntegerField(null=True, blank=True)
    completion_percent = models.FloatField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-watched_at", "-id"]
        indexes = [
            models.Index(fields=["user", "media_item", "episode", "watched_at"]),
            models.Index(fields=["user", "emby_item_id", "watched_at"]),
        ]

    def __str__(self) -> str:
        return f"{self.user.username} watched {self.display_title}"

    @property
    def display_title(self) -> str:
        if self.item_kind == self.ItemKind.EPISODE and self.season_number is not None:
            ep = f"S{self.season_number:02d}E{(self.episode_number or 0):02d}"
            base = self.media_item.title if self.media_item else self.item_title
            if base and ep not in base:
                return f"{base} · {ep}"
        return self.item_title or (self.media_item.title if self.media_item else "Unknown")


class ActivityLog(models.Model):
    """Informational log for syncs, tag applications, watches, and mark-unplayed events."""

    class EventType(models.TextChoices):
        WATCH_RECORDED = "watch_recorded", "Watch recorded"
        MEDIA_ADDED = "media_added", "Media added"
        MARK_UNPLAYED = "mark_unplayed", "Marked unplayed (ignored)"
        TAG_APPLIED = "tag_applied", "Tag applied"
        SYNC_STARTED = "sync_started", "Sync started"
        SYNC_COMPLETED = "sync_completed", "Sync completed"
        SYNC_FAILED = "sync_failed", "Sync failed"
        WEBHOOK_IGNORED = "webhook_ignored", "Webhook ignored"

    event_type = models.CharField(max_length=32, choices=EventType.choices, db_index=True)
    message = models.TextField()
    user = models.ForeignKey(
        EmbyUser,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="activity_logs",
    )
    media_item = models.ForeignKey(
        MediaItem,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="activity_logs",
    )
    arr_instance = models.ForeignKey(
        ArrInstance,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="activity_logs",
    )
    metadata = models.JSONField(default=dict)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ["-created_at", "-id"]

    def __str__(self) -> str:
        return f"[{self.event_type}] {self.message[:80]}"


class SyncRun(models.Model):
    """Audit record for each Sync All execution."""

    class Status(models.TextChoices):
        RUNNING = "running", "Running"
        COMPLETED = "completed", "Completed"
        FAILED = "failed", "Failed"

    status = models.CharField(max_length=16, choices=Status.choices, default=Status.RUNNING)
    triggered_by = models.CharField(max_length=64, default="webui")
    started_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    summary = models.JSONField(default=dict)
    error = models.TextField(blank=True)

    class Meta:
        ordering = ["-started_at", "-id"]

    def __str__(self) -> str:
        return f"SyncRun #{self.pk} ({self.status})"


class SyncLock(models.Model):
    """Database-backed lease shared by schedulers and manual syncs across processes."""

    owner = models.CharField(max_length=36, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)

    def __str__(self) -> str:
        return f"Sync lease ({self.owner or 'available'})"
