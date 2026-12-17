import asyncio
import ctypes
import datetime
import difflib
import hashlib
import hmac
import httpx
import json
import logging
import math
import os
import queue
import random
import re
import requests
import secrets
import shutil
import socket
import sqlite3
import string
import sys
import threading
import time
import traceback
import urllib.parse
import urllib.request
from fastapi import FastAPI, Request, Query, Depends, HTTPException, Header, Cookie, WebSocket, WebSocketDisconnect, BackgroundTasks
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from collections import defaultdict, deque
from logging.handlers import RotatingFileHandler
from pydantic import BaseModel
from typing import Optional, List, Any

from matching import find_existing_rows, classify_watch, normalize_kodi_ids

#v8

# --- IN-MEMORY DNS CACHE ---
# Prevents router DNS rate-limiting and EAI_AGAIN (Temporary failure in name resolution)
# during high-volume TMDB rescans by caching resolved hostnames in RAM.
_orig_getaddrinfo = socket.getaddrinfo
_dns_cache = {}
_dns_lock = threading.Lock()

def _cached_getaddrinfo(host, port, *args, **kwargs):
    now = time.time()
    cache_key = (host, port, args, tuple(sorted(kwargs.items())))
    with _dns_lock:
        if cache_key in _dns_cache:
            entry = _dns_cache[cache_key]
            # Fresh cache hit (valid for 1 hour)
            if now - entry["timestamp"] < 3600:
                return entry["result"]

    try:
        res = _orig_getaddrinfo(host, port, *args, **kwargs)
        with _dns_lock:
            _dns_cache[cache_key] = {"result": res, "timestamp": now}
        return res
    except socket.gaierror as e:
        # Fallback to cached IPs if router/upstream DNS refuses resolution
        with _dns_lock:
            if cache_key in _dns_cache:
                print(f"⚠️ [DNS Cache] Lookup failed for {host} ({e}). Using cached IP.", flush=True)
                return _dns_cache[cache_key]["result"]
            for k, entry in _dns_cache.items():
                if k[0] == host and entry.get("result"):
                    adapted = []
                    for fam, typ, proto, canon, sockaddr in entry["result"]:
                        if isinstance(sockaddr, tuple) and len(sockaddr) >= 2:
                            new_sockaddr = (sockaddr[0], port) + sockaddr[2:]
                            adapted.append((fam, typ, proto, canon, new_sockaddr))
                        else:
                            adapted.append((fam, typ, proto, canon, sockaddr))
                    print(f"⚠️ [DNS Cache] Lookup failed for {host} ({e}). Using previous IP for host.", flush=True)
                    return adapted
        raise

socket.getaddrinfo = _cached_getaddrinfo
# --- END IN-MEMORY DNS CACHE ---

# WebSocket Manager for real-time events
class ConnectionManager:
    def __init__(self):
        self.active_connections: List[WebSocket] = []

    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        self.active_connections.append(websocket)

    def disconnect(self, websocket: WebSocket):
        if websocket in self.active_connections:
            self.active_connections.remove(websocket)

    async def broadcast(self, message: str):
        for connection in self.active_connections:
            try:
                await connection.send_text(message)
            except Exception:
                pass

manager = ConnectionManager()

BASE_DIR = os.getenv("BASE_DIR", os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.getenv("DATA_DIR", ".")
ENV_PATH = os.path.join(DATA_DIR, ".env")
DB_PATH = os.path.join(DATA_DIR, "sync.db")
SETTINGS_FILE = os.path.join(DATA_DIR, "plex_settings.json")
LOG_FILE = os.path.join(DATA_DIR, "syncpk.log")
CACHE_PATH = os.path.join(DATA_DIR, "cache") 

# Shared state for background rescan task
rescan_status = {"running": False, "done": False}



logging.basicConfig(
    handlers=[RotatingFileHandler(LOG_FILE, maxBytes=5*1024*1024, backupCount=1, encoding='utf-8')],
    level=logging.INFO,
    format='%(message)s'
)

def sanitize_log(msg: Any) -> str:
    if not msg:
        return ""
    s = str(msg)
    try:
        for secret_name in ("PLEX_TOKEN", "TMDB_API_KEY", "OMDB_API_KEY", "MDBLIST_API_KEY"):
            secret_val = globals().get(secret_name)
            if secret_val:
                s = s.replace(secret_val, "***")
    except Exception:
        pass
    s = re.sub(r'X-Plex-Token=[a-zA-Z0-9_-]+', 'X-Plex-Token=***', s, flags=re.IGNORECASE)
    s = re.sub(r'api_?key=[a-zA-Z0-9_-]+', 'apikey=***', s, flags=re.IGNORECASE)
    s = re.sub(r'(WEB_HASH[=:][\s]*)[^\s&"\']+', r'\1[REDACTED]', s, flags=re.IGNORECASE)
    s = re.sub(r'(WEB_PASSWORD[=:][\s]*)[^\s&"\']+', r'\1[REDACTED]', s, flags=re.IGNORECASE)
    return s

class _SanitizingLogFilter(logging.Filter):
    def filter(self, record):
        record.msg = sanitize_log(record.getMessage())
        record.args = ()
        return True

for _h in logging.getLogger().handlers:
    _h.addFilter(_SanitizingLogFilter())
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

class DualLogger(object):
    def __init__(self, is_stderr=False):
        self.terminal = sys.stderr if is_stderr else sys.__stdout__
        self.logger = logging.getLogger('SyncPK')
        self.buf = ""
        self.lock = threading.Lock()
        
    def write(self, message):
        clean_msg = sanitize_log(message)
        with self.lock:
            self.terminal.write(clean_msg)
        self.terminal.flush()
        self.buf += clean_msg
        if '\n' in self.buf:
            lines = self.buf.split('\n')
            for line in lines[:-1]:
                if line.strip():
                    self.logger.info(line.strip())
            self.buf = lines[-1]
            
    def flush(self):
        with self.lock:
            self.terminal.flush()
        if self.buf.strip():
            self.logger.info(self.buf.strip())
            self.buf = ""

sys.stdout = DualLogger(is_stderr=False)
sys.stderr = DualLogger(is_stderr=True)

#### TODOLIST ####

# last minute found: python plex api: https://github.com/pushingkarmaorg/python-plexapi
# check the plex api of the previous proyect
# delete or replace the "x-plex-client-identifier" header, problably is not needed.
# add the watchlist option, we can have it in dashboard and when one of the whatchlist items is added to bd, automatically deleted from watchlist
# more statistics options
# maybe a small mark in the dashboard to see what items are not in the plex library anymore (need to see how we can detect when the user delete something in plex)
# manual option to re-scan the plex library to import in our local db
# Currently, clicking a card opens its TMDb link. Future idea: when scraping, download all
# required info: original title, director, actors, etc. and store in a dedicated scraping table (including artwork links),
# keeping a foreign key in the main record.
# When clicked, open an internal view showing all metadata.
# If appearance settings change, automatically reload the UI upon saving and apply changes to cards.

# Future tool: scan download history to recover movies and auto-create watch records in DB,
# then scrobble them to Plex if needed.

#### DONE ####

# Implement check to verify if the user has Plex Pass via user info API.
# Auto-update from repository with optional confirmation or parameter.
# FUTURE UI CONFIGURATIONS (To add in config or UI Dashboard):
# - SIZES: Card width and height (Poster and Fanart) to adjust to taste.
# - ARTWORK PREFERENCE: Use episode-specific fanart/poster or enforce show/season artwork.
# - TYPOGRAPHY: 
    # * Font selection (Google Fonts or system fonts integration).
    # * Individual sizes and colors for: Title, Subtitle, Time, and Date header.
# - COLORS & SHAPES:
    # * General application background color.
    # * Primary accent color (replace current default).
    # * Component colors (combobox/dropdowns).
    # * Floating action button color (bottom-right menu).
    # * Background blur level and opacity (glassmorphism effect).
    # * Rounded vs sharp corners (border-radius).
# - LAYOUT: 
    # * Spacing between cards (grid gap).
    # * Show/hide specific metadata (e.g. hide duration or subtitle).
    # * Date format (e.g. DD/MM/YYYY vs MM/DD/YYYY).


# Manual .env fallback
if os.path.exists(ENV_PATH):
    with open(ENV_PATH, "r") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, val = line.split("=", 1)
                os.environ[key.strip()] = val.strip().strip('"').strip("'")



app = FastAPI()

@app.websocket("/ws/updates")
async def websocket_endpoint(websocket: WebSocket):
    if WEB_HASH:
        session = websocket.cookies.get("syncpk_session")
        if not session or not is_valid_session(session):
            await websocket.close(code=1008)
            return
    await manager.connect(websocket)
    try:
        while True:
            msg = await websocket.receive_text()
            if msg == "ping":
                try:
                    await websocket.send_text("pong")
                except Exception:
                    pass
    except WebSocketDisconnect:
        manager.disconnect(websocket)

# --- SETUP GUARD MIDDLEWARE ---
# Blocks all /api/* calls (except /api/setup) when the .env has not been created yet.
@app.middleware("http")
async def setup_guard(request, call_next):
    path = request.url.path
    if not os.path.exists(ENV_PATH):
        # Allow: setup endpoint, time healthcheck, static assets, and the root HTML route
        if path.startswith("/api/") and not path.startswith("/api/setup") and path != "/api/time":
            return JSONResponse(
                status_code=403,
                content={"error": "SyncPK is not configured yet. Complete the setup wizard first."}
            )
    return await call_next(request)

# --- CUSTOM ACCESS LOG MIDDLEWARE ---

access_logger = logging.getLogger("syncpk.access")

@app.middleware("http")
async def access_log_middleware(request, call_next):
    start_time = time.time()
    response = await call_next(request)
    
    path = request.url.path
    # Prevent spam in physical logs if there is no error
    if response.status_code in [200, 304] and (path.startswith("/cache/") or path.startswith("/static/") or path == "/favicon.ico"):
        return response
        
    process_time = (time.time() - start_time) * 1000
    client_ip = request.client.host if request.client else "127.0.0.1"
    
    access_logger.info(f'{client_ip} - "{request.method} {path} HTTP/1.1" {response.status_code} ({process_time:.2f}ms)')
    
    return response

# --- PLEX & SECURITY CONFIGURATION ---
PLEX_URL = os.getenv("PLEX_URL", "")
PLEX_TOKEN = os.getenv("PLEX_TOKEN", "")
TMDB_API_KEY = os.getenv("TMDB_API_KEY", "")
OMDB_API_KEY = os.getenv("OMDB_API_KEY", "")  # OMDb ratings (IMDb, RT, Metacritic)
MDBLIST_API_KEY = os.getenv("MDBLIST_API_KEY", "")  # MDBList ratings (IMDb, RT, Metacritic)
SALT = os.getenv("SALT", "")          # Used for API token verification (SHA-256, high-entropy token)
WEB_SALT = os.getenv("WEB_SALT", "")  # Dedicated salt for the web password (scrypt KDF)
WEB_HASH = os.getenv("WEB_HASH", "")
API_HASH = os.getenv("API_HASH", "")
HAS_PLEX_PASS = os.getenv("HAS_PLEX_PASS", "false").lower() == "true"
PLEX_CLIENT_ID = os.getenv("PLEX_CLIENT_ID", "syncpk-default")
FANART_MASK_OPACITY = os.getenv("FANART_MASK_OPACITY", "0.3")
DELETED_HISTORY_RETENTION_DAYS = int(os.getenv("DELETED_HISTORY_RETENTION_DAYS", "1095"))

plex_headers = {"Accept": "application/json", "X-Plex-Token": PLEX_TOKEN}

def reload_settings():
    """Re-read all global security/config variables from the .env file.
    Call this any time the .env is written (setup wizard, save config, restore)."""
    global PLEX_URL, PLEX_TOKEN, TMDB_API_KEY, OMDB_API_KEY, MDBLIST_API_KEY, SALT, WEB_SALT, WEB_HASH, \
           API_HASH, HAS_PLEX_PASS, PLEX_CLIENT_ID, FANART_MASK_OPACITY, \
           DELETED_HISTORY_RETENTION_DAYS, TRUST_PROXY, _my_plex_account_id, plex_headers
    # Re-parse .env into os.environ first
    if os.path.exists(ENV_PATH):
        with open(ENV_PATH, "r", encoding="utf-8") as _f:
            for _line in _f:
                _line = _line.strip()
                if _line and not _line.startswith("#") and "=" in _line:
                    _k, _v = _line.split("=", 1)
                    os.environ[_k.strip()] = _v.strip().strip('"').strip("'")
    # Reassign all globals
    PLEX_URL           = os.getenv("PLEX_URL", "")
    PLEX_TOKEN         = os.getenv("PLEX_TOKEN", "")
    TMDB_API_KEY       = os.getenv("TMDB_API_KEY", "")
    OMDB_API_KEY       = os.getenv("OMDB_API_KEY", "")
    MDBLIST_API_KEY    = os.getenv("MDBLIST_API_KEY", "")
    SALT               = os.getenv("SALT", "")
    WEB_SALT           = os.getenv("WEB_SALT", "")
    WEB_HASH           = os.getenv("WEB_HASH", "")
    API_HASH           = os.getenv("API_HASH", "")
    HAS_PLEX_PASS      = os.getenv("HAS_PLEX_PASS", "false").lower() == "true"
    PLEX_CLIENT_ID     = os.getenv("PLEX_CLIENT_ID", "syncpk-default")
    FANART_MASK_OPACITY = os.getenv("FANART_MASK_OPACITY", "0.3")
    DELETED_HISTORY_RETENTION_DAYS = int(os.getenv("DELETED_HISTORY_RETENTION_DAYS", "1095"))
    plex_headers       = {"Accept": "application/json", "X-Plex-Token": PLEX_TOKEN}
    TRUST_PROXY        = os.getenv("TRUST_PROXY", "false").lower() == "true"
    _my_plex_account_id = None  # Force re-detection if Plex URL/Token changed

# Session auth for the Web Dashboard (the cookie holds an HMAC, never a password hash)
def _load_or_create_session_secret() -> str:
    path = os.path.join(DATA_DIR, ".session_secret")
    try:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                val = f.read().strip()
            if len(val) >= 32:
                return val
    except Exception:
        pass
    val = secrets.token_hex(32)
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(val)
        if os.name != "nt":
            os.chmod(path, 0o600)
    except Exception as e:
        print(f"⚠️ Could not persist session secret: {e}")
    return val

SESSION_SECRET = _load_or_create_session_secret()

def make_session_cookie() -> str:
    return hmac.new(SESSION_SECRET.encode(), b"syncpk_dashboard_auth", hashlib.sha256).hexdigest()

def is_valid_session(cookie_val: Optional[str]) -> bool:
    if not cookie_val or not isinstance(cookie_val, str):
        return False
    return hmac.compare_digest(cookie_val, make_session_cookie())

_basic_failures = []

def _check_basic_rate_limit():
    now = time.time()
    _basic_failures[:] = [t for t in _basic_failures if now - t < 300]
    if len(_basic_failures) >= 20:
        raise HTTPException(status_code=429, detail="Too many failed attempts. Try again in 5 minutes.")

def verify_api_key(
    authorization: str = Header(None),
    syncpk_session: str = Cookie(None)
):
    if not WEB_HASH:
        raise HTTPException(status_code=401, detail="Setup incomplete: Password not configured")
    
    token = None
    
    # 1. Try reading from Header (for external API clients or Kodi)
    if authorization and authorization.startswith("Basic "):
        token = authorization.replace("Basic ", "").strip()
        
    # 2. Try reading from Cookie (for web dashboard)
    elif syncpk_session:
        if is_valid_session(syncpk_session):
            return True
        raise HTTPException(status_code=401, detail="Invalid Session Cookie")
    
    # If header authentication is provided, verify against API_HASH or WEB_HASH (scrypt / SHA-256)
    if token:
        _check_basic_rate_limit()
        if API_HASH:
            token_sha = hashlib.sha256((token + SALT).encode()).hexdigest()
            if hmac.compare_digest(token_sha, API_HASH):
                return True
        if WEB_SALT:
            token_hash = hashlib.scrypt(
                token.encode(),
                salt=WEB_SALT.encode(),
                n=16384, r=8, p=1
            ).hex()
        else:
            token_hash = hashlib.sha256((token + SALT).encode()).hexdigest()
        if hmac.compare_digest(token_hash, WEB_HASH):
            return True
            
    if token:
        _basic_failures.append(time.time())
    raise HTTPException(status_code=401, detail="Missing or invalid authentication")

def verify_webhook_token(token: Optional[str] = Query(None)):
    if not API_HASH:
        raise HTTPException(status_code=401, detail="Webhook security token not configured")
        
    if not token:
        raise HTTPException(status_code=401, detail="Missing webhook token")
        
    token_hash = hashlib.sha256((token + SALT).encode()).hexdigest()
    if not hmac.compare_digest(token_hash, API_HASH):
        raise HTTPException(status_code=401, detail="Invalid API Token")
    return True



def get_db_connection():
    conn = sqlite3.connect(DB_PATH, timeout=20, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    return conn

def init_db():
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS watch_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            media_type TEXT,
            title TEXT,
            show_title TEXT,
            season INTEGER,
            episode INTEGER,
            
            -- PLAYER INTERNAL IDS --
            plex_guid TEXT,
            plex_show_guid TEXT,
            kodi_id INTEGER,
            kodi_show_id INTEGER,
            
            -- GLOBAL IDS --
            imdb_id TEXT,
            tmdb_id TEXT,
            tvdb_id TEXT,
            show_imdb_id TEXT,
            show_tmdb_id TEXT,
            show_tvdb_id TEXT,
            
            watched_at TEXT,
            origin TEXT,
            created_at TEXT,
            duration INTEGER DEFAULT 0,
            poster_path TEXT,
            fanart_path TEXT,
            year INTEGER DEFAULT NULL,
            show_year INTEGER DEFAULT NULL
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS deleted_history (
            id INTEGER PRIMARY KEY,
            media_type TEXT,
            title TEXT,
            show_title TEXT,
            season INTEGER,
            episode INTEGER,
            tmdb_id TEXT,
            show_tmdb_id TEXT,
            deleted_at TEXT
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS deleted_history_acks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            deleted_history_id INTEGER NOT NULL,
            client_id TEXT NOT NULL,
            acked_at TEXT NOT NULL,
            UNIQUE(deleted_history_id, client_id)
        )
    """)
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_deleted_acks_client
        ON deleted_history_acks(client_id, deleted_history_id)
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_watch_history_imdb ON watch_history(imdb_id)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_watch_history_tvdb ON watch_history(tvdb_id)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_watch_history_show_tmdb ON watch_history(show_tmdb_id, season, episode)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_watch_history_show_title ON watch_history(show_title, season, episode)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_watch_history_kodi_id ON watch_history(kodi_id)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_watch_history_tmdb ON watch_history(tmdb_id)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_watch_history_plex_guid ON watch_history(plex_guid)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_watch_history_watched_at ON watch_history(watched_at)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_watch_history_created_at ON watch_history(created_at)")
    cursor.execute("""
        CREATE TRIGGER IF NOT EXISTS trg_cleanup_deleted_movie
        AFTER INSERT ON watch_history
        WHEN new.media_type = 'movie'
        BEGIN
            DELETE FROM deleted_history 
            WHERE media_type = 'movie' 
              AND (tmdb_id = new.tmdb_id OR (tmdb_id IS NULL AND title = new.title));
        END;
    """)
    cursor.execute("""
        CREATE TRIGGER IF NOT EXISTS trg_cleanup_deleted_episode
        AFTER INSERT ON watch_history
        WHEN new.media_type = 'episode'
        BEGIN
            DELETE FROM deleted_history 
            WHERE media_type = 'episode' 
              AND (show_tmdb_id = new.show_tmdb_id OR (show_tmdb_id IS NULL AND show_title = new.show_title))
              AND season = new.season 
              AND episode = new.episode;
        END;
    """)
    # Cleanup old tombstones based on retention setting
    try:
        tombstone_cutoff = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=DELETED_HISTORY_RETENTION_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
        cursor.execute("DELETE FROM deleted_history WHERE deleted_at < ?", (tombstone_cutoff,))
    except Exception as e:
        print(f"Error cleaning up tombstones: {e}")

    conn.commit()
    conn.close()

init_db()


os.makedirs(os.path.join(CACHE_PATH, "posters"), exist_ok=True)
os.makedirs(os.path.join(CACHE_PATH, "fanarts"), exist_ok=True)

# --- UNIFIED ARTWORK LOGIC ---

def tmdb_get(url, **kwargs):
    headers = kwargs.get("headers", {})
    if len(TMDB_API_KEY) > 40:
        headers["Authorization"] = f"Bearer {TMDB_API_KEY}"
        if "?" in url:
            url = re.sub(r"&?api_key=[^&]+", "", url)
            url = url.replace("?&", "?").rstrip("?")
    else:
        if "?" not in url:
            url += f"?api_key={TMDB_API_KEY}"
        elif "api_key=" not in url:
            url += f"&api_key={TMDB_API_KEY}"
    kwargs["headers"] = headers
    kwargs.setdefault("timeout", 15)
    return requests.get(url, **kwargs)

def _get_tmdb_size(desired_px, valid_sizes):
    for size in valid_sizes:
        if size == 'original': return size
        try:
            px = int(size[1:])
            if px >= desired_px: return size
        except Exception: pass
    return 'original'

def _get_artwork_sizes(poster_pref, fanart_pref, is_episode):
    poster_q = os.getenv("POSTER_QUALITY", "w185")
    fanart_q = os.getenv("FANART_QUALITY", "w300")
    ui_poster_w = int(os.getenv("UI_POSTER_W", "108"))
    ui_fanart_w = int(os.getenv("UI_FANART_W", "288"))

    p_size = poster_q
    if poster_q == "dynamic":
        p_size = _get_tmdb_size(ui_poster_w, ['w92', 'w154', 'w185', 'w342', 'w500', 'w780', 'original'])

    f_size = fanart_q
    if fanart_q == "dynamic":
        if is_episode:
            f_size = _get_tmdb_size(ui_fanart_w, ['w92', 'w185', 'w300', 'original'])
        else:
            f_size = _get_tmdb_size(ui_fanart_w, ['w300', 'w780', 'w1280', 'original'])
            
    return p_size, f_size

def _extract_filename(tmdb_id, is_poster, media_type, show_tmdb_id, season, episode, p_size, f_size):
    sync_lang = os.getenv("SYNC_LANGUAGE", "en")
    poster_pref = os.getenv("POSTER_PREF", "show")
    fanart_pref = os.getenv("FANART_PREF", "episode")
    pref_tag = poster_pref if is_poster else fanart_pref
    
    if media_type == "movie": 
        size_str = p_size if is_poster else f_size
        return f"movie_{tmdb_id}_{sync_lang}_{size_str}.jpg"
        
    if is_poster:
        return f"show_{show_tmdb_id}_s{season}_poster_{pref_tag}_{sync_lang}_{p_size}.jpg" if pref_tag == "season" else f"show_{show_tmdb_id}_poster_{pref_tag}_{sync_lang}_{p_size}.jpg"
        
    if fanart_pref == "episode": 
        return f"show_{show_tmdb_id}_s{season}e{episode}_fanart_{pref_tag}_{sync_lang}_{f_size}.jpg"
        
    return f"show_{show_tmdb_id}_fanart_{pref_tag}_{sync_lang}_{f_size}.jpg"

# Loop-safe asyncio semaphore for downloads
_artwork_semaphores = {}

def get_artwork_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    dead = [l for l in list(_artwork_semaphores.keys()) if l.is_closed()]
    for d in dead:
        _artwork_semaphores.pop(d, None)
    sem = _artwork_semaphores.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(15)
        _artwork_semaphores[loop] = sem
    return sem

async def _download_single_image(client, url_suffix, local_filename, folder, target_size):
    if not url_suffix:
        return False
    local_path = os.path.join(CACHE_PATH, folder, local_filename)
    if os.path.exists(local_path) and os.path.getsize(local_path) > 0:
        return True

    img_url = f"https://image.tmdb.org/t/p/{target_size}{url_suffix}"
    max_attempts = 15  # Up to 10-15 minutes of retries on network/rate-limit errors
    for attempt in range(max_attempts):
        try:
            async with get_artwork_semaphore():
                resp = await client.get(img_url, timeout=20)

            if resp.status_code == 200:
                os.makedirs(os.path.join(CACHE_PATH, folder), exist_ok=True)
                tmp_path = local_path + ".tmp"
                with open(tmp_path, "wb") as f:
                    f.write(resp.content)
                os.replace(tmp_path, local_path)
                return True

            if resp.status_code == 404:
                print(f"[TMDB Image] Image not found on CDN (HTTP 404): {img_url}", flush=True)
                return False

            if resp.status_code == 429:
                retry_after_str = resp.headers.get("Retry-After")
                try:
                    wait_time = int(retry_after_str) if retry_after_str else min(60, 2 ** attempt)
                except ValueError:
                    wait_time = min(60, 2 ** attempt)
                wait_time = max(5, wait_time)
                print(f"⚠️ [TMDB Image] Rate limit (HTTP 429) on {img_url}. Waiting {wait_time}s before retrying (attempt {attempt + 1}/{max_attempts})...", flush=True)
                await asyncio.sleep(wait_time)
                continue

            wait_time = min(60, 2 ** attempt + 3)
            print(f"⚠️ [TMDB Image] Unexpected HTTP {resp.status_code} for {img_url}. Waiting {wait_time}s before retrying (attempt {attempt + 1}/{max_attempts})...", flush=True)
            await asyncio.sleep(wait_time)

        except Exception as e:
            wait_time = min(60, 2 ** attempt + 3)
            print(f"⚠️ [TMDB Image] Download error ({type(e).__name__}: {e}) for {local_filename}. Waiting {wait_time}s before retrying (attempt {attempt + 1}/{max_attempts})...", flush=True)
            await asyncio.sleep(wait_time)

    print(f"❌ [TMDB Image] FAILED to download {local_filename} from {img_url} after {max_attempts} attempts.", flush=True)
    return False

async def fetch_json(client, url, headers=None):
    max_attempts = 15  # Up to 10-15 minutes of retries on network/rate-limit errors
    for attempt in range(max_attempts):
        try:
            async with get_artwork_semaphore():
                resp = await client.get(url, headers=headers, timeout=20)

            if resp.status_code == 200:
                return resp.json()

            if resp.status_code in (401, 403):
                print(f"❌ [TMDB] Authentication error (HTTP {resp.status_code}) for {url}. Aborting request.", flush=True)
                return None

            if resp.status_code == 404:
                print(f"[TMDB] Resource not found (HTTP 404): {url}", flush=True)
                return None

            if resp.status_code == 429:
                retry_after_str = resp.headers.get("Retry-After")
                try:
                    wait_time = int(retry_after_str) if retry_after_str else min(60, 2 ** attempt)
                except ValueError:
                    wait_time = min(60, 2 ** attempt)
                wait_time = max(5, wait_time)
                print(f"⚠️ [TMDB] Rate limit (HTTP 429) for {url}. Waiting {wait_time}s before retrying (attempt {attempt + 1}/{max_attempts})...", flush=True)
                await asyncio.sleep(wait_time)
                continue

            wait_time = min(60, 2 ** attempt + 3)
            print(f"⚠️ [TMDB] Unexpected HTTP {resp.status_code} for {url}. Waiting {wait_time}s before retrying (attempt {attempt + 1}/{max_attempts})...", flush=True)
            await asyncio.sleep(wait_time)

        except Exception as e:
            wait_time = min(60, 2 ** attempt + 3)
            print(f"⚠️ [TMDB] Connection error ({type(e).__name__}: {e}) for {url}. Waiting {wait_time}s before retrying (attempt {attempt + 1}/{max_attempts})...", flush=True)
            await asyncio.sleep(wait_time)

    print(f"❌ [TMDB] FAILED to fetch {url} after {max_attempts} attempts.", flush=True)
    return None

async def download_artwork_async(client, media_type, tmdb_id, show_tmdb_id, season, episode, title, show_title):
    # Determine sizes and filenames
    sync_lang = os.getenv("SYNC_LANGUAGE", "en")
    poster_pref = os.getenv("POSTER_PREF", "show")
    fanart_pref = os.getenv("FANART_PREF", "episode")
    
    is_episode = (media_type == "episode" and fanart_pref == "episode")
    p_size, f_size = _get_artwork_sizes(poster_pref, fanart_pref, is_episode)
    
    p_filename = _extract_filename(tmdb_id, True, media_type, show_tmdb_id, season, episode, p_size, f_size)
    f_filename = _extract_filename(tmdb_id, False, media_type, show_tmdb_id, season, episode, p_size, f_size)
    
    p_path = os.path.join(CACHE_PATH, "posters", p_filename)
    f_path = os.path.join(CACHE_PATH, "fanarts", f_filename)
    
    has_poster = os.path.exists(p_path) and os.path.getsize(p_path) > 0
    has_fanart = os.path.exists(f_path) and os.path.getsize(f_path) > 0
    
    current_title = title
    current_show_title = show_title
    poster_ok = has_poster
    fanart_ok = has_fanart
    
    if not TMDB_API_KEY:
        print("[TMDB] TMDB_API_KEY is not configured. Skipping artwork download.", flush=True)
        return {
            "title": title,
            "show_title": show_title,
            "poster_path": p_filename if has_poster else None,
            "fanart_path": f_filename if has_fanart else None
        }

    tmdb_headers = {}
    if len(TMDB_API_KEY) > 40:
        tmdb_headers["Authorization"] = f"Bearer {TMDB_API_KEY}"
        auth_param = ""
    else:
        auth_param = f"api_key={TMDB_API_KEY}&"
        
    if media_type == "movie" and tmdb_id:
        data = await fetch_json(client, f"https://api.themoviedb.org/3/movie/{tmdb_id}?{auth_param}language={sync_lang}", headers=tmdb_headers)
        if data:
            current_title = data.get("title") or title
            if not has_poster:
                poster_ok = await _download_single_image(client, data.get("poster_path"), p_filename, "posters", p_size)
            if not has_fanart:
                fanart_ok = await _download_single_image(client, data.get("backdrop_path"), f_filename, "fanarts", f_size)

    elif media_type == "episode" and show_tmdb_id:
        ep_data, show_data, season_data = await asyncio.gather(
            fetch_json(client, f"https://api.themoviedb.org/3/tv/{show_tmdb_id}/season/{season}/episode/{episode}?{auth_param}language={sync_lang}", headers=tmdb_headers),
            fetch_json(client, f"https://api.themoviedb.org/3/tv/{show_tmdb_id}?{auth_param}language={sync_lang}", headers=tmdb_headers),
            fetch_json(client, f"https://api.themoviedb.org/3/tv/{show_tmdb_id}/season/{season}?{auth_param}language={sync_lang}", headers=tmdb_headers) if (poster_pref == "season" and not has_poster) else asyncio.sleep(0)
        )
        
        if show_data:
            current_show_title = show_data.get("name") or show_title
            
        if ep_data:
            current_title = ep_data.get("name") or title
            if not has_fanart:
                f_url = ep_data.get("still_path")
                if fanart_pref == "show" and show_data:
                    f_url = show_data.get("backdrop_path")
                fanart_ok = await _download_single_image(client, f_url, f_filename, "fanarts", f_size)
            
        if not has_poster:
            if poster_pref == "season" and season_data:
                poster_ok = await _download_single_image(client, season_data.get("poster_path"), p_filename, "posters", p_size)
            elif poster_pref == "show" and show_data:
                poster_ok = await _download_single_image(client, show_data.get("poster_path"), p_filename, "posters", p_size)

    return {
        "title": current_title,
        "show_title": current_show_title,
        "poster_path": p_filename if poster_ok else None,
        "fanart_path": f_filename if fanart_ok else None
    }

def download_artwork_sync(media_type, tmdb_id, show_tmdb_id, season, episode, title, show_title):
    async def wrapper():
        async with httpx.AsyncClient() as client:
            return await download_artwork_async(client, media_type, tmdb_id, show_tmdb_id, season, episode, title, show_title)
            
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
        
    if loop and loop.is_running():
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(lambda: asyncio.run(wrapper())).result()
    else:
        return asyncio.run(wrapper())
# --- END UNIFIED ARTWORK LOGIC ---

async def execute_full_rescan(sync_lang, tmdb_key, poster_pref, fanart_pref, is_debug=False, main_loop=None):
    print(f"[rescan] Starting full library rescan for language: {sync_lang}")
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT id, tmdb_id, show_tmdb_id, media_type, season, episode, title, show_title, poster_path, fanart_path FROM watch_history")
        rows = cursor.fetchall()
        total = len(rows)
        print(f"[rescan] {total} items to process.")

        # Announce total immediately so frontend shows "0 de X" before first batch arrives
        await manager.broadcast(json.dumps({"type": "step3_init", "total": total}))

        # Pre-warm DNS cache for TMDB hosts
        for tmdb_host in ("api.themoviedb.org", "image.tmdb.org"):
            try:
                socket.getaddrinfo(tmdb_host, 443)
            except Exception:
                pass

        async def process_item(client, idx, row):
            h_id, m_tmdb_id, s_tmdb_id, m_type, s_season, s_ep, db_title, db_show_title, db_poster, db_fanart = row
            target_tmdb = m_tmdb_id if m_type == "movie" else s_tmdb_id
            
            # Use unified logic!
            updated_info = await download_artwork_async(
                client, m_type, target_tmdb, s_tmdb_id, s_season, s_ep, db_title, db_show_title
            )
            updated_info["id"] = h_id
            updated_info["m_type"] = m_type
            return updated_info
        async def _notify_frontend(batch_data):
            """Send batch_update WS broadcast directly on running loop."""
            if not batch_data: return
            try:
                msg = json.dumps({"type": "batch_update", "items": batch_data, "total": total})
                await manager.broadcast(msg)
            except Exception: pass

        async with httpx.AsyncClient() as client:
            chunk_size = 50
            for i in range(0, len(rows), chunk_size):
                chunk_rows = rows[i:i+chunk_size]
                tasks = [process_item(client, i + idx, row) for idx, row in enumerate(chunk_rows, 1)]
                results = await asyncio.gather(*tasks)
                
                batch_updates = []
                for res in results:
                    if res["m_type"] == "movie":
                        cursor.execute("""
                            UPDATE watch_history 
                            SET title=?, 
                                poster_path=COALESCE(?, poster_path), 
                                fanart_path=COALESCE(?, fanart_path) 
                            WHERE id=?
                        """, (res["title"], res["poster_path"], res["fanart_path"], res["id"]))
                    else:
                        cursor.execute("""
                            UPDATE watch_history 
                            SET title=?, 
                                show_title=?, 
                                poster_path=COALESCE(?, poster_path), 
                                fanart_path=COALESCE(?, fanart_path) 
                            WHERE id=?
                        """, (res["title"], res["show_title"], res["poster_path"], res["fanart_path"], res["id"]))
                    
                    res.pop("m_type", None)
                    batch_updates.append(res)
                    
                conn.commit()
                await _notify_frontend(batch_updates)
                print(f"[Import TMDB] Processed chunk {i//chunk_size + 1}, items {i+1} to {min(i+chunk_size, len(rows))}/{len(rows)}")
                
                # Brief pause between chunks to keep request rate healthy and prevent IP blocks
                await asyncio.sleep(0.5)
            
        conn.close()
        # Notify frontend that TMDB is fully done.
        # We use await here (we are in async context) so this is guaranteed to
        # fire AFTER every download inside this coroutine has completed.
        done_msg = json.dumps({"type": "import_done", "total": total})
        await manager.broadcast(done_msg)
        print("[rescan] Full library rescan completed successfully.")
    except Exception as e:
        print(f"[rescan] Error during rescan: {e}")
        traceback.print_exc()
        # Even on error, signal the frontend so it doesn't hang
        try:
            err_msg = json.dumps({"type": "import_done", "total": total, "error": True})
            await manager.broadcast(err_msg)
        except Exception: pass

async def bulk_download_tmdb_images():
    print("Starting bulk TMDB image download (full rescan logic)...")
    settings = load_settings()
    lang = os.getenv("SYNC_LANGUAGE", "en")
    tmdb_key = os.getenv("TMDB_API_KEY", "")
    p_pref = os.getenv("POSTER_PREF", "show")
    f_pref = os.getenv("FANART_PREF", "episode")
    is_debug = os.getenv("DEBUG", "false") == "true"
    
    loop = asyncio.get_running_loop()
    await execute_full_rescan(lang, tmdb_key, p_pref, f_pref, is_debug, loop)
    
    settings = load_settings()
    if settings.get("sync_state") in [1, 3]:
        settings["sync_state"] = 2
        save_settings(settings)
    print("Bulk TMDB image download completed!")

def extract_ids(guid_array):
    imdb_id = tmdb_id = tvdb_id = None
    for g in guid_array:
        gid = g.get("id", "")
        if gid.startswith("imdb://"): imdb_id = gid.split("://")[1]
        elif gid.startswith("tmdb://"): tmdb_id = gid.split("://")[1]
        elif gid.startswith("tvdb://"): tvdb_id = gid.split("://")[1]
    return imdb_id, tmdb_id, tvdb_id

_kodi_plex_surgery_queue = queue.Queue()
_kodi_plex_surgery_started = False
_kodi_plex_surgery_lock = threading.Lock()

def _kodi_plex_surgery_worker():
    """Processes historical Kodi->Plex watches sequentially in the background:
    1) Plex Cloud scrobble + GraphQL updateActivity with the exact watched_at date
       (via perform_plex_surgery).
    2) Local Plex /:/scrobble so the local library shows the watched state immediately."""
    while True:
        job = _kodi_plex_surgery_queue.get()
        try:
            title = job.get("title") or ""
            watched_at = job.get("watched_at")
            plex_guid = job.get("plex_guid")
            plex_rating_key = job.get("plex_rating_key")
            is_rewatch = job.get("is_rewatch", False)

            if plex_guid and watched_at:
                # For a re-watch, force a new Cloud scrobble so perform_plex_surgery
                # does NOT overwrite the date of a previous viewing.
                if is_rewatch:
                    metadata_id = plex_guid.split("/")[-1]
                    cloud_headers = {
                        "Accept": "application/json", "Content-Type": "application/json",
                        "x-plex-client-identifier": PLEX_CLIENT_ID, "x-plex-token": PLEX_TOKEN
                    }
                    try:
                        sc_url = f"https://metadata.provider.plex.tv/actions/scrobble?key={metadata_id}&identifier=tv.plex.provider.metadata"
                        requests.get(sc_url, headers=cloud_headers, timeout=10)
                        time.sleep(3)
                    except Exception as e:
                        print(f"⚠️ [Kodi→Plex Surgery] Error creando nuevo scrobble Cloud para '{title}': {sanitize_log(str(e))}")
                    ref_item = {"plex_guid": plex_guid, "title": title,
                                "watched_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
                else:
                    ref_item = {"plex_guid": plex_guid, "title": title, "watched_at": watched_at}

                ok = perform_plex_surgery(ref_item, watched_at)
                if not ok:
                    print(f"⚠️ [Kodi→Plex Surgery] No se pudo fijar la fecha {watched_at} en Plex Cloud para '{title}'")

            if plex_rating_key:
                try:
                    r_sc = requests.get(
                        f"{PLEX_URL}/:/scrobble?identifier=com.plexapp.plugins.library&key={plex_rating_key}",
                        headers=plex_headers, timeout=5
                    )
                    if r_sc.status_code == 200:
                        print(f"✅ [Kodi→Plex] Marcado local tras cirugía ({watched_at}): '{title}'")
                    else:
                        print(f"⚠️ [Kodi→Plex] Plex local respondió HTTP {r_sc.status_code} para '{title}'")
                except Exception as e:
                    print(f"⚠️ [Kodi→Plex] Scrobble local fallido para '{title}': {sanitize_log(str(e))}")

            # Small delay to avoid Plex Cloud GraphQL rate-limiting (same as _update_in_background)
            time.sleep(0.75)
        except Exception as e:
            print(f"❌ [Kodi→Plex Surgery] Error inesperado: {sanitize_log(str(e))}")
        finally:
            _kodi_plex_surgery_queue.task_done()

def _enqueue_kodi_plex_surgery(title, watched_at, plex_guid, plex_rating_key, is_rewatch=False):
    global _kodi_plex_surgery_started
    with _kodi_plex_surgery_lock:
        if not _kodi_plex_surgery_started:
            t = threading.Thread(target=_kodi_plex_surgery_worker, daemon=True)
            t.start()
            _kodi_plex_surgery_started = True
    _kodi_plex_surgery_queue.put({
        "title": title,
        "watched_at": watched_at,
        "plex_guid": plex_guid,
        "plex_rating_key": plex_rating_key,
        "is_rewatch": is_rewatch,
    })

def get_show_ids_from_plex(grandparent_key):
    url = f"{PLEX_URL}{grandparent_key}"
    try:
        req = urllib.request.Request(url, headers=plex_headers)
        with urllib.request.urlopen(req, timeout=15) as response:
            data = json.loads(response.read())
            metadata = data.get("MediaContainer", {}).get("Metadata", [])
            if metadata:
                guids = metadata[0].get("Guid", [])
                return extract_ids(guids)
    except Exception as e:
        print(f"Error sacando IDs de la serie: {e}")
    return None, None, None

_my_plex_account_id = None

def get_my_plex_account_id() -> str:
    global _my_plex_account_id
    env_id = os.getenv("PLEX_ACCOUNT_ID", "").strip()
    if env_id:
        return env_id
    if _my_plex_account_id:
        return _my_plex_account_id
    try:
        r = requests.get(f"{PLEX_URL}/", headers=plex_headers, timeout=5)
        if r.status_code == 200:
            _my_plex_account_id = str(r.json().get("MediaContainer", {}).get("myPlexUserId", ""))
    except Exception as e:
        print(f"[account] No se pudo obtener accountID: {e}")
    return _my_plex_account_id or ""

def process_plex_payload(payload, cursor, is_bulk=False):
    if os.getenv("DEBUG") == "true":
        print(f"[DEBUG] process_plex_payload: Processing webhook event '{payload.get('event')}'")
        
    account = payload.get("Account", {})
    if account:
        my_id = get_my_plex_account_id()
        if my_id and str(account.get("id", "")) != my_id:
            print(f"⏭️ Webhook ignorado: pertenece a otra cuenta ({account.get('title')})")
            return False
            
    if payload.get("event") != "media.scrobble": return False
        
    metadata = payload.get("Metadata", {})
    media_type = metadata.get("type") 
    if media_type not in ["movie", "episode"]: return False
    title = metadata.get("title")
    plex_guid = metadata.get("guid") 
    
    watched_at_payload = metadata.get("watched_at")
    is_live_event = not watched_at_payload and not is_bulk
    
    watched_at = watched_at_payload
    if not watched_at:
        watched_at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    
    now_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    
    duration = int(metadata.get("duration", 0)) // 60000
    year = metadata.get("year")
    show_year = metadata.get("show_year")
    
    imdb_id, tmdb_id, tvdb_id = extract_ids(metadata.get("Guid", []))
    
    show_title = season = episode = plex_show_guid = None
    show_imdb_id = show_tmdb_id = show_tvdb_id = None
    
    if media_type == "episode":
        show_title = metadata.get("grandparentTitle")
        season = metadata.get("parentIndex")
        episode = metadata.get("index")
        plex_show_guid = metadata.get("grandparentGuid") 
        grandparent_key = metadata.get("grandparentKey")
        
        grandparent_guids = metadata.get("grandparentGuids")
        if grandparent_guids:
            show_imdb_id, show_tmdb_id, show_tvdb_id = extract_ids(grandparent_guids)
        elif grandparent_key:
            show_imdb_id, show_tmdb_id, show_tvdb_id = get_show_ids_from_plex(grandparent_key)

    rows = find_existing_rows(
        cursor, media_type,
        tmdb_id=tmdb_id, imdb_id=imdb_id, tvdb_id=tvdb_id,
        show_tmdb_id=show_tmdb_id, show_imdb_id=show_imdb_id, show_tvdb_id=show_tvdb_id,
        show_title=show_title, season=season, episode=episode, title=title, year=year,
    )
    decision, existing_id = classify_watch(rows, watched_at, is_bulk)

    if decision == "update" and is_live_event:
        print(f"🔁 Ignorando duplicado del mismo día (Plex): '{title}'")
        return False

    prefix = "Bulk Import" if is_bulk else "Plex PUSH"
    if media_type == "episode":
        label = f"Serie '{show_title}' T{season}E{episode} - {title}"
    else:
        label = f"Película '{title}'"

    if decision == "update":
        cursor.execute("""
            UPDATE watch_history SET
                plex_guid=COALESCE(?, plex_guid), plex_show_guid=COALESCE(?, plex_show_guid),
                duration=COALESCE(NULLIF(?, 0), duration),
                year=COALESCE(?, year), show_year=COALESCE(?, show_year),
                imdb_id=COALESCE(imdb_id, ?), tmdb_id=COALESCE(tmdb_id, ?), tvdb_id=COALESCE(tvdb_id, ?),
                show_imdb_id=COALESCE(show_imdb_id, ?), show_tmdb_id=COALESCE(show_tmdb_id, ?),
                show_tvdb_id=COALESCE(show_tvdb_id, ?)
            WHERE id=?
        """, (plex_guid, plex_show_guid, duration, year, show_year,
              imdb_id, tmdb_id, tvdb_id, show_imdb_id, show_tmdb_id, show_tvdb_id, existing_id))
        print(f"🔄 {prefix} (Update IDs) [{watched_at}]: {label}")
    else:
        action = "Re-visionado - NEW ROW" if rows else "Nuevo Registro"
        cursor.execute("""
            INSERT INTO watch_history (
                media_type, title, show_title, season, episode,
                plex_guid, plex_show_guid,
                imdb_id, tmdb_id, tvdb_id, show_imdb_id, show_tmdb_id, show_tvdb_id,
                watched_at, origin, created_at, duration, year, show_year
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            media_type, title, show_title, season, episode,
            plex_guid, plex_show_guid,
            imdb_id, tmdb_id, tvdb_id, show_imdb_id, show_tmdb_id, show_tvdb_id,
            watched_at, 'plex', now_utc, duration, year, show_year
        ))
        print(f"✅ {prefix} ({action}) [{watched_at}]: {label}")
            
    cursor.connection.commit()
            
    try:
        db_id = existing_id if existing_id else cursor.lastrowid
        target_tmdb = tmdb_id if media_type == "movie" else show_tmdb_id
        if not target_tmdb and media_type == "episode": target_tmdb = tmdb_id # Fallback
        
        # Download show poster/fanart or movie poster/fanart
        if not is_bulk:
            target_movie = tmdb_id if media_type == "movie" else None
            target_show = target_tmdb if media_type == "episode" else None
            
            # Use unified logic!
            updated_info = download_artwork_sync(
                media_type, target_movie, target_show, season, episode, title, show_title
            )
            p_path = updated_info.get("poster_path") or None
            f_path = updated_info.get("fanart_path") or None
            u_title = updated_info.get("title") or None
            u_show_title = updated_info.get("show_title") or None
            
            cursor.execute("""
                UPDATE watch_history 
                SET poster_path=COALESCE(?, poster_path), 
                    fanart_path=COALESCE(?, fanart_path),
                    title=COALESCE(?, title),
                    show_title=COALESCE(?, show_title)
                WHERE id=?
            """, (p_path, f_path, u_title, u_show_title, db_id))
            cursor.connection.commit()
                
    except Exception as e:
        print(f"Error asignando carátulas Plex: {e}")
            
    return True

