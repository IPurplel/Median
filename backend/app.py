import asyncio
import hashlib
import json
import os
import re
import shutil
import time
import uuid
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Optional, List, Literal
from urllib.parse import urlparse

import aiohttp
from fastapi import FastAPI, HTTPException, Query, Security, Depends, UploadFile, File, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel, Field, field_validator, model_validator

from backend import follows
from backend import artist_groups
from backend.discography import SiteBusy
from backend.config import settings, validate_settings
from backend.db_models import init_db, get_db, row_to_dict
from backend.logger import app_logger
from backend.metadata_handler import extract_metadata
from backend.queue_manager import (
    enqueue_download, cancel_download, get_download_status, get_queue, _cleanup_tasks
)
from backend.backup_manager import (
    BackupError, add_backup, create_backup, delete_backup, get_backup_list, restore_backup
)
from backend.scheduler import start_scheduler
from backend.utils.edits import apply_edits
from backend.utils.validators import validate_url, is_valid_uuid, validate_bitrate
from backend.utils.file_organizer import format_file_size, format_duration
from backend.utils.ffmpeg_handler import is_ffmpeg_available
from backend.utils.ydl_opts_builder import cookies_file, cover_container
from backend.utils import self_update
from backend.utils.ytdlp_update import available_update

# ── Auth ──────────────────────────────────────────────────────────────────────

_bearer = HTTPBearer(auto_error=False)
_API_TOKEN = os.environ.get("MEDIAN_API_TOKEN", "")


def require_token(creds: HTTPAuthorizationCredentials = Security(_bearer)):
    if not _API_TOKEN:
        return
    if not creds or not secrets.compare_digest(creds.credentials, _API_TOKEN):
        raise HTTPException(401, "Unauthorized")


# ── Upload body cap ───────────────────────────────────────────────────────────
# The cover upload used to read the whole body before checking its size, and
# nginx allowed unlimited bodies, so a multi-GB POST was fully ingested before
# being rejected (SEC-003). FastAPI parses multipart forms before the handler
# runs, so the cap has to sit below it: reject on Content-Length up front, and
# count streamed bytes for chunked bodies that don't declare one.

_UPLOAD_PATHS = ('/api/cover/upload',)
# Multipart framing (boundaries, part headers) on top of the file itself.
_MULTIPART_OVERHEAD = 64 * 1024


class _UploadSizeLimit:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get('type') != 'http' or scope.get('method') != 'POST' \
                or scope.get('path') not in _UPLOAD_PATHS:
            return await self.app(scope, receive, send)

        limit = settings.max_upload_size_bytes + _MULTIPART_OVERHEAD
        declared = dict(scope.get('headers') or []).get(b'content-length')
        if declared is not None:
            try:
                too_big = int(declared) > limit
            except ValueError:
                too_big = False
            if too_big:
                response = JSONResponse(
                    {'detail': f'Image must be under {settings.MAX_UPLOAD_SIZE_MB} MB'},
                    status_code=413,
                )
                return await response(scope, receive, send)

        received = 0

        async def limited_receive():
            nonlocal received
            message = await receive()
            if message.get('type') == 'http.request':
                received += len(message.get('body', b''))
                if received > limit:
                    # FastAPI re-raises HTTPException from body parsing as-is.
                    raise HTTPException(
                        413, f'Image must be under {settings.MAX_UPLOAD_SIZE_MB} MB'
                    )
            return message

        return await self.app(scope, limited_receive, send)


# ── Rate limiting ─────────────────────────────────────────────────────────────

_rl_store: dict[str, list] = {}
_RL_LIMIT = 60
_RL_WINDOW = 60


def _rate_check(ip: str, limit: int = _RL_LIMIT, window: int = _RL_WINDOW) -> bool:
    now = time.time()
    # Evict IPs with no recent activity so the store doesn't grow unboundedly
    if len(_rl_store) > 1000:
        stale = [k for k, ts in _rl_store.items() if not ts or now - ts[-1] >= window]
        for k in stale:
            del _rl_store[k]
    recent = [t for t in _rl_store.get(ip, []) if now - t < window]
    if len(recent) >= limit:
        _rl_store[ip] = recent
        return False
    recent.append(now)
    _rl_store[ip] = recent
    return True


def _get_client_ip(request: Request) -> str:
    # Trust only the immediate reverse proxy. Our nginx sets X-Real-IP from
    # $remote_addr unconditionally (nginx.conf), overwriting anything the
    # client sent. X-Forwarded-For must not be used: nginx *appends* to it,
    # so the first entry stays client-controlled and rotating it rotates the
    # rate-limit bucket (SEC-002). The backend port is not published outside
    # the compose network, so only nginx can reach this header path.
    real_ip = request.headers.get('X-Real-IP')
    if real_ip:
        return real_ip.strip()
    return request.client.host if request.client else 'unknown'


# ── Shared HTTP session ───────────────────────────────────────────────────────

_http_session: Optional[aiohttp.ClientSession] = None

CUSTOM_COVER_DIR = settings.custom_cover_path
ALLOWED_THUMBNAIL_HOSTS = settings.ALLOWED_THUMBNAIL_HOSTS


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _http_session

    validate_settings()

    app_logger.info("Initializing Median...")
    if settings.YTDLP_COOKIES_FILE.strip():
        if cookies_file():
            app_logger.info("YouTube cookies loaded from YTDLP_COOKIES_FILE")
        else:
            app_logger.warning(
                f"YTDLP_COOKIES_FILE={settings.YTDLP_COOKIES_FILE!r} is not a "
                "readable file — continuing without cookies")
    from backend.config import ensure_directories
    ensure_directories()
    interrupted = init_db()
    # Every request opens and closes its own connection. While this one stays,
    # none of them is the last, whose closing locks the database to tidy it.
    held_open = get_db()
    start_scheduler()
    from backend.queue_manager import resume_downloads, stop_downloads
    resume_downloads(interrupted)
    artist_groups.resume()

    _http_session = aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=30),
        headers={"User-Agent": "Median/1.0"},
    )

    # yt-dlp is pinned at build time (requirements.txt). Updates happen via
    # image rebuild (`docker compose build`), never by mutating the running
    # container — the runtime user is non-root and pip installs would not
    # persist across restarts anyway.
    app_logger.info("yt-dlp pinned at build time (update via image rebuild)")
    ejs_ok, deno_path = _youtube_challenge_stack()
    if not (ejs_ok and deno_path):
        app_logger.warning(
            "YouTube challenge stack incomplete "
            f"(yt-dlp-ejs: {'ok' if ejs_ok else 'missing'}, "
            f"deno: {deno_path or 'missing'}) — YouTube and Spotify downloads "
            "may fail. Rebuild the image to restore it."
        )

    app_logger.info("Median ready")

    yield

    await artist_groups.halt()
    await stop_downloads()
    for t in list(_cleanup_tasks):
        t.cancel()
    from backend.scheduler import scheduler
    if scheduler.running:
        scheduler.shutdown(wait=False)
    if _http_session and not _http_session.closed:
        await _http_session.close()
    held_open.close()
    app_logger.info("Median shut down cleanly")


app = FastAPI(title="Median", version="1.0.0", docs_url="/api/docs", lifespan=lifespan)

_cors_origins = settings.cors_origins_list
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)
app.add_middleware(_UploadSizeLimit)


# ── Mutation policy (router-wide auth) ────────────────────────────────────────
# Per-route Depends(require_token) is easy to forget when adding a route, and
# the gaps it left were exactly the state-changing endpoints attackers want
# (SEC-001). This middleware closes the class of bug, not just the four
# instances: any mutating /api request needs the bearer token when one is
# configured. Read-only GETs stay open so health checks and status polling
# keep working without credentials.

_MUTATING_METHODS = frozenset({'POST', 'PUT', 'PATCH', 'DELETE'})


@app.exception_handler(SiteBusy)
async def site_busy(_request: Request, exc: SiteBusy):
    return JSONResponse({'detail': str(exc)}, status_code=429)


@app.middleware('http')
async def _require_token_for_mutations(request: Request, call_next):
    if _API_TOKEN and request.method in _MUTATING_METHODS \
            and request.url.path.startswith('/api/'):
        header = request.headers.get('Authorization', '')
        token = header[7:] if header.lower().startswith('bearer ') else ''
        if not secrets.compare_digest(token, _API_TOKEN):
            return JSONResponse({'detail': 'Unauthorized'}, status_code=401)
    return await call_next(request)


# ── Request models ────────────────────────────────────────────────────────────

class ValidateRequest(BaseModel):
    url: str

    @field_validator("url")
    @classmethod
    def url_length(cls, v):
        if len(v) > settings.MAX_URL_LENGTH:
            raise ValueError(f"URL exceeds maximum length of {settings.MAX_URL_LENGTH}")
        return v


class CoverSettings(BaseModel):
    ratio: Literal["1:1", "16:9", "9:16", "4:3", "original"] = "16:9"
    resolution: Literal["low", "medium", "high", "original"] = "high"
    output_format: Literal["mp4", "mkv", "webm"] = "mp4"
    # What fills the frame around the cover: a blurred copy of it, or a colour
    # taken from it. The same as the page starts with (frontend/app.js).
    background: Literal["blur", "color"] = "blur"
    blur: int = Field(20, ge=5, le=100)


_FORMATS_BY_TYPE = {
    "audio": ("mp3", "flac", "aac"),
    "video": ("mp4", "mkv", "webm"),
    # The container of the finished video. "mp3" is what older clients send,
    # with the container in cover_settings.
    "cover_audio": ("mp4", "mkv", "webm", "mp3"),
}


class MetadataEdits(BaseModel):
    """Names corrected by hand. Empty ones keep what the site says."""
    artist: str = Field("", max_length=300)
    album: str = Field("", max_length=300)
    title: str = Field("", max_length=300)
    year: str = Field("", pattern=r"^(\d{4})?$")
    # Song names by their number on the album.
    tracks: Dict[int, str] = {}

    @field_validator("artist", "album", "title", mode="before")
    @classmethod
    def tidy(cls, v):
        return _one_line(v)

    @field_validator("tracks")
    @classmethod
    def tidy_tracks(cls, v):
        if len(v) > settings.MAX_PLAYLIST_TRACKS:
            raise ValueError("Too many song names")
        return {n: name for n, raw in v.items() if (name := _one_line(raw)[:300])}


def _one_line(v) -> str:
    return re.sub(r"[\x00-\x1f\x7f]+", " ", str(v or "")).strip()


class DownloadRequest(BaseModel):
    url: str
    download_type: Literal["audio", "video", "cover_audio"]
    format: Literal["mp3", "flac", "aac", "mp4", "mkv", "webm"]
    bitrate: Optional[str] = ""
    concatenate: bool = False
    crossfade: bool = False
    crossfade_duration: float = settings.CROSSFADE_DURATION
    cover_settings: Optional[CoverSettings] = None
    cover_id: Optional[str] = None
    include_description: bool = False
    # Highest resolution for a real video. Covers always keep their own size.
    quality: Literal["4320", "2160", "1440", "1080", "720", "480", "360"] = "1080"
    # 1-based positions in the validated tracklist. None/empty means every
    # track — only a partial selection needs to be sent.
    selected_tracks: Optional[List[int]] = None
    edits: Optional[MetadataEdits] = None
    # Cut sponsor messages and talking out of YouTube audio (SponsorBlock).
    skip_segments: bool = False

    @field_validator("url")
    @classmethod
    def url_length(cls, v):
        if len(v) > settings.MAX_URL_LENGTH:
            raise ValueError(f"URL exceeds maximum length of {settings.MAX_URL_LENGTH}")
        return v

    @field_validator("selected_tracks")
    @classmethod
    def selected_tracks_valid(cls, v):
        if not v:
            return None
        cleaned = sorted({i for i in v if isinstance(i, int) and i >= 1})
        if not cleaned:
            raise ValueError("selected_tracks must contain positive track numbers")
        if len(cleaned) > settings.MAX_PLAYLIST_TRACKS:
            raise ValueError(
                f"Too many tracks selected (max {settings.MAX_PLAYLIST_TRACKS})"
            )
        return cleaned

    @field_validator("crossfade_duration")
    @classmethod
    def crossfade_duration_valid(cls, v):
        # Clamp to the configured bounds rather than reject — the UI slider stays
        # within range, but a stray value shouldn't fail the whole request.
        lo, hi = settings.CROSSFADE_MIN_DURATION, settings.CROSSFADE_MAX_DURATION
        return max(lo, min(hi, v))

    @field_validator("bitrate")
    @classmethod
    def bitrate_valid(cls, v):
        if v:
            try:
                validate_bitrate(v)
            except ValueError as e:
                raise ValueError(str(e))
        return v

    @field_validator("cover_id")
    @classmethod
    def cover_id_format(cls, v):
        if v and not is_valid_uuid(v):
            raise ValueError("cover_id must be a valid UUID")
        return v

    @model_validator(mode="after")
    def format_matches_type(self):
        # Each field was checked on its own, so "audio + mp4" or "video + mp3"
        # got through and the downloader then searched for an extension it
        # never produced (API-001).
        allowed = _FORMATS_BY_TYPE[self.download_type]
        if self.format not in allowed:
            raise ValueError(
                f"format {self.format!r} is not valid for download_type "
                f"{self.download_type!r} (expected one of: {', '.join(allowed)})"
            )
        if self.download_type == "cover_audio":
            # One answer to "what will this file be", for the job, the queue
            # and the history alike. They used to say MP3 for an MP4.
            self.cover_settings = self.cover_settings or CoverSettings()
            self.format = cover_container(self.format, self.cover_settings.dict())
            self.cover_settings.output_format = self.format
        return self


