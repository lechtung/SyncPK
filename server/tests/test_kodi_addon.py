import importlib.util
import io
import json
import os
import sys
import types
import urllib.error

import pytest


KODI_SERVICE_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "kodi_addon",
    "service.py",
)


@pytest.fixture
def kodi_service(tmp_path, monkeypatch):
    """Loads kodi_addon/service.py with isolated xbmc/xbmcaddon/xbmcvfs mocks."""
    profile_dir = str(tmp_path / "profile")
    addon_dir = str(tmp_path / "addon")
    os.makedirs(profile_dir, exist_ok=True)
    os.makedirs(addon_dir, exist_ok=True)

    settings = {
        "server_url": "http://syncpk.local:8000/webhook/kodi?token=tok123",
        "server_password": "",
        "watched_percent": "80",
        "sync_movies": "true",
        "sync_shows": "true",
        "debug_log": "false",
        "show_notifications": "false",
        "last_sync_date": "2025-01-01T00:00:00Z",
        "client_id": "kodi_testclient01",
    }

    rpc_log = []
    rpc_responses = {}

    class FakeAddon:
        def getAddonInfo(self, key):
            return {"id": "service.syncpk", "path": addon_dir, "profile": profile_dir}.get(key, "")

        def getSetting(self, key):
            return settings.get(key, "")

        def setSetting(self, key, val):
            settings[key] = str(val)

    class FakePlayer:
        def __init__(self):
            self._file = ""
            self._total = 0.0
            self._time = 0.0

        def getPlayingFile(self):
            return self._file

        def getTotalTime(self):
            return self._total

        def getTime(self):
            return self._time

    class FakeMonitor:
        pass

    xbmc_mod = types.ModuleType("xbmc")
    xbmc_mod.LOGINFO = 1
    xbmc_mod.LOGDEBUG = 0
    xbmc_mod.LOGWARNING = 2
    xbmc_mod.LOGERROR = 3
    xbmc_mod.Player = FakePlayer
    xbmc_mod.Monitor = FakeMonitor
    xbmc_mod.log = lambda *a, **kw: None
    xbmc_mod.executebuiltin = lambda *a, **kw: None

    def _exec_jsonrpc(req_str):
        req = json.loads(req_str)
        method = req.get("method")
        params = req.get("params", {})
        rpc_log.append((method, params))
        handler = rpc_responses.get(method)
        if callable(handler):
            res = handler(params)
        elif handler is not None:
            res = handler
        else:
            res = {"result": "OK"}
        return json.dumps(res)

    xbmc_mod.executeJSONRPC = _exec_jsonrpc

    xbmcaddon_mod = types.ModuleType("xbmcaddon")
    xbmcaddon_mod.Addon = FakeAddon

    xbmcvfs_mod = types.ModuleType("xbmcvfs")
    xbmcvfs_mod.translatePath = lambda p: p

    monkeypatch.setitem(sys.modules, "xbmc", xbmc_mod)
    monkeypatch.setitem(sys.modules, "xbmcaddon", xbmcaddon_mod)
    monkeypatch.setitem(sys.modules, "xbmcvfs", xbmcvfs_mod)

    spec = importlib.util.spec_from_file_location("kodi_service_under_test", KODI_SERVICE_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    return {
        "mod": mod,
        "settings": settings,
        "rpc_log": rpc_log,
        "rpc_responses": rpc_responses,
    }


def test_unwatch_suppression_blocks_self_echo_only_once(kodi_service, monkeypatch):
    """F1 + B1: SyncPuller playcount=0 must suppress self-triggered OnUpdate echo, but allow real user unwatch via single worker queue."""
    m = kodi_service["mod"]
    monitor = m.SyncPKMonitor()

    worker_starts = []
    monkeypatch.setattr(monitor, "_ensure_worker", lambda: worker_starts.append(True))

    notif_payload = json.dumps({"item": {"type": "movie", "id": 42}, "playcount": 0})

    # Suppress before SyncPuller marks playcount=0 -> echo ignored
    m._suppress_unwatch("movie", 42)
    monitor.onNotification("xbmc", "VideoLibrary.OnUpdate", notif_payload)
    assert monitor._update_queue.empty()
    assert worker_starts == []

    # Subsequent manual unwatch by user -> enqueued for worker
    monitor.onNotification("xbmc", "VideoLibrary.OnUpdate", notif_payload)
    assert worker_starts == [True]
    assert monitor._update_queue.get_nowait() == ("unwatch", "movie", 42)


def test_process_stop_copies_duration_before_reset(kodi_service, monkeypatch):
    """F2: process_stop must pass total_time copy to _send_webhook_async before self.reset() zeroes it."""
    m = kodi_service["mod"]
    player = m.PlayerMonitor()
    player.playing_file = "/media/movies/Inception.mkv"
    player.total_time = 7200.0
    player.start_time = 0.0
    player.last_known_time = 7000.0
    player.media_info = {"media_type": "movie", "kodi_id": "5", "title": "Inception"}

    captured = []

    class ImmediateThread:
        def __init__(self, target=None, args=(), daemon=True):
            self.target = target
            self.args = args

        def start(self):
            # Capture args; do not run until after reset() or check args directly
            captured.append(self.args)

    monkeypatch.setattr(m.threading, "Thread", ImmediateThread)

    player.process_stop(ended=False)

    # self.reset() zeroed player.total_time, yet the thread received the copied 7200.0
    assert player.total_time == 0
    assert len(captured) == 1
    assert captured[0][2] == 7200.0


def test_full_push_empty_library_returns_true(kodi_service):
    """F3: Empty Kodi library must return True so last_sync_date is saved and full sync does not loop."""
    m = kodi_service["mod"]
    kodi_service["rpc_responses"]["VideoLibrary.GetMovies"] = {"result": {"movies": []}}
    kodi_service["rpc_responses"]["VideoLibrary.GetEpisodes"] = {"result": {"episodes": []}}
    kodi_service["rpc_responses"]["VideoLibrary.GetTVShows"] = {"result": {"tvshows": []}}

    puller = m.SyncPuller()
    ok = puller._full_push_sync("http://syncpk.local:8000", "tok123")
    assert ok is True


def test_playback_start_resets_when_file_changes(kodi_service):
    """F4: Switching to next episode without onPlayBackStopped must clear old media_info."""
    m = kodi_service["mod"]
    kodi_service["rpc_responses"]["Player.GetActivePlayers"] = {"result": [{"playerid": 1, "type": "video"}]}

    current_item = {"id": 10, "type": "episode", "title": "Ep 1", "showtitle": "Show", "season": 1, "episode": 1, "tvshowid": -1}
    kodi_service["rpc_responses"]["Player.GetItem"] = lambda params: {"result": {"item": dict(current_item)}}

    player = m.PlayerMonitor()
    player._file = "/tv/Show/S01E01.mkv"
    player._total = 2500.0
    player._time = 5.0
    player._handle_playback_start()
    assert player.media_info["title"] == "Ep 1"

    # Switch straight to Ep 2 without calling onPlayBackStopped
    current_item.update({"id": 11, "title": "Ep 2", "episode": 2})
    player._file = "/tv/Show/S01E02.mkv"
    player._total = 2600.0
    player._time = 0.0
    player._handle_playback_start()
    assert player.media_info["title"] == "Ep 2"
    assert player.media_info["episode"] == "2"


def test_queue_preserves_401_discards_400_and_routes_endpoints(kodi_service, monkeypatch):
    """F5 + F6: Queue keeps items on 401/403, drops malformed 400, and routes watch & unwatch endpoints."""
    m = kodi_service["mod"]

    m.enqueue_webhook({"event": "media.scrobble", "Metadata": {"title": "A"}}, endpoint="/webhook/kodi")
    m.enqueue_webhook({"event": "media.unscrobble", "Metadata": {"title": "B"}}, endpoint="/webhook/kodi/unwatch")

    # 1. Server responds 401 -> items MUST remain in queue
    def _urlopen_401(req, timeout=10):
        raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b""))

    monkeypatch.setattr(m.urllib.request, "urlopen", _urlopen_401)
    m.process_queue()

    with m.get_db_connection() as conn:
        rows = conn.execute("SELECT id, attempts, endpoint FROM webhook_queue ORDER BY id ASC").fetchall()
    assert len(rows) == 2
    assert rows[0][1] == 1
    assert rows[0][2] == "/webhook/kodi"
    assert rows[1][2] == "/webhook/kodi/unwatch"

    # 2. Server responds 200 -> each item hits its exact stored endpoint and is removed
    sent_urls = []

    class FakeResp:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def read(self): return b"{}"

    def _urlopen_200(req, timeout=10):
        sent_urls.append(req.full_url)
        return FakeResp()

    monkeypatch.setattr(m.urllib.request, "urlopen", _urlopen_200)
    m.process_queue()

    assert len(sent_urls) == 2
    assert "/webhook/kodi?" in sent_urls[0]
    assert "/webhook/kodi/unwatch?" in sent_urls[1]
    with m.get_db_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM webhook_queue").fetchone()[0] == 0

    # 3. Malformed payload (HTTP 400) -> discarded from queue
    m.enqueue_webhook({"bad": True}, endpoint="/webhook/kodi")

    def _urlopen_400(req, timeout=10):
        raise urllib.error.HTTPError(req.full_url, 400, "Bad Request", {}, io.BytesIO(b""))

    monkeypatch.setattr(m.urllib.request, "urlopen", _urlopen_400)
    m.process_queue()
    with m.get_db_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM webhook_queue").fetchone()[0] == 0


