"""yt-dlp media metadata extraction, download pipelines, and SSE progress streaming."""

from __future__ import annotations

import asyncio
import io
import logging
import secrets
import shutil
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import requests
import yt_dlp
from PIL import Image, UnidentifiedImageError
from yt_dlp.utils import DownloadError

from app.cleanup import create_job_dir, delete_job_dir
from app.config import (
    ALLOWED_MP4_QUALITIES,
    ALLOWED_THUMBNAIL_HOSTS,
    Settings,
    discover_ffmpeg_binary,
)
from app.security import ValidatedYouTubeURL, safe_resolve_in_dir, sanitize_filename

logger = logging.getLogger(__name__)

DownloadMode = Literal["mp4", "mp3", "jpg"]
ALLOWED_QUALITIES: frozenset[str] = frozenset({"best", *(str(q) for q in ALLOWED_MP4_QUALITIES)})
_MAX_THUMBNAIL_BYTES = 15 * 1024 * 1024


class MediaProcessingError(Exception):
    """User-safe media extraction or conversion error."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class CapacityError(Exception):
    """Raised when server concurrent download capacity is saturated."""


@dataclass(frozen=True)
class VideoInfo:
    """Normalized metadata returned for UI preview."""

    video_id: str
    canonical_url: str
    title: str
    channel: str
    duration_seconds: int
    duration_text: str
    thumbnail_url: str
    available_qualities: list[int]
    is_vertical: bool


@dataclass
class DownloadJob:
    """Tracks state and SSE subscribers for one download job."""

    job_id: str
    access_token: str
    video_id: str
    canonical_url: str
    mode: DownloadMode
    quality: str
    job_dir: Path
    created_at: float = field(default_factory=time.time)
    stage: str = "queued"
    percent: float = 0.0
    speed_bps: float | None = None
    eta_seconds: int | None = None
    message: str = "Waiting for available slot..."
    output_path: Path | None = None
    download_filename: str | None = None
    media_type: str = "application/octet-stream"
    error: str | None = None
    cleaned_up: bool = False
    subscribers: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]] = field(
        default_factory=list
    )

    def snapshot(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "stage": self.stage,
            "percent": round(self.percent, 1),
            "speed_bps": self.speed_bps,
            "eta_seconds": self.eta_seconds,
            "message": self.message,
            "filename": self.download_filename,
            "error": self.error,
        }

    def publish(
        self,
        *,
        stage: str | None = None,
        percent: float | None = None,
        speed_bps: float | None = None,
        eta_seconds: int | None = None,
        message: str | None = None,
        error: str | None = None,
    ) -> None:
        if stage is not None:
            self.stage = stage
        if percent is not None:
            self.percent = max(0.0, min(100.0, percent))
        self.speed_bps = speed_bps
        self.eta_seconds = eta_seconds
        if message is not None:
            self.message = message
        if error is not None:
            self.error = error

        event = self.snapshot()
        for loop, queue in list(self.subscribers):
            if not loop.is_closed():
                loop.call_soon_threadsafe(queue.put_nowait, event)


def _detect_js_runtimes() -> dict[str, dict[str, str | None]]:
    runtimes: dict[str, dict[str, str | None]] = {}
    deno_path = shutil.which("deno")
    if deno_path:
        runtimes["deno"] = {"path": deno_path}
    node_path = shutil.which("node")
    if node_path:
        runtimes["node"] = {"path": node_path}
    return runtimes


def _format_duration(seconds: int | float | None) -> tuple[int, str]:
    if seconds is None:
        return 0, "0:00"
    total = max(0, int(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return total, f"{hours}:{minutes:02d}:{secs:02d}"
    return total, f"{minutes}:{secs:02d}"


def _pick_preview_thumbnail(info: dict[str, Any], video_id: str) -> str:
    raw_thumb = info.get("thumbnail")
    if isinstance(raw_thumb, str) and raw_thumb.startswith("https://"):
        host = (urlsplit(raw_thumb).hostname or "").lower()
        if host in ALLOWED_THUMBNAIL_HOSTS:
            return raw_thumb

    thumbs = info.get("thumbnails")
    if isinstance(thumbs, list):
        valid_thumbs: list[tuple[int, str]] = []
        for item in thumbs:
            if not isinstance(item, dict):
                continue
            url = item.get("url")
            if not isinstance(url, str) or not url.startswith("https://"):
                continue
            host = (urlsplit(url).hostname or "").lower()
            if host not in ALLOWED_THUMBNAIL_HOSTS:
                continue
            width = int(item.get("width") or 0)
            height = int(item.get("height") or 0)
            valid_thumbs.append((width * height, url))
        if valid_thumbs:
            valid_thumbs.sort(key=lambda pair: pair[0], reverse=True)
            return valid_thumbs[0][1]

    return f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"


def _analyze_video_resolutions(info: dict[str, Any]) -> tuple[list[int], bool]:
    formats = info.get("formats") or []
    nominal_heights: list[int] = []
    portrait_votes = 0
    landscape_votes = 0

    for fmt in formats:
        if not isinstance(fmt, dict):
            continue
        vcodec = fmt.get("vcodec")
        if not vcodec or vcodec == "none":
            continue
        width = fmt.get("width")
        height = fmt.get("height")
        if not isinstance(height, int) or height < 144:
            continue
        if isinstance(width, int) and width > 0:
            nominal = min(width, height)
            if height > width:
                portrait_votes += 1
            else:
                landscape_votes += 1
        else:
            nominal = height
        nominal_heights.append(nominal)

    max_res = max(nominal_heights, default=0)
    available = [q for q in ALLOWED_MP4_QUALITIES if max_res >= q]
    if not available and max_res > 0:
        # Video only has < 480p (e.g. 360p): expose 480p tier or rely on Best Available
        available = [480]

    is_vertical = portrait_votes > landscape_votes
    return available, is_vertical


def map_ytdlp_error(exc: Exception, max_filesize_mb: int) -> MediaProcessingError:
    """Translate raw yt-dlp/system errors into safe, actionable user messages."""
    raw = str(exc)
    lower = raw.lower()

    if "private video" in lower or "this video is private" in lower:
        return MediaProcessingError("This video is private and cannot be downloaded.", 403)
    if (
        "video unavailable" in lower
        or "has been removed" in lower
        or "does not exist" in lower
        or "isn't available" in lower
        or "is not available" in lower
    ):
        return MediaProcessingError("This video is unavailable, deleted, or blocked.", 404)
    if "sign in to confirm your age" in lower or "age-restricted" in lower:
        return MediaProcessingError(
            "This video is age-restricted by YouTube and cannot be fetched anonymously.", 403
        )
    if (
        "not a bot" in lower
        or "http error 429" in lower
        or "too many requests" in lower
        or "rate-limit" in lower
    ):
        return MediaProcessingError(
            "YouTube temporarily rate-limited or triggered a bot check for this request. "
            "Please wait a moment and try again.",
            429,
        )
    if "members-only" in lower or "join this channel" in lower:
        return MediaProcessingError("This video is restricted to channel members only.", 403)
    if "live event will begin" in lower or "premieres in" in lower or "is_live" in lower:
        return MediaProcessingError(
            "Live streams and upcoming premieres cannot be downloaded until they finish.", 400
        )
    if "file is larger than max-filesize" in lower or "max-filesize" in lower:
        return MediaProcessingError(
            f"This media exceeds the {max_filesize_mb} MB server limit. Try a lower quality.",
            413,
        )
    if "ffmpeg" in lower and "not installed" in lower:
        return MediaProcessingError("Server media processor (ffmpeg) is unavailable.", 503)

    return MediaProcessingError(
        "Unable to fetch this YouTube video right now. Verify the link and try again.", 422
    )


def _base_ydl_opts(settings: Settings, ffmpeg_bin: str | None) -> dict[str, Any]:
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "nocheckcertificate": False,
        "socket_timeout": 25,
        "retries": 2,
        "fragment_retries": 2,
        "allowed_extractors": ["youtube"],
        "max_filesize": settings.max_filesize_mb * 1024 * 1024,
    }
    runtimes = _detect_js_runtimes()
    if runtimes:
        opts["js_runtimes"] = runtimes
    if ffmpeg_bin:
        opts["ffmpeg_location"] = str(Path(ffmpeg_bin).parent)
    return opts


def _build_mp4_format_selector(quality: str, is_vertical: bool) -> str:
    dim = "width" if is_vertical else "height"
    if quality == "best":
        return (
            "bestvideo[ext=mp4]+bestaudio[ext=m4a]/"
            "bestvideo+bestaudio[ext=m4a]/"
            "bestvideo+bestaudio/"
            "best[ext=mp4]/best"
        )
    q = int(quality)
    return (
        f"bestvideo[{dim}<={q}][ext=mp4]+bestaudio[ext=m4a]/"
        f"bestvideo[{dim}<={q}]+bestaudio[ext=m4a]/"
        f"bestvideo[{dim}<={q}]+bestaudio/"
        f"best[{dim}<={q}][ext=mp4]/best[{dim}<={q}]/best"
    )


class MediaService:
    """Coordinates metadata inspection, bounded concurrent jobs, and SSE streams."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._semaphore = asyncio.Semaphore(settings.max_concurrent_downloads)
        self._max_total_pending = max(settings.max_concurrent_downloads * 2, 4)
        self._jobs: dict[str, DownloadJob] = {}
        self._tasks: set[asyncio.Task[None]] = set()

    @property
    def ffmpeg_ready(self) -> bool:
        return discover_ffmpeg_binary() is not None

    def get_job(self, job_id: str) -> DownloadJob | None:
        return self._jobs.get(job_id)

    def prune_expired_jobs(self, max_age_seconds: int) -> None:
        now = time.time()
        expired_ids = [
            jid
            for jid, job in list(self._jobs.items())
            if (now - job.created_at) >= max_age_seconds
        ]
        for jid in expired_ids:
            job = self._jobs.pop(jid, None)
            if job is not None:
                delete_job_dir(self._settings.download_tmp_dir, job.job_dir)

    def mark_job_cleaned(self, job_id: str) -> None:
        job = self._jobs.get(job_id)
        if job is not None:
            job.cleaned_up = True
            delete_job_dir(self._settings.download_tmp_dir, job.job_dir)
            self._jobs.pop(job_id, None)

    async def fetch_info(self, validated_url: ValidatedYouTubeURL) -> VideoInfo:
        """Fetch YouTube video metadata without downloading media."""
        return await asyncio.to_thread(self._fetch_info_sync, validated_url)

    def _fetch_info_sync(self, validated_url: ValidatedYouTubeURL) -> VideoInfo:
        ffmpeg_bin = discover_ffmpeg_binary()
        opts = _base_ydl_opts(self._settings, ffmpeg_bin)
        opts["skip_download"] = True

        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(validated_url.canonical_url, download=False)
        except DownloadError as exc:
            logger.warning("yt-dlp info error for %s: %s", validated_url.video_id, exc)
            raise map_ytdlp_error(exc, self._settings.max_filesize_mb) from exc
        except Exception as exc:
            logger.exception("Unexpected info extraction failure for %s", validated_url.video_id)
            raise MediaProcessingError(
                "Could not load video details right now. Please try again.", 502
            ) from exc

        if not isinstance(info, dict):
            raise MediaProcessingError("Video metadata could not be read.", 422)

        if info.get("is_live") or info.get("live_status") in {"is_live", "is_upcoming"}:
            raise MediaProcessingError(
                "Live streams and upcoming premieres cannot be downloaded until they finish.", 400
            )

        duration_seconds, duration_text = _format_duration(info.get("duration"))
        available_qualities, is_vertical = _analyze_video_resolutions(info)
        title = str(info.get("title") or "YouTube Video").strip()
        channel = str(info.get("channel") or info.get("uploader") or "YouTube").strip()
        thumbnail_url = _pick_preview_thumbnail(info, validated_url.video_id)

        return VideoInfo(
            video_id=validated_url.video_id,
            canonical_url=validated_url.canonical_url,
            title=title,
            channel=channel,
            duration_seconds=duration_seconds,
            duration_text=duration_text,
            thumbnail_url=thumbnail_url,
            available_qualities=available_qualities,
            is_vertical=is_vertical,
        )

    async def start_download_job(
        self,
        validated_url: ValidatedYouTubeURL,
        mode: DownloadMode,
        quality: str,
    ) -> DownloadJob:
        """Create an isolated job directory and schedule background download task."""
        active_jobs = sum(
            1
            for j in self._jobs.values()
            if j.stage in {"queued", "fetching", "downloading", "merging"}
        )
        if active_jobs >= self._max_total_pending:
            raise CapacityError("Too many active downloads right now.")

        job_id = secrets.token_urlsafe(24)
        access_token = secrets.token_urlsafe(24)
        job_dir = create_job_dir(self._settings.download_tmp_dir, job_id)

        job = DownloadJob(
            job_id=job_id,
            access_token=access_token,
            video_id=validated_url.video_id,
            canonical_url=validated_url.canonical_url,
            mode=mode,
            quality=quality,
            job_dir=job_dir,
        )
        self._jobs[job_id] = job

        task = asyncio.create_task(self._execute_job_with_limit(job))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return job

    async def _execute_job_with_limit(self, job: DownloadJob) -> None:
        async with self._semaphore:
            try:
                job.publish(stage="fetching", percent=3.0, message="Fetching stream details...")
                await asyncio.to_thread(self._run_job_sync, job)
            except MediaProcessingError as exc:
                job.publish(stage="error", percent=0.0, message=exc.message, error=exc.message)
                delete_job_dir(self._settings.download_tmp_dir, job.job_dir)
            except Exception:
                logger.exception("Unhandled error in download job %s", job.job_id)
                msg = "Download failed due to a processing error. Please try again."
                job.publish(stage="error", percent=0.0, message=msg, error=msg)
                delete_job_dir(self._settings.download_tmp_dir, job.job_dir)

    def _run_job_sync(self, job: DownloadJob) -> None:
        if job.mode == "jpg":
            self._run_jpg_job(job)
            return
        if job.mode == "mp3":
            self._run_mp3_job(job)
            return
        self._run_mp4_job(job)

    def _run_mp4_job(self, job: DownloadJob) -> None:
        ffmpeg_bin = discover_ffmpeg_binary()
        if not ffmpeg_bin:
            raise MediaProcessingError("Server media processor (ffmpeg) is unavailable.", 503)

        # Quick metadata check for orientation (vertical Shorts vs landscape) + title
        info_opts = _base_ydl_opts(self._settings, ffmpeg_bin)
        info_opts["skip_download"] = True
        try:
            with yt_dlp.YoutubeDL(info_opts) as ydl:
                info = ydl.extract_info(job.canonical_url, download=False)
        except DownloadError as exc:
            raise map_ytdlp_error(exc, self._settings.max_filesize_mb) from exc

        if not isinstance(info, dict):
            raise MediaProcessingError("Unable to inspect video formats.", 422)
        if info.get("is_live") or info.get("live_status") in {"is_live", "is_upcoming"}:
            raise MediaProcessingError(
                "Live streams and upcoming premieres cannot be downloaded until they finish.", 400
            )

        _, is_vertical = _analyze_video_resolutions(info)
        title = str(info.get("title") or "YouTube Video")
        format_selector = _build_mp4_format_selector(job.quality, is_vertical=is_vertical)

        stream_state: dict[str, Any] = {"seen_files": [], "multi_stream": False}

        def progress_hook(data: dict[str, Any]) -> None:
            status = data.get("status")
            filename = str(data.get("filename") or "")
            if filename and filename not in stream_state["seen_files"]:
                stream_state["seen_files"].append(filename)
                if len(stream_state["seen_files"]) > 1:
                    stream_state["multi_stream"] = True

            if status == "downloading":
                total = data.get("total_bytes") or data.get("total_bytes_estimate") or 0
                downloaded = data.get("downloaded_bytes") or 0
                raw_pct = (downloaded / total * 100.0) if total > 0 else 0.0
                idx = max(0, len(stream_state["seen_files"]) - 1)
                if idx == 0:
                    mapped_pct = 5.0 + (raw_pct * 0.72)
                else:
                    mapped_pct = 77.0 + (raw_pct * 0.16)
                speed = data.get("speed")
                eta = data.get("eta")
                job.publish(
                    stage="downloading",
                    percent=max(job.percent, mapped_pct),
                    speed_bps=float(speed) if isinstance(speed, (int, float)) else None,
                    eta_seconds=int(eta) if isinstance(eta, (int, float)) else None,
                    message="Downloading video & audio streams...",
                )
            elif status == "finished":
                is_multi = (
                    stream_state["multi_stream"] or len(stream_state["seen_files"]) > 1
                )
                pct = 93.0 if is_multi else 80.0
                job.publish(
                    stage="merging",
                    percent=max(job.percent, pct),
                    speed_bps=None,
                    eta_seconds=None,
                    message="Remuxing MP4 container...",
                )

        def postprocessor_hook(data: dict[str, Any]) -> None:
            if data.get("status") == "started":
                job.publish(
                    stage="merging",
                    percent=max(job.percent, 95.0),
                    message="Finalizing fast-start MP4...",
                )

        dl_opts = _base_ydl_opts(self._settings, ffmpeg_bin)
        dl_opts.update(
            {
                "format": format_selector,
                "merge_output_format": "mp4",
                "outtmpl": str(job.job_dir / "%(id)s.%(ext)s"),
                "postprocessor_args": {"merger": ["-movflags", "+faststart"]},
                "progress_hooks": [progress_hook],
                "postprocessor_hooks": [postprocessor_hook],
            }
        )

        try:
            with yt_dlp.YoutubeDL(dl_opts) as ydl:
                ydl.download([job.canonical_url])
        except DownloadError as exc:
            raise map_ytdlp_error(exc, self._settings.max_filesize_mb) from exc

        output_file = self._find_output_file(job.job_dir, preferred_exts=("mp4", "mkv", "webm"))
        if not output_file:
            raise MediaProcessingError("Merged MP4 file could not be located.", 500)

        ext = output_file.suffix.lstrip(".").lower() or "mp4"
        if ext not in {"mp4", "mp3", "jpg"}:
            ext = "mp4"
        job.output_path = output_file
        job.download_filename = sanitize_filename(title, ext)
        job.media_type = "video/mp4"
        job.publish(stage="ready", percent=100.0, message="Ready to save!")

    def _run_mp3_job(self, job: DownloadJob) -> None:
        ffmpeg_bin = discover_ffmpeg_binary()
        if not ffmpeg_bin:
            raise MediaProcessingError("Server media processor (ffmpeg) is unavailable.", 503)

        def progress_hook(data: dict[str, Any]) -> None:
            status = data.get("status")
            if status == "downloading":
                total = data.get("total_bytes") or data.get("total_bytes_estimate") or 0
                downloaded = data.get("downloaded_bytes") or 0
                raw_pct = (downloaded / total * 100.0) if total > 0 else 0.0
                speed = data.get("speed")
                eta = data.get("eta")
                job.publish(
                    stage="downloading",
                    percent=max(job.percent, 5.0 + raw_pct * 0.78),
                    speed_bps=float(speed) if isinstance(speed, (int, float)) else None,
                    eta_seconds=int(eta) if isinstance(eta, (int, float)) else None,
                    message="Downloading high-bitrate audio...",
                )
            elif status == "finished":
                job.publish(
                    stage="merging",
                    percent=max(job.percent, 85.0),
                    message="Converting to 320kbps MP3 & embedding cover art...",
                )

        def postprocessor_hook(data: dict[str, Any]) -> None:
            pp_name = str(data.get("postprocessor") or "")
            if data.get("status") == "started" and pp_name in {
                "ExtractAudio",
                "Metadata",
                "EmbedThumbnail",
            }:
                job.publish(
                    stage="merging",
                    percent=max(job.percent, 92.0),
                    message="Embedding metadata and cover art...",
                )

        dl_opts = _base_ydl_opts(self._settings, ffmpeg_bin)
        dl_opts.update(
            {
                "format": "bestaudio/best",
                "writethumbnail": True,
                "outtmpl": str(job.job_dir / "%(id)s.%(ext)s"),
                "postprocessors": [
                    {
                        "key": "FFmpegThumbnailsConvertor",
                        "format": "jpg",
                        "when": "before_dl",
                    },
                    {
                        "key": "FFmpegExtractAudio",
                        "preferredcodec": "mp3",
                        "preferredquality": "320",
                        "nopostoverwrites": False,
                    },
                    {
                        "key": "FFmpegMetadata",
                        "add_chapters": False,
                        "add_metadata": True,
                    },
                    {
                        "key": "EmbedThumbnail",
                        "already_have_thumbnail": False,
                    },
                ],
                "progress_hooks": [progress_hook],
                "postprocessor_hooks": [postprocessor_hook],
            }
        )

        try:
            with yt_dlp.YoutubeDL(dl_opts) as ydl:
                info = ydl.extract_info(job.canonical_url, download=True)
        except DownloadError as exc:
            raise map_ytdlp_error(exc, self._settings.max_filesize_mb) from exc

        title = str((info or {}).get("title") or "YouTube Audio")
        output_file = self._find_output_file(job.job_dir, preferred_exts=("mp3",))
        if not output_file:
            raise MediaProcessingError("Converted MP3 file could not be located.", 500)

        job.output_path = output_file
        job.download_filename = sanitize_filename(title, "mp3")
        job.media_type = "audio/mpeg"
        job.publish(stage="ready", percent=100.0, message="Ready to save!")

    def _run_jpg_job(self, job: DownloadJob) -> None:
        title = "YouTube Thumbnail"
        fallback_urls: list[str] = []

        # Attempt info lookup for clean title & verified thumbnail URLs
        info_opts = _base_ydl_opts(self._settings, discover_ffmpeg_binary())
        info_opts["skip_download"] = True
        try:
            with yt_dlp.YoutubeDL(info_opts) as ydl:
                info = ydl.extract_info(job.canonical_url, download=False)
                if isinstance(info, dict):
                    title = str(info.get("title") or title)
                    thumbs = info.get("thumbnails")
                    if isinstance(thumbs, list):
                        sorted_thumbs = sorted(
                            (
                                t
                                for t in thumbs
                                if isinstance(t, dict) and isinstance(t.get("url"), str)
                            ),
                            key=lambda t: int(t.get("width") or 0) * int(t.get("height") or 0),
                            reverse=True,
                        )
                        for t in sorted_thumbs:
                            u = str(t["url"])
                            host = (urlsplit(u).hostname or "").lower()
                            if u.startswith("https://") and host in ALLOWED_THUMBNAIL_HOSTS:
                                fallback_urls.append(u)
        except DownloadError as exc:
            raise map_ytdlp_error(exc, self._settings.max_filesize_mb) from exc

        candidates = [
            f"https://i.ytimg.com/vi/{job.video_id}/maxresdefault.jpg",
            f"https://i.ytimg.com/vi/{job.video_id}/sddefault.jpg",
            f"https://i.ytimg.com/vi/{job.video_id}/hqdefault.jpg",
            *fallback_urls,
        ]
        # Deduplicate while preserving priority order
        deduped: list[str] = list(dict.fromkeys(candidates))

        job.publish(stage="downloading", percent=40.0, message="Fetching highest-res thumbnail...")
        image_bytes = self._download_best_thumbnail_bytes(deduped)
        if not image_bytes:
            raise MediaProcessingError("Could not download a valid thumbnail image.", 404)

        job.publish(stage="merging", percent=82.0, message="Optimizing JPG thumbnail...")
        target_path = safe_resolve_in_dir(job.job_dir, job.job_dir / f"{job.video_id}.jpg")
        try:
            with Image.open(io.BytesIO(image_bytes)) as img:
                rgb = img.convert("RGB")
                rgb.save(target_path, format="JPEG", quality=95, optimize=True)
        except (UnidentifiedImageError, OSError) as exc:
            raise MediaProcessingError("Downloaded thumbnail was not a valid image.", 422) from exc

        job.output_path = target_path
        job.download_filename = sanitize_filename(title, "jpg")
        job.media_type = "image/jpeg"
        job.publish(stage="ready", percent=100.0, message="Ready to save!")

    def _download_best_thumbnail_bytes(self, urls: list[str]) -> bytes | None:
        best_fallback: bytes | None = None
        for url in urls:
            parsed = urlsplit(url)
            host = (parsed.hostname or "").lower()
            if parsed.scheme != "https" or host not in ALLOWED_THUMBNAIL_HOSTS:
                continue
            try:
                resp = requests.get(
                    url,
                    timeout=15,
                    verify=True,
                    stream=True,
                    headers={"User-Agent": "Mozilla/5.0"},
                )
                if resp.status_code != 200:
                    continue
                buf = bytearray()
                for chunk in resp.iter_content(chunk_size=65536):
                    buf.extend(chunk)
                    if len(buf) > _MAX_THUMBNAIL_BYTES:
                        raise ValueError("Thumbnail exceeds size cap")
                raw = bytes(buf)
                with Image.open(io.BytesIO(raw)) as img:
                    width, height = img.size
                    # Skip YouTube's tiny 120x90 placeholder if better options exist
                    if width <= 120 and height <= 90:
                        if best_fallback is None:
                            best_fallback = raw
                        continue
                    return raw
            except (requests.RequestException, UnidentifiedImageError, ValueError, OSError) as exc:
                logger.debug("Thumbnail candidate %s skipped: %s", url, exc)
                continue
        return best_fallback

    async def fetch_preview_thumbnail(self, video_id: str) -> bytes:
        """Fetch and validate highest-resolution preview JPEG for same-origin display."""
        candidates = [
            f"https://i.ytimg.com/vi/{video_id}/maxresdefault.jpg",
            f"https://i.ytimg.com/vi/{video_id}/sddefault.jpg",
            f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg",
        ]
        raw = await asyncio.to_thread(self._download_best_thumbnail_bytes, candidates)
        if not raw:
            raise MediaProcessingError("Thumbnail unavailable.", 404)
        return raw

    def _find_output_file(
        self, job_dir: Path, preferred_exts: tuple[str, ...]
    ) -> Path | None:
        for ext in preferred_exts:
            for candidate in job_dir.glob(f"*.{ext}"):
                if candidate.is_file():
                    return safe_resolve_in_dir(job_dir, candidate)
        return None

    async def stream_progress(self, job: DownloadJob) -> AsyncIterator[str]:
        """Yield SSE payloads from initial snapshot through terminal ready/error state."""
        import json

        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        subscriber = (loop, queue)
        job.subscribers.append(subscriber)

        try:
            initial = job.snapshot()
            yield f"data: {json.dumps(initial)}\n\n"
            if initial["stage"] in {"ready", "error"}:
                return

            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=10.0)
                    yield f"data: {json.dumps(event)}\n\n"
                    if event.get("stage") in {"ready", "error"}:
                        return
                except TimeoutError:
                    # Keepalive comment prevents reverse-proxy idle SSE timeouts
                    yield ": keepalive\n\n"
        finally:
            if subscriber in job.subscribers:
                job.subscribers.remove(subscriber)
