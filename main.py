import asyncio
import hashlib
import hmac
import json
import os
import re
import secrets
import time
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any, Deque, Dict, List, Optional
from urllib.parse import quote, urlparse

import httpx
import yt_dlp
from fastapi import Cookie, FastAPI, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel

ALLOWED_ORIGIN = "https://itsmuttakinofficial.pages.dev"
ALLOWED_HOST = "itsmuttakinofficial.pages.dev"
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")
SESSION_SECRET = os.getenv("SESSION_SECRET", secrets.token_hex(32))
LOG_FILE = os.getenv("LOG_FILE", "/tmp/ffx_download_logs.json")
MAX_LOGS = 300

app = FastAPI(title="FFX Universal Video Downloader API", version="2.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=[ALLOWED_ORIGIN],
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)

TASKS: Dict[str, Dict[str, Any]] = {}
URL_HEADERS: Dict[str, Dict[str, str]] = {}
LOGS: Deque[Dict[str, Any]] = deque(maxlen=MAX_LOGS)
TASK_TTL_SECONDS = 1800  # 30 minutes

executor = ThreadPoolExecutor(max_workers=4)


class AddTaskRequest(BaseModel):
    url: str


class AdminLoginRequest(BaseModel):
    password: str


def _load_logs() -> None:
    if not os.path.isfile(LOG_FILE):
        return
    try:
        with open(LOG_FILE, "r", encoding="utf-8") as f:
            items = json.load(f)
        if isinstance(items, list):
            for item in items[-MAX_LOGS:]:
                LOGS.append(item)
    except Exception:
        pass


def _save_logs() -> None:
    try:
        with open(LOG_FILE, "w", encoding="utf-8") as f:
            json.dump(list(LOGS), f, ensure_ascii=False)
    except Exception:
        pass


_load_logs()


def _upsert_log(task_id: str, **fields: Any) -> None:
    for entry in LOGS:
        if entry.get("task_id") == task_id:
            entry.update(fields)
            entry["updated_at"] = datetime.now(timezone.utc).isoformat()
            _save_logs()
            return
    new_entry = {
        "task_id": task_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "updated_at": datetime.now(timezone.utc).isoformat(),
        **fields,
    }
    LOGS.appendleft(new_entry)
    _save_logs()


def _is_allowed_origin(request: Request) -> bool:
    origin = (request.headers.get("origin") or "").strip()
    referer = (request.headers.get("referer") or "").strip()

    for candidate in (origin, referer):
        if not candidate:
            continue
        parsed = urlparse(candidate)
        if parsed.scheme == "https" and (parsed.hostname or "").lower() == ALLOWED_HOST:
            return True
    return False


def _require_allowed_origin(request: Request) -> None:
    if not _is_allowed_origin(request):
        raise HTTPException(
            status_code=403,
            detail=f"Forbidden: requests are only allowed from {ALLOWED_ORIGIN}",
        )