def test_pull_confirm_ids_only_for_deleted_and_updates_lastplayed(kodi_service, monkeypatch):
    """F7 + F8b: confirm_ids must only contain deleted_history IDs; already-watched movie updates lastplayed."""
    m = kodi_service["mod"]

    kodi_service["rpc_responses"]["VideoLibrary.GetMovies"] = {
        "result": {
            "movies": [
                {
                    "movieid": 1,
                    "title": "Watched Movie",
                    "year": 2020,
                    "uniqueid": {"tmdb": "111"},
                    "playcount": 1,
                    "lastplayed": "2020-01-01 00:00:00",
                },
                {
                    "movieid": 2,
                    "title": "Deleted Movie",
                    "year": 2021,
                    "uniqueid": {"tmdb": "222"},
                    "playcount": 1,
                    "lastplayed": "2021-01-01 00:00:00",
                },
            ]
        }
    }
    kodi_service["rpc_responses"]["VideoLibrary.GetTVShows"] = {"result": {"tvshows": []}}
    kodi_service["rpc_responses"]["VideoLibrary.SetMovieDetails"] = {"result": "OK"}

    confirm_payloads = []

    class FakeResp:
        def __init__(self, body):
            self._body = body
            self.status = 200
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def read(self): return json.dumps(self._body).encode("utf-8")

    def _fake_urlopen(req, timeout=30):
        if "/sync/all-items" in req.full_url:
            return FakeResp({
                "movies": [{
                    "id": 9001,
                    "movie": {"title": "Watched Movie", "year": 2020, "ids": {"tmdb": "111"}},
                    "watched_at": "2024-06-01T15:00:00Z",
                }],
                "shows": [],
                "deleted_movies": [{
                    "id": 7777,
                    "title": "Deleted Movie",
                    "year": 2021,
                    "tmdb_id": "222",
                }],
                "deleted_shows": [],
                "server_time": "2025-02-01T12:00:00Z",
            })
        if "/sync/confirm-kodi" in req.full_url:
            confirm_payloads.append(json.loads(req.data.decode("utf-8")))
            return FakeResp({"status": "success"})
        raise AssertionError(f"Unexpected URL: {req.full_url}")

    monkeypatch.setattr(m.urllib.request, "urlopen", _fake_urlopen)

    puller = m.SyncPuller()
    puller._run_internal()

    # confirm_ids contains ONLY tombstone 7777, NOT watched movie 9001
    assert len(confirm_payloads) == 1
    assert confirm_payloads[0]["ids"] == [7777]

    # SetMovieDetails was called to update lastplayed on movie 1 and playcount=0 on movie 2
    set_calls = [p for method, p in kodi_service["rpc_log"] if method == "VideoLibrary.SetMovieDetails"]
    assert any(c.get("movieid") == 1 and "lastplayed" in c and "playcount" not in c for c in set_calls)
    assert any(c.get("movieid") == 2 and c.get("playcount") == 0 for c in set_calls)
    # Self-unwatch was suppressed for movie 2
    assert m._is_unwatch_suppressed("movie", 2) is True