@app.post("/webhook/plex", dependencies=[Depends(verify_webhook_token)])
async def plex_webhook(request: Request):
    form = await request.form()
    payload_str = form.get("payload")
    if not payload_str: return {"status": "ignored"}
        
    payload = json.loads(payload_str)
    
    def _db_task():
        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            if process_plex_payload(payload, cursor):
                conn.commit()
        finally:
            conn.close()
    await run_in_threadpool(_db_task)
    
    return {"status": "success"}

@app.post("/webhook/kodi", dependencies=[Depends(verify_webhook_token)])
async def kodi_webhook(request: Request):
    try:
        payload = await request.json()
    except Exception:
        return {"status": "error", "message": "Invalid JSON"}
        
    def _db_task():
        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            if process_kodi_payload(payload, cursor):
                conn.commit()
        finally:
            conn.close()
    await run_in_threadpool(_db_task)
    
    return {"status": "success"}

def process_kodi_payload(payload, cursor, is_bulk=False):
    if os.getenv("DEBUG") == "true":
        print(f"[DEBUG] process_kodi_payload: Processing webhook event '{payload.get('event')}'")
    if payload.get("event") != "media.scrobble": return False
        
    metadata = payload.get("Metadata", {})
    media_type = metadata.get("type") 
    if media_type not in ["movie", "episode"]: return False
    title = metadata.get("title")
    kodi_id = metadata.get("kodi_id")
    
    watched_at_payload = metadata.get("watched_at")
    # Kodi ALWAYS sends watched_at on live events (service.py:380), so "live" means simply "not bulk".
    is_live_event = not is_bulk

    watched_at = watched_at_payload
    if not watched_at:
        watched_at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if is_bulk:
            print(f"⚠️ [Kodi] '{title}' no trae fecha de visionado (lastplayed vacío). Se usa la fecha de hoy.")
        
    now_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    
    duration = int(metadata.get("duration", 0)) // 60
    year = metadata.get("year")
    show_year = metadata.get("show_year") or metadata.get("year")
    
    imdb_id, tmdb_id, tvdb_id = normalize_kodi_ids(metadata.get("unique_ids"), metadata.get("imdbnumber"))
    
    show_title = season = episode = kodi_show_id = None
    show_imdb_id = show_tmdb_id = show_tvdb_id = None
    
    if media_type == "episode":
        show_title = metadata.get("grandparentTitle")
        season = metadata.get("parentIndex")
        episode = metadata.get("index")
        kodi_show_id = metadata.get("kodi_show_id")
        
        show_imdb_id, show_tmdb_id, show_tvdb_id = normalize_kodi_ids(metadata.get("show_unique_ids"))

    plex_guid = None
    plex_rating_key = None
    plex_already_watched = False
    
    plex_movies, plex_shows = get_plex_items_map()
    
    if media_type == "movie":
        matched = match_movie({"movie": {"title": title}}, plex_movies, tmdb_id, year=year, imdb_id=imdb_id, tvdb_id=tvdb_id)
        if matched:
            plex_guid = matched.get("guid")
            plex_rating_key = matched.get("ratingKey")
            plex_already_watched = (matched.get("viewCount") or 0) > 0
    elif media_type == "episode":
        s_season = int(season) if season is not None else None
        s_episode = int(episode) if episode is not None else None
        show_key = match_show({"show": {"title": show_title}}, plex_shows, show_tmdb_id, year=show_year, show_imdb_id=show_imdb_id, show_tvdb_id=show_tvdb_id)
        if show_key:
            try:
                r_eps = requests.get(f"{PLEX_URL}/library/metadata/{show_key}/allLeaves", headers=plex_headers, timeout=10)
                if r_eps.status_code == 200:
                    for ep in r_eps.json().get("MediaContainer", {}).get("Metadata", []):
                        if ep.get("parentIndex") == s_season and ep.get("index") == s_episode:
                            plex_guid = ep.get("guid")
                            plex_rating_key = ep.get("ratingKey")
                            plex_already_watched = (ep.get("viewCount") or 0) > 0
                            break
            except Exception as e:
                pass

    if plex_guid is None:
        print(f"⚠️ [Kodi] No encontrado en Plex local: '{title}'. Guardando sin plex_guid.")

    rows = find_existing_rows(
        cursor, media_type,
        tmdb_id=tmdb_id, imdb_id=imdb_id, tvdb_id=tvdb_id,
        show_tmdb_id=show_tmdb_id, show_imdb_id=show_imdb_id, show_tvdb_id=show_tvdb_id,
        show_title=show_title, season=season, episode=episode, title=title, year=year,
    )
    decision, existing_id = classify_watch(rows, watched_at, is_bulk)

    if decision == "update" and is_live_event:
        print(f"🔁 Ignorando duplicado del mismo día: '{title}'")
        return False

    if media_type == "episode":
        label = f"Serie '{show_title}' T{season}E{episode} - {title}"
    else:
        label = f"Película '{title}'"

    if decision == "update":
        cursor.execute("""
            UPDATE watch_history SET
                kodi_id=?, kodi_show_id=COALESCE(?, kodi_show_id),
                plex_guid=COALESCE(plex_guid, ?),
                duration=COALESCE(NULLIF(?, 0), duration),
                year=COALESCE(?, year), show_year=COALESCE(?, show_year),
                imdb_id=COALESCE(imdb_id, ?), tmdb_id=COALESCE(tmdb_id, ?), tvdb_id=COALESCE(tvdb_id, ?),
                show_imdb_id=COALESCE(show_imdb_id, ?), show_tmdb_id=COALESCE(show_tmdb_id, ?),
                show_tvdb_id=COALESCE(show_tvdb_id, ?)
            WHERE id=?
        """, (kodi_id, kodi_show_id, plex_guid, duration, year, show_year,
              imdb_id, tmdb_id, tvdb_id, show_imdb_id, show_tmdb_id, show_tvdb_id, existing_id))
        print(f"🔄 Kodi PUSH (Update IDs): {label}")
    else:
        action = "Re-visionado - NEW ROW" if rows else "Nuevo Registro"
        cursor.execute("""
            INSERT INTO watch_history (
                media_type, title, show_title, season, episode,
                kodi_id, kodi_show_id,
                imdb_id, tmdb_id, tvdb_id, show_imdb_id, show_tmdb_id, show_tvdb_id,
                watched_at, origin, created_at, duration, year, show_year, plex_guid
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            media_type, title, show_title, season, episode,
            kodi_id, kodi_show_id,
            imdb_id, tmdb_id, tvdb_id, show_imdb_id, show_tmdb_id, show_tvdb_id,
            watched_at, 'kodi', now_utc, duration, year, show_year, plex_guid
        ))
        print(f"✅ Kodi PUSH ({action}): {label}")
            
    cursor.connection.commit()
            
    if not is_bulk:
        try:
            db_id = existing_id if existing_id else cursor.lastrowid
            target_tmdb = tmdb_id if media_type == "movie" else show_tmdb_id
            if not target_tmdb and media_type == "episode": target_tmdb = tmdb_id # Fallback
            
            target_movie = tmdb_id if media_type == "movie" else None
            target_show = target_tmdb if media_type == "episode" else None
            
            updated_info = download_artwork_sync(
                media_type, target_movie, target_show, season, episode, title, show_title
            )
            p_path = updated_info.get("poster_path") or None
            f_path = updated_info.get("fanart_path") or None
            u_title = updated_info.get("title") or None
            u_show_title = updated_info.get("show_title") or None
            
            cursor.execute("""
                UPDATE watch_history 
                SET poster_path=COALESCE(?, poster_path), 
                    fanart_path=COALESCE(?, fanart_path),
                    title=COALESCE(?, title),
                    show_title=COALESCE(?, show_title)
                WHERE id=?
            """, (p_path, f_path, u_title, u_show_title, db_id))
            cursor.connection.commit()
        except Exception as e:
            print(f"Error asignando carátulas Kodi: {e}")
            
    # Sync to Plex only when a NEW row was inserted (first watch or live re-watch),
    # and never re-scrobble in a bulk import if Plex already has it marked as watched.
    if decision == "insert" and (plex_rating_key or plex_guid) and not (is_bulk and plex_already_watched):
        today_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
        is_historical = bool(watched_at) and str(watched_at)[:10] != today_utc
        is_rewatch = bool(rows)

        if is_historical and plex_guid:
            # Historical date (bulk initial sync or offline Kodi queue):
            # Queue Plex Cloud date surgery + local scrobble in background so Kodi doesn't time out.
            _enqueue_kodi_plex_surgery(title, watched_at, plex_guid, plex_rating_key, is_rewatch=is_rewatch)
            print(f"🕒 [Kodi→Plex] Encolada cirugía de fecha ({watched_at}) para '{title}'")
        elif plex_rating_key:
            # Watched today (live playback): Plex's "now" IS the exact date, so fast local scrobble suffices.
            try:
                r_sc = requests.get(
                    f"{PLEX_URL}/:/scrobble?identifier=com.plexapp.plugins.library&key={plex_rating_key}",
                    headers=plex_headers, timeout=5
                )
                if r_sc.status_code == 200:
                    print(f"✅ [Kodi→Plex] Marcado como visto: '{title}'")
                else:
                    print(f"⚠️ [Kodi→Plex] Plex respondió HTTP {r_sc.status_code} para '{title}'")
            except Exception as e:
                print(f"⚠️ [Kodi→Plex] Scrobble fallido para '{title}': {sanitize_log(str(e))}")
            
    return True


@app.post("/webhook/kodi/unwatch", dependencies=[Depends(verify_webhook_token)])
async def kodi_unwatch_webhook(request: Request):
    """Handles Kodi unwatch (playcount == 0) events.
    Unscrobbles in Plex, adds tombstone to deleted_history, and deletes from watch_history.
    """
    try:
        payload = await request.json()
    except Exception:
        return {"status": "error", "message": "Invalid JSON"}

    meta = payload.get("Metadata", {})
    media_type = meta.get("type")
    if media_type not in ("movie", "episode"):
        return {"status": "ignored", "reason": "unsupported_type"}
    title = meta.get("title")
    kodi_id = meta.get("kodi_id")
    imdb_id, tmdb_id, tvdb_id = normalize_kodi_ids(meta.get("unique_ids"), meta.get("imdbnumber"))
    show_imdb_id, show_tmdb_id, show_tvdb_id = normalize_kodi_ids(meta.get("show_unique_ids"))
    year = meta.get("year")

    show_title = meta.get("grandparentTitle")
    season = meta.get("parentIndex", meta.get("season"))
    episode = meta.get("index", meta.get("episode"))

    def _unwatch_task():
        conn = get_db_connection()
        conn.row_factory = sqlite3.Row
        try:
            cursor = conn.cursor()
            row = None
            found = find_existing_rows(
                cursor, media_type,
                tmdb_id=tmdb_id, imdb_id=imdb_id, tvdb_id=tvdb_id,
                show_tmdb_id=show_tmdb_id, show_imdb_id=show_imdb_id, show_tvdb_id=show_tvdb_id,
                show_title=show_title, season=season, episode=episode, title=title, year=year,
            )
            if found:
                cursor.execute("SELECT * FROM watch_history WHERE id = ?", (found[0][0],))
                row = cursor.fetchone()
            if not row and kodi_id:
                cursor.execute(
                    "SELECT * FROM watch_history WHERE kodi_id = ? AND media_type = ? "
                    "ORDER BY watched_at DESC, id DESC LIMIT 1", (kodi_id, media_type))
                row = cursor.fetchone()

            if not row:
                return {"status": "ignored", "reason": "item_not_found"}

            item = dict(row)
            # 1. Unscrobble in Plex
            try:
                unscrobble_plex(item)
            except Exception as e:
                print(f"[unwatch] Error unscrobbling Plex: {e}")

            # 2. Add tombstone to deleted_history
            now_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            cursor.execute("""
                INSERT OR REPLACE INTO deleted_history (id, media_type, title, show_title, season, episode, tmdb_id, show_tmdb_id, deleted_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (item.get("id"), item.get("media_type"), item.get("title"), item.get("show_title"), item.get("season"), item.get("episode"), item.get("tmdb_id"), item.get("show_tmdb_id"), now_utc))

            # 3. Delete from watch_history
            cursor.execute("DELETE FROM watch_history WHERE id = ?", (item["id"],))

            # 4. Clean unused artwork
            p_path = item.get("poster_path")
            f_path = item.get("fanart_path")
            if p_path:
                cursor.execute("SELECT COUNT(*) FROM watch_history WHERE poster_path = ?", (p_path,))
                if cursor.fetchone()[0] == 0:
                    try:
                        os.remove(os.path.join(CACHE_PATH, "posters", p_path))
                    except Exception: pass
            if f_path:
                cursor.execute("SELECT COUNT(*) FROM watch_history WHERE fanart_path = ?", (f_path,))
                if cursor.fetchone()[0] == 0:
                    try:
                        os.remove(os.path.join(CACHE_PATH, "fanarts", f_path))
                    except Exception: pass

            conn.commit()
            print(f"🗑️ Kodi UNWATCH processed: '{title or show_title}' removed from sync and Plex.")
            return {"status": "success", "unwatched": True}
        finally:
            conn.close()

    result = await run_in_threadpool(_unwatch_task)
    return result

@app.post("/webhook/kodi/bulk", dependencies=[Depends(verify_webhook_token)])
async def kodi_webhook_bulk(request: Request):
    try:
        payloads = await request.json()
    except Exception:
        return {"status": "error", "message": "Invalid JSON"}
        
    if not isinstance(payloads, list):
        return {"status": "error", "message": "Expected a list"}
        
    def _bulk_process():
        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            count = 0
            for i, p in enumerate(payloads, 1):
                if process_kodi_payload(p, cursor, is_bulk=True):
                    count += 1
                if i % 100 == 0:
                    conn.commit()
            conn.commit()
            return count
        finally:
            conn.close()

    count = await run_in_threadpool(_bulk_process)
    return {"status": "success", "processed": count}

class ConfirmSyncRequest(BaseModel):
    client_id: Optional[str] = None
    ids: list[int]

@app.post("/sync/confirm-kodi", dependencies=[Depends(verify_webhook_token)])
def confirm_kodi_sync(req: ConfirmSyncRequest):
    if not req.ids:
        return {"status": "success", "confirmed": 0, "deleted": 0}
    
    conn = get_db_connection()
    cursor = conn.cursor()
    now_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # Record ACKs per client if client_id is provided
    client_id = req.client_id or "default_client"
    for item_id in req.ids:
        cursor.execute("""
            INSERT OR IGNORE INTO deleted_history_acks (deleted_history_id, client_id, acked_at)
            VALUES (?, ?, ?)
        """, (item_id, client_id, now_utc))

    # Prune tombstone records older than configured retention period (default: 1095 days / 3 years)
    tombstone_cutoff = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=DELETED_HISTORY_RETENTION_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    cursor.execute("DELETE FROM deleted_history WHERE deleted_at < ?", (tombstone_cutoff,))
    # Clean up orphan ACKs whose parents have been pruned
    cursor.execute("""
        DELETE FROM deleted_history_acks 
        WHERE deleted_history_id NOT IN (SELECT id FROM deleted_history)
    """)

    conn.commit()
    conn.close()
    return {"status": "success", "confirmed": len(req.ids), "deleted": len(req.ids)}

@app.get("/sync/all-items", dependencies=[Depends(verify_webhook_token)])
def get_all_items(
    client: Optional[str] = Query("kodi"),
    client_id: Optional[str] = Query(None),
    date_from: Optional[str] = Query(None)
):
    now_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn = get_db_connection()
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    
    query = "SELECT * FROM watch_history WHERE 1=1"
    params = []
    
    if date_from:
        query += " AND created_at >= ?"
        params.append(date_from)
        
    cursor.execute(query, params)
    rows = cursor.fetchall()
    
    movies = []
    shows = defaultdict(lambda: {"title": "", "seasons": {}})
    
    for row in rows:
        item = dict(row)
        if item["media_type"] == "movie":
            movies.append({
                "id": item["id"],
                "movie": {
                    "title": item["title"],
                    "year": item.get("year"),
                    "ids": {
                        "imdb": item["imdb_id"],
                        "tmdb": item["tmdb_id"],
                        "tvdb": item["tvdb_id"]
                    }
                },
                "watched_at": item["watched_at"]
            })
        elif item["media_type"] == "episode":
            show_key = f"{item['show_title']}_{item['show_tmdb_id']}"
            if not shows[show_key]["title"]:
                shows[show_key]["title"] = item["show_title"]
                shows[show_key]["year"] = item.get("show_year")
                shows[show_key]["ids"] = {
                    "imdb": item.get("show_imdb_id"),
                    "tmdb": item.get("show_tmdb_id"),
                    "tvdb": item.get("show_tvdb_id")
                }
                
            season_num = item["season"]
            if season_num not in shows[show_key]["seasons"]:
                shows[show_key]["seasons"][season_num] = []
                
            shows[show_key]["seasons"][season_num].append({
                "id": item["id"],
                "number": item["episode"],
                "watched_at": item["watched_at"]
            })
            
    shows_list = []
    for show_key, show_data in shows.items():
        seasons_list = []
        for season_num, eps in show_data["seasons"].items():
            seasons_list.append({
                "number": season_num,
                "episodes": eps
            })
        shows_list.append({
            "show": {
                "title": show_data["title"],
                "year": show_data.get("year"),
                "ids": show_data.get("ids", {})
            },
            "seasons": seasons_list
        })
        
    # Fetch tombstones not yet acknowledged by this client
    target_client = client_id or "default_client"
    deleted_query = """
        SELECT d.* FROM deleted_history d
        LEFT JOIN deleted_history_acks a 
          ON d.id = a.deleted_history_id AND a.client_id = ?
        WHERE a.id IS NULL
    """
    deleted_params = [target_client]

    if date_from:
        deleted_query += " AND d.deleted_at >= ?"
        deleted_params.append(date_from)

    cursor.execute(deleted_query, deleted_params)
    deleted_rows = cursor.fetchall()
    deleted_movies = []
    deleted_shows = []
    
    for row in deleted_rows:
        item = dict(row)
        if item["media_type"] == "movie":
            deleted_movies.append(item)
        elif item["media_type"] == "episode":
            deleted_shows.append(item)
        
    conn.close()
    return {
        "movies": movies,
        "shows": shows_list,
        "deleted_movies": deleted_movies,
        "deleted_shows": deleted_shows,
        "server_time": now_utc
    }

@app.get("/api/time")
def get_server_time():
    now_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"server_time": now_utc}

