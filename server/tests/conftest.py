import ctypes
import hashlib
import logging
import os
import shutil
import sys
import tempfile

import pytest

# Ensure server/ is on sys.path
SERVER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

# Isolated temporary DATA_DIR created BEFORE importing main.py so tests NEVER
# touch the user's real sync.db, .env, plex_settings.json or syncpk.log.
_TEST_DATA_DIR = tempfile.mkdtemp(prefix="syncpk_pytest_")
os.environ["DATA_DIR"] = _TEST_DATA_DIR
os.environ["BASE_DIR"] = SERVER_DIR

TEST_PASSWORD = "MasterSecretTestPwd!"
TEST_WEB_SALT = "test_web_salt_123456"
TEST_SALT = "test_api_salt_123456"
TEST_API_TOKEN = "sk_test_token_abcdef123456"
TEST_PLEX_URL = "http://plex.test.local:32400"
TEST_PLEX_TOKEN = "plex_secret_token_999"
TEST_TMDB_KEY = "tmdb_secret_key_888"
TEST_OMDB_KEY = "omdb_secret_key_777"
TEST_MDBLIST_KEY = "mdblist_secret_key_666"

TEST_WEB_HASH = hashlib.scrypt(
    TEST_PASSWORD.encode(), salt=TEST_WEB_SALT.encode(), n=16384, r=8, p=1
).hex()
TEST_API_HASH = hashlib.sha256((TEST_API_TOKEN + TEST_SALT).encode()).hexdigest()


def _write_test_env(data_dir: str, trust_proxy: bool = False):
    env_content = f"""PLEX_URL={TEST_PLEX_URL}
PLEX_TOKEN={TEST_PLEX_TOKEN}
PLEX_CLIENT_ID=SPK-test-client
HAS_PLEX_PASS=true
PLEX_ACCOUNT_ID=
TMDB_API_KEY={TEST_TMDB_KEY}
OMDB_API_KEY={TEST_OMDB_KEY}
MDBLIST_API_KEY={TEST_MDBLIST_KEY}
SALT={TEST_SALT}
WEB_SALT={TEST_WEB_SALT}
WEB_HASH={TEST_WEB_HASH}
API_HASH={TEST_API_HASH}
API_TOKEN_RAW={TEST_API_TOKEN}
SYNC_LANGUAGE="es"
DASHBOARD_LANGUAGE="es"
POSTER_PREF="show"
FANART_PREF="episode"
POSTER_QUALITY="dynamic"
FANART_QUALITY="dynamic"
FANART_MASK_OPACITY=0.3
AUTO_UPDATE=true
NOTIFY_UPDATES=true
DEBUG=false
TRUST_PROXY={"true" if trust_proxy else "false"}
DELETED_HISTORY_RETENTION_DAYS=1095
"""
    env_path = os.path.join(data_dir, ".env")
    if os.name == "nt" and os.path.exists(env_path):
        try:
            ctypes.windll.kernel32.SetFileAttributesW(env_path, 128)
        except Exception:
            pass
    with open(env_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(env_content)


_write_test_env(_TEST_DATA_DIR)

# Import main.py while preserving pytest's stdout/stderr capture objects
_orig_stdout, _orig_stderr = sys.stdout, sys.stderr
import main as server_main  # noqa: E402
sys.stdout, sys.stderr = _orig_stdout, _orig_stderr

from fastapi.testclient import TestClient  # noqa: E402


def pytest_sessionfinish(session, exitstatus):
    # Close file handlers pointing into _TEST_DATA_DIR before removing temp dir (Windows)
    root_logger = logging.getLogger()
    for handler in list(root_logger.handlers):
        try:
            handler.flush()
            handler.close()
        except Exception:
            pass
    shutil.rmtree(_TEST_DATA_DIR, ignore_errors=True)


@pytest.fixture
def server_env(monkeypatch):
    """Provides a clean, isolated DB, .env, settings, and TestClient for every test."""
    _write_test_env(_TEST_DATA_DIR, trust_proxy=False)
    server_main.reload_settings()

    # Reset DB tables completely
    if os.path.exists(server_main.DB_PATH):
        os.remove(server_main.DB_PATH)
    server_main.init_db()

    # Reset settings file
    if os.path.exists(server_main.SETTINGS_FILE):
        os.remove(server_main.SETTINGS_FILE)

    # Reset in-memory rate limiters and cache dir cleanly between tests
    server_main._login_failures.clear()
    server_main._basic_failures.clear()
    if os.path.exists(server_main.CACHE_PATH):
        shutil.rmtree(server_main.CACHE_PATH, ignore_errors=True)
    os.makedirs(os.path.join(server_main.CACHE_PATH, "posters"), exist_ok=True)
    os.makedirs(os.path.join(server_main.CACHE_PATH, "fanarts"), exist_ok=True)

    # Never hit real TMDB for artwork during tests
    monkeypatch.setattr(
        server_main,
        "download_artwork_sync",
        lambda media_type, tmdb_id, show_tmdb_id, season, episode, title, show_title: {
            "title": title,
            "show_title": show_title,
            "poster_path": None,
            "fanart_path": None,
        },
    )

    client = TestClient(server_main.app)
    auth_headers = {"Authorization": f"Basic {TEST_API_TOKEN}"}

    return {
        "main": server_main,
        "client": client,
        "token": TEST_API_TOKEN,
        "password": TEST_PASSWORD,
        "auth_headers": auth_headers,
        "data_dir": _TEST_DATA_DIR,
    }
