"""Per-job temp directory creation, immediate deletion, and background TTL reaper."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import shutil
import time
from collections.abc import Callable
from pathlib import Path

from app.security import safe_resolve_in_dir, validate_job_id

logger = logging.getLogger(__name__)


def ensure_base_tmp_dir(base_dir: Path) -> Path:
    """Create and return the resolved root temporary directory."""
    resolved = base_dir.resolve()
    resolved.mkdir(parents=True, exist_ok=True)
    return resolved


def create_job_dir(base_dir: Path, job_id: str) -> Path:
    """Create an isolated temporary directory strictly confined within base_dir."""
    validated_id = validate_job_id(job_id)
    base_resolved = ensure_base_tmp_dir(base_dir)
    job_dir = safe_resolve_in_dir(base_resolved, base_resolved / validated_id)
    job_dir.mkdir(parents=True, exist_ok=True)
    return job_dir


def delete_job_dir(base_dir: Path, job_dir: Path) -> None:
    """Safely delete a job directory if it resides strictly within base_dir."""
    try:
        safe_dir = safe_resolve_in_dir(base_dir, job_dir)
    except ValueError:
        logger.warning("Refused to delete path outside base temp dir: %s", job_dir)
        return

    if safe_dir.exists():
        shutil.rmtree(safe_dir, ignore_errors=True)


def purge_stale_job_dirs(base_dir: Path, max_age_seconds: int) -> int:
    """Delete any leftover job subdirectories older than max_age_seconds."""
    if not base_dir.exists():
        return 0

    resolved_base = base_dir.resolve()
    now = time.time()
    removed = 0

    for entry in list(resolved_base.iterdir()):
        try:
            resolved_entry = safe_resolve_in_dir(resolved_base, entry)
        except ValueError:
            continue

        try:
            stat = resolved_entry.stat()
            age = now - stat.st_mtime
            if age >= max_age_seconds:
                if resolved_entry.is_dir():
                    shutil.rmtree(resolved_entry, ignore_errors=True)
                else:
                    resolved_entry.unlink(missing_ok=True)
                removed += 1
        except OSError:
            continue

    return removed


async def periodic_cleanup_loop(
    base_dir: Path,
    *,
    max_age_minutes: int,
    interval_seconds: int,
    stop_event: asyncio.Event,
    on_prune_jobs: Callable[[int], None] | None = None,
) -> None:
    """Background task removing stale temp directories and expired job metadata."""
    max_age_seconds = max_age_minutes * 60
    while not stop_event.is_set():
        try:
            removed = await asyncio.to_thread(purge_stale_job_dirs, base_dir, max_age_seconds)
            if removed > 0:
                logger.info("Purged %d stale temp job directories", removed)
            if callable(on_prune_jobs):
                on_prune_jobs(max_age_seconds)
        except Exception:
            logger.exception("Error during periodic temp cleanup")

        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(stop_event.wait(), timeout=interval_seconds)