def _sign_session(value: str) -> str:
    sig = hmac.new(SESSION_SECRET.encode("utf-8"), value.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{value}.{sig}"


def _verify_session(token: Optional[str]) -> bool:
    if not token or "." not in token:
        return False
    value, sig = token.rsplit(".", 1)
    expected = hmac.new(SESSION_SECRET.encode("utf-8"), value.encode("utf-8"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, expected)


def _get_client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def sanitize_filename(name: str, fallback: str = "media") -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\r\n]+', "_", (name or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    return cleaned[:120] or fallback


def cleanup_old_tasks() -> None:
    now = time.time()
    expired = [tid for tid, t in TASKS.items() if now - t.get("created_at", now) > TASK_TTL_SECONDS]
    for tid in expired:
        TASKS.pop(tid, None)


def _extract_entry_media(entry: Dict[str, Any], default_title: str) -> Dict[str, Any]:
    title = sanitize_filename(entry.get("title") or default_title, "video")
    ext = entry.get("ext") or "mp4"
    thumbnail = entry.get("thumbnail")
    http_headers = entry.get("http_headers") or {}

    formats = entry.get("formats") or []
    files: List[Dict[str, str]] = []
    direct_link: Optional[str] = None

    progressive = [
        f for f in formats
        if f.get("url")
        and f.get("vcodec") not in (None, "none")
        and f.get("acodec") not in (None, "none")
    ]
    progressive.sort(
        key=lambda f: (
            1 if f.get("ext") == "mp4" else 0,
            f.get("height") or 0,
            f.get("tbr") or 0,
        ),
        reverse=True,
    )

    if progressive:
        best = progressive[0]
        direct_link = best["url"]
        URL_HEADERS[direct_link] = best.get("http_headers") or http_headers
        best_ext = best.get("ext") or "mp4"
        height = best.get("height")
        q_label = f"{height}p" if height else "HD"
        files.append({
            "name": f"{title} ({q_label}).{best_ext}",
            "link": direct_link,
        })
        for alt in progressive[1:]:
            if alt.get("height") and alt.get("height") != height and alt["url"] != direct_link:
                URL_HEADERS[alt["url"]] = alt.get("http_headers") or http_headers
                files.append({
                    "name": f"{title} ({alt['height']}p).{alt.get('ext') or 'mp4'}",
                    "link": alt["url"],
                })
                break
    elif entry.get("url"):
        direct_link = entry["url"]
        URL_HEADERS[direct_link] = http_headers
        files.append({
            "name": f"{title}.{ext}",
            "link": direct_link,
        })

    audio_only = [
        f for f in formats
        if f.get("url")
        and f.get("vcodec") in (None, "none")
        and f.get("acodec") not in (None, "none")
    ]
    audio_only.sort(
        key=lambda f: (1 if f.get("ext") in ("m4a", "mp3") else 0, f.get("abr") or 0),
        reverse=True,
    )
    if audio_only:
        best_audio = audio_only[0]
        a_url = best_audio["url"]
        URL_HEADERS[a_url] = best_audio.get("http_headers") or http_headers
        a_ext = best_audio.get("ext") or "m4a"
        files.append({
            "name": f"{title} (Audio).{a_ext}",
            "link": a_url,
        })

    return {
        "title": entry.get("title") or default_title,
        "platform": entry.get("extractor_key") or entry.get("extractor") or "Unknown",
        "thumbnail": thumbnail,
        "direct_link": direct_link,
        "files": files,
    }


def extract_media_sync(url: str) -> Dict[str, Any]:
    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "extract_flat": False,
        "nocheckcertificate": True,
        "geo_bypass": True,
        "extractor_args": {
            "youtube": {
                "player_client": ["android", "ios", "tv_embedded", "web"],
            }
        },
    }

    cookies_path = os.getenv("YTDLP_COOKIES_FILE")
    if cookies_path and os.path.isfile(cookies_path):
        ydl_opts["cookiefile"] = cookies_path

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=False)

    if not info:
        raise ValueError("Could not extract media from this URL.")

    if "entries" in info and info["entries"]:
        entries = [e for e in info["entries"] if e]
        all_files: List[Dict[str, str]] = []
        thumbnail = info.get("thumbnail")
        direct_link = None
        base_title = info.get("title") or "media"
        platform = info.get("extractor_key") or info.get("extractor") or "Unknown"

        for idx, entry in enumerate(entries[:20], start=1):
            parsed = _extract_entry_media(entry, f"{base_title}_{idx}")
            if not thumbnail and parsed["thumbnail"]:
                thumbnail = parsed["thumbnail"]
            if not direct_link and parsed["direct_link"]:
                direct_link = parsed["direct_link"]
            all_files.extend(parsed["files"])

        return {
            "title": base_title,
            "platform": platform,
            "thumbnail": thumbnail,
            "direct_link": direct_link,
            "files": all_files,
        }

    return _extract_entry_media(info, info.get("title") or "video")


async def process_task(task_id: str, url: str) -> None:
    task = TASKS.get(task_id)
    if not task:
        return

    task["status"] = "processing"
    _upsert_log(task_id, status="processing")
    loop = asyncio.get_running_loop()
    try:
        result = await loop.run_in_executor(executor, extract_media_sync, url)
        task["status"] = "completed"
        task["thumbnail"] = result.get("thumbnail")
        task["direct_link"] = result.get("direct_link")
        task["files"] = result.get("files", [])
        _upsert_log(
            task_id,
            status="completed",
            title=result.get("title") or "Unknown",
            platform=result.get("platform") or "Unknown",
            file_count=len(task["files"]),
            error=None,
        )
    except Exception as exc:
        err_msg = str(exc) or "Extraction failed."
        task["status"] = "failed"
        task["error"] = err_msg
        _upsert_log(task_id, status="failed", error=err_msg[:300])


@app.get("/")
@app.get("/health")
async def health() -> Dict[str, Any]:
    return {"status": "ok", "service": "FFX Video Downloader API"}


@app.get("/api/server_status")
async def server_status(request: Request) -> Dict[str, Any]:
    _require_allowed_origin(request)
    return {"online": True}


