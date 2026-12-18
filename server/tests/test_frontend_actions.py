import os
import sqlite3
from collections import Counter
from types import SimpleNamespace

import pytest


def _seed_show(db_mod, seasons_eps=((1, 1), (1, 2), (1, 3), (1, 4), (2, 1), (2, 2)), show_tmdb="90001"):
    """Inserts a multi-season TV show into watch_history and returns {(season, ep): row_id}."""
    conn = db_mod.get_db_connection()
    ids = {}
    try:
        cur = conn.cursor()
        for s, e in seasons_eps:
            cur.execute(
                """INSERT INTO watch_history
                   (origin, media_type, title, show_title, season, episode,
                    show_tmdb_id, show_imdb_id, show_tvdb_id, imdb_id, tvdb_id,
                    plex_guid, plex_show_guid, watched_at, created_at, duration)
                   VALUES ('plex', 'episode', ?, 'Test Show', ?, ?, ?, 'tt_old_show', 'tvdb_old_show',
                           'tt_old_ep', 'tvdb_old_ep', ?, 'plex://show/testshow',
                           '2020-01-01T12:00:00Z', '2020-01-01T12:00:00Z', 45)""",
                (f"S{s:02d}E{e:02d}", s, e, show_tmdb, f"plex://episode/ts_s{s}e{e}"),
            )
            ids[(s, e)] = cur.lastrowid
        conn.commit()
    finally:
        conn.close()
    return ids


def _get_watched_map(db_mod, show_tmdb="90001"):
    conn = db_mod.get_db_connection()
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT season, episode, watched_at, created_at FROM watch_history WHERE show_tmdb_id = ? ORDER BY season, episode",
            (show_tmdb,),
        ).fetchall()
        return {(r["season"], r["episode"]): dict(r) for r in rows}
    finally:
        conn.close()


def _patch_fast_update(monkeypatch, server_env, cloud_eps=None, surgery_result=True):
    """Mocks sleep, Plex Cloud episode listing, and perform_plex_surgery for instant deterministic tests."""
    surgery_log = []
    monkeypatch.setattr(server_env["routes_history"].time, "sleep", lambda _s: None)
    monkeypatch.setattr(server_env["plex"], "get_cloud_episodes_for_scope", lambda *a, **kw: list(cloud_eps or []))
    monkeypatch.setattr(
        server_env["plex"],
        "perform_plex_surgery",
        lambda item, watched_str, main_loop=None: (surgery_log.append((item.get("title"), watched_str)), surgery_result)[1],
    )
    return surgery_log


# =====================================================================
# 1. DATE EDITING (PUT /api/history/{id}) - ALL SCOPES & DISTRIBUTIONS
# =====================================================================

def test_edit_single_movie_date_local_remote_and_surgery_failure(server_env, monkeypatch):
    db = server_env["db"]
    client = server_env["client"]
    headers = server_env["auth_headers"]

    conn = db.get_db_connection()
    try:
        cur = conn.cursor()
        cur.execute(
            """INSERT INTO watch_history
               (origin, media_type, title, tmdb_id, plex_guid, watched_at, created_at, duration)
               VALUES ('plex', 'movie', 'Oppenheimer', '872585', 'plex://movie/opp',
                       '2023-08-01T20:00:00Z', '2023-08-01T20:00:00Z', 180)"""
        )
        movie_id = cur.lastrowid
        conn.commit()
    finally:
        conn.close()

    surgery_log = _patch_fast_update(monkeypatch, server_env, surgery_result=True)
    r1 = client.put(
        f"/api/history/{movie_id}",
        headers=headers,
        json={"watched_at": "2024-04-10T21:30:00.000Z", "scope": "episode", "sync_remote": False},
    )
    assert r1.status_code == 200
    assert surgery_log == []
    conn = db.get_db_connection()
    watched = conn.execute("SELECT watched_at FROM watch_history WHERE id = ?", (movie_id,)).fetchone()[0]
    conn.close()
    assert watched == "2024-04-10T21:30:00Z"

    surgery_log = _patch_fast_update(monkeypatch, server_env, surgery_result=True)
    r2 = client.put(
        f"/api/history/{movie_id}",
        headers=headers,
        json={"watched_at": "2024-05-15T19:00:00Z", "scope": "episode", "sync_remote": True},
    )
    assert r2.status_code == 200
    assert surgery_log == [("Oppenheimer", "2024-05-15T19:00:00Z")]
    conn = db.get_db_connection()
    watched = conn.execute("SELECT watched_at FROM watch_history WHERE id = ?", (movie_id,)).fetchone()[0]
    conn.close()
    assert watched == "2024-05-15T19:00:00Z"

    _patch_fast_update(monkeypatch, server_env, surgery_result=False)
    r3 = client.put(
        f"/api/history/{movie_id}",
        headers=headers,
        json={"watched_at": "2024-06-20T19:00:00Z", "scope": "episode", "sync_remote": True},
    )
    assert r3.status_code == 200
    conn = db.get_db_connection()
    watched = conn.execute("SELECT watched_at FROM watch_history WHERE id = ?", (movie_id,)).fetchone()[0]
    conn.close()
    assert watched == "2024-05-15T19:00:00Z"


