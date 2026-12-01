"""Typed runtime configuration for YTGrab PWA."""

from __future__ import annotations

import importlib
import logging
import os
import secrets
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)

ALLOWED_YOUTUBE_DOMAINS: frozenset[str] = frozenset(
    {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "youtu.be",
    }
)

ALLOWED_THUMBNAIL_HOSTS: frozenset[str] = frozenset(
    {
        "i.ytimg.com",
        "i9.ytimg.com",
        "img.youtube.com",
    }
)

ALLOWED_MP4_QUALITIES: tuple[int, ...] = (2160, 1440, 1080, 720, 480)


def _parse_bool(value: str | None, default: bool) -> bool:
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _parse_positive_int(value: str | None, default: int, minimum: int = 1) -> int:
    if value is None or value.strip() == "":
        return default
    try:
        parsed = int(value.strip())
    except ValueError:
        return default
    return max(parsed, minimum)


def discover_ffmpeg_binary() -> str | None:
    """Locate ffmpeg from env, PATH, or optional bundled Python wheels."""
    configured = os.getenv("FFMPEG_LOCATION", "").strip()
    if configured:
        candidate = Path(configured)
        if candidate.is_file():
            return str(candidate)
        found = shutil.which(configured)
        if found:
            return found

    in_path = shutil.which("ffmpeg")
    if in_path:
        return in_path

    try:
        static_ffmpeg = importlib.import_module("static_ffmpeg")
        static_ffmpeg.add_paths(weak=True)
        in_static = shutil.which("ffmpeg")
        if in_static:
            return in_static
    except ImportError:
        logger.debug("static_ffmpeg optional fallback not installed")
    except OSError as exc:
        logger.warning("static_ffmpeg fallback failed: %s", exc)

    try:
        imageio_ffmpeg = importlib.import_module("imageio_ffmpeg")
        bundled = imageio_ffmpeg.get_ffmpeg_exe()
        if bundled and Path(str(bundled)).is_file():
            return str(bundled)
    except ImportError:
        logger.debug("imageio_ffmpeg optional fallback not installed")
    except OSError as exc:
        logger.warning("imageio_ffmpeg fallback failed: %s", exc)

    return None


@dataclass(frozen=True)
class Settings:
    """Immutable application settings loaded from environment variables."""

    app_access_pin: str | None
    session_secret: str
    cookie_secure: bool
    cookie_name: str = "ytgrab_session"
    session_ttl_seconds: int = 12 * 60 * 60
    max_concurrent_downloads: int = 3
    max_filesize_mb: int = 1500
    rate_limit_per_minute: int = 10
    auth_rate_limit_per_minute: int = 5
    temp_ttl_minutes: int = 30
    cleanup_interval_seconds: int = 300
    proxy_headers: bool = True
    forwarded_allow_ips: str = "*"
    download_tmp_dir: Path = field(
        default_factory=lambda: (Path(tempfile.gettempdir()) / "ytgrab_jobs").resolve()
    )
    static_dir: Path = field(
        default_factory=lambda: (Path(__file__).resolve().parent.parent / "static").resolve()
    )

    @property
    def pin_enabled(self) -> bool:
        return bool(self.app_access_pin)


def load_settings() -> Settings:
    """Build Settings from current process environment variables."""
    raw_pin = os.getenv("APP_ACCESS_PIN", "").strip()
    app_access_pin = raw_pin if raw_pin else None

    raw_secret = os.getenv("SESSION_SECRET", "").strip()
    session_secret = raw_secret if raw_secret else secrets.token_urlsafe(48)

    raw_tmp = os.getenv("DOWNLOAD_TMP_DIR", "").strip()
    tmp_dir = (
        Path(raw_tmp).resolve()
        if raw_tmp
        else (Path(tempfile.gettempdir()) / "ytgrab_jobs").resolve()
    )

    return Settings(
        app_access_pin=app_access_pin,
        session_secret=session_secret,
        cookie_secure=_parse_bool(os.getenv("COOKIE_SECURE"), default=True),
        max_concurrent_downloads=_parse_positive_int(
            os.getenv("MAX_CONCURRENT_DOWNLOADS"), default=3
        ),
        max_filesize_mb=_parse_positive_int(os.getenv("MAX_FILESIZE_MB"), default=1500, minimum=10),
        rate_limit_per_minute=_parse_positive_int(
            os.getenv("RATE_LIMIT_PER_MINUTE"), default=10
        ),
        auth_rate_limit_per_minute=_parse_positive_int(
            os.getenv("AUTH_RATE_LIMIT_PER_MINUTE"), default=5
        ),
        temp_ttl_minutes=_parse_positive_int(os.getenv("TEMP_TTL_MINUTES"), default=30),
        cleanup_interval_seconds=_parse_positive_int(
            os.getenv("CLEANUP_INTERVAL_SECONDS"), default=300, minimum=10
        ),
        proxy_headers=_parse_bool(os.getenv("PROXY_HEADERS"), default=True),
        forwarded_allow_ips=os.getenv("FORWARDED_ALLOW_IPS", "*").strip() or "*",
        download_tmp_dir=tmp_dir,
    )