@app.post("/api/add")
async def add_task(request: Request, payload: AddTaskRequest) -> Dict[str, str]:
    _require_allowed_origin(request)
    cleanup_old_tasks()
    url = (payload.url or "").strip()
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise HTTPException(status_code=400, detail="Invalid URL. Please provide a valid http/https link.")

    task_id = uuid.uuid4().hex
    pending_count = sum(1 for t in TASKS.values() if t.get("status") in ("pending", "processing"))
    client_ip = _get_client_ip(request)
    user_agent = (request.headers.get("user-agent") or "")[:140]

    TASKS[task_id] = {
        "task_id": task_id,
        "url": url,
        "status": "pending",
        "queue_position": pending_count + 1,
        "created_at": time.time(),
    }

    _upsert_log(
        task_id,
        url=url,
        status="pending",
        title="Extracting...",
        platform=parsed.netloc,
        client_ip=client_ip,
        user_agent=user_agent,
        file_count=0,
        error=None,
    )

    asyncio.create_task(process_task(task_id, url))
    return {"task_id": task_id}


@app.get("/api/status/{task_id}")
async def task_status(request: Request, task_id: str) -> JSONResponse:
    _require_allowed_origin(request)
    task = TASKS.get(task_id)
    if not task:
        return JSONResponse(status_code=404, content={"status": "failed", "error": "Task not found or expired."})

    response: Dict[str, Any] = {"status": task["status"]}
    if task["status"] == "pending":
        response["queue_position"] = task.get("queue_position", 1)
    elif task["status"] == "completed":
        response["thumbnail"] = task.get("thumbnail")
        response["direct_link"] = task.get("direct_link")
        response["files"] = task.get("files", [])
    elif task["status"] == "failed":
        response["error"] = task.get("error", "Processing failed on server.")

    return JSONResponse(content=response)


@app.get("/api/proxy_download")
async def proxy_download(
    request: Request,
    url: str = Query(..., description="Target media URL"),
    name: str = Query("download.mp4", description="Download filename"),
):
    if not _is_allowed_origin(request) and url not in URL_HEADERS:
        raise HTTPException(
            status_code=403,
            detail=f"Forbidden: requests are only allowed from {ALLOWED_ORIGIN}",
        )
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise HTTPException(status_code=400, detail="Invalid media URL.")

    safe_name = sanitize_filename(name, "download.mp4")
    headers = dict(URL_HEADERS.get(url, {}))
    headers.setdefault(
        "User-Agent",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    )

    range_header = request.headers.get("range")
    if range_header:
        headers["Range"] = range_header

    client = httpx.AsyncClient(follow_redirects=True, timeout=httpx.Timeout(60.0, read=300.0))
    req = client.build_request("GET", url, headers=headers)
    resp = await client.send(req, stream=True)

    if resp.status_code >= 400:
        await resp.aclose()
        await client.aclose()
        raise HTTPException(status_code=resp.status_code, detail="Upstream media server rejected the request.")

    out_headers = {
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(safe_name)}",
        "Cache-Control": "no-store",
    }
    for h in ("content-type", "content-length", "content-range", "accept-ranges"):
        if h in resp.headers:
            out_headers[h.title()] = resp.headers[h]

    async def stream_body():
        try:
            async for chunk in resp.aiter_bytes(chunk_size=65536):
                yield chunk
        finally:
            await resp.aclose()
            await client.aclose()

    return StreamingResponse(
        stream_body(),
        status_code=resp.status_code,
        headers=out_headers,
        media_type=resp.headers.get("content-type", "application/octet-stream"),
    )


# ═══════════════════════════════════════════════════════════
# ADMIN PANEL (/ad)
# ═══════════════════════════════════════════════════════════

