import asyncio
import datetime
import os
import sqlite3
from types import SimpleNamespace


# =====================================================================
# 1. INSTALLATION / SETUP WIZARD, SETUP GUARD, DB MIGRATIONS & CACHE-BUSTING
# =====================================================================

def test_db_schema_version_and_auto_cache_busting(server_env, monkeypatch):
    """DB migrations set PRAGMA user_version=1 and served HTML injects ?v={app_version} automatically."""
    cfg = server_env["config"]
    db = server_env["db"]
    client = server_env["client"]

    conn = db.get_db_connection()
    ver = conn.execute("PRAGMA user_version").fetchone()[0]
    conn.close()
    assert ver == db.SCHEMA_VERSION

    monkeypatch.setattr(cfg, "get_app_version", lambda: "9.8.7")
    cfg.save_settings({"last_sync_date": "2025-01-01T00:00:00Z"})

    html = client.get("/").text
    assert "/style.css?v=9.8.7" in html
    assert '<script type="module" src="/app.js?v=9.8.7"></script>' in html
    assert "window.APP_VERSION = '9.8.7'" in html

    setup_html = client.get("/setup.html").text
    assert "/setup.css?v=9.8.7" in setup_html

    js_res = client.get("/js/state.js")
    assert js_res.status_code == 200
    assert js_res.headers.get("cache-control") == "no-cache"


def test_setup_guard_blocks_api_until_env_exists(server_env):
    """Before .env is created, setup_guard returns 403 on /api/* except /api/setup* and /api/time."""
    cfg = server_env["config"]
    client = server_env["client"]

    if os.path.exists(cfg.ENV_PATH):
        os.remove(cfg.ENV_PATH)

    assert client.get("/api/history").status_code == 403
    assert client.get("/api/stats").status_code == 403
    assert client.get("/api/time").status_code == 200

    r_ssrf = client.post("/api/setup/test-plex", json={"url": "http://169.254.169.254/latest/meta-data"})
    assert r_ssrf.status_code == 200
    assert r_ssrf.json()["success"] is False

    r_proto = client.post("/api/setup/test-plex", json={"url": "file:///etc/passwd"})
    assert r_proto.status_code == 200
    assert r_proto.json()["success"] is False


def test_setup_wizard_creates_sanitized_env_from_any_cwd_and_blocks_repeat(server_env, monkeypatch, tmp_path):
    """POST /api/setup resolves .env.example via BASE_DIR regardless of cwd, writes sanitized .env, and blocks repeats."""
    cfg = server_env["config"]
    sy = server_env["sync"]
    client = server_env["client"]

    if os.path.exists(cfg.ENV_PATH):
        os.remove(cfg.ENV_PATH)

    # Deliberately run from an unrelated cwd to verify BASE_DIR resolution of .env.example
    monkeypatch.chdir(tmp_path)
    bg_started = []
    monkeypatch.setattr(sy, "start_background_tasks", lambda: bg_started.append(True))

    setup_payload = {
        "plex_url": "http://192.168.1.50:32400",
        "plex_token": "tok_clean\nINJECTED_KEY=evil",
        "plex_client_id": "SPK-wizard-01",
        "has_plex_pass": True,
        "password": "InitialWizardPassword!",
        "tmdb_api_key": "tmdb_wizard_key_123",
        "omdb_api_key": "omdb_wiz_1",
        "mdblist_api_key": "mdb_wiz_1",
        "dashboard_language": "es",
        "sync_language": "es",
        "poster_pref": "show",
        "fanart_pref": "episode",
        "poster_quality": "dynamic",
        "fanart_quality": "w300",
        "auto_update": True,
        "debug": False,
    }

    resp = client.post("/api/setup", json=setup_payload)
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "success"
    assert body["api_token"].startswith("sk_")
    assert "syncpk_session" in resp.cookies
    assert bg_started == [True]
    assert os.path.exists(cfg.ENV_PATH)

    with open(cfg.ENV_PATH, "r", encoding="utf-8") as f:
        env_lines = [line.strip() for line in f.readlines()]
    assert not any(line.startswith("INJECTED_KEY=") for line in env_lines)
    assert any(line == "PLEX_URL=http://192.168.1.50:32400" for line in env_lines)
    assert any(line == 'FANART_QUALITY="w300"' for line in env_lines)

    assert client.get("/api/history").status_code == 200

    resp2 = client.post("/api/setup", json=setup_payload)
    assert resp2.status_code == 200
    assert "error" in resp2.json()