# These sites host audio only: there is no video stream to download.
_AUDIO_ONLY_PLATFORMS = ('soundcloud', 'bandcamp')


def _use_cover_video(req: 'DownloadRequest', platform: str):
    """A video from a site without videos is made from the cover art."""
    if req.download_type == 'video' and platform in _AUDIO_ONLY_PLATFORMS:
        req.download_type = 'cover_audio'
        req.cover_settings = req.cover_settings or CoverSettings()
        req.cover_settings.output_format = req.format


class DiscographyRequest(BaseModel):
    url: str

    @field_validator("url")
    @classmethod
    def url_length(cls, v):
        if len(v) > settings.MAX_URL_LENGTH:
            raise ValueError(f"URL exceeds maximum length of {settings.MAX_URL_LENGTH}")
        return v


class BandcampFollowingRequest(BaseModel):
    user: str
    refresh: bool = False


class BandcampGenresRequest(BaseModel):
    user: str
    ids: List[int]


class DiscographyAlbum(BaseModel):
    url: str
    title: str = ""

    @field_validator("url")
    @classmethod
    def url_length(cls, v):
        if len(v) > settings.MAX_URL_LENGTH:
            raise ValueError(f"URL exceeds maximum length of {settings.MAX_URL_LENGTH}")
        return v

    @field_validator("title")
    @classmethod
    def title_length(cls, v):
        return (v or "")[:300]


class DiscographyDownloadRequest(DownloadRequest):
    """Same options as a normal download, applied to every selected album.

    `url` stays the album the user validated — it identifies the artist and is
    the fallback when the client sends no explicit album selection.
    """
    albums: List[DiscographyAlbum] = []


class ChosenArtist(BaseModel):
    url: str = Field(max_length=settings.MAX_URL_LENGTH)
    name: str = Field("", max_length=300)


class ArtistGroupRequest(DownloadRequest):
    """Any number of Bandcamp artists, all with the same options."""
    url: str = ""
    artists: List[ChosenArtist] = Field(min_length=1)


class ConfirmArtistsRequest(BaseModel):
    """What to download of the artists whose pages were read, by their ids."""
    leave_out: List[int] = []
    with_others: List[int] = []
    again: bool = False     # also what was downloaded before


def _release_options(req: DownloadRequest) -> dict:
    """The options that apply to every release of an artist."""
    return {
        'download_type': req.download_type,
        'format': req.format,
        'bitrate': req.bitrate,
        'concatenate': req.concatenate,
        'crossfade': req.crossfade,
        'crossfade_duration': req.crossfade_duration,
        'quality': req.quality,
        'skip_segments': req.skip_segments,
        'cover_settings': req.cover_settings.dict() if req.cover_settings else None,
        'include_description': req.include_description,
    }


class BackupRequest(BaseModel):
    # `selection` used to be accepted here and silently ignored — an API
    # contract that lied about its behaviour (BE-010). Backups are scoped by
    # date range only, so that is the whole contract now.
    date_from: Optional[str] = None
    date_to: Optional[str] = None


class KeepFileRequest(BaseModel):
    keep: bool


class CoverPreviewRequest(BaseModel):
    thumbnail_url: Optional[str] = None
    cover_id: Optional[str] = None
    ratio: str = "16:9"
    resolution: str = "high"
    background: Literal["blur", "color"] = "blur"
    blur: int = Field(20, ge=5, le=100)

    @field_validator("thumbnail_url")
    @classmethod
    def must_be_allowed_host(cls, v):
        if v is None:
            return v
        p = urlparse(v)
        if p.scheme not in ("http", "https") or p.netloc not in settings.ALLOWED_THUMBNAIL_HOSTS:
            raise ValueError("thumbnail_url host not permitted")
        return v

    @field_validator("cover_id")
    @classmethod
    def cover_id_format(cls, v):
        if v and not is_valid_uuid(v):
            raise ValueError("cover_id must be a valid UUID")
        return v


# ── Helpers ───────────────────────────────────────────────────────────────────

def _assert_within_upload_folder(path: Path):
    upload_root = Path(settings.UPLOAD_FOLDER).resolve()
    try:
        path.resolve().relative_to(upload_root)
    except ValueError:
        app_logger.warning(f"Access denied — path outside UPLOAD_FOLDER: {path}")
        raise HTTPException(403, "File access denied")


def _assert_within_cover_dir(path: Path):
    cover_root = CUSTOM_COVER_DIR.resolve()
    try:
        path.resolve().relative_to(cover_root)
    except ValueError:
        app_logger.warning(f"Access denied — path outside cover dir: {path}")
        raise HTTPException(400, "Invalid cover_id")


def _youtube_challenge_stack() -> tuple:
    """(EJS scripts importable, path of the JS runtime yt-dlp will use).

    Only deno is enabled by default in yt-dlp — node/bun need an explicit
    --js-runtimes — so deno is the runtime that counts (CORE-001).
    """
    import importlib.util
    import shutil
    try:
        ejs = importlib.util.find_spec("yt_dlp_ejs") is not None
    except Exception:
        ejs = False
    return ejs, shutil.which("deno") or ""


# ── Endpoints ─────────────────────────────────────────────────────────────────

def _disk_low(free: int, total: int) -> bool:
    """Under a tenth left, or under 5 GB on a disk where a tenth is a lot."""
    return free < min(total * 0.1, 5 * 1024**3)


@app.get("/api/health")
async def health():
    import shutil
    db_ok = False
    try:
        db = get_db()
        db.execute("SELECT 1")
        db.close()
        db_ok = True
    except Exception:
        db_ok = False

    disk = shutil.disk_usage(settings.UPLOAD_FOLDER) if os.path.exists(settings.UPLOAD_FOLDER) else None

    from backend.queue_manager import active_downloads

    # Read from the module: starting yt-dlp for this cost a second of CPU on
    # every container healthcheck, twice a minute.
    try:
        from yt_dlp.version import __version__ as yt_dlp_version
    except Exception:
        yt_dlp_version = ""

    # yt-dlp-ejs ships the YouTube challenge-solver scripts; yt-dlp needs a
    # JS runtime (deno, from the image) to execute them. Both must be present.
    ejs_available, js_runtime = _youtube_challenge_stack()
    js_runtime_available = bool(js_runtime)

    status = "ok"
    if not db_ok:
        status = "degraded"
    if not is_ffmpeg_available():
        status = "degraded"

    return {
        "status": status,
        "ffmpeg": is_ffmpeg_available(),
        "db": db_ok,
        "disk_free_gb": round(disk.free / (1024**3), 2) if disk else 0,
        "disk_free": disk.free if disk else 0,
        "disk_total": disk.total if disk else 0,
        "disk_low": bool(disk) and _disk_low(disk.free, disk.total),
        "yt_dlp_version": yt_dlp_version,
        "yt_dlp_update": available_update(),
        "ejs_available": ejs_available,
        "js_runtime": js_runtime,
        "js_runtime_available": js_runtime_available,
        "youtube_challenges_ok": ejs_available and js_runtime_available,
        "youtube_cookies": bool(cookies_file()),
        # The commit the image was built from (Dockerfile GIT_COMMIT), so a
        # stale container can be told apart from a fresh one.
        "build": os.environ.get("MEDIAN_BUILD") or "dev",
        "active_downloads": len(active_downloads),
        "timestamp": datetime.now().isoformat(),
    }


@app.get("/api/update")
async def update_status():
    return {
        **self_update.read_status(),
        "build": os.environ.get("MEDIAN_BUILD") or "dev",
        "yt_dlp_update": available_update(),
    }


def _ask_updater(request: Request, *names: str):
    # Any page open in the same browser can post here. Only Median's own may.
    origin = request.headers.get('origin')
    if origin and urlparse(origin).hostname != request.url.hostname:
        raise HTTPException(403, "Updates can only be started from Median itself.")
    status = self_update.read_status()
    if not status['installed']:
        raise HTTPException(404, "The updater isn't set up on this server.")
    if status['state'] == 'working':
        raise HTTPException(409, "An update is already running.")
    try:
        for name in names:
            self_update.ask(name)
    except OSError as e:
        app_logger.warning(f"Could not reach the updater: {e}")
        raise HTTPException(500, "The updater couldn't be reached. Run updater/install.sh again.")


@app.post("/api/update", dependencies=[Depends(require_token)])
async def start_update(request: Request):
    """Install the newest version. Running downloads go on after the restart."""
    _ask_updater(request, 'update-fresh' if available_update() else 'update')
    app_logger.info("Update asked for from the site")
    return {"success": True}


@app.post("/api/update/check", dependencies=[Depends(require_token)])
async def check_for_update(request: Request):
    _ask_updater(request, 'check')
    return {"success": True}


@app.get("/api/platforms")
async def platform_status():
    platforms = {
        "youtube":    "https://www.youtube.com",
        "soundcloud": "https://soundcloud.com",
        "bandcamp":   "https://bandcamp.com",
        # The embed player, not the main site — that is the only part Median
        # reads, and it stays up independently of open.spotify.com's app shell.
        "spotify":    "https://open.spotify.com/embed/track/4cOdK2wGLETKBW3PvgPWqT",
    }

    async def check_one(name: str, url: str) -> tuple:
        session = _http_session
        if not session:
            return name, False
        try:
            async with session.get(
                url, timeout=aiohttp.ClientTimeout(total=5),
                allow_redirects=True
            ) as r:
                return name, r.status < 400
        except Exception:
            return name, False

    results = await asyncio.gather(
        *[check_one(name, url) for name, url in platforms.items()]
    )
    return dict(results)


@app.post("/api/validate")
async def validate(req: ValidateRequest, request: Request):
    ip = _get_client_ip(request)
    if not _rate_check(ip, limit=_RL_LIMIT, window=_RL_WINDOW):
        raise HTTPException(429, "Too many requests — please wait before trying again")

    is_valid, platform, error = validate_url(req.url, max_length=settings.MAX_URL_LENGTH)
    if not is_valid:
        raise HTTPException(400, error)

    meta = await extract_metadata(req.url)
    if 'error' in meta:
        raise HTTPException(422, meta['error'])

    meta['platform'] = platform
    # Looked up every time and never cached with the rest.
    meta = {**meta, 'downloaded_before': _downloaded_before(req.url)}
    if meta.get('duration'):
        meta['duration_display'] = format_duration(meta['duration'])
    if meta.get('total_duration'):
        meta['total_duration_display'] = format_duration(meta['total_duration'])

    return meta


def _downloaded_before(url: str) -> Optional[dict]:
    """The last time this link was downloaded, however it was written."""
    from backend.utils.validators import link_key
    wanted = link_key(url)
    db = get_db()
    try:
        rows = db.execute(
            "SELECT h.url, h.format, h.completed_at, h.download_id, d.status, d.file_path "
            "FROM history h LEFT JOIN downloads d ON d.id = h.download_id "
            "ORDER BY h.completed_at DESC, h.id DESC"
        ).fetchall()
    finally:
        db.close()
    for row in rows:
        if link_key(row['url'] or '') == wanted:
            ready = (row['status'] == 'completed' and row['file_path']
                     and Path(row['file_path']).exists())
            return {
                'format': row['format'],
                'completed_at': row['completed_at'],
                # Still on the server: it can be saved again without downloading.
                'download_id': row['download_id'] if ready else None,
            }
    return None