@pytest.mark.parametrize(
    "scope,expected_updated",
    [
        ("episode", {(1, 3)}),
        ("backwards", {(1, 1), (1, 2), (1, 3)}),
        ("onwards", {(1, 3), (1, 4), (2, 1), (2, 2)}),
        ("season", {(1, 1), (1, 2), (1, 3), (1, 4)}),
        ("show", {(1, 1), (1, 2), (1, 3), (1, 4), (2, 1), (2, 2)}),
    ],
)
def test_edit_all_scopes_select_exact_episodes(server_env, monkeypatch, scope, expected_updated):
    """Every edit scope (episode/backwards/onwards/season/show) modifies only its exact episode subset."""
    db = server_env["db"]
    client = server_env["client"]
    headers = server_env["auth_headers"]
    ids = _seed_show(db)
    _patch_fast_update(monkeypatch, server_env)

    target_id = ids[(1, 3)]
    resp = client.put(
        f"/api/history/{target_id}",
        headers=headers,
        json={"watched_at": "2024-07-01T10:00:00Z", "scope": scope, "dist_mode": "same", "sync_remote": False},
    )
    assert resp.status_code == 200

    wmap = _get_watched_map(db)
    for key, row in wmap.items():
        if key in expected_updated:
            assert row["watched_at"].startswith("2024-07-01")
        else:
            assert row["watched_at"] == "2020-01-01T12:00:00Z"


@pytest.mark.parametrize("order", ["asc", "desc"])
def test_edit_distribution_same_date_asc_and_desc(server_env, monkeypatch, order):
    """dist_mode=same puts all episodes on the same calendar day with ascending or descending timestamps."""
    db = server_env["db"]
    client = server_env["client"]
    headers = server_env["auth_headers"]
    ids = _seed_show(db, seasons_eps=((1, 1), (1, 2), (1, 3), (1, 4)))
    _patch_fast_update(monkeypatch, server_env)

    resp = client.put(
        f"/api/history/{ids[(1, 1)]}",
        headers=headers,
        json={
            "watched_at": "2024-08-10T12:00:00Z",
            "scope": "season",
            "dist_mode": "same",
            "dist_order": order,
            "sync_remote": False,
        },
    )
    assert resp.status_code == 200

    wmap = _get_watched_map(db)
    dates = [wmap[(1, e)]["watched_at"] for e in (1, 2, 3, 4)]
    assert all(d.startswith("2024-08-10") for d in dates)
    assert dates == sorted(dates)


def test_edit_distribution_fixed_per_day_asc_and_desc(server_env, monkeypatch):
    """dist_mode=fixed with eps_per_day=2 across 5 episodes: asc moves forward, desc moves backward."""
    db = server_env["db"]
    client = server_env["client"]
    headers = server_env["auth_headers"]
    ids = _seed_show(db, seasons_eps=((1, 1), (1, 2), (1, 3), (1, 4), (1, 5)))
    _patch_fast_update(monkeypatch, server_env)

    resp_asc = client.put(
        f"/api/history/{ids[(1, 1)]}",
        headers=headers,
        json={
            "watched_at": "2024-05-10T10:00:00Z",
            "scope": "season",
            "dist_mode": "fixed",
            "dist_order": "asc",
            "eps_per_day": 2,
            "sync_remote": False,
        },
    )
    assert resp_asc.status_code == 200
    wmap = _get_watched_map(db)
    assert [wmap[(1, e)]["watched_at"][:10] for e in range(1, 6)] == [
        "2024-05-10", "2024-05-10", "2024-05-11", "2024-05-11", "2024-05-12",
    ]

    resp_desc = client.put(
        f"/api/history/{ids[(1, 5)]}",
        headers=headers,
        json={
            "watched_at": "2024-05-10T20:00:00Z",
            "scope": "season",
            "dist_mode": "fixed",
            "dist_order": "desc",
            "eps_per_day": 2,
            "sync_remote": False,
        },
    )
    assert resp_desc.status_code == 200
    wmap_desc = _get_watched_map(db)
    assert [wmap_desc[(1, e)]["watched_at"][:10] for e in range(1, 6)] == [
        "2024-05-08", "2024-05-09", "2024-05-09", "2024-05-10", "2024-05-10",
    ]


