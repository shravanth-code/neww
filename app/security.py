"""Security primitives: URL validation, sanitization, path confinement, auth, rate limit."""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import threading
import time
import unicodedata
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from fastapi import Request
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from app.config import ALLOWED_YOUTUBE_DOMAINS, Settings

_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_JOB_ID_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
_SAFE_ASCII_RE = re.compile(r"[^A-Za-z0-9._ -]+")
_MULTI_SPACE_RE = re.compile(r"\s+")
_WINDOWS_RESERVED_NAMES: frozenset[str] = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *{f"COM{i}" for i in range(1, 10)},
        *{f"LPT{i}" for i in range(1, 10)},
    }
)


class ValidationError(ValueError):
    """Raised when user-supplied URL, job ID, or path fails validation."""


@dataclass(frozen=True)
class ValidatedYouTubeURL:
    """Validated and canonicalized single-video YouTube URL."""

    video_id: str
    canonical_url: str


def validate_and_canonicalize_youtube_url(raw_url: str) -> ValidatedYouTubeURL:
    """Validate URL against official YouTube domain allowlist and canonicalize to watch URL.

    Enforces single-video extraction and rejects non-YouTube domains, embedded credentials,
    non-standard ports, control characters, and non-video routes.
    """
    if not isinstance(raw_url, str):
        raise ValidationError("Please enter a valid YouTube URL.")

    cleaned = raw_url.strip()
    if not cleaned:
        raise ValidationError("Please paste a YouTube video link first.")
    if len(cleaned) > 2048:
        raise ValidationError("That URL is too long. Please paste a standard YouTube video link.")
    if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in cleaned):
        raise ValidationError("URL contains invalid whitespace or control characters.")

    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in {"https", "http"}:
        raise ValidationError("Only HTTP/HTTPS YouTube links are supported.")

    if parsed.username is not None or parsed.password is not None:
        raise ValidationError("URLs containing credentials are not allowed.")

    if not parsed.hostname:
        raise ValidationError("Please enter a complete YouTube video URL.")

    hostname = parsed.hostname.lower().rstrip(".")
    if hostname not in ALLOWED_YOUTUBE_DOMAINS:
        raise ValidationError(
            "Only official YouTube links (youtube.com, youtu.be, m.youtube.com) are allowed."
        )

    try:
        port = parsed.port
    except ValueError as exc:
        raise ValidationError("Malformed port in URL.") from exc

    if port not in (None, 80, 443):
        raise ValidationError("Non-standard ports are not permitted.")

    video_id = _extract_video_id(hostname=hostname, path=parsed.path, query=parsed.query)
    if not video_id or not _VIDEO_ID_RE.fullmatch(video_id):
        raise ValidationError(
            "Please link directly to a YouTube video, Short, or youtu.be link "
            "(playlists and channel pages cannot be downloaded)."
        )

    return ValidatedYouTubeURL(
        video_id=video_id,
        canonical_url=f"https://www.youtube.com/watch?v={video_id}",
    )


def _extract_video_id(hostname: str, path: str, query: str) -> str | None:
    segments = [seg for seg in path.split("/") if seg]

    if hostname == "youtu.be":
        if len(segments) == 1 and _VIDEO_ID_RE.fullmatch(segments[0]):
            return segments[0]
        return None

    if path == "/watch":
        params = parse_qs(query, keep_blank_values=False)
        values = params.get("v", [])
        if len(values) == 1 and _VIDEO_ID_RE.fullmatch(values[0]):
            return values[0]
        return None

    if len(segments) >= 2 and segments[0] in {"shorts", "live", "embed", "v"}:
        candidate = segments[1]
        if _VIDEO_ID_RE.fullmatch(candidate):
            return candidate

    return None


def sanitize_filename(raw_title: str, extension: str, max_stem_length: int = 100) -> str:
    """Sanitize a media title into a safe ASCII filename with enforced extension."""
    ext_clean = extension.strip().lstrip(".").lower()
    if ext_clean not in {"mp4", "mp3", "jpg"}:
        raise ValidationError("Unsupported file extension.")

    text = unicodedata.normalize("NFKC", raw_title or "")
    # Strip null bytes, control chars, format chars, surrogates, and symbols/emojis (So)
    filtered_chars: list[str] = []
    for ch in text:
        if ch in {"/", "\\", "\x00"}:
            filtered_chars.append(" ")
            continue
        cat = unicodedata.category(ch)
        if cat.startswith("C") or cat == "So":
            continue
        filtered_chars.append(ch)

    cleaned = "".join(filtered_chars)
    cleaned = _SAFE_ASCII_RE.sub(" ", cleaned)
    cleaned = _MULTI_SPACE_RE.sub(" ", cleaned).strip(" ._-")

    # Prevent dot-only or hidden filenames or Windows reserved device names
    if not cleaned or cleaned.upper() in _WINDOWS_RESERVED_NAMES:
        cleaned = "youtube_media"

    stem = cleaned[:max_stem_length].rstrip(" ._-")
    if not stem or stem.upper() in _WINDOWS_RESERVED_NAMES:
        stem = "youtube_media"

    return f"{stem}.{ext_clean}"