def _apply_track_selection(meta: dict, selected: Optional[List[int]]):
    """Narrow an album's metadata to the tracks the user ticked.

    Returns (metadata, selected_indices). `selected_indices` are the original
    1-based positions, which the downloader hands to yt-dlp as `playlist_items`
    so only those tracks are fetched. The metadata's own track list is filtered
    to match, keeping tag/title lookups aligned with what actually downloads.
    """
    tracks = meta.get('tracks') or []
    if not selected or not meta.get('is_playlist') or not tracks:
        return meta, None

    indices = [i for i in selected if 1 <= i <= len(tracks)]
    if not indices:
        raise HTTPException(400, "No valid tracks selected")
    if len(indices) == len(tracks):
        return meta, None  # everything ticked — same as a normal download

    meta = dict(meta)
    meta.setdefault('album_track_count', len(tracks))
    meta['tracks'] = [tracks[i - 1] for i in indices]
    meta['track_count'] = len(indices)
    meta['total_duration'] = sum((t.get('duration') or 0) for t in meta['tracks'])
    return meta, indices


@app.post("/api/download", dependencies=[Depends(require_token)])
async def start_download(req: DownloadRequest, request: Request):
    ip = _get_client_ip(request)
    if not _rate_check(ip, limit=_RL_LIMIT, window=_RL_WINDOW):
        raise HTTPException(429, "Too many requests — please wait before trying again")

    # Same gate as /api/validate. Without it any URL reached yt-dlp's generic
    # extractor, so the server could be pointed at internal hosts (SEC-004).
    is_valid, platform, error = validate_url(req.url, max_length=settings.MAX_URL_LENGTH)
    if not is_valid:
        raise HTTPException(400, error)
    _use_cover_video(req, platform)

    meta = await extract_metadata(req.url)
    if 'error' in meta:
        raise HTTPException(422, meta['error'])

    meta['platform'] = platform

    meta, selected_indices = _apply_track_selection(meta, req.selected_tracks)
    edits = req.edits.model_dump() if req.edits else None
    if not any((edits or {}).values()):
        edits = None

    cover_settings_dict = req.cover_settings.dict() if req.cover_settings else None

    download_id = await enqueue_download({
        # An artist page stands for the album it opened.
        'url': meta.get('use_url') or req.url,
        'download_type': req.download_type,
        'format': req.format,
        'bitrate': req.bitrate,
        'concatenate': req.concatenate,
        'crossfade': req.crossfade,
        'crossfade_duration': req.crossfade_duration,
        'metadata': meta,
        'quality': req.quality,
        'skip_segments': req.skip_segments,
        'cover_settings': cover_settings_dict,
        'cover_id': req.cover_id,
        'include_description': req.include_description,
        'selected_indices': selected_indices,
        'edits': edits,
    })

    shown = apply_edits(meta, edits)
    return {
        'download_id': download_id,
        'status': 'queued',
        'title': shown.get('title', ''),
        'artist': shown.get('artist', ''),
    }


class FollowRequest(BaseModel):
    url: str


class FollowAutoRequest(BaseModel):
    auto_download: bool
    # The form's choices when it was switched on.
    options: Optional[DownloadRequest] = None


class FollowDismissRequest(BaseModel):
    url: str = ""


def _follow_or_404(result):
    if result is None:
        raise HTTPException(404, "This artist is not followed any more")
    return result


@app.get("/api/follows")
async def get_follows():
    return {'follows': follows.list_follows(), 'every_hours': settings.FOLLOW_CHECK_HOURS}


@app.post("/api/follows", dependencies=[Depends(require_token)])
async def add_follow(req: FollowRequest, request: Request):
    if not _rate_check(_get_client_ip(request), limit=_RL_LIMIT, window=_RL_WINDOW):
        raise HTTPException(429, "Too many requests — please wait before trying again")
    is_valid, platform, error = validate_url(req.url, max_length=settings.MAX_URL_LENGTH)
    if not is_valid:
        raise HTTPException(400, error)
    from backend.discography import artist_pages
    if platform not in follows.FOLLOWABLE or not artist_pages(req.url):
        raise HTTPException(400, "Only Bandcamp artists can be followed for now")
    meta = await extract_metadata(req.url)
    try:
        return await follows.follow(req.url, platform, meta.get('artist') or '')
    except follows.PageUnreachable as e:
        raise HTTPException(502, str(e))


@app.post("/api/follows/{follow_id}/auto", dependencies=[Depends(require_token)])
async def set_follow_auto(follow_id: str, req: FollowAutoRequest):
    options = None
    if req.auto_download:
        if not req.options:
            raise HTTPException(400, "Choose what to download first")
        _use_cover_video(req.options, 'bandcamp')
        options = req.options.model_dump(
            exclude={'url', 'cover_id', 'selected_tracks', 'edits'})
    return _follow_or_404(follows.set_auto(follow_id, req.auto_download, options))


@app.post("/api/follows/{follow_id}/check", dependencies=[Depends(require_token)])
async def check_follow(follow_id: str, request: Request):
    if not _rate_check(_get_client_ip(request), limit=_RL_LIMIT, window=_RL_WINDOW):
        raise HTTPException(429, "Too many requests — please wait before trying again")
    return _follow_or_404(await follows.check(follow_id))


@app.post("/api/follows/{follow_id}/dismiss", dependencies=[Depends(require_token)])
async def dismiss_follow(follow_id: str, req: FollowDismissRequest):
    return _follow_or_404(follows.dismiss(follow_id, req.url))


@app.delete("/api/follows/{follow_id}", dependencies=[Depends(require_token)])
async def delete_follow(follow_id: str):
    if not follows.unfollow(follow_id):
        raise HTTPException(404, "This artist is not followed any more")
    return {'ok': True}


@app.post("/api/discography")
async def discography(req: DiscographyRequest, request: Request):
    """Every album and single by the artist behind this URL, for the picker."""
    ip = _get_client_ip(request)
    if not _rate_check(ip, limit=_RL_LIMIT, window=_RL_WINDOW):
        raise HTTPException(429, "Too many requests — please wait before trying again")

    is_valid, platform, error = validate_url(req.url, max_length=settings.MAX_URL_LENGTH)
    if not is_valid:
        raise HTTPException(400, error)

    # Normally already cached by /api/validate. YouTube needs it for the
    # channel URL; the other platforms derive the artist page from the URL.
    meta = await extract_metadata(req.url)
    if 'error' in meta:
        meta = {}

    from backend.discography import artist_of_link, resolve_discography, split_releases
    result = {**await resolve_discography(req.url, meta)}
    own, others = split_releases(result, artist_of_link(req.url, meta))
    result['albums'] = own + [{**a, 'other': True} for a in others]
    result['platform'] = platform
    if not result.get('artist'):
        result['artist'] = meta.get('artist', '')
    return result


@app.post("/api/bandcamp/following")
async def bandcamp_following(req: BandcampFollowingRequest, request: Request):
    """The artists a Bandcamp account follows, newest first."""
    if not _rate_check(_get_client_ip(request), limit=_RL_LIMIT, window=_RL_WINDOW):
        raise HTTPException(429, "Too many requests — please wait before trying again")
    from backend.bandcamp_fan import FanError, following
    try:
        return await following(req.user, req.refresh)
    except FanError as e:
        raise HTTPException(e.status, str(e))


@app.post("/api/bandcamp/genres")
async def bandcamp_genres(req: BandcampGenresRequest, request: Request):
    """Genres of a few artists on that list, asked for as it is scrolled."""
    # Counted on its own: many small requests are normal here, and Bandcamp
    # is asked at the same slow pace however many come in.
    if not _rate_check(f"genres:{_get_client_ip(request)}", limit=180, window=60):
        raise HTTPException(429, "Too many requests — please wait before trying again")
    from backend.bandcamp_fan import FanError, genres
    # The next message is the client leaving. request.is_disconnected() never
    # sees it behind the middleware above.
    left = asyncio.create_task(request.receive())
    try:
        return await genres(req.user, req.ids, left.done)
    except FanError as e:
        raise HTTPException(e.status, str(e))
    finally:
        left.cancel()


@app.post("/api/bandcamp/artists", dependencies=[Depends(require_token)])
async def download_artists(req: ArtistGroupRequest, request: Request):
    """Read the page of each of these artists. What is found there is downloaded
    once it is confirmed, one artist at a time."""
    if not _rate_check(_get_client_ip(request), limit=_RL_LIMIT, window=_RL_WINDOW):
        raise HTTPException(429, "Too many requests — please wait before trying again")
    for artist in req.artists:
        is_valid, platform, error = validate_url(artist.url, max_length=settings.MAX_URL_LENGTH)
        if not is_valid or platform != 'bandcamp':
            raise HTTPException(400, error or f"{artist.url} isn't a Bandcamp artist")
    _use_cover_video(req, 'bandcamp')
    added = artist_groups.add(
        [{'url': a.url, 'name': _one_line(a.name) or urlparse(a.url).netloc} for a in req.artists],
        _release_options(req))
    return {**artist_groups.status(), 'added': added}


@app.get("/api/bandcamp/artists")
async def artists_progress():
    return artist_groups.status()


@app.get("/api/bandcamp/artists/review")
async def review_artists():
    """What was found on the artists' pages and waits to be confirmed."""
    return {'artists': artist_groups.review()}


@app.post("/api/bandcamp/artists/confirm", dependencies=[Depends(require_token)])
async def confirm_artists(req: ConfirmArtistsRequest):
    confirmed = artist_groups.confirm(req.leave_out, req.with_others, req.again)
    return {**artist_groups.status(), 'confirmed': confirmed}


@app.post("/api/bandcamp/artists/continue", dependencies=[Depends(require_token)])
async def continue_artists():
    artist_groups.go_on()
    return artist_groups.status()


@app.post("/api/bandcamp/artists/stop", dependencies=[Depends(require_token)])
async def stop_artists():
    """Stop the whole run. What is finished can still be saved."""
    artist_groups.stop()
    return artist_groups.status()


@app.post("/api/discography/download", dependencies=[Depends(require_token)])
async def start_discography_download(req: DiscographyDownloadRequest, request: Request):
    """Queue one download per album, each landing in its own folder.

    Albums are queued with placeholder metadata and resolved individually by
    the queue — extracting every tracklist here would take minutes for a large
    discography. The response therefore returns immediately with one
    download_id per album.
    """
    ip = _get_client_ip(request)
    if not _rate_check(ip, limit=_RL_LIMIT, window=_RL_WINDOW):
        raise HTTPException(429, "Too many requests — please wait before trying again")

    from backend.discography import (
        artist_of_link, release_job, resolve_discography, split_releases)

    base_meta = await extract_metadata(req.url)
    if 'error' in base_meta:
        base_meta = {}

    albums = [{'url': a.url, 'title': a.title} for a in req.albums]
    if not albums:
        # No explicit selection — take the artist's whole discography, without
        # what a label's page lists by others.
        found = await resolve_discography(req.url, base_meta)
        if found.get('unsure'):
            raise HTTPException(502, "Could not read this artist's page. Try again later.")
        albums = split_releases(found, artist_of_link(req.url, base_meta))[0]

    if not albums:
        raise HTTPException(422, "Nothing was found for this artist")

    if len(albums) > settings.MAX_DISCOGRAPHY_ALBUMS:
        raise HTTPException(
            400,
            f"Too many albums selected (max {settings.MAX_DISCOGRAPHY_ALBUMS})"
        )

    artist = base_meta.get('artist', '')
    batch_id = str(uuid.uuid4())

    queued, skipped = [], []
    seen = set()
    for album in albums:
        album_url = (album.get('url') or '').strip()
        if not album_url or album_url in seen:
            continue
        seen.add(album_url)

        is_valid, platform, error = validate_url(album_url, max_length=settings.MAX_URL_LENGTH)
        if not is_valid:
            skipped.append({'url': album_url, 'reason': error})
            continue
        _use_cover_video(req, platform)

        title = (album.get('title') or '').strip() or album_url
        download_id = await enqueue_download(release_job(
            album_url, title, artist, platform, _release_options(req), batch_id))
        queued.append({'download_id': download_id, 'title': title, 'url': album_url})

    if not queued:
        raise HTTPException(422, "None of the selected albums could be queued")

    app_logger.info(
        f"Discography queued [{batch_id[:8]}]: {len(queued)} album(s) "
        f"for {artist or req.url}"
    )
    return {
        'artist': artist,
        'batch_id': batch_id,
        'queued': queued,
        'skipped': skipped,
    }


