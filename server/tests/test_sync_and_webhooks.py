import datetime
import json
import os
import sqlite3
from types import SimpleNamespace


def _db_rows(db_mod):
    conn = db_mod.get_db_connection()
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM watch_history ORDER BY id ASC").fetchall()]
    finally:
        conn.close()


def _deleted_rows(db_mod):
    conn = db_mod.get_db_connection()
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM deleted_history ORDER BY id ASC").fetchall()]
    finally:
        conn.close()


def test_kodi_live_today_inserts_and_scrobbles_without_surgery(server_env, monkeypatch):
    db = server_env["db"]
    px = server_env["plex"]
    sy = server_env["sync"]
    client = server_env["client"]
    token = server_env["token"]

    scrobbled_keys = []
    surgery_calls = []

    monkeypatch.setattr(
        px, "match_movie",
        lambda *a, **kw: {
            "ratingKey": "rk_101", "guid": "plex://movie/abc101",
            "title": "Inception", "year": 2010, "viewCount": 0, "duration": 8880000
        }
    )
    monkeypatch.setattr(px, "get_plex_items_map", lambda *a, **kw: ([], []))
    monkeypatch.setattr(
        sy.requests, "get",
        lambda url, **kw: (
            scrobbled_keys.append(url),
            SimpleNamespace(status_code=200, text="OK", json=lambda: {"MediaContainer": {"Directory": []}}),
        )[1]
    )
    monkeypatch.setattr(
        sy, "_enqueue_kodi_plex_surgery",
        lambda *a, **kw: surgery_calls.append((a, kw))
    )

    today_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT12:00:00Z")
    payload = {
        "event": "media.scrobble",
        "Metadata": {
            "type": "movie",
            "title": "Inception",
            "year": 2010,
            "kodi_id": "10",
            "unique_ids": {"tmdb": "27205", "imdb": "tt1375666"},
            "watched_at": today_utc,
            "duration": 8880,
        },
    }

    resp = client.post(f"/webhook/kodi?token={token}", json=payload)
    assert resp.status_code == 200

    rows = _db_rows(db)
    assert len(rows) == 1
    assert rows[0]["title"] == "Inception"
    assert rows[0]["tmdb_id"] == "27205"
    assert rows[0]["imdb_id"] == "tt1375666"
    assert rows[0]["duration"] == 148
    assert any("key=rk_101" in u for u in scrobbled_keys)
    assert surgery_calls == []


def test_kodi_historical_date_enqueues_plex_date_surgery(server_env, monkeypatch):
    db = server_env["db"]
    px = server_env["plex"]
    sy = server_env["sync"]
    client = server_env["client"]
    token = server_env["token"]

    scrobbled_keys = []
    surgery_calls = []

    monkeypatch.setattr(px, "get_plex_items_map", lambda *a, **kw: ([], []))
    monkeypatch.setattr(
        px, "match_movie",
        lambda *a, **kw: {
            "ratingKey": "rk_202", "guid": "plex://movie/abc202",
            "title": "Interstellar", "year": 2014, "viewCount": 0, "duration": 10140000
        }
    )
    monkeypatch.setattr(
        sy.requests, "get",
        lambda url, **kw: (
            scrobbled_keys.append(url),
            SimpleNamespace(status_code=200, text="OK", json=lambda: {"MediaContainer": {"Directory": []}}),
        )[1]
    )
    monkeypatch.setattr(
        sy, "_enqueue_kodi_plex_surgery",
        lambda title, watched_at, plex_guid, plex_rating_key, is_rewatch=False: surgery_calls.append(
            {"title": title, "watched_at": watched_at, "plex_guid": plex_guid, "rk": plex_rating_key, "rewatch": is_rewatch}
        )
    )

    hist_date = "2023-05-10T20:30:00Z"
    payload = [{
        "event": "media.scrobble",
        "Metadata": {
            "type": "movie",
            "title": "Interstellar",
            "year": 2014,
            "kodi_id": "22",
            "unique_ids": {"tmdb": "157336"},
            "watched_at": hist_date,
        },
    }]

    resp = client.post(f"/webhook/kodi/bulk?token={token}", json=payload)
    assert resp.status_code == 200

    rows = _db_rows(db)
    assert len(rows) == 1
    assert rows[0]["watched_at"] == hist_date
    assert scrobbled_keys == []
    assert len(surgery_calls) == 1
    assert surgery_calls[0]["watched_at"] == hist_date
    assert surgery_calls[0]["plex_guid"] == "plex://movie/abc202"
    assert surgery_calls[0]["rk"] == "rk_202"