# --- WEB DASHBOARD ENDPOINTS ---

class LoginRequest(BaseModel):
    password: str

TRUST_PROXY = os.getenv("TRUST_PROXY", "false").lower() == "true"

def get_client_ip(request: Request) -> str:
    """Client IP. X-Forwarded-For / X-Real-IP are only trusted when TRUST_PROXY=true
    (otherwise anybody can fake them and bypass the login rate limit)."""
    if TRUST_PROXY:
        f_ip = request.headers.get("x-forwarded-for")
        if f_ip:
            return f_ip.split(",")[0].strip()
        r_ip = request.headers.get("x-real-ip")
        if r_ip:
            return r_ip.strip()
    return request.client.host if request.client else "unknown"

def request_is_https(request: Request) -> bool:
    if request.url.scheme == "https":
        return True
    return TRUST_PROXY and request.headers.get("x-forwarded-proto", "").lower() == "https"

_login_failures = {} # ip -> list of float timestamps

def _check_login_rate_limit(client_ip: str):
    now = time.time()
    recent = [t for t in _login_failures.get(client_ip, []) if now - t < 300]
    _login_failures[client_ip] = recent
    if len(recent) >= 5:
        raise HTTPException(status_code=429, detail="Demasiados intentos fallidos. Por favor, espere 5 minutos.")

@app.post("/api/login")
def login(req: LoginRequest, request: Request):
    client_ip = get_client_ip(request)

    _check_login_rate_limit(client_ip)

    if not WEB_HASH:
        return {"success": True, "token": "Basic no-auth"}

    # Use scrypt (slow KDF) to verify the password against WEB_SALT+WEB_HASH.
    # Falls back to SHA-256 if WEB_SALT is missing (legacy installs).
    if WEB_SALT:
        pwd_hash = hashlib.scrypt(
            req.password.encode(),
            salt=WEB_SALT.encode(),
            n=16384, r=8, p=1
        ).hex()
    else:
        pwd_hash = hashlib.sha256((req.password + SALT).encode()).hexdigest()

    if hmac.compare_digest(pwd_hash, WEB_HASH):
        _login_failures.pop(client_ip, None)
        res = JSONResponse(content={"success": True})
        res.set_cookie(key="syncpk_session", value=make_session_cookie(), httponly=True,
                       samesite="lax", secure=request_is_https(request), max_age=86400 * 30)
        return res

    _login_failures.setdefault(client_ip, []).append(time.time())
    raise HTTPException(status_code=401, detail="Invalid password")

@app.get("/api/history")
def get_history(limit: int = 20, offset: int = 0, type: str = "all", year: str = "all", month: str = "all", search: str = "", authorization: str = Depends(verify_api_key)):
    limit = max(1, min(limit, 100))
    offset = max(0, offset)
    conn = get_db_connection()
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    
    query = "SELECT * FROM watch_history WHERE 1=1"
    params = []
    
    if type != "all":
        query += " AND media_type = ?"
        params.append(type)
    
    if year != "all":
        query += " AND strftime('%Y', watched_at) = ?"
        params.append(year)
        
    if month != "all":
        # Ensure two-digit format
        month_str = str(month).zfill(2)
        query += " AND strftime('%m', watched_at) = ?"
        params.append(month_str)
        
    if search:
        query += " AND (title LIKE ? OR show_title LIKE ?)"
        params.extend([f"%{search}%", f"%{search}%"])
        
    query += " ORDER BY watched_at DESC, id DESC LIMIT ? OFFSET ?"
    params.extend([limit, offset])
    
    cursor.execute(query, params)
    rows = cursor.fetchall()
    
    items = [dict(row) for row in rows]
    conn.close()
    return {"items": items}

@app.get("/api/stats")
def get_stats(type: str = "all", year: str = "all", month: str = "all", search: str = "", authorization: str = Depends(verify_api_key)):
    conn = get_db_connection()
    cursor = conn.cursor()
    
    base_query = " FROM watch_history WHERE 1=1"
    params = []
    
    if type != "all":
        base_query += " AND media_type = ?"
        params.append(type)
    
    if year != "all":
        base_query += " AND strftime('%Y', watched_at) = ?"
        params.append(year)
        
    if month != "all":
        month_str = str(month).zfill(2)
        base_query += " AND strftime('%m', watched_at) = ?"
        params.append(month_str)
        
    if search:
        base_query += " AND (title LIKE ? OR show_title LIKE ?)"
        params.extend([f"%{search}%", f"%{search}%"])
    
    # Add the same extra condition for media_type
    
    # Movies stats
    cursor.execute("SELECT COUNT(*), SUM(duration)" + base_query + " AND media_type = 'movie'", params)
    row = cursor.fetchone()
    movies_count = row[0] or 0
    movies_hours = round((row[1] or 0) / 60.0, 1)
    
    # Episodes stats
    cursor.execute("SELECT COUNT(*), SUM(duration)" + base_query + " AND media_type = 'episode'", params)
    row = cursor.fetchone()
    episodes_count = row[0] or 0
    episodes_hours = round((row[1] or 0) / 60.0, 1)
    # Get global available years
    cursor.execute("SELECT DISTINCT strftime('%Y', watched_at) FROM watch_history WHERE watched_at IS NOT NULL ORDER BY 1 DESC")
    available_years = [str(r[0]) for r in cursor.fetchall() if r[0]]
    
    conn.close()
    
    settings = load_settings()
    return {
        "movies_count": movies_count,
        "movies_hours": movies_hours,
        "episodes_count": episodes_count,
        "episodes_hours": episodes_hours,
        "sync_state": settings.get("sync_state", 0),
        "available_years": available_years
    }


@app.get("/api/logs")
def get_logs(authorization: str = Depends(verify_api_key)):
    try:
        if os.path.exists(LOG_FILE):
            with open(LOG_FILE, 'r', encoding='utf-8') as f:
                lines = deque(f, maxlen=200)
            return {"logs": "".join(lines)}
        return {"logs": "No logs available."}
    except Exception as e:
        return {"logs": f"Error leyendo logs: {e}"}


@app.get("/api/download_logs", dependencies=[Depends(verify_api_key)])
def download_logs():
    try:
        if os.path.exists(LOG_FILE):
            # FileResponse automatically sets download headers (Content-Disposition)
            return FileResponse(path=LOG_FILE, filename="syncpk_logs.txt", media_type="text/plain")
        
        return Response(content="No logs available.", media_type="text/plain")
    except Exception as e:
        return {"error": f"Error descargando logs: {sanitize_log(str(e))}"}