_TERMINAL_STATES = ('completed', 'error', 'cancelled', 'cleaned')


def _batch_rows(batch_id: str) -> list:
    if not is_valid_uuid(batch_id):
        raise HTTPException(400, "Invalid batch id")
    db = get_db()
    try:
        rows = db.execute(
            "SELECT * FROM downloads WHERE batch_id = ? ORDER BY created_at ASC",
            (batch_id,)
        ).fetchall()
    finally:
        db.close()
    if not rows:
        raise HTTPException(404, "Batch not found")
    return rows


def _within_upload_folder(path: Path) -> bool:
    """Containment check that reports rather than raises — a bulk purge should
    skip a suspect path, not abort over one bad row."""
    try:
        path.resolve().relative_to(Path(settings.UPLOAD_FOLDER).resolve())
        return True
    except (ValueError, OSError):
        return False


def _purgeable_rows(db) -> list:
    """Finished downloads that still have files on disk.

    Anything currently downloading is excluded: yt-dlp is mid-write, and
    pulling the file out from under it corrupts the download instead of
    freeing space.
    """
    from backend.queue_manager import active_downloads

    rows = db.execute(
        "SELECT id, file_path, file_size, title, album FROM downloads "
        "WHERE file_path IS NOT NULL AND file_path != '' "
        "ORDER BY status = 'cleaned', created_at DESC"
    ).fetchall()

    # A song downloaded again after a cleanup takes the old file's name, so two
    # rows can point at one file. It counts once, for the row that is current.
    out, seen = [], set()
    for row in rows:
        if row['id'] in active_downloads:
            continue
        path = Path(row['file_path'])
        if path in seen or not _within_upload_folder(path) or not path.exists():
            continue
        seen.add(path)
        out.append(row)
    return out


def _path_size(path: Path, fallback: int = 0) -> int:
    try:
        if path.is_file():
            return path.stat().st_size
        if path.is_dir():
            return sum(f.stat().st_size for f in path.rglob('*') if f.is_file())
    except OSError:
        pass
    return fallback


def _orphan_entries() -> list:
    """Files in the download folder that no download record points at.

    Leftovers from an older install, a database reset, or a delete that half
    failed. Median has no record of them, so they are only ever removed on an
    explicit opt-in — never as part of the ordinary sweep.
    """
    root = Path(settings.UPLOAD_FOLDER)
    if not root.exists():
        return []

    known = set()
    db = get_db()
    try:
        rows = db.execute(
            "SELECT file_path FROM downloads "
            "WHERE file_path IS NOT NULL AND file_path != ''"
        ).fetchall()
    finally:
        db.close()

    for row in rows:
        try:
            known.add(Path(row['file_path']).resolve())
        except (OSError, ValueError):
            pass

    orphans = []
    for entry in root.iterdir():
        # Dot-entries are Median's own caches, not stray downloads
        if entry.name.startswith('.'):
            continue
        try:
            if entry.resolve() in known:
                continue
        except OSError:
            continue
        orphans.append(entry)
    return orphans


def _cached_covers() -> list:
    """Covers Median rendered for earlier previews and videos. It makes them
    again when they are needed, so nothing is lost by deleting them."""
    from backend.image_processor import COVER_CACHE_DIR

    folder = Path(settings.UPLOAD_FOLDER) / COVER_CACHE_DIR.name
    if not folder.is_dir():
        return []
    # A '.part.' file is a cover being rendered at this moment
    return [f for f in folder.iterdir() if f.is_file() and '.part.' not in f.name]


def _measure_cleanup() -> dict:
    """What a purge would free, without touching anything."""
    from backend.queue_manager import active_downloads

    db = get_db()
    try:
        rows = _purgeable_rows(db)
    finally:
        db.close()

    total = sum(_path_size(Path(r['file_path']), r['file_size'] or 0) for r in rows)

    orphans = _orphan_entries()
    orphan_bytes = sum(_path_size(p) for p in orphans)

    covers = _cached_covers()
    cover_bytes = sum(_path_size(p) for p in covers)

    # What one press frees: strays and covers stay while something downloads
    everything = total + (0 if active_downloads else orphan_bytes + cover_bytes)

    return {
        'items': len(rows),
        'bytes': total,
        'size': format_file_size(total),
        'orphans': len(orphans),
        'orphan_bytes': orphan_bytes,
        'orphan_size': format_file_size(orphan_bytes),
        'orphan_names': sorted(p.name for p in orphans)[:10],
        'covers': len(covers),
        'cover_bytes': cover_bytes,
        'cover_size': format_file_size(cover_bytes),
        'total_bytes': everything,
        'total_size': format_file_size(everything),
        'active_downloads': len(active_downloads),
    }


def _run_cleanup(include_orphans: bool = False) -> dict:
    """Delete every finished download's files right now. Blocking."""
    from backend.queue_manager import active_downloads
    from backend.scheduler import _delete_download_path, _sweep_stale_partials

    db = get_db()
    try:
        rows = _purgeable_rows(db)
        freed, removed, ids = 0, 0, []

        for row in rows:
            size = _path_size(Path(row['file_path']), row['file_size'] or 0)
            if _delete_download_path(row['file_path']):
                ids.append(row['id'])
                freed += size
                removed += 1

        if ids:
            marks = ','.join('?' * len(ids))
            db.execute(
                f"UPDATE downloads SET status = 'cleaned', keep_file = 0 "
                f"WHERE id IN ({marks})",
                ids
            )
            db.commit()
    finally:
        db.close()

    # Unrecognised files, only on request. Skipped outright while anything is
    # downloading: a download in flight has no file_path recorded until it
    # finishes, so its half-written folder would look exactly like an orphan.
    orphans_removed = 0
    if include_orphans and not active_downloads:
        for entry in _orphan_entries():
            size = _path_size(entry)
            if _delete_download_path(str(entry)):
                orphans_removed += 1
                freed += size

    # A running download may be reading its cover from here, so only when idle.
    covers_removed = 0
    if not active_downloads:
        for cover in _cached_covers():
            size = _path_size(cover)
            if _delete_download_path(str(cover)):
                covers_removed += 1
                freed += size

    # Sweep yt-dlp's leftovers too. With nothing running, everything temporary
    # is orphaned by definition and can go regardless of age; otherwise fall
    # back to the age-based sweep so an in-flight download keeps its .part.
    partials = _sweep_stale_partials(max_age_seconds=0 if not active_downloads else None)

    return {
        'removed': removed,
        'orphans_removed': orphans_removed,
        'covers_removed': covers_removed,
        'partials_removed': partials,
        'freed_bytes': freed,
        'freed': format_file_size(freed),
        'skipped_active': len(active_downloads),
    }