def test_manual_watch_sends_scrobble_and_suppress_watch_blocks_echo(kodi_service, monkeypatch):
    """B1: Manual 'Mark as Watched' (playcount>=1) enqueues watch scrobble; _suppress_watch ignores self-echo."""
    m = kodi_service["mod"]
    monitor = m.SyncPKMonitor()
    monkeypatch.setattr(monitor, "_ensure_worker", lambda: None)

    notif_payload = json.dumps({"item": {"type": "movie", "id": 77}, "playcount": 1})

    # Self-triggered watch from SyncPuller / PlayerMonitor -> ignored
    m._suppress_watch("movie", 77)
    monitor.onNotification("xbmc", "VideoLibrary.OnUpdate", notif_payload)
    assert monitor._update_queue.empty()

    # Manual "Mark as Watched" in Kodi UI -> enqueued
    monitor.onNotification("xbmc", "VideoLibrary.OnUpdate", notif_payload)
    action, item_type, item_id = monitor._update_queue.get_nowait()
    assert (action, item_type, item_id) == ("watch", "movie", 77)

    # Execute _handle_watch and verify scrobble payload sent to /webhook/kodi
    kodi_service["rpc_responses"]["VideoLibrary.GetMovieDetails"] = {
        "result": {
            "moviedetails": {
                "title": "Interstellar",
                "year": 2014,
                "imdbnumber": "tt0816692",
                "uniqueid": {"imdb": "tt0816692", "tmdb": "157336"},
                "lastplayed": "2025-05-01 21:30:00",
                "runtime": 10140,
            }
        }
    }
    sent = []

    class FakeResp:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def read(self): return b'{"status":"success"}'

    def _fake_urlopen(req, timeout=10):
        sent.append((req.full_url, json.loads(req.data.decode("utf-8"))))
        return FakeResp()

    monkeypatch.setattr(m.urllib.request, "urlopen", _fake_urlopen)
    monitor._handle_watch("movie", 77)

    assert len(sent) == 1
    assert "/webhook/kodi?" in sent[0][0]
    body = sent[0][1]
    assert body["event"] == "media.scrobble"
    assert body["Metadata"]["title"] == "Interstellar"
    assert body["Metadata"]["unique_ids"]["tmdb"] == "157336"
    assert body["Metadata"]["duration"] == 10140
    assert body["Metadata"]["watched_at"].endswith("Z")