@app.delete("/api/history/{item_id}")
def delete_history_item(item_id: int, scope: str = "episode", sync_remote: bool = False, authorization: str = Depends(verify_api_key)):
    if os.getenv("DEBUG") == "true":
        print(f"[DEBUG] delete_history_item: Deleting item_id {item_id}, scope={scope}, sync_remote={sync_remote}")
    conn = get_db_connection()
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    
    cursor.execute("SELECT * FROM watch_history WHERE id = ?", (item_id,))
    row = cursor.fetchone()
    if not row:
        conn.close()
        return {"success": False, "status": "error", "errors": ["Item not found"]}
        
    item = dict(row)
    items_to_delete = get_items_for_scope(item, scope, cursor)
    
    total_items = len(items_to_delete)
    if os.getenv("DEBUG") == "true":
        print(f"[DEBUG] Found {total_items} items to delete from local database.")
    success_count = 0
    errors = []
    
    for d_item in items_to_delete:
        should_delete_db = True
        if os.getenv("DEBUG") == "true":
            print(f"[DEBUG] Processing deletion for episode: {d_item.get('title')}")
        if sync_remote:
            success = unscrobble_plex(d_item)
            if not success:
                should_delete_db = False
                errors.append(f"Fallo al eliminar en Plex para: {d_item.get('title')}")
                print(f"Skipping DB delete for {d_item.get('title')} because Plex unscrobble failed.")
        
        if should_delete_db:
            success_count += 1
            if sync_remote:
                now_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                cursor.execute("""
                    INSERT OR REPLACE INTO deleted_history (id, media_type, title, show_title, season, episode, tmdb_id, show_tmdb_id, deleted_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (d_item.get("id"), d_item.get("media_type"), d_item.get("title"), d_item.get("show_title"), d_item.get("season"), d_item.get("episode"), d_item.get("tmdb_id"), d_item.get("show_tmdb_id"), now_utc))
            
            if d_item.get("id"):
                cursor.execute("DELETE FROM watch_history WHERE id = ?", (d_item["id"],))
            elif d_item.get("plex_guid"):
                cursor.execute("DELETE FROM watch_history WHERE plex_guid = ?", (d_item.get("plex_guid"),))
                
            # Clean up images if no longer used by any other row
            p_path = d_item.get("poster_path")
            f_path = d_item.get("fanart_path")
            if p_path:
                cursor.execute("SELECT COUNT(*) FROM watch_history WHERE poster_path = ?", (p_path,))
                if cursor.fetchone()[0] == 0:
                    try:
                        os.remove(os.path.join(CACHE_PATH, "posters", p_path))
                    except Exception: pass
            if f_path:
                cursor.execute("SELECT COUNT(*) FROM watch_history WHERE fanart_path = ?", (f_path,))
                if cursor.fetchone()[0] == 0:
                    try:
                        os.remove(os.path.join(CACHE_PATH, "fanarts", f_path))
                    except Exception: pass

        # Commit after EVERY item so the DB is never locked while we wait for Plex
        conn.commit()

    conn.commit()
    conn.close()
    
    if success_count == total_items:
        return {"success": True, "status": "success"}
    elif success_count > 0:
        return {"success": True, "status": "partial", "errors": errors}
    else:
        return {"success": False, "status": "error", "errors": errors}

@app.post("/api/cache/clean")
def clean_image_cache(authorization: str = Depends(verify_api_key)):
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT DISTINCT poster_path FROM watch_history WHERE poster_path IS NOT NULL")
    used_posters = {row[0] for row in cursor.fetchall()}
    cursor.execute("SELECT DISTINCT fanart_path FROM watch_history WHERE fanart_path IS NOT NULL")
    used_fanarts = {row[0] for row in cursor.fetchall()}
    conn.close()

    deleted_count = 0
    posters_dir = os.path.join(CACHE_PATH, "posters")
    if os.path.exists(posters_dir):
        for filename in os.listdir(posters_dir):
            if filename.endswith(".jpg") and filename not in used_posters:
                try:
                    os.remove(os.path.join(posters_dir, filename))
                    deleted_count += 1
                except Exception: pass

    fanarts_dir = os.path.join(CACHE_PATH, "fanarts")
    if os.path.exists(fanarts_dir):
        for filename in os.listdir(fanarts_dir):
            if filename.endswith(".jpg") and filename not in used_fanarts:
                try:
                    os.remove(os.path.join(fanarts_dir, filename))
                    deleted_count += 1
                except Exception: pass

    return {"status": "success", "deleted": deleted_count}

# --- UNIFIED PLEX ACTIVITY FEED FUNCTION ---
def get_plex_activity_nodes(metadata_id, types=None, max_timeout=600):
    if types is None:
        types = ["WATCH_HISTORY", "WATCH_SESSION"]
        
    url_graphql = "https://community.plex.tv/api"
    headers_fetch = {
        "Accept": "application/json", "Content-Type": "application/json",
        "x-plex-client-identifier": PLEX_CLIENT_ID, "x-plex-token": PLEX_TOKEN
    }
    
    query = """
    query GetActivityFeed($first: PaginationInt!, $metadataID: ID, $types: [ActivityType!]!, $includeDescendants: Boolean = false) {
      activityFeed(first: $first, metadataID: $metadataID, types: $types, includeDescendants: $includeDescendants) {
        nodes { id date }
      }
    }
    """
    payload = {
        "query": query,
        "variables": {"first": 24, "metadataID": metadata_id, "types": types, "includeDescendants": True},
        "operationName": "GetActivityFeed"
    }

    start_time = time.time()
    while True:
        try:
            r = requests.post(url_graphql, headers=headers_fetch, json=payload, timeout=20)
            if r.status_code == 200:
                # Return response immediately (empty or populated)
                return r.json().get("data", {}).get("activityFeed", {}).get("nodes", [])
            elif r.status_code in (401, 403):
                print(f"[Plex Activity] Authentication failed (HTTP {r.status_code}). Aborting.")
                return []
            elif r.status_code == 429:
                if (time.time() - start_time) >= max_timeout:
                    return []
                retry_after = int(r.headers.get("Retry-After", 5))
                time.sleep(retry_after)
                continue
        except Exception:
            pass

        if (time.time() - start_time) >= max_timeout:
            return []
        
        time.sleep(5)

def mutate_plex_activity(node_id, action, watched_at_graphql=None, title="", max_timeout=600, main_loop=None):
    url = "https://community.plex.tv/api"
    headers = {
        "Accept": "application/json", "Content-Type": "application/json",
        "x-plex-token": PLEX_TOKEN, "x-plex-client-identifier": PLEX_CLIENT_ID,
        "origin": "https://app.plex.tv"
    }
    
    if action == "delete":
        payload = {
            "query": "mutation removeActivity($input: RemoveActivityInput!) {\n  removeActivity(input: $input)\n}\n",
            "variables": {"input": {"id": node_id, "type": "WATCH_HISTORY"}},
            "operationName": "removeActivity"
        }
        msg = f"🗑️ Deleting Plex Cloud activity {node_id}"
    elif action == "update_date":
        payload = {
            "query": "mutation updateActivityDate($id: ID!, $input: UpdateActivityInput!) {\n  updateActivity(id: $id, input: $input) { id }\n}\n",
            "variables": {"id": node_id, "input": {"date": watched_at_graphql}},
            "operationName": "updateActivityDate"
        }
        msg = f"💉 Surgery Plex Cloud (Date Update) {node_id}"
    else:
        return False
        
    start_time = time.time()
    while True:
        try:
            r = requests.post(url, headers=headers, json=payload, timeout=10)
            if r.status_code == 200:
                resp_json = r.json()
                if os.getenv("DEBUG") == "true":
                    print(f"[DEBUG] mutate_plex_activity response for '{title}': {resp_json}", flush=True)
                    
                if "errors" in resp_json:
                    FATAL_CODES = {"NOT_FOUND", "FORBIDDEN", "UNAUTHORIZED", "BAD_USER_INPUT", "INVALID_ARGUMENT"}
                    for e in resp_json["errors"]:
                        code = e.get("extensions", {}).get("code", "")
                        if code in FATAL_CODES:
                            print(f"❌ [{action}] Error definitivo GraphQL ({code}) para '{title}'. Abortando.")
                            return False
                        if code == "RATE_LIMITED":
                            retry_s = int(e.get("extensions", {}).get("retryAfter", 10))
                            print(f"⚠️ [{action}] Rate Limit GraphQL. Esperando {retry_s}s...")
                            if main_loop:
                                try: asyncio.run_coroutine_threadsafe(manager.broadcast(json.dumps({"type": "bulk_update_wait", "seconds": retry_s})), main_loop)
                                except Exception: pass
                            time.sleep(retry_s)
                            if main_loop:
                                try: asyncio.run_coroutine_threadsafe(manager.broadcast(json.dumps({"type": "bulk_update_resume"})), main_loop)
                                except Exception: pass
                    
                    print(f"⚠️ [{action}] Error GraphQL transitorio, reintentando: {resp_json['errors']}", flush=True)
                    time.sleep(2) # Default delay if other transient error
                else:
                    print(f"{msg} para '{title}': HTTP 200", flush=True)
                    return True
            elif r.status_code in (400, 401, 403, 404):
                print(f"❌ [{action}] HTTP {r.status_code} para '{title}'. No reintentable. Abortando.")
                return False
            elif r.status_code == 429:
                if (time.time() - start_time) >= max_timeout:
                    return False
                retry_after = int(r.headers.get("Retry-After", 5))
                if main_loop:
                    try: asyncio.run_coroutine_threadsafe(manager.broadcast(json.dumps({"type": "bulk_update_wait", "seconds": retry_after})), main_loop)
                    except Exception: pass
                time.sleep(retry_after)
                if main_loop:
                    try: asyncio.run_coroutine_threadsafe(manager.broadcast(json.dumps({"type": "bulk_update_resume"})), main_loop)
                    except Exception: pass
                continue
        except Exception:
            pass
            
        if (time.time() - start_time) >= max_timeout:
            print(f"❌ Error in mutation '{action}' for '{title}': Timeout", flush=True)
            return False
            
        time.sleep(5)
# -------------------------------------------

def unscrobble_plex(item):
    is_debug = os.getenv("DEBUG") == "true"
    
    plex_guid = item.get("plex_guid")
    metadata_id = None
    if plex_guid:
        metadata_id = plex_guid.split("/")[-1]
        
    success_cloud = True
    should_unscrobble_local = True
    
    title = item.get('title')
    
    if metadata_id:
        if is_debug: print(f"[DEBUG] [unscrobble] Fetching Plex activity nodes for '{title}' (metadata_id: {metadata_id})", flush=True)
        nodes = get_plex_activity_nodes(metadata_id)
        
        if nodes:
            total_nodes = len(nodes)
            if is_debug: print(f"[DEBUG] [unscrobble] Found {total_nodes} activity node(s) for '{title}'.", flush=True)
            
            target_date_str = item.get("watched_at")
            nodes_to_delete = []
            
            if target_date_str:
                try:
                    td_str = target_date_str.replace("Z", "").split(".")[0]
                    target_date = datetime.datetime.strptime(td_str, "%Y-%m-%dT%H:%M:%S")
                    if is_debug: print(f"[DEBUG] [unscrobble] Looking for activity matching date: {target_date_str}", flush=True)
                    
                    for node in nodes:
                        nd_str = node.get("date")
                        if nd_str:
                            nd_clean = nd_str.replace("Z", "").split(".")[0]
                            nd = datetime.datetime.strptime(nd_clean, "%Y-%m-%dT%H:%M:%S")
                            diff = abs((nd - target_date).total_seconds())
                            if diff < 3600:
                                nodes_to_delete.append(node)
                except Exception as e:
                    if is_debug: print(f"[DEBUG] [unscrobble] Error parsing dates: {e}", flush=True)
                    pass
            
            if not nodes_to_delete:
                print(f"⚠️ [unscrobble] No se encontró coincidencia de fecha para '{title}'. ABORTANDO para evitar borrado masivo.")
                return False
            else:
                # Find the single closest node instead of all
                try:
                    target_date_dt = datetime.datetime.strptime(target_date_str.replace("Z", "").split(".")[0], "%Y-%m-%dT%H:%M:%S")
                    closest_node = min(
                        nodes_to_delete, 
                        key=lambda x: abs((datetime.datetime.strptime(x.get("date").replace("Z", "").split(".")[0], "%Y-%m-%dT%H:%M:%S") - target_date_dt).total_seconds())
                    )
                    nodes_to_delete = [closest_node]
                except Exception as e:
                    pass

                if is_debug: print(f"[DEBUG] [unscrobble] Found {len(nodes_to_delete)} matching activit(ies) to delete.", flush=True)
                
            if len(nodes_to_delete) < total_nodes:
                remaining = total_nodes - len(nodes_to_delete)
                if is_debug: print(f"[DEBUG] [unscrobble] Warning: {remaining} other activity node(s) will remain. SKIPPING local unscrobble.", flush=True)
                should_unscrobble_local = False
            else:
                if is_debug: print(f"[DEBUG] [unscrobble] All activities will be deleted. Local unscrobble will proceed.", flush=True)
                
            for node in nodes_to_delete:
                node_id = node.get("id")
                if is_debug: print(f"[DEBUG] [unscrobble] Deleting node {node_id} from Plex Cloud for '{title}'...", flush=True)
                res = mutate_plex_activity(node_id, "delete", title=title)
                if not res:
                    if is_debug: print(f"[DEBUG] [unscrobble] FAILED to delete node {node_id}.", flush=True)
                    success_cloud = False
                else:
                    if is_debug: print(f"[DEBUG] [unscrobble] Successfully deleted node {node_id}.", flush=True)
        else:
            if is_debug: print(f"[DEBUG] [unscrobble] No activity nodes found in Plex Cloud for '{title}'.", flush=True)
                    
    if not success_cloud:
        if is_debug: print(f"[DEBUG] [unscrobble] Aborting unscrobble due to Cloud API failure.", flush=True)
        return False
        
    if should_unscrobble_local:
        if is_debug: print(f"[DEBUG] [unscrobble] Executing local Plex unscrobble for '{title}'...", flush=True)
        media_type = item.get("media_type")
        show_title = item.get("show_title")
        tmdb_id = item.get("tmdb_id")
        show_tmdb_id = item.get("show_tmdb_id")
        season = item.get("season")
        episode = item.get("episode")
        
        plex_movies, plex_shows = get_plex_items_map()
        rating_key = None
        
        if media_type == "movie":
            matched = match_movie({"movie": {"title": title}}, plex_movies, tmdb_id, year=item.get("year"), imdb_id=item.get("imdb_id"), tvdb_id=item.get("tvdb_id"))
            if matched: rating_key = matched.get("ratingKey")
        else:
            matched = match_show({"show": {"title": show_title}}, plex_shows, show_tmdb_id, year=item.get("show_year"), show_imdb_id=item.get("show_imdb_id"), show_tvdb_id=item.get("show_tvdb_id"))
            if matched:
                parent_key = matched  # match_show returns ratingKey string directly
                ep_url = f"{PLEX_URL}/library/metadata/{parent_key}/allLeaves"
                try:
                    r_leaves = requests.get(ep_url, headers=plex_headers, timeout=10)
                    if r_leaves.status_code == 200:
                        leaves_data = r_leaves.json().get("MediaContainer", {}).get("Metadata", [])
                        for v in leaves_data:
                            if int(v.get("parentIndex", -1)) == season and int(v.get("index", -1)) == episode:
                                rating_key = v.get("ratingKey")
                                break
                except Exception as e:
                    if is_debug: print(f"[DEBUG] [unscrobble] Error obteniendo episodios de Plex: {e}", flush=True)
                
        if rating_key:
            try:
                url = f"{PLEX_URL}/:/unscrobble?identifier=com.plexapp.plugins.library&key={rating_key}"
                r_un = requests.get(url, headers=plex_headers, timeout=10)
                if r_un.status_code == 200:
                    if is_debug: print(f"[DEBUG] [unscrobble] Local unscrobble SUCCESS for '{title}' (key={rating_key})", flush=True)
                else:
                    if is_debug: print(f"[DEBUG] [unscrobble] Local unscrobble returned status {r_un.status_code} for '{title}'", flush=True)
            except Exception as e:
                if is_debug: print(f"[DEBUG] [unscrobble] Local unscrobble FAILED for '{title}': {e}", flush=True)
        else:
            if is_debug: print(f"[DEBUG] [unscrobble] Local unscrobble skipped. Could not find local ratingKey for '{title}'", flush=True)
            
    return True

class UpdateHistoryRequest(BaseModel):
    watched_at: str
    scope: Optional[str] = "episode"
    sync_remote: bool = True
    dist_mode: Optional[str] = "same"
    dist_order: Optional[str] = "asc"
    eps_per_day: Optional[int] = 1
    eps_min: Optional[int] = 1
    eps_max: Optional[int] = 3
    end_date: Optional[str] = None
    dist_between_type: Optional[str] = "fixed"

def perform_plex_surgery(item: dict, watched_at_local: str, main_loop=None):
    plex_guid = item.get("plex_guid")
    if not plex_guid: return False
    metadata_id = plex_guid.split("/")[-1]
    watched_at_graphql = watched_at_local.replace("Z", ".000Z")
    
    # --- UNIFIED ACTIVITY RESOLUTION ---
    node_id = None
    nodes = get_plex_activity_nodes(metadata_id)
    
    if nodes:
        node_id = nodes[0].get("id")
        try:
            ref_date_str = item.get("watched_at") or watched_at_local
            ref_date = datetime.datetime.strptime(ref_date_str.replace("Z", "").split(".")[0], "%Y-%m-%dT%H:%M:%S")
            closest_node = min(
                [n for n in nodes if n.get("date")], 
                key=lambda x: abs((datetime.datetime.strptime(x.get("date").replace("Z", "").split(".")[0], "%Y-%m-%dT%H:%M:%S") - ref_date).total_seconds()),
                default=None
            )
            if closest_node:
                node_id = closest_node.get("id")
        except Exception as e:
            print("Error finding closest node in surgery:", e)
    else:
        print(f"No node for {item.get('title')}, triggering CLOUD scrobble...")
        cloud_headers = {
            "Accept": "application/json", "Content-Type": "application/json",
            "x-plex-client-identifier": PLEX_CLIENT_ID, "x-plex-token": PLEX_TOKEN
        }
        scrobble_url = f"https://metadata.provider.plex.tv/actions/scrobble?key={metadata_id}&identifier=tv.plex.provider.metadata"
        scrobble_sent = False
        start_time = time.time()
        max_wait = 600
        
        while (time.time() - start_time) < max_wait:
            if not scrobble_sent:
                try:
                    s_res = requests.get(scrobble_url, headers=cloud_headers, timeout=10)
                    if s_res.status_code == 200:
                        print(f"  ✅ Cloud Scrobble executed for {item.get('title')}")
                        scrobble_sent = True
                    elif s_res.status_code == 429:
                        print(f"  ⚠️ Rate limited (429) for {item.get('title')}. Response: {s_res.text}. Retrying in 15s...")
                        if main_loop:
                            try: asyncio.run_coroutine_threadsafe(manager.broadcast(json.dumps({"type": "bulk_update_wait", "seconds": 15})), main_loop)
                            except Exception: pass
                        time.sleep(15)
                        if main_loop:
                            try: asyncio.run_coroutine_threadsafe(manager.broadcast(json.dumps({"type": "bulk_update_resume"})), main_loop)
                            except Exception: pass
                        continue
                    elif s_res.status_code in (401, 403):
                        print(f"  ❌ Auth failure HTTP {s_res.status_code} for {item.get('title')}. Aborting surgery.")
                        return False
                    else:
                        print(f"  ❌ Failed with HTTP {s_res.status_code} for {item.get('title')}. Response: {s_res.text}. Retrying in 15s...")
                        time.sleep(15)
                        continue
                except Exception as e:
                    print(f"  ❌ Exception: {e}. Retrying in 15s...")
                    time.sleep(15)
                    continue
            
            # If scrobble was sent successfully, just poll for the node
            nodes = get_plex_activity_nodes(metadata_id)
            if nodes:
                node_id = nodes[0].get("id")
                break
            time.sleep(5)
    # -------------------------------------------------------------
            
    if node_id:
        success = mutate_plex_activity(node_id, "update_date", watched_at_graphql=watched_at_graphql, title=item.get("title"), main_loop=main_loop)
        if success:
            print(f"💉 Surgery success in Plex Cloud for {item.get('title')} -> {watched_at_local}")
            return True
    else:
        print(f"❌ Surgery failed: Could not get Activity Node for {item.get('title')} after waiting")
    return False

def get_cloud_episodes_for_scope(plex_show_guid, ref_season, ref_episode, scope):
    if not plex_show_guid: return []
    show_id = plex_show_guid.split("/")[-1]
    
    lang = os.getenv("SYNC_LANGUAGE", "en")
    headers = {
        "Accept": "application/json",
        "X-Plex-Token": PLEX_TOKEN,
        "X-Plex-Language": lang,
        "X-Plex-Container-Start":"0",
        "X-Plex-Container-Size":"500"
    }
    
    seasons_url = f"https://metadata.provider.plex.tv/library/metadata/{show_id}/children"
    try:
        r = requests.get(seasons_url, headers=headers, timeout=10)
        if r.status_code != 200: return []
    except Exception as e:
        print(f"Error fetching seasons from Cloud: {e}")
        return []
        
    seasons_data = r.json().get("MediaContainer", {}).get("Metadata", [])
    
    episodes = []
    try:
        ref_season = int(ref_season)
        ref_episode = int(ref_episode)
    except Exception:
        pass
        
    for s in seasons_data:
        s_index = s.get("index")
        if s_index is None: continue
        try:
            s_index = int(s_index)
        except Exception:
            continue
            
        if scope == "season" and s_index != ref_season:
            continue
        if scope == "exact_episode" and s_index != ref_season:
            continue
        if scope == "onwards" and s_index < ref_season:
            continue
        if scope == "backwards" and s_index > ref_season:
            continue
            
        season_rating_key = s.get("ratingKey")
        ep_url = f"https://metadata.provider.plex.tv/library/metadata/{season_rating_key}/children"
        try:
            r_ep = requests.get(ep_url, headers=headers, timeout=10)
            if r_ep.status_code == 200:
                eps_data = r_ep.json().get("MediaContainer", {}).get("Metadata", [])
                for ep in eps_data:
                    ep_index = ep.get("index")
                    if ep_index is None: continue
                    try: ep_index = int(ep_index)
                    except Exception: continue
                    
                    if scope == "exact_episode" and ep_index != ref_episode:
                        continue
                    if scope == "onwards" and s_index == ref_season and ep_index < ref_episode:
                        continue
                    if scope == "backwards" and s_index == ref_season and ep_index > ref_episode:
                        continue
                    episodes.append(ep)
        except Exception as e:
            print(f"Error fetching episodes for season {s_index}: {e}")
            
    return episodes


def get_items_for_scope(item: dict, scope: str, cursor) -> list:
    items_to_modify = []
    
    if item.get("media_type") == "episode" and scope != "episode":
        cloud_eps = get_cloud_episodes_for_scope(item.get("plex_show_guid"), item.get("season"), item.get("episode"), scope)
        if cloud_eps:
            for ep in cloud_eps:
                items_to_modify.append({
                    "id": None, 
                    "title": ep.get("title", f"Episodio {ep.get('index')}"),
                    "show_title": item.get("show_title"),
                    "media_type": "episode",
                    "season": ep.get("parentIndex"),
                    "episode": ep.get("index"),
                    "plex_guid": ep.get("guid"),
                    "plex_show_guid": item.get("plex_show_guid"),
                    "show_tmdb_id": item.get("show_tmdb_id"),
                    "duration": int(ep.get("duration", 0)) // 60000 if ep.get("duration") else 0,
                    "thumb": ep.get("thumb"),
                    "Guid": ep.get("Guid", []),
                    "poster_path": item.get("poster_path")
                })
        else:
            show_tmdb_id = item.get("show_tmdb_id")
            show_title = item.get("show_title")
            base_where = "(show_tmdb_id = ? OR (show_tmdb_id IS NULL AND show_title = ?))" if show_tmdb_id else "show_title = ?"
            base_args = [show_tmdb_id, show_title] if show_tmdb_id else [show_title]

            if scope == "show":
                cursor.execute(f"SELECT * FROM watch_history WHERE {base_where}", base_args)
            elif scope == "season":
                cursor.execute(f"SELECT * FROM watch_history WHERE {base_where} AND season = ?", base_args + [item.get("season")])
            elif scope == "onwards":
                cursor.execute(f"SELECT * FROM watch_history WHERE {base_where} AND (season > ? OR (season = ? AND episode >= ?))", base_args + [item.get("season"), item.get("season"), item.get("episode")])
            elif scope == "backwards":
                cursor.execute(f"SELECT * FROM watch_history WHERE {base_where} AND (season < ? OR (season = ? AND episode <= ?))", base_args + [item.get("season"), item.get("season"), item.get("episode")])
            
            for r in cursor.fetchall():
                r_dict = dict(r)
                if not any(x.get("id") == r_dict["id"] for x in items_to_modify):
                    items_to_modify.append(r_dict)
    else:
        if item.get("id"):
            cursor.execute("SELECT * FROM watch_history WHERE id = ?", (item["id"],))
            items_to_modify = [dict(r) for r in cursor.fetchall()]
        else:
            items_to_modify = [item]
            
    return items_to_modify

def _update_in_background(item_id: int, req: UpdateHistoryRequest, main_loop=None):
    conn = get_db_connection()
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    
    cursor.execute("SELECT * FROM watch_history WHERE id = ?", (item_id,))
    item_row = cursor.fetchone()
    
    if not item_row:
        conn.close()
        raise HTTPException(status_code=404, detail="Item not found")
        
    item = dict(item_row)
    scope = req.scope or "episode"
    
    items_to_modify = []
    
    if os.getenv("DEBUG") == "true":
        print(f"[DEBUG] update_history_item: Modifying {item['title']}, Scope: {scope}, Dist: {getattr(req, 'dist_mode', 'same')}")
        print(f"[DEBUG] plex_show_guid of the source item: {item.get('plex_show_guid')}")
    
    items_to_modify = get_items_for_scope(item, scope, cursor)
        
    total_items = len(items_to_modify)
    
    if os.getenv("DEBUG") == "true":
        print(f"[DEBUG] Total items to modify: {total_items}")
    conn.close()
    
    if total_items == 0:
        return {"success": True}
        
    # Sort chronologically (S1E1, S1E2...)
    sorted_items = sorted(items_to_modify, key=lambda x: (x.get("season") or 0, x.get("episode") or 0))
    
    if main_loop:
        try: asyncio.run_coroutine_threadsafe(manager.broadcast(json.dumps({"type": "bulk_update_start", "total": total_items, "scope": scope, "season": item.get('season', ''), "show_title": item.get('show_title', item.get('title', ''))})), main_loop)
        except Exception: pass
    
    # 2. Perform Plex Cloud Surgery and Update DB with new watched_at & created_at
    now_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    
    # Clean milliseconds from frontend if present
    clean_date = req.watched_at
    if "." in clean_date:
        clean_date = clean_date.split(".")[0] + "Z"
        
    current_date = datetime.datetime.strptime(clean_date, "%Y-%m-%dT%H:%M:%SZ")
    
    # Defaults for simple edit / missing scope
    dist_mode = getattr(req, "dist_mode", "same")
    if scope == "episode": dist_mode = "same"
    
    # Determine order
    order = getattr(req, "dist_order", "asc")
    if dist_mode == "between":
        end_date = current_date
        if hasattr(req, "end_date") and req.end_date:
            clean_end = req.end_date.split(".")[0] + "Z" if "." in req.end_date else req.end_date
            end_date = datetime.datetime.strptime(clean_end, "%Y-%m-%dT%H:%M:%SZ")
        order = "asc" if end_date >= current_date else "desc"
    
    days_counts = []
    
    if dist_mode == "same":
        days_counts = [total_items]
    elif dist_mode == "fixed":
        eps = max(1, getattr(req, "eps_per_day", 1))
        days_counts = [eps] * (total_items // eps)
        if total_items % eps > 0: days_counts.append(total_items % eps)
    elif dist_mode == "random":
        eps_min = max(1, getattr(req, "eps_min", 1))
        eps_max = max(eps_min, getattr(req, "eps_max", 3))
        c_sum = 0
        while c_sum < total_items:
            r = random.randint(eps_min, eps_max)
            if c_sum + r > total_items: r = total_items - c_sum
            days_counts.append(r)
            c_sum += r
    elif dist_mode == "between":
        diff = abs((end_date.date() - current_date.date()).days) + 1
        if diff <= 0: diff = 1
        btype = getattr(req, "dist_between_type", "fixed")
        if btype == "fixed":
            base_r = total_items // diff
            rem = total_items % diff
            days_counts = [base_r] * diff
            for i in range(rem): days_counts[i] += 1
        else:
            base_r = total_items / diff
            eps_max = getattr(req, "eps_max", 3)
            max_allowed = max(eps_max, math.ceil(base_r) + 1)
            days_counts = [random.randint(1, max_allowed) for _ in range(diff)]
            while sum(days_counts) > total_items:
                m_val = max(days_counts)
                idx = days_counts.index(m_val)
                days_counts[idx] -= 1
            while sum(days_counts) < total_items:
                m_val = min(days_counts)
                idx = days_counts.index(m_val)
                days_counts[idx] += 1
                
    # Generate timestamps
    assigned_dates = []
    base_date = current_date
    for count in days_counts:
        if count <= 0: continue
        if count == 1:
            assigned_dates.append(base_date)
        else:
            if order == "asc":
                avail = (24*3600) - (base_date.hour*3600 + base_date.minute*60 + base_date.second) - 60
                if avail <= 0: avail = 3600
                interval = avail / count
                for i in range(count):
                    assigned_dates.append(base_date + datetime.timedelta(seconds=int(interval * i)))
            else:
                avail = (base_date.hour*3600 + base_date.minute*60 + base_date.second) - 60
                if avail <= 0: avail = 3600
                interval = avail / count
                for i in range(count):
                    assigned_dates.append(base_date - datetime.timedelta(seconds=int(interval * i)))
                    
        if order == "asc":
            base_date += datetime.timedelta(days=1)
        else:
            base_date -= datetime.timedelta(days=1)
            
    # Apply to items
    if order == "desc":
        sorted_items.reverse()
        
    success_count = 0
    errors = []
    
    if len(sorted_items) != len(assigned_dates):
        print(f"⚠️ [dist] {len(sorted_items)} ítems pero {len(assigned_dates)} fechas generadas.")
        
    for item, assign_dt in zip(sorted_items, assigned_dates):
        watched_str = assign_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        
        should_update_db = True
        if req.sync_remote:
            success = perform_plex_surgery(item, watched_str, main_loop=main_loop)
            if not success:
                should_update_db = False
                error_msg = f"Fallo en Plex Cloud para: {item.get('title')}"
                errors.append(error_msg)
                print(f"Skipping DB update for {item.get('title')} because Plex surgery failed.")
                
        p_guid = item.get("plex_guid") or item.get("guid")
        if should_update_db:
            success_count += 1
            conn_update = get_db_connection()
            conn_update.row_factory = sqlite3.Row
            c_update = conn_update.cursor()
            
            row = None
            if item.get("id"):
                c_update.execute("SELECT id FROM watch_history WHERE id = ?", (item["id"],))
                row = c_update.fetchone()
            elif p_guid:
                c_update.execute("SELECT id FROM watch_history WHERE plex_guid = ?", (p_guid,))
                row = c_update.fetchone()
            elif item.get("show_tmdb_id") and item.get("season") is not None and item.get("episode") is not None:
                c_update.execute("SELECT id FROM watch_history WHERE media_type='episode' AND show_tmdb_id = ? AND season = ? AND episode = ?", (item["show_tmdb_id"], item["season"], item["episode"]))
                row = c_update.fetchone()
            elif item.get("show_title") and item.get("season") is not None and item.get("episode") is not None:
                c_update.execute("SELECT id FROM watch_history WHERE media_type='episode' AND show_title = ? AND season = ? AND episode = ?", (item["show_title"], item["season"], item["episode"]))
                row = c_update.fetchone()
            
            if row:
                if req.sync_remote:
                    c_update.execute("UPDATE watch_history SET watched_at = ?, created_at = ? WHERE id = ?", (watched_str, now_utc, row["id"]))
                else:
                    c_update.execute("UPDATE watch_history SET watched_at = ? WHERE id = ?", (watched_str, row["id"]))
            else:
                imdb_id, tmdb_id, tvdb_id = extract_ids(item.get("Guid", []))
                c_update.execute("""
                    INSERT INTO watch_history (origin, title, show_title, media_type, season, episode, plex_guid, plex_show_guid, imdb_id, tmdb_id, tvdb_id, show_tmdb_id, watched_at, created_at, duration, poster_path)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, ('manual', item.get("title"), item.get("show_title"), 'episode', item.get("season"), item.get("episode"), p_guid, item.get("plex_show_guid"), imdb_id, tmdb_id, tvdb_id, item.get("show_tmdb_id"), watched_str, now_utc, item.get("duration", 0), item.get("poster_path")))
                new_id = c_update.lastrowid
                
                # TMDB artwork for new episodes (does not depend on existing in local Plex)
                try:
                    target_show = item.get("show_tmdb_id")
                    if target_show and TMDB_API_KEY:
                        updated_info = download_artwork_sync(
                            "episode", tmdb_id, target_show, item.get("season"), item.get("episode"), item.get("title"), item.get("show_title")
                        )
                        p_art = updated_info.get("poster_path") or None
                        f_art = updated_info.get("fanart_path") or None
                        u_title = updated_info.get("title") or None
                        u_show_title = updated_info.get("show_title") or None
                        c_update.execute("""
                            UPDATE watch_history 
                            SET poster_path = COALESCE(?, poster_path), 
                                fanart_path = COALESCE(?, fanart_path),
                                title = COALESCE(?, title),
                                show_title = COALESCE(?, show_title)
                            WHERE id = ?
                        """, (p_art, f_art, u_title, u_show_title, new_id))
                except Exception as e:
                    print(f"Error descargando carátulas TMDB para episodio {item.get('title')}: {e}")
            
            conn_update.commit()
            conn_update.close()
            
        # Short 0.75s delay to prevent rate-limiting the Plex Cloud GraphQL API
        time.sleep(0.75)
        
        if main_loop:
            try: asyncio.run_coroutine_threadsafe(manager.broadcast(json.dumps({"type": "bulk_update_progress", "current": success_count, "total": total_items, "item_title": item.get("title"), "season": item.get("season", ""), "episode": item.get("episode", "")})), main_loop)
            except Exception: pass
        
    if success_count == total_items:
        print("[background] Update success")
    elif success_count > 0:
        print(f"[background] Update partial errors: {errors}")
    else:
        print(f"[background] Update error: {errors}")
        
    if main_loop:
        try:
            msg = json.dumps({"type": "reload_history"})
            asyncio.run_coroutine_threadsafe(manager.broadcast(msg), main_loop)
        except Exception as e:
            print(f"[background] Error broadcasting reload: {e}")

@app.put("/api/history/{item_id}")
async def update_history_item(item_id: int, req: UpdateHistoryRequest, background_tasks: BackgroundTasks, authorization: str = Depends(verify_api_key)):
    loop = asyncio.get_running_loop()
    background_tasks.add_task(_update_in_background, item_id, req, loop)
    return {"success": True, "status": "success", "message": "Procesando en segundo plano..."}


class RefreshMetadataRequest(BaseModel):
    id: int
    scope: Optional[str] = "item"
    days: Optional[int] = 7


@app.post("/api/history/refresh_metadata")
async def refresh_history_metadata(req: RefreshMetadataRequest, authorization: str = Depends(verify_api_key)):
    conn = get_db_connection()
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM watch_history WHERE id = ?", (req.id,))
    target_row = cursor.fetchone()
    if not target_row:
        conn.close()
        return JSONResponse(status_code=404, content={"status": "error", "message": "Item not found"})

    target_item = dict(target_row)

    if req.scope == "item":
        cursor.execute("SELECT id, tmdb_id, show_tmdb_id, media_type, season, episode, title, show_title, poster_path, fanart_path FROM watch_history WHERE id = ?", (req.id,))
    elif req.scope == "series" and target_item.get("media_type") == "episode":
        s_id = target_item.get("show_tmdb_id")
        s_title = target_item.get("show_title")
        if s_id:
            cursor.execute("SELECT id, tmdb_id, show_tmdb_id, media_type, season, episode, title, show_title, poster_path, fanart_path FROM watch_history WHERE media_type = 'episode' AND (show_tmdb_id = ? OR show_title = ?)", (s_id, s_title))
        else:
            cursor.execute("SELECT id, tmdb_id, show_tmdb_id, media_type, season, episode, title, show_title, poster_path, fanart_path FROM watch_history WHERE media_type = 'episode' AND show_title = ?", (s_title,))
    elif req.scope == "day":
        day_str = (target_item.get("watched_at") or "")[:10]
        cursor.execute("SELECT id, tmdb_id, show_tmdb_id, media_type, season, episode, title, show_title, poster_path, fanart_path FROM watch_history WHERE substr(watched_at, 1, 10) = ?", (day_str,))
    elif req.scope == "days":
        d_val = max(1, min(365, int(req.days or 7)))
        cutoff = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=d_val)).strftime("%Y-%m-%dT%H:%M:%SZ")
        cursor.execute("SELECT id, tmdb_id, show_tmdb_id, media_type, season, episode, title, show_title, poster_path, fanart_path FROM watch_history WHERE watched_at >= ?", (cutoff,))
    else:
        cursor.execute("SELECT id, tmdb_id, show_tmdb_id, media_type, season, episode, title, show_title, poster_path, fanart_path FROM watch_history WHERE id = ?", (req.id,))

    rows = cursor.fetchall()
    conn.close()

    total = len(rows)
    if total == 0:
        return {"status": "success", "updated": 0, "total": 0}

    updated_count = 0
    async with httpx.AsyncClient() as client:
        # Pre-warm DNS cache for TMDB hosts
        for tmdb_host in ("api.themoviedb.org", "image.tmdb.org"):
            try: socket.getaddrinfo(tmdb_host, 443)
            except Exception: pass

        chunk_size = 10
        conn = get_db_connection()
        cursor = conn.cursor()

        for i in range(0, total, chunk_size):
            chunk = rows[i:i + chunk_size]
            tasks = []
            for r in chunk:
                r_id, m_tmdb, s_tmdb, m_type, season, episode, title, show_title, p_path, f_path = r
                t_movie = m_tmdb if m_type == "movie" else None
                t_show = (s_tmdb or m_tmdb) if m_type == "episode" else None
                tasks.append(download_artwork_async(client, m_type, t_movie, t_show, season, episode, title, show_title))

            results = await asyncio.gather(*tasks, return_exceptions=True)

            for r, res in zip(chunk, results):
                if isinstance(res, Exception) or not isinstance(res, dict):
                    continue
                r_id = r[0]
                p_p = res.get("poster_path") or None
                f_p = res.get("fanart_path") or None
                u_t = res.get("title") or None
                u_st = res.get("show_title") or None

                cursor.execute("""
                    UPDATE watch_history
                    SET poster_path = COALESCE(?, poster_path),
                        fanart_path = COALESCE(?, fanart_path),
                        title = COALESCE(?, title),
                        show_title = COALESCE(?, show_title)
                    WHERE id = ?
                """, (p_p, f_p, u_t, u_st, r_id))
                updated_count += 1

            conn.commit()

            if total > 1:
                try:
                    await manager.broadcast(json.dumps({
                        "type": "bulk_update_progress",
                        "current": min(i + chunk_size, total),
                        "total": total
                    }))
                except Exception:
                    pass
            await asyncio.sleep(0.1)

        conn.close()

    try:
        await manager.broadcast(json.dumps({"type": "reload_history"}))
    except Exception:
        pass

    return {"status": "success", "updated": updated_count, "total": total}


class FixMatchRequest(BaseModel):
    id: int
    new_tmdb_id: int
    media_type: str # "movie" or "tv" / "episode"
    season: Optional[int] = None
    episode: Optional[int] = None
    scope: Optional[str] = "item" # "item" or "series"


@app.post("/api/history/fix_match")
async def fix_history_match(req: FixMatchRequest, authorization: str = Depends(verify_api_key)):
    conn = get_db_connection()
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM watch_history WHERE id = ?", (req.id,))
    target_row = cursor.fetchone()
    if not target_row:
        conn.close()
        return JSONResponse(status_code=404, content={"status": "error", "message": "Item not found"})

    target_item = dict(target_row)
    sync_lang = os.getenv("SYNC_LANGUAGE", "en")
    target_media_type = "episode" if req.media_type in ["tv", "episode"] else "movie"

    updated_count = 0
    async with httpx.AsyncClient() as client:
        # Pre-warm DNS cache for TMDB hosts
        for tmdb_host in ("api.themoviedb.org", "image.tmdb.org"):
            try: socket.getaddrinfo(tmdb_host, 443)
            except Exception: pass

        if target_media_type == "movie":
            updated_info = await download_artwork_async(
                client, "movie", req.new_tmdb_id, None, None, None, "", ""
            )
            tmdb_headers = {}
            if len(TMDB_API_KEY) > 40:
                tmdb_headers["Authorization"] = f"Bearer {TMDB_API_KEY}"
                auth_param = ""
            else:
                auth_param = f"api_key={TMDB_API_KEY}&"

            m_data = await fetch_json(client, f"https://api.themoviedb.org/3/movie/{req.new_tmdb_id}?{auth_param}language={sync_lang}", headers=tmdb_headers)
            new_year = None
            if m_data and m_data.get("release_date"):
                try: new_year = int(m_data["release_date"].split("-")[0])
                except Exception: pass

            p_p = updated_info.get("poster_path")
            f_p = updated_info.get("fanart_path")
            new_title = updated_info.get("title") or (m_data.get("title") if m_data else None) or target_item.get("title")

            cursor.execute("""
                UPDATE watch_history
                SET media_type = 'movie',
                    tmdb_id = ?,
                    show_tmdb_id = NULL,
                    imdb_id = NULL,
                    tvdb_id = NULL,
                    season = NULL,
                    episode = NULL,
                    show_title = NULL,
                    title = ?,
                    year = COALESCE(?, year),
                    poster_path = COALESCE(?, poster_path),
                    fanart_path = COALESCE(?, fanart_path)
                WHERE id = ?
            """, (req.new_tmdb_id, new_title, new_year, p_p, f_p, req.id))
            conn.commit()
            updated_count = 1

        else: # episode
            new_show_id = req.new_tmdb_id
            new_season = req.season or target_item.get("season") or 1
            new_episode = req.episode or target_item.get("episode") or 1

            if req.scope == "series" and target_item.get("media_type") == "episode":
                old_show_id = target_item.get("show_tmdb_id")
                old_show_title = target_item.get("show_title")
                if old_show_id:
                    cursor.execute("SELECT id, season, episode, title, show_title FROM watch_history WHERE media_type = 'episode' AND (show_tmdb_id = ? OR show_title = ?)", (old_show_id, old_show_title))
                else:
                    cursor.execute("SELECT id, season, episode, title, show_title FROM watch_history WHERE media_type = 'episode' AND show_title = ?", (old_show_title,))
                rows_to_update = cursor.fetchall()
            else:
                rows_to_update = [(req.id, new_season, new_episode, target_item.get("title"), target_item.get("show_title"))]

            for r_id, s_num, e_num, old_t, old_st in rows_to_update:
                updated_info = await download_artwork_async(
                    client, "episode", None, new_show_id, s_num, e_num, old_t, old_st
                )
                p_p = updated_info.get("poster_path")
                f_p = updated_info.get("fanart_path")
                u_title = updated_info.get("title")
                u_show_title = updated_info.get("show_title")

                cursor.execute("""
                    UPDATE watch_history
                    SET media_type = 'episode',
                        show_tmdb_id = ?,
                        show_imdb_id = NULL,
                        show_tvdb_id = NULL,
                        tmdb_id = NULL,
                        imdb_id = NULL,
                        tvdb_id = NULL,
                        season = ?,
                        episode = ?,
                        title = COALESCE(?, title),
                        show_title = COALESCE(?, show_title),
                        poster_path = COALESCE(?, poster_path),
                        fanart_path = COALESCE(?, fanart_path)
                    WHERE id = ?
                """, (new_show_id, s_num, e_num, u_title, u_show_title, p_p, f_p, r_id))
                updated_count += 1

            conn.commit()

    conn.close()

    try:
        await manager.broadcast(json.dumps({"type": "reload_history"}))
    except Exception:
        pass

    return {"status": "success", "updated": updated_count}