@app.get("/api/cleanup/preview")
async def cleanup_preview():
    """How much a "clean now" would reclaim, so the UI can confirm with real
    numbers instead of asking the user to delete something unspecified."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, _measure_cleanup)


@app.post("/api/cleanup/now", dependencies=[Depends(require_token)])
async def cleanup_now(request: Request, include_orphans: bool = Query(False)):
    """Delete every finished download immediately, without waiting for the
    retention window — for when the disk fills up before cleanup is due.

    The covers Median keeps ready go too, unless something is downloading.

    `include_orphans` additionally removes files in the download folder that
    Median has no record of. Off by default: those are unrecognised, so
    deleting them is the user's explicit call, and it is ignored entirely
    while anything is still downloading.
    """
    # Namespaced bucket: the shared per-IP counter is spent by ordinary
    # downloading, and a busy hour must not lock you out of freeing disk space.
    ip = _get_client_ip(request)
    if not _rate_check(f"cleanup:{ip}", limit=10, window=_RL_WINDOW):
        raise HTTPException(429, "Too many requests — please wait before trying again")

    loop = asyncio.get_running_loop()
    result = await loop.run_in_executor(None, _run_cleanup, include_orphans)
    app_logger.info(
        f"Manual cleanup: removed {result['removed']} download(s), "
        f"{result['orphans_removed']} unrecognised file(s), "
        f"{result['covers_removed']} cached cover(s) and "
        f"{result['partials_removed']} leftover(s), freed {result['freed']}"
    )
    return result


@app.get("/api/discography/batches")
async def discography_batches():
    """Discography batches still worth showing — running, or finished but not
    yet collected.

    Without this the combined-zip button would live only in the tab that
    started the batch: a refresh, or coming back later (which is normal, since
    a large discography runs for hours) would leave no way to reach the zip.
    """
    db = get_db()
    try:
        rows = db.execute("""
            SELECT batch_id,
                   MAX(artist) AS artist,
                   COUNT(*) AS total,
                   SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) AS completed,
                   SUM(CASE WHEN status IN ('queued','downloading') THEN 1 ELSE 0 END) AS running,
                   SUM(CASE WHEN keep_file = 1 THEN 1 ELSE 0 END) AS held,
                   SUM(CASE WHEN collected_at IS NOT NULL THEN 1 ELSE 0 END) AS collected,
                   SUM(COALESCE(file_size, 0)) AS total_size,
                   MAX(COALESCE(completed_at, created_at)) AS last_activity
            FROM downloads
            WHERE batch_id IS NOT NULL
            GROUP BY batch_id
            HAVING (running > 0 OR held > 0) AND collected = 0
            ORDER BY last_activity DESC
        """).fetchall()
    finally:
        db.close()

    # Artists chosen together share one zip, offered in their own card.
    grouped = artist_groups.batch_ids()
    return {'batches': [{
        'batch_id': r['batch_id'],
        'artist': r['artist'] or '',
        'total': r['total'],
        'completed': r['completed'],
        'failed': r['total'] - r['completed'] - r['running'],
        'in_progress': r['running'],
        'all_done': r['running'] == 0,
        'total_size': r['total_size'] or 0,
    } for r in rows if r['batch_id'] not in grouped]}


@app.get("/api/discography/batch/{batch_id}")
async def discography_batch(batch_id: str):
    """Progress of one 'download every album' click.

    The combined zip is only worth offering once every album has settled, so
    the UI polls this to know when to show the button.
    """
    rows = _batch_rows(batch_id)
    albums = [{
        'download_id': r['id'],
        'title': r['title'] or r['album'] or '',
        'status': r['status'],
        'file_size': r['file_size'] or 0,
    } for r in rows]

    done = [a for a in albums if a['status'] in _TERMINAL_STATES]
    ready = [a for a in albums if a['status'] == 'completed']
    return {
        'batch_id': batch_id,
        'artist': rows[0]['artist'] or '',
        'total': len(albums),
        'finished': len(done),
        'completed': len(ready),
        'failed': len(done) - len(ready),
        'in_progress': len(albums) - len(done),
        'all_done': len(done) == len(albums) and batch_id not in artist_groups.unsettled(),
        'total_size': sum(a['file_size'] for a in ready),
        'albums': albums,
    }


class _ZipSink:
    """File-like target that hands whatever zipfile writes straight back out.

    Lets the archive be streamed as it is built instead of staged to a temp
    file first — a discography can run to a couple of gigabytes, and writing
    that to disk before sending a byte would both stall the browser and need
    the space twice over.
    """

    def __init__(self):
        self._buf = bytearray()
        self._pos = 0

    def write(self, data) -> int:
        self._buf += data
        self._pos += len(data)
        return len(data)

    def tell(self) -> int:
        return self._pos

    def flush(self):
        pass

    def seekable(self) -> bool:
        return False

    def close(self):
        pass

    def drain(self) -> bytes:
        chunk = bytes(self._buf)
        del self._buf[:]
        return chunk


def _short_error(message: str) -> str:
    """Trim yt-dlp's 'please report this issue on ...' boilerplate, which buries
    the one useful clause in a wall of text."""
    text = (message or '').strip()
    for marker in ('; please report', 'please report this issue'):
        idx = text.find(marker)
        if idx > 0:
            text = text[:idx]
            break
    return text[:200].strip().rstrip(';')


def _album_folders(rows: list) -> dict:
    """{download id: its folder inside the combined zip}. Shared so the audio
    and the description.md beside it can never disagree about where they belong.

    A single often has the name of an album. In one folder they would replace
    each other's files, so the album keeps the name and the single says it is one.
    """
    from backend.utils.validators import sanitize_filename

    folders, taken = {}, set()
    for row in sorted(rows, key=lambda r: not r['is_playlist']):
        names = (row['album'], row['title']) if row['is_playlist'] else (row['title'], row['album'])
        name = folder = sanitize_filename(names[0] or names[1] or 'Album') or 'Album'
        if folder.casefold() in taken and not row['is_playlist']:
            folder = name = f'{name} (Single)'
        n = 1
        while folder.casefold() in taken:
            n += 1
            folder = f'{name} ({n})'
        taken.add(folder.casefold())
        folders[row['id']] = folder
    return folders


def _album_zip_entries(row, folder: str) -> list:
    """(source path, path inside the zip, its time there) for one album in the
    combined zip."""
    raw = row['file_path']
    if not raw:
        return []
    path = Path(raw).resolve()
    try:
        _assert_within_upload_folder(path)
    except HTTPException:
        return []
    if not path.exists():
        return []

    if path.is_file():
        # A merged album is a single file — still give it its own folder so
        # every album unzips the same way.
        return [(path, f"{folder}/{_title_only(path.stem)}{path.suffix}",
                 time.localtime(path.stat().st_mtime)[:6])]

    return [(f, f"{folder}/{name}", stamp)
            for f, name, stamp in _album_songs(path, row['platform'])]


@app.get("/api/discography/batch/{batch_id}/file")
async def get_batch_file(batch_id: str):
    """Every finished album of a batch as one zip, a folder per album.

    Albums that failed are listed in a README inside the archive rather than
    silently omitted.
    """
    from backend.utils.validators import sanitize_filename

    rows = _batch_rows(batch_id)
    completed = [r for r in rows if r['status'] == 'completed']
    if not completed:
        raise HTTPException(404, "No completed albums in this batch yet")

    # Just the band name — the folders inside already say what it is, so any
    # extra wording only gets in the way when filing it away.
    artist = sanitize_filename(rows[0]['artist'] or '') or 'Discography'
    return _albums_zip(completed, _album_folders(completed), f"{artist}.zip",
                       [r for r in rows if r['status'] != 'completed'], [r['id'] for r in rows])


@app.get("/api/bandcamp/artists/file")
async def get_artists_file():
    """Every artist that is ready as one zip: a folder per artist, and in it a
    folder per album."""
    from backend.utils.validators import sanitize_filename

    completed = artist_groups.ready()
    if not completed:
        raise HTTPException(404, "No artist is ready to save yet")

    artists = {}
    for row in completed:
        artists.setdefault(row['batch_id'], []).append(row)
    folders, taken = {}, set()
    for rows in artists.values():
        name = folder = sanitize_filename(rows[0]['artist_name'] or '') or 'Artist'
        n = 1
        while folder.casefold() in taken:   # two artists can share a name
            n += 1
            folder = f'{name} ({n})'
        taken.add(folder.casefold())
        folders.update({i: f'{folder}/{album}' for i, album in _album_folders(rows).items()})

    name = folder if len(artists) == 1 else f'{len(artists)} Bandcamp artists'
    return _albums_zip(completed, folders, f'{name}.zip',
                       [r for r in artist_groups.failed() if r['batch_id'] in artists],
                       # A failed release can still be tried again, so it isn't put away.
                       [r['id'] for r in completed])


def _albums_zip(completed: list, folders: dict, zip_name: str, failed: list,
                collected: list) -> StreamingResponse:
    """The finished albums as one zip, streamed as it is built. The `collected`
    ids are removed from the server shortly after it was saved."""
    import zipfile

    # Grouped by album rather than one flat list, so each folder's description.md
    # can be written into it — a whole-discography download asks for the option
    # once and expects it applied to every album, not just the ones fetched
    # individually.
    plan, included = [], []
    for row in completed:
        album_entries = _album_zip_entries(row, folders[row['id']])
        if album_entries:
            plan.append((row, album_entries))
            included.append(row['album'] or row['title'] or 'Album')

    if not plan:
        raise HTTPException(410, "Album files have been cleaned up — please download again.")

    several = len({r['batch_id'] for r in completed}) > 1
    missing = [
        f"{(r['artist'] or '') + ': ' if several else ''}"
        f"{r['album'] or r['title'] or 'Album'} — {r['status']}"
        f"{': ' + _short_error(r['error_message']) if r['error_message'] else ''}"
        for r in failed
    ]

    async def stream():
        loop = asyncio.get_running_loop()
        sink = _ZipSink()
        # ZIP_STORED: audio is already compressed, so deflating it burns CPU
        # for nothing — this is purely a container.
        zf = zipfile.ZipFile(sink, 'w', zipfile.ZIP_STORED)
        try:
            for row, album_entries in plan:
                for src, arcname, stamp in album_entries:
                    try:
                        handle = open(str(src), 'rb')
                    except OSError as e:
                        app_logger.warning(f"Batch zip skipped {src}: {e}")
                        continue
                    try:
                        # Carry the real file time across — zipfile otherwise
                        # stamps every entry 1980-01-01, which looks broken once
                        # extracted and confuses library "date added" sorting.
                        info = zipfile.ZipInfo(arcname, date_time=stamp)
                        info.compress_type = zipfile.ZIP_STORED
                        with zf.open(info, 'w') as dest:
                            while True:
                                # File I/O in a worker thread — a multi-GB archive
                                # would otherwise block the loop for the whole
                                # transfer, stalling progress streams and the
                                # container healthcheck.
                                data = await loop.run_in_executor(None, handle.read, 65536)
                                if not data:
                                    break
                                await loop.run_in_executor(None, dest.write, data)
                                out = sink.drain()
                                if out:
                                    yield out
                    finally:
                        handle.close()
                    out = sink.drain()
                    if out:
                        yield out

                # The album's own description.md, in its folder beside the audio.
                if _wants_description(row):
                    try:
                        chapters = []
                        if row['is_concatenated']:
                            merged = Path(row['file_path']).resolve()
                            if merged.is_file():
                                chapters = await loop.run_in_executor(
                                    None, _read_file_chapters, merged
                                )
                        zf.writestr(
                            f"{folders[row['id']]}/description.md",
                            _safe_description_md(row, chapters),
                        )
                    except Exception as e:
                        # Not fatal, and not lost either: the sweep below writes
                        # the short form for anything that failed here.
                        app_logger.warning(
                            f"Batch zip description failed for {folders[row['id']]}: {e}"
                        )
                    out = sink.drain()
                    if out:
                        yield out

            # Double-check every requested description actually made it in.
            # It is the one thing in the archive with no file on disk behind it,
            # so a failure above would leave the album silently without one —
            # precisely the gap this pass exists to close. Reading back what the
            # archive really contains beats trusting that the writes worked.
            present = set(zf.namelist())
            for row, _ in plan:
                name = f"{folders[row['id']]}/description.md"
                if not _wants_description(row) or name in present:
                    continue
                app_logger.warning(f"Batch zip: {name} was missing — writing it again")
                zf.writestr(name, _safe_description_md(row, []))
                present.add(name)
                out = sink.drain()
                if out:
                    yield out

            if missing:
                note = (
                    "Some albums are not in this archive:\n\n"
                    + "\n".join(f"  - {m}" for m in missing)
                    + "\n\nRe-queue them from Median to try again.\n"
                )
                zf.writestr("MISSING ALBUMS.txt", note)
        finally:
            zf.close()

        out = sink.drain()
        if out:
            yield out

        # Only reached once the whole archive has been written to the client —
        # a cancelled download leaves the batch untouched and collectable.
        await loop.run_in_executor(None, _mark_collected, collected)

    app_logger.info(
        f"Streaming zip: {len(included)} album(s), "
        f"{len(missing)} missing"
    )
    return StreamingResponse(
        stream(),
        media_type="application/zip",
        headers=_attachment(zip_name),
    )


def _mark_collected(ids: list):
    """Stamp albums as collected so the short-timer sweep can reclaim them.

    The keep flag deliberately stays set: it hands them to the dedicated
    collected-batch job rather than the normal retention sweep, so the delay is
    the configured few minutes instead of whenever the next hourly pass lands.
    """
    db = get_db()
    try:
        db.executemany(
            "UPDATE downloads SET collected_at = datetime('now') WHERE id = ?",
            [(i,) for i in ids]
        )
        db.commit()
        app_logger.info(
            f"{len(ids)} album(s) collected — files removed in "
            f"{settings.BATCH_DELETE_MINUTES} min"
        )
    except Exception as e:
        app_logger.warning(f"Could not mark the saved albums as collected: {e}")
    finally:
        db.close()


@app.get("/api/downloads/status")
async def downloads_status(ids: str = Query(..., max_length=4096)):
    """Status for many downloads in one request.

    A discography batch queues one download per album, and browsers only allow
    ~6 concurrent connections per host — opening an SSE stream per album would
    stall every other request the page makes. Batches poll this instead.
    Unknown ids are simply absent from the response.
    """
    wanted = [i.strip() for i in ids.split(',') if i.strip()]
    if len(wanted) > settings.MAX_DISCOGRAPHY_ALBUMS:
        raise HTTPException(400, "Too many ids requested")

    result = {}
    for download_id in wanted:
        if not is_valid_uuid(download_id):
            continue
        state = get_download_status(download_id)
        if state:
            result[download_id] = state
    return result


@app.get("/api/download/{download_id}/status")
async def download_status(download_id: str):
    status = get_download_status(download_id)
    if not status:
        raise HTTPException(404, "Download not found")
    return status


@app.get("/api/download/{download_id}/events")
async def download_events(download_id: str, request: Request):
    async def generator():
        last_payload = None
        # Safety cap so a stuck download doesn't keep the connection forever
        max_iterations = 60 * 60 * 5  # 0.2s * this = 1 hour
        for _ in range(max_iterations):
            if await request.is_disconnected():
                break
            state = get_download_status(download_id)
            if not state:
                yield f"data: {json.dumps({'status': 'not_found'})}\n\n"
                break
            payload = json.dumps(state, sort_keys=True, default=str)
            if payload != last_payload:
                last_payload = payload
                yield f"data: {payload}\n\n"
            if state.get('status') in ('completed', 'error', 'cancelled', 'cleaned'):
                break
            await asyncio.sleep(0.2)

    return StreamingResponse(
        generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@app.delete("/api/download/{download_id}", dependencies=[Depends(require_token)])
async def cancel(download_id: str):
    ok = cancel_download(download_id)
    return {"cancelled": ok}


class RedoRequest(BaseModel):
    # A song's place on the album -> the YouTube link to use for it.
    sources: Dict[int, str] = {}

    @field_validator("sources")
    @classmethod
    def youtube_videos(cls, v):
        # Rebuilt from the video's id alone: a playlist in the link would bring
        # the whole playlist down as one song.
        clean = {}
        for number, url in v.items():
            found = re.search(
                r'^(?:https?://)?(?:[\w-]+\.)?(?:youtube\.com/(?:watch\?(?:[^#]*&)?v=|shorts/|live/)'
                r'|youtu\.be/)([\w-]{11})(?![\w-])', (url or '').strip())
            if not found:
                raise ValueError("Paste the link of a YouTube video.")
            clean[number] = f'https://www.youtube.com/watch?v={found[1]}'
        return clean


@app.get("/api/download/{download_id}/matches")
async def download_matches(download_id: str):
    """The YouTube upload used for each Spotify song, and the other finds."""
    from backend.queue_manager import get_matches
    return get_matches(download_id)


@app.post("/api/download/{download_id}/redo", dependencies=[Depends(require_token)])
async def redo(download_id: str, req: RedoRequest, request: Request):
    """Fetch what a finished album lacks, or swap songs for other uploads."""
    if not _rate_check(_get_client_ip(request), limit=_RL_LIMIT, window=_RL_WINDOW):
        raise HTTPException(429, "Too many requests — please wait before trying again")
    from backend.queue_manager import redo_download
    result = await redo_download(download_id, req.sources)
    if not result:
        raise HTTPException(404, "That download is no longer on the server. Start it again from its link.")
    return result


@app.post("/api/download/{download_id}/retry", dependencies=[Depends(require_token)])
async def retry(download_id: str, request: Request):
    """Start a failed download again with exactly the options it had."""
    ip = _get_client_ip(request)
    if not _rate_check(ip, limit=_RL_LIMIT, window=_RL_WINDOW):
        raise HTTPException(429, "Too many requests — please wait before trying again")
    from backend.queue_manager import retry_download
    result = await retry_download(download_id)
    if not result:
        raise HTTPException(404, "This download can't be retried. Start it again from its link.")
    return result


@app.post("/api/download/{download_id}/keep", dependencies=[Depends(require_token)])
async def set_keep(download_id: str, req: KeepFileRequest):
    db = get_db()
    try:
        db.execute(
            "UPDATE downloads SET keep_file = ? WHERE id = ?",
            (1 if req.keep else 0, download_id)
        )
        db.commit()
    finally:
        db.close()
    return {"keep": req.keep}


def _title_only(raw: str) -> str:
    s = raw.strip()

    s = re.sub(r'^\d+[\s_\-\.]+', '', s).strip()

    if '_-_' in s:
        parts = s.split('_-_', 1)
        if parts[1].strip('_').strip():
            s = parts[1].strip('_').strip()

    elif ' - ' in s:
        parts = s.split(' - ', 1)
        if parts[1].strip():
            s = parts[1].strip()

    elif '_' in s and ' ' not in s:
        candidate = re.sub(r'^[^_]+_', '', s, count=1).strip('_').strip()
        if len(candidate) >= 3:
            s = candidate

    s = s.replace('_', ' ').strip()
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '', s).strip()

    return s if s else raw.replace('_', ' ').strip()


def _album_songs(folder: Path, platform: str) -> list:
    """(file, its name in a ZIP, its time in the ZIP) for each file of an album
    kept as separate songs, in album order.

    The names carry no numbers. The album's order is in the order of the files,
    in their times, two seconds apart, and in each song's own tags.
    """
    files = sorted(
        f for f in folder.iterdir() if f.is_file() and not f.name.startswith('.'))
    groups = {}   # a song and what belongs to it, such as its subtitles
    for f in files:
        groups.setdefault(f.stem, []).append(f)

    newest = max((f.stat().st_mtime for f in files), default=0)
    songs, taken = [], set()
    for position, (stem, members) in enumerate(groups.items(), 1):
        number = re.match(r'\d{2,4} - (?=.)', stem)
        if number and platform == 'spotify':
            # Named by its title alone, so " - 2011 Remaster" is part of it.
            name = stem[number.end():].strip()
        else:
            name = _title_only(stem)
        # Two songs of one name would replace each other when unpacked.
        unique, n = name, 1
        while any(f'{unique}{f.suffix}'.casefold() in taken for f in members):
            n += 1
            unique = f'{name} ({n})'
        stamp = time.localtime(newest - 2 * (len(groups) - position))[:6]
        for f in members:
            taken.add(f'{unique}{f.suffix}'.casefold())
            songs.append((f, f'{unique}{f.suffix}', stamp))
    return songs


def _chapter_ts(seconds: float) -> str:
    total = int(seconds)
    h, m, s = total // 3600, (total % 3600) // 60, total % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _read_file_chapters(file_path: Path) -> list:
    """Embedded chapters with YouTube-ready timestamps. Crossfade correction is
    inherent: the times come from the merged file itself."""
    from backend.utils.ffmpeg_handler import get_media_chapters
    return [
        {'time': _chapter_ts(c['start']), 'start': c['start'], 'title': c['title']}
        for c in get_media_chapters(str(file_path))
    ]


_PLATFORM_LABELS = {'youtube': 'YouTube', 'soundcloud': 'SoundCloud', 'bandcamp': 'Bandcamp'}


def _format_release_date(raw) -> str:
    """YYYYMMDD → 'March 14, 2011' (the way Bandcamp displays it)."""
    digits = ''.join(c for c in str(raw or '') if c.isdigit())
    if len(digits) == 4:
        return digits   # only the year is known, when it was corrected by hand
    if len(digits) < 8:
        return ''
    try:
        d = datetime.strptime(digits[:8], '%Y%m%d')
        return f"{d:%B} {d.day}, {d.year}"
    except ValueError:
        return ''


def _artist_page_url(row) -> str:
    """The artist's page (not the album page): stored channel/uploader URL when
    the platform reports one, otherwise derived from the download URL."""

    stored = (row['artist_url'] if 'artist_url' in row.keys() else '') or ''
    if stored.startswith('http'):
        return stored
    url = (row['url'] or '').strip()
    p = urlparse(url)
    if not p.netloc:
        return url
    if row['platform'] == 'bandcamp':
        return f"{p.scheme}://{p.netloc}"           # artist is the subdomain
    if row['platform'] == 'soundcloud':
        segments = [s for s in p.path.split('/') if s]
        if segments:
            return f"{p.scheme}://{p.netloc}/{segments[0]}"
    return url


def _row_json_list(row, column: str) -> list:
    try:
        raw = row[column] if column in row.keys() else None
        parsed = json.loads(raw) if raw else []
        return parsed if isinstance(parsed, list) else []
    except (ValueError, TypeError):
        return []


def _description_footer(row, artist: str) -> list:
    """Source link, release date, hashtags and the credits/disclaimer —
    shared by the album-wide layout and each per-track block."""
    lines = []
    url = (row['url'] or '').strip()
    if url.startswith('http'):
        label = _PLATFORM_LABELS.get(row['platform'], (row['platform'] or 'Source').title())
        lines.append(f"{label} : {url}")
    # The band's own channel, when its Bandcamp page links to one.
    youtube = (row['youtube_url'] if 'youtube_url' in row.keys() else '') or ''
    if youtube.startswith('http'):
        lines.append(f"YouTube : {youtube}")
    released = _format_release_date(row['release_date'] if 'release_date' in row.keys() else '')
    if released:
        lines.append(f"Released : {released}")

    # Normalize tags to hashtag form and dedupe (Bandcamp often repeats
    # tags with case variants), keeping first-seen order.
    hashtags = []
    for t in _row_json_list(row, 'tags'):
        h = '#' + re.sub(r'[^0-9a-z]+', '', str(t).lower())
        if len(h) > 1 and h not in hashtags:
            hashtags.append(h)
    if hashtags:
        lines += ([""] if lines else []) + [" ".join(hashtags)]

    support_url = _artist_page_url(row) or 'the original release page'
    lines += ([""] if lines else []) + [(
        f"No copyright infringement intended. All credit and rights belong to {artist}. "
        f"Please support the original release here: {support_url}"
    )]
    return lines


def _description_heading(row) -> list:
    """The band on the first line, what was downloaded on the second.

    The two trailing spaces are Markdown's line break; pasted as plain text
    they are invisible.
    """
    artist = (row['artist'] or '').strip() or 'Unknown Artist'
    title = (row['title'] or '').strip()
    album = (row['album'] or '').strip()
    if row['is_playlist']:
        second = album or title or 'Album'
    elif album and title and album.lower() != title.lower():
        second = f"{album} / {title}"
    else:
        second = title or album or 'Untitled'
    return [f"{artist}  ", second]


def _build_description_md(row, chapters: list) -> str:
    artist = row['artist'] or 'Unknown Artist'
    lyrics = [
        e for e in _row_json_list(row, 'lyrics')
        if (e.get('lyrics') or '').strip()
    ]
    lines = _description_heading(row)

    if chapters:
        lines += ["", "-- TRACKLIST --"]
        lines += [f"{c['time']} - {c['title'] or '?'}" for c in chapters]

    if lyrics and chapters:
        time_by_title = {
            (c['title'] or '').strip().lower(): c['time'] for c in chapters
        }
        lines += ["", "-- LYRICS --"]
        for entry in lyrics:
            l_title = (entry.get('title') or '?').strip()
            t = time_by_title.get(l_title.lower())
            header = f"====== {t} - {l_title} ======" if t else f"====== {l_title} ======"
            lines += ["", header, "", entry['lyrics'].strip()]
    elif lyrics and row['is_playlist']:
        # Separate songs: the band and album are said once, at the top.
        for position, entry in enumerate(lyrics, 1):
            number = entry.get('number') or position
            lines += ["", f"{number}. {(entry.get('title') or '?').strip()}", "lyric:",
                      entry['lyrics'].strip()]
    elif lyrics:
        lines += ["", "Lyrics:", "", lyrics[0]['lyrics'].strip()]

    lines += [""] + _description_footer(row, artist)
    return "\n".join(lines) + "\n"


def _wants_description(row) -> bool:
    """Did this download ask for a description.md?"""
    return bool(row['include_description'] if 'include_description' in row.keys() else 0)


def _safe_description_md(row, chapters: list) -> str:
    """description.md for one album, guaranteed to return text.

    The description is generated rather than copied, so unlike the audio beside
    it there is no file on disk to fall back on — one bad row (unparseable
    lyrics JSON, a NULL where a string was assumed) would otherwise take the
    whole archive down with it, or worse, quietly leave the album without one.

    A description carrying only the artist, album and source link is still worth
    having, so a failure degrades to that instead of to nothing.
    """
    try:
        text = _build_description_md(row, chapters)
        if text and text.strip():
            return text
        app_logger.warning(
            f"Empty description for {row['album'] or row['title']} — using the short form"
        )
    except Exception as e:
        app_logger.warning(
            f"Description build failed for {row['album'] or row['title']} "
            f"({e}) — using the short form"
        )

    artist = row['artist'] or 'Unknown Artist'
    lines = _description_heading(row)
    url = (row['url'] or '').strip()
    if url.startswith('http'):
        label = _PLATFORM_LABELS.get(row['platform'], (row['platform'] or 'Source').title())
        lines += ["", f"{label} : {url}"]
        youtube = (row['youtube_url'] if 'youtube_url' in row.keys() else '') or ''
        if youtube.startswith('http'):
            lines.append(f"YouTube : {youtube}")
    lines += ["", (
        f"No copyright infringement intended. All credit and rights belong to {artist}. "
        f"Please support the original release."
    )]
    return "\n".join(lines) + "\n"


def _get_download_row_and_file(download_id: str, allow_dir: bool = False):
    db = get_db()
    try:
        row = db.execute(
            "SELECT * FROM downloads WHERE id = ?", (download_id,)
        ).fetchone()
    finally:
        db.close()
    if not row or not row['file_path']:
        raise HTTPException(404, "Download not found")
    file_path = Path(row['file_path']).resolve()
    _assert_within_upload_folder(file_path)
    if not (file_path.is_file() or (allow_dir and file_path.is_dir())):
        raise HTTPException(410, "File has been cleaned up")
    return row, file_path


@app.get("/api/download/{download_id}/chapters")
async def download_chapters(download_id: str):
    """Embedded chapters of a merged download, with YouTube-ready timestamps."""
    _, file_path = _get_download_row_and_file(download_id)
    loop = asyncio.get_running_loop()
    chapters = await loop.run_in_executor(None, _read_file_chapters, file_path)
    return {'chapters': chapters}


@app.get("/api/download/{download_id}/description.md")
async def download_description_md(download_id: str):
    """Markdown description: heading, tracklist (merged albums only), source
    link, release date, hashtags and a credit/disclaimer line."""
    from fastapi.responses import Response

    # allow_dir: separate-track albums are folders — their description has no
    # tracklist/timestamps, but source, lyrics, tags and credits still apply.
    row, file_path = _get_download_row_and_file(download_id, allow_dir=True)
    chapters = []
    if row['is_concatenated'] and file_path.is_file():
        loop = asyncio.get_running_loop()
        chapters = await loop.run_in_executor(None, _read_file_chapters, file_path)

    md = _safe_description_md(row, chapters)
    return Response(
        content=md,
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="description.md"'},
    )


def _attachment(name: str) -> dict:
    from urllib.parse import quote
    ascii_name = name.encode('ascii', 'replace').decode().replace('"', "'")
    return {'Content-Disposition':
            f"attachment; filename=\"{ascii_name}\"; "
            f"filename*=UTF-8''{quote(name.encode('utf-8'), safe='')}"}


def _send_file(path: Path, request: Request, media_type: str, headers: dict,
               version: str = '', delete_after: bool = False) -> StreamingResponse:
    """A file in the pieces that are asked for, so a player can jump around in
    it and an interrupted download can go on. FileResponse in this Starlette
    version doesn't do ranges."""
    stat = path.stat()
    size = stat.st_size
    etag = f'"{version or f"{stat.st_mtime_ns:x}-{size:x}"}"'
    start, end, status = 0, size - 1, 200
    headers = {**headers, 'Accept-Ranges': 'bytes', 'ETag': etag}
    asked = re.fullmatch(r'bytes=(\d*)-(\d*)', request.headers.get('range', '').strip())
    # If-Range: go on only if it is still the same file, else start over.
    if asked and any(asked.groups()) and request.headers.get('if-range', etag) == etag:
        first, last = asked.groups()
        if first:
            start = int(first)
            end = min(int(last), size - 1) if last else size - 1
        else:
            start = max(0, size - int(last))   # the last N bytes
        if start > end or start >= size:
            if delete_after:
                path.unlink(missing_ok=True)
            raise HTTPException(416, "Range not satisfiable",
                                headers={'Content-Range': f'bytes */{size}'})
        status = 206
        headers['Content-Range'] = f'bytes {start}-{end}/{size}'
    headers['Content-Length'] = str(end - start + 1)

    def pieces():
        left = end - start + 1
        try:
            with open(path, 'rb') as f:
                f.seek(start)
                while left > 0:
                    chunk = f.read(min(262144, left))
                    if not chunk:
                        break
                    left -= len(chunk)
                    yield chunk
        finally:
            if delete_after:
                path.unlink(missing_ok=True)

    return StreamingResponse(pieces(), status_code=status, media_type=media_type, headers=headers)


