"""
Security, Authentication, Rate Limiting & Pure-ASGI Middlewares
===============================================================
Why Pure ASGI Middlewares instead of FastAPI/Starlette `BaseHTTPMiddleware`?
  `BaseHTTPMiddleware` buffers streaming responses in memory and is notorious for
  breaking Server-Sent Events (SSE) and hurting throughput. Writing lightweight
  ASGI middlewares gives maximum speed and zero streaming interference.
"""

import asyncio
from collections import deque
import hmac
import json
import re
import time
import uuid

from fastapi import Depends, Header, HTTPException, Request, status
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.config import Settings, get_settings
from app.logging_config import request_id_ctx

# Allowlist pattern for caller-supplied X-Request-ID (prevents log-injection attacks)
_SAFE_REQ_ID_RE = re.compile(r"^[A-Za-z0-9\-_]{1,64}$")


def verify_api_key(
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    settings: Settings = Depends(get_settings),
) -> None:
    """
    Dependency protecting AI endpoints.
    Uses `hmac.compare_digest` (constant-time comparison) instead of `==` to prevent
    timing side-channel attacks that can guess secret keys byte-by-byte.
    """
    expected = settings.app_api_key.get_secret_value()
    if not x_api_key or not hmac.compare_digest(x_api_key, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing X-API-Key header.",
        )


class InMemoryRateLimiter:
    """
    Async-safe Sliding-Window Rate Limiter with bounded memory.
    - Tracks timestamps per client IP.
    - Evicts oldest buckets when `max_tracked_ips` is reached so spoofed IPs
      cannot cause Out-Of-Memory (OOM) crashes.

    Scalability note:
      This works great for a single process/local dev. When scaling horizontally
      across multiple Docker replicas/workers, swap this class for Redis
      (`INCR` + `EXPIRE` or a Redis Lua sliding-window script).
    """

    def __init__(
        self,
        max_requests: int,
        window_seconds: int,
        max_tracked_ips: int = 10_000,
    ) -> None:
        self._max_requests = max_requests
        self._window_seconds = window_seconds
        self._max_tracked_ips = max_tracked_ips
        self._buckets: dict[str, deque[float]] = {}
        self._lock = asyncio.Lock()

    async def check(self, client_key: str) -> tuple[bool, int]:
        """Returns (is_allowed, retry_after_seconds)."""
        now = time.monotonic()
        cutoff = now - self._window_seconds

        async with self._lock:
            # Bounded-memory eviction if too many unique IPs accumulate
            if client_key not in self._buckets and len(self._buckets) >= self._max_tracked_ips:
                oldest_key = next(iter(self._buckets))
                del self._buckets[oldest_key]

            bucket = self._buckets.setdefault(client_key, deque())
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()

            if len(bucket) >= self._max_requests:
                retry_after = max(1, int(self._window_seconds - (now - bucket[0])) + 1)
                return False, retry_after

            bucket.append(now)
            return True, 0


async def enforce_rate_limit(request: Request) -> None:
    """FastAPI dependency enforcing per-IP rate limits on LLM endpoints."""
    limiter: InMemoryRateLimiter = request.app.state.rate_limiter
    # NOTE: Only trust `X-Forwarded-For` when behind a verified reverse proxy/ALB.
    client_ip = request.client.host if request.client else "unknown"

    allowed, retry_after = await limiter.check(client_ip)
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Rate limit exceeded. Please slow down and retry later.",
            headers={"Retry-After": str(retry_after)},
        )


class _PayloadTooLargeError(Exception):
    """Internal signal raised when a streamed request exceeds the byte limit."""


class RequestSizeLimitMiddleware:
    """
    Pure-ASGI middleware enforcing a strict max request body size.
    Defends against BOTH:
      1. Requests declaring a huge `Content-Length` header.
      2. Chunked requests omitting `Content-Length` (counts bytes as they arrive).
    """

    def __init__(self, app: ASGIApp, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        # Fast-path reject via Content-Length header
        for header_name, header_val in scope.get("headers", []):
            if header_name.lower() == b"content-length":
                try:
                    if int(header_val.decode("ascii")) > self.max_bytes:
                        await self._send_413(send)
                        return
                except ValueError:
                    await self._send_400(send)
                    return

        bytes_received = 0
        response_started = False

        async def limited_receive() -> Message:
            nonlocal bytes_received
            message = await receive()
            if message["type"] == "http.request":
                bytes_received += len(message.get("body", b""))
                if bytes_received > self.max_bytes:
                    raise _PayloadTooLargeError()
            return message

        async def tracked_send(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracked_send)
        except _PayloadTooLargeError:
            if not response_started:
                await self._send_413(send)

    async def _send_413(self, send: Send) -> None:
        body = json.dumps(
            {
                "error_code": "payload_too_large",
                "message": f"Request body exceeds limit of {self.max_bytes} bytes.",
                "request_id": request_id_ctx.get(),
            }
        ).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": 413,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode("ascii")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})

    async def _send_400(self, send: Send) -> None:
        body = json.dumps(
            {
                "error_code": "invalid_content_length",
                "message": "Invalid Content-Length header.",
                "request_id": request_id_ctx.get(),
            }
        ).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": 400,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode("ascii")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})


class SecurityAndRequestIDMiddleware:
    """
    Pure-ASGI middleware that:
      1. Assigns a safe `X-Request-ID` to every request and stores it in `ContextVar`.
      2. Attaches hardened HTTP security headers to every response.
    """

    _SECURITY_HEADERS: list[tuple[bytes, bytes]] = [
        (b"x-content-type-options", b"nosniff"),
        (b"x-frame-options", b"DENY"),
        (b"referrer-policy", b"no-referrer"),
        (b"cache-control", b"no-store"),
    ]

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        # Accept caller's X-Request-ID only if it passes strict sanitization
        incoming_id = ""
        for k, v in scope.get("headers", []):
            if k.lower() == b"x-request-id":
                candidate = v.decode("latin-1", errors="ignore").strip()
                if _SAFE_REQ_ID_RE.match(candidate):
                    incoming_id = candidate
                break

        req_id = incoming_id or uuid.uuid4().hex
        token = request_id_ctx.set(req_id)

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                existing = {k.lower() for k, _ in headers}
                headers.append((b"x-request-id", req_id.encode("ascii")))
                for h_name, h_val in self._SECURITY_HEADERS:
                    if h_name not in existing:
                        headers.append((h_name, h_val))
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, receive, send_with_headers)
        finally:
            request_id_ctx.reset(token)