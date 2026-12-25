"""
Gemini LLM Service Layer (The Core of AI Engineering)
=====================================================
Library: `google-genai` (official Google GenAI Python SDK) + `tenacity`

Key AI Engineering Concepts Demonstrated Here:
  1. Single Shared Async Client: Created once at startup so underlying TCP/TLS
     connection pools are reused across requests (huge latency savings).
  2. Concurrency Cap (`asyncio.Semaphore`): Caps in-flight LLM requests so traffic
     spikes queue gracefully instead of triggering cascading 429 failures.
  3. Selective Retries with Exponential Backoff + Jitter (`tenacity`):
     Retries ONLY transient errors (429, 500, 502, 503, 504, network timeouts).
     Never retries deterministic errors like 400 Bad Request or 401 Invalid Key.
  4. Timeout Defense-in-Depth: Configures BOTH SDK `HttpOptions(timeout=ms)`
     (milliseconds!) AND outer `asyncio.wait_for`.
  5. Defensive Response Parsing: Inspects safety blocks, truncation (`MAX_TOKENS`),
     and validates JSON against Pydantic before returning.
  6. True SSE Streaming: Measures Time-To-First-Token (TTFT), handles client
     disconnects cleanly, and emits final-chunk token usage telemetry.
"""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
import json
import logging
import time
from typing import Any

from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from pydantic import ValidationError
from tenacity import (
    AsyncRetrying,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential_jitter,
)

from app.config import Settings
from app.exceptions import (
    ContentSafetyBlockedError,
    MalformedModelOutputError,
    UpstreamRateLimitError,
    UpstreamTimeoutError,
    UpstreamUnavailableError,
)
from app.prompts import (
    PROMPT_VERSION,
    STREAM_REPLY_SYSTEM_INSTRUCTION,
    TRIAGE_SYSTEM_INSTRUCTION,
    wrap_untrusted_input,
)
from app.schemas import TelemetryMetrics, TriageAnalysis, TriageRequest

logger = logging.getLogger(__name__)

# HTTP status codes that are safe/meaningful to retry
_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})

# Finish reasons indicating Gemini blocked generation for safety/policy reasons
_SAFETY_FINISH_REASONS = frozenset(
    {"SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII"}
)


def _is_retryable_exception(exc: BaseException) -> bool:
    """Determines whether a failed Gemini call should be automatically retried."""
    if isinstance(exc, genai_errors.APIError):
        return exc.code in _RETRYABLE_STATUS_CODES
    return isinstance(exc, (TimeoutError, asyncio.TimeoutError, ConnectionError))


def _extract_usage(usage_metadata: Any) -> tuple[int, int, int, int]:
    """
    Safely extracts token counts from Gemini's `usage_metadata`.
    Returns: (input_tokens, output_tokens, thinking_tokens, total_tokens)
    """
    if usage_metadata is None:
        return 0, 0, 0, 0

    input_tokens = int(getattr(usage_metadata, "prompt_token_count", 0) or 0)
    output_tokens = int(getattr(usage_metadata, "candidates_token_count", 0) or 0)
    thinking_tokens = int(getattr(usage_metadata, "thoughts_token_count", 0) or 0)
    total_tokens = int(
        getattr(usage_metadata, "total_token_count", 0)
        or (input_tokens + output_tokens + thinking_tokens)
    )
    return input_tokens, output_tokens, thinking_tokens, total_tokens


def _normalize_enum_name(value: Any) -> str:
    """Normalizes SDK enum values (e.g., FinishReason.SAFETY -> 'SAFETY')."""
    if value is None:
        return ""
    return str(getattr(value, "value", value)).split(".")[-1].upper()


def _safe_chunk_text(chunk: Any) -> str:
    """
    Safely reads text from a streaming chunk.
    Some chunks (like final usage-only or thought-only chunks) contain no text
    and accessing `chunk.text` can return None or raise ValueError.
    """
    try:
        return chunk.text or ""
    except ValueError:
        return ""