def test_setup_wizard_rejects_invalid_plex_url(server_env):
    cfg = server_env["config"]
    client = server_env["client"]

    if os.path.exists(cfg.ENV_PATH):
        os.remove(cfg.ENV_PATH)

    resp = client.post(
        "/api/setup",
        json={
            "plex_url": "javascript:alert(1)",
            "plex_token": "tok",
            "plex_client_id": "SPK-1",
            "has_plex_pass": False,
            "password": "pwd",
            "tmdb_api_key": "key",
        },
    )
    assert resp.status_code == 200
    assert "error" in resp.json()
    assert not os.path.exists(cfg.ENV_PATH)


def test_setup_api_key_testers_plex_tmdb_omdb_mdblist(server_env, monkeypatch):
    """Setup tester endpoints validate Plex, TMDB, OMDb (HTTPS), and MDBList against upstream responses."""
    rs = server_env["routes_setup"]
    client = server_env["client"]
    headers = server_env["auth_headers"]

    seen_urls = []

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url, headers=None, timeout=None):
            seen_urls.append(url)
            if "/identity" in url:
                return SimpleNamespace(status_code=200)
            if "api.themoviedb.org/3/authentication" in url:
                return SimpleNamespace(status_code=200 if "good_tmdb" in url else 401)
            if "https://www.omdbapi.com/" in url:
                ok = "good_omdb" in url
                return SimpleNamespace(status_code=200, json=lambda: {"Response": "True" if ok else "False", "Error": "Invalid API key!"})
            if "https://mdblist.com/api/" in url:
                ok = "good_mdb" in url
                return SimpleNamespace(status_code=200, json=lambda: {"title": "GoT"} if ok else {"response": False, "error": "Invalid key"})
            return SimpleNamespace(status_code=404)

    monkeypatch.setattr(rs.httpx, "AsyncClient", FakeAsyncClient)

    assert client.post("/api/setup/test-plex", headers=headers, json={"url": "http://192.168.1.10:32400"}).json()["success"] is True
    assert client.post("/api/setup/test-tmdb", headers=headers, json={"api_key": "good_tmdb"}).json()["success"] is True
    assert client.post("/api/setup/test-tmdb", headers=headers, json={"api_key": "bad_key"}).json()["success"] is False
    assert client.post("/api/setup/test-omdb", headers=headers, json={"api_key": "good_omdb"}).json()["success"] is True
    assert client.post("/api/setup/test-omdb", headers=headers, json={"api_key": "bad_omdb"}).json()["success"] is False
    assert client.post("/api/setup/test-mdblist", headers=headers, json={"api_key": "good_mdb"}).json()["success"] is True
    assert client.post("/api/setup/test-mdblist", headers=headers, json={"api_key": "bad_mdb"}).json()["success"] is False
    assert any(u.startswith("https://www.omdbapi.com/") for u in seen_urls)


# =====================================================================
# 2. TMDB SCRAPING & ARTWORK DOWNLOAD
# =====================================================================

