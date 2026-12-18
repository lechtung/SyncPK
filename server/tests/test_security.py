import base64
import os


def test_protected_endpoints_require_auth(server_env):
    client = server_env["client"]

    assert client.get("/api/history").status_code == 401
    assert client.get("/api/config").status_code == 401
    assert client.post("/webhook/kodi", json={"event": "media.scrobble", "Metadata": {}}).status_code == 401
    assert client.post("/webhook/kodi?token=wrong_token", json={"event": "media.scrobble", "Metadata": {}}).status_code == 401


def test_login_sets_httponly_cookie_and_grants_access(server_env):
    client = server_env["client"]

    resp = client.post("/api/login", json={"password": server_env["password"]})
    assert resp.status_code == 200
    assert resp.json()["success"] is True
    assert "syncpk_session" in resp.cookies

    set_cookie = resp.headers.get("set-cookie", "").lower()
    assert "httponly" in set_cookie
    assert "samesite=lax" in set_cookie

    # Cookie grants access to protected API
    hist = client.get("/api/history")
    assert hist.status_code == 200


def test_login_rate_limit_cannot_be_bypassed_with_fake_xff(server_env):
    """When TRUST_PROXY=false, rotating X-Forwarded-For must NOT bypass the 5-attempt limit."""
    cfg = server_env["config"]
    client = server_env["client"]
    cfg.TRUST_PROXY = False

    for i in range(5):
        r = client.post(
            "/api/login",
            json={"password": "wrong-password"},
            headers={"X-Forwarded-For": f"10.0.0.{i + 1}"},
        )
        assert r.status_code == 401

    r6 = client.post(
        "/api/login",
        json={"password": "wrong-password"},
        headers={"X-Forwarded-For": "10.0.0.99"},
    )
    assert r6.status_code == 429


def test_login_rate_limit_uses_xff_when_trust_proxy_true(server_env):
    cfg = server_env["config"]
    client = server_env["client"]
    cfg.TRUST_PROXY = True

    for _ in range(5):
        r = client.post(
            "/api/login",
            json={"password": "wrong-password"},
            headers={"X-Forwarded-For": "203.0.113.10"},
        )
        assert r.status_code == 401

    # Same IP is blocked
    assert client.post(
        "/api/login",
        json={"password": "wrong-password"},
        headers={"X-Forwarded-For": "203.0.113.10"},
    ).status_code == 429

    # Different real client IP behind trusted proxy is NOT blocked
    assert client.post(
        "/api/login",
        json={"password": "wrong-password"},
        headers={"X-Forwarded-For": "203.0.113.20"},
    ).status_code == 401


def test_basic_auth_rate_limit(server_env):
    client = server_env["client"]
    bad_b64 = base64.b64encode(b"user:invalid_token").decode()
    bad_headers = {"Authorization": f"Basic {bad_b64}"}

    for _ in range(20):
        r = client.get("/api/history", headers=bad_headers)
        assert r.status_code == 401

    r21 = client.get("/api/history", headers=bad_headers)
    assert r21.status_code == 429


def test_cache_allowlist_and_path_traversal_blocked(server_env):
    cfg = server_env["config"]
    client = server_env["client"]
    headers = server_env["auth_headers"]

    # Create a valid cached poster
    valid_poster = os.path.join(cfg.CACHE_PATH, "posters", "movie_1.jpg")
    with open(valid_poster, "wb") as f:
        f.write(b"\xff\xd8\xff\xe0test")

    # Unauthenticated cache access is rejected
    assert client.get("/cache/posters/movie_1.jpg").status_code == 401

    # Valid folder + file succeeds with auth
    assert client.get("/cache/posters/movie_1.jpg", headers=headers).status_code == 200

    # Disallowed folder rejected with 404
    assert client.get("/cache/other/movie_1.jpg", headers=headers).status_code == 404

    # Path traversal to .env blocked (never 200)
    r_trav = client.get("/cache/posters/..%2F..%2F.env", headers=headers)
    assert r_trav.status_code in (403, 404)
    assert "PLEX_TOKEN" not in r_trav.text


