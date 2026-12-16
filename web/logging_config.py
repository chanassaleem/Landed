"""Structured logging for Landed.

Produces JSON lines that Cloud Logging (and any structured-log collector)
can parse: severity, message, timestamp, plus request context when
available.  Falls back to human-readable format when LANDED_LOG_FORMAT=text.

Usage
-----
    from web.logging_config import get_logger

    log = get_logger(__name__)
    log.info("order placed", extra={"order_id": "abc-123", "total": 5400})

Middleware
---------
Call ``add_request_logging(app)`` once after creating the FastAPI app.
Every request gets a log line with method, path, status, and duration.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from typing import Any

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

# ---------------------------------------------------------------------------
# Severity mapping (Cloud Logging uses uppercase strings)
# ---------------------------------------------------------------------------
_CLOUD_SEVERITY = {
    logging.DEBUG: "DEBUG",
    logging.INFO: "INFO",
    logging.WARNING: "WARNING",
    logging.ERROR: "ERROR",
    logging.CRITICAL: "CRITICAL",
}


# ---------------------------------------------------------------------------
# JSON formatter
# ---------------------------------------------------------------------------
class _JSONFormatter(logging.Formatter):
    """Emit one JSON object per log line, compatible with Cloud Logging."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "severity": _CLOUD_SEVERITY.get(record.levelno, "DEFAULT"),
            "message": record.getMessage(),
            "logger": record.name,
            "timestamp": self.formatTime(record, "%Y-%m-%dT%H:%M:%S.000Z"),
        }
        # Merge any extra fields the caller passed.
        for key in ("org_id", "user_id", "method", "path", "status",
                     "duration_ms", "client_ip", "order_id", "item_id",
                     "error", "detail"):
            val = getattr(record, key, None)
            if val is not None:
                payload[key] = val
        # Catch-all: anything in record.__dict__ not already grabbed.
        skip = {*payload, *logging.LogRecord(
            "", 0, "", 0, "", (), None).__dict__}
        for k, v in record.__dict__.items():
            if k not in skip and not k.startswith("_"):
                payload[k] = v
        if record.exc_info and not record.exc_text:
            record.exc_text = self.formatException(record.exc_info)
        if record.exc_text:
            payload["exception"] = record.exc_text
        return json.dumps(payload, default=str)


# ---------------------------------------------------------------------------
# Bootstrap
# ---------------------------------------------------------------------------
_CONFIGURED = False


def _configure_root() -> None:
    global _CONFIGURED
    if _CONFIGURED:
        return
    _CONFIGURED = True

    root = logging.getLogger()
    root.setLevel(os.environ.get("LANDED_LOG_LEVEL", "INFO").upper())

    handler = logging.StreamHandler(sys.stderr)
    fmt = os.environ.get("LANDED_LOG_FORMAT", "json")
    if fmt == "text":
        handler.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)-8s %(name)s  %(message)s"))
    else:
        handler.setFormatter(_JSONFormatter())
    root.handlers = [handler]

    # Quieten noisy third-party loggers.
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    logging.getLogger("uvicorn.error").setLevel(logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def get_logger(name: str) -> logging.Logger:
    """Return a logger, ensuring the root is configured first."""
    _configure_root()
    return logging.getLogger(name)


# ---------------------------------------------------------------------------
# Request-logging middleware
# ---------------------------------------------------------------------------
# Paths that produce a lot of noise with no diagnostic value.
_SKIP_PATHS = frozenset(("/healthz", "/readyz", "/favicon.ico"))


class RequestLoggingMiddleware(BaseHTTPMiddleware):
    """Log every HTTP request with method, path, status, and duration."""

    async def dispatch(self, request: Request, call_next):  # noqa: ANN001
        if request.url.path in _SKIP_PATHS:
            return await call_next(request)

        start = time.monotonic()
        response: Response | None = None
        try:
            response = await call_next(request)
            return response
        finally:
            duration_ms = round((time.monotonic() - start) * 1000, 1)
            status = response.status_code if response else 500
            level = logging.WARNING if status >= 400 else logging.INFO
            _req_log.log(
                level,
                "%s %s %s %.0fms",
                request.method,
                request.url.path,
                status,
                duration_ms,
                extra={
                    "method": request.method,
                    "path": request.url.path,
                    "status": status,
                    "duration_ms": duration_ms,
                    "client_ip": request.client.host if request.client else None,
                },
            )


_req_log = get_logger("landed.request")


def add_request_logging(app) -> None:  # noqa: ANN001
    """Attach the request-logging middleware to a FastAPI/Starlette app."""
    app.add_middleware(RequestLoggingMiddleware)