# --- PLEX SYNC BACKGROUND LOGIC ---

SYNC_INTERVAL = 900

def load_settings():
    if os.path.exists(SETTINGS_FILE):
        with open(SETTINGS_FILE, "r") as f:
            return json.load(f)
    return {"last_sync_date": ""}

def save_settings(settings):
    tmp_file = SETTINGS_FILE + ".tmp"
    with open(tmp_file, "w") as f:
        json.dump(settings, f)
    os.replace(tmp_file, SETTINGS_FILE)

def get_plex_libraries():
    try:
        r = requests.get(f"{PLEX_URL}/library/sections", headers=plex_headers, timeout=10)
        if r.status_code == 200:
            data = r.json()
            sections = data.get("MediaContainer", {}).get("Directory", [])
            return [{"key": s["key"], "type": s.get("type")} for s in sections if s.get("type") in ["movie", "show"]]
    except Exception as e:
        print(f"Error getting Plex libraries: {sanitize_log(str(e))}")
    return []

def get_real_plex_history_map():
    print("Fetching real playback history from Plex...")
    history_map = {}
    try:
        url = f"{PLEX_URL}/status/sessions/history/all"
        r = requests.get(url, headers=plex_headers, timeout=10)
        if r.status_code == 200:
            data = r.json()
            sessions = data.get("MediaContainer", {}).get("Metadata", [])
            for session in sessions:
                rating_key = session.get("ratingKey")
                viewed_at = session.get("viewedAt")
                if rating_key and viewed_at:
                    if rating_key not in history_map or viewed_at < history_map[rating_key]:
                        history_map[rating_key] = viewed_at
    except Exception as e:
        print(f"Error fetching real history: {sanitize_log(str(e))}")
        
    oldest_timestamp = 946684800
    if history_map:
        oldest_in_map = min(history_map.values())
        oldest_timestamp = oldest_in_map - 86400
        
    return history_map, oldest_timestamp

def get_oldest_date(rating_key, metadata_id, xml_watched_at):
    fechas = []
    if xml_watched_at:
        fechas.append(xml_watched_at)
        
    # Local History API
    try:
        hist_url = f"{PLEX_URL}/status/sessions/history/all?metadataItemID={rating_key}"
        local_headers = {"Accept": "application/json", "X-Plex-Token": PLEX_TOKEN}
        hr = requests.get(hist_url, headers=local_headers, timeout=5)
        
        if hr.status_code == 200:
            try:
                sessions = hr.json().get("MediaContainer", {}).get("Metadata", [])
                for s in sessions:
                    vat = s.get("viewedAt")
                    if vat:
                        utc_dt = datetime.datetime.fromtimestamp(vat, tz=datetime.timezone.utc)
                        fechas.append(utc_dt.strftime('%Y-%m-%dT%H:%M:%SZ'))
            except Exception as json_err:
                print(f"⚠️ Error parsing JSON from local history for {rating_key}: {json_err}", flush=True)
        elif hr.status_code == 401:
            print(f"❌ Access denied (401) in local API for {rating_key}. Check Token.", flush=True)
        elif hr.status_code == 404:
            pass # No local history for this item
    except requests.exceptions.RequestException as req_err:
        print(f"❌ Connection error to local Plex server ({PLEX_URL}): {sanitize_log(str(req_err))}", flush=True)
    except Exception as e:
        print(f"❌ Unknown error processing local history for {rating_key}: {e}", flush=True)
        
# NOTE: We have removed the individual slow GraphQL query (get_plex_activity_nodes) 
    # from this phase. Smart Extractor V2 is now responsible for querying dates from the cloud.
        
    if not fechas:
        return xml_watched_at
        
    return min(fechas)

def build_payload_from_plex(item, media_type, show_map=None, exact_watched_at=None):
    if show_map is None: show_map = {}
    
    guid = item.get("guid", "")
    
    # Completely ignore any content that does not have a real match in Plex (local/none agent)
    if "tv.plex.agents.none" in guid or "local://" in guid:
        return None
        
    if exact_watched_at:
        utc_dt = datetime.datetime.fromtimestamp(exact_watched_at, tz=datetime.timezone.utc)
        watched_at = utc_dt.strftime('%Y-%m-%dT%H:%M:%SZ')
    else:
        last_viewed_at = item.get("lastViewedAt")
        if last_viewed_at:
            utc_dt = datetime.datetime.fromtimestamp(last_viewed_at, tz=datetime.timezone.utc)
            watched_at = utc_dt.strftime('%Y-%m-%dT%H:%M:%SZ')
            
            guid = item.get("guid", "")
            metadata_id = guid.split("/")[-1]
            rating_key = item.get("ratingKey")
            
            real_date = get_oldest_date(rating_key, metadata_id, watched_at)
            if real_date and real_date != watched_at:
                print(f"🔄 Date fixed from {watched_at} to {real_date} for: {item.get('title')}", flush=True)
                watched_at = real_date
        else:
            # Fallback if no lastViewedAt but has viewCount
            watched_at = datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        
    guids = []
    if item.get("Guid"):
        guids = item["Guid"]
        
    payload = {
        "event": "media.scrobble",
        "Metadata": {
            "type": "episode" if media_type == "episode" else "movie",
            "title": item.get("title"),
            "guid": item.get("guid"),
            "Guid": guids,
            "thumb": item.get("thumb"),
            "watched_at": watched_at,
            "duration": item.get("duration", 0),
            "year": item.get("year")
        }
    }
    
    if media_type == "episode":
        payload["Metadata"]["grandparentTitle"] = item.get("grandparentTitle")
        payload["Metadata"]["parentIndex"] = item.get("parentIndex")
        payload["Metadata"]["index"] = item.get("index")
        payload["Metadata"]["grandparentKey"] = item.get("grandparentKey")
        
        # Recover global Show IDs using show_map (Phase A)
        parent_key = item.get("grandparentRatingKey")
        if parent_key and parent_key in show_map:
            show_data = show_map[parent_key]
            payload["Metadata"]["grandparentGuid"] = show_data["guid"]
            payload["Metadata"]["grandparentGuids"] = show_data["Guid"]
            payload["Metadata"]["show_year"] = show_data.get("year")
        else:
            if "grandparentGuid" in item:
                payload["Metadata"]["grandparentGuid"] = item.get("grandparentGuid")
            if "grandparentGuids" in item:
                payload["Metadata"]["grandparentGuids"] = item.get("grandparentGuids")
        
    return payload

def push_all_to_db(main_loop=None):
    print("Starting FULL PUSH from Plex to local DB (Library Scan)...")
    
    payloads = []
    scan_failed = False
    sections = get_plex_libraries()
    
    # Phase 0: Pre-flight to get total items for WebSocket progress
    total_items_to_process = 0
    lib_names = {}
    for sec in sections:
        headers = plex_headers.copy()
        headers["X-Plex-Container-Start"] = "0"
        headers["X-Plex-Container-Size"] = "0"
        try:
            if sec["type"] == "movie":
                r = requests.get(f"{PLEX_URL}/library/sections/{sec['key']}/all", headers=headers, timeout=10)
            elif sec["type"] == "show":
                r = requests.get(f"{PLEX_URL}/library/sections/{sec['key']}/all?type=4", headers=headers, timeout=10)
            else:
                continue
            if r.status_code == 200:
                mc = r.json().get("MediaContainer", {})
                total_items_to_process += mc.get("totalSize", 0)
                lib_names[sec['key']] = mc.get("title1", sec.get("title", f"Library {sec['key']}"))
        except Exception as e:
            print(f"Error pre-flighting section {sec['key']}: {e}")
    
    def _notify_step1(current_count, lib_name):
        if not main_loop: return
        try:
            msg = json.dumps({
                "type": "import_progress",
                "step": 0,
                "library": lib_name,
                "current": current_count,
                "total": total_items_to_process
            })
            asyncio.run_coroutine_threadsafe(manager.broadcast(msg), main_loop)
        except Exception: pass
    
    processed_items_count = 0
    
    # Phase A: In-Memory Mapping of all Shows (with pagination)
    show_map = {}
    for sec in sections:
        if sec["type"] == "show":
            start = 0
            size = 500
            while True:
                headers = plex_headers.copy()
                headers["X-Plex-Container-Start"] = str(start)
                headers["X-Plex-Container-Size"] = str(size)
                try:
                    r = requests.get(f"{PLEX_URL}/library/sections/{sec['key']}/all?includeGuids=1", headers=headers, timeout=60)
                    if r.status_code == 200:
                        items = r.json().get("MediaContainer", {}).get("Metadata", [])
                        if not items: break
                        for item in items:
                            show_map[item.get("ratingKey")] = {
                                "guid": item.get("guid"),
                                "Guid": item.get("Guid", []),
                                "year": item.get("year")
                            }
                        start += size
                    else:
                        scan_failed = True
                        break
                except Exception as e:
                    print(f"Error mapping shows in section {sec['key']}: {e}")
                    scan_failed = True
                    break

    # Phase B: Immediate Extraction and Insertion
    conn = get_db_connection()
    cursor = conn.cursor()
    count = 0
    seen_keys = set()
    
    for sec in sections:
        start = 0
        size = 500
        sec_processed = 0
        limit_reached = False
        
        while True:
            if limit_reached: break
            headers = plex_headers.copy()
            headers["X-Plex-Container-Start"] = str(start)
            headers["X-Plex-Container-Size"] = str(size)
            
            try:
                if sec["type"] == "movie":
                    r = requests.get(f"{PLEX_URL}/library/sections/{sec['key']}/all?includeGuids=1", headers=headers, timeout=60)
                elif sec["type"] == "show":
                    r = requests.get(f"{PLEX_URL}/library/sections/{sec['key']}/all?type=4&includeGuids=1", headers=headers, timeout=60)
                else:
                    break
                    
                if r.status_code == 200:
                    items = r.json().get("MediaContainer", {}).get("Metadata", [])
                    if not items: break
                    
                    for item in items:
                        if item.get("viewCount", 0) > 0:
                            actual_media_type = "movie" if sec["type"] == "movie" else "episode"
                            
                            if sec["type"] == "movie":
                                dedup_key = ("movie", item.get("title"), item.get("year"))
                            else:
                                dedup_key = ("episode", item.get("grandparentTitle"), item.get("parentIndex"), item.get("index"))
                                
                            if dedup_key in seen_keys:
                                continue
                            seen_keys.add(dedup_key)
                                
                            p = build_payload_from_plex(item, actual_media_type, show_map)
                            if not p:
                                continue
                                
                            if process_plex_payload(p, cursor, is_bulk=True):
                                count += 1
                                
                            # Write to DB on the fly to see it in the dashboard in real time
                            conn.commit()
                            
                            sec_processed += 1
                        
                        processed_items_count += 1
                        if processed_items_count % 20 == 0 or processed_items_count == total_items_to_process:
                            lib_title = lib_names.get(sec['key'], f"Library {sec['key']}")
                            _notify_step1(processed_items_count, lib_title)
                            print(f"[Import Local] Processed {processed_items_count}/{total_items_to_process} ({lib_title})")
                            
                    start += size
                else:
                    scan_failed = True
                    break
            except Exception as e:
                print(f"Error scanning section {sec['key']}: {e}")
                scan_failed = True
                break
            
    conn.close()
    _notify_step1(total_items_to_process, "Finished")
    print(f"✅ Initial Sync completed! {count} items processed.")
    return not scan_failed
    
def push_recent_to_db(last_sync_utc_str, main_loop=None):
    print("Starting INCREMENTAL PUSH from Plex to local DB...")
    try:
        last_sync_dt = datetime.datetime.strptime(last_sync_utc_str, '%Y-%m-%dT%H:%M:%SZ')
        last_sync_ts = int(last_sync_dt.replace(tzinfo=datetime.timezone.utc).timestamp())
    except Exception:
        last_sync_ts = 0
    # Safety margin: re-read the last 2 minutes (duplicates are ignored by dedupe)
    last_sync_ts = max(0, last_sync_ts - 120)

    my_id = get_my_plex_account_id()
    recent_sessions = []
    fetch_failed = False

    offset = 0
    limit = 50

    while True:
        url = f"{PLEX_URL}/status/sessions/history/all?sort=viewedAt:desc&X-Plex-Container-Start={offset}&X-Plex-Container-Size={limit}"
        try:
            r = requests.get(url, headers=plex_headers, timeout=15)
        except Exception as e:
            print(f"Error fetching history: {sanitize_log(str(e))}")
            fetch_failed = True
            break

        if r.status_code != 200:
            print(f"Error fetching history: Plex answered HTTP {r.status_code}")
            fetch_failed = True
            break

        raw_sessions = r.json().get("MediaContainer", {}).get("Metadata", [])
        if not raw_sessions:
            break

        should_break = False
        for s in raw_sessions:
            if s.get("viewedAt", 0) < last_sync_ts:
                should_break = True
                break
            if not my_id or str(s.get("accountID", "")) == my_id:
                recent_sessions.append(s)

        if should_break or len(raw_sessions) < limit:
            break

        offset += limit

    if not recent_sessions:
        print("No new watches in Plex since last sync.")
        return not fetch_failed

    print(f"Found {len(recent_sessions)} recent watches in Plex. Processing...")

    detail_failed = False
    payloads = []
    for session in recent_sessions:
        r_key = session.get("ratingKey")
        viewed_at = session.get("viewedAt")
        if not r_key or not viewed_at:
            continue

        try:
            det_r = requests.get(f"{PLEX_URL}/library/metadata/{r_key}", headers=plex_headers, timeout=10)
            if det_r.status_code == 200:
                item_data = det_r.json().get("MediaContainer", {}).get("Metadata", [])[0]
                m_type = item_data.get("type")
                if m_type in ["movie", "episode"]:
                    payload = build_payload_from_plex(item_data, m_type, exact_watched_at=viewed_at)
                    if payload:
                        payloads.append(payload)
            elif det_r.status_code != 404:
                # 404 = the item was removed from Plex meanwhile (nothing to retry).
                detail_failed = True
        except Exception as e:
            print(f"[push_recent_to_db] Error processing ratingKey {r_key}: {sanitize_log(str(e))}")
            detail_failed = True

    if payloads:
        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            for p in payloads:
                process_plex_payload(p, cursor, is_bulk=False)
            conn.commit()
        finally:
            conn.close()
        print(f"🚀 Incremental items processed.")
        if main_loop:
            try:
                msg = json.dumps({"type": "reload_history"})
                asyncio.run_coroutine_threadsafe(manager.broadcast(msg), main_loop)
            except Exception:
                pass
    return not (fetch_failed or detail_failed)

_plex_items_cache = {"data": None, "ts": 0}
_CACHE_TTL = 300  # 5 minutos

def get_plex_items_map(force_refresh=False):
    now = time.time()
    if not force_refresh and _plex_items_cache["data"] and (now - _plex_items_cache["ts"]) < _CACHE_TTL:
        return _plex_items_cache["data"]

    plex_movies = []
    plex_shows = []
    sections = get_plex_libraries()
    
    for sec in sections:
        try:
            sec_key = sec["key"]
            r = requests.get(f"{PLEX_URL}/library/sections/{sec_key}/all?includeGuids=1", headers=plex_headers, timeout=10)
            if r.status_code == 200:
                items = r.json().get("MediaContainer", {}).get("Metadata", [])
                for item in items:
                    if item.get("type") == "movie":
                        plex_movies.append(item)
                    elif item.get("type") == "show":
                        plex_shows.append(item)
        except Exception as e:
            print(f"[get_plex_items_map] Error on section {sec}: {e}")
            
    _plex_items_cache["data"] = (plex_movies, plex_shows)
    _plex_items_cache["ts"] = now
    return plex_movies, plex_shows

def match_movie(movie_data, plex_movies, tmdb_id=None, year=None, imdb_id=None, tvdb_id=None):
    # 1. Strict cascade by external IDs: TMDB -> IMDb -> TVDB (highest priority first)
    # extract_ids() returns (imdb_id, tmdb_id, tvdb_id) -> indices (1, 0, 2)
    for idx, target_val in ((1, tmdb_id), (0, imdb_id), (2, tvdb_id)):
        if target_val:
            t_str = str(target_val)
            for pm in plex_movies:
                if extract_ids(pm.get("Guid", []))[idx] == t_str:
                    return pm
    # 2. Match by exact title + year
    title = (movie_data.get("movie", {}).get("title") or "").lower()
    candidates = []
    for pm in plex_movies:
        if (pm.get("title") or "").lower() == title:
            if year and pm.get("year") and abs(int(pm.get("year")) - int(year)) <= 1:
                return pm  # exact match title+year -> return immediately
            candidates.append(pm)
    # 3. Fallback: exact title without year (only if single candidate)
    if len(candidates) == 1:
        return candidates[0]
    return None

def match_show(show_data, plex_shows, show_tmdb_id=None, year=None, show_imdb_id=None, show_tvdb_id=None):
    # 1. Strict cascade by external IDs: TMDB -> IMDb -> TVDB
    for idx, target_val in ((1, show_tmdb_id), (0, show_imdb_id), (2, show_tvdb_id)):
        if target_val:
            t_str = str(target_val)
            for ps in plex_shows:
                if extract_ids(ps.get("Guid", []))[idx] == t_str:
                    return ps.get("ratingKey")
    # 2. Exact title + year
    title = (show_data.get("show", {}).get("title") or "").lower()
    candidates = []
    for ps in plex_shows:
        ps_title = (ps.get("title") or "").lower()
        if ps_title == title:
            if year and ps.get("year") and abs(int(ps.get("year")) - int(year)) <= 1:
                return ps.get("ratingKey")
            candidates.append(ps)
        elif difflib.SequenceMatcher(None, ps_title, title).ratio() > 0.92:
            candidates.append(ps)
    if len(candidates) == 1:
        return candidates[0].get("ratingKey")
    return None



def push_cloud_orphans_to_db(main_loop=None):
    print("Starting SMART EXTRACTOR V2 from Plex Cloud to local DB...")
    is_debug = os.getenv("DEBUG") == "true"
    
    conn = get_db_connection()
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    
    # Pre-load existing IDs by GUID to check for collisions
    cursor.execute("SELECT id, plex_guid, watched_at FROM watch_history WHERE plex_guid IS NOT NULL")
    local_items_by_guid = {}
    for r in cursor.fetchall():
        if r["plex_guid"]:
            local_items_by_guid[r["plex_guid"]] = {"id": r["id"], "watched_at": r["watched_at"]}
            
    url_graphql = "https://community.plex.tv/api"
    headers_fetch = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "x-plex-client-identifier": PLEX_CLIENT_ID,
        "x-plex-token": PLEX_TOKEN
    }
    
    query_primary = """
    query GetActivityFeed($first: PaginationInt!, $after: String, $types: [ActivityType!]!) {
      activityFeed(first: $first, after: $after, types: $types) {
        pageInfo { hasNextPage endCursor }
        nodes {
          id date __typename
          metadataItem { 
             __typename title type guid index 
             parent { index title }
             grandparent { title guid }
          }
        }
      }
    }
    """
    
    query_secondary = """
    query GetActivityFeed($first: PaginationInt!, $after: String, $metadataID: ID, $types: [ActivityType!]!, $includeDescendants: Boolean = false) {
      activityFeed(
        first: $first
        after: $after
        metadataID: $metadataID
        types: $types
        includeDescendants: $includeDescendants
      ) {
        nodes {
          date
          metadataItem {
            title type index guid
            parent { index title }
            grandparent { title guid }
          }
        }
        pageInfo { endCursor hasNextPage }
      }
    }
    """
    
    has_next = True
    page_cursor = None
    lang = os.getenv("SYNC_LANGUAGE", "en")
    now_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    
    count_orphans = 0
    count_updates = 0
    items_notified = 0
    
    processed_shows = set()
    show_titles_cache = {}
    cloud_failed = False
    history_failed = [False]
    
    task_queue = queue.Queue()
    result_queue = queue.Queue()
    rate_limit_event = threading.Event()
    rate_limit_event.set()
    
    request_lock = threading.Lock()
    last_request_time = [0.0]
    
    def wait_for_rate_limit():
        rate_limit_event.wait()
        with request_lock:
            now = time.time()
            time_since_last = now - last_request_time[0]
            if time_since_last < 0.25:
                time.sleep(0.25 - time_since_last)
            last_request_time[0] = time.time()
            
    def _notify_step2(count, orphans, updates):
        if not main_loop: return
        try:
            msg = json.dumps({
                "type": "import_progress",
                "step": 1,
                "count": count,
                "orphans": orphans,
                "updates": updates
            })
            asyncio.run_coroutine_threadsafe(manager.broadcast(msg), main_loop)
        except Exception: pass

    def worker_loop():
        while True:
            task = task_queue.get()
            if task is None:
                task_queue.task_done()
                break
                
            task_type = task.get("type")
            try:
                if task_type == "orphan":
                    resolve_orphan(task["node"], task["meta"], task["guid"], task["cloud_date"])
                elif task_type == "show_history":
                    resolve_show_history(task["show_id"], task["show_title"])
            except Exception as e:
                print(f"❌ [Worker] Error en tarea {task_type}: {e}")
            task_queue.task_done()

    def resolve_orphan(node, meta, guid, cloud_date):
        try:
            plex_metadata_id = guid.split("/")[-1]
            meta_url = f"https://metadata.provider.plex.tv/library/metadata/{plex_metadata_id}?X-Plex-Token={PLEX_TOKEN}&X-Plex-Language={lang}"
            
            wait_for_rate_limit()
            m_resp = requests.get(meta_url, headers={"Accept": "application/json"}, timeout=10)
            
            if m_resp.status_code == 429:
                retry = int(m_resp.headers.get("Retry-After", "60"))
                print(f"⏳ [Worker-429] Huérfano {meta.get('title')}: Esperando {retry}s...")
                rate_limit_event.clear()
                time.sleep(retry)
                rate_limit_event.set()
                task_queue.put({"type": "orphan", "node": node, "meta": meta, "guid": guid, "cloud_date": cloud_date})
                return
                
            if m_resp.status_code == 200:
                m_data = m_resp.json().get("MediaContainer", {}).get("Metadata", [])
                if m_data:
                    item = m_data[0]
                    m_type = item.get("type")
                    if m_type not in ["movie", "episode"]: return
                    actual_media_type = m_type
                    p = build_payload_from_plex(item, actual_media_type)
                    if not p: return
                    p["Metadata"]["watched_at"] = cloud_date
                    
                    if actual_media_type == "episode" and "grandparentGuid" in item:
                        gp_guid = item["grandparentGuid"]
                        cloud_guids = []
                        cloud_title = None
                        gp_id = gp_guid.split("/")[-1]
                        
                        try:
                            gp_url = f"https://metadata.provider.plex.tv/library/metadata/{gp_id}?X-Plex-Token={PLEX_TOKEN}&X-Plex-Language={lang}"
                            wait_for_rate_limit()
                            gp_resp = requests.get(gp_url, headers={"Accept": "application/json"}, timeout=5)
                            if gp_resp.status_code == 200:
                                gp_data = gp_resp.json().get("MediaContainer", {}).get("Metadata", [])
                                if gp_data:
                                    cloud_title = gp_data[0].get("title")
                                    cloud_guids = gp_data[0].get("Guid", [])
                        except Exception: pass
                        
                        p["_cloud_gp_title"] = cloud_title
                        p["_cloud_gp_guids"] = cloud_guids
                        p["_gp_guid"] = gp_guid
                    
                    result_queue.put({"type": "insert_orphan", "payload": p, "guid": guid, "cloud_date": cloud_date, "meta": meta})
        except Exception as e:
            print(f"❌ [Worker] Error rescuing orphan {guid}: {e}")

    def resolve_show_history(show_id, show_title):
        h_next = True
        p_cursor = None
        page_num = 1
        
        while h_next:
            payload_sec = {
                "query": query_secondary,
                "variables": {
                    "first": 50,
                    "after": p_cursor,
                    "types": ["WATCH_HISTORY"],
                    "includeDescendants": True,
                    "metadataID": show_id
                },
                "operationName": "GetActivityFeed"
            }
            start_time = time.time()
            success = False
            
            while True:
                try:
                    wait_for_rate_limit()
                    resp_sec = requests.post(url_graphql, headers=headers_fetch, json=payload_sec, timeout=30)
                    if resp_sec.status_code == 429:
                        retry = int(resp_sec.headers.get("Retry-After", "60"))
                        rate_limit_event.clear()
                        time.sleep(retry)
                        rate_limit_event.set()
                        continue
                    if resp_sec.status_code != 200:
                        if time.time() - start_time > 600: break
                        time.sleep(3)
                        continue
                        
                    body = resp_sec.json()
                    if not body or "errors" in body:
                        break
                    data_sec = (body.get("data") or {}).get("activityFeed")
                    if not data_sec:
                        break
                    nodes_sec = data_sec.get("nodes", [])
                    
                    for n_sec in nodes_sec:
                        m_sec = n_sec.get("metadataItem")
                        if m_sec and m_sec.get("type") == "EPISODE":
                            result_queue.put({"type": "process_node", "node": n_sec})
                            
                    p_info = data_sec.get("pageInfo", {})
                    h_next = p_info.get("hasNextPage", False)
                    p_cursor = p_info.get("endCursor")
                    page_num += 1
                    success = True
                    break
                except Exception as e:
                    if time.time() - start_time > 600: break
                    time.sleep(3)
            if not success:
                history_failed[0] = True
                break
                
    def writer_loop():
        nonlocal count_orphans, count_updates, items_notified
        while True:
            msg = result_queue.get()
            if msg is None:
                result_queue.task_done()
                break
                
            mtype = msg["type"]
            try:
                if mtype == "process_node":
                    node = msg["node"]
                    items_notified += 1
                    
                    cloud_date = node.get("date")
                    meta = node.get("metadataItem")
                    if not meta or not meta.get("guid"): 
                        continue
                        
                    guid = meta.get("guid")
                    if guid in local_items_by_guid:
                        local_date = local_items_by_guid[guid]["watched_at"]
                        if cloud_date and local_date:
                            def parse_iso_to_dt(s: str):
                                clean = s.replace("Z", "").split(".")[0]
                                return datetime.datetime.strptime(clean, "%Y-%m-%dT%H:%M:%S")
                            try:
                                cloud_dt = parse_iso_to_dt(cloud_date)
                                local_dt = parse_iso_to_dt(local_date)
                                if cloud_dt < local_dt:
                                    print(f"🔄 Updating date from {local_date} to {cloud_date} for {meta.get('title')}")
                                    cursor.execute("UPDATE watch_history SET watched_at = ?, created_at = ? WHERE id = ?", (cloud_date, now_utc, local_items_by_guid[guid]["id"]))
                                    local_items_by_guid[guid]["watched_at"] = cloud_date
                                    count_updates += 1
                            except Exception: pass
                    else:
                        task_queue.put({"type": "orphan", "node": node, "meta": meta, "guid": guid, "cloud_date": cloud_date})
                        
                elif mtype == "insert_orphan":
                    p = msg["payload"]
                    guid = msg["guid"]
                    cloud_date = msg["cloud_date"]
                    meta = msg.get("meta", {})
                    
                    if "_gp_guid" in p:
                        gp_guid = p["_gp_guid"]
                        if gp_guid not in show_titles_cache:
                            cursor.execute("SELECT show_title FROM watch_history WHERE plex_show_guid = ? LIMIT 1", (gp_guid,))
                            row_show = cursor.fetchone()
                            local_title = row_show["show_title"] if (row_show and row_show["show_title"]) else None
                            show_titles_cache[gp_guid] = {
                                "title": local_title or p.get("_cloud_gp_title"),
                                "guids": p.get("_cloud_gp_guids", [])
                            }
                        cached_data = show_titles_cache[gp_guid]
                        if cached_data["title"]: p["Metadata"]["grandparentTitle"] = cached_data["title"]
                        if cached_data["guids"]: p["Metadata"]["grandparentGuids"] = cached_data["guids"]
                        for k in ["_cloud_gp_title", "_cloud_gp_guids", "_gp_guid"]: p.pop(k, None)

                    if process_plex_payload(p, cursor, is_bulk=True):
                        count_orphans += 1
                        cursor.execute("SELECT id FROM watch_history WHERE plex_guid=?", (guid,))
                        new_r = cursor.fetchone()
                        if new_r:
                            local_items_by_guid[guid] = {"id": new_r["id"], "watched_at": cloud_date}
                            print(f"✅ Orphan inserted: {meta.get('title')}")
                            
                elif mtype == "commit":
                    conn.commit()
            except Exception as e:
                print(f"❌ [Writer] Error en {mtype}: {e}")
            finally:
                _notify_step2(items_notified, count_orphans, count_updates)
                result_queue.task_done()

    workers = []
    for i in range(4):
        t = threading.Thread(target=worker_loop, daemon=True)
        t.start()
        workers.append(t)
        
    writer = threading.Thread(target=writer_loop, daemon=True)
    writer.start()

    retries_primary = 0
    total_nodes_processed = 0
    while has_next:
        payload = {
            "query": query_primary,
            "variables": {"first": 100, "after": page_cursor, "types": ["WATCH_HISTORY", "WATCH_SESSION"]},
            "operationName": "GetActivityFeed"
        }
        start_time = time.time()
        success = False
        
        while True:
            try:
                wait_for_rate_limit()
                resp = requests.post(url_graphql, headers=headers_fetch, json=payload, timeout=20)
                
                if resp.status_code == 429:
                    retry = int(resp.headers.get("Retry-After", "5"))
                    print(f"⚠️ [Plex Rate Limit] Plex temporarily blocked us. Waiting {retry} seconds...")
                    rate_limit_event.clear()
                    time.sleep(retry)
                    rate_limit_event.set()
                    continue
                if resp.status_code != 200:
                    if resp.status_code in (401, 403):
                        print(f"❌ [Error API] HTTP {resp.status_code} (Unauthorized/Forbidden). Aborting sync.")
                        break
                    print(f"⚠️ [Error API] HTTP {resp.status_code}. Retrying in 3s...")
                    if time.time() - start_time > 600: break
                    time.sleep(3)
                    continue
                    
                resp_json = resp.json()
                if "errors" in resp_json:
                    FATAL_CODES = {"NOT_FOUND", "FORBIDDEN", "UNAUTHORIZED", "BAD_USER_INPUT"}
                    is_fatal = any(e.get("extensions", {}).get("code", "") in FATAL_CODES for e in resp_json["errors"])
                    if is_fatal or time.time() - start_time > 600: break
                    time.sleep(3)
                    continue
                success = True
                break
            except Exception as e:
                if time.time() - start_time > 600: break
                time.sleep(3)
                
        if not success:
            cloud_failed = True
            break
            
        data = resp_json.get("data")
        if not data: break
        
        data = data.get("activityFeed", {})
        nodes = data.get("nodes", [])
        page_info = data.get("pageInfo", {})
        
        if not nodes: break
        
        for node in nodes:
            total_nodes_processed += 1
            meta = node.get("metadataItem")
            if not meta: continue
            m_type = meta.get("type")
            
            if m_type == "MOVIE":
                result_queue.put({"type": "process_node", "node": node})
            elif m_type == "EPISODE":
                gp = meta.get("grandparent")
                if not gp:
                    result_queue.put({"type": "process_node", "node": node})
                    continue
                show_guid = gp.get("guid")
                if not show_guid:
                    result_queue.put({"type": "process_node", "node": node})
                    continue
                show_id = show_guid.split("/")[-1]
                if show_id not in processed_shows:
                    processed_shows.add(show_id)
                    task_queue.put({"type": "show_history", "show_id": show_id, "show_title": gp.get("title")})
            elif m_type == "SHOW":
                show_guid = meta.get("guid")
                if not show_guid: continue
                show_id = show_guid.split("/")[-1]
                if show_id not in processed_shows:
                    processed_shows.add(show_id)
                    task_queue.put({"type": "show_history", "show_id": show_id, "show_title": meta.get("title")})
                    
        has_next = page_info.get("hasNextPage", False)
        page_cursor = page_info.get("endCursor")
        result_queue.put({"type": "commit"})
        print(f"[Import Cloud] Processed {total_nodes_processed} items from cloud, found {count_orphans} new orphans so far...")

    # Wait for the cyclic queues to completely settle
    while True:
        if task_queue.unfinished_tasks == 0 and result_queue.unfinished_tasks == 0:
            time.sleep(0.5)
            if task_queue.unfinished_tasks == 0 and result_queue.unfinished_tasks == 0:
                break
        time.sleep(0.5)

    for _ in range(4): task_queue.put(None)
    result_queue.put({"type": "commit"})
    result_queue.put(None)
    
    for w in workers: w.join()
    writer.join()
    
    conn.close()
    print(f"✅ Smart Extractor V2 completed! Inserted {count_orphans} orphans and updated {count_updates} dates.")
    return not (cloud_failed or history_failed[0])