@app.get("/api/download/{download_id}/file")
async def get_file(download_id: str, request: Request):
    import zipfile, tempfile
    from backend.utils.validators import sanitize_filename

    db = get_db()
    try:
        row = db.execute(
            "SELECT * FROM downloads WHERE id = ?", (download_id,)
        ).fetchone()
    finally:
        db.close()

    if not row or not row['file_path']:
        raise HTTPException(404, "File not found")

    file_path = Path(row['file_path']).resolve()

    # Ensure the path is within the designated download folder
    _assert_within_upload_folder(file_path)

    if not file_path.exists():
        raise HTTPException(410, "File has been cleaned up — please download again.")

    artist = sanitize_filename(row['artist'] or '') or 'Unknown'
    title  = sanitize_filename(row['title']  or '') or 'Download'
    album  = sanitize_filename(row['album']  or row['title'] or '') or 'Album'
    is_playlist = bool(row['is_playlist'])

    include_description = _wants_description(row)

    # A lone file with nothing to bundle beside it doesn't need an archive.
    # Zipping it just forces an extract step before the track will play. An
    # album kept as separate tracks is a directory (browsers can't download
    # one), and description.md makes a second file — those still need the zip.
    if file_path.is_file() and not include_description:
        stem = album if is_playlist else title
        return _send_file(file_path, request, _media_type(file_path),
                          _attachment(f"{artist} - {stem}{file_path.suffix}"))

    zip_name = f"{artist} - {album}.zip" if is_playlist else f"{artist} - {title}.zip"

    tmp = tempfile.NamedTemporaryFile(suffix='.zip', delete=False)
    tmp.close()

    def build_zip():
        try:
            with zipfile.ZipFile(tmp.name, 'w', zipfile.ZIP_STORED) as zf:
                if file_path.is_file():
                    inner_ext = file_path.suffix
                    if is_playlist:
                        inner = f"{_title_only(album)}{inner_ext}"
                    else:
                        inner = f"{_title_only(title)}{inner_ext}"
                    zf.write(str(file_path), inner)

                elif file_path.is_dir():
                    for f, inner, stamp in _album_songs(file_path, row['platform']):
                        info = zipfile.ZipInfo.from_file(str(f), inner)
                        info.date_time = stamp
                        with open(str(f), 'rb') as src, zf.open(info, 'w') as dest:
                            shutil.copyfileobj(src, dest, 1024 * 1024)

                # Opt-in description.md. The tracklist section only exists for
                # merged single files (chapters live in the file); separate-track
                # downloads get the source/credits/hashtags without a tracklist.
                if include_description:
                    chapters = []
                    if row['is_concatenated'] and file_path.is_file():
                        chapters = _read_file_chapters(file_path)
                    zf.writestr(zipfile.ZipInfo('description.md', time.localtime(
                        file_path.stat().st_mtime)[:6]), _safe_description_md(row, chapters))
        except FileNotFoundError:
            raise

    loop = asyncio.get_running_loop()
    try:
        await loop.run_in_executor(None, build_zip)
    except FileNotFoundError:
        try:
            os.unlink(tmp.name)
        except Exception:
            pass
        raise HTTPException(410, "File has been cleaned up — please download again.")

    # The archive is made anew for every request, but from the same files it
    # comes out the same, so a download can go on in the next one.
    def fingerprint():
        with zipfile.ZipFile(tmp.name) as zf:
            parts = [(i.filename, i.file_size, i.CRC, i.date_time) for i in zf.infolist()]
        return hashlib.sha256(repr(parts).encode()).hexdigest()[:32]

    return _send_file(Path(tmp.name), request, 'application/zip', _attachment(zip_name),
                      version=await loop.run_in_executor(None, fingerprint), delete_after=True)


