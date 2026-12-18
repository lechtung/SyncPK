import asyncio
import json
import logging
import os
import re
import socket
import sys
import threading
import time
from logging.handlers import RotatingFileHandler
from typing import Any, List

from fastapi import WebSocket

# --- IN-MEMORY DNS CACHE ---
# Prevents router DNS rate-limiting and EAI_AGAIN during high-volume TMDB rescans.
_orig_getaddrinfo = socket.getaddrinfo
_dns_cache = {}
_dns_lock = threading.Lock()


def _cached_getaddrinfo(host, port, *args, **kwargs):
    now = time.time()
    cache_key = (host, port, args, tuple(sorted(kwargs.items())))
    with _dns_lock:
        if cache_key in _dns_cache:
            entry = _dns_cache[cache_key]
            if now - entry["timestamp"] < 3600:
                return entry["result"]

    try:
        res = _orig_getaddrinfo(host, port, *args, **kwargs)
        with _dns_lock:
            _dns_cache[cache_key] = {"result": res, "timestamp": now}
        return res
    except socket.gaierror as e:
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


# --- WEBSOCKET MANAGER ---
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
        if not self.active_connections:
            return
        for connection in list(self.active_connections):
            try:
                await asyncio.wait_for(connection.send_text(message), timeout=2.0)
            except Exception:
                self.disconnect(connection)


manager = ConnectionManager()