def test_kodi_rewatch_other_day_inserts_second_row_same_day_updates(server_env, monkeypatch):
    db = server_env["db"]
    px = server_env["plex"]
    sy = server_env["sync"]
    client = server_env["client"]
    token = server_env["token"]

    monkeypatch.setattr(px, "get_plex_items_map", lambda *a, **kw: ([], []))
    monkeypatch.setattr(px, "match_movie", lambda *a, **kw: None)
    monkeypatch.setattr(sy, "_enqueue_kodi_plex_surgery", lambda *a, **kw: None)

    base_meta = {
        "type": "movie",
        "title": "The Matrix",
        "year": 1999,
        "kodi_id": "33",
        "unique_ids": {"tmdb": "603"},
    }

    r1 = client.post(
        f"/webhook/kodi?token={token}",
        json={"event": "media.scrobble", "Metadata": {**base_meta, "watched_at": "2024-01-10T10:00:00Z"}},
    )
    assert r1.status_code == 200
    assert len(_db_rows(db)) == 1

    r2 = client.post(
        f"/webhook/kodi?token={token}",
        json={"event": "media.scrobble", "Metadata": {**base_meta, "watched_at": "2024-01-10T22:00:00Z"}},
    )
    assert r2.status_code == 200
    assert len(_db_rows(db)) == 1

    r3 = client.post(
        f"/webhook/kodi?token={token}",
        json={"event": "media.scrobble", "Metadata": {**base_meta, "watched_at": "2024-06-15T21:00:00Z"}},
    )
    assert r3.status_code == 200
    assert len(_db_rows(db)) == 2

    r4 = client.post(
        f"/webhook/kodi/bulk?token={token}",
        json=[{"event": "media.scrobble", "Metadata": {**base_meta, "watched_at": "2024-07-01T18:00:00Z"}}],
    )
    assert r4.status_code == 200
    assert len(_db_rows(db)) == 2


def test_kodi_bulk_missing_lastplayed_uses_today(server_env, monkeypatch):
    db = server_env["db"]
    px = server_env["plex"]
    client = server_env["client"]
    token = server_env["token"]

    monkeypatch.setattr(px, "get_plex_items_map", lambda *a, **kw: ([], []))
    monkeypatch.setattr(px, "match_movie", lambda *a, **kw: None)

    today_prefix = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    resp = client.post(
        f"/webhook/kodi/bulk?token={token}",
        json=[{
            "event": "media.scrobble",
            "Metadata": {
                "type": "movie",
                "title": "No Date Movie",
                "kodi_id": "44",
                "unique_ids": {"tmdb": "999001"},
            },
        }],
    )
    assert resp.status_code == 200
    rows = _db_rows(db)
    assert len(rows) == 1
    assert rows[0]["watched_at"].startswith(today_prefix)


def test_plex_rewatch_no_duplicate_on_repeated_sync(server_env):
    """Regression test for bug 4d: re-watching on day 2 then re-processing day 2 must NOT create row 3."""
    db = server_env["db"]
    sy = server_env["sync"]
    conn = db.get_db_connection()
    try:
        cur = conn.cursor()
        p_day1 = {
            "event": "media.scrobble",
            "Metadata": {
                "type": "movie",
                "title": "Dune",
                "year": 2021,
                "guid": "plex://movie/dune2021",
                "Guid": [{"id": "tmdb://438631"}, {"id": "imdb://tt1160419"}],
                "watched_at": "2024-01-01T19:00:00Z",
            },
        }
        p_day2 = {
            "event": "media.scrobble",
            "Metadata": {
                "type": "movie",
                "title": "Dune",
                "year": 2021,
                "guid": "plex://movie/dune2021",
                "Guid": [{"id": "tmdb://438631"}, {"id": "imdb://tt1160419"}],
                "watched_at": "2024-03-05T20:00:00Z",
            },
        }

        sy.process_plex_payload(p_day1, cur, is_bulk=False)
        sy.process_plex_payload(p_day2, cur, is_bulk=False)
        sy.process_plex_payload(p_day2, cur, is_bulk=False)
        conn.commit()
    finally:
        conn.close()

    rows = _db_rows(db)
    assert len(rows) == 2
    assert sorted(r["watched_at"][:10] for r in rows) == ["2024-01-01", "2024-03-05"]


