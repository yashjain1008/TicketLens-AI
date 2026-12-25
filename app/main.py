"""
FastAPI Application Entry Point
===============================
Library: `fastapi` + `uvicorn`
Key Production Patterns:
  1. `lifespan` context manager: Initializes shared resources (Gemini client,
     rate limiter) once at boot and closes HTTP connections cleanly on shutdown.
  2. Dependency Injection (`Depends`): Makes swapping real services for mocks in
     tests effortless—zero monkey-patching required.
  3. Global Exception Handlers: Guarantees every error (4xx or 5xx) returns a
     clean `ErrorResponse` with a correlation `request_id` and zero stack leaks.
  4. Liveness (`/health`) vs Readiness (`/ready`): Standard Kubernetes/cloud
     health-check pattern.
"""

from contextlib import asynccontextmanager
import logging
from collections.abc import AsyncIterator
from pathlib import Path

from fastapi import Depends, FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from app.config import Settings, get_settings
from app.exceptions import AIServiceError
from app.llm_service import GeminiTriageService
from app.logging_config import configure_logging, request_id_ctx
from app.prompts import PROMPT_VERSION
from app.schemas import ErrorResponse, TriageRequest, TriageResponse
from app.security import (
    InMemoryRateLimiter,
    RequestSizeLimitMiddleware,
    SecurityAndRequestIDMiddleware,
    enforce_rate_limit,
    verify_api_key,
)

logger = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).resolve().parent / "static"


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Manages startup initialization and graceful shutdown cleanup."""
    settings = get_settings()
    configure_logging(settings.log_level)

    app.state.settings = settings
    app.state.rate_limiter = InMemoryRateLimiter(
        max_requests=settings.rate_limit_requests,
        window_seconds=settings.rate_limit_window_seconds,
    )
    app.state.triage_service = GeminiTriageService(settings)

    logger.info(
        "TicketLens AI started",
        extra={"env": settings.app_env, "model": settings.gemini_model},
    )
    try:
        yield
    finally:
        await app.state.triage_service.close()
        logger.info("TicketLens AI shut down cleanly")


def get_triage_service(request: Request) -> GeminiTriageService:
    """Dependency accessor—override this in pytest to inject a fake LLM service."""
    return request.app.state.triage_service


def create_app() -> FastAPI:
    """Application factory pattern (clean, testable, production standard)."""
    settings = get_settings()

    # Hide interactive Swagger docs in production to reduce attack surface
    docs_url = None if settings.app_env == "production" else "/docs"
    redoc_url = None if settings.app_env == "production" else "/redoc"

    app = FastAPI(
        title="TicketLens AI",
        version="1.0.0",
        description="Production-ready AI Support Ticket Triage & Streaming API powered by Gemini.",
        lifespan=lifespan,
        docs_url=docs_url,
        redoc_url=redoc_url,
    )

    # --- Middleware Stack ---
    # Note: In ASGI/Starlette, the LAST added middleware executes FIRST on incoming requests.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.allowed_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Content-Type", "X-API-Key", "X-Request-ID"],
    )
    app.add_middleware(
        RequestSizeLimitMiddleware,
        max_bytes=settings.max_request_body_bytes,
    )
    app.add_middleware(SecurityAndRequestIDMiddleware)

    # --- Global Exception Handlers ---
    @app.exception_handler(AIServiceError)
    async def handle_ai_service_error(_: Request, exc: AIServiceError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content=ErrorResponse(
                error_code=exc.error_code,
                message=exc.message,
                request_id=request_id_ctx.get(),
            ).model_dump(),
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        # Return concise field validation errors without exposing internal traces
        first_err = exc.errors()[0] if exc.errors() else {"msg": "Invalid request payload."}
        field_loc = ".".join(str(p) for p in first_err.get("loc", []))
        detail = f"{field_loc}: {first_err.get('msg')}" if field_loc else str(first_err.get("msg"))
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            content=ErrorResponse(
                error_code="validation_error",
                message=detail,
                request_id=request_id_ctx.get(),
            ).model_dump(),
        )

    @app.exception_handler(Exception)
    async def handle_unexpected_error(_: Request, exc: Exception) -> JSONResponse:
        logger.exception("Unhandled server exception", exc_info=exc)
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content=ErrorResponse(
                error_code="internal_server_error",
                message="An unexpected internal error occurred.",
                request_id=request_id_ctx.get(),
            ).model_dump(),
        )

    # --- Lightweight Web UI (Served Same-Origin, Zero Extra Dependencies) ---
    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

        @app.get("/", include_in_schema=False)
        async def serve_frontend() -> FileResponse:
            """Serves the lightweight TicketLens AI testing & triage UI."""
            return FileResponse(
                STATIC_DIR / "index.html",
                media_type="text/html; charset=utf-8",
            )

    # --- Health Endpoints (Unauthenticated for Cloud Load Balancers) ---
    @app.get("/health", tags=["System"])
    async def liveness() -> dict[str, str]:
        """Liveness probe: confirms the event loop is alive."""
        return {"status": "ok"}

    @app.get("/ready", tags=["System"])
    async def readiness(request: Request) -> JSONResponse:
        """Readiness probe: confirms dependencies initialized before routing traffic."""
        is_ready = hasattr(request.app.state, "triage_service")
        code = status.HTTP_200_OK if is_ready else status.HTTP_503_SERVICE_UNAVAILABLE
        return JSONResponse(
            status_code=code,
            content={"status": "ready" if is_ready else "starting"},
        )

    # --- AI Endpoints (Authenticated + Rate Limited) ---
    @app.post(
        "/v1/triage",
        response_model=TriageResponse,
        tags=["AI Triage"],
        dependencies=[Depends(verify_api_key), Depends(enforce_rate_limit)],
    )
    async def triage_ticket(
        payload: TriageRequest,
        service: GeminiTriageService = Depends(get_triage_service),
        cfg: Settings = Depends(get_settings),
    ) -> TriageResponse:
        """Classifies a ticket and returns strictly validated JSON + token telemetry."""
        analysis, telemetry = await service.analyze_ticket(payload)
        return TriageResponse(
            request_id=request_id_ctx.get(),
            prompt_version=PROMPT_VERSION,
            model=cfg.gemini_model,
            analysis=analysis,
            telemetry=telemetry,
        )

    @app.post(
        "/v1/triage/stream",
        tags=["AI Triage"],
        dependencies=[Depends(verify_api_key), Depends(enforce_rate_limit)],
    )
    async def stream_ticket_reply(
        payload: TriageRequest,
        request: Request,
        service: GeminiTriageService = Depends(get_triage_service),
    ) -> StreamingResponse:
        """Streams a customer reply token-by-token using Server-Sent Events (SSE)."""
        event_stream = service.stream_suggested_reply(
            payload=payload,
            is_disconnected=request.is_disconnected,
        )
        return StreamingResponse(
            event_stream,
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                # Tells Nginx/reverse proxies NOT to buffer SSE chunks
                "X-Accel-Buffering": "no",
            },
        )

    return app


app = create_app()