def run_sync(main_loop=None):
    settings = load_settings()
    last_sync = settings.get("last_sync_date")
    is_first_sync = not last_sync
    sync_ok = False
    # Use the START time: anything watched while the sync was running is picked
    # up by the next run (duplicates are harmless thanks to same-day dedupe).
    sync_started_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    try:
        if is_first_sync:
            res1 = push_all_to_db(main_loop)
            res2 = push_cloud_orphans_to_db(main_loop)
            sync_ok = (res1 is not False and res2 is not False)
        else:
            res = push_recent_to_db(last_sync, main_loop=main_loop)
            sync_ok = (res is not False)
    except Exception as e:
        print(f"❌ Error during sync execution: {sanitize_log(str(e))}")
        sync_ok = False

    if sync_ok:
        settings = load_settings()  # re-read: other code may have changed it meanwhile
        settings["last_sync_date"] = sync_started_utc
        save_settings(settings)
        print(f"Sync completed. Date updated: {sync_started_utc}")
    else:
        print(f"⚠️ Sync failed or was incomplete. Preserving last_sync_date: {last_sync}")
    return sync_ok

is_initial_syncing = False

async def sync_loop():
    while True:
        ok = True
        try:
            if not is_initial_syncing:
                loop = asyncio.get_running_loop()
                ok = await loop.run_in_executor(None, lambda: run_sync(loop))
        except Exception as e:
            print(f"Error in sync loop: {e}")
            ok = False

        # With Plex Pass the webhook is the main path, so poll once a day... but
        # if the last attempt failed, retry at the normal short interval.
        sleep_time = 86400 if (HAS_PLEX_PASS and ok is not False) else SYNC_INTERVAL
        print(f"Sleeping {sleep_time} seconds...")
        await asyncio.sleep(sleep_time)

async def background_initial_task():
    global rescan_status, is_initial_syncing
    is_initial_syncing = True
    try:
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, lambda: run_sync(loop))
    finally:
        is_initial_syncing = False
    
    # Database finished populating, proceed to download artwork
    settings = load_settings()
    settings["sync_state"] = 3
    save_settings(settings)
    
    # Once DB loading is finished, download images asynchronously
    # Mark rescan as running so the frontend polling doesn't close step 3 prematurely
    rescan_status = {"running": True, "done": False}
    try:
        await bulk_download_tmdb_images()
    finally:
        rescan_status = {"running": False, "done": True}

async def docker_update_checker():
    while True:
        try:
            if os.getenv("SYNC_IS_DOCKER", "false").lower() == "true":
                async with httpx.AsyncClient(timeout=20.0) as client:
                    resp = await client.get("https://api.github.com/repos/lechtung/SyncPK/releases/latest")
                    if resp.status_code == 200:
                        data = resp.json()
                        remote_ver = data.get("tag_name", "").lstrip("vV")
                        
                        local_ver = "0.0.0"
                        ver_file = os.path.join(BASE_DIR, ".ver")
                        if not os.path.exists(ver_file):
                            ver_file = os.path.join(DATA_DIR, ".ver")
                        if os.path.exists(ver_file):
                            with open(ver_file, "r", encoding="utf-8") as f:
                                local_ver = f.read().strip().lstrip("vV")
                        
                        ignored_version = os.getenv("IGNORED_UPDATE_VERSION", "").lstrip("vV")
                        notify_updates = os.getenv("NOTIFY_UPDATES", "true").lower() == "true"
                        
                        status_file = os.path.join(DATA_DIR, "update_status.json")
                        def _ver_tuple(v: str):
                            return tuple(int(x) for x in re.findall(r'\d+', v or '0'))
                        is_newer = bool(remote_ver and _ver_tuple(remote_ver) > _ver_tuple(local_ver))
                        has_new = bool(is_newer and remote_ver != ignored_version and notify_updates)
                        try:
                            with open(status_file, "w", encoding="utf-8") as f:
                                json.dump({"update_available": remote_ver if has_new else False}, f)
                        except Exception as write_err:
                            print(f"Error saving update_status.json in Docker: {write_err}")
        except Exception as e:
            print(f"Error checking for Docker updates: {e}")
            
        await asyncio.sleep(86400) # Check once a day

def start_background_tasks():
    settings = load_settings()
    last_sync = settings.get("last_sync_date")
    
    if not last_sync:
        print("First time setup: Triggering initial sync in background...")
        settings["sync_state"] = 1
        save_settings(settings)
        asyncio.create_task(background_initial_task())
        
    if os.getenv("SYNC_IS_DOCKER", "false").lower() == "true":
        asyncio.create_task(docker_update_checker())
        
    # The sync loop always starts: 900s without Plex Pass, or 86400s (24h) with Plex Pass as safety fallback
    if HAS_PLEX_PASS:
        print("Plex Pass detected: Background sync loop active as safety polling (24h).")
    else:
        print("Plex Pass NOT detected: Starting incremental sync loop (15m).")
    asyncio.create_task(sync_loop())

@app.on_event("startup")
async def startup_event():
    init_db()
    
    # We only start the loops if the application has already been configured
    if os.path.exists(ENV_PATH):
        start_background_tasks()
    else:
        print("Setup pending: Synchronization tasks paused until installation is complete.")

class ManualAddRequest(BaseModel):
    tmdb_id: int
    media_type: str
    title: str
    watched_at: str
    sync_remote: bool
    season: Optional[int] = None
    episode: Optional[int] = None
    force_rewatch: bool = False

@app.get("/api/tmdb/search")
def search_tmdb(q: str, lang: str = None, authorization: str = Depends(verify_api_key)):
    if not q or len(q) < 3:
        return {"results": []}
    
    # Force server configured language
    sync_lang = os.getenv("SYNC_LANGUAGE", "es")
    url = f"https://api.themoviedb.org/3/search/multi?language={sync_lang}&query={requests.utils.quote(q)}&page=1&include_adult=false"
    try:
        res = tmdb_get(url, timeout=5)
        if res.status_code == 200:
            results = res.json().get("results", [])
            # Filter only movies and tv shows
            filtered = [r for r in results if r.get("media_type") in ["movie", "tv"]]
            return {"results": filtered}
    except Exception as e:
        print(f"Error searching TMDB: {sanitize_log(str(e))}")
    return {"results": []}

def fetch_external_ratings(imdb_id: Optional[str] = None, tmdb_id: Optional[Any] = None, media_type: str = "movie") -> dict:
    """
    Fetch external ratings from OMDb and/or MDBList for movies or TV shows.
    Returns only: 'imdb' ({score, votes}), 'rotten_tomatoes' ('XX%'), 'metacritic' ('XX%').
    Uses dual-service fallback: if both are configured and one is missing a rating,
    the other fills it in.
    """
    ratings = {}
    if not OMDB_API_KEY and not MDBLIST_API_KEY:
        return ratings

    # 1. Fetch from OMDb
    if OMDB_API_KEY and imdb_id:
        try:
            omdb_url = f"https://www.omdbapi.com/?apikey={OMDB_API_KEY}&i={imdb_id}"
            omdb_res = requests.get(omdb_url, timeout=4)
            if omdb_res.status_code == 200:
                omdb_data = omdb_res.json()
                if omdb_data.get("Response") == "True":
                    if omdb_data.get("imdbRating") and omdb_data["imdbRating"] != "N/A":
                        ratings["imdb"] = {
                            "score": omdb_data["imdbRating"],
                            "votes": omdb_data.get("imdbVotes") if omdb_data.get("imdbVotes") != "N/A" else None
                        }
                    for r in omdb_data.get("Ratings", []):
                        src = r.get("Source", "").lower()
                        val = r.get("Value", "")
                        if "rotten tomatoes" in src and val:
                            ratings["rotten_tomatoes"] = val if "%" in val else f"{val}%"
                        elif "metacritic" in src and val:
                            score_meta = val.replace("/100", "").strip()
                            ratings["metacritic"] = f"{score_meta}%" if not score_meta.endswith("%") else score_meta
                    if "metacritic" not in ratings and omdb_data.get("Metascore") and omdb_data["Metascore"] != "N/A":
                        ratings["metacritic"] = f"{omdb_data['Metascore']}%"
        except Exception as e:
            print(f"[OMDb] Warning fetching ratings: {sanitize_log(str(e))}", flush=True)

    # 2. Fetch from MDBList if missing any of the three ratings
    needs_imdb = "imdb" not in ratings
    needs_rt = "rotten_tomatoes" not in ratings
    needs_meta = "metacritic" not in ratings

    if MDBLIST_API_KEY and (needs_imdb or needs_rt or needs_meta):
        try:
            mdblist_url = None
            if imdb_id:
                mdblist_url = f"https://mdblist.com/api/?apikey={MDBLIST_API_KEY}&i={imdb_id}"
            elif tmdb_id:
                m_type = "movie" if media_type == "movie" else "show"
                mdblist_url = f"https://mdblist.com/api/?apikey={MDBLIST_API_KEY}&tm={m_type}/{tmdb_id}"

            if mdblist_url:
                res = requests.get(mdblist_url, timeout=4)
                if res.status_code == 200:
                    m_data = res.json()
                    if isinstance(m_data, dict) and str(m_data.get("response", "")).lower() != "false":
                        for item in m_data.get("ratings", []):
                            src = str(item.get("source", "")).lower()
                            if needs_imdb and src == "imdb":
                                val = item.get("value")
                                if val:
                                    votes = item.get("votes")
                                    votes_str = f"{votes:,}" if isinstance(votes, int) else (str(votes) if votes else None)
                                    ratings["imdb"] = {"score": str(val), "votes": votes_str}
                            elif needs_rt and src in ("tomatoes", "rotten_tomatoes"):
                                val = item.get("value") or item.get("score")
                                if val:
                                    ratings["rotten_tomatoes"] = f"{val}%"
                            elif needs_meta and src == "metacritic":
                                val = item.get("value") or item.get("score")
                                if val:
                                    ratings["metacritic"] = f"{val}%"
        except Exception as e:
            print(f"[MDBList] Warning fetching ratings: {sanitize_log(str(e))}", flush=True)

    return ratings

def fetch_episode_external_ratings(ep_imdb_id: Optional[str] = None, show_imdb_id: Optional[str] = None, show_tmdb_id: Optional[Any] = None, season: Optional[int] = None, episode: Optional[int] = None) -> dict:
    """
    Fetch external ratings from OMDb and/or MDBList for TV episodes.
    Returns only: 'imdb' ({score, votes}), 'rotten_tomatoes' ('XX%'), 'metacritic' ('XX%').
    """
    ratings = {}
    if not OMDB_API_KEY and not MDBLIST_API_KEY:
        return ratings

    # 1. Fetch from OMDb
    if OMDB_API_KEY:
        try:
            omdb_data = None
            if ep_imdb_id:
                res = requests.get(f"https://www.omdbapi.com/?apikey={OMDB_API_KEY}&i={ep_imdb_id}", timeout=4)
                if res.status_code == 200:
                    d = res.json()
                    if d.get("Response") == "True" and d.get("imdbRating") and d.get("imdbRating") != "N/A":
                        omdb_data = d

            if not omdb_data and show_imdb_id and season is not None and episode is not None:
                res = requests.get(f"https://www.omdbapi.com/?apikey={OMDB_API_KEY}&i={show_imdb_id}&Season={season}&Episode={episode}", timeout=4)
                if res.status_code == 200:
                    d = res.json()
                    if d.get("Response") == "True" and d.get("imdbRating") and d.get("imdbRating") != "N/A":
                        omdb_data = d

            if not omdb_data and show_imdb_id:
                res = requests.get(f"https://www.omdbapi.com/?apikey={OMDB_API_KEY}&i={show_imdb_id}", timeout=4)
                if res.status_code == 200:
                    d = res.json()
                    if d.get("Response") == "True":
                        omdb_data = d

            if omdb_data:
                if omdb_data.get("imdbRating") and omdb_data["imdbRating"] != "N/A":
                    ratings["imdb"] = {
                        "score": omdb_data["imdbRating"],
                        "votes": omdb_data.get("imdbVotes") if omdb_data.get("imdbVotes") != "N/A" else None
                    }
                for r in omdb_data.get("Ratings", []):
                    src = r.get("Source", "").lower()
                    val = r.get("Value", "")
                    if "rotten tomatoes" in src and val:
                        ratings["rotten_tomatoes"] = val if "%" in val else f"{val}%"
                    elif "metacritic" in src and val:
                        score_meta = val.replace("/100", "").strip()
                        ratings["metacritic"] = f"{score_meta}%" if not score_meta.endswith("%") else score_meta
                if "metacritic" not in ratings and omdb_data.get("Metascore") and omdb_data["Metascore"] != "N/A":
                    ratings["metacritic"] = f"{omdb_data['Metascore']}%"
        except Exception as e:
            print(f"[OMDb] Warning fetching episode ratings: {sanitize_log(str(e))}", flush=True)

    # 2. Fetch from MDBList if missing any rating
    needs_imdb = "imdb" not in ratings
    needs_rt = "rotten_tomatoes" not in ratings
    needs_meta = "metacritic" not in ratings

    if MDBLIST_API_KEY and (needs_imdb or needs_rt or needs_meta):
        try:
            mdblist_url = None
            if ep_imdb_id:
                mdblist_url = f"https://mdblist.com/api/?apikey={MDBLIST_API_KEY}&i={ep_imdb_id}"
            elif show_imdb_id:
                mdblist_url = f"https://mdblist.com/api/?apikey={MDBLIST_API_KEY}&i={show_imdb_id}"
            elif show_tmdb_id:
                mdblist_url = f"https://mdblist.com/api/?apikey={MDBLIST_API_KEY}&tm=show/{show_tmdb_id}"

            if mdblist_url:
                res = requests.get(mdblist_url, timeout=4)
                if res.status_code == 200:
                    m_data = res.json()
                    if isinstance(m_data, dict) and str(m_data.get("response", "")).lower() != "false":
                        for item in m_data.get("ratings", []):
                            src = str(item.get("source", "")).lower()
                            if needs_imdb and src == "imdb":
                                val = item.get("value")
                                if val:
                                    votes = item.get("votes")
                                    votes_str = f"{votes:,}" if isinstance(votes, int) else (str(votes) if votes else None)
                                    ratings["imdb"] = {"score": str(val), "votes": votes_str}
                            elif needs_rt and src in ("tomatoes", "rotten_tomatoes"):
                                val = item.get("value") or item.get("score")
                                if val:
                                    ratings["rotten_tomatoes"] = f"{val}%"
                            elif needs_meta and src == "metacritic":
                                val = item.get("value") or item.get("score")
                                if val:
                                    ratings["metacritic"] = f"{val}%"
        except Exception as e:
            print(f"[MDBList] Warning fetching episode ratings: {sanitize_log(str(e))}", flush=True)

    return ratings

@app.get("/api/media/details_live")
def get_media_details_live(media_type: str, tmdb_id: int, authorization: str = Depends(verify_api_key)):
    sync_lang = os.getenv("SYNC_LANGUAGE", "es")
    target_type = "movie" if media_type == "movie" else "tv"
    
    append_fields = "credits,external_ids,content_ratings" if target_type == "tv" else "credits,external_ids,release_dates"
    tmdb_url = f"https://api.themoviedb.org/3/{target_type}/{tmdb_id}?language={sync_lang}&append_to_response={append_fields}"
    
    try:
        res = tmdb_get(tmdb_url, timeout=8)
        if res.status_code != 200:
            return JSONResponse(status_code=res.status_code, content={"status": "error", "message": "TMDB error"})
        data = res.json()
    except Exception as e:
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})

    # Extract age rating / certification
    age_rating = None
    if target_type == "tv":
        cr_results = data.get("content_ratings", {}).get("results", [])
        for cr in cr_results:
            if cr.get("iso_3166_1") == "ES" and cr.get("rating"):
                age_rating = cr["rating"]
                break
        if not age_rating:
            for cr in cr_results:
                if cr.get("iso_3166_1") == "US" and cr.get("rating"):
                    age_rating = cr["rating"]
                    break
        if not age_rating and cr_results:
            age_rating = cr_results[0].get("rating")
    else:
        rd_results = data.get("release_dates", {}).get("results", [])
        for rd in rd_results:
            if rd.get("iso_3166_1") == "ES":
                for item in rd.get("release_dates", []):
                    if item.get("certification"):
                        age_rating = item["certification"]
                        break
                if age_rating:
                    break
        if not age_rating:
            for rd in rd_results:
                if rd.get("iso_3166_1") == "US":
                    for item in rd.get("release_dates", []):
                        if item.get("certification"):
                            age_rating = item["certification"]
                            break
                    if age_rating:
                        break

    # Extract cast (top 10)
    cast_list = []
    for c in data.get("credits", {}).get("cast", [])[:10]:
        cast_list.append({
            "name": c.get("name"),
            "character": c.get("character"),
            "profile_path": f"https://image.tmdb.org/t/p/w185{c['profile_path']}" if c.get("profile_path") else None
        })

    # Extract creators / directors
    creators = []
    if target_type == "tv":
        for cr in data.get("created_by", []):
            if cr.get("name"):
                creators.append(cr["name"])
    else:
        for crew in data.get("credits", {}).get("crew", []):
            if crew.get("job") == "Director" and crew.get("name"):
                creators.append(crew["name"])

    # Extract genres
    genres = [g.get("name") for g in data.get("genres", []) if g.get("name")]

    # Extract external ID (IMDb)
    imdb_id = data.get("external_ids", {}).get("imdb_id") or data.get("imdb_id")

    # Query external ratings (OMDb and/or MDBList)
    omdb_ratings = fetch_external_ratings(imdb_id=imdb_id, tmdb_id=tmdb_id, media_type=target_type)

    return {
        "media_type": target_type,
        "tmdb_id": tmdb_id,
        "imdb_id": imdb_id,
        "title": data.get("name" if target_type == "tv" else "title"),
        "original_title": data.get("original_name" if target_type == "tv" else "original_title"),
        "tagline": data.get("tagline"),
        "overview": data.get("overview") or data.get("tagline") or "",
        "poster_path": f"https://image.tmdb.org/t/p/w500{data['poster_path']}" if data.get("poster_path") else None,
        "backdrop_path": f"https://image.tmdb.org/t/p/w1280{data['backdrop_path']}" if data.get("backdrop_path") else None,
        "release_year": (data.get("first_air_date") or data.get("release_date") or "")[:4],
        "status": data.get("status"),
        "genres": genres,
        "age_rating": age_rating,
        "tmdb_vote_average": round(data.get("vote_average", 0), 1),
        "tmdb_vote_count": data.get("vote_count", 0),
        "ratings": omdb_ratings,
        "creators": creators,
        "cast": cast_list,
        "number_of_seasons": data.get("number_of_seasons"),
        "number_of_episodes": data.get("number_of_episodes"),
        "runtime": data.get("runtime") or (data.get("episode_run_time", [None])[0] if data.get("episode_run_time") else None)
    }

@app.get("/api/history/watch_date")
def get_watch_date(media_type: str, tmdb_id: int = None, show_tmdb_id: int = None, season: int = None, episode: int = None, authorization: str = Depends(verify_api_key)):
    """Return the real watched_at date for a specific episode or movie from local DB."""
    try:
        conn = get_db_connection()
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        if media_type == "episode" and show_tmdb_id and season is not None and episode is not None:
            cur.execute(
                "SELECT watched_at, origin FROM watch_history WHERE media_type='episode' AND show_tmdb_id=? AND season=? AND episode=? ORDER BY watched_at DESC LIMIT 1",
                (show_tmdb_id, season, episode)
            )
        elif media_type == "movie" and tmdb_id:
            cur.execute(
                "SELECT watched_at, origin FROM watch_history WHERE media_type='movie' AND tmdb_id=? ORDER BY watched_at DESC LIMIT 1",
                (tmdb_id,)
            )
        else:
            conn.close()
            return JSONResponse(status_code=400, content={"status": "error", "message": "Invalid parameters"})
        row = cur.fetchone()
        conn.close()
        if row:
            return {"watched_at": row["watched_at"], "origin": row["origin"]}
        return {"watched_at": None, "origin": None}
    except Exception as e:
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})

@app.get("/api/media/episode_details")
def get_episode_details(show_tmdb_id: int, season: int, episode: int, authorization: str = Depends(verify_api_key)):
    """Get episode-specific details from TMDB (overview, still, guest stars, crew, ratings)."""
    sync_lang = os.getenv("SYNC_LANGUAGE", "es")
    ep_url = f"https://api.themoviedb.org/3/tv/{show_tmdb_id}/season/{season}/episode/{episode}?language={sync_lang}&append_to_response=credits,external_ids"
    try:
        res = tmdb_get(ep_url, timeout=8)
        if res.status_code != 200:
            return JSONResponse(status_code=res.status_code, content={"status": "error", "message": "TMDB episode error"})
        ep = res.json()
    except Exception as e:
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})

    # Also get the show for backdrop + poster fallback + show imdb_id + content_ratings
    show_url = f"https://api.themoviedb.org/3/tv/{show_tmdb_id}?language={sync_lang}&append_to_response=external_ids,content_ratings"
    show_data = {}
    try:
        sr = tmdb_get(show_url, timeout=6)
        if sr.status_code == 200:
            show_data = sr.json()
    except Exception:
        pass

    # Extract age rating from show's content_ratings
    age_rating = None
    cr_results = show_data.get("content_ratings", {}).get("results", [])
    for cr in cr_results:
        if cr.get("iso_3166_1") == "ES" and cr.get("rating"):
            age_rating = cr["rating"]
            break
    if not age_rating:
        for cr in cr_results:
            if cr.get("iso_3166_1") == "US" and cr.get("rating"):
                age_rating = cr["rating"]
                break
    if not age_rating and cr_results:
        age_rating = cr_results[0].get("rating")

    cast_list = []
    for c in ep.get("credits", {}).get("cast", [])[:10]:
        cast_list.append({
            "name": c.get("name"),
            "character": c.get("character"),
            "profile_path": f"https://image.tmdb.org/t/p/w185{c['profile_path']}" if c.get("profile_path") else None
        })

    # Guest stars (episode-specific actors not in the main cast)
    guest_stars_list = []
    for c in ep.get("guest_stars", [])[:10]:
        guest_stars_list.append({
            "name": c.get("name"),
            "character": c.get("character"),
            "profile_path": f"https://image.tmdb.org/t/p/w185{c['profile_path']}" if c.get("profile_path") else None
        })

    # Directors from episode crew
    directors = [c.get("name") for c in ep.get("credits", {}).get("crew", []) if c.get("job") == "Director" and c.get("name")]

    still_path = ep.get("still_path")
    backdrop_path = show_data.get("backdrop_path")
    show_poster_path = show_data.get("poster_path")

    season_poster_path = None
    for s in show_data.get("seasons", []):
        if s.get("season_number") == season:
            season_poster_path = s.get("poster_path")
            break
    if not season_poster_path:
        season_poster_path = show_poster_path

    # Fetch external ratings for the episode (or fallback to show)
    ep_imdb_id = ep.get("external_ids", {}).get("imdb_id")
    show_imdb_id = show_data.get("external_ids", {}).get("imdb_id")
    omdb_ratings = fetch_episode_external_ratings(
        ep_imdb_id=ep_imdb_id,
        show_imdb_id=show_imdb_id,
        show_tmdb_id=show_tmdb_id,
        season=season,
        episode=episode
    )

    return {
        "media_type": "episode",
        "show_tmdb_id": show_tmdb_id,
        "show_name": show_data.get("name") or show_data.get("original_name"),
        "show_year": (show_data.get("first_air_date") or "")[:4],
        "show_poster_path": f"https://image.tmdb.org/t/p/w500{show_poster_path}" if show_poster_path else None,
        "season_poster_path": f"https://image.tmdb.org/t/p/w500{season_poster_path}" if season_poster_path else None,
        "backdrop_path": f"https://image.tmdb.org/t/p/w1280{backdrop_path}" if backdrop_path else None,
        "still_path": f"https://image.tmdb.org/t/p/w780{still_path}" if still_path else None,
        "title": ep.get("name"),
        "season": season,
        "episode": episode,
        "overview": ep.get("overview") or "",
        "air_date": ep.get("air_date"),
        "runtime": ep.get("runtime"),
        "tmdb_vote_average": round(ep.get("vote_average", 0), 1),
        "tmdb_vote_count": ep.get("vote_count", 0),
        "ratings": omdb_ratings,
        "directors": directors,
        "cast": cast_list,
        "guest_stars": guest_stars_list,
        "genres": [g.get("name") for g in show_data.get("genres", []) if g.get("name")],
        "age_rating": age_rating
    }