def test_kodi_unwatch_deletes_only_matching_show_episode(server_env, monkeypatch):
    """Regression test for C1: two shows with S01E01 'Pilot'; unwatch must delete only Show B."""
    db = server_env["db"]
    px = server_env["plex"]
    client = server_env["client"]
    token = server_env["token"]

    unscrobbled = []
    monkeypatch.setattr(px, "unscrobble_plex", lambda item: unscrobbled.append(item))

    conn = db.get_db_connection()
    try:
        conn.execute(
            """INSERT INTO watch_history
               (origin, media_type, title, show_title, season, episode, show_tmdb_id, watched_at, created_at)
               VALUES (?, 'episode', 'Pilot', ?, 1, 1, ?, '2024-02-01T20:00:00Z', '2024-02-01T20:00:00Z')""",
            ("plex", "Show A", "1001"),
        )
        conn.execute(
            """INSERT INTO watch_history
               (origin, media_type, title, show_title, season, episode, show_tmdb_id, watched_at, created_at)
               VALUES (?, 'episode', 'Pilot', ?, 1, 1, ?, '2024-02-02T20:00:00Z', '2024-02-02T20:00:00Z')""",
            ("plex", "Show B", "2002"),
        )
        conn.commit()
    finally:
        conn.close()

    resp = client.post(
        f"/webhook/kodi/unwatch?token={token}",
        json={
            "event": "media.unscrobble",
            "Metadata": {
                "type": "episode",
                "title": "Pilot",
                "grandparentTitle": "Show B",
                "parentIndex": 1,
                "index": 1,
                "show_unique_ids": {"tmdb": "2002"},
            },
        },
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "success"

    remaining = _db_rows(db)
    assert len(remaining) == 1
    assert remaining[0]["show_title"] == "Show A"
    assert len(unscrobbled) == 1
    assert unscrobbled[0]["show_title"] == "Show B"

    tombstones = _deleted_rows(db)
    assert len(tombstones) == 1
    assert tombstones[0]["show_title"] == "Show B"


def test_delete_and_multi_kodi_tombstone_ack_flow(server_env, monkeypatch):
    """Multi-Kodi: tombstone is delivered independently to kodi_A and kodi_B until each ACKs."""
    db = server_env["db"]
    px = server_env["plex"]
    client = server_env["client"]
    token = server_env["token"]
    headers = server_env["auth_headers"]

    conn = db.get_db_connection()
    try:
        cur = conn.cursor()
        cur.execute(
            """INSERT INTO watch_history
               (origin, media_type, title, tmdb_id, watched_at, created_at)
               VALUES ('plex', 'movie', 'Avatar', '19995', '2024-05-01T20:00:00Z', '2024-05-01T20:00:00Z')"""
        )
        item_id = cur.lastrowid
        conn.commit()
    finally:
        conn.close()

    monkeypatch.setattr(px, "unscrobble_plex", lambda item: True)

    del_resp = client.delete(f"/api/history/{item_id}?sync_remote=true&scope=episode", headers=headers)
    assert del_resp.status_code == 200
    assert del_resp.json()["success"] is True

    pull_a1 = client.get(f"/sync/all-items?client=kodi&client_id=kodi_A&token={token}").json()
    pull_b1 = client.get(f"/sync/all-items?client=kodi&client_id=kodi_B&token={token}").json()
    assert len(pull_a1["deleted_movies"]) == 1
    assert len(pull_b1["deleted_movies"]) == 1
    tombstone_id = pull_a1["deleted_movies"][0]["id"]

    ack_a = client.post(
        f"/sync/confirm-kodi?token={token}",
        json={"client_id": "kodi_A", "ids": [tombstone_id]},
    )
    assert ack_a.status_code == 200

    pull_a2 = client.get(f"/sync/all-items?client=kodi&client_id=kodi_A&token={token}").json()
    pull_b2 = client.get(f"/sync/all-items?client=kodi&client_id=kodi_B&token={token}").json()
    assert pull_a2["deleted_movies"] == []
    assert len(pull_b2["deleted_movies"]) == 1

    ack_b = client.post(
        f"/sync/confirm-kodi?token={token}",
        json={"client_id": "kodi_B", "ids": [tombstone_id]},
    )
    assert ack_b.status_code == 200
    pull_b3 = client.get(f"/sync/all-items?client=kodi&client_id=kodi_B&token={token}").json()
    assert pull_b3["deleted_movies"] == []


def test_manual_add_sets_created_at_for_incremental_kodi_pull(server_env, monkeypatch):
    """Regression test for E1: manual_add must fill created_at so incremental Kodi pulls see it."""
    db = server_env["db"]
    md = server_env["metadata"]
    rh = server_env["routes_history"]
    client = server_env["client"]
    token = server_env["token"]
    headers = server_env["auth_headers"]

    monkeypatch.setattr(
        md,
        "tmdb_get",
        lambda url, **kw: SimpleNamespace(
            status_code=200,
            json=lambda: {"title": "Fight Club", "release_date": "1999-10-15", "runtime": 139},
        ),
    )
    monkeypatch.setattr(
        rh.requests,
        "get",
        lambda url, **kw: SimpleNamespace(status_code=200, json=lambda: {"MediaContainer": {}}),
    )

    before_utc = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=5)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    resp = client.post(
        "/api/manual_add",
        headers=headers,
        json={
            "media_type": "movie",
            "tmdb_id": 550,
            "title": "Fight Club",
            "watched_at": "2022-11-11T21:00:00Z",
            "sync_remote": False,
        },
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "success"

    rows = _db_rows(db)
    assert len(rows) == 1
    assert rows[0]["created_at"] is not None

    pull = client.get(f"/sync/all-items?client=kodi&client_id=kodi_A&date_from={before_utc}&token={token}").json()
    assert len(pull["movies"]) == 1
    assert pull["movies"][0]["movie"]["title"] == "Fight Club"


def test_run_sync_preserves_last_sync_date_when_plex_unreachable(server_env, monkeypatch):
    """Regression test for D1/D3: Plex outage during push_recent_to_db must NOT advance last_sync_date."""
    cfg = server_env["config"]
    px = server_env["plex"]
    sy = server_env["sync"]
    original_ts = "2025-01-01T10:00:00Z"
    cfg.save_settings({"last_sync_date": original_ts})

    monkeypatch.setattr(px, "get_my_plex_account_id", lambda: "1")

    def _boom(*args, **kwargs):
        raise sy.requests.exceptions.ConnectionError("Plex unreachable")

    monkeypatch.setattr(sy.requests, "get", _boom)

    ok = sy.run_sync()
    assert ok is False
    assert cfg.load_settings()["last_sync_date"] == original_ts


def test_run_sync_advances_last_sync_date_when_plex_succeeds(server_env, monkeypatch):
    cfg = server_env["config"]
    px = server_env["plex"]
    sy = server_env["sync"]
    original_ts = "2025-01-01T10:00:00Z"
    cfg.save_settings({"last_sync_date": original_ts})

    monkeypatch.setattr(px, "get_my_plex_account_id", lambda: "1")
    monkeypatch.setattr(
        sy.requests, "get",
        lambda *a, **kw: SimpleNamespace(status_code=200, json=lambda: {"MediaContainer": {"Metadata": []}})
    )

    ok = sy.run_sync()
    assert ok is True
    assert cfg.load_settings()["last_sync_date"] != original_ts


def test_restore_config_preserves_credentials_and_tokens(server_env):
    """Regression test for C3: restore_config must preserve hashes/tokens/TRUST_PROXY."""
    cfg = server_env["config"]
    client = server_env["client"]
    headers = server_env["auth_headers"]

    with open(cfg.ENV_PATH, "r", encoding="utf-8") as f:
        text = f.read()
    text = text.replace("FANART_MASK_OPACITY=0.3", "FANART_MASK_OPACITY=0.9").replace(
        "TRUST_PROXY=false", "TRUST_PROXY=true"
    )
    with open(cfg.ENV_PATH, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    cfg.reload_settings()
    assert cfg.TRUST_PROXY is True

    resp = client.post("/api/config/restore", headers=headers)
    assert resp.status_code == 200
    assert resp.json()["status"] == "success"

    assert cfg.PLEX_TOKEN == "plex_secret_token_999"
    assert cfg.TMDB_API_KEY == "tmdb_secret_key_888"
    assert cfg.TRUST_PROXY is True
    assert str(cfg.FANART_MASK_OPACITY) == "0.3"

    login_resp = client.post("/api/login", json={"password": server_env["password"]})
    assert login_resp.status_code == 200
    assert login_resp.json()["success"] is True


def test_plex_webhook_http_movie_episode_and_ignored_events(server_env, monkeypatch):
    """Real HTTP POST /webhook/plex (multipart/form-data) for movie, episode, and non-scrobble events."""
    db = server_env["db"]
    px = server_env["plex"]
    client = server_env["client"]
    token = server_env["token"]

    monkeypatch.setattr(
        px,
        "get_show_ids_from_plex",
        lambda gp_key: ("tt0903747", "1396", "81189"),
    )

    play_payload = {
        "event": "media.play",
        "Metadata": {"type": "movie", "title": "Should Ignore", "guid": "plex://movie/ign1"},
    }
    r_play = client.post(f"/webhook/plex?token={token}", data={"payload": json.dumps(play_payload)})
    assert r_play.status_code == 200
    assert _db_rows(db) == []

    movie_payload = {
        "event": "media.scrobble",
        "Metadata": {
            "type": "movie",
            "title": "Blade Runner 2049",
            "year": 2017,
            "duration": 9840000,
            "guid": "plex://movie/br2049",
            "Guid": [{"id": "tmdb://335984"}, {"id": "imdb://tt1856101"}, {"id": "tvdb://299"}],
        },
    }
    r_mov = client.post(f"/webhook/plex?token={token}", data={"payload": json.dumps(movie_payload)})
    assert r_mov.status_code == 200

    ep_payload = {
        "event": "media.scrobble",
        "Metadata": {
            "type": "episode",
            "title": "Pilot",
            "grandparentTitle": "Breaking Bad",
            "parentIndex": 1,
            "index": 1,
            "duration": 3480000,
            "guid": "plex://episode/bb_s1e1",
            "grandparentGuid": "plex://show/bb",
            "grandparentKey": "/library/metadata/500",
            "Guid": [{"id": "tmdb://62085"}, {"id": "imdb://tt0959621"}, {"id": "tvdb://349232"}],
        },
    }
    r_ep = client.post(f"/webhook/plex?token={token}", data={"payload": json.dumps(ep_payload)})
    assert r_ep.status_code == 200

    rows = _db_rows(db)
    assert len(rows) == 2

    mov = rows[0]
    assert mov["origin"] == "plex"
    assert mov["media_type"] == "movie"
    assert mov["title"] == "Blade Runner 2049"
    assert mov["tmdb_id"] == "335984"
    assert mov["imdb_id"] == "tt1856101"
    assert mov["tvdb_id"] == "299"
    assert mov["duration"] == 164

    ep = rows[1]
    assert ep["origin"] == "plex"
    assert ep["media_type"] == "episode"
    assert ep["show_title"] == "Breaking Bad"
    assert ep["season"] == 1
    assert ep["episode"] == 1
    assert ep["show_tmdb_id"] == "1396"
    assert ep["show_imdb_id"] == "tt0903747"
    assert ep["show_tvdb_id"] == "81189"
    assert ep["duration"] == 58


def test_plex_webhook_http_rewatch_and_same_day_dedup(server_env):
    """HTTP /webhook/plex re-watch on another day inserts row 2; same day updates without duplicate."""
    db = server_env["db"]
    client = server_env["client"]
    token = server_env["token"]

    base = {
        "event": "media.scrobble",
        "Metadata": {
            "type": "movie",
            "title": "Arrival",
            "year": 2016,
            "guid": "plex://movie/arrival2016",
            "Guid": [{"id": "tmdb://329865"}],
        },
    }

    p1 = {"event": "media.scrobble", "Metadata": {**base["Metadata"], "watched_at": "2024-02-10T18:00:00Z"}}
    assert client.post(f"/webhook/plex?token={token}", data={"payload": json.dumps(p1)}).status_code == 200
    assert len(_db_rows(db)) == 1

    p1_dup = {"event": "media.scrobble", "Metadata": {**base["Metadata"], "watched_at": "2024-02-10T23:00:00Z"}}
    assert client.post(f"/webhook/plex?token={token}", data={"payload": json.dumps(p1_dup)}).status_code == 200
    assert len(_db_rows(db)) == 1

    p2 = {"event": "media.scrobble", "Metadata": {**base["Metadata"], "watched_at": "2024-09-20T20:00:00Z"}}
    assert client.post(f"/webhook/plex?token={token}", data={"payload": json.dumps(p2)}).status_code == 200
    assert len(_db_rows(db)) == 2

    assert client.post(f"/webhook/plex?token={token}", data={"payload": json.dumps(p2)}).status_code == 200
    assert len(_db_rows(db)) == 2


def test_kodi_webhook_http_live_episode_inserts_and_scrobbles(server_env, monkeypatch):
    """Live Kodi episode watch registers episode metadata, duration in minutes, and scrobbles Plex."""
    db = server_env["db"]
    px = server_env["plex"]
    sy = server_env["sync"]
    client = server_env["client"]
    token = server_env["token"]

    scrobbled_urls = []
    surgery_calls = []

    monkeypatch.setattr(px, "get_plex_items_map", lambda *a, **kw: ([], []))
    monkeypatch.setattr(px, "match_show", lambda *a, **kw: "show_rk_1")

    def _fake_get(url, **kw):
        scrobbled_urls.append(url)
        if "/allLeaves" in url:
            return SimpleNamespace(
                status_code=200,
                text="OK",
                json=lambda: {
                    "MediaContainer": {
                        "Metadata": [
                            {"parentIndex": 1, "index": 3, "ratingKey": "ep_rk_3", "guid": "plex://episode/ep3", "viewCount": 0}
                        ]
                    }
                },
            )
        return SimpleNamespace(status_code=200, text="OK", json=lambda: {"MediaContainer": {"Directory": []}})

    monkeypatch.setattr(sy.requests, "get", _fake_get)
    monkeypatch.setattr(sy, "_enqueue_kodi_plex_surgery", lambda *a, **kw: surgery_calls.append((a, kw)))

    today_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT15:00:00Z")
    payload = {
        "event": "media.scrobble",
        "Metadata": {
            "type": "episode",
            "title": "In Perpetuity",
            "grandparentTitle": "Severance",
            "show_year": 2022,
            "parentIndex": "1",
            "index": "3",
            "kodi_id": "303",
            "kodi_show_id": "30",
            "unique_ids": {"tmdb": "3456789"},
            "show_unique_ids": {"tmdb": "95396", "imdb": "tt11280740"},
            "watched_at": today_utc,
            "duration": 3300,
        },
    }
    resp = client.post(f"/webhook/kodi?token={token}", json=payload)
    assert resp.status_code == 200

    rows = _db_rows(db)
    assert len(rows) == 1
    assert rows[0]["media_type"] == "episode"
    assert rows[0]["show_title"] == "Severance"
    assert rows[0]["season"] == 1
    assert rows[0]["episode"] == 3
    assert rows[0]["show_tmdb_id"] == "95396"
    assert rows[0]["duration"] == 55
    assert any("key=ep_rk_3" in u for u in scrobbled_urls)
    assert surgery_calls == []


def test_kodi_bulk_initial_load_mixed_movies_and_episodes(server_env, monkeypatch):
    """Realistic Kodi initial bulk push with movies, episodes, existing item, historical dates, and missing date."""
    db = server_env["db"]
    px = server_env["plex"]
    sy = server_env["sync"]
    client = server_env["client"]
    token = server_env["token"]

    conn = db.get_db_connection()
    try:
        conn.execute(
            """INSERT INTO watch_history
               (origin, media_type, title, year, tmdb_id, watched_at, created_at)
               VALUES ('plex', 'movie', 'Existing Movie', 2020, '10001', '2023-01-01T12:00:00Z', '2023-01-01T12:00:00Z')"""
        )
        conn.commit()
    finally:
        conn.close()

    surgery_calls = []
    monkeypatch.setattr(px, "get_plex_items_map", lambda *a, **kw: ([], []))
    monkeypatch.setattr(
        px,
        "match_movie",
        lambda movie_data, plex_movies, tmdb_id=None, **kw: (
            {"ratingKey": "rk_hist", "guid": "plex://movie/hist", "viewCount": 0}
            if movie_data.get("movie", {}).get("title") == "Historical Movie"
            else None
        ),
    )
    monkeypatch.setattr(
        px,
        "match_show",
        lambda show_data, plex_shows, show_tmdb_id=None, **kw: (
            "sh_1" if show_data.get("show", {}).get("title") == "Dark" else None
        ),
    )
    monkeypatch.setattr(
        sy.requests,
        "get",
        lambda url, **kw: SimpleNamespace(
            status_code=200,
            text="OK",
            json=lambda: {
                "MediaContainer": {
                    "Metadata": [
                        {"parentIndex": 1, "index": 1, "ratingKey": "dark_e1", "guid": "plex://episode/dark1", "viewCount": 0},
                        {"parentIndex": 1, "index": 2, "ratingKey": "dark_e2", "guid": "plex://episode/dark2", "viewCount": 0},
                    ]
                }
            },
        ),
    )
    monkeypatch.setattr(
        sy,
        "_enqueue_kodi_plex_surgery",
        lambda title, watched_at, plex_guid, plex_rating_key, is_rewatch=False: surgery_calls.append(
            (title, watched_at, plex_guid, plex_rating_key)
        ),
    )

    async def _noop_missing_art():
        return None

    monkeypatch.setattr(server_env["metadata"], "download_missing_artwork_async", _noop_missing_art)

    bulk_items = [
        {
            "event": "media.scrobble",
            "Metadata": {
                "type": "movie", "title": "Existing Movie", "year": 2020, "kodi_id": "1",
                "unique_ids": {"tmdb": "10001"}, "watched_at": "2023-05-05T10:00:00Z",
            },
        },
        {
            "event": "media.scrobble",
            "Metadata": {
                "type": "movie", "title": "Historical Movie", "year": 2019, "kodi_id": "2",
                "unique_ids": {"tmdb": "10002"}, "watched_at": "2022-03-15T20:00:00Z", "duration": 6600,
            },
        },
        {
            "event": "media.scrobble",
            "Metadata": {
                "type": "movie", "title": "No Lastplayed Movie", "year": 2018, "kodi_id": "3",
                "unique_ids": {"tmdb": "10003"},
            },
        },
        {
            "event": "media.scrobble",
            "Metadata": {
                "type": "episode", "title": "Secrets", "grandparentTitle": "Dark", "show_year": 2017,
                "parentIndex": "1", "index": "1", "kodi_id": "4", "kodi_show_id": "40",
                "unique_ids": {}, "show_unique_ids": {"tmdb": "70523"}, "watched_at": "2023-08-01T21:00:00Z", "duration": 3120,
            },
        },
        {
            "event": "media.scrobble",
            "Metadata": {
                "type": "episode", "title": "Lies", "grandparentTitle": "Dark", "show_year": 2017,
                "parentIndex": "1", "index": "2", "kodi_id": "5", "kodi_show_id": "40",
                "unique_ids": {}, "show_unique_ids": {"tmdb": "70523"}, "watched_at": "2023-08-02T21:00:00Z", "duration": 2700,
            },
        },
    ]

    resp = client.post(f"/webhook/kodi/bulk?token={token}", json=bulk_items)
    assert resp.status_code == 200
    assert resp.json()["processed"] == 5

    rows = _db_rows(db)
    assert len(rows) == 5
    by_title = {r["title"]: r for r in rows}
    assert str(by_title["Existing Movie"]["kodi_id"]) == "1"
    assert by_title["Historical Movie"]["watched_at"] == "2022-03-15T20:00:00Z"
    assert by_title["Historical Movie"]["duration"] == 110
    today_prefix = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    assert by_title["No Lastplayed Movie"]["watched_at"].startswith(today_prefix)
    assert by_title["Secrets"]["season"] == 1 and by_title["Secrets"]["episode"] == 1
    assert by_title["Lies"]["season"] == 1 and by_title["Lies"]["episode"] == 2

    queued_dates = {c[1] for c in surgery_calls}
    assert queued_dates == {"2022-03-15T20:00:00Z", "2023-08-01T21:00:00Z", "2023-08-02T21:00:00Z"}


def test_kodi_bulk_downloads_missing_artwork_and_resync_creates_no_duplicates(server_env, monkeypatch):
    """POST /webhook/kodi/bulk fills missing artwork asynchronously, preserves existing artwork, and creates 0 duplicates on re-sync."""
    db = server_env["db"]
    md = server_env["metadata"]
    px = server_env["plex"]
    sy = server_env["sync"]
    client = server_env["client"]
    token = server_env["token"]

    conn = db.get_db_connection()
    conn.execute(
        """INSERT INTO watch_history (origin, media_type, title, tmdb_id, watched_at, created_at, poster_path, fanart_path)
           VALUES ('plex', 'movie', 'Already Has Art', '50001', '2024-01-10T20:00:00Z', '2024-01-10T20:00:00Z', 'keep_p.jpg', 'keep_f.jpg')"""
    )
    conn.execute(
        """INSERT INTO watch_history (origin, media_type, title, tmdb_id, watched_at, created_at, poster_path, fanart_path)
           VALUES ('kodi', 'movie', 'Missing Art Movie', '50002', '2024-02-10T20:00:00Z', '2024-02-10T20:00:00Z', NULL, NULL)"""
    )
    conn.commit()
    conn.close()

    monkeypatch.setattr(px, "get_plex_items_map", lambda: ({}, {}))
    monkeypatch.setattr(sy, "_enqueue_kodi_plex_surgery", lambda *a, **kw: None)

    downloaded_ids = []

    async def _fake_dl_async(http_client, media_type, tmdb_id, show_tmdb_id, season, episode, title, show_title):
        downloaded_ids.append(str(tmdb_id))
        return {
            "title": title,
            "show_title": show_title,
            "poster_path": f"p_{tmdb_id}.jpg",
            "fanart_path": f"f_{tmdb_id}.jpg",
        }

    monkeypatch.setattr(md, "download_artwork_async", _fake_dl_async)

    bulk_payload = [
        {
            "event": "media.scrobble",
            "Metadata": {
                "type": "movie", "title": "Already Has Art", "year": 2020, "kodi_id": "101",
                "unique_ids": {"tmdb": "50001"}, "watched_at": "2024-01-10T20:00:00Z",
            },
        },
        {
            "event": "media.scrobble",
            "Metadata": {
                "type": "movie", "title": "Missing Art Movie", "year": 2021, "kodi_id": "102",
                "unique_ids": {"tmdb": "50002"}, "watched_at": "2024-02-10T20:00:00Z",
            },
        },
        {
            "event": "media.scrobble",
            "Metadata": {
                "type": "movie", "title": "Brand New Kodi Movie", "year": 2022, "kodi_id": "103",
                "unique_ids": {"tmdb": "50003"}, "watched_at": "2024-03-10T20:00:00Z",
            },
        },
    ]

    # First bulk push: fills missing art for 50002 & 50003, skips 50001, creates 0 duplicates
    r1 = client.post(f"/webhook/kodi/bulk?token={token}", json=bulk_payload)
    assert r1.status_code == 200
    assert r1.json()["processed"] == 3

    rows = _db_rows(db)
    assert len(rows) == 3
    by_tmdb = {str(r["tmdb_id"]): r for r in rows}
    assert by_tmdb["50001"]["poster_path"] == "keep_p.jpg"
    assert by_tmdb["50002"]["poster_path"] == "p_50002.jpg"
    assert by_tmdb["50002"]["fanart_path"] == "f_50002.jpg"
    assert by_tmdb["50003"]["poster_path"] == "p_50003.jpg"
    assert by_tmdb["50003"]["fanart_path"] == "f_50003.jpg"
    assert set(downloaded_ids) == {"50002", "50003"}

    # Second bulk push (simulating clearing last_sync_date in Kodi): 0 duplicates and 0 redundant downloads!
    downloaded_ids.clear()
    r2 = client.post(f"/webhook/kodi/bulk?token={token}", json=bulk_payload)
    assert r2.status_code == 200
    assert len(_db_rows(db)) == 3
    assert downloaded_ids == []


def test_webhooks_broadcast_reload_and_deleted_history_stores_full_ids(server_env, monkeypatch):
    """Live Plex/Kodi/unwatch webhooks fire reload_history broadcast, ConnectionManager isolates dead sockets, and tombstones store full IDs."""
    import asyncio

    cfg = server_env["config"]
    db = server_env["db"]
    px = server_env["plex"]
    client = server_env["client"]
    token = server_env["token"]

    # 1. Verify schema v2 and ConnectionManager resilience (0 clients + dead client cleanup)
    conn = db.get_db_connection()
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
    conn.close()

    mgr = cfg.ConnectionManager()
    # Zero clients: returns cleanly without error
    asyncio.run(mgr.broadcast('{"type":"ping"}'))

    received = []

    class HealthyWS:
        async def send_text(self, msg):
            received.append(msg)

    class DeadWS:
        async def send_text(self, msg):
            raise RuntimeError("broken pipe")

    healthy = HealthyWS()
    dead = DeadWS()
    mgr.active_connections = [dead, healthy]
    asyncio.run(mgr.broadcast('{"type":"reload_history"}'))
    assert received == ['{"type":"reload_history"}']
    assert dead not in mgr.active_connections
    assert healthy in mgr.active_connections

    # 2. Live webhooks trigger reload_history broadcast
    broadcasts = []

    async def _capture_broadcast(msg):
        broadcasts.append(msg)

    monkeypatch.setattr(cfg.manager, "broadcast", _capture_broadcast)
    monkeypatch.setattr(px, "get_plex_items_map", lambda: ([], []))
    monkeypatch.setattr(px, "unscrobble_plex", lambda item: True)

    kodi_payload = {
        "event": "media.scrobble",
        "Metadata": {
            "type": "movie",
            "title": "Blade Runner",
            "year": 1982,
            "kodi_id": "88",
            "unique_ids": {"imdb": "tt0083658", "tmdb": "78", "tvdb": "12345"},
            "watched_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
    }
    r_kodi = client.post(f"/webhook/kodi?token={token}", json=kodi_payload)
    assert r_kodi.status_code == 200
    assert any("reload_history" in m for m in broadcasts)

    broadcasts.clear()
    r_unwatch = client.post(
        f"/webhook/kodi/unwatch?token={token}",
        json={"event": "media.unscrobble", "Metadata": kodi_payload["Metadata"]},
    )
    assert r_unwatch.status_code == 200 and r_unwatch.json().get("unwatched") is True
    assert any("reload_history" in m for m in broadcasts)

    # Verify deleted_history tombstone stored imdb_id, tvdb_id, and year for reliable Kodi deletion matching
    conn = db.get_db_connection()
    conn.row_factory = sqlite3.Row
    tomb = dict(conn.execute("SELECT * FROM deleted_history ORDER BY id DESC LIMIT 1").fetchone())
    conn.close()
    assert tomb["tmdb_id"] == "78"
    assert tomb["imdb_id"] == "tt0083658"
    assert tomb["tvdb_id"] == "12345"
    assert tomb["year"] == 1982