class _FakeTmdbAsyncClient:
    def __init__(self, requested_urls):
        self.requested_urls = requested_urls

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def get(self, url, headers=None, timeout=None):
        self.requested_urls.append(url)
        if "image.tmdb.org/t/p/" in url:
            return SimpleNamespace(status_code=200, content=b"\xff\xd8\xff\xe0FAKEJPEG:" + url.encode(), headers={})

        lang = "en" if "language=en" in url else "es"
        if "/3/movie/27205" in url:
            return SimpleNamespace(
                status_code=200,
                json=lambda: {
                    "title": "Inception" if lang == "en" else "Origen",
                    "poster_path": f"/poster_27205_{lang}.jpg",
                    "backdrop_path": f"/backdrop_27205_{lang}.jpg",
                },
                headers={},
            )
        if "/3/tv/1396/season/1/episode/1" in url:
            return SimpleNamespace(
                status_code=200,
                json=lambda: {
                    "name": "Pilot" if lang == "en" else "Principio del fin",
                    "still_path": f"/still_1396_s1e1_{lang}.jpg",
                },
                headers={},
            )
        if "/3/tv/1396/season/1" in url:
            return SimpleNamespace(
                status_code=200,
                json=lambda: {"poster_path": f"/season_poster_1396_s1_{lang}.jpg"},
                headers={},
            )
        if "/3/tv/1396" in url:
            return SimpleNamespace(
                status_code=200,
                json=lambda: {
                    "name": "Breaking Bad" if lang == "en" else "Breaking Bad ES",
                    "poster_path": f"/show_poster_1396_{lang}.jpg",
                    "backdrop_path": f"/show_backdrop_1396_{lang}.jpg",
                },
                headers={},
            )
        return SimpleNamespace(status_code=404, headers={})


def test_tmdb_artwork_download_movie_saves_poster_fanart_and_title(server_env, monkeypatch):
    cfg = server_env["config"]
    md = server_env["metadata"]
    monkeypatch.setenv("SYNC_LANGUAGE", "es")
    monkeypatch.setenv("POSTER_QUALITY", "w185")
    monkeypatch.setenv("FANART_QUALITY", "w300")

    requested = []
    fake_client = _FakeTmdbAsyncClient(requested)

    res = asyncio.run(md.download_artwork_async(fake_client, "movie", "27205", None, None, None, "Inception", None))

    assert res["title"] == "Origen"
    assert res["poster_path"] == "movie_27205_es_w185.jpg"
    assert res["fanart_path"] == "movie_27205_es_w300.jpg"

    poster_file = os.path.join(cfg.CACHE_PATH, "posters", res["poster_path"])
    fanart_file = os.path.join(cfg.CACHE_PATH, "fanarts", res["fanart_path"])
    assert os.path.exists(poster_file) and os.path.getsize(poster_file) > 0
    assert os.path.exists(fanart_file) and os.path.getsize(fanart_file) > 0
    assert any("https://image.tmdb.org/t/p/w185/poster_27205_es.jpg" == u for u in requested)
    assert any("https://image.tmdb.org/t/p/w300/backdrop_27205_es.jpg" == u for u in requested)


def test_tmdb_artwork_download_episode_show_vs_season_and_episode_vs_show(server_env, monkeypatch):
    cfg = server_env["config"]
    md = server_env["metadata"]
    monkeypatch.setenv("SYNC_LANGUAGE", "es")
    monkeypatch.setenv("POSTER_QUALITY", "w185")
    monkeypatch.setenv("FANART_QUALITY", "w300")

    monkeypatch.setenv("POSTER_PREF", "show")
    monkeypatch.setenv("FANART_PREF", "episode")
    req_a = []
    res_a = asyncio.run(
        md.download_artwork_async(_FakeTmdbAsyncClient(req_a), "episode", None, "1396", 1, 1, "Pilot", "Breaking Bad")
    )
    assert res_a["title"] == "Principio del fin"
    assert res_a["show_title"] == "Breaking Bad ES"
    assert res_a["poster_path"] == "show_1396_poster_show_es_w185.jpg"
    assert res_a["fanart_path"] == "show_1396_s1e1_fanart_episode_es_w300.jpg"
    assert any("/show_poster_1396_es.jpg" in u for u in req_a)
    assert any("/still_1396_s1e1_es.jpg" in u for u in req_a)

    monkeypatch.setenv("POSTER_PREF", "season")
    monkeypatch.setenv("FANART_PREF", "show")
    req_b = []
    res_b = asyncio.run(
        md.download_artwork_async(_FakeTmdbAsyncClient(req_b), "episode", None, "1396", 1, 1, "Pilot", "Breaking Bad")
    )
    assert res_b["poster_path"] == "show_1396_s1_poster_season_es_w185.jpg"
    assert res_b["fanart_path"] == "show_1396_fanart_show_es_w300.jpg"
    assert any("/season_poster_1396_s1_es.jpg" in u for u in req_b)
    assert any("/show_backdrop_1396_es.jpg" in u for u in req_b)
    assert os.path.exists(os.path.join(cfg.CACHE_PATH, "posters", res_b["poster_path"]))
    assert os.path.exists(os.path.join(cfg.CACHE_PATH, "fanarts", res_b["fanart_path"]))