# --- PATHS & RUNTIME STATE ---
BASE_DIR = os.getenv("BASE_DIR", os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.getenv("DATA_DIR", ".")
ENV_PATH = os.path.join(DATA_DIR, ".env")
DB_PATH = os.path.join(DATA_DIR, "sync.db")
SETTINGS_FILE = os.path.join(DATA_DIR, "plex_settings.json")
LOG_FILE = os.path.join(DATA_DIR, "syncpk.log")
CACHE_PATH = os.path.join(DATA_DIR, "cache")

rescan_status = {"running": False, "done": False}
is_initial_syncing = False
SYNC_INTERVAL = 900
_my_plex_account_id = None

os.makedirs(os.path.join(CACHE_PATH, "posters"), exist_ok=True)
os.makedirs(os.path.join(CACHE_PATH, "fanarts"), exist_ok=True)


# --- LOGGING & SANITIZATION ---
logging.basicConfig(
    handlers=[RotatingFileHandler(LOG_FILE, maxBytes=5 * 1024 * 1024, backupCount=1, encoding="utf-8")],
    level=logging.INFO,
    format="%(message)s",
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
    s = re.sub(r"X-Plex-Token=[a-zA-Z0-9_-]+", "X-Plex-Token=***", s, flags=re.IGNORECASE)
    s = re.sub(r"api_?key=[a-zA-Z0-9_-]+", "apikey=***", s, flags=re.IGNORECASE)
    s = re.sub(r'(WEB_HASH[=:][\s]*)[^\s&"\']+', r"\1[REDACTED]", s, flags=re.IGNORECASE)
    s = re.sub(r'(WEB_PASSWORD[=:][\s]*)[^\s&"\']+', r"\1[REDACTED]", s, flags=re.IGNORECASE)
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


class DualLogger:
    def __init__(self, is_stderr=False):
        self.terminal = sys.stderr if is_stderr else sys.__stdout__
        self.logger = logging.getLogger("SyncPK")
        self.buf = ""
        self.lock = threading.Lock()

    def write(self, message):
        clean_msg = sanitize_log(message)
        with self.lock:
            self.terminal.write(clean_msg)
        self.terminal.flush()
        self.buf += clean_msg
        if "\n" in self.buf:
            lines = self.buf.split("\n")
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
access_logger = logging.getLogger("syncpk.access")


# --- ENVIRONMENT LOADING ---
def _load_env_file():
    if os.path.exists(ENV_PATH):
        with open(ENV_PATH, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, val = line.split("=", 1)
                    os.environ[key.strip()] = val.strip().strip('"').strip("'")


_load_env_file()

PLEX_URL = os.getenv("PLEX_URL", "")
PLEX_TOKEN = os.getenv("PLEX_TOKEN", "")
TMDB_API_KEY = os.getenv("TMDB_API_KEY", "")
OMDB_API_KEY = os.getenv("OMDB_API_KEY", "")
MDBLIST_API_KEY = os.getenv("MDBLIST_API_KEY", "")
SALT = os.getenv("SALT", "")
WEB_SALT = os.getenv("WEB_SALT", "")
WEB_HASH = os.getenv("WEB_HASH", "")
API_HASH = os.getenv("API_HASH", "")
HAS_PLEX_PASS = os.getenv("HAS_PLEX_PASS", "false").lower() == "true"
PLEX_CLIENT_ID = os.getenv("PLEX_CLIENT_ID", "syncpk-default")
FANART_MASK_OPACITY = os.getenv("FANART_MASK_OPACITY", "0.3")
DELETED_HISTORY_RETENTION_DAYS = int(os.getenv("DELETED_HISTORY_RETENTION_DAYS", "1095"))
TRUST_PROXY = os.getenv("TRUST_PROXY", "false").lower() == "true"
plex_headers = {"Accept": "application/json", "X-Plex-Token": PLEX_TOKEN}


def reload_settings():
    """Re-read all global security/config variables from the .env file.
    Call this any time the .env is written (setup wizard, save config, restore)."""
    global PLEX_URL, PLEX_TOKEN, TMDB_API_KEY, OMDB_API_KEY, MDBLIST_API_KEY, SALT, WEB_SALT, WEB_HASH, \
        API_HASH, HAS_PLEX_PASS, PLEX_CLIENT_ID, FANART_MASK_OPACITY, \
        DELETED_HISTORY_RETENTION_DAYS, TRUST_PROXY, _my_plex_account_id, plex_headers

    _load_env_file()

    PLEX_URL = os.getenv("PLEX_URL", "")
    PLEX_TOKEN = os.getenv("PLEX_TOKEN", "")
    TMDB_API_KEY = os.getenv("TMDB_API_KEY", "")
    OMDB_API_KEY = os.getenv("OMDB_API_KEY", "")
    MDBLIST_API_KEY = os.getenv("MDBLIST_API_KEY", "")
    SALT = os.getenv("SALT", "")
    WEB_SALT = os.getenv("WEB_SALT", "")
    WEB_HASH = os.getenv("WEB_HASH", "")
    API_HASH = os.getenv("API_HASH", "")
    HAS_PLEX_PASS = os.getenv("HAS_PLEX_PASS", "false").lower() == "true"
    PLEX_CLIENT_ID = os.getenv("PLEX_CLIENT_ID", "syncpk-default")
    FANART_MASK_OPACITY = os.getenv("FANART_MASK_OPACITY", "0.3")
    DELETED_HISTORY_RETENTION_DAYS = int(os.getenv("DELETED_HISTORY_RETENTION_DAYS", "1095"))
    plex_headers = {"Accept": "application/json", "X-Plex-Token": PLEX_TOKEN}
    TRUST_PROXY = os.getenv("TRUST_PROXY", "false").lower() == "true"
    _my_plex_account_id = None  # Force re-detection if Plex URL/Token changed


def mask_secret(value: str) -> str:
    if not value:
        return ""
    if len(value) < 8:
        return "***"
    return value[:6] + "..." + value[-4:]


def is_masked_secret(value: str) -> bool:
    if not value:
        return False
    val = str(value).strip()
    return val == "***" or bool(re.match(r"^.{6}\.\.\..{4}$", val))


def get_app_version() -> str:
    """Reads semantic version from .ver (in BASE_DIR or DATA_DIR), fallback 'dev'."""
    for vf in (os.path.join(BASE_DIR, ".ver"), os.path.join(DATA_DIR, ".ver")):
        if os.path.exists(vf):
            try:
                with open(vf, "r", encoding="utf-8") as f:
                    v = f.read().strip().lstrip("vV")
                if v:
                    return v
            except Exception:
                pass
    return "dev"


def load_settings() -> dict:
    if os.path.exists(SETTINGS_FILE):
        with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {"last_sync_date": ""}


def save_settings(settings: dict):
    tmp_file = SETTINGS_FILE + ".tmp"
    with open(tmp_file, "w", encoding="utf-8") as f:
        json.dump(settings, f)
    os.replace(tmp_file, SETTINGS_FILE)