def test_pull_rpc_error_aborts_without_advancing_last_sync_date(kodi_service, monkeypatch):
    """B2: JSON-RPC error during catalog load raises RpcError and preserves last_sync_date."""
    m = kodi_service["mod"]
    orig_ts = kodi_service["settings"]["last_sync_date"]

    kodi_service["rpc_responses"]["VideoLibrary.GetMovies"] = {
        "error": {"code": -32000, "message": "Database locked"}
    }

    class FakeResp:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def read(self):
            return json.dumps({
                "movies": [{"id": 1, "movie": {"title": "X", "ids": {"tmdb": "1"}}, "watched_at": "2025-02-01T10:00:00Z"}],
                "shows": [], "deleted_movies": [], "deleted_shows": [],
                "server_time": "2025-02-02T12:00:00Z",
            }).encode("utf-8")

    monkeypatch.setattr(m.urllib.request, "urlopen", lambda req, timeout=30: FakeResp())

    puller = m.SyncPuller()
    puller._run_internal()
    assert kodi_service["settings"]["last_sync_date"] == orig_ts


def test_pull_pauses_mid_sync_on_scan_and_resumes_skipping_processed_ids(kodi_service, monkeypatch):
    """B3: Mid-sync library scan aborts without saving last_sync_date, keeps processed IDs, and post-scan resume skips them."""
    m = kodi_service["mod"]
    orig_ts = kodi_service["settings"]["last_sync_date"]

    scanning = {"active": False}
    monkeypatch.setattr(m.xbmc, "getCondVisibility", lambda cond: scanning["active"], raising=False)

    # Pass 1: Kodi only has Movie A (Movie B is being scraped by Kodi's scanner)
    kodi_movies = [
        {"movieid": 10, "title": "Movie A", "year": 2020, "uniqueid": {"tmdb": "100"}, "playcount": 0, "lastplayed": ""}
    ]
    kodi_service["rpc_responses"]["VideoLibrary.GetMovies"] = lambda p: {"result": {"movies": list(kodi_movies)}}
    kodi_service["rpc_responses"]["VideoLibrary.GetTVShows"] = {"result": {"tvshows": []}}

    set_calls = []

    def _handle_set_movie(params):
        set_calls.append(dict(params))
        # Simulate Kodi starting a video library scan right after Movie A is processed!
        if params.get("movieid") == 10:
            scanning["active"] = True
        return {"result": "OK"}

    kodi_service["rpc_responses"]["VideoLibrary.SetMovieDetails"] = _handle_set_movie

    server_payload = {
        "movies": [
            {"id": 501, "movie": {"title": "Movie A", "year": 2020, "ids": {"tmdb": "100"}}, "watched_at": "2025-02-02T20:00:00Z"},
            {"id": 502, "movie": {"title": "Movie B", "year": 2024, "ids": {"tmdb": "200"}}, "watched_at": "2025-02-01T20:00:00Z"},
        ],
        "shows": [], "deleted_movies": [], "deleted_shows": [],
        "server_time": "2025-02-03T12:00:00Z",
    }

    class FakeResp:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def read(self): return json.dumps(server_payload).encode("utf-8")

    monkeypatch.setattr(m.urllib.request, "urlopen", lambda req, timeout=30: FakeResp())

    puller = m.SyncPuller()
    puller._run_internal()

    # Pass 1 aborted mid-sync: Movie A updated & remembered, last_sync_date NOT advanced
    assert len(set_calls) == 1 and set_calls[0]["movieid"] == 10
    assert ("m", 501) in puller._resumed_processed_ids
    assert ("m", 502) not in puller._resumed_processed_ids
    assert kodi_service["settings"]["last_sync_date"] == orig_ts

    # Pass 2: Scan finishes; Movie B is now in Kodi library; resume runs with force_full_pull=True
    scanning["active"] = False
    kodi_movies[0]["playcount"] = 1
    kodi_movies.append(
        {"movieid": 20, "title": "Movie B", "year": 2024, "uniqueid": {"tmdb": "200"}, "playcount": 0, "lastplayed": ""}
    )
    set_calls.clear()

    puller._run_internal(force_full_pull=True)

    # Movie A (501) was skipped via _resumed_processed_ids, Movie B (502) was marked watched,
    # resume memory cleared, and last_sync_date advanced!
    assert len(set_calls) == 1 and set_calls[0]["movieid"] == 20
    assert puller._resumed_processed_ids == set()
    assert kodi_service["settings"]["last_sync_date"] == "2025-02-03T11:55:00Z"