def test_tmdb_episode_artwork_falls_back_to_show_when_season_or_episode_404(server_env, monkeypatch):
    """When TMDB returns 404 for a season or episode, poster and fanart gracefully fall back to show artwork."""
    cfg = server_env["config"]
    md = server_env["metadata"]
    monkeypatch.setenv("SYNC_LANGUAGE", "es")
    monkeypatch.setenv("POSTER_QUALITY", "w185")
    monkeypatch.setenv("FANART_QUALITY", "w300")
    monkeypatch.setenv("POSTER_PREF", "season")
    monkeypatch.setenv("FANART_PREF", "episode")

    requested = []

    class _Season404Client:
        async def get(self, url, headers=None, timeout=None):
            requested.append(url)
            if "/season/2/episode/1" in url or "/season/2?" in url:
                return SimpleNamespace(status_code=404, json=lambda: {})
            if "/tv/72844?" in url:
                return SimpleNamespace(
                    status_code=200,
                    json=lambda: {
                        "name": "La maldición de Hill House",
                        "poster_path": "/hill_house_show_poster.jpg",
                        "backdrop_path": "/hill_house_show_backdrop.jpg",
                    },
                )
            if "image.tmdb.org" in url:
                return SimpleNamespace(status_code=200, content=b"\xff\xd8\xff\xe0FAKEJPG")
            return SimpleNamespace(status_code=404, json=lambda: {})

    res = asyncio.run(
        md.download_artwork_async(
            _Season404Client(), "episode", None, "72844", 2, 1, "El mejor de los lugares", "La maldición de Hill House"
        )
    )
    assert res["poster_path"] == "show_72844_s2_poster_season_es_w185.jpg"
    assert res["fanart_path"] == "show_72844_s2e1_fanart_episode_es_w300.jpg"
    assert any("/hill_house_show_poster.jpg" in u for u in requested)
    assert any("/hill_house_show_backdrop.jpg" in u for u in requested)
    assert os.path.exists(os.path.join(cfg.CACHE_PATH, "posters", res["poster_path"]))
    assert os.path.exists(os.path.join(cfg.CACHE_PATH, "fanarts", res["fanart_path"]))


def test_artwork_dynamic_and_fixed_sizes(server_env, monkeypatch):
    md = server_env["metadata"]

    monkeypatch.setenv("POSTER_QUALITY", "dynamic")
    monkeypatch.setenv("FANART_QUALITY", "dynamic")
    monkeypatch.setenv("UI_POSTER_W", "108")
    monkeypatch.setenv("UI_FANART_W", "288")
    assert md._get_artwork_sizes("show", "episode", is_episode=True) == ("w154", "w300")
    assert md._get_artwork_sizes("show", "show", is_episode=False) == ("w154", "w300")

    monkeypatch.setenv("UI_FANART_W", "600")
    assert md._get_artwork_sizes("show", "episode", is_episode=True) == ("w154", "original")
    assert md._get_artwork_sizes("show", "show", is_episode=False) == ("w154", "w780")

    monkeypatch.setenv("POSTER_QUALITY", "w500")
    monkeypatch.setenv("FANART_QUALITY", "w300")
    assert md._get_artwork_sizes("show", "episode", is_episode=True) == ("w500", "w300")


# =====================================================================
# 3. SCRAPER CHANGE (clear_cache + force_rescan) & REFRESH METADATA
# =====================================================================