@pytest.mark.parametrize("order", ["asc", "desc"])
def test_edit_distribution_random_per_day_asc_and_desc(server_env, monkeypatch, order):
    """dist_mode=random (eps_min=1, eps_max=3) assigns all 6 episodes in valid chronological order."""
    db = server_env["db"]
    client = server_env["client"]
    headers = server_env["auth_headers"]
    ids = _seed_show(db, seasons_eps=tuple((1, e) for e in range(1, 7)))
    _patch_fast_update(monkeypatch, server_env)

    resp = client.put(
        f"/api/history/{ids[(1, 1)]}",
        headers=headers,
        json={
            "watched_at": "2024-06-15T14:00:00Z",
            "scope": "season",
            "dist_mode": "random",
            "dist_order": order,
            "eps_min": 1,
            "eps_max": 3,
            "sync_remote": False,
        },
    )
    assert resp.status_code == 200

    wmap = _get_watched_map(db)
    timestamps = [wmap[(1, e)]["watched_at"] for e in range(1, 7)]
    days = [ts[:10] for ts in timestamps]
    counts_per_day = Counter(days)

    assert len(timestamps) == 6
    assert timestamps == sorted(timestamps)
    assert all(1 <= c <= 3 for c in counts_per_day.values())
    if order == "asc":
        assert min(days) == "2024-06-15"
    else:
        assert max(days) == "2024-06-15"


@pytest.mark.parametrize("between_type", ["fixed", "random"])
@pytest.mark.parametrize(
    "start_date,end_date,expected_min,expected_max",
    [
        ("2024-03-01T12:00:00Z", "2024-03-03T12:00:00Z", "2024-03-01", "2024-03-03"),
        ("2024-03-03T12:00:00Z", "2024-03-01T12:00:00Z", "2024-03-01", "2024-03-03"),
    ],
)
def test_edit_distribution_between_fixed_and_random_both_directions(
    server_env, monkeypatch, between_type, start_date, end_date, expected_min, expected_max
):
    """dist_mode=between (fixed & random, forward & reverse date range) keeps all episodes within range."""
    db = server_env["db"]
    client = server_env["client"]
    headers = server_env["auth_headers"]
    ids = _seed_show(db, seasons_eps=tuple((1, e) for e in range(1, 7)))
    _patch_fast_update(monkeypatch, server_env)

    resp = client.put(
        f"/api/history/{ids[(1, 1)]}",
        headers=headers,
        json={
            "watched_at": start_date,
            "end_date": end_date,
            "scope": "season",
            "dist_mode": "between",
            "dist_between_type": between_type,
            "eps_max": 3,
            "sync_remote": False,
        },
    )
    assert resp.status_code == 200

    wmap = _get_watched_map(db)
    timestamps = [wmap[(1, e)]["watched_at"] for e in range(1, 7)]
    days = [ts[:10] for ts in timestamps]

    assert timestamps == sorted(timestamps)
    assert all(expected_min <= d <= expected_max for d in days)
    if between_type == "fixed":
        assert Counter(days) == {"2024-03-01": 2, "2024-03-02": 2, "2024-03-03": 2}


def test_edit_season_creates_missing_episodes_from_plex_cloud(server_env, monkeypatch):
    """Editing a full season when Plex Cloud returns episodes not yet in DB inserts them with distributed dates."""
    db = server_env["db"]
    client = server_env["client"]
    headers = server_env["auth_headers"]
    ids = _seed_show(db, seasons_eps=((1, 1),))

    cloud_eps = [
        {"parentIndex": 1, "index": 1, "title": "S01E01", "guid": "plex://episode/ts_s1e1", "duration": 2700000, "Guid": []},
        {"parentIndex": 1, "index": 2, "title": "S01E02", "guid": "plex://episode/ts_s1e2", "duration": 2700000, "Guid": [{"id": "tmdb://5552"}]},
        {"parentIndex": 1, "index": 3, "title": "S01E03", "guid": "plex://episode/ts_s1e3", "duration": 2700000, "Guid": [{"id": "tmdb://5553"}]},
    ]
    surgery_log = _patch_fast_update(monkeypatch, server_env, cloud_eps=cloud_eps, surgery_result=True)

    resp = client.put(
        f"/api/history/{ids[(1, 1)]}",
        headers=headers,
        json={
            "watched_at": "2024-10-01T20:00:00Z",
            "scope": "season",
            "dist_mode": "fixed",
            "dist_order": "asc",
            "eps_per_day": 1,
            "sync_remote": True,
        },
    )
    assert resp.status_code == 200
    assert len(surgery_log) == 3

    wmap = _get_watched_map(db)
    assert set(wmap.keys()) == {(1, 1), (1, 2), (1, 3)}
    assert wmap[(1, 1)]["watched_at"].startswith("2024-10-01")
    assert wmap[(1, 2)]["watched_at"].startswith("2024-10-02")
    assert wmap[(1, 3)]["watched_at"].startswith("2024-10-03")


# =====================================================================
# 2. DELETION (DELETE /api/history/{id}) - ALL SCOPES & EDGE CASES
# =====================================================================