@app.get("/api/download/{download_id}/tracks")
async def list_tracks(download_id: str):
    db = get_db()
    try:
        row = db.execute(
            "SELECT file_path, is_playlist, is_concatenated FROM downloads WHERE id = ?",
            (download_id,),
        ).fetchone()
    finally:
        db.close()

    if not row or not row['file_path']:
        raise HTTPException(404, "Download not found")

    if row['is_concatenated']:
        raise HTTPException(
            400, "Download was concatenated into a single file — use Download File instead"
        )

    folder = Path(row['file_path']).resolve()
    _assert_within_upload_folder(folder)

    if not folder.is_dir():
        raise HTTPException(400, "This download is not a multi-track folder")

    MEDIA_EXTS = {'.mp3', '.m4a', '.aac', '.flac', '.ogg', '.opus', '.mp4', '.mkv', '.webm'}
    files = sorted(
        f for f in folder.iterdir()
        if f.is_file() and f.suffix.lower() in MEDIA_EXTS
    )
    return [
        {"name": f.name, "stem": _title_only(f.stem), "size": f.stat().st_size, "index": i + 1}
        for i, f in enumerate(files)
    ]


@app.get("/api/download/{download_id}/track/{filename:path}")
async def get_single_track(download_id: str, filename: str, request: Request):
    db = get_db()
    try:
        row = db.execute(
            "SELECT file_path FROM downloads WHERE id = ?", (download_id,)
        ).fetchone()
    finally:
        db.close()

    if not row or not row['file_path']:
        raise HTTPException(404, "Download not found")

    folder = Path(row['file_path']).resolve()
    _assert_within_upload_folder(folder)

    if not folder.is_dir():
        raise HTTPException(400, "Not a multi-track download")

    track_path = (folder / filename).resolve()

    # Security: resolved path must be inside the folder
    try:
        track_path.relative_to(folder)
    except ValueError:
        raise HTTPException(400, "Invalid track path")

    _assert_within_upload_folder(track_path)

    if not track_path.is_file():
        raise HTTPException(404, "Track file not found")

    return _send_file(track_path, request, _media_type(track_path),
                      _attachment(track_path.name))


_PLAYER_TYPES = {
    '.mp3': 'audio/mpeg', '.m4a': 'audio/mp4', '.aac': 'audio/aac', '.flac': 'audio/flac',
    '.ogg': 'audio/ogg', '.opus': 'audio/ogg', '.wav': 'audio/wav',
    '.mp4': 'video/mp4', '.webm': 'video/webm', '.mkv': 'video/x-matroska',
}


def _media_type(path: Path) -> str:
    return _PLAYER_TYPES.get(path.suffix.lower(), 'application/octet-stream')


@app.get("/api/download/{download_id}/play")
async def play(download_id: str, request: Request, track: str = Query("")):
    """The finished file for the player on the page, in the pieces it asks for."""
    path = _get_download_row_and_file(download_id, allow_dir=True)[1]
    if track:
        folder = path
        path = (folder / track).resolve()
        if not folder.is_dir() or path.parent != folder:
            raise HTTPException(400, "Invalid track")
    if not path.is_file():
        raise HTTPException(404, "File not found")
    kind = _PLAYER_TYPES.get(path.suffix.lower())
    if not kind:
        raise HTTPException(415, "This kind of file can't be played here")

    return _send_file(path, request, kind, {'Cache-Control': 'private, no-cache'})


@app.get("/api/queue")
async def queue():
    return get_queue()


@app.get("/api/history")
async def history(
    page: int = Query(1, ge=1),
    per_page: int = Query(50, ge=1, le=200),
    search: str = Query(""),
    sort_by: str = Query("completed_at"),
    sort_dir: str = Query("desc"),
    platform: str = Query(""),
    date_from: Optional[str] = Query(None),
    date_to: Optional[str] = Query(None),
):
    db = get_db()
    try:
        offset = (page - 1) * per_page
        where = ["1=1"]
        params = []

        if search:
            where.append("(title LIKE ? OR artist LIKE ?)")
            params += [f"%{search}%", f"%{search}%"]
        if platform:
            where.append("platform = ?")
            params.append(platform)
        if date_from:
            where.append("DATE(completed_at) >= ?")
            params.append(date_from)
        if date_to:
            where.append("DATE(completed_at) <= ?")
            params.append(date_to)

        valid_sorts = {'completed_at', 'title', 'artist', 'platform', 'file_size'}
        if sort_by not in valid_sorts:
            sort_by = 'completed_at'
        sort_dir = 'DESC' if sort_dir.lower() != 'asc' else 'ASC'

        count_row = db.execute(
            f"SELECT COUNT(*) FROM history WHERE {' AND '.join(where)}", params
        ).fetchone()
        total = count_row[0] if count_row else 0

        rows = db.execute(
            f"""SELECT * FROM history
                WHERE {' AND '.join(where)}
                ORDER BY {sort_by} {sort_dir}
                LIMIT ? OFFSET ?""",
            params + [per_page, offset]
        ).fetchall()

        items = [row_to_dict(r) for r in rows]

        # Flag rows whose file still exists on disk so the UI can offer a
        # download button only for downloads that weren't cleaned up yet.
        dl_ids = [i['download_id'] for i in items if i.get('download_id')]
        dl_rows = {}
        if dl_ids:
            placeholders = ','.join('?' * len(dl_ids))
            for r in db.execute(
                f"SELECT id, file_path, status FROM downloads WHERE id IN ({placeholders})",
                dl_ids,
            ):
                dl_rows[r['id']] = r
        for item in items:
            r = dl_rows.get(item.get('download_id'))
            item['available'] = bool(
                r and r['status'] == 'completed' and r['file_path']
                and Path(r['file_path']).exists()
            )

        return {
            'items': items,
            'total': total,
            'page': page,
            'per_page': per_page,
            'pages': (total + per_page - 1) // per_page,
        }
    finally:
        db.close()


@app.delete("/api/history", dependencies=[Depends(require_token)])
async def clear_history():
    db = get_db()
    try:
        db.execute("DELETE FROM history")
        db.commit()
    finally:
        db.close()
    return {"cleared": True}