def test_change_scraper_clears_old_cache_and_redownloads_in_new_language(server_env, monkeypatch):
    """Changing scraper settings with force_rescan+clear_cache deletes old artwork and downloads new ones."""
    cfg = server_env["config"]
    db = server_env["db"]
    md = server_env["metadata"]
    rc = server_env["routes_config"]
    client = server_env["client"]
    headers = server_env["auth_headers"]

    old_p = os.path.join(cfg.CACHE_PATH, "posters", "movie_27205_es_w185.jpg")
    old_f = os.path.join(cfg.CACHE_PATH, "fanarts", "movie_27205_es_w300.jpg")
    with open(old_p, "wb") as f:
        f.write(b"old_spanish_poster")
    with open(old_f, "wb") as f:
        f.write(b"old_spanish_fanart")

    conn = db.get_db_connection()
    try:
        conn.execute(
            """INSERT INTO watch_history
               (origin, media_type, title, tmdb_id, watched_at, created_at, poster_path, fanart_path)
               VALUES ('plex', 'movie', 'Origen', '27205', '2024-01-01T20:00:00Z', '2024-01-01T20:00:00Z',
                       'movie_27205_es_w185.jpg', 'movie_27205_es_w300.jpg')"""
        )
        conn.execute(
            """INSERT INTO watch_history
               (origin, media_type, title, show_title, season, episode, show_tmdb_id, watched_at, created_at)
               VALUES ('plex', 'episode', 'Principio del fin', 'Breaking Bad ES', 1, 1, '1396',
                       '2024-01-02T20:00:00Z', '2024-01-02T20:00:00Z')"""
        )
        conn.commit()
    finally:
        conn.close()

    monkeypatch.setattr(rc, "_check_plex_pass_sync", lambda *a, **kw: None)
    requested = []
    monkeypatch.setattr(md.httpx, "AsyncClient", lambda *a, **kw: _FakeTmdbAsyncClient(requested))

    scheduled = []

    def _capture_task(coro):
        scheduled.append(True)
        coro.close()
        return None

    monkeypatch.setattr(rc.asyncio, "create_task", _capture_task)

    resp = client.post(
        "/api/config",
        headers=headers,
        json={
            "plex_url": "http://plex.test.local:32400",
            "plex_token": "plex_secret_token_999",
            "tmdb_api_key": "tmdb_secret_key_888",
            "plex_client_id": "SPK-test-client",
            "sync_language": "en",
            "dashboard_language": "en",
            "poster_pref": "season",
            "fanart_pref": "show",
            "poster_quality": "w342",
            "fanart_quality": "w780",
            "force_rescan": True,
            "clear_cache": True,
            "auto_update": True,
            "notify_updates": True,
            "debug_mode": False,
        },
    )
    assert resp.status_code == 200
    assert resp.json()["rescan_started"] is True
    assert scheduled == [True]

    assert not os.path.exists(old_p)
    assert not os.path.exists(old_f)

    asyncio.run(md.execute_full_rescan("en", cfg.TMDB_API_KEY, "season", "show"))

    conn = db.get_db_connection()
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute("SELECT * FROM watch_history ORDER BY id ASC").fetchall()]
    conn.close()

    mov, ep = rows[0], rows[1]
    assert mov["title"] == "Inception"
    assert mov["poster_path"] == "movie_27205_en_w342.jpg"
    assert mov["fanart_path"] == "movie_27205_en_w780.jpg"
    assert os.path.exists(os.path.join(cfg.CACHE_PATH, "posters", mov["poster_path"]))
    assert os.path.exists(os.path.join(cfg.CACHE_PATH, "fanarts", mov["fanart_path"]))

    assert ep["title"] == "Pilot"
    assert ep["show_title"] == "Breaking Bad"
    assert ep["poster_path"] == "show_1396_s1_poster_season_en_w342.jpg"
    assert ep["fanart_path"] == "show_1396_fanart_show_en_w780.jpg"
    assert os.path.exists(os.path.join(cfg.CACHE_PATH, "posters", ep["poster_path"]))
    assert os.path.exists(os.path.join(cfg.CACHE_PATH, "fanarts", ep["fanart_path"]))


