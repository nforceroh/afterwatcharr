import logging
import re

_SECRET_VALUE = re.compile(
    r"(?i)(\b(?:api[_-]?key|token|password|secret|authorization|x-emby-token|x-api-key)"
    r"\b[\"']?\s*[:=]\s*)([\"'][^\"']*[\"']|[^\s&,;]+)"
)
_URL_CREDENTIALS = re.compile(r"(?i)(https?://)[^\s/@]+:[^\s/@]+@")
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


def safe_value(value: object) -> str:
    text = _URL_CREDENTIALS.sub(r"\1[redacted]@", str(value))
    text = _SECRET_VALUE.sub(r"\1[redacted]", text)
    return _CONTROL_CHARS.sub(" ", text)[:300]


def http_status(error: BaseException) -> int | None:
    status = getattr(error, "status_code", None)
    if status is None:
        status = getattr(getattr(error, "response", None), "status_code", None)
    return status if isinstance(status, int) else None


def log_event(
    logger: logging.Logger,
    level: int,
    name: str,
    *,
    error: BaseException | None = None,
    **context: object,
) -> None:
    fields = " ".join(
        f"{key}={safe_value(value)}" for key, value in context.items() if value is not None
    )
    if error is not None:
        detail = f"{type(error).__name__}: {safe_value(error)}"
        fields = f"{fields} error={detail}" if fields else f"error={detail}"
    logger.log(level, "%s%s", name, f" {fields}" if fields else "")


def log_http_failure(
    logger: logging.Logger,
    target: str,
    operation: str,
    error: BaseException,
    **context: object,
) -> None:
    status = http_status(error)
    log_event(
        logger,
        logging.DEBUG if status == 404 else logging.WARNING,
        "http_lookup_missing" if status == 404 else "http_operation_failed",
        error=error,
        target=target,
        operation=operation,
        status=status,
        **context,
    )