@pytest.mark.parametrize(
    "scope,expected_remaining",
    [
        ("episode", {(1, 1), (1, 2), (1, 4), (2, 1), (2, 2)}),
        ("backwards", {(1, 4), (2, 1), (2, 2)}),
        ("onwards", {(1, 1), (1, 2)}),
        ("season", {(2, 1), (2, 2)}),
        ("show", set()),
    ],
)
def test_delete_all_scopes_local_only_creates_no_tombstones(server_env, monkeypatch, scope, expected_remaining):
    """DELETE with sync_remote=false removes exact episode subset locally and creates 0 tombstones."""
    db = server_env["db"]
    px = server_env["plex"]
    client = server_env["client"]
    headers = server_env["auth_headers"]
    ids = _seed_show(db)
    monkeypatch.setattr(px, "get_cloud_episodes_for_scope", lambda *a, **kw: [])

    resp = client.delete(f"/api/history/{ids[(1, 3)]}?scope={scope}&sync_remote=false", headers=headers)
    assert resp.status_code == 200
    assert resp.json()["success"] is True

    remaining = set(_get_watched_map(db).keys())
    assert remaining == expected_remaining

    conn = db.get_db_connection()
    tombstones = conn.execute("SELECT COUNT(*) FROM deleted_history").fetchone()[0]
    conn.close()
    assert tombstones == 0


def test_delete_remote_failure_preserves_db_and_artwork_cleanup_respects_shared_files(server_env, monkeypatch):
    """If unscrobble_plex fails, row is kept; deleting unreferenced poster deletes file, shared poster is kept."""
    cfg = server_env["config"]
    db = server_env["db"]
    px = server_env["plex"]
    client = server_env["client"]
    headers = server_env["auth_headers"]

    shared_poster = os.path.join(cfg.CACHE_PATH, "posters", "shared.jpg")
    unique_poster = os.path.join(cfg.CACHE_PATH, "posters", "unique.jpg")
    with open(shared_poster, "wb") as f:
        f.write(b"img1")
    with open(unique_poster, "wb") as f:
        f.write(b"img2")

    conn = db.get_db_connection()
    try:
        cur = conn.cursor()
        cur.execute(
            """INSERT INTO watch_history (origin, media_type, title, tmdb_id, watched_at, created_at, poster_path)
               VALUES ('plex', 'movie', 'Movie 1', '1', '2024-01-01T10:00:00Z', '2024-01-01T10:00:00Z', 'shared.jpg')"""
        )
        id1 = cur.lastrowid
        cur.execute(
            """INSERT INTO watch_history (origin, media_type, title, tmdb_id, watched_at, created_at, poster_path)
               VALUES ('plex', 'movie', 'Movie 1 Rewatch', '1', '2024-02-01T10:00:00Z', '2024-02-01T10:00:00Z', 'shared.jpg')"""
        )
        cur.execute(
            """INSERT INTO watch_history (origin, media_type, title, tmdb_id, watched_at, created_at, poster_path)
               VALUES ('plex', 'movie', 'Movie 2', '2', '2024-03-01T10:00:00Z', '2024-03-01T10:00:00Z', 'unique.jpg')"""
        )
        id3 = cur.lastrowid
        conn.commit()
    finally:
        conn.close()

    monkeypatch.setattr(px, "unscrobble_plex", lambda item: False)
    r_fail = client.delete(f"/api/history/{id3}?sync_remote=true&scope=episode", headers=headers)
    assert r_fail.status_code == 200
    assert r_fail.json()["success"] is False
    assert os.path.exists(unique_poster)

    r_shared = client.delete(f"/api/history/{id1}?sync_remote=false&scope=episode", headers=headers)
    assert r_shared.json()["success"] is True
    assert os.path.exists(shared_poster)

    r_unique = client.delete(f"/api/history/{id3}?sync_remote=false&scope=episode", headers=headers)
    assert r_unique.json()["success"] is True
    assert not os.path.exists(unique_poster)


# =====================================================================
# 3. MANUAL ADD (episode, duplicate check, force_rewatch, sync_remote)
# =====================================================================

def test_manual_add_episode_duplicate_and_force_rewatch(server_env, monkeypatch):
    db = server_env["db"]
    md = server_env["metadata"]
    rh = server_env["routes_history"]
    client = server_env["client"]
    headers = server_env["auth_headers"]

    monkeypatch.setattr(
        md,
        "tmdb_get",
        lambda url, **kw: SimpleNamespace(
            status_code=200,
            json=lambda: (
                {"name": "The Bear", "first_air_date": "2022-06-23"}
                if "/season/" not in url
                else {"name": "Brigade", "runtime": 32}
            ),
        ),
    )
    monkeypatch.setattr(
        rh.requests,
        "get",
        lambda url, **kw: SimpleNamespace(status_code=200, json=lambda: {"MediaContainer": {}}),
    )

    body = {
        "media_type": "episode",
        "tmdb_id": 136315,
        "title": "The Bear",
        "season": 1,
        "episode": 3,
        "watched_at": "2024-01-15T20:00:00Z",
        "sync_remote": False,
    }

    r1 = client.post("/api/manual_add", headers=headers, json=body)
    assert r1.status_code == 200
    assert r1.json()["status"] == "success"

    r_dup = client.post("/api/manual_add", headers=headers, json=body)
    assert r_dup.status_code == 200
    assert r_dup.json()["status"] == "confirm_rewatch"

    r_rewatch = client.post(
        "/api/manual_add",
        headers=headers,
        json={**body, "watched_at": "2024-12-20T21:00:00Z", "force_rewatch": True},
    )
    assert r_rewatch.status_code == 200
    assert r_rewatch.json()["status"] == "success"

    conn = db.get_db_connection()
    count = conn.execute("SELECT COUNT(*) FROM watch_history WHERE show_tmdb_id = '136315'").fetchone()[0]
    conn.close()
    assert count == 2