def test_refresh_metadata_scopes_item_series_day_days(server_env, monkeypatch):
    """POST /api/history/refresh_metadata updates the exact subset for item, series, day, and recent days."""
    db = server_env["db"]
    md = server_env["metadata"]
    client = server_env["client"]
    headers = server_env["auth_headers"]

    today_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT12:00:00Z")
    conn = db.get_db_connection()
    try:
        cur = conn.cursor()
        cur.execute(
            """INSERT INTO watch_history (origin, media_type, title, tmdb_id, watched_at, created_at)
               VALUES ('plex', 'movie', 'Old M1', '27205', '2023-05-01T10:00:00Z', '2023-05-01T10:00:00Z')"""
        )
        m1_id = cur.lastrowid
        cur.execute(
            """INSERT INTO watch_history (origin, media_type, title, show_title, season, episode, show_tmdb_id, watched_at, created_at)
               VALUES ('plex', 'episode', 'Old E1', 'Old Show', 1, 1, '1396', '2023-05-01T15:00:00Z', '2023-05-01T15:00:00Z')"""
        )
        e1_id = cur.lastrowid
        cur.execute(
            """INSERT INTO watch_history (origin, media_type, title, show_title, season, episode, show_tmdb_id, watched_at, created_at)
               VALUES ('plex', 'episode', 'Old E2', 'Old Show', 1, 2, '1396', ?, ?)""",
            (today_iso, today_iso),
        )
        e2_id = cur.lastrowid
        conn.commit()
    finally:
        conn.close()

    async def _fake_dl(client, media_type, tmdb_id, show_tmdb_id, season, episode, title, show_title):
        return {
            "title": f"Refreshed {title}",
            "show_title": "Refreshed Show" if media_type == "episode" else None,
            "poster_path": "ref_p.jpg",
            "fanart_path": "ref_f.jpg",
        }

    monkeypatch.setattr(md, "download_artwork_async", _fake_dl)

    assert client.post("/api/history/refresh_metadata", headers=headers, json={"id": m1_id, "scope": "item"}).json()["updated"] == 1
    assert client.post("/api/history/refresh_metadata", headers=headers, json={"id": e1_id, "scope": "series"}).json()["updated"] == 2
    assert client.post("/api/history/refresh_metadata", headers=headers, json={"id": m1_id, "scope": "day"}).json()["updated"] == 2
    assert client.post("/api/history/refresh_metadata", headers=headers, json={"id": e2_id, "scope": "days", "days": 3}).json()["updated"] == 1