def test_pull_rewatch_keeps_newest_date_and_idle_skips_catalog(kodi_service, monkeypatch):
    """B4: Multiple watches for same movie keep newest date without clobbering; empty incremental pull skips catalog load."""
    m = kodi_service["mod"]

    kodi_service["rpc_responses"]["VideoLibrary.GetMovies"] = {
        "result": {
            "movies": [
                {"movieid": 1, "title": "Avatar", "year": 2009, "uniqueid": {"tmdb": "19995"}, "playcount": 1, "lastplayed": "2020-01-01 00:00:00"}
            ]
        }
    }
    kodi_service["rpc_responses"]["VideoLibrary.GetTVShows"] = {"result": {"tvshows": []}}
    kodi_service["rpc_responses"]["VideoLibrary.SetMovieDetails"] = {"result": "OK"}

    responses = [
        {
            "movies": [
                {"id": 1, "movie": {"title": "Avatar", "year": 2009, "ids": {"tmdb": "19995"}}, "watched_at": "2024-05-24T00:00:00Z"},
                {"id": 2, "movie": {"title": "Avatar", "year": 2009, "ids": {"tmdb": "19995"}}, "watched_at": "2026-09-16T20:00:00Z"},
            ],
            "shows": [], "deleted_movies": [], "deleted_shows": [],
            "server_time": "2026-09-17T00:00:00Z",
        },
        {
            "movies": [], "shows": [], "deleted_movies": [], "deleted_shows": [],
            "server_time": "2026-09-17T00:15:00Z",
        },
    ]

    class FakeResp:
        def __init__(self, payload):
            self._payload = payload
            self.status = 200
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def read(self): return json.dumps(self._payload).encode("utf-8")

    monkeypatch.setattr(m.urllib.request, "urlopen", lambda req, timeout=30: FakeResp(responses.pop(0)))

    puller = m.SyncPuller()
    puller._run_internal()

    set_calls = [p for method, p in kodi_service["rpc_log"] if method == "VideoLibrary.SetMovieDetails"]
    assert len(set_calls) == 1
    assert set_calls[0]["lastplayed"].startswith("2026-09-16")

    # Second call returns 0 items -> must NOT call VideoLibrary.GetMovies at all
    kodi_service["rpc_log"].clear()
    puller._run_internal()
    assert not any(method == "VideoLibrary.GetMovies" for method, _ in kodi_service["rpc_log"])