def test_manual_add_with_sync_remote_triggers_plex_surgery(server_env, monkeypatch):
    md = server_env["metadata"]
    px = server_env["plex"]
    rh = server_env["routes_history"]
    client = server_env["client"]
    headers = server_env["auth_headers"]

    monkeypatch.setattr(rh.time, "sleep", lambda _s: None)
    monkeypatch.setattr(px, "get_plex_items_map", lambda *a, **kw: ([], []))
    monkeypatch.setattr(
        md,
        "tmdb_get",
        lambda url, **kw: SimpleNamespace(
            status_code=200,
            json=lambda: {"title": "Parasite", "release_date": "2019-05-30", "runtime": 132},
        ),
    )

    scrobble_urls = []

    def _fake_get(url, **kw):
        if "actions/scrobble" in url:
            scrobble_urls.append(url)
            return SimpleNamespace(status_code=200, text="OK")
        return SimpleNamespace(
            status_code=200,
            json=lambda: {
                "MediaContainer": {
                    "SearchResults": [
                        {
                            "SearchResult": [
                                {"Metadata": {"type": "movie", "title": "Parasite", "year": 2019, "ratingKey": "cloud_para", "guid": "plex://movie/cloud_para"}}
                            ]
                        }
                    ]
                }
            },
        )

    monkeypatch.setattr(rh.requests, "get", _fake_get)

    node_calls = [0]

    def _fake_nodes(meta_id, **kw):
        node_calls[0] += 1
        return [] if node_calls[0] == 1 else [{"id": "node_para_1", "date": "2026-12-17T00:00:00Z"}]

    monkeypatch.setattr(px, "get_plex_activity_nodes", _fake_nodes)

    mutated = []
    monkeypatch.setattr(
        px,
        "mutate_plex_activity",
        lambda node_id, action, watched_at_graphql=None, title="", **kw: (
            mutated.append((node_id, action, watched_at_graphql, title)),
            True,
        )[1],
    )

    resp = client.post(
        "/api/manual_add",
        headers=headers,
        json={
            "media_type": "movie",
            "tmdb_id": 496243,
            "title": "Parasite",
            "watched_at": "2023-04-05T22:00:00Z",
            "sync_remote": True,
        },
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "success"
    assert any("key=cloud_para" in u for u in scrobble_urls)
    assert mutated == [("node_para_1", "update_date", "2023-04-05T22:00:00.000Z", "Parasite")]


# =====================================================================
# 4. FIX MATCH (POST /api/history/fix_match)
# =====================================================================

def test_fix_match_movie_and_episode_series_scope_clears_old_ids(server_env, monkeypatch):
    """Regression E2: fix_match must clear stale imdb_id/tvdb_id on movies and episodes (item & series)."""
    db = server_env["db"]
    md = server_env["metadata"]
    client = server_env["client"]
    headers = server_env["auth_headers"]

    conn = db.get_db_connection()
    try:
        cur = conn.cursor()
        cur.execute(
            """INSERT INTO watch_history
               (origin, media_type, title, tmdb_id, imdb_id, tvdb_id, year, watched_at, created_at)
               VALUES ('plex', 'movie', 'Wrong Movie', '111', 'tt_stale', 'tvdb_stale', 1990,
                       '2024-01-01T10:00:00Z', '2024-01-01T10:00:00Z')"""
        )
        movie_id = cur.lastrowid
        conn.commit()
    finally:
        conn.close()

    ep_ids = _seed_show(db, seasons_eps=((1, 1), (1, 2)), show_tmdb="77777")

    async def _fake_dl(client, media_type, tmdb_id, show_tmdb_id, season, episode, title, show_title):
        if media_type == "movie":
            return {"title": "Right Movie", "show_title": None, "poster_path": "m_new.jpg", "fanart_path": "mf_new.jpg"}
        return {"title": f"Fixed E{episode}", "show_title": "Right Show", "poster_path": "s_new.jpg", "fanart_path": "sf_new.jpg"}

    async def _fake_fetch(client, url, headers=None):
        return {"title": "Right Movie", "release_date": "2024-05-01"}

    monkeypatch.setattr(md, "download_artwork_async", _fake_dl)
    monkeypatch.setattr(md, "fetch_json", _fake_fetch)

    r_mov = client.post(
        "/api/history/fix_match",
        headers=headers,
        json={"id": movie_id, "new_tmdb_id": 222, "media_type": "movie", "scope": "item"},
    )
    assert r_mov.status_code == 200
    assert r_mov.json()["updated"] == 1

    r_ep = client.post(
        "/api/history/fix_match",
        headers=headers,
        json={"id": ep_ids[(1, 1)], "new_tmdb_id": 88888, "media_type": "tv", "scope": "series"},
    )
    assert r_ep.status_code == 200
    assert r_ep.json()["updated"] == 2

    conn = db.get_db_connection()
    conn.row_factory = sqlite3.Row
    mov_row = dict(conn.execute("SELECT * FROM watch_history WHERE id = ?", (movie_id,)).fetchone())
    ep_rows = [dict(r) for r in conn.execute("SELECT * FROM watch_history WHERE media_type='episode' ORDER BY episode").fetchall()]
    conn.close()

    assert mov_row["tmdb_id"] == "222"
    assert mov_row["title"] == "Right Movie"
    assert mov_row["year"] == 2024
    assert mov_row["imdb_id"] is None
    assert mov_row["tvdb_id"] is None

    for row in ep_rows:
        assert row["show_tmdb_id"] == "88888"
        assert row["show_title"] == "Right Show"
        assert row["show_imdb_id"] is None
        assert row["show_tvdb_id"] is None
        assert row["imdb_id"] is None
        assert row["tvdb_id"] is None


# =====================================================================
# 5. FILTERS, STATS, CACHE CLEAN, CONFIG SAVE, UI CONFIG & LOGOUT
# =====================================================================

def test_history_filters_pagination_and_stats(server_env):
    db = server_env["db"]
    client = server_env["client"]
    headers = server_env["auth_headers"]

    conn = db.get_db_connection()
    try:
        conn.executemany(
            """INSERT INTO watch_history
               (origin, media_type, title, show_title, season, episode, watched_at, created_at, duration)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                ("plex", "movie", "Dune", None, None, None, "2023-03-10T20:00:00Z", "2023-03-10T20:00:00Z", 150),
                ("plex", "movie", "Dune: Part Two", None, None, None, "2024-03-15T20:00:00Z", "2024-03-15T20:00:00Z", 166),
                ("kodi", "episode", "Winter Is Coming", "Game of Thrones", 1, 1, "2024-07-01T21:00:00Z", "2024-07-01T21:00:00Z", 60),
                ("kodi", "episode", "The Kingsroad", "Game of Thrones", 1, 2, "2024-07-02T21:00:00Z", "2024-07-02T21:00:00Z", 60),
            ],
        )
        conn.commit()
    finally:
        conn.close()

    assert len(client.get("/api/history?type=movie", headers=headers).json()["items"]) == 2
    m3 = client.get("/api/history?year=2024&month=3", headers=headers).json()["items"]
    assert len(m3) == 1 and m3[0]["title"] == "Dune: Part Two"
    got = client.get("/api/history?search=Thrones", headers=headers).json()["items"]
    assert len(got) == 2
    page1 = client.get("/api/history?limit=2&offset=0", headers=headers).json()["items"]
    page2 = client.get("/api/history?limit=2&offset=2", headers=headers).json()["items"]
    assert len(page1) == 2 and len(page2) == 2
    assert page1[0]["id"] != page2[0]["id"]

    stats = client.get("/api/stats", headers=headers).json()
    assert stats["movies_count"] == 2
    assert stats["episodes_count"] == 2
    assert stats["episodes_hours"] == 2.0
    assert stats["available_years"] == ["2024", "2023"]


def test_cache_clean_deletes_only_orphan_images(server_env):
    cfg = server_env["config"]
    db = server_env["db"]
    client = server_env["client"]
    headers = server_env["auth_headers"]

    used_p = os.path.join(cfg.CACHE_PATH, "posters", "used.jpg")
    orphan_p = os.path.join(cfg.CACHE_PATH, "posters", "orphan.jpg")
    used_f = os.path.join(cfg.CACHE_PATH, "fanarts", "used_f.jpg")
    orphan_f = os.path.join(cfg.CACHE_PATH, "fanarts", "orphan_f.jpg")
    for p in (used_p, orphan_p, used_f, orphan_f):
        with open(p, "wb") as f:
            f.write(b"jpegdata")

    conn = db.get_db_connection()
    try:
        conn.execute(
            """INSERT INTO watch_history (origin, media_type, title, watched_at, created_at, poster_path, fanart_path)
               VALUES ('plex', 'movie', 'Keep Me', '2024-01-01T10:00:00Z', '2024-01-01T10:00:00Z', 'used.jpg', 'used_f.jpg')"""
        )
        conn.commit()
    finally:
        conn.close()

    resp = client.post("/api/cache/clean", headers=headers)
    assert resp.status_code == 200
    assert resp.json()["deleted"] == 2
    assert os.path.exists(used_p) and os.path.exists(used_f)
    assert not os.path.exists(orphan_p) and not os.path.exists(orphan_f)


def test_save_config_password_change_ui_config_version_and_logout(server_env, monkeypatch):
    rc = server_env["routes_config"]
    client = server_env["client"]
    headers = server_env["auth_headers"]

    monkeypatch.setattr(rc, "_check_plex_pass_sync", lambda *a, **kw: None)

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
            "master_password": "BrandNewPassword2026!",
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
    assert resp.json()["status"] == "success"

    assert client.post("/api/login", json={"password": server_env["password"]}).status_code == 401
    r_login = client.post("/api/login", json={"password": "BrandNewPassword2026!"})
    assert r_login.status_code == 200
    assert client.get("/api/history").status_code == 200

    ui_cfg = client.get("/api/ui_config").json()
    assert "app_version" in ui_cfg and ui_cfg["app_version"]

    r_out = client.post("/api/logout")
    assert r_out.status_code == 200
    assert client.get("/api/history").status_code == 401


def test_fix_match_recalculates_plex_guid_preserves_kodi_id_and_updates_created_at(server_env, monkeypatch):
    """Fix Match updates plex_guid via fresh Plex map, preserves kodi_id on same media_type, stores imdb_id, and refreshes created_at."""
    db = server_env["db"]
    md = server_env["metadata"]
    px = server_env["plex"]
    client = server_env["client"]
    headers = server_env["auth_headers"]

    conn = db.get_db_connection()
    cur = conn.cursor()
    cur.execute(
        """INSERT INTO watch_history
           (origin, media_type, title, tmdb_id, imdb_id, plex_guid, kodi_id, watched_at, created_at)
           VALUES ('plex', 'movie', 'Wrong 2010', '99999', 'tt9999999', 'plex://movie/OLD_WRONG', '55',
                   '2024-05-01T20:00:00Z', '2023-01-01T00:00:00Z')"""
    )
    row_id = cur.lastrowid
    conn.commit()
    conn.close()

    async def _fake_dl_async(http_client, media_type, tmdb_id, show_tmdb_id, season, episode, title, show_title):
        if media_type == "movie":
            return {"title": "Let the Right One In", "poster_path": "p_right.jpg", "fanart_path": "f_right.jpg"}
        return {"title": "Pilot", "show_title": "Right Show", "poster_path": "p_s.jpg", "fanart_path": "f_s.jpg"}

    async def _fake_fetch_json(http_client, url, headers=None):
        if "/movie/13310" in url:
            return {
                "title": "Let the Right One In",
                "release_date": "2008-10-24",
                "external_ids": {"imdb_id": "tt1139797"},
            }
        return {
            "name": "Right Show",
            "first_air_date": "2020-01-01",
            "external_ids": {"imdb_id": "tt2222222", "tvdb_id": 77777},
        }

    force_refresh_calls = []

    def _fake_plex_map(force_refresh=False):
        force_refresh_calls.append(force_refresh)
        return (
            [
                {
                    "title": "Let the Right One In",
                    "year": 2008,
                    "ratingKey": "404",
                    "guid": "plex://movie/NEW_RIGHT_2008",
                    "Guid": [{"id": "tmdb://13310"}, {"id": "imdb://tt1139797"}],
                }
            ],
            [],
        )

    monkeypatch.setattr(md, "download_artwork_async", _fake_dl_async)
    monkeypatch.setattr(md, "fetch_json", _fake_fetch_json)
    monkeypatch.setattr(px, "get_plex_items_map", _fake_plex_map)

    # 1. Movie -> Movie fix_match: refreshes plex_guid, preserves kodi_id, updates imdb_id & created_at
    r1 = client.post(
        "/api/history/fix_match",
        headers=headers,
        json={"id": row_id, "new_tmdb_id": 13310, "media_type": "movie"},
    )
    assert r1.status_code == 200 and r1.json()["updated"] == 1
    assert force_refresh_calls == [True]

    conn = db.get_db_connection()
    conn.row_factory = sqlite3.Row
    row = dict(conn.execute("SELECT * FROM watch_history WHERE id = ?", (row_id,)).fetchone())
    conn.close()

    assert row["tmdb_id"] == "13310"
    assert row["imdb_id"] == "tt1139797"
    assert row["plex_guid"] == "plex://movie/NEW_RIGHT_2008"
    assert row["kodi_id"] == 55  # preserved because media_type stayed movie!
    assert row["created_at"] > "2023-01-01T00:00:00Z"

    # 2. Movie -> Episode fix_match: media_type changed, so old movie kodi_id must be cleared
    r2 = client.post(
        "/api/history/fix_match",
        headers=headers,
        json={"id": row_id, "new_tmdb_id": 55555, "media_type": "tv", "season": 1, "episode": 1},
    )
    assert r2.status_code == 200 and r2.json()["updated"] == 1

    conn = db.get_db_connection()
    conn.row_factory = sqlite3.Row
    row2 = dict(conn.execute("SELECT * FROM watch_history WHERE id = ?", (row_id,)).fetchone())
    conn.close()

    assert row2["media_type"] == "episode"
    assert row2["show_tmdb_id"] == "55555"
    assert row2["show_imdb_id"] == "tt2222222"
    assert row2["show_tvdb_id"] == "77777"
    assert row2["kodi_id"] is None
    assert row2["plex_guid"] is None


def test_manual_add_checks_local_plex_first_and_verifies_cloud_ids(server_env, monkeypatch):
    """manual_add matches local Plex by TMDB ID first; on Cloud fallback, verifies candidate IDs via metadata.provider.plex.tv."""
    db = server_env["db"]
    md = server_env["metadata"]
    px = server_env["plex"]
    rh = server_env["routes_history"]
    client = server_env["client"]
    headers = server_env["auth_headers"]

    monkeypatch.setattr(
        md,
        "download_artwork_sync",
        lambda *a, **kw: {"title": "Fight Club", "poster_path": "p.jpg", "fanart_path": "f.jpg"},
    )
    monkeypatch.setattr(
        md,
        "tmdb_get",
        lambda url, **kw: SimpleNamespace(
            status_code=200,
            json=lambda: {
                "title": "Fight Club",
                "original_title": "Fight Club",
                "release_date": "1999-10-15",
                "runtime": 139,
                "external_ids": {"imdb_id": "tt0137523"},
            },
        ),
    )

    # Case 1: Found in local Plex -> must NOT query discover.provider.plex.tv
    cloud_calls = []
    monkeypatch.setattr(
        px,
        "get_plex_items_map",
        lambda: (
            [
                {
                    "title": "El club de la lucha",
                    "year": 1999,
                    "ratingKey": "77",
                    "guid": "plex://movie/LOCAL_550",
                    "duration": 8340000,
                    "Guid": [{"id": "tmdb://550"}, {"id": "imdb://tt0137523"}],
                }
            ],
            [],
        ),
    )
    monkeypatch.setattr(
        rh.requests,
        "get",
        lambda url, **kw: (cloud_calls.append(url), SimpleNamespace(status_code=200, json=lambda: {"MediaContainer": {}}))[1],
    )

    r_local = client.post(
        "/api/manual_add",
        headers=headers,
        json={
            "tmdb_id": 550,
            "media_type": "movie",
            "title": "Fight Club",
            "watched_at": "2024-01-10T20:00:00Z",
            "sync_remote": False,
        },
    )
    assert r_local.status_code == 200 and r_local.json()["status"] == "success"
    assert not any("discover.provider.plex.tv" in u for u in cloud_calls)

    conn = db.get_db_connection()
    conn.row_factory = sqlite3.Row
    row_local = dict(conn.execute("SELECT * FROM watch_history ORDER BY id DESC LIMIT 1").fetchone())
    conn.close()
    assert row_local["plex_guid"] == "plex://movie/LOCAL_550"
    assert row_local["imdb_id"] == "tt0137523"

    # Case 2: Not in local Plex -> Cloud returns wrong movie first (same year 1999) and right movie second
    monkeypatch.setattr(px, "get_plex_items_map", lambda: ([], []))

    def _fake_cloud_get(url, **kw):
        if "discover.provider.plex.tv" in url:
            return SimpleNamespace(
                status_code=200,
                json=lambda: {
                    "MediaContainer": {
                        "SearchResults": [
                            {
                                "SearchResult": [
                                    {
                                        "Metadata": {
                                            "title": "Wrong Movie 1999",
                                            "year": 1999,
                                            "ratingKey": "WRONG_KEY",
                                            "guid": "plex://movie/WRONG_KEY",
                                        }
                                    },
                                    {
                                        "Metadata": {
                                            "title": "Fight Club",
                                            "year": 1999,
                                            "ratingKey": "RIGHT_KEY",
                                            "guid": "plex://movie/CLOUD_550",
                                            "duration": 8340000,
                                        }
                                    },
                                ]
                            }
                        ]
                    }
                },
            )
        if "metadata.provider.plex.tv/library/metadata/WRONG_KEY" in url:
            return SimpleNamespace(
                status_code=200,
                json=lambda: {"MediaContainer": {"Metadata": [{"Guid": [{"id": "tmdb://999999"}]}]}},
            )
        if "metadata.provider.plex.tv/library/metadata/RIGHT_KEY" in url:
            return SimpleNamespace(
                status_code=200,
                json=lambda: {"MediaContainer": {"Metadata": [{"Guid": [{"id": "tmdb://550"}]}]}},
            )
        return SimpleNamespace(status_code=200, json=lambda: {"MediaContainer": {}})

    monkeypatch.setattr(rh.requests, "get", _fake_cloud_get)

    r_cloud = client.post(
        "/api/manual_add",
        headers=headers,
        json={
            "tmdb_id": 550,
            "media_type": "movie",
            "title": "Fight Club",
            "watched_at": "2024-02-10T20:00:00Z",
            "sync_remote": False,
            "force_rewatch": True,
        },
    )
    assert r_cloud.status_code == 200 and r_cloud.json()["status"] == "success"

    conn = db.get_db_connection()
    conn.row_factory = sqlite3.Row
    row_cloud = dict(conn.execute("SELECT * FROM watch_history ORDER BY id DESC LIMIT 1").fetchone())
    conn.close()
    assert row_cloud["plex_guid"] == "plex://movie/CLOUD_550"