@app.get("/api/media/season_details")
def get_season_details(show_tmdb_id: int, season: int, authorization: str = Depends(verify_api_key)):
    """Get season details with episode list from TMDB."""
    sync_lang = os.getenv("SYNC_LANGUAGE", "es")
    season_url = f"https://api.themoviedb.org/3/tv/{show_tmdb_id}/season/{season}?language={sync_lang}"
    try:
        res = tmdb_get(season_url, timeout=8)
        if res.status_code != 200:
            return JSONResponse(status_code=res.status_code, content={"status": "error", "message": "TMDB season error"})
        season_data = res.json()
    except Exception as e:
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})

    # Get show for backdrop
    show_url = f"https://api.themoviedb.org/3/tv/{show_tmdb_id}?language={sync_lang}"
    show_data = {}
    try:
        sr = tmdb_get(show_url, timeout=6)
        if sr.status_code == 200:
            show_data = sr.json()
    except Exception:
        pass

    poster_path = season_data.get("poster_path") or show_data.get("poster_path")
    backdrop_path = show_data.get("backdrop_path")

    overview = season_data.get("overview") or ""
    if not overview:
        try:
            en_res = tmdb_get(f"https://api.themoviedb.org/3/tv/{show_tmdb_id}/season/{season}?language=en-US", timeout=4)
            if en_res.status_code == 200:
                overview = en_res.json().get("overview") or ""
        except Exception:
            pass
    if not overview:
        overview = show_data.get("overview") or ""

    episodes_out = []
    for ep in season_data.get("episodes", []):
        sp = ep.get("still_path")
        episodes_out.append({
            "episode_number": ep.get("episode_number"),
            "name": ep.get("name"),
            "overview": ep.get("overview"),
            "air_date": ep.get("air_date"),
            "runtime": ep.get("runtime"),
            "still_path": f"https://image.tmdb.org/t/p/w300{sp}" if sp else None,
            "vote_average": round(ep.get("vote_average", 0), 1)
        })

    season_vote_avg = round(season_data.get("vote_average", 0), 1)
    season_vote_cnt = season_data.get("vote_count", 0)
    show_vote_avg = round(show_data.get("vote_average", 0), 1)
    show_vote_cnt = show_data.get("vote_count", 0)

    return {
        "show_tmdb_id": show_tmdb_id,
        "show_name": show_data.get("name") or show_data.get("original_name"),
        "show_year": (show_data.get("first_air_date") or "")[:4],
        "season_number": season,
        "season_name": season_data.get("name"),
        "overview": overview,
        "air_date": season_data.get("air_date"),
        "vote_average": season_vote_avg if season_vote_avg > 0 else show_vote_avg,
        "vote_count": season_vote_cnt if season_vote_cnt > 0 else show_vote_cnt,
        "poster_path": f"https://image.tmdb.org/t/p/w500{poster_path}" if poster_path else None,
        "backdrop_path": f"https://image.tmdb.org/t/p/w1280{backdrop_path}" if backdrop_path else None,
        "episodes": episodes_out
    }

@app.get("/api/media/show_seasons")
def get_show_seasons(show_tmdb_id: int, authorization: str = Depends(verify_api_key)):
    """Get show seasons list from TMDB."""
    sync_lang = os.getenv("SYNC_LANGUAGE", "es")
    show_url = f"https://api.themoviedb.org/3/tv/{show_tmdb_id}?language={sync_lang}"
    try:
        res = tmdb_get(show_url, timeout=8)
        if res.status_code != 200:
            return JSONResponse(status_code=res.status_code, content={"status": "error", "message": "TMDB show error"})
        show_data = res.json()
    except Exception as e:
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})

    backdrop_path = show_data.get("backdrop_path")
    poster_path = show_data.get("poster_path")
    seasons_out = []
    for s in show_data.get("seasons", []):
        sp = s.get("poster_path")
        seasons_out.append({
            "season_number": s.get("season_number"),
            "name": s.get("name"),
            "overview": s.get("overview"),
            "air_date": s.get("air_date"),
            "episode_count": s.get("episode_count"),
            "poster_path": f"https://image.tmdb.org/t/p/w342{sp}" if sp else None,
            "vote_average": round(s.get("vote_average", 0), 1)
        })

    return {
        "show_tmdb_id": show_tmdb_id,
        "show_name": show_data.get("name") or show_data.get("original_name"),
        "show_year": (show_data.get("first_air_date") or "")[:4],
        "poster_path": f"https://image.tmdb.org/t/p/w500{poster_path}" if poster_path else None,
        "backdrop_path": f"https://image.tmdb.org/t/p/w1280{backdrop_path}" if backdrop_path else None,
        "seasons": seasons_out
    }

@app.post("/api/manual_add")
def manual_add(req: ManualAddRequest, authorization: str = Depends(verify_api_key)):
    if os.getenv("DEBUG") == "true":
        print(f"[DEBUG] manual_add: Triggered for {req.media_type} '{req.title}', sync_remote={req.sync_remote}")
    try:
        # --- PHASE 0: Check for duplicate in local DB ---
        conn_check = get_db_connection()
        conn_check.row_factory = sqlite3.Row
        cur_check = conn_check.cursor()
        if req.media_type == "movie":
            cur_check.execute(
                "SELECT id, watched_at FROM watch_history WHERE media_type='movie' AND tmdb_id=?",
                (req.tmdb_id,)
            )
        else:
            cur_check.execute(
                "SELECT id, watched_at FROM watch_history WHERE media_type='episode' AND show_tmdb_id=? AND season=? AND episode=?",
                (req.tmdb_id, req.season, req.episode)
            )
        existing = cur_check.fetchone()
        conn_check.close()

        if existing and not req.force_rewatch:
            print(f"[manual_add] Duplicate detected for '{req.title}' - asking for re-watch confirmation.")
            return {"status": "confirm_rewatch", "last_watched": existing["watched_at"]}

        # --- PHASE 1: Plex Lookup (ALWAYS - to get plex_guid for future operations) ---
        plex_guid = None
        target_rating_key = None
        try:
            # 1. Search in Plex Cloud (discover.provider.plex.tv)
            search_type = "movies" if req.media_type == "movie" else "tv"
            search_lang = os.getenv("SYNC_LANGUAGE", "es")
            cloud_headers = {
                "Accept": "application/json",
                "x-plex-token": PLEX_TOKEN,
                "x-plex-client-identifier": PLEX_CLIENT_ID
            }
            if search_lang:
                cloud_headers["x-plex-language"] = search_lang

            # First, get the original_title and EXACT YEAR from TMDB
            search_titles = [req.title]
            target_year = None
            found_duration = 0
            found_thumb = None
            found_show_guid = None
            
            if req.tmdb_id and TMDB_API_KEY:
                tmdb_type = "movie" if req.media_type == "movie" else "tv"
                tmdb_url = f"https://api.themoviedb.org/3/{tmdb_type}/{req.tmdb_id}"
                try:
                    tmdb_res = tmdb_get(tmdb_url, timeout=5)
                    if tmdb_res.status_code == 200:
                        data = tmdb_res.json()
                        orig_title = data.get("original_title" if req.media_type == "movie" else "original_name")
                        if orig_title and orig_title.lower() != req.title.lower():
                            search_titles.append(orig_title)
                        
                        # Extract release year
                        date_str = data.get("release_date" if req.media_type == "movie" else "first_air_date", "")
                        if date_str and len(date_str) >= 4:
                            target_year = int(date_str[:4])
                            
                        # Extract duration fallback (TMDB provides it in minutes)
                        if req.media_type == "movie":
                            found_duration = data.get("runtime") or 0
                        else:
                            ep_runs = data.get("episode_run_time", [])
                            if ep_runs:
                                found_duration = ep_runs[0]
                except Exception as e:
                    print(f"[manual_add] Failed getting extra data from TMDB: {sanitize_log(str(e))}")

            # Search iterating over titles (first local, then original)
            for title_to_search in search_titles:
                print(f"[manual_add] Searching '{title_to_search}' in Plex Cloud (Discover)...")
                cloud_search_url = (
                    f"https://discover.provider.plex.tv/library/search"
                    f"?query={urllib.parse.quote(title_to_search)}&limit=15"
                    f"&searchTypes={search_type}&includeMetadata=1&searchProviders=discover"
                )
                
                c_res = requests.get(cloud_search_url, headers=cloud_headers, timeout=15)
                if c_res.status_code == 200:
                    cloud_meta = []
                    search_results = c_res.json().get("MediaContainer", {}).get("SearchResults", [])
                    for sr in search_results:
                        for item in sr.get("SearchResult", []):
                            if "Metadata" in item:
                                cloud_meta.append(item["Metadata"])
                                
                    if cloud_meta:
                        # Iterate results to find a YEAR match (+/- 1 year margin)
                        for item in cloud_meta:
                            item_year = item.get("year")
                            
                            # If we have TMDB year, verify it matches
                            if target_year and item_year:
                                if abs(int(item_year) - target_year) > 1:
                                    continue # Not our year, skip to next
                                    
                            # Perfect match found!
                            if req.media_type == "movie":
                                target_rating_key = item.get("ratingKey")
                                plex_guid = item.get("guid")
                                if item.get("duration"): found_duration = int(item.get("duration")) // 60000
                                print(f"[manual_add] Exact match! Found in Plex Cloud: {item.get('title')} ({item_year}) (key={target_rating_key})")
                                break
                            else:
                                show_key = item.get("ratingKey")
                                show_guid = item.get("guid")
                                found_show_guid = show_guid
                                print(f"[manual_add] Found show in Plex Cloud: {item.get('title')} ({item_year}) (key={show_key})")
                                
                                # Resolve exact episode
                                eps = get_cloud_episodes_for_scope(show_guid, req.season, req.episode, "exact_episode")
                                if eps:
                                    target_rating_key = eps[0].get("ratingKey")
                                    plex_guid = eps[0].get("guid")
                                    if eps[0].get("duration"): found_duration = int(eps[0].get("duration")) // 60000
                                    if eps[0].get("thumb"): found_thumb = eps[0].get("thumb")
                                    print(f"[manual_add] Exact episode match: S{req.season}E{req.episode} (key={target_rating_key})")
                                else:
                                    print(f"[manual_add] Could not resolve season {req.season} ep {req.episode} in Cloud!")
                                    target_rating_key = None # fail the scrobble gracefully
                                break
                                
                        if target_rating_key:
                            break # If found, stop searching for other titles
                else:
                    print(f"[manual_add] Plex Cloud search failed for '{title_to_search}': HTTP {c_res.status_code}")

            if not target_rating_key:
                print(f"[manual_add] '{req.title}' NOT FOUND in Plex Cloud after exhausting attempts or year mismatch.")

        except Exception as e:
            print(f"[manual_add] Error in Plex lookup for '{req.title}': {e}")

        # --- PHASE 1b: Plex Scrobble + Date Surgery (only if sync_remote is requested) ---
        if req.sync_remote and target_rating_key:
            try:
                # --- UNIFIED ACTIVITY RESOLUTION ---
                activity_id = None
                ep_meta_id = plex_guid.split("/")[-1]
                
                # FIRST: Check if it already has an activity! (Unless forcing re-watch)
                existing_nodes = None
                if not req.force_rewatch:
                    existing_nodes = get_plex_activity_nodes(ep_meta_id)
                    
                if existing_nodes:
                    activity_id = existing_nodes[0].get("id")
                    print(f"[manual_add] Found existing activity for '{req.title}', skipping scrobble.")
                else:
                    # 2. Direct Cloud Scrobble
                    scrobble_url = f"https://metadata.provider.plex.tv/actions/scrobble?key={target_rating_key}&identifier=tv.plex.provider.metadata"
                    s_res = requests.get(scrobble_url, headers=cloud_headers, timeout=10)
                    print(f"[manual_add] Cloud Scrobble executed for '{req.title}': HTTP {s_res.status_code}")
                    
                    time.sleep(3) # Wait for scrobble to settle in Plex
                    
                    print(f"[manual_add] Waiting for Plex Cloud to process scrobble...")
                    start_time = time.time()
                    while (time.time() - start_time) < 600:
                        nodes = get_plex_activity_nodes(ep_meta_id)
                        if nodes:
                            activity_id = nodes[0].get("id")
                            break
                        time.sleep(5)
                # -------------------------------------------------------------

                if activity_id:
                    d_obj = datetime.datetime.fromisoformat(req.watched_at.replace('Z', '+00:00'))
                    watched_at_graphql = d_obj.strftime("%Y-%m-%dT%H:%M:%S.000Z")
                    mutate_plex_activity(activity_id, "update_date", watched_at_graphql=watched_at_graphql, title=req.title)
                else:
                    print(f"[manual_add] Activity ID not found for surgery in '{req.title}' after waiting")

            except Exception as e:
                print(f"[manual_add] Error in Plex scrobble/surgery for '{req.title}': {e}")
                
            # LOCAL SCROBBLE (As requested by user to ensure local watch state)
            try:
                ep_title = f"Episode {req.episode}" if req.media_type == "episode" else req.title
                s_season = int(req.season) if req.season is not None else None
                s_episode = int(req.episode) if req.episode is not None else None
                movie_tmdb = req.tmdb_id if req.media_type == "movie" else None
                show_tmdb = req.tmdb_id if req.media_type == "episode" else None
                
                plex_movies, plex_shows = get_plex_items_map()
                
                if req.media_type == "movie":
                    matched = match_movie({"movie": {"title": ep_title}}, plex_movies, movie_tmdb, year=target_year)
                    if matched:
                        r_key = matched.get("ratingKey")
                        requests.get(f"{PLEX_URL}/:/scrobble?identifier=com.plexapp.plugins.library&key={r_key}", headers=plex_headers, timeout=10)
                        print(f"✅ [Local Scrobble] Marked movie in Plex: {ep_title}")
                elif req.media_type == "episode":
                    s_key = match_show({"show": {"title": req.title}}, plex_shows, show_tmdb, year=target_year)
                    if s_key:
                        r_eps = requests.get(f"{PLEX_URL}/library/metadata/{s_key}/allLeaves", headers=plex_headers, timeout=10)
                        if r_eps.status_code == 200:
                            for pep in r_eps.json().get("MediaContainer", {}).get("Metadata", []):
                                if pep.get("parentIndex") == s_season and pep.get("index") == s_episode:
                                    requests.get(f"{PLEX_URL}/:/scrobble?identifier=com.plexapp.plugins.library&key={pep['ratingKey']}", headers=plex_headers, timeout=10)
                                    print(f"✅ [Local Scrobble] Marked episode in Plex: {req.title} T{s_season}E{s_episode}")
                                    break
            except Exception as e:
                print(f"[manual_add] Error triggering local scrobble: {e}")

        # --- PHASE 2: Download TMDB images ---
        poster_path = None
        fanart_path = None
        updated_info = None
        now_created = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        try:
            target_tmdb = None if req.media_type == "episode" else req.tmdb_id
            show_tmdb = req.tmdb_id if req.media_type == "episode" else None
            
            # Use unified logic!
            updated_info = download_artwork_sync(
                req.media_type, target_tmdb, show_tmdb, req.season, req.episode, req.title, req.title
            )
            poster_path = updated_info.get("poster_path")
            fanart_path = updated_info.get("fanart_path")
                    
        except Exception as e:
            print(f"[manual_add] Error downloading images for '{req.title}': {e}")

        conn = get_db_connection()
        cursor = conn.cursor()
        d_obj = datetime.datetime.fromisoformat(req.watched_at.replace('Z', '+00:00'))
        final_watched_at = d_obj.strftime("%Y-%m-%dT%H:%M:%SZ")
        
        final_origin = "manual" if req.sync_remote else "kodi"

        if req.media_type == "movie":
            m_title = (updated_info.get("title") if updated_info else None) or req.title
            cursor.execute("""
                INSERT INTO watch_history (origin, title, media_type, tmdb_id, watched_at, created_at, poster_path, fanart_path, plex_guid, duration, year)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (final_origin, m_title, req.media_type, req.tmdb_id, final_watched_at, now_created, poster_path, fanart_path, plex_guid, found_duration, target_year))
        else:
            ep_title = (updated_info.get("title") if updated_info else None) or f"Episode {req.episode}"
            s_title = (updated_info.get("show_title") if updated_info else None) or req.title
            cursor.execute("""
                INSERT INTO watch_history (origin, title, show_title, media_type, show_tmdb_id, season, episode, watched_at, created_at, poster_path, fanart_path, plex_guid, plex_show_guid, duration, show_year)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (final_origin, ep_title, s_title, req.media_type, req.tmdb_id, req.season, req.episode, final_watched_at, now_created, poster_path, fanart_path, plex_guid, found_show_guid, found_duration, target_year))

        conn.commit()
        conn.close()
        print(f"[manual_add] '{req.title}' saved to local DB successfully.")
        return {"status": "success"}

    except Exception as e:
        print(f"[manual_add] Unexpected error: {e}")
        return {"status": "error", "message": str(e)}


@app.get("/api/ui_config")
def get_ui_config():
    app_version = "dev"
    for vf in (os.path.join(BASE_DIR, ".ver"), os.path.join(DATA_DIR, ".ver")):
        if os.path.exists(vf):
            try:
                with open(vf, "r", encoding="utf-8") as f:
                    v = f.read().strip().lstrip("vV")
                if v:
                    app_version = v
                    break
            except Exception:
                pass
    return {
        "app_version": app_version,
        "fanart_mask_opacity": os.getenv("FANART_MASK_OPACITY", "0.3"),
        "dashboard_language": os.getenv("DASHBOARD_LANGUAGE", "auto"),
        "ui_poster_w": os.getenv("UI_POSTER_W", "108"),
        "ui_poster_h": os.getenv("UI_POSTER_H", "225"),
        "ui_fanart_w": os.getenv("UI_FANART_W", "288"),
        "ui_fanart_h": os.getenv("UI_FANART_H", "168"),
        "ui_grid_gap": os.getenv("UI_GRID_GAP", "15"),
        "ui_card_radius": os.getenv("UI_CARD_RADIUS", "8"),
        "ui_bg_color": os.getenv("UI_BG_COLOR", "#0d1117"),
        "ui_glass_bg": os.getenv("UI_GLASS_BG", "rgba(22,27,34,0.7)"),
        "ui_glass_border": os.getenv("UI_GLASS_BORDER", "rgba(255,255,255,0.1)"),
        "ui_edit_bg": os.getenv("UI_EDIT_BG", "rgba(22,27,34,0.85)"),
        "ui_combo_bg": os.getenv("UI_COMBO_BG", "rgba(13,17,23,0.95)"),
        "ui_panel_bg": os.getenv("UI_PANEL_BG", "rgba(255,255,255,0.03)"),
        "ui_accent_primary": os.getenv("UI_ACCENT_PRIMARY", "#58a6ff"),
        "ui_accent_hover": os.getenv("UI_ACCENT_HOVER", "#3182ce"),
        "ui_accent_dark": os.getenv("UI_ACCENT_DARK", "#2568a8"),
        "ui_danger": os.getenv("UI_DANGER", "#f85149"),
        "ui_glass_blur": os.getenv("UI_GLASS_BLUR", "10"),
        "ui_font": os.getenv("UI_FONT", "inter"),
        "ui_text_primary": os.getenv("UI_TEXT_PRIMARY", "#c9d1d9"),
        "ui_text_secondary": os.getenv("UI_TEXT_SECONDARY", "#8b949e"),
        "ui_show_duration": os.getenv("UI_SHOW_DURATION", "true") == "true",
        "ui_show_watch_time": os.getenv("UI_SHOW_WATCH_TIME", "true") == "true",
        "ui_show_title": os.getenv("UI_SHOW_TITLE", "true") == "true",
        "ui_show_daily_duration": os.getenv("UI_SHOW_DAILY_DURATION", "true") == "true",
    }

# --- CONFIGURATION ---
@app.get("/api/config", dependencies=[Depends(verify_api_key)])
def get_config():
    def _mask(value: str) -> str:
        """Return a partially-masked version of a secret string."""
        if not value or len(value) < 8:
            return "" if not value else "***"
        return value[:6] + "..." + value[-4:]

    return {
        "plex_url": PLEX_URL,
        "plex_token": _mask(PLEX_TOKEN),
        "tmdb_api_key": _mask(TMDB_API_KEY),
        "omdb_api_key": _mask(OMDB_API_KEY),
        "mdblist_api_key": _mask(MDBLIST_API_KEY),
        "sync_language": os.getenv("SYNC_LANGUAGE", "es"),
        "dashboard_language": os.getenv("DASHBOARD_LANGUAGE", "auto"),
        "plex_client_id": PLEX_CLIENT_ID,
        "debug_mode": os.getenv("DEBUG", "false") == "true",
        "auto_update": os.getenv("AUTO_UPDATE", "true") == "true",
        "notify_updates": os.getenv("NOTIFY_UPDATES", "true").lower() == "true",
        "api_token_raw": os.getenv("API_TOKEN_RAW", ""),
        "has_plex_pass": os.getenv("HAS_PLEX_PASS", "false") == "true",
        "poster_pref": os.getenv("POSTER_PREF", "show"),
        "fanart_pref": os.getenv("FANART_PREF", "episode"),
        "poster_quality": os.getenv("POSTER_QUALITY", "w185"),
        "fanart_quality": os.getenv("FANART_QUALITY", "w300"),
        "ui_poster_w": os.getenv("UI_POSTER_W", "108"),
        "ui_poster_h": os.getenv("UI_POSTER_H", "225"),
        "ui_fanart_w": os.getenv("UI_FANART_W", "288"),
        "ui_fanart_h": os.getenv("UI_FANART_H", "168"),
        "ui_grid_gap": os.getenv("UI_GRID_GAP", "15"),
        "ui_card_radius": os.getenv("UI_CARD_RADIUS", "8"),
        "ui_bg_color": os.getenv("UI_BG_COLOR", "#0d1117"),
        "ui_glass_bg": os.getenv("UI_GLASS_BG", "rgba(22,27,34,0.7)"),
        "ui_glass_border": os.getenv("UI_GLASS_BORDER", "rgba(255,255,255,0.1)"),
        "ui_edit_bg": os.getenv("UI_EDIT_BG", "rgba(22,27,34,0.85)"),
        "ui_combo_bg": os.getenv("UI_COMBO_BG", "rgba(13,17,23,0.95)"),
        "ui_panel_bg": os.getenv("UI_PANEL_BG", "rgba(255,255,255,0.03)"),
        "ui_accent_primary": os.getenv("UI_ACCENT_PRIMARY", "#58a6ff"),
        "ui_accent_hover": os.getenv("UI_ACCENT_HOVER", "#3182ce"),
        "ui_accent_dark": os.getenv("UI_ACCENT_DARK", "#2568a8"),
        "ui_danger": os.getenv("UI_DANGER", "#f85149"),
        "ui_glass_blur": os.getenv("UI_GLASS_BLUR", "10"),
        "ui_font": os.getenv("UI_FONT", "inter"),
        "ui_text_primary": os.getenv("UI_TEXT_PRIMARY", "#c9d1d9"),
        "ui_text_secondary": os.getenv("UI_TEXT_SECONDARY", "#8b949e"),
        "ui_show_duration": os.getenv("UI_SHOW_DURATION", "true") == "true",
        "ui_show_watch_time": os.getenv("UI_SHOW_WATCH_TIME", "true") == "true",
        "ui_show_title": os.getenv("UI_SHOW_TITLE", "true") == "true",
        "ui_show_daily_duration": os.getenv("UI_SHOW_DAILY_DURATION", "true") == "true",
        "fanart_mask_opacity": os.getenv("FANART_MASK_OPACITY", "0.3")
    }

class ConfigPayload(BaseModel):
    plex_url: str
    plex_token: str
    tmdb_api_key: str
    omdb_api_key: Optional[str] = ""
    mdblist_api_key: Optional[str] = ""
    sync_language: str
    dashboard_language: str
    plex_client_id: str
    debug_mode: Optional[bool] = False
    auto_update: Optional[bool] = True
    notify_updates: Optional[bool] = True
    master_password: Optional[str] = None
    force_rescan: Optional[bool] = False
    clear_cache: Optional[bool] = False
    poster_pref: Optional[str] = "show"
    fanart_pref: Optional[str] = "episode"
    poster_quality: Optional[str] = "w185"
    fanart_quality: Optional[str] = "w300"
    ui_poster_w: Optional[str] = "108"
    ui_poster_h: Optional[str] = "225"
    ui_fanart_w: Optional[str] = "288"
    ui_fanart_h: Optional[str] = "168"
    ui_grid_gap: Optional[str] = "15"
    ui_card_radius: Optional[str] = "8"
    ui_bg_color: Optional[str] = "#0d1117"
    ui_glass_bg: Optional[str] = "rgba(22,27,34,0.7)"
    ui_glass_border: Optional[str] = "rgba(255,255,255,0.1)"
    ui_edit_bg: Optional[str] = "rgba(22,27,34,0.85)"
    ui_combo_bg: Optional[str] = "rgba(13,17,23,0.95)"
    ui_panel_bg: Optional[str] = "rgba(255,255,255,0.03)"
    ui_accent_primary: Optional[str] = "#58a6ff"
    ui_accent_hover: Optional[str] = "#3182ce"
    ui_accent_dark: Optional[str] = "#2568a8"
    ui_danger: Optional[str] = "#f85149"
    ui_glass_blur: Optional[str] = "10"
    ui_font: Optional[str] = "inter"
    ui_text_primary: Optional[str] = "#c9d1d9"
    ui_text_secondary: Optional[str] = "#8b949e"
    ui_show_duration: Optional[bool] = True
    ui_show_watch_time: Optional[bool] = True
    ui_show_title: Optional[bool] = True
    ui_show_daily_duration: Optional[bool] = True
    fanart_mask_opacity: Optional[str] = "0.3"