ADMIN_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>FFX Admin Panel</title>
  <style>
    :root {
      --bg: #080b12;
      --card: #101624;
      --border: #1e293b;
      --accent: #38bdf8;
      --ok: #22c55e;
      --warn: #f59e0b;
      --err: #ef4444;
      --text: #e2e8f0;
      --muted: #94a3b8;
    }
    * { box-sizing: border-box; margin: 0; padding: 0; font-family: system-ui, -apple-system, sans-serif; }
    body { background: var(--bg); color: var(--text); min-height: 100vh; padding: 20px; }
    .container { max-width: 1100px; margin: 0 auto; }
    .login-box { max-width: 380px; margin: 10vh auto; background: var(--card); border: 1px solid var(--border); border-radius: 14px; padding: 28px; }
    h1 { font-size: 20px; margin-bottom: 6px; }
    .sub { font-size: 13px; color: var(--muted); margin-bottom: 18px; }
    input { width: 100%; padding: 11px 13px; border-radius: 8px; border: 1px solid var(--border); background: #0b101b; color: var(--text); margin-bottom: 12px; outline: none; }
    input:focus { border-color: var(--accent); }
    button { padding: 10px 16px; border-radius: 8px; border: none; background: var(--accent); color: #05111a; font-weight: 700; cursor: pointer; }
    button.secondary { background: #1e293b; color: var(--text); }
    button.danger { background: #7f1d1d; color: #fecaca; }
    .err-msg { color: var(--err); font-size: 13px; margin-top: 8px; min-height: 18px; }
    .topbar { display: flex; flex-wrap: wrap; gap: 12px; justify-content: space-between; align-items: center; margin-bottom: 18px; }
    .actions { display: flex; gap: 8px; flex-wrap: wrap; }
    .stats { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 12px; margin-bottom: 18px; }
    .stat { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 14px; }
    .stat-label { font-size: 12px; color: var(--muted); }
    .stat-val { font-size: 24px; font-weight: 800; margin-top: 4px; }
    .table-wrap { background: var(--card); border: 1px solid var(--border); border-radius: 12px; overflow-x: auto; }
    table { width: 100%; border-collapse: collapse; font-size: 13px; }
    th, td { padding: 11px 12px; text-align: left; border-bottom: 1px solid var(--border); vertical-align: top; }
    th { color: var(--muted); font-weight: 600; background: #0d1320; }
    .badge { display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 11px; font-weight: 700; text-transform: uppercase; }
    .completed { background: rgba(34,197,94,.15); color: var(--ok); }
    .failed { background: rgba(239,68,68,.15); color: var(--err); }
    .processing, .pending { background: rgba(245,158,11,.15); color: var(--warn); }
    .url-cell { max-width: 280px; word-break: break-all; color: var(--accent); }
    .title-cell { max-width: 240px; word-break: break-word; }
    .muted { color: var(--muted); font-size: 12px; }
  </style>
</head>
<body>
  <div class="container">
    <div id="login-view" class="login-box" style="display:none;">
      <h1>FFX Admin Panel</h1>
      <p class="sub">Enter admin password to view download logs.</p>
      <input type="password" id="pw" placeholder="Admin password" onkeydown="if(event.key==='Enter')login()">
      <button style="width:100%;" onclick="login()">Sign In</button>
      <div class="err-msg" id="login-err"></div>
    </div>

    <div id="dash-view" style="display:none;">
      <div class="topbar">
        <div>
          <h1>FFX Download Logs</h1>
          <div class="sub" style="margin:0;">Allowed Origin: https://itsmuttakinofficial.pages.dev</div>
        </div>
        <div class="actions">
          <input type="text" id="search" placeholder="Search URL, title, IP..." oninput="renderLogs()" style="width:220px;margin:0;">
          <button class="secondary" onclick="loadLogs()">Refresh</button>
          <button class="danger" onclick="clearLogs()">Clear Logs</button>
          <button class="secondary" onclick="logout()">Logout</button>
        </div>
      </div>

      <div class="stats">
        <div class="stat"><div class="stat-label">Total Requests</div><div class="stat-val" id="s-total">0</div></div>
        <div class="stat"><div class="stat-label">Completed</div><div class="stat-val" style="color:var(--ok)" id="s-ok">0</div></div>
        <div class="stat"><div class="stat-label">Failed</div><div class="stat-val" style="color:var(--err)" id="s-fail">0</div></div>
        <div class="stat"><div class="stat-label">Active</div><div class="stat-val" style="color:var(--warn)" id="s-act">0</div></div>
      </div>

      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>Time (UTC)</th>
              <th>Status</th>
              <th>Platform</th>
              <th>Title / Files</th>
              <th>URL</th>
              <th>Client IP</th>
            </tr>
          </thead>
          <tbody id="logs-body"></tbody>
        </table>
      </div>
    </div>
  </div>

  <script>
    let allLogs = [];

    async function checkAuthAndLoad() {
      const res = await fetch('/ad/logs');
      if (res.status === 401) {
        document.getElementById('login-view').style.display = 'block';
        document.getElementById('dash-view').style.display = 'none';
      } else if (res.ok) {
        document.getElementById('login-view').style.display = 'none';
        document.getElementById('dash-view').style.display = 'block';
        const data = await res.json();
        allLogs = data.logs || [];
        renderLogs();
      }
    }

    async function login() {
      const pw = document.getElementById('pw').value;
      const err = document.getElementById('login-err');
      err.textContent = '';
      const res = await fetch('/ad/login', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ password: pw })
      });
      if (res.ok) {
        checkAuthAndLoad();
      } else {
        const d = await res.json().catch(() => ({}));
        err.textContent = d.detail || 'Invalid password';
      }
    }

    async function logout() {
      await fetch('/ad/logout', { method: 'POST' });
      checkAuthAndLoad();
    }

    async function loadLogs() {
      const res = await fetch('/ad/logs');
      if (res.status === 401) return checkAuthAndLoad();
      const data = await res.json();
      allLogs = data.logs || [];
      renderLogs();
    }

    async function clearLogs() {
      if (!confirm('Clear all logs?')) return;
      await fetch('/ad/logs', { method: 'DELETE' });
      loadLogs();
    }

    function esc(s) {
      return String(s || '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
    }

    function renderLogs() {
      const q = (document.getElementById('search').value || '').toLowerCase();
      const filtered = allLogs.filter(l =>
        !q ||
        (l.url || '').toLowerCase().includes(q) ||
        (l.title || '').toLowerCase().includes(q) ||
        (l.platform || '').toLowerCase().includes(q) ||
        (l.client_ip || '').toLowerCase().includes(q)
      );

      document.getElementById('s-total').textContent = allLogs.length;
      document.getElementById('s-ok').textContent = allLogs.filter(l => l.status === 'completed').length;
      document.getElementById('s-fail').textContent = allLogs.filter(l => l.status === 'failed').length;
      document.getElementById('s-act').textContent = allLogs.filter(l => l.status === 'pending' || l.status === 'processing').length;

      const body = document.getElementById('logs-body');
      if (!filtered.length) {
        body.innerHTML = '<tr><td colspan="6" class="muted" style="text-align:center;padding:24px;">No logs found.</td></tr>';
        return;
      }

      body.innerHTML = filtered.map(l => {
        const t = (l.created_at || '').replace('T', ' ').slice(0, 19);
        const st = esc(l.status || 'unknown');
        const info = l.error
          ? `<div class="muted" style="color:var(--err);margin-top:4px;">${esc(l.error)}</div>`
          : `<div class="muted">${l.file_count || 0} file(s)</div>`;
        return `
          <tr>
            <td class="muted">${esc(t)}</td>
            <td><span class="badge ${st}">${st}</span></td>
            <td>${esc(l.platform || '-')}</td>
            <td class="title-cell"><div>${esc(l.title || '-')}</div>${info}</td>
            <td class="url-cell"><a href="${esc(l.url)}" target="_blank" style="color:inherit;">${esc(l.url)}</a></td>
            <td class="muted">${esc(l.client_ip || '-')}</td>
          </tr>
        `;
      }).join('');
    }

    checkAuthAndLoad();
  </script>
</body>
</html>
"""


@app.get("/ad", response_class=HTMLResponse)
async def admin_page() -> HTMLResponse:
    return HTMLResponse(content=ADMIN_HTML)


@app.post("/ad/login")
async def admin_login(payload: AdminLoginRequest, response: Response) -> Dict[str, bool]:
    if not ADMIN_PASSWORD:
        raise HTTPException(status_code=500, detail="ADMIN_PASSWORD environment variable is not set on server.")
    if not hmac.compare_digest(payload.password, ADMIN_PASSWORD):
        raise HTTPException(status_code=401, detail="Wrong password.")

    token = _sign_session(f"admin:{int(time.time())}")
    response.set_cookie(
        key="ffx_admin_session",
        value=token,
        httponly=True,
        samesite="lax",
        max_age=86400,
    )
    return {"ok": True}


@app.post("/ad/logout")
async def admin_logout(response: Response) -> Dict[str, bool]:
    response.delete_cookie("ffx_admin_session")
    return {"ok": True}


@app.get("/ad/logs")
async def admin_logs(ffx_admin_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    if not _verify_session(ffx_admin_session):
        raise HTTPException(status_code=401, detail="Unauthorized")
    return {"logs": list(LOGS)}


@app.delete("/ad/logs")
async def admin_clear_logs(ffx_admin_session: Optional[str] = Cookie(default=None)) -> Dict[str, bool]:
    if not _verify_session(ffx_admin_session):
        raise HTTPException(status_code=401, detail="Unauthorized")
    LOGS.clear()
    _save_logs()
    return {"ok": True}