def generate_job_id() -> str:
    """Generate a high-entropy URL-safe job identifier."""
    return secrets.token_urlsafe(24)


def validate_video_id(video_id: str) -> str:
    """Validate an 11-character YouTube video identifier."""
    if not isinstance(video_id, str) or not _VIDEO_ID_RE.fullmatch(video_id):
        raise ValidationError("Invalid YouTube video identifier.")
    return video_id


def validate_job_id(job_id: str) -> str:
    """Validate job_id strictly so it can never perform path traversal."""
    if not isinstance(job_id, str) or not _JOB_ID_RE.fullmatch(job_id):
        raise ValidationError("Invalid download job identifier.")
    return job_id


def safe_resolve_in_dir(base_dir: Path, target_path: Path, *, allow_equal: bool = False) -> Path:
    """Verify target_path resolves strictly inside base_dir."""
    resolved_base = base_dir.resolve()
    resolved_target = target_path.resolve()
    if not resolved_target.is_relative_to(resolved_base):
        raise ValidationError("Path traversal attempt blocked.")
    if not allow_equal and resolved_target == resolved_base:
        raise ValidationError("Target path cannot equal base directory.")
    return resolved_target


class PinSessionManager:
    """Signs and verifies HttpOnly session cookies when APP_ACCESS_PIN is configured."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._serializer = URLSafeTimedSerializer(
            secret_key=settings.session_secret,
            salt="ytgrab-pin-auth-v1",
        )

    @property
    def enabled(self) -> bool:
        return self._settings.pin_enabled

    def _pin_fingerprint(self) -> str:
        pin = self._settings.app_access_pin or ""
        return hmac.new(
            self._settings.session_secret.encode("utf-8"),
            pin.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()[:24]

    def verify_pin(self, candidate_pin: str) -> bool:
        if not self._settings.app_access_pin:
            return True
        if not isinstance(candidate_pin, str):
            return False
        return hmac.compare_digest(
            candidate_pin.encode("utf-8"),
            self._settings.app_access_pin.encode("utf-8"),
        )

    def create_token(self) -> str:
        payload = {"v": 1, "fp": self._pin_fingerprint()}
        return self._serializer.dumps(payload)

    def is_request_authenticated(self, request: Request) -> bool:
        if not self.enabled:
            return True
        token = request.cookies.get(self._settings.cookie_name)
        if not token:
            return False
        try:
            data = self._serializer.loads(token, max_age=self._settings.session_ttl_seconds)
        except (BadSignature, SignatureExpired):
            return False
        if not isinstance(data, dict):
            return False
        fp = data.get("fp")
        if not isinstance(fp, str):
            return False
        return hmac.compare_digest(fp, self._pin_fingerprint())


class SlidingWindowRateLimiter:
    """Bounded-memory per-IP sliding-window rate limiter."""

    def __init__(self, window_seconds: int = 60, max_tracked_keys: int = 10_000) -> None:
        self._window = float(window_seconds)
        self._max_keys = max_tracked_keys
        self._buckets: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def check(self, bucket_key: str, limit: int) -> tuple[bool, int]:
        """Record a request if under limit; return (allowed, retry_after_seconds)."""
        now = time.monotonic()
        cutoff = now - self._window

        with self._lock:
            if len(self._buckets) >= self._max_keys and bucket_key not in self._buckets:
                self._prune_stale_locked(cutoff)

            timestamps = self._buckets.get(bucket_key)
            if timestamps is None:
                timestamps = deque()
                self._buckets[bucket_key] = timestamps

            while timestamps and timestamps[0] <= cutoff:
                timestamps.popleft()

            if len(timestamps) >= limit:
                oldest = timestamps[0]
                retry_after = max(1, int(self._window - (now - oldest)) + 1)
                return False, retry_after

            timestamps.append(now)
            return True, 0

    def _prune_stale_locked(self, cutoff: float) -> None:
        stale_keys = [
            key
            for key, queue in self._buckets.items()
            if not queue or queue[-1] <= cutoff
        ]
        for key in stale_keys:
            del self._buckets[key]

        # Hard cap safeguard if still above capacity under flood
        if len(self._buckets) >= self._max_keys:
            excess = len(self._buckets) - (self._max_keys // 2)
            for key in list(self._buckets.keys())[:excess]:
                del self._buckets[key]


def get_client_ip(request: Request) -> str:
    """Resolve client IP from FastAPI/Uvicorn proxy-aware client tuple."""
    if request.client and request.client.host:
        return request.client.host
    return "unknown"
