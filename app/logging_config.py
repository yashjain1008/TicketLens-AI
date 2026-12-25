"""
Structured JSON Logging & PII Redaction
=======================================
Concepts:
  1. Observability: Cloud log platforms (Datadog, CloudWatch, GCP Logging) index
     JSON fields—making it easy to query latency p95, token spend, and error rates.
  2. Correlation ID (`ContextVar`): In async Python, multiple requests run on the
     same thread concurrently. `ContextVar` isolates each request's `request_id`
     so logs from Request A never mix with Request B.
  3. PII Scrubbing: Never log raw user prompts containing emails, phone numbers,
     or payment card numbers.
"""

from contextvars import ContextVar
from datetime import datetime, timezone
import json
import logging
import re
from typing import Any

# Async-safe per-request storage for correlation IDs
request_id_ctx: ContextVar[str] = ContextVar("request_id", default="-")

# Lightweight regex patterns to scrub common PII before logging
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_PHONE_RE = re.compile(r"(?<!\d)(?:\+?\d[\d\s\-()]{8,16}\d)(?!\d)")
_CARD_RE = re.compile(r"\b(?:\d[ -]*?){13,19}\b")


def redact_pii(text: str) -> str:
    """Masks emails, phone numbers, and card-like numbers before writing logs."""
    cleaned = _EMAIL_RE.sub("[REDACTED_EMAIL]", text)
    cleaned = _CARD_RE.sub("[REDACTED_CARD]", cleaned)
    cleaned = _PHONE_RE.sub("[REDACTED_PHONE]", cleaned)
    return cleaned


class JsonFormatter(logging.Formatter):
    """Formats every Python log record as a single-line JSON object."""

    # Standard LogRecord attributes we do not want to duplicate into `extra`
    _RESERVED = {
        "args", "asctime", "created", "exc_info", "exc_text", "filename",
        "funcName", "levelname", "levelno", "lineno", "module", "msecs",
        "message", "msg", "name", "pathname", "process", "processName",
        "relativeCreated", "stack_info", "thread", "threadName", "taskName",
    }

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "request_id": request_id_ctx.get(),
            "message": redact_pii(record.getMessage()),
        }

        # Attach structured telemetry fields passed via `logger.info(..., extra={...})`
        for key, value in record.__dict__.items():
            if key not in self._RESERVED and not key.startswith("_"):
                payload[key] = value

        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)

        return json.dumps(payload, default=str)


def configure_logging(level: str = "INFO") -> None:
    """Configures root logger once during application startup."""
    root = logging.getLogger()
    root.handlers.clear()
    root.setLevel(level)

    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    root.addHandler(handler)

    # Reduce noise from verbose third-party HTTP libraries
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)