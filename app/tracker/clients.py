from __future__ import annotations

import logging
from typing import Any

import httpx

from tracker.diagnostics import http_status, log_http_failure

logger = logging.getLogger("tracker")


class ClientError(RuntimeError):
    """Raised when an Emby or *arr HTTP request fails."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


def _http_error(target: str, operation: str, error: httpx.HTTPError) -> ClientError:
    status = http_status(error)
    detail = f"HTTP {status}" if status is not None else type(error).__name__
    return ClientError(f"{target} {operation} failed ({detail})", status_code=status)


def extract_remote_poster(images: list[dict[str, Any]] | None) -> str:
    if not images:
        return ""
    for image in images:
        if str(image.get("coverType", "")).lower() == "poster":
            return image.get("remoteUrl") or image.get("url") or ""
    return ""


class EmbyClient:
    """Thin client for Emby's core REST API and optional Playback Reporting plugin."""

    ITEM_FIELDS = (
        "ProviderIds,UserData,RunTimeTicks,SeriesId,SeriesName,"
        "ParentIndexNumber,IndexNumber,PremiereDate,Overview,ProductionYear"
    )

    def __init__(self, base_url: str, api_key: str, timeout: float = 30.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self._client = httpx.Client(
            base_url=self.base_url,
            headers={"X-Emby-Token": self.api_key, "Accept": "application/json"},
            timeout=timeout,
        )
        self._series_cache: dict[str, dict[str, Any]] = {}

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> EmbyClient:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        try:
            response = self._client.get(path, params=params)
            response.raise_for_status()
            return response.json()
        except httpx.HTTPError as exc:
            raise _http_error("Emby", f"GET {path}", exc) from exc

    def _post(self, path: str, json_body: dict[str, Any]) -> Any:
        try:
            response = self._client.post(path, json=json_body)
            response.raise_for_status()
            return response.json()
        except httpx.HTTPError as exc:
            raise _http_error("Emby", f"POST {path}", exc) from exc

    def ping(self) -> dict[str, Any]:
        return self._get("/System/Info")

    def list_users(self) -> list[dict[str, Any]]:
        data = self._get("/Users")
        return data if isinstance(data, list) else []

    def get_played_items(self, user_id: str) -> list[dict[str, Any]]:
        params = {
            "IsPlayed": "true",
            "Recursive": "true",
            "IncludeItemTypes": "Movie,Episode",
            "Fields": self.ITEM_FIELDS,
        }
        data = self._get(f"/Users/{user_id}/Items", params=params)
        return data.get("Items", []) if isinstance(data, dict) else []

    def get_item(self, user_id: str, item_id: str) -> dict[str, Any] | None:
        params = {"Fields": self.ITEM_FIELDS}
        try:
            response = self._client.get(f"/Users/{user_id}/Items/{item_id}", params=params)
            if response.status_code == 404:
                log_http_failure(
                    logger, "Emby", "get_item", ClientError("Item not found", 404),
                    item_id=item_id, user_id=user_id,
                )
                return None
            response.raise_for_status()
            data = response.json()
            return data if isinstance(data, dict) else None
        except httpx.HTTPError as exc:
            log_http_failure(
                logger, "Emby", "get_item", _http_error("Emby", "get_item", exc),
                item_id=item_id, user_id=user_id,
            )
            return None

    def get_item_by_id(self, item_id: str) -> dict[str, Any] | None:
        try:
            data = self._get("/Items", params={"Ids": item_id, "Fields": self.ITEM_FIELDS})
            items = data.get("Items", []) if isinstance(data, dict) else []
            if items and isinstance(items[0], dict):
                return items[0]
            log_http_failure(
                logger, "Emby", "get_item_by_id", ClientError("Item not found", 404),
                item_id=item_id,
            )
        except ClientError as exc:
            log_http_failure(logger, "Emby", "get_item_by_id", exc, item_id=item_id)
        return None

    def get_series(self, series_id: str) -> dict[str, Any] | None:
        if not series_id:
            return None
        if series_id in self._series_cache:
            return self._series_cache[series_id]
        try:
            # Emby serves item lookups by ID via GET /Items?Ids=<id> (GET /Items/<id> returns 404).
            data = self._get(
                "/Items",
                params={
                    "Ids": series_id,
                    "Fields": "ProviderIds,Overview,PremiereDate,ProductionYear",
                },
            )
            items = data.get("Items", []) if isinstance(data, dict) else []
            if items and isinstance(items[0], dict):
                self._series_cache[series_id] = items[0]
                return items[0]
            log_http_failure(
                logger, "Emby", "get_series", ClientError("Series not found", 404),
                series_id=series_id,
            )
        except ClientError as exc:
            log_http_failure(logger, "Emby", "get_series", exc, series_id=series_id)
        return None

    def get_playback_reporting_history(self) -> list[dict[str, Any]]:
        """Query the Emby Playback Reporting plugin SQLite DB via its REST API."""
        query = (
            "SELECT DateCreated, UserId, ItemId, ItemType, ItemName, PlayDuration "
            "FROM PlaybackActivity "
            "WHERE ItemType IN ('Movie', 'Episode') "
            "ORDER BY DateCreated ASC"
        )
        payload = self._post(
            "/user_usage_stats/submit_custom_query",
            {"CustomQueryString": query},
        )
        if not isinstance(payload, dict):
            return []
        # Playback Reporting plugin historically spells this key "colums".
        columns = payload.get("colums") or payload.get("columns") or []
        results = payload.get("results") or []
        rows: list[dict[str, Any]] = []
        for raw_row in results:
            if isinstance(raw_row, (list, tuple)) and len(raw_row) == len(columns):
                rows.append(dict(zip(columns, raw_row, strict=True)))
        return rows

    def fetch_poster(self, item_id: str) -> tuple[bytes, str] | None:
        try:
            response = self._client.get(
                f"/Items/{item_id}/Images/Primary",
                params={"maxWidth": 400, "quality": 85},
            )
            if response.status_code == 404:
                log_http_failure(
                    logger, "Emby", "fetch_poster", ClientError("Poster not found", 404),
                    item_id=item_id,
                )
                return None
            response.raise_for_status()
            return response.content, response.headers.get("content-type", "image/jpeg")
        except httpx.HTTPError as exc:
            log_http_failure(
                logger, "Emby", "fetch_poster", _http_error("Emby", "fetch_poster", exc),
                item_id=item_id,
            )
            return None


class ArrClient:
    """Shared v3 REST client for Radarr and Sonarr."""

    target = "arr"

    def __init__(self, base_url: str, api_key: str, timeout: float = 30.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self._client = httpx.Client(
            base_url=self.base_url,
            headers={"X-Api-Key": self.api_key, "Accept": "application/json"},
            timeout=timeout,
        )
        self._tag_cache: dict[str, int] | None = None

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> ArrClient:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _request(
        self,
        method: str,
        path: str,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> Any:
        try:
            response = self._client.request(method, path, json=json_body, params=params)
            response.raise_for_status()
            return response.json() if response.content else None
        except httpx.HTTPError as exc:
            raise _http_error(self.target, f"{method} {path}", exc) from exc

    def ping(self) -> dict[str, Any]:
        return self._request("GET", "/api/v3/system/status")

    def list_tags(self) -> dict[int, str]:
        data = self._request("GET", "/api/v3/tag") or []
        return {int(tag["id"]): str(tag["label"]).lower() for tag in data}

    def ensure_tag(self, label: str) -> int:
        normalized = label.strip().lower()
        if self._tag_cache is None:
            self._tag_cache = {name: tid for tid, name in self.list_tags().items()}
        if normalized in self._tag_cache:
            return self._tag_cache[normalized]
        created = self._request("POST", "/api/v3/tag", {"label": normalized})
        tag_id = int(created["id"])
        self._tag_cache[normalized] = tag_id
        return tag_id


class RadarrClient(ArrClient):
    target = "Radarr"

    def list_movies(self) -> list[dict[str, Any]]:
        data = self._request("GET", "/api/v3/movie")
        return data if isinstance(data, list) else []

    def find_movies_by_tmdb(self, tmdb_id: str) -> list[dict[str, Any]]:
        data = self._request("GET", "/api/v3/movie", params={"tmdbId": tmdb_id})
        return data if isinstance(data, list) else []

    def add_tag(self, movie_id: int, tag_id: int) -> None:
        """Atomically append a tag without modifying unrelated movie fields or tags."""
        self._request(
            "PUT",
            "/api/v3/movie/editor",
            {"movieIds": [movie_id], "tags": [tag_id], "applyTags": "add"},
        )


class SonarrClient(ArrClient):
    target = "Sonarr"

    def list_series(self) -> list[dict[str, Any]]:
        data = self._request("GET", "/api/v3/series")
        return data if isinstance(data, list) else []

    def find_series_by_tvdb(self, tvdb_id: str) -> list[dict[str, Any]]:
        data = self._request("GET", "/api/v3/series", params={"tvdbId": tvdb_id})
        return data if isinstance(data, list) else []

    def add_tag(self, series_id: int, tag_id: int) -> None:
        """Atomically append a tag without modifying unrelated series fields or tags."""
        self._request(
            "PUT",
            "/api/v3/series/editor",
            {"seriesIds": [series_id], "tags": [tag_id], "applyTags": "add"},
        )


def build_arr_client(kind: str, base_url: str, api_key: str, timeout: float = 30.0) -> ArrClient:
    if kind == "radarr":
        return RadarrClient(base_url, api_key, timeout=timeout)
    if kind == "sonarr":
        return SonarrClient(base_url, api_key, timeout=timeout)
    raise ValueError(f"Unsupported *arr instance kind: {kind}")
