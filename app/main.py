"""FastAPI entrypoint, security middleware, API routes, and PWA static serving."""

from __future__ import annotations

import asyncio
import hmac
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from app.cleanup import ensure_base_tmp_dir, periodic_cleanup_loop, purge_stale_job_dirs
from app.config import Settings, load_settings
from app.downloader import (
    ALLOWED_QUALITIES,
    CapacityError,
    DownloadJob,
    DownloadMode,
    MediaProcessingError,
    MediaService,
)
from app.security import (
    PinSessionManager,
    SlidingWindowRateLimiter,
    ValidationError,
    get_client_ip,
    safe_resolve_in_dir,
    validate_and_canonicalize_youtube_url,
    validate_job_id,
    validate_video_id,
)

logger = logging.getLogger(__name__)

_CSP_HEADER = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "font-src 'self'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)


class InfoRequest(BaseModel):
    url: str = Field(..., min_length=1, max_length=2048)


class DownloadRequest(BaseModel):
    url: str = Field(..., min_length=1, max_length=2048)
    mode: DownloadMode = "mp4"
    quality: Literal["best", "2160", "1440", "1080", "720", "480"] = "best"


class PinLoginRequest(BaseModel):
    pin: str = Field(..., min_length=1, max_length=128)


def create_app(settings: Settings | None = None) -> FastAPI:
    """Construct configured FastAPI application instance."""
    cfg = settings or load_settings()
    pin_manager = PinSessionManager(cfg)
    rate_limiter = SlidingWindowRateLimiter(window_seconds=60)
    media_service = MediaService(cfg)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        ensure_base_tmp_dir(cfg.download_tmp_dir)
        removed = await asyncio.to_thread(
            purge_stale_job_dirs,
            cfg.download_tmp_dir,
            cfg.temp_ttl_minutes * 60,
        )
        if removed:
            logger.info("Startup cleanup removed %d stale temp entries", removed)

        stop_event = asyncio.Event()
        cleanup_task = asyncio.create_task(
            periodic_cleanup_loop(
                cfg.download_tmp_dir,
                max_age_minutes=cfg.temp_ttl_minutes,
                interval_seconds=cfg.cleanup_interval_seconds,
                stop_event=stop_event,
                on_prune_jobs=media_service.prune_expired_jobs,
            )
        )
        try:
            yield
        finally:
            stop_event.set()
            cleanup_task.cancel()
            try:
                await cleanup_task
            except asyncio.CancelledError:
                pass

    app = FastAPI(
        title="YTGrab Media Downloader",
        version="1.0.0",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )

    app.state.settings = cfg
    app.state.pin_manager = pin_manager
    app.state.rate_limiter = rate_limiter
    app.state.media_service = media_service

    @app.middleware("http")
    async def security_headers_middleware(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        response = await call_next(request)
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        response.headers["Content-Security-Policy"] = _CSP_HEADER
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        return response

    @app.exception_handler(ValidationError)
    async def validation_exc_handler(_req: Request, exc: ValidationError) -> JSONResponse:
        return JSONResponse(status_code=400, content={"detail": str(exc)})

    @app.exception_handler(MediaProcessingError)
    async def media_exc_handler(_req: Request, exc: MediaProcessingError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.message})

    @app.exception_handler(RequestValidationError)
    async def pydantic_exc_handler(_req: Request, _exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={"detail": "Invalid request parameters. Check your link and format selection."},
        )

    @app.exception_handler(Exception)
    async def fallback_exc_handler(_req: Request, exc: Exception) -> JSONResponse:
        logger.exception("Unhandled server exception: %s", exc)
        return JSONResponse(
            status_code=500,
            content={"detail": "Something went wrong on the server. Please try again."},
        )

    def _require_auth(request: Request) -> None:
        if not pin_manager.is_request_authenticated(request):
            raise HTTPException(status_code=401, detail="Access PIN required.")

    def _enforce_rate_limit(request: Request, scope: str, limit: int) -> None:
        ip = get_client_ip(request)
        allowed, retry_after = rate_limiter.check(f"{scope}:{ip}", limit=limit)
        if not allowed:
            raise HTTPException(
                status_code=429,
                detail=f"Too many requests. Please wait {retry_after} seconds and try again.",
                headers={"Retry-After": str(retry_after)},
            )

    def _get_authorized_job(job_id: str, token: str) -> DownloadJob:
        valid_id = validate_job_id(job_id)
        job = media_service.get_job(valid_id)
        if job is None or job.cleaned_up:
            raise HTTPException(status_code=404, detail="Download job not found or expired.")
        if not hmac.compare_digest(token.encode("utf-8"), job.access_token.encode("utf-8")):
            raise HTTPException(status_code=403, detail="Unauthorized job token.")
        return job

    @app.get("/api/health")
    async def health() -> dict[str, object]:
        return {"status": "ok", "ffmpeg_ready": media_service.ffmpeg_ready}

    @app.get("/api/auth/status")
    async def auth_status(request: Request) -> dict[str, bool]:
        return {
            "pin_required": pin_manager.enabled,
            "authenticated": pin_manager.is_request_authenticated(request),
        }

    @app.post("/api/auth/login")
    async def auth_login(request: Request, payload: PinLoginRequest) -> JSONResponse:
        _enforce_rate_limit(request, "auth", cfg.auth_rate_limit_per_minute)
        if not pin_manager.enabled:
            return JSONResponse(content={"authenticated": True})

        if not pin_manager.verify_pin(payload.pin):
            raise HTTPException(status_code=401, detail="Incorrect access PIN.")

        token = pin_manager.create_token()
        response = JSONResponse(content={"authenticated": True})
        response.set_cookie(
            key=cfg.cookie_name,
            value=token,
            max_age=cfg.session_ttl_seconds,
            httponly=True,
            secure=cfg.cookie_secure,
            samesite="strict",
            path="/",
        )
        return response

    @app.post("/api/auth/logout")
    async def auth_logout() -> JSONResponse:
        response = JSONResponse(content={"authenticated": False})
        response.delete_cookie(
            key=cfg.cookie_name,
            httponly=True,
            secure=cfg.cookie_secure,
            samesite="strict",
            path="/",
        )
        return response

    @app.post("/api/info")
    async def video_info(request: Request, payload: InfoRequest) -> dict[str, object]:
        _require_auth(request)
        _enforce_rate_limit(request, "info", cfg.rate_limit_per_minute)
        validated = validate_and_canonicalize_youtube_url(payload.url)
        info = await media_service.fetch_info(validated)
        return {
            "video_id": info.video_id,
            "canonical_url": info.canonical_url,
            "title": info.title,
            "channel": info.channel,
            "duration_seconds": info.duration_seconds,
            "duration_text": info.duration_text,
            "thumbnail_url": f"/api/thumb/{info.video_id}",
            "available_qualities": info.available_qualities,
            "is_vertical": info.is_vertical,
        }

    @app.get("/api/thumb/{video_id}")
    async def preview_thumbnail(request: Request, video_id: str) -> Response:
        _require_auth(request)
        valid_id = validate_video_id(video_id)
        raw = await media_service.fetch_preview_thumbnail(valid_id)
        return Response(
            content=raw,
            media_type="image/jpeg",
            headers={"Cache-Control": "public, max-age=3600"},
        )

    @app.post("/api/download")
    async def start_download(request: Request, payload: DownloadRequest) -> dict[str, str]:
        _require_auth(request)
        _enforce_rate_limit(request, "download", cfg.rate_limit_per_minute)
        validated = validate_and_canonicalize_youtube_url(payload.url)
        if payload.quality not in ALLOWED_QUALITIES:
            raise ValidationError("Selected quality tier is invalid.")
        try:
            job = await media_service.start_download_job(
                validated_url=validated,
                mode=payload.mode,
                quality=payload.quality,
            )
        except CapacityError as exc:
            raise HTTPException(
                status_code=429,
                detail="Server is currently busy with active downloads. Please try again shortly.",
            ) from exc

        return {"job_id": job.job_id, "token": job.access_token}

    @app.get("/api/progress/{job_id}")
    async def download_progress(
        request: Request,
        job_id: str,
        token: str = Query(..., min_length=8, max_length=128),
    ) -> StreamingResponse:
        _require_auth(request)
        job = _get_authorized_job(job_id, token)
        return StreamingResponse(
            media_service.stream_progress(job),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app.get("/api/file/{job_id}")
    async def download_file(
        request: Request,
        job_id: str,
        token: str = Query(..., min_length=8, max_length=128),
    ) -> FileResponse:
        _require_auth(request)
        job = _get_authorized_job(job_id, token)
        if job.stage != "ready" or not job.output_path or not job.download_filename:
            raise HTTPException(status_code=409, detail="File is not ready for download yet.")

        resolved = safe_resolve_in_dir(job.job_dir, job.output_path)
        if not resolved.is_file():
            raise HTTPException(status_code=404, detail="Prepared file is no longer available.")

        cleanup_task = BackgroundTask(media_service.mark_job_cleaned, job.job_id)
        return FileResponse(
            path=resolved,
            media_type=job.media_type,
            filename=job.download_filename,
            headers={
                "Content-Disposition": f'attachment; filename="{job.download_filename}"',
                "Cache-Control": "no-store",
            },
            background=cleanup_task,
        )

    static_dir = cfg.static_dir
    if static_dir.is_dir():
        @app.get("/", include_in_schema=False)
        async def serve_index() -> FileResponse:
            return FileResponse(
                static_dir / "index.html",
                media_type="text/html",
                headers={"Cache-Control": "no-cache"},
            )

        @app.get("/manifest.json", include_in_schema=False)
        async def serve_manifest() -> FileResponse:
            return FileResponse(
                static_dir / "manifest.json",
                media_type="application/manifest+json",
                headers={"Cache-Control": "public, max-age=3600"},
            )

        @app.get("/sw.js", include_in_schema=False)
        async def serve_sw() -> FileResponse:
            return FileResponse(
                static_dir / "sw.js",
                media_type="application/javascript",
                headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"},
            )

        app.mount("/static", StaticFiles(directory=static_dir), name="static")

    return app


app = create_app()
