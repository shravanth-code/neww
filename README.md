# YTGrab — Security-Hardened YouTube Downloader PWA

A mobile-first, installable Progressive Web App (PWA) powered by **FastAPI**, **yt-dlp**, **ffmpeg**, and **Tailwind CSS** to download single YouTube videos (**4K/2K/1080p/720p/480p MP4**), **320 kbps MP3 audio** (with embedded metadata & cover art), and **HD JPG thumbnails**.

---

## Security & Architecture Highlights

- **Strict URL Allowlist & Single-Video Enforcement:** Only `youtube.com`, `www.youtube.com`, `m.youtube.com`, and `youtu.be` video/Short links are accepted via `urllib.parse`. Playlists are stripped and blocked (`noplaylist: True`).
- **Safe Media Execution:** Uses the `yt-dlp` Python API directly (`shell=True` is never used) with TLS certificate verification enforced (`nocheckcertificate: False`).
- **Optional Private PIN Lock (`APP_ACCESS_PIN`):** Protects your hosted deployment behind a lock screen backed by `HttpOnly`, `Secure`, `SameSite=Strict` signed session cookies (`itsdangerous`) and login rate limiting.
- **Abuse & Resource Protection:** Per-IP sliding-window rate limiting (`10 req/min` default on `/api/info` and `/api/download`), concurrency cap (`MAX_CONCURRENT_DOWNLOADS`), max file size cap (`MAX_FILESIZE_MB`), and strict per-job temporary directory isolation with automatic deletion right after download (plus a 30-minute background reaper).
- **Hardened Security Headers:** `Strict-Transport-Security`, strict zero-inline `Content-Security-Policy`, `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, and `Referrer-Policy: no-referrer`.

---

## Environment Variables

Copy `.env.example` to `.env` for local configuration, or set these variables in your cloud provider dashboard:

| Variable | Default | Description |
|---|---|---|
| `APP_ACCESS_PIN` | *(unset)* | Optional access PIN. When set, unlocks UI only after PIN verification. |
| `SESSION_SECRET` | *(random at boot)* | Secret key for signing session cookies. Set a long random string in production. |
| `COOKIE_SECURE` | `true` | Keep `true` for HTTPS & `http://localhost`. Set `false` only for plain HTTP `127.0.0.1` testing. |
| `MAX_CONCURRENT_DOWNLOADS` | `3` | Maximum concurrent `yt-dlp` / `ffmpeg` jobs. |
| `MAX_FILESIZE_MB` | `1500` | Maximum allowed download size per file (MB). |
| `RATE_LIMIT_PER_MINUTE` | `10` | Max requests/minute per IP on `/api/info` and `/api/download`. |
| `TEMP_TTL_MINUTES` | `30` | Max age before orphaned temporary job directories are deleted. |
| `PROXY_HEADERS` | `true` | Respect reverse proxy `X-Forwarded-*` headers. |
| `FORWARDED_ALLOW_IPS` | `*` | Trusted proxy IPs passed to Uvicorn. |

---

## Running Locally

### Prerequisites
- **Python 3.11+**
- **ffmpeg** installed on your PATH (or `static-ffmpeg` in `.venv`)
- **Node.js 20+** (only needed if editing `static/css/input.css` to rebuild Tailwind CSS; `static/css/app.css` is pre-compiled)

### Quick Start

```bash
# 1. Create and activate virtual environment
python -m venv .venv
# Windows PowerShell:
.\.venv\Scripts\Activate.ps1
# macOS / Linux:
# source .venv/bin/activate

# 2. Install Python dependencies
pip install -r requirements.txt

# 3. Start the server (use localhost so browser Secure cookies work locally)
uvicorn app.main:app --host 127.0.0.1 --port 8000 --proxy-headers
```

Open **http://localhost:8000** in your browser.

To run the test suite and checks:

```bash
ruff check app tests
mypy app
pytest -v
```

---

## Push to GitHub (Beginner Guide)

1. Create a new **empty** repository on [GitHub](https://github.com/new) (e.g. `ytgrab-pwa`). Do not add a README or `.gitignore` on GitHub since they already exist here.
2. Open your terminal inside this project folder and run:

```bash
git init
git add .
git commit -m "Initial YTGrab PWA release"
git branch -M main
git remote add origin https://github.com/YOUR_USERNAME/ytgrab-pwa.git
git push -u origin main
```

---

## Deploy Live with Automatic HTTPS

### Option A: Deploy on Render

1. Log in to [Render](https://dashboard.render.com/) and click **New + → Web Service**.
2. Connect your GitHub account and select your `ytgrab-pwa` repository.
3. Configure the service:
   - **Language / Runtime:** `Docker` (Render automatically detects the included `Dockerfile`).
   - **Health Check Path:** `/api/health`
4. Scroll to **Environment Variables** and add:
   - `APP_ACCESS_PIN`: choose a private PIN (recommended so strangers cannot abuse your server).
   - `SESSION_SECRET`: generate a random secret (`python -c "import secrets; print(secrets.token_hex(32))"`).
5. Click **Create Web Service**. Render builds the Docker image (`Python + ffmpeg + Deno + yt-dlp`) and provisions automatic **HTTPS** at `https://your-app.onrender.com`.

### Option B: Deploy on Railway

1. Log in to [Railway](https://railway.app/) and click **New Project → Deploy from GitHub repo**.
2. Select your `ytgrab-pwa` repository. Railway automatically detects the `Dockerfile`.
3. Open the service **Variables** tab and add:
   - `APP_ACCESS_PIN`: your private PIN.
   - `SESSION_SECRET`: a random 64-char hex string.
4. Open the **Settings → Networking** tab and click **Generate Domain** to get an automatic **HTTPS** URL (`https://your-app.up.railway.app`).

---

## Install on Your Phone (PWA)

- **iPhone / iPad (Safari):** Open your deployed `https://...` URL → tap the **Share** icon → tap **Add to Home Screen**.
- **Android (Chrome):** Open your deployed `https://...` URL → tap the **⋮ Menu** → tap **Install app** (or **Add to Home screen**).
