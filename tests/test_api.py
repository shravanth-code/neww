"""FastAPI integration tests covering security headers, PIN auth, rate limits, SSE, cleanup."""

from __future__ import annotations

import json
import time
from pathlib import Path

from app.config import Settings
from app.downloader import DownloadJob, VideoInfo
from app.main import create_app
from fastapi.testclient import TestClient


def _make_settings(tmp_path: Path, *, pin: str | None = None, rate_limit: int = 10) -> Settings:
    return Settings(
        app_access_pin=pin,
        session_secret="integration-test-secret-0123456789abcdef",
        cookie_secure=True,
        rate_limit_per_minute=rate_limit,
        auth_rate_limit_per_minute=3,
        max_concurrent_downloads=2,
        download_tmp_dir=tmp_path,
    )


def test_security_headers_and_health(tmp_path: Path) -> None:
    app = create_app(_make_settings(tmp_path))
    with TestClient(app, base_url="https://testserver") as client:
        resp = client.get("/api/health")
        assert resp.status_code == 200
        assert resp.json()["status"] == "ok"
        assert resp.headers["strict-transport-security"] == "max-age=31536000; includeSubDomains"
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert resp.headers["x-frame-options"] == "DENY"
        assert resp.headers["referrer-policy"] == "no-referrer"
        csp = resp.headers["content-security-policy"]
        assert "script-src 'self'" in csp
        assert "style-src 'self'" in csp
        assert "img-src 'self' data:" in csp
        assert "'unsafe-inline'" not in csp


def test_pin_lock_cookie_and_lockout(tmp_path: Path) -> None:
    app = create_app(_make_settings(tmp_path, pin="2468"))
    with TestClient(app, base_url="https://testserver") as client:
        status_resp = client.get("/api/auth/status")
        assert status_resp.status_code == 200
        assert status_resp.json() == {"pin_required": True, "authenticated": False}

        # Protected routes reject unauthenticated access
        info_resp = client.post(
            "/api/info", json={"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"}
        )
        assert info_resp.status_code == 401

        # Wrong PIN fails & triggers rate limit after 3 attempts
        assert client.post("/api/auth/login", json={"pin": "1111"}).status_code == 401
        assert client.post("/api/auth/login", json={"pin": "2222"}).status_code == 401
        assert client.post("/api/auth/login", json={"pin": "3333"}).status_code == 401
        assert client.post("/api/auth/login", json={"pin": "2468"}).status_code == 429

    # Fresh app instance checks valid PIN sets HttpOnly, Secure, SameSite=Strict cookie
    app2 = create_app(_make_settings(tmp_path, pin="2468"))
    with TestClient(app2, base_url="https://testserver") as client2:
        login_resp = client2.post("/api/auth/login", json={"pin": "2468"})
        assert login_resp.status_code == 200
        set_cookie = login_resp.headers["set-cookie"]
        assert "HttpOnly" in set_cookie
        assert "Secure" in set_cookie
        assert "SameSite=strict" in set_cookie or "SameSite=Strict" in set_cookie

        assert client2.get("/api/auth/status").json() == {
            "pin_required": True,
            "authenticated": True,
        }


def test_invalid_url_and_rate_limit(tmp_path: Path) -> None:
    app = create_app(_make_settings(tmp_path, rate_limit=2))
    with TestClient(app, base_url="https://testserver") as client:
        r1 = client.post("/api/info", json={"url": "https://evil.example.com/watch?v=123"})
        assert r1.status_code == 400
        r2 = client.post("/api/info", json={"url": "file:///etc/passwd"})
        assert r2.status_code == 400
        # 3rd request within minute hits rate limit
        r3 = client.post("/api/info", json={"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"})
        assert r3.status_code == 429
        assert "Retry-After" in r3.headers


def test_info_download_sse_file_and_cleanup(tmp_path: Path, monkeypatch: object) -> None:
    app = create_app(_make_settings(tmp_path))
    service = app.state.media_service

    async def fake_fetch_info(_validated_url: object) -> VideoInfo:
        return VideoInfo(
            video_id="dQw4w9WgXcQ",
            canonical_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            title="Test Video 🔥 / Safe?",
            channel="Test Channel",
            duration_seconds=212,
            duration_text="3:32",
            thumbnail_url="https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg",
            available_qualities=[1080, 720, 480],
            is_vertical=False,
        )

    def fake_run_sync(job: DownloadJob) -> None:
        job.publish(stage="downloading", percent=50.0, speed_bps=1_000_000.0, eta_seconds=1)
        out_file = job.job_dir / f"{job.video_id}.mp4"
        out_file.write_bytes(b"FAKE_MP4_STREAM")
        job.output_path = out_file
        job.download_filename = "Test Video Safe.mp4"
        job.media_type = "video/mp4"
        job.publish(stage="ready", percent=100.0, message="Ready to save!")

    assert hasattr(monkeypatch, "setattr")
    monkeypatch.setattr(service, "fetch_info", fake_fetch_info)
    monkeypatch.setattr(service, "_run_job_sync", fake_run_sync)

    with TestClient(app, base_url="https://testserver") as client:
        info_resp = client.post(
            "/api/info", json={"url": "https://youtu.be/dQw4w9WgXcQ?list=PLxyz"}
        )
        assert info_resp.status_code == 200
        info_data = info_resp.json()
        assert info_data["available_qualities"] == [1080, 720, 480]
        assert info_data["thumbnail_url"] == "/api/thumb/dQw4w9WgXcQ"

        # Invalid video_id rejected on thumbnail proxy
        assert client.get("/api/thumb/invalid_id").status_code == 400

        dl_resp = client.post(
            "/api/download",
            json={
                "url": "https://youtu.be/dQw4w9WgXcQ",
                "mode": "mp4",
                "quality": "1080",
            },
        )
        assert dl_resp.status_code == 200
        job_id = dl_resp.json()["job_id"]
        token = dl_resp.json()["token"]

        # Wrong token rejected (IDOR guard)
        assert client.get(f"/api/progress/{job_id}?token=wrongtoken123456").status_code == 403
        assert client.get(f"/api/file/{job_id}?token=wrongtoken123456").status_code == 403

        # SSE stream emits ready
        with client.stream("GET", f"/api/progress/{job_id}?token={token}") as sse_resp:
            assert sse_resp.status_code == 200
            events = [
                json.loads(line.removeprefix("data: "))
                for line in sse_resp.iter_lines()
                if line.startswith("data: ")
            ]
        assert events[-1]["stage"] == "ready"
        assert events[-1]["percent"] == 100.0

        job_dir = tmp_path / job_id
        assert job_dir.is_dir()

        # File download streams attachment and triggers automatic temp directory deletion
        file_resp = client.get(f"/api/file/{job_id}?token={token}")
        assert file_resp.status_code == 200
        assert file_resp.content == b"FAKE_MP4_STREAM"
        assert 'attachment; filename="Test Video Safe.mp4"' in file_resp.headers[
            "content-disposition"
        ]

        # BackgroundTask runs immediately after response completes
        time.sleep(0.05)
        assert not job_dir.exists()
        assert client.get(f"/api/file/{job_id}?token={token}").status_code == 404