@app.get("/api/statistics")
async def statistics():
    db = get_db()
    try:
        total_row = db.execute(
            "SELECT COUNT(*) as count, SUM(file_size) as size FROM history"
        ).fetchone()

        platform_rows = db.execute(
            """SELECT platform, COUNT(*) as count
               FROM history GROUP BY platform ORDER BY count DESC"""
        ).fetchall()

        artist_rows = db.execute(
            """SELECT artist, COUNT(*) as count
               FROM history GROUP BY artist ORDER BY count DESC LIMIT 10"""
        ).fetchall()

        rows = db.execute("""
            SELECT DATE(completed_at) as day, COUNT(*) as count
            FROM history
            WHERE DATE(completed_at) >= DATE('now', '-6 days')
            GROUP BY DATE(completed_at)
        """).fetchall()
        day_map = {r['day']: r['count'] for r in rows}
        # SQLite's DATE('now') and completed_at are UTC, so the labels must be
        # too — local time put late-evening downloads on the wrong day, or
        # dropped them from the chart, whenever TZ was set (BE-029).
        today = datetime.now(timezone.utc)
        days = [(today - timedelta(days=i)).strftime('%Y-%m-%d') for i in range(6, -1, -1)]
        activity = [{'date': d, 'count': day_map.get(d, 0)} for d in days]

        top_tracks = db.execute(
            """SELECT title, artist, COUNT(*) as downloads
               FROM history GROUP BY title, artist
               ORDER BY downloads DESC LIMIT 5"""
        ).fetchall()

        download_dir = Path(settings.UPLOAD_FOLDER)
        loop = asyncio.get_running_loop()

        def _calc_storage():
            return sum(
                f.stat().st_size for f in download_dir.rglob('*')
                if f.is_file() and not f.name.startswith('.')
                and not f.name.startswith('_tmp_')
                and '.cover_cache' not in f.parts
            ) if download_dir.exists() else 0

        total_storage = await loop.run_in_executor(None, _calc_storage)

        return {
            'total_downloads': total_row['count'] or 0,
            'total_size': total_row['size'] or 0,
            'total_size_display': format_file_size(total_row['size'] or 0),
            'storage_usage': total_storage,
            'storage_display': format_file_size(total_storage),
            'by_platform': [dict(r) for r in platform_rows],
            'top_artists': [dict(r) for r in artist_rows],
            'activity_7d': activity,
            'top_tracks': [dict(r) for r in top_tracks],
        }
    finally:
        db.close()


@app.post("/api/backup", dependencies=[Depends(require_token)])
async def backup(req: BackupRequest):
    result = await create_backup(req.date_from, req.date_to)
    return result


@app.post("/api/backup/upload", dependencies=[Depends(require_token)])
async def upload_backup(request: Request):
    """The backup's zip as the request body."""
    try:
        return await add_backup(request.stream())
    except BackupError as e:
        raise HTTPException(400, str(e))


@app.post("/api/backup/{backup_id}/restore", dependencies=[Depends(require_token)])
async def restore(backup_id: str):
    try:
        return await restore_backup(backup_id)
    except BackupError as e:
        raise HTTPException(400, str(e))


@app.get("/api/backup")
async def list_backups():
    return get_backup_list()


@app.delete("/api/backup/{backup_id}", dependencies=[Depends(require_token)])
async def del_backup(backup_id: str):
    ok = delete_backup(backup_id)
    return {"deleted": ok}


@app.get("/api/backup/{backup_id}/download")
async def download_backup(backup_id: str):
    db = get_db()
    try:
        row = db.execute("SELECT path, filename FROM backups WHERE id = ?", (backup_id,)).fetchone()
    finally:
        db.close()

    if not row:
        raise HTTPException(404, "Backup not found")

    backup_root = Path(settings.BACKUP_FOLDER).resolve()
    backup_path = Path(row['path']).resolve()
    try:
        backup_path.relative_to(backup_root)
    except ValueError:
        raise HTTPException(403, "Access denied")

    if not backup_path.exists():
        raise HTTPException(404, "Backup file missing")

    return FileResponse(path=str(backup_path), filename=row['filename'], media_type='application/zip')


@app.get("/api/thumbnail")
async def thumbnail_proxy(url: str = Query(...), request: Request = None):

    ip = _get_client_ip(request) if request else "unknown"
    if not _rate_check(ip, limit=120, window=60):
        raise HTTPException(429, "Too many requests")

    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or parsed.netloc not in ALLOWED_THUMBNAIL_HOSTS:
        raise HTTPException(400, "URL not permitted")

    try:
        origin = f"{parsed.scheme}://{parsed.netloc}"

        headers = {
            'User-Agent': (
                'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                'AppleWebKit/537.36 (KHTML, like Gecko) '
                'Chrome/120.0.0.0 Safari/537.36'
            ),
            'Accept': 'image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8',
            'Accept-Language': 'en-US,en;q=0.9',
            'Referer': origin + '/',
            'Sec-Fetch-Dest': 'image',
            'Sec-Fetch-Mode': 'no-cors',
            'Sec-Fetch-Site': 'cross-site',
        }

        session = _http_session
        if not session:
            raise HTTPException(503, "Service not ready")
        from backend.image_processor import thumbnail_candidates
        # YouTube's advertised maxres thumbnail often doesn't exist; walk
        # down to one that does instead of showing a broken image.
        candidates = [
            c for c in thumbnail_candidates(url)
            if urlparse(c).netloc in ALLOWED_THUMBNAIL_HOSTS
        ] or [url]
        for i, candidate in enumerate(candidates):
            resp = await session.get(
                candidate,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=15),
                allow_redirects=True,
            )
            if resp.status == 404 and i + 1 < len(candidates):
                resp.release()
                continue
            break
        async with resp:
            if resp.status != 200:
                app_logger.warning(f"Thumbnail proxy: upstream {resp.status} for {url}")
                raise HTTPException(502, f"Could not load thumbnail (upstream: {resp.status})")

            content_type = resp.headers.get('Content-Type', '').split(';')[0].strip()
            if not content_type.startswith('image/'):
                app_logger.warning(
                    f"Thumbnail proxy: upstream returned non-image "
                    f"content-type {content_type!r} for {url}"
                )
                raise HTTPException(502, "Upstream returned non-image content")

            data = await resp.read()

        return StreamingResponse(
            iter([data]),
            media_type=content_type,
            headers={
                'Cache-Control': 'public, max-age=3600',
                'Access-Control-Allow-Origin': '*',
            }
        )
    except HTTPException:
        raise
    except aiohttp.ClientError as e:
        app_logger.warning(f"Thumbnail proxy error for {url}: {e}")
        raise HTTPException(502, f"Could not fetch thumbnail: {e}")


@app.post("/api/cover/upload", dependencies=[Depends(require_token)])
async def upload_cover(file: UploadFile = File(...), request: Request = None):
    ip = _get_client_ip(request) if request else "unknown"
    if not _rate_check(ip, limit=20, window=60):
        raise HTTPException(429, "Too many uploads — please wait")
    if not file.content_type or not file.content_type.startswith("image/"):
        raise HTTPException(400, "File must be an image")

    # Bounded read: never pull more than limit+1 bytes into memory, whatever
    # the client claims. The ASGI body cap below stops the transfer itself.
    data = await file.read(settings.max_upload_size_bytes + 1)
    if len(data) > settings.max_upload_size_bytes:
        raise HTTPException(400, f"Image must be under {settings.MAX_UPLOAD_SIZE_MB} MB")

    CUSTOM_COVER_DIR.mkdir(parents=True, exist_ok=True)

    ext = Path(file.filename).suffix.lower() if file.filename else ".jpg"
    if ext not in (".jpg", ".jpeg", ".png", ".webp", ".gif"):
        ext = ".jpg"

    cover_id = str(uuid.uuid4())
    dest = CUSTOM_COVER_DIR / f"{cover_id}{ext}"
    dest.write_bytes(data)

    return {"cover_id": cover_id, "filename": file.filename or "image"}


@app.get("/api/cover/upload/{cover_id}")
async def serve_cover(cover_id: str):
    if not is_valid_uuid(cover_id):
        raise HTTPException(400, "Invalid cover_id")
    cover_dir = CUSTOM_COVER_DIR.resolve()
    matches = list(cover_dir.glob(f"{cover_id}.*"))
    if not matches:
        raise HTTPException(404, "Cover not found")
    match_path = matches[0].resolve()
    # Belt-and-suspenders path containment check after UUID validation
    _assert_within_cover_dir(match_path)
    return FileResponse(str(match_path))


@app.delete("/api/cover/upload/{cover_id}", dependencies=[Depends(require_token)])
async def delete_cover(cover_id: str):
    if not is_valid_uuid(cover_id):
        raise HTTPException(400, "Invalid cover_id")
    cover_dir = CUSTOM_COVER_DIR.resolve()
    removed = 0
    for match in cover_dir.glob(f"{cover_id}.*"):
        _assert_within_cover_dir(match.resolve())
        try:
            match.unlink()
            removed += 1
        except OSError:
            pass
    return {"deleted": removed > 0}


def _sniff_image_mime(path: str) -> str:
    """MIME type from the image's own bytes; JPEG if it can't be read."""
    try:
        from PIL import Image as _PILImage
        with _PILImage.open(path) as im:
            return _PILImage.MIME.get(im.format, 'image/jpeg')
    except Exception:
        return 'image/jpeg'


@app.post("/api/cover/preview", dependencies=[Depends(require_token)])
async def cover_preview(req: CoverPreviewRequest, request: Request = None):
    from backend.image_processor import (
        download_cover_image, process_cover_image
    )
    ip = _get_client_ip(request) if request else "unknown"
    # The preview follows every shape and size change, so it is called often.
    if not _rate_check(f"preview:{ip}", limit=60, window=60):
        raise HTTPException(429, "Too many requests — please wait")

    if not req.thumbnail_url and not req.cover_id:
        raise HTTPException(400, "Provide thumbnail_url or cover_id")

    cover = None
    tmp_path = None

    if req.cover_id:
        cover_dir = CUSTOM_COVER_DIR.resolve()
        matches = list(cover_dir.glob(f"{req.cover_id}.*"))
        if not matches:
            raise HTTPException(404, "Uploaded cover not found")
        match_path = matches[0].resolve()
        _assert_within_cover_dir(match_path)
        cover = str(match_path)
    else:
        import tempfile
        with tempfile.NamedTemporaryFile(suffix='.jpg', delete=False) as tmp_f:
            tmp_path = tmp_f.name

    try:
        if not cover:
            cover = await download_cover_image(req.thumbnail_url, tmp_path)
        if not cover:
            raise HTTPException(400, "Could not download thumbnail")

        processed = await process_cover_image(
            cover, req.ratio, req.resolution, background=req.background, blur=req.blur)

        import base64
        with open(processed, 'rb') as f:
            raw = f.read()
            b64 = base64.b64encode(raw).decode()

        ext = os.path.splitext(processed)[1].lower()
        mime_map = {'.jpg': 'image/jpeg', '.jpeg': 'image/jpeg',
                    '.png': 'image/png', '.webp': 'image/webp', '.gif': 'image/gif'}
        mime_type = mime_map.get(ext)
        if not mime_type:
            # Pillow rather than imghdr, which Python 3.13 removed.
            mime_type = _sniff_image_mime(processed)

        size = os.path.getsize(processed)

        # Read back from the files, so the preview shows the real size and
        # knows whether there is any background to choose.
        w = h = None
        padded = False
        try:
            from PIL import Image as _PILImage
            with _PILImage.open(processed) as _im:
                w, h = _im.size
            with _PILImage.open(cover) as _im:
                padded = abs(_im.width / _im.height - w / h) > 0.02 * w / h
        except Exception:
            pass

        return {
            'preview': f"data:{mime_type};base64,{b64}",
            'dimensions': f"{w}x{h}" if w else "original",
            'size': format_file_size(size),
            'padded': padded,
        }
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass


frontend_path = Path(__file__).parent.parent / "frontend"

if frontend_path.exists():
    app.mount("/assets", StaticFiles(directory=str(frontend_path / "assets")), name="assets")
    app.mount("/components", StaticFiles(directory=str(frontend_path / "components")), name="components")

    @app.get("/styles.css")
    async def styles():
        return FileResponse(str(frontend_path / "styles.css"), media_type="text/css")

    @app.get("/app.js")
    async def appjs():
        return FileResponse(str(frontend_path / "app.js"), media_type="application/javascript")

    @app.get("/", include_in_schema=False)
    @app.get("/{full_path:path}", include_in_schema=False)
    async def serve_frontend(full_path: str = ""):
        # The SPA fallback must not swallow API typos: an unknown /api/ path
        # answered 200 with index.html, which clients then failed to parse.
        if full_path == "api" or full_path.startswith("api/"):
            raise HTTPException(404, "Not found")
        return FileResponse(str(frontend_path / "index.html"))
