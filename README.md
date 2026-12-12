# FFX Universal Video Downloader API (Render Ready)

FastAPI + `yt-dlp` backend for `https://itsmuttakinofficial.pages.dev/`, hosted at `https://all-downloder-api.onrender.com`.

## Features
- **Origin Restricted (`/api/*`)**: Only accepts requests from `https://itsmuttakinofficial.pages.dev`.
- **Admin Panel (`/ad`)**: View download logs (URL, title, platform, status, IP, timestamp) protected by `ADMIN_PASSWORD` environment variable.
- **Health Check (`/health`)**: Returns `{"status": "ok"}`.

## Render Environment Variables
Set these in Render Dashboard -> Service -> **Environment**:
- `ADMIN_PASSWORD`: Your admin panel login password for `/ad`.
- `SESSION_SECRET` (optional): Random secret string for signing admin session cookies.
- `YTDLP_COOKIES_FILE` (optional): Path to a `cookies.txt` file if needed for YouTube/Instagram.