def test_media_details_parallel_ram_cache_and_progressive_ratings(server_env, monkeypatch):
    """Episode -> Show -> Seasons shares RAM cache, include_ratings=false skips external APIs, and /api/media/ratings caches OMDb+MDBList."""
    cfg = server_env["config"]
    md = server_env["metadata"]
    client = server_env["client"]
    headers = server_env["auth_headers"]

    monkeypatch.setattr(cfg, "OMDB_API_KEY", "fake_omdb")
    monkeypatch.setattr(cfg, "MDBLIST_API_KEY", "fake_mdb")

    tmdb_calls = []
    ratings_calls = []

    def _fake_tmdb_get(url, **kwargs):
        tmdb_calls.append(url)
        if "/season/1/episode/1" in url:
            return SimpleNamespace(
                status_code=200,
                json=lambda: {
                    "name": "Pilot",
                    "overview": "First ep",
                    "air_date": "2008-01-20",
                    "runtime": 58,
                    "vote_average": 8.3,
                    "vote_count": 300,
                    "still_path": "/still1.jpg",
                    "external_ids": {"imdb_id": "tt0959621"},
                    "credits": {"cast": [], "crew": []},
                    "guest_stars": [],
                },
            )
        if "/tv/1396" in url:
            return SimpleNamespace(
                status_code=200,
                json=lambda: {
                    "name": "Breaking Bad",
                    "first_air_date": "2008-01-20",
                    "overview": "Chemistry teacher",
                    "status": "Ended",
                    "poster_path": "/bb.jpg",
                    "backdrop_path": "/bb_bg.jpg",
                    "vote_average": 8.9,
                    "vote_count": 12000,
                    "genres": [{"name": "Drama"}],
                    "external_ids": {"imdb_id": "tt0903747"},
                    "content_ratings": {"results": [{"iso_3166_1": "ES", "rating": "16"}]},
                    "credits": {"cast": []},
                    "created_by": [{"name": "Vince Gilligan"}],
                    "number_of_seasons": 5,
                    "number_of_episodes": 62,
                    "seasons": [{"season_number": 1, "name": "Season 1", "episode_count": 7, "poster_path": "/s1.jpg", "vote_average": 8.2}],
                },
            )
        return SimpleNamespace(status_code=404, json=lambda: {})

    def _fake_requests_get(url, **kwargs):
        ratings_calls.append(url)
        if "omdbapi.com" in url:
            return SimpleNamespace(
                status_code=200,
                json=lambda: {"Response": "True", "imdbRating": "9.0", "imdbVotes": "42,000", "Ratings": []},
            )
        if "mdblist.com" in url:
            return SimpleNamespace(
                status_code=200,
                json=lambda: {"ratings": [{"source": "tomatoes", "value": 96}, {"source": "metacritic", "value": 87}]},
            )
        return SimpleNamespace(status_code=404, json=lambda: {})

    monkeypatch.setattr(md, "tmdb_get", _fake_tmdb_get)
    monkeypatch.setattr(md.requests, "get", _fake_requests_get)

    # 1. Progressive episode fetch: fetches episode + show in parallel, skips OMDb/MDBList
    r_ep = client.get("/api/media/episode_details?show_tmdb_id=1396&season=1&episode=1&include_ratings=false", headers=headers)
    assert r_ep.status_code == 200
    ep_data = r_ep.json()
    assert ep_data["show_name"] == "Breaking Bad"
    assert ep_data["ep_imdb_id"] == "tt0959621"
    assert ep_data["show_imdb_id"] == "tt0903747"
    assert ep_data["has_external_ratings_provider"] is True
    assert ep_data["ratings"] == {}
    assert len(tmdb_calls) == 2
    assert len(ratings_calls) == 0

    # 2. Navigating to Show View and Show Seasons hits RAM cache -> 0 new TMDB calls!
    r_show = client.get("/api/media/details_live?media_type=tv&tmdb_id=1396&include_ratings=false", headers=headers)
    r_seasons = client.get("/api/media/show_seasons?show_tmdb_id=1396", headers=headers)
    assert r_show.status_code == 200 and r_show.json()["title"] == "Breaking Bad"
    assert r_seasons.status_code == 200 and len(r_seasons.json()["seasons"]) == 1
    assert len(tmdb_calls) == 2

    # 3. Progressive ratings endpoint fetches OMDb + MDBList in parallel & merges them
    r_rat1 = client.get(
        "/api/media/ratings?media_type=episode&show_tmdb_id=1396&season=1&episode=1&ep_imdb_id=tt0959621&show_imdb_id=tt0903747",
        headers=headers,
    )
    assert r_rat1.status_code == 200
    rat = r_rat1.json()["ratings"]
    assert rat["imdb"]["score"] == "9.0"
    assert rat["rotten_tomatoes"] == "96%"
    assert rat["metacritic"] == "87%"
    assert len(ratings_calls) == 2

    # 4. Calling /api/media/ratings again hits RAM ratings_cache -> 0 new external calls!
    r_rat2 = client.get(
        "/api/media/ratings?media_type=episode&show_tmdb_id=1396&season=1&episode=1&ep_imdb_id=tt0959621&show_imdb_id=tt0903747",
        headers=headers,
    )
    assert r_rat2.status_code == 200 and r_rat2.json()["ratings"] == rat
    assert len(ratings_calls) == 2