class GeminiTriageService:
    """Production wrapper around the official Google GenAI async client."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._semaphore = asyncio.Semaphore(settings.max_concurrent_llm_calls)

        # CRITICAL SDK DETAIL: `HttpOptions.timeout` in google-genai is in MILLISECONDS.
        timeout_ms = settings.gemini_timeout_seconds * 1000
        self._client = genai.Client(
            api_key=settings.gemini_api_key.get_secret_value(),
            http_options=types.HttpOptions(timeout=timeout_ms),
        )

    async def close(self) -> None:
        """Gracefully closes underlying HTTP connection pools during app shutdown."""
        try:
            await self._client.aio.aclose()
        finally:
            self._client.close()

    def _map_upstream_error(self, exc: Exception) -> Exception:
        """Translates low-level SDK/network exceptions into clean domain errors."""
        if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
            return UpstreamTimeoutError("Gemini request timed out. Please retry.")

        if isinstance(exc, genai_errors.APIError):
            if exc.code == 429:
                return UpstreamRateLimitError("Upstream Gemini quota exceeded. Retry shortly.")
            if exc.code in {500, 502, 503, 504}:
                return UpstreamUnavailableError("Gemini service is temporarily unavailable.")
            logger.error("Non-retryable Gemini API error", extra={"status_code": exc.code})
            return UpstreamUnavailableError("Upstream AI provider rejected the request.")

        return UpstreamUnavailableError("Unexpected error communicating with Gemini.")

    async def analyze_ticket(
        self, payload: TriageRequest
    ) -> tuple[TriageAnalysis, TelemetryMetrics]:
        """
        Performs structured ticket triage using Gemini constrained JSON decoding.
        Returns strictly validated `(TriageAnalysis, TelemetryMetrics)`.
        """
        started_at = time.perf_counter()
        prompt_contents = wrap_untrusted_input(
            payload.ticket_text, payload.customer_tier.value
        )

        # Low temperature (0.1) = more consistent, deterministic classification & extraction
        config = types.GenerateContentConfig(
            system_instruction=TRIAGE_SYSTEM_INSTRUCTION,
            temperature=0.1,
            max_output_tokens=1024,
            response_mime_type="application/json",
            response_schema=TriageAnalysis,
        )

        async with self._semaphore:
            try:
                response = await self._call_generate_with_retry(prompt_contents, config)
            except Exception as exc:
                mapped = self._map_upstream_error(exc)
                logger.warning(
                    "Gemini structured triage failed",
                    extra={"error_type": type(exc).__name__, "model": self._settings.gemini_model},
                )
                raise mapped from exc

        latency_ms = round((time.perf_counter() - started_at) * 1000, 2)
        analysis = self._validate_structured_response(response)
        in_tok, out_tok, think_tok, tot_tok = _extract_usage(
            getattr(response, "usage_metadata", None)
        )

        telemetry = TelemetryMetrics(
            input_tokens=in_tok,
            output_tokens=out_tok,
            thinking_tokens=think_tok,
            total_tokens=tot_tok,
            latency_ms=latency_ms,
        )

        logger.info(
            "Completed ticket triage",
            extra={
                "model": self._settings.gemini_model,
                "prompt_version": PROMPT_VERSION,
                "category": analysis.category.value,
                "priority": analysis.priority.value,
                "escalation": analysis.requires_human_escalation,
                "input_tokens": in_tok,
                "output_tokens": out_tok,
                "thinking_tokens": think_tok,
                "latency_ms": latency_ms,
            },
        )
        return analysis, telemetry

    async def _call_generate_with_retry(
        self, contents: str, config: types.GenerateContentConfig
    ) -> Any:
        """Executes async `generate_content` with exponential backoff + jitter."""
        async for attempt in AsyncRetrying(
            stop=stop_after_attempt(3),
            wait=wait_exponential_jitter(initial=1.0, max=8.0),
            retry=retry_if_exception(_is_retryable_exception),
            reraise=True,
        ):
            with attempt:
                if attempt.retry_state.attempt_number > 1:
                    logger.warning(
                        "Retrying Gemini API call",
                        extra={"attempt": attempt.retry_state.attempt_number},
                    )
                return await asyncio.wait_for(
                    self._client.aio.models.generate_content(
                        model=self._settings.gemini_model,
                        contents=contents,
                        config=config,
                    ),
                    timeout=self._settings.gemini_timeout_seconds,
                )
        raise UpstreamUnavailableError("Retry loop exited unexpectedly.")

    def _validate_structured_response(self, response: Any) -> TriageAnalysis:
        """Handles all model edge cases: safety blocks, truncation, and schema drift."""
        # 1. Check if prompt itself was blocked
        prompt_feedback = getattr(response, "prompt_feedback", None)
        if prompt_feedback and getattr(prompt_feedback, "block_reason", None):
            raise ContentSafetyBlockedError(
                "Input was blocked by the AI safety policy."
            )

        candidates = getattr(response, "candidates", None) or []
        if not candidates:
            raise MalformedModelOutputError("Model returned no candidates.")

        # 2. Check why generation stopped
        finish_reason = _normalize_enum_name(getattr(candidates[0], "finish_reason", None))
        if finish_reason in _SAFETY_FINISH_REASONS:
            raise ContentSafetyBlockedError(
                "Response was blocked by the AI safety policy."
            )

        # 3. Prefer SDK-parsed Pydantic object; fall back to manual JSON validation
        parsed = getattr(response, "parsed", None)
        if isinstance(parsed, TriageAnalysis):
            return parsed

        raw_text = _safe_chunk_text(response)
        if not raw_text:
            raise MalformedModelOutputError("Model returned an empty response.")

        try:
            return TriageAnalysis.model_validate_json(raw_text)
        except ValidationError as exc:
            if finish_reason == "MAX_TOKENS":
                raise MalformedModelOutputError(
                    "Model output was truncated before completing valid JSON."
                ) from exc
            raise MalformedModelOutputError(
                "Model output did not conform to the required schema."
            ) from exc

    async def stream_suggested_reply(
        self,
        payload: TriageRequest,
        is_disconnected: Callable[[], Awaitable[bool]],
    ) -> AsyncIterator[str]:
        """
        Streams a reply token-by-token formatted as Server-Sent Events (SSE).

        SSE Event Contract:
          - event: token -> {"text": "..."}
          - event: done  -> {"model": "...", "ttft_ms": 210.5, "latency_ms": 840.2, ...}
          - event: error -> {"error_code": "...", "message": "..."}
        """
        started_at = time.perf_counter()
        ttft_ms: float | None = None
        last_usage: Any = None
        prompt_contents = wrap_untrusted_input(
            payload.ticket_text, payload.customer_tier.value
        )

        # Slightly higher temperature (0.3) makes prose replies sound natural yet grounded
        config = types.GenerateContentConfig(
            system_instruction=STREAM_REPLY_SYSTEM_INSTRUCTION,
            temperature=0.3,
            max_output_tokens=512,
        )

        async with self._semaphore:
            # Retry ONLY when opening the stream (before any tokens reach the user)
            try:
                stream = await self._open_stream_with_retry(prompt_contents, config)
            except Exception as exc:
                mapped = self._map_upstream_error(exc)
                error_payload = json.dumps(
                    {"error_code": mapped.error_code, "message": mapped.message}
                )
                yield f"event: error\ndata: {error_payload}\n\n"
                return

            try:
                async for chunk in stream:
                    # Stop immediately if the caller closed the browser/HTTP connection
                    if await is_disconnected():
                        logger.info("Client disconnected during SSE stream")
                        return

                    if getattr(chunk, "usage_metadata", None) is not None:
                        last_usage = chunk.usage_metadata

                    chunk_text = _safe_chunk_text(chunk)
                    if chunk_text:
                        if ttft_ms is None:
                            ttft_ms = round((time.perf_counter() - started_at) * 1000, 2)
                        # Always JSON-encode chunk text so `\n` inside prose never breaks SSE
                        yield f"event: token\ndata: {json.dumps({'text': chunk_text})}\n\n"

                total_ms = round((time.perf_counter() - started_at) * 1000, 2)
                in_tok, out_tok, think_tok, tot_tok = _extract_usage(last_usage)

                done_payload = {
                    "model": self._settings.gemini_model,
                    "prompt_version": PROMPT_VERSION,
                    "ttft_ms": ttft_ms,
                    "latency_ms": total_ms,
                    "input_tokens": in_tok,
                    "output_tokens": out_tok,
                    "thinking_tokens": think_tok,
                    "total_tokens": tot_tok,
                }
                logger.info("Completed streaming reply", extra=done_payload)
                yield f"event: done\ndata: {json.dumps(done_payload)}\n\n"

            except asyncio.CancelledError:
                logger.info("SSE stream task cancelled by server/client")
                raise
            except Exception as exc:
                mapped = self._map_upstream_error(exc)
                logger.warning(
                    "Error mid-stream",
                    extra={"error_type": type(exc).__name__},
                )
                error_payload = json.dumps(
                    {"error_code": mapped.error_code, "message": mapped.message}
                )
                yield f"event: error\ndata: {error_payload}\n\n"

    async def _open_stream_with_retry(
        self, contents: str, config: types.GenerateContentConfig
    ) -> Any:
        """Opens an async Gemini stream with retry protection on initial handshake."""
        async for attempt in AsyncRetrying(
            stop=stop_after_attempt(3),
            wait=wait_exponential_jitter(initial=1.0, max=6.0),
            retry=retry_if_exception(_is_retryable_exception),
            reraise=True,
        ):
            with attempt:
                return await asyncio.wait_for(
                    self._client.aio.models.generate_content_stream(
                        model=self._settings.gemini_model,
                        contents=contents,
                        config=config,
                    ),
                    timeout=self._settings.gemini_timeout_seconds,
                )
        raise UpstreamUnavailableError("Could not establish Gemini stream.")