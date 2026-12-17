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
