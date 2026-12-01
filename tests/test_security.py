"""Security unit tests: URL allowlist, sanitization, path confinement, auth, rate limit."""

from __future__ import annotations

from pathlib import Path

import pytest
from app.cleanup import create_job_dir, delete_job_dir, purge_stale_job_dirs
from app.config import Settings
from app.downloader import map_ytdlp_error
from app.security import (
    PinSessionManager,
    SlidingWindowRateLimiter,
    ValidationError,
    safe_resolve_in_dir,
    sanitize_filename,
    validate_and_canonicalize_youtube_url,
    validate_job_id,
)


@pytest.mark.parametrize(
    ("raw_url", "expected_id"),
    [
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "dQw4w9WgXcQ"),
        ("http://youtube.com/watch?v=dQw4w9WgXcQ&list=PL12345&index=2", "dQw4w9WgXcQ"),
        ("https://m.youtube.com/watch?v=jNQXAC9IVRw&t=12s", "jNQXAC9IVRw"),
        ("https://youtu.be/BaW_jenozKc?si=abcdef", "BaW_jenozKc"),
        ("https://www.youtube.com/shorts/aqz-KE-bpKQ", "aqz-KE-bpKQ"),
        ("https://youtube.com/live/5qap5aO4i9A", "5qap5aO4i9A"),
        ("https://www.youtube.com/embed/M7lc1UVf-VE", "M7lc1UVf-VE"),
    ],
)
def test_valid_youtube_urls_canonicalize(raw_url: str, expected_id: str) -> None:
    result = validate_and_canonicalize_youtube_url(raw_url)
    assert result.video_id == expected_id
    assert result.canonical_url == f"https://www.youtube.com/watch?v={expected_id}"


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        "not a url",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "ftp://youtube.com/watch?v=dQw4w9WgXcQ",
        "http://169.254.169.254/latest/meta-data/",
        "https://127.0.0.1/watch?v=dQw4w9WgXcQ",
        "https://evil.com/watch?v=dQw4w9WgXcQ",
        "https://youtube.com.evil.com/watch?v=dQw4w9WgXcQ",
        "https://sub.youtube.com/watch?v=dQw4w9WgXcQ",
        "https://user:pass@youtube.com/watch?v=dQw4w9WgXcQ",
        "https://www.youtube.com:8443/watch?v=dQw4w9WgXcQ",
        "https://www.youtube.com/playlist?list=PL1234567890",
        "https://www.youtube.com/@mkbhd",
        "https://www.youtube.com/watch?v=short",
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ\nhttps://evil.com",
        "https://youtu.be/dQw4w9WgXcQ/extra",
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ" + ("a" * 2050),
    ],
)
def test_invalid_or_ssrf_urls_rejected(bad_url: str) -> None:
    with pytest.raises(ValidationError):
        validate_and_canonicalize_youtube_url(bad_url)


def test_sanitize_filename_strips_dangerous_chars_and_emojis() -> None:
    dirty = "../../etc/passwd\x00🔥🚀 <script>alert(1)</script> | test?.mp4"
    cleaned = sanitize_filename(dirty, "mp4")
    assert "/" not in cleaned
    assert "\\" not in cleaned
    assert "\x00" not in cleaned
    assert "<" not in cleaned
    assert ">" not in cleaned
    assert "?" not in cleaned
    assert "🔥" not in cleaned
    assert cleaned.endswith(".mp4")

    # Reserved Windows device names fallback cleanly
    assert sanitize_filename("CON", "mp3") == "youtube_media.mp3"
    assert sanitize_filename("...", "jpg") == "youtube_media.jpg"
    assert sanitize_filename("🎵🎶🔥", "mp3") == "youtube_media.mp3"


def test_job_id_and_path_traversal_guards(tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        validate_job_id("../escape")
    with pytest.raises(ValidationError):
        validate_job_id("short")
    with pytest.raises(ValidationError):
        validate_job_id("valid_chars_but/slash_inside_12345")

    valid_id = "AbCdEfGhIjKlMnOpQrStUvWx"
    job_dir = create_job_dir(tmp_path, valid_id)
    assert job_dir.is_dir()

    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    with pytest.raises(ValidationError):
        safe_resolve_in_dir(job_dir, outside)

    inside = job_dir / "video.mp4"
    inside.write_bytes(b"mp4")
    assert safe_resolve_in_dir(job_dir, inside) == inside.resolve()

    delete_job_dir(tmp_path, job_dir)
    assert not job_dir.exists()


def test_purge_stale_job_dirs(tmp_path: Path) -> None:
    old_dir = create_job_dir(tmp_path, "OldJobId1234567890123456")
    fresh_dir = create_job_dir(tmp_path, "NewJobId1234567890123456")
    # Backdate old_dir mtime by 35 minutes
    import os
    import time

    past = time.time() - (35 * 60)
    os.utime(old_dir, (past, past))

    removed = purge_stale_job_dirs(tmp_path, max_age_seconds=30 * 60)
    assert removed == 1
    assert not old_dir.exists()
    assert fresh_dir.exists()


def test_rate_limiter_sliding_window() -> None:
    limiter = SlidingWindowRateLimiter(window_seconds=60)
    for _ in range(10):
        allowed, retry = limiter.check("info:1.2.3.4", limit=10)
        assert allowed is True
        assert retry == 0

    blocked, retry_after = limiter.check("info:1.2.3.4", limit=10)
    assert blocked is False
    assert retry_after >= 1

    # Different IP remains independent
    other_allowed, _ = limiter.check("info:5.6.7.8", limit=10)
    assert other_allowed is True


def test_pin_session_manager_validation(tmp_path: Path) -> None:
    settings = Settings(
        app_access_pin="847291",
        session_secret="test-secret-key-with-entropy",
        cookie_secure=True,
        download_tmp_dir=tmp_path,
    )
    mgr = PinSessionManager(settings)
    assert mgr.enabled is True
    assert mgr.verify_pin("847291") is True
    assert mgr.verify_pin("000000") is False
    token = mgr.create_token()
    assert isinstance(token, str) and len(token) > 20


def test_ytdlp_error_mapping() -> None:
    assert "private" in map_ytdlp_error(RuntimeError("Private video"), 1500).message.lower()
    assert "age-restricted" in map_ytdlp_error(
        RuntimeError("Sign in to confirm your age"), 1500
    ).message.lower()
    assert "rate-limited" in map_ytdlp_error(
        RuntimeError("HTTP Error 429: Too Many Requests"), 1500
    ).message.lower()
    size_err = map_ytdlp_error(RuntimeError("File is larger than max-filesize"), 1500)
    assert "1500 MB" in size_err.message