def test_queue_discards_404_and_max_attempts_without_blocking_next_item(kodi_service, monkeypatch):
    """B4: Permanent HTTP 404 is discarded so subsequent queued webhooks still succeed; 5xx exceeding MAX_QUEUE_ATTEMPTS is dropped."""
    m = kodi_service["mod"]

    m.enqueue_webhook({"event": "media.scrobble", "Metadata": {"title": "Bad Route"}}, endpoint="/webhook/kodi/obsolete")
    m.enqueue_webhook({"event": "media.scrobble", "Metadata": {"title": "Good Item"}}, endpoint="/webhook/kodi")

    class FakeResp:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def read(self): return b"{}"

    def _urlopen_mixed(req, timeout=10):
        if "/obsolete" in req.full_url:
            raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, io.BytesIO(b""))
        return FakeResp()

    monkeypatch.setattr(m.urllib.request, "urlopen", _urlopen_mixed)
    m.process_queue()

    with m.get_db_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM webhook_queue").fetchone()[0] == 0

    # Simulate an item that already reached MAX_QUEUE_ATTEMPTS - 1 and hits HTTP 500 -> discarded
    m.enqueue_webhook({"event": "media.scrobble", "Metadata": {"title": "Poison"}}, endpoint="/webhook/kodi")
    with m.get_db_connection() as conn:
        conn.execute("UPDATE webhook_queue SET attempts = ?", (m.MAX_QUEUE_ATTEMPTS - 1,))

    def _urlopen_500(req, timeout=10):
        raise urllib.error.HTTPError(req.full_url, 500, "Server Error", {}, io.BytesIO(b""))

    monkeypatch.setattr(m.urllib.request, "urlopen", _urlopen_500)
    m.process_queue()

    with m.get_db_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM webhook_queue").fetchone()[0] == 0