@app.post("/api/config", dependencies=[Depends(verify_api_key)])
async def save_config(payload: ConfigPayload):
    try:
        env_path = ENV_PATH
        env_vars = {}
        
        # Read current environment
        if os.path.exists(env_path):
            with open(env_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        k, v = line.split("=", 1)
                        env_vars[k.strip()] = v.strip().strip('"').strip("'")
        
        # Update values - skip masked sentinel values so real secrets are not overwritten
        def _is_masked(v: str) -> bool:
            return bool(v) and "..." in v and v.endswith(v[-4:]) and len(v) < 20
        old_plex_token = env_vars.get("PLEX_TOKEN")
        if not re.match(r"^https?://", (payload.plex_url or "").strip()):
            return {"status": "error", "message": "Plex URL must start with http:// or https://"}
        env_vars["PLEX_URL"] = payload.plex_url
        if not _is_masked(payload.plex_token):   env_vars["PLEX_TOKEN"]     = payload.plex_token
        if not _is_masked(payload.tmdb_api_key): env_vars["TMDB_API_KEY"]   = payload.tmdb_api_key
        if not _is_masked(payload.omdb_api_key):    env_vars["OMDB_API_KEY"]    = payload.omdb_api_key or ""
        if not _is_masked(payload.mdblist_api_key): env_vars["MDBLIST_API_KEY"] = payload.mdblist_api_key or ""
        env_vars["SYNC_LANGUAGE"] = payload.sync_language
        env_vars["DASHBOARD_LANGUAGE"] = payload.dashboard_language
        env_vars["PLEX_CLIENT_ID"] = payload.plex_client_id
        env_vars["DEBUG"] = "true" if payload.debug_mode else "false"
        env_vars["AUTO_UPDATE"] = "true" if payload.auto_update else "false"
        env_vars["NOTIFY_UPDATES"] = "true" if payload.notify_updates else "false"
        
        has_plex_pass = env_vars.get("HAS_PLEX_PASS", "false").lower() == "true"
        
        # Only check Plex Pass if the user actually provided a new real (unmasked) token
        if payload.plex_token and payload.plex_client_id and not _is_masked(payload.plex_token) and payload.plex_token != old_plex_token:
            try:
                req = urllib.request.Request("https://plex.tv/api/v2/user")
                req.add_header("Accept", "application/json")
                req.add_header("User-Agent", "curl/7.68.0") # Pretend to be curl to avoid Plex API throttling
                req.add_header("X-Plex-Client-Identifier", payload.plex_client_id)
                req.add_header("X-Plex-Token", payload.plex_token)
                with urllib.request.urlopen(req, timeout=5) as response:
                    user_data = json.loads(response.read().decode())
                    subscription = user_data.get("subscription") or {}
                    has_pass = subscription.get("active") is True
                    env_vars["HAS_PLEX_PASS"] = "true" if has_pass else "false"
                    has_plex_pass = has_pass
                    global HAS_PLEX_PASS
                    HAS_PLEX_PASS = has_pass
            except Exception as e:
                print(f"Error checking plex pass: {e}")
        
        if payload.master_password:
            # Generate a fresh dedicated salt and hash with scrypt (slow KDF, not SHA-256)
            new_web_salt = ''.join(secrets.choice(string.ascii_letters + string.digits) for _ in range(16))
            new_hash = hashlib.scrypt(
                payload.master_password.encode(),
                salt=new_web_salt.encode(),
                n=16384, r=8, p=1
            ).hex()
            env_vars["WEB_SALT"] = new_web_salt
            env_vars["WEB_HASH"] = new_hash

        # Update .env while preserving comments
        env_lines = []
        if os.path.exists(env_path):
            with open(env_path, "r", encoding="utf-8") as f:
                env_lines = f.readlines()

        # Create a dict of variables we need to update in the file
        updates = {
            "PLEX_URL": payload.plex_url,
            "HAS_PLEX_PASS": "true" if has_plex_pass else "false",
            "PLEX_ACCOUNT_ID": env_vars.get("PLEX_ACCOUNT_ID", ""),
            "PLEX_TOKEN": env_vars.get("PLEX_TOKEN", payload.plex_token),
            "TMDB_API_KEY": env_vars.get("TMDB_API_KEY", payload.tmdb_api_key),
            "OMDB_API_KEY": env_vars.get("OMDB_API_KEY", payload.omdb_api_key or ""),
            "MDBLIST_API_KEY": env_vars.get("MDBLIST_API_KEY", payload.mdblist_api_key or ""),
            "SYNC_LANGUAGE": payload.sync_language,
            "DASHBOARD_LANGUAGE": payload.dashboard_language,
            "PLEX_CLIENT_ID": payload.plex_client_id,
            "DEBUG": "true" if payload.debug_mode else "false",
            "AUTO_UPDATE": "true" if payload.auto_update else "false",
            "NOTIFY_UPDATES": "true" if payload.notify_updates else "false",
            "POSTER_PREF": payload.poster_pref,
            "FANART_PREF": payload.fanart_pref,
            "POSTER_QUALITY": payload.poster_quality,
            "FANART_QUALITY": payload.fanart_quality,
            "UI_POSTER_W": payload.ui_poster_w,
            "UI_POSTER_H": payload.ui_poster_h,
            "UI_FANART_W": payload.ui_fanart_w,
            "UI_FANART_H": payload.ui_fanart_h,
            "UI_GRID_GAP": payload.ui_grid_gap,
            "UI_CARD_RADIUS": payload.ui_card_radius,
            "UI_BG_COLOR": payload.ui_bg_color,
            "UI_GLASS_BG": payload.ui_glass_bg,
            "UI_GLASS_BORDER": payload.ui_glass_border,
            "UI_EDIT_BG": payload.ui_edit_bg,
            "UI_COMBO_BG": payload.ui_combo_bg,
            "UI_PANEL_BG": payload.ui_panel_bg,
            "UI_ACCENT_PRIMARY": payload.ui_accent_primary,
            "UI_ACCENT_HOVER": payload.ui_accent_hover,
            "UI_ACCENT_DARK": payload.ui_accent_dark,
            "UI_DANGER": payload.ui_danger,
            "UI_GLASS_BLUR": payload.ui_glass_blur,
            "UI_FONT": payload.ui_font,
            "UI_TEXT_PRIMARY": payload.ui_text_primary,
            "UI_TEXT_SECONDARY": payload.ui_text_secondary,
            "UI_SHOW_DURATION": "true" if payload.ui_show_duration else "false",
            "UI_SHOW_WATCH_TIME": "true" if payload.ui_show_watch_time else "false",
            "UI_SHOW_TITLE": "true" if payload.ui_show_title else "false",
            "UI_SHOW_DAILY_DURATION": "true" if payload.ui_show_daily_duration else "false",
            "FANART_MASK_OPACITY": payload.fanart_mask_opacity
        }
        if payload.master_password:
            updates["WEB_SALT"] = env_vars.get("WEB_SALT", "")
            updates["WEB_HASH"] = env_vars.get("WEB_HASH", "")
            
        new_env_lines = []
        updated_keys = set()
        
        for line in env_lines:
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                new_env_lines.append(line)
                continue
                
            k = stripped.split("=", 1)[0].strip()
            if k in updates:
                safe_val = str(updates[k]).replace('\n', '').replace('\r', '').strip()
                unquoted_keys = {
                    "PLEX_URL", "PLEX_TOKEN", "PLEX_CLIENT_ID", "HAS_PLEX_PASS",
                    "TMDB_API_KEY", "OMDB_API_KEY", "MDBLIST_API_KEY",
                    "SALT", "WEB_SALT", "WEB_HASH", "API_HASH", "API_TOKEN_RAW",
                    "AUTO_UPDATE", "NOTIFY_UPDATES", "DEBUG", "FANART_MASK_OPACITY",
                    "DELETED_HISTORY_RETENTION_DAYS"
                }
                if not safe_val:
                    new_env_lines.append(f'{k}=\n')
                elif k in unquoted_keys:
                    new_env_lines.append(f'{k}={safe_val}\n')
                else:
                    new_env_lines.append(f'{k}="{safe_val}"\n')
                updated_keys.add(k)
                # update memory
                os.environ[k] = safe_val
            else:
                new_env_lines.append(line)
                
        # Append any new keys that weren't in the file
        for k, v in updates.items():
            if k not in updated_keys:
                safe_val = str(v).replace('\n', '').replace('\r', '').strip()
                unquoted_keys = {
                    "PLEX_URL", "PLEX_TOKEN", "PLEX_CLIENT_ID", "HAS_PLEX_PASS",
                    "TMDB_API_KEY", "OMDB_API_KEY", "MDBLIST_API_KEY",
                    "SALT", "WEB_SALT", "WEB_HASH", "API_HASH", "API_TOKEN_RAW",
                    "AUTO_UPDATE", "NOTIFY_UPDATES", "DEBUG", "FANART_MASK_OPACITY",
                    "DELETED_HISTORY_RETENTION_DAYS"
                }
                if not safe_val:
                    new_env_lines.append(f'{k}=\n')
                elif k in unquoted_keys:
                    new_env_lines.append(f'{k}={safe_val}\n')
                else:
                    new_env_lines.append(f'{k}="{safe_val}"\n')
                os.environ[k] = safe_val
                
        # Unhide file on Windows before writing
        if os.name == 'nt' and os.path.exists(env_path):
            # FILE_ATTRIBUTE_NORMAL = 128
            ctypes.windll.kernel32.SetFileAttributesW(env_path, 128)
            
        # Save to file
        with open(env_path, "w", encoding="utf-8") as f:
            f.writelines(new_env_lines)
                
        # Hide file again on Windows
        if os.name == 'nt':
            try:
                # FILE_ATTRIBUTE_HIDDEN = 2
                ctypes.windll.kernel32.SetFileAttributesW(env_path, 2)
            except Exception:
                pass
                
        # Reload all globals from the freshly written .env
        reload_settings()

        if payload.force_rescan:
            if payload.clear_cache:
                print("[rescan] Vaciar caché solicitado. Limpiando directorios de imágenes...", flush=True)
                for folder in ["posters", "fanarts"]:
                    folder_path = os.path.join(CACHE_PATH, folder)
                    if os.path.exists(folder_path):
                        shutil.rmtree(folder_path, ignore_errors=True)
            
            global rescan_status
            rescan_status = {"running": True, "done": False}
            _sync_lang = payload.sync_language
            _tmdb_key = TMDB_API_KEY
            _is_debug = os.getenv("DEBUG") == "true"
            _poster_pref = payload.poster_pref or "show"
            _fanart_pref = payload.fanart_pref or "episode"

            async def _rescan_task():
                global rescan_status
                try:
                    await execute_full_rescan(_sync_lang, _tmdb_key, _poster_pref, _fanart_pref, _is_debug)
                finally:
                    rescan_status = {"running": False, "done": True}

            asyncio.create_task(_rescan_task())
            return {"status": "success", "has_plex_pass": has_plex_pass, "rescan_started": True}

        return {"status": "success", "has_plex_pass": has_plex_pass}
    except Exception as e:
        print(f"Save config failed: {e}")
        return {"status": "error", "message": "Server error while saving configuration."}

@app.post("/api/config/restore", dependencies=[Depends(verify_api_key)])
def restore_config():
    """Reset appearance/behaviour settings to the template defaults but KEEP
    credentials, tokens and hashes (otherwise the server locks the user out)."""
    example_path = os.path.join(DATA_DIR, ".env.example")
    if not os.path.exists(example_path):
        example_path = os.path.join(BASE_DIR, ".env.example")
    if not os.path.exists(example_path):
        return {"status": "error", "message": "Default configuration template (.env.example) not found."}

    PRESERVE = {
        "PLEX_URL", "PLEX_TOKEN", "PLEX_CLIENT_ID", "HAS_PLEX_PASS", "PLEX_ACCOUNT_ID",
        "TMDB_API_KEY", "OMDB_API_KEY", "MDBLIST_API_KEY",
        "SALT", "WEB_SALT", "WEB_HASH", "API_HASH", "API_TOKEN_RAW",
        "IGNORED_UPDATE_VERSION", "DELETED_HISTORY_RETENTION_DAYS", "TRUST_PROXY",
    }
    current = {}
    if os.path.exists(ENV_PATH):
        with open(ENV_PATH, "r", encoding="utf-8") as f:
            for line in f:
                s = line.strip()
                if s and not s.startswith("#") and "=" in s:
                    k, v = s.split("=", 1)
                    current[k.strip()] = v

    with open(example_path, "r", encoding="utf-8") as f:
        example_lines = f.readlines()

    new_lines = []
    for line in example_lines:
        s = line.strip()
        if s and not s.startswith("#") and "=" in s:
            k = s.split("=", 1)[0].strip()
            if k in PRESERVE and k in current:
                new_lines.append(f"{k}={current[k]}\n")
                continue
        new_lines.append(line if line.endswith("\n") else line + "\n")

    if os.name == 'nt' and os.path.exists(ENV_PATH):
        ctypes.windll.kernel32.SetFileAttributesW(ENV_PATH, 128)

    tmp_path = ENV_PATH + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.writelines(new_lines)
    os.replace(tmp_path, ENV_PATH)

    if os.name == 'nt':
        ctypes.windll.kernel32.SetFileAttributesW(ENV_PATH, 2)
    else:
        try:
            os.chmod(ENV_PATH, 0o600)
        except Exception:
            pass

    reload_settings()
    return {"status": "success"}

@app.get("/api/rescan/status", dependencies=[Depends(verify_api_key)])
def get_rescan_status():
    return rescan_status

class UpdateIgnoreRequest(BaseModel):
    ignore_version: str = ""
    never_notify: bool = False

class SetupData(BaseModel):
    plex_url: str
    plex_token: str
    plex_client_id: str
    has_plex_pass: bool
    password: str
    tmdb_api_key: str
    omdb_api_key: Optional[str] = ""
    mdblist_api_key: Optional[str] = ""
    dashboard_language: str = "auto"
    sync_language: str = "en"
    poster_pref: str = "show"
    fanart_pref: str = "episode"
    poster_quality: str = "w185"
    fanart_quality: str = "w300"
    auto_update: bool = True
    debug: bool = False

class TestPlexRequest(BaseModel):
    url: str

@app.post("/api/setup/test-plex")
async def test_plex(req: TestPlexRequest, authorization: Optional[str] = Header(None), syncpk_session: Optional[str] = Cookie(None)):
    if os.path.exists(ENV_PATH):
        try:
            verify_api_key(authorization=authorization, syncpk_session=syncpk_session)
        except Exception:
            raise HTTPException(status_code=403, detail="Not authorized")
    try:
        clean_url = req.url.rstrip("/")
        from urllib.parse import urlparse
        parsed = urlparse(clean_url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return {"success": False, "error": "Invalid URL. Protocol must be http or https"}
        host_lower = parsed.hostname.lower()
        if host_lower in ("169.254.169.254", "metadata.google.internal") or host_lower.startswith("169.254."):
            return {"success": False, "error": "Access to cloud metadata addresses is prohibited"}
        async with httpx.AsyncClient(verify=False, timeout=5.0) as client:
            res = await client.get(f"{clean_url}/identity")
            if res.status_code == 200:
                return {"success": True}
            return {"success": False, "status": res.status_code}
    except Exception as e:
        return {"success": False, "error": sanitize_log(str(e))}

class TestTmdbRequest(BaseModel):
    api_key: str

class TestApiKeyRequest(BaseModel):
    api_key: str

@app.post("/api/setup/test-tmdb")
async def test_tmdb(req: TestTmdbRequest, authorization: Optional[str] = Header(None), syncpk_session: Optional[str] = Cookie(None)):
    if os.path.exists(ENV_PATH):
        try:
            verify_api_key(authorization=authorization, syncpk_session=syncpk_session)
        except Exception:
            raise HTTPException(status_code=403, detail="Not authorized")
    try:
        url = "https://api.themoviedb.org/3/authentication"
        headers = {"accept": "application/json"}
        if len(req.api_key) > 40:
            headers["Authorization"] = f"Bearer {req.api_key}"
        else:
            url += f"?api_key={req.api_key}"
            
        async with httpx.AsyncClient(verify=False, timeout=5.0) as client:
            res = await client.get(url, headers=headers)
            if res.status_code == 200:
                return {"success": True}
            return {"success": False, "status": res.status_code}
    except Exception as e:
        return {"success": False, "error": sanitize_log(str(e))}

@app.post("/api/setup/test-omdb")
async def test_omdb(req: TestApiKeyRequest, authorization: Optional[str] = Header(None), syncpk_session: Optional[str] = Cookie(None)):
    if os.path.exists(ENV_PATH):
        try:
            verify_api_key(authorization=authorization, syncpk_session=syncpk_session)
        except Exception:
            raise HTTPException(status_code=403, detail="Not authorized")
    key = (req.api_key or "").strip()
    if not key:
        return {"success": False, "error": "API Key is required"}
    try:
        async with httpx.AsyncClient(verify=False, timeout=5.0) as client:
            res = await client.get(f"https://www.omdbapi.com/?apikey={key}&i=tt0944947")
            if res.status_code == 200:
                data = res.json()
                if data.get("Response") == "True":
                    return {"success": True}
                return {"success": False, "error": data.get("Error", "Invalid API key!")}
            elif res.status_code == 401:
                return {"success": False, "error": "Invalid API key!"}
            return {"success": False, "status": res.status_code}
    except Exception as e:
        return {"success": False, "error": sanitize_log(str(e))}

@app.post("/api/setup/test-mdblist")
async def test_mdblist(req: TestApiKeyRequest, authorization: Optional[str] = Header(None), syncpk_session: Optional[str] = Cookie(None)):
    if os.path.exists(ENV_PATH):
        try:
            verify_api_key(authorization=authorization, syncpk_session=syncpk_session)
        except Exception:
            raise HTTPException(status_code=403, detail="Not authorized")
    key = (req.api_key or "").strip()
    if not key:
        return {"success": False, "error": "API Key is required"}
    try:
        async with httpx.AsyncClient(verify=False, timeout=5.0) as client:
            res = await client.get(f"https://mdblist.com/api/?apikey={key}&i=tt0944947")
            if res.status_code == 200:
                data = res.json()
                if isinstance(data, dict) and str(data.get("response", "")).lower() == "false":
                    return {"success": False, "error": data.get("error") or data.get("description") or "Invalid API Key"}
                return {"success": True}
            else:
                try:
                    data = res.json()
                    err = data.get("error") or data.get("description") or f"Error {res.status_code}"
                    return {"success": False, "error": err, "status": res.status_code}
                except Exception:
                    return {"success": False, "status": res.status_code}
    except Exception as e:
        return {"success": False, "error": sanitize_log(str(e))}

@app.post("/api/setup")
async def process_setup(data: SetupData, request: Request):
    # For security, if the .env file already exists, we block any attempt to overwrite it.
    if os.path.exists(ENV_PATH):
        return {"error": "La instalación ya ha sido completada previamente."}

    # 1. Generate tokens and hashes
    alphabet = string.ascii_letters + string.digits
    # SALT: for API token verification (SHA-256 is fine for high-entropy random tokens)
    salt = ''.join(secrets.choice(alphabet) for _ in range(16))
    # WEB_SALT: dedicated salt for the web password, used with scrypt (slow KDF)
    web_salt = ''.join(secrets.choice(alphabet) for _ in range(16))

    # Web password hash: scrypt instead of SHA-256 (resistant to brute-force/dictionary attacks)
    
    def _hash_pwd():
        return hashlib.scrypt(
            data.password.encode('utf-8'),
            salt=web_salt.encode('utf-8'),
            n=16384, r=8, p=1
        ).hex()
        
    web_hash = await run_in_threadpool(_hash_pwd)

    api_token_raw = ''.join(secrets.choice(alphabet) for _ in range(32))
    api_token = f"sk_{api_token_raw}"
    api_hash = hashlib.sha256((api_token + salt).encode('utf-8')).hexdigest()

    # 2. Read the immutable template (always from the codebase folder)
    example_path = ".env.example"
    if not os.path.exists(example_path):
        return {"error": "Plantilla .env.example no encontrada en el directorio base."}

    with open(example_path, "r", encoding="utf-8") as f:
        env_content = f.read()

    # 3. Prepare the replacement dictionary
    def _env_safe(v) -> str:
        """Single line, no quotes: a value can never inject extra .env lines."""
        return str(v if v is not None else "").replace("\r", "").replace("\n", "").replace('"', "").strip()

    if not re.match(r"^https?://", (data.plex_url or "").strip()):
        return {"error": "Plex URL must start with http:// or https://"}

    replacements = {
        "PLEX_URL=": f"PLEX_URL={_env_safe(data.plex_url)}",
        "PLEX_TOKEN=": f"PLEX_TOKEN={_env_safe(data.plex_token)}",
        "HAS_PLEX_PASS=": f"HAS_PLEX_PASS={str(data.has_plex_pass).lower()}",
        "SALT=": f"SALT={salt}",
        "WEB_SALT=": f"WEB_SALT={web_salt}",
        "WEB_HASH=": f"WEB_HASH={web_hash}",
        "API_HASH=": f"API_HASH={api_hash}",
        "TMDB_API_KEY=": f"TMDB_API_KEY={_env_safe(data.tmdb_api_key)}",
        "OMDB_API_KEY=": f"OMDB_API_KEY={_env_safe(data.omdb_api_key)}",
        "MDBLIST_API_KEY=": f"MDBLIST_API_KEY={_env_safe(data.mdblist_api_key)}",
        "SYNC_LANGUAGE=": f'SYNC_LANGUAGE="{_env_safe(data.sync_language)}"',
        "DASHBOARD_LANGUAGE=": f'DASHBOARD_LANGUAGE="{_env_safe(data.dashboard_language)}"',
        "POSTER_PREF=": f'POSTER_PREF="{_env_safe(data.poster_pref)}"',
        "FANART_PREF=": f'FANART_PREF="{_env_safe(data.fanart_pref)}"',
        "POSTER_QUALITY=": f'POSTER_QUALITY="{_env_safe(data.poster_quality)}"',
        "FANART_QUALITY=": f'FANART_QUALITY="{_env_safe(data.fanart_quality)}"',
        "AUTO_UPDATE=": f"AUTO_UPDATE={str(data.auto_update).lower()}",
        "DEBUG=": f"DEBUG={str(data.debug).lower()}",
        "API_TOKEN_RAW=": f"API_TOKEN_RAW={api_token}",
        "PLEX_CLIENT_ID=": f"PLEX_CLIENT_ID={_env_safe(data.plex_client_id)}"
    }

    # Replace each line without interpreting template escape sequences
    for key, value in replacements.items():
        env_content = re.sub(rf"^{re.escape(key)}.*", lambda _, v=value: v, env_content, flags=re.MULTILINE)

    print(f"[DEBUG SETUP] ---------------------------------------------", flush=True)
    print(f"[DEBUG SETUP] VALORES EXTRAIDOS DEL FRONTEND PARA .ENV:", flush=True)
    print(f"[DEBUG SETUP] POSTER_PREF = {data.poster_pref}", flush=True)
    print(f"[DEBUG SETUP] FANART_PREF = {data.fanart_pref}", flush=True)
    print(f"[DEBUG SETUP] ---------------------------------------------", flush=True)

    # 4. Write final file to persistent data folder (ATOMIC WRITE)
    try:
        tmp_path = ENV_PATH + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write(env_content)
        
        # Atomic replacement
        os.replace(tmp_path, ENV_PATH)
        
        # Restrictive permissions if we are on Linux/Mac
        if os.name != 'nt':
            os.chmod(ENV_PATH, 0o600)
    except Exception as e:
        return {"error": f"Error al escribir en disco: {str(e)}"}

    # Hot reload configuration
    reload_settings()        

    # Now that we have Plex data and the configuration is in memory, we start the tasks.
    start_background_tasks()    

    # Creating the response with HTTPONLY cookie
    
    response_data = {
        "status": "success", 
        "message": "Configuración guardada correctamente.",
        "api_token": api_token
    }
    
    response = JSONResponse(content=response_data)
    
    # We assign the HttpOnly cookie using the web_hash generated above
    response.set_cookie(
        key="syncpk_session",
        value=make_session_cookie(),
        httponly=True,       # The JS frontend will not be able to read it (XSS protection)
        samesite="lax",      # Basic CSRF Protection
        secure=request_is_https(request),
        max_age=60*60*24*30  # Expires in 30 days (adjust it to your liking)
    )
    
    return response

@app.get("/api/update/status", dependencies=[Depends(verify_api_key)])
def update_status():
    status_file = os.path.join(DATA_DIR, "update_status.json")
    update_available = ""
    if os.path.exists(status_file):
        try:
            with open(status_file, "r", encoding="utf-8") as f:
                data = json.load(f)
                val = data.get("update_available")
                if val and isinstance(val, str):
                    update_available = val.strip().lstrip("vV")
        except Exception:
            pass

    ignored_version = os.getenv("IGNORED_UPDATE_VERSION", "").strip().lstrip("vV")
    notify_updates = os.getenv("NOTIFY_UPDATES", "true").lower() == "true"
    is_docker = os.getenv("SYNC_IS_DOCKER", "false").lower() == "true"

    if update_available and update_available != ignored_version and notify_updates:
        return {"has_update": True, "version": update_available, "is_docker": is_docker}
    return {"has_update": False, "is_docker": is_docker}

@app.post("/api/update/ignore", dependencies=[Depends(verify_api_key)])
def update_ignore(req: UpdateIgnoreRequest):
    env_path = ENV_PATH
    env_lines = []
    if os.path.exists(env_path):
        with open(env_path, "r", encoding="utf-8") as f:
            env_lines = f.readlines()
            
    # Set IGNORED_UPDATE_VERSION and NOTIFY_UPDATES in .env
    new_env_lines = []
    for line in env_lines:
        if line.startswith("IGNORED_UPDATE_VERSION="): continue
        if line.startswith("NOTIFY_UPDATES="): continue
        if line.startswith("UPDATE_AVAILABLE="): continue
        new_env_lines.append(line)
        
    if req.ignore_version:
        new_env_lines.append(f"IGNORED_UPDATE_VERSION={req.ignore_version}\n")
        os.environ["IGNORED_UPDATE_VERSION"] = req.ignore_version
        
    if req.never_notify:
        new_env_lines.append("NOTIFY_UPDATES=false\n")
        os.environ["NOTIFY_UPDATES"] = "false"
    else:
        new_env_lines.append("NOTIFY_UPDATES=true\n")
        os.environ["NOTIFY_UPDATES"] = "true"
        
    # Atomic write
    tmp_path = env_path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.writelines(new_env_lines)
    os.replace(tmp_path, env_path)
    if os.name != 'nt':
        try:
            os.chmod(env_path, 0o600)
        except Exception:
            pass
            
    # Also update update_status.json
    status_file = os.path.join(DATA_DIR, "update_status.json")
    try:
        with open(status_file, "w", encoding="utf-8") as f:
            json.dump({"update_available": False}, f)
    except Exception:
        pass
        
    return {"status": "success"}

@app.post("/api/update/trigger", dependencies=[Depends(verify_api_key)])
def update_trigger():
    
    # Check if we are in Docker (where we don't use systemd)
    if os.path.exists("/.dockerenv"):
        return {
            "status": "info", 
            "message": "In Docker, updates are performed by downloading the new image (e.g., Watchtower or manual pull)."
        }

    # In Proxmox/Baremetal, we simply create the "snitch" file
    trigger_file = os.path.join(DATA_DIR, ".trigger_update")
    try:
        with open(trigger_file, 'w') as f:
            f.write("update_requested")
        return {"status": "success", "message": "Update process started in the background."}
    except Exception as e:
        return {"status": "error", "message": f"Error requesting update: {e}"}

@app.post("/api/logout")
def logout_endpoint(response: Response):
    response.delete_cookie("syncpk_session")
    return {"status": "success"}

# --- SERVE FRONTEND ---
# Mount the static folder at the end to avoid overwriting routes /api/
os.makedirs(os.path.join(DATA_DIR, "static"), exist_ok=True)
@app.get("/")
def serve_index():
    # We select the file based on the setup state
    if not os.path.exists(ENV_PATH):
        target_html = "setup.html"
    else:
        settings = load_settings()
        if not settings.get("last_sync_date"):
            target_html = "import.html"
        else:
            target_html = "dashboard.html"
            
    file_path = os.path.join("static", target_html)
    
    if not os.path.exists(file_path):
        return HTMLResponse(f"{target_html} not found", status_code=404)
        
    with open(file_path, "r", encoding="utf-8") as f:
        content = f.read()
    
    # We inject the language into the chosen file.
    dashboard_lang = os.getenv("DASHBOARD_LANGUAGE", "auto")
    inject_script = f"<script>window.DASHBOARD_LANG = '{dashboard_lang}';</script>"
    content = content.replace("<head>", f"<head>\n    {inject_script}", 1)
    
    return HTMLResponse(
        content=content,
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0"
        }
    )

# Assemble the static files last for the rest of the resources (CSS, JS, images...)
os.makedirs(CACHE_PATH, exist_ok=True)

@app.get("/cache/{folder}/{filename}")
async def get_cached_media(
    folder: str, 
    filename: str, 
    request: Request,
    token: Optional[str] = Query(None)
):
    if WEB_HASH:
        session = request.cookies.get("syncpk_session")
        auth_header = request.headers.get("Authorization")
        is_authed = False
        if session and is_valid_session(session):
            is_authed = True
        elif auth_header and auth_header.startswith("Basic "):
            hdr_token = auth_header.replace("Basic ", "").strip()
            if API_HASH and hmac.compare_digest(hashlib.sha256((hdr_token + SALT).encode()).hexdigest(), API_HASH):
                is_authed = True
        elif token:
            if API_HASH and hmac.compare_digest(hashlib.sha256((token + SALT).encode()).hexdigest(), API_HASH):
                is_authed = True

        if not is_authed:
            raise HTTPException(status_code=401, detail="Unauthorized")

    if folder not in ("posters", "fanarts"):
        raise HTTPException(status_code=404, detail="Not Found")
    safe_base = os.path.abspath(CACHE_PATH)
    safe_target = os.path.abspath(os.path.join(CACHE_PATH, folder, filename))
    if os.path.commonpath([safe_base, safe_target]) != safe_base:
        raise HTTPException(status_code=403, detail="Forbidden")
    if not os.path.exists(safe_target) or not os.path.isfile(safe_target):
        raise HTTPException(status_code=404, detail="Not Found")

    return FileResponse(safe_target)

app.mount("/", StaticFiles(directory="static"), name="static")