def test_sanitize_log_masks_all_secrets(server_env):
    cfg = server_env["config"]
    raw = (
        f"GET https://api.themoviedb.org/3/movie/1?api_key={cfg.TMDB_API_KEY} "
        f"https://www.omdbapi.com/?apikey={cfg.OMDB_API_KEY} "
        f"mdb={cfg.MDBLIST_API_KEY} X-Plex-Token={cfg.PLEX_TOKEN} "
        f"WEB_HASH=deadbeef1234 WEB_PASSWORD=mysecret"
    )
    cleaned = cfg.sanitize_log(raw)
    assert cfg.TMDB_API_KEY not in cleaned
    assert cfg.OMDB_API_KEY not in cleaned
    assert cfg.MDBLIST_API_KEY not in cleaned
    assert cfg.PLEX_TOKEN not in cleaned
    assert "deadbeef1234" not in cleaned
    assert "mysecret" not in cleaned


def test_save_config_rejects_invalid_plex_url(server_env):
    client = server_env["client"]
    headers = server_env["auth_headers"]

    resp = client.post(
        "/api/config",
        headers=headers,
        json={
            "plex_url": "ftp://evil.local/path",
            "plex_token": "tok",
            "tmdb_api_key": "key",
            "plex_client_id": "SPK-test-client",
            "sync_language": "es",
            "dashboard_language": "es",
            "poster_pref": "show",
            "fanart_pref": "episode",
            "poster_quality": "dynamic",
            "fanart_quality": "dynamic",
            "auto_update": True,
            "notify_updates": True,
            "debug_mode": False,
        },
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "error"


def test_basic_auth_rate_limit_is_per_ip_when_trust_proxy_true(server_env):
    """Basic Auth brute-force limit must isolate failures per IP and clear on valid auth."""
    cfg = server_env["config"]
    client = server_env["client"]
    cfg.TRUST_PROXY = True

    bad_b64 = base64.b64encode(b"user:wrong_token").decode()
    for _ in range(20):
        r = client.get(
            "/api/history",
            headers={"Authorization": f"Basic {bad_b64}", "X-Forwarded-For": "203.0.113.50"},
        )
        assert r.status_code == 401

    # Attacker IP is rate-limited
    assert client.get(
        "/api/history",
        headers={"Authorization": f"Basic {bad_b64}", "X-Forwarded-For": "203.0.113.50"},
    ).status_code == 429

    # Different client IP is NOT affected by attacker's failures
    assert client.get(
        "/api/history",
        headers={"Authorization": f"Basic {bad_b64}", "X-Forwarded-For": "203.0.113.51"},
    ).status_code == 401

    # Valid auth on second IP succeeds and clears its failure counter
    good_headers = dict(server_env["auth_headers"])
    good_headers["X-Forwarded-For"] = "203.0.113.51"
    assert client.get("/api/history", headers=good_headers).status_code == 200


def test_masked_secrets_work_in_setup_tests_and_short_keys_preserved(server_env, monkeypatch):
    """Masked keys ('***' and 'abcdef...1234') work in setup test endpoints and preserve short keys on save."""
    from types import SimpleNamespace
    import routes.setup as routes_setup

    cfg = server_env["config"]
    rc = server_env["routes_config"]
    client = server_env["client"]
    headers = server_env["auth_headers"]

    # Save a short OMDb key (<= 10 chars) to .env and verify unified masking + preservation
    monkeypatch.setattr(rc, "_check_plex_pass_sync", lambda *a, **kw: None)
    with open(cfg.ENV_PATH, "r", encoding="utf-8") as f:
        env_txt = f.read()
    env_txt = env_txt.replace("OMDB_API_KEY=omdb_secret_key_777", "OMDB_API_KEY=short88")
    with open(cfg.ENV_PATH, "w", encoding="utf-8", newline="\n") as f:
        f.write(env_txt)
    cfg.reload_settings()
    assert cfg.OMDB_API_KEY == "short88"

    cfg_resp = client.get("/api/config", headers=headers).json()
    assert cfg_resp["omdb_api_key"] == "***"
    assert "..." in cfg_resp["tmdb_api_key"]
    assert cfg.TMDB_API_KEY not in cfg_resp["tmdb_api_key"]

    seen_urls = []

    class FakeAsyncClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            pass

        async def get(self, url, **kw):
            seen_urls.append(url)
            if "omdbapi.com" in url:
                return SimpleNamespace(status_code=200, json=lambda: {"Response": "True", "Title": "Test"})
            if "mdblist.com" in url:
                return SimpleNamespace(status_code=200, json=lambda: {"title": "Test"})
            return SimpleNamespace(status_code=200, json=lambda: {"success": True})

    monkeypatch.setattr(routes_setup.httpx, "AsyncClient", FakeAsyncClient)

    r_tmdb = client.post("/api/setup/test-tmdb", headers=headers, json={"api_key": cfg_resp["tmdb_api_key"]})
    assert r_tmdb.status_code == 200 and r_tmdb.json()["success"] is True
    assert any(cfg.TMDB_API_KEY in u for u in seen_urls)

    r_omdb = client.post("/api/setup/test-omdb", headers=headers, json={"api_key": "***"})
    assert r_omdb.status_code == 200 and r_omdb.json()["success"] is True
    assert any("apikey=short88" in u for u in seen_urls)

    r_mdb = client.post("/api/setup/test-mdblist", headers=headers, json={"api_key": cfg_resp["mdblist_api_key"]})
    assert r_mdb.status_code == 200 and r_mdb.json()["success"] is True
    assert any(cfg.MDBLIST_API_KEY in u for u in seen_urls)

    # Saving config with "***" preserves the short key rather than overwriting it with literal "***"
    save_resp = client.post(
        "/api/config",
        headers=headers,
        json={
            "plex_url": "http://plex.test.local:32400",
            "plex_token": cfg_resp["plex_token"],
            "tmdb_api_key": cfg_resp["tmdb_api_key"],
            "omdb_api_key": "***",
            "mdblist_api_key": cfg_resp["mdblist_api_key"],
            "plex_client_id": "SPK-test-client",
            "sync_language": "es",
            "dashboard_language": "es",
            "poster_pref": "show",
            "fanart_pref": "episode",
            "poster_quality": "dynamic",
            "fanart_quality": "dynamic",
            "auto_update": True,
            "notify_updates": True,
            "debug_mode": False,
        },
    )
    assert save_resp.status_code == 200 and save_resp.json()["status"] == "success"
    assert cfg.OMDB_API_KEY == "short88"


def test_password_change_refreshes_session_cookie(server_env, monkeypatch):
    """Changing master_password in /api/config must issue a fresh session cookie so the browser stays logged in."""
    rc = server_env["routes_config"]
    client = server_env["client"]
    monkeypatch.setattr(rc, "_check_plex_pass_sync", lambda *a, **kw: None)

    r_login = client.post("/api/login", json={"password": server_env["password"]})
    assert r_login.status_code == 200
    old_cookie = r_login.cookies.get("syncpk_session")
    assert old_cookie

    r_save = client.post(
        "/api/config",
        json={
            "plex_url": "http://plex.test.local:32400",
            "plex_token": "***",
            "tmdb_api_key": "***",
            "plex_client_id": "SPK-test-client",
            "sync_language": "es",
            "dashboard_language": "es",
            "master_password": "FreshSessionPassword99!",
            "poster_pref": "show",
            "fanart_pref": "episode",
            "poster_quality": "dynamic",
            "fanart_quality": "dynamic",
            "auto_update": True,
            "notify_updates": True,
            "debug_mode": False,
        },
    )
    assert r_save.status_code == 200
    assert r_save.json()["status"] == "success"
    new_cookie = r_save.cookies.get("syncpk_session")
    assert new_cookie and new_cookie != old_cookie

    # Current browser session (with refreshed cookie) keeps working without re-login
    assert client.get("/api/history").status_code == 200

    # Old cookie is now invalid
    client.cookies.clear()
    client.cookies.set("syncpk_session", old_cookie)
    assert client.get("/api/history").status_code == 401
