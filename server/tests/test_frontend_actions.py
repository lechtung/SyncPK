import os
import sqlite3
from collections import Counter
from types import SimpleNamespace

import pytest


def _seed_show(main_mod, seasons_eps=((1, 1), (1, 2), (1, 3), (1, 4), (2, 1), (2, 2)), show_tmdb="90001"):
    """Inserts a multi-season TV show into watch_history and returns {(season, ep): row_id}."""
    conn = main_mod.get_db_connection()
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


def _get_watched_map(main_mod, show_tmdb="90001"):
    conn = main_mod.get_db_connection()
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT season, episode, watched_at, created_at FROM watch_history WHERE show_tmdb_id = ? ORDER BY season, episode",
            (show_tmdb,),
        ).fetchall()
        return {(r["season"], r["episode"]): dict(r) for r in rows}
    finally:
        conn.close()


def _patch_fast_update(monkeypatch, main_mod, cloud_eps=None, surgery_result=True):
    """Mocks sleep, Plex Cloud episode listing, and perform_plex_surgery for instant deterministic tests."""
    surgery_log = []
    monkeypatch.setattr(main_mod.time, "sleep", lambda _s: None)
    monkeypatch.setattr(main_mod, "get_cloud_episodes_for_scope", lambda *a, **kw: list(cloud_eps or []))
    monkeypatch.setattr(
        main_mod,
        "perform_plex_surgery",
        lambda item, watched_str, main_loop=None: (surgery_log.append((item.get("title"), watched_str)), surgery_result)[1],
    )
    return surgery_log


# =====================================================================
# 1. DATE EDITING (PUT /api/history/{id}) - ALL SCOPES & DISTRIBUTIONS
# =====================================================================

def test_edit_single_movie_date_local_remote_and_surgery_failure(server_env, monkeypatch):
    m = server_env["main"]
    client = server_env["client"]
    headers = server_env["auth_headers"]

    conn = m.get_db_connection()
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

    # 1. Local only (sync_remote=False): updates watched_at without calling perform_plex_surgery
    surgery_log = _patch_fast_update(monkeypatch, m, surgery_result=True)
    r1 = client.put(
        f"/api/history/{movie_id}",
        headers=headers,
        json={"watched_at": "2024-04-10T21:30:00.000Z", "scope": "episode", "sync_remote": False},
    )
    assert r1.status_code == 200
    assert surgery_log == []
    conn = m.get_db_connection()
    watched = conn.execute("SELECT watched_at FROM watch_history WHERE id = ?", (movie_id,)).fetchone()[0]
    conn.close()
    assert watched == "2024-04-10T21:30:00Z"

    # 2. Remote surgery succeeds (sync_remote=True): calls surgery & updates DB
    surgery_log = _patch_fast_update(monkeypatch, m, surgery_result=True)
    r2 = client.put(
        f"/api/history/{movie_id}",
        headers=headers,
        json={"watched_at": "2024-05-15T19:00:00Z", "scope": "episode", "sync_remote": True},
    )
    assert r2.status_code == 200
    assert surgery_log == [("Oppenheimer", "2024-05-15T19:00:00Z")]
    conn = m.get_db_connection()
    watched = conn.execute("SELECT watched_at FROM watch_history WHERE id = ?", (movie_id,)).fetchone()[0]
    conn.close()
    assert watched == "2024-05-15T19:00:00Z"

    # 3. Remote surgery fails: DB date MUST NOT change
    _patch_fast_update(monkeypatch, m, surgery_result=False)
    r3 = client.put(
        f"/api/history/{movie_id}",
        headers=headers,
        json={"watched_at": "2024-06-20T19:00:00Z", "scope": "episode", "sync_remote": True},
    )
    assert r3.status_code == 200
    conn = m.get_db_connection()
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
    m = server_env["main"]
    client = server_env["client"]
    headers = server_env["auth_headers"]
    ids = _seed_show(m)
    _patch_fast_update(monkeypatch, m)

    target_id = ids[(1, 3)]
    resp = client.put(
        f"/api/history/{target_id}",
        headers=headers,
        json={"watched_at": "2024-07-01T10:00:00Z", "scope": scope, "dist_mode": "same", "sync_remote": False},
    )
    assert resp.status_code == 200

    wmap = _get_watched_map(m)
    for key, row in wmap.items():
        if key in expected_updated:
            assert row["watched_at"].startswith("2024-07-01")
        else:
            assert row["watched_at"] == "2020-01-01T12:00:00Z"


@pytest.mark.parametrize("order", ["asc", "desc"])
def test_edit_distribution_same_date_asc_and_desc(server_env, monkeypatch, order):
    """dist_mode=same puts all episodes on the same calendar day with ascending or descending timestamps."""
    m = server_env["main"]
    client = server_env["client"]
    headers = server_env["auth_headers"]
    ids = _seed_show(m, seasons_eps=((1, 1), (1, 2), (1, 3), (1, 4)))
    _patch_fast_update(monkeypatch, m)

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

    wmap = _get_watched_map(m)
    dates = [wmap[(1, e)]["watched_at"] for e in (1, 2, 3, 4)]
    assert all(d.startswith("2024-08-10") for d in dates)
    assert dates == sorted(dates)


def test_edit_distribution_fixed_per_day_asc_and_desc(server_env, monkeypatch):
    """dist_mode=fixed with eps_per_day=2 across 5 episodes: asc moves forward, desc moves backward."""
    m = server_env["main"]
    client = server_env["client"]
    headers = server_env["auth_headers"]
    ids = _seed_show(m, seasons_eps=((1, 1), (1, 2), (1, 3), (1, 4), (1, 5)))
    _patch_fast_update(monkeypatch, m)

    # ASC: start 2024-05-10 -> E1,E2 on May 10; E3,E4 on May 11; E5 on May 12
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
    wmap = _get_watched_map(m)
    assert [wmap[(1, e)]["watched_at"][:10] for e in range(1, 6)] == [
        "2024-05-10", "2024-05-10", "2024-05-11", "2024-05-11", "2024-05-12",
    ]

    # DESC (below date): anchor 2024-05-10 -> E5,E4 on May 10; E3,E2 on May 09; E1 on May 08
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
    wmap_desc = _get_watched_map(m)
    assert [wmap_desc[(1, e)]["watched_at"][:10] for e in range(1, 6)] == [
        "2024-05-08", "2024-05-09", "2024-05-09", "2024-05-10", "2024-05-10",
    ]


@pytest.mark.parametrize("order", ["asc", "desc"])
def test_edit_distribution_random_per_day_asc_and_desc(server_env, monkeypatch, order):
    """dist_mode=random (eps_min=1, eps_max=3) assigns all 6 episodes in valid chronological order."""
    m = server_env["main"]
    client = server_env["client"]
    headers = server_env["auth_headers"]
    ids = _seed_show(m, seasons_eps=tuple((1, e) for e in range(1, 7)))
    _patch_fast_update(monkeypatch, m)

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

    wmap = _get_watched_map(m)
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
    m = server_env["main"]
    client = server_env["client"]
    headers = server_env["auth_headers"]
    ids = _seed_show(m, seasons_eps=tuple((1, e) for e in range(1, 7)))
    _patch_fast_update(monkeypatch, m)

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

    wmap = _get_watched_map(m)
    timestamps = [wmap[(1, e)]["watched_at"] for e in range(1, 7)]
    days = [ts[:10] for ts in timestamps]

    assert timestamps == sorted(timestamps)
    assert all(expected_min <= d <= expected_max for d in days)
    if between_type == "fixed":
        assert Counter(days) == {"2024-03-01": 2, "2024-03-02": 2, "2024-03-03": 2}


def test_edit_season_creates_missing_episodes_from_plex_cloud(server_env, monkeypatch):
    """Editing a full season when Plex Cloud returns episodes not yet in DB inserts them with distributed dates."""
    m = server_env["main"]
    client = server_env["client"]
    headers = server_env["auth_headers"]
    # Only S01E01 exists locally in DB
    ids = _seed_show(m, seasons_eps=((1, 1),))

    cloud_eps = [
        {"parentIndex": 1, "index": 1, "title": "S01E01", "guid": "plex://episode/ts_s1e1", "duration": 2700000, "Guid": []},
        {"parentIndex": 1, "index": 2, "title": "S01E02", "guid": "plex://episode/ts_s1e2", "duration": 2700000, "Guid": [{"id": "tmdb://5552"}]},
        {"parentIndex": 1, "index": 3, "title": "S01E03", "guid": "plex://episode/ts_s1e3", "duration": 2700000, "Guid": [{"id": "tmdb://5553"}]},
    ]
    surgery_log = _patch_fast_update(monkeypatch, m, cloud_eps=cloud_eps, surgery_result=True)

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

    wmap = _get_watched_map(m)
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
    m = server_env["main"]
    client = server_env["client"]
    headers = server_env["auth_headers"]
    ids = _seed_show(m)
    monkeypatch.setattr(m, "get_cloud_episodes_for_scope", lambda *a, **kw: [])

    resp = client.delete(f"/api/history/{ids[(1, 3)]}?scope={scope}&sync_remote=false", headers=headers)
    assert resp.status_code == 200
    assert resp.json()["success"] is True

    remaining = set(_get_watched_map(m).keys())
    assert remaining == expected_remaining

    conn = m.get_db_connection()
    tombstones = conn.execute("SELECT COUNT(*) FROM deleted_history").fetchone()[0]
    conn.close()
    assert tombstones == 0


def test_delete_remote_failure_preserves_db_and_artwork_cleanup_respects_shared_files(server_env, monkeypatch):
    """If unscrobble_plex fails, row is kept; deleting unreferenced poster deletes file, shared poster is kept."""
    m = server_env["main"]
    client = server_env["client"]
    headers = server_env["auth_headers"]

    shared_poster = os.path.join(m.CACHE_PATH, "posters", "shared.jpg")
    unique_poster = os.path.join(m.CACHE_PATH, "posters", "unique.jpg")
    with open(shared_poster, "wb") as f:
        f.write(b"img1")
    with open(unique_poster, "wb") as f:
        f.write(b"img2")

    conn = m.get_db_connection()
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

    # Remote failure -> row NOT deleted
    monkeypatch.setattr(m, "unscrobble_plex", lambda item: False)
    r_fail = client.delete(f"/api/history/{id3}?sync_remote=true&scope=episode", headers=headers)
    assert r_fail.status_code == 200
    assert r_fail.json()["success"] is False
    assert os.path.exists(unique_poster)

    # Deleting Movie 1 (shared poster still used by Movie 1 Rewatch) -> keeps shared.jpg
    r_shared = client.delete(f"/api/history/{id1}?sync_remote=false&scope=episode", headers=headers)
    assert r_shared.json()["success"] is True
    assert os.path.exists(shared_poster)

    # Deleting Movie 2 (unique poster) -> removes unique.jpg
    r_unique = client.delete(f"/api/history/{id3}?sync_remote=false&scope=episode", headers=headers)
    assert r_unique.json()["success"] is True
    assert not os.path.exists(unique_poster)


# =====================================================================
# 3. MANUAL ADD (episode, duplicate check, force_rewatch, sync_remote)
# =====================================================================

def test_manual_add_episode_duplicate_and_force_rewatch(server_env, monkeypatch):
    m = server_env["main"]
    client = server_env["client"]
    headers = server_env["auth_headers"]

    monkeypatch.setattr(
        m,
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
        m.requests,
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

    # Without force_rewatch -> returns confirm_rewatch warning, does NOT insert 2nd row
    r_dup = client.post("/api/manual_add", headers=headers, json=body)
    assert r_dup.status_code == 200
    assert r_dup.json()["status"] == "confirm_rewatch"

    # With force_rewatch=True -> inserts 2nd row
    r_rewatch = client.post(
        "/api/manual_add",
        headers=headers,
        json={**body, "watched_at": "2024-12-20T21:00:00Z", "force_rewatch": True},
    )
    assert r_rewatch.status_code == 200
    assert r_rewatch.json()["status"] == "success"

    conn = m.get_db_connection()
    count = conn.execute("SELECT COUNT(*) FROM watch_history WHERE show_tmdb_id = '136315'").fetchone()[0]
    conn.close()
    assert count == 2


def test_manual_add_with_sync_remote_triggers_plex_surgery(server_env, monkeypatch):
    m = server_env["main"]
    client = server_env["client"]
    headers = server_env["auth_headers"]

    monkeypatch.setattr(m.time, "sleep", lambda _s: None)
    monkeypatch.setattr(
        m,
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

    monkeypatch.setattr(m.requests, "get", _fake_get)

    # First call (check existing) -> no nodes; second call (after cloud scrobble) -> returns new node
    node_calls = [0]

    def _fake_nodes(meta_id, **kw):
        node_calls[0] += 1
        return [] if node_calls[0] == 1 else [{"id": "node_para_1", "date": "2026-12-17T00:00:00Z"}]

    monkeypatch.setattr(m, "get_plex_activity_nodes", _fake_nodes)

    mutated = []
    monkeypatch.setattr(
        m,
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
    m = server_env["main"]
    client = server_env["client"]
    headers = server_env["auth_headers"]

    # Seed 1 wrongly matched movie and 2 wrongly matched episodes
    conn = m.get_db_connection()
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

    ep_ids = _seed_show(m, seasons_eps=((1, 1), (1, 2)), show_tmdb="77777")

    async def _fake_dl(client, media_type, tmdb_id, show_tmdb_id, season, episode, title, show_title):
        if media_type == "movie":
            return {"title": "Right Movie", "show_title": None, "poster_path": "m_new.jpg", "fanart_path": "mf_new.jpg"}
        return {"title": f"Fixed E{episode}", "show_title": "Right Show", "poster_path": "s_new.jpg", "fanart_path": "sf_new.jpg"}

    async def _fake_fetch(client, url, headers=None):
        return {"title": "Right Movie", "release_date": "2024-05-01"}

    monkeypatch.setattr(m, "download_artwork_async", _fake_dl)
    monkeypatch.setattr(m, "fetch_json", _fake_fetch)

    # 1. Fix movie
    r_mov = client.post(
        "/api/history/fix_match",
        headers=headers,
        json={"id": movie_id, "new_tmdb_id": 222, "media_type": "movie", "scope": "item"},
    )
    assert r_mov.status_code == 200
    assert r_mov.json()["updated"] == 1

    # 2. Fix entire series
    r_ep = client.post(
        "/api/history/fix_match",
        headers=headers,
        json={"id": ep_ids[(1, 1)], "new_tmdb_id": 88888, "media_type": "tv", "scope": "series"},
    )
    assert r_ep.status_code == 200
    assert r_ep.json()["updated"] == 2

    conn = m.get_db_connection()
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
    m = server_env["main"]
    client = server_env["client"]
    headers = server_env["auth_headers"]

    conn = m.get_db_connection()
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

    # Filter by type=movie
    assert len(client.get("/api/history?type=movie", headers=headers).json()["items"]) == 2
    # Filter by year=2024 & month=3
    m3 = client.get("/api/history?year=2024&month=3", headers=headers).json()["items"]
    assert len(m3) == 1 and m3[0]["title"] == "Dune: Part Two"
    # Search by show_title
    got = client.get("/api/history?search=Thrones", headers=headers).json()["items"]
    assert len(got) == 2
    # Pagination
    page1 = client.get("/api/history?limit=2&offset=0", headers=headers).json()["items"]
    page2 = client.get("/api/history?limit=2&offset=2", headers=headers).json()["items"]
    assert len(page1) == 2 and len(page2) == 2
    assert page1[0]["id"] != page2[0]["id"]

    # Stats
    stats = client.get("/api/stats", headers=headers).json()
    assert stats["movies_count"] == 2
    assert stats["episodes_count"] == 2
    assert stats["episodes_hours"] == 2.0
    assert stats["available_years"] == ["2024", "2023"]


def test_cache_clean_deletes_only_orphan_images(server_env):
    m = server_env["main"]
    client = server_env["client"]
    headers = server_env["auth_headers"]

    used_p = os.path.join(m.CACHE_PATH, "posters", "used.jpg")
    orphan_p = os.path.join(m.CACHE_PATH, "posters", "orphan.jpg")
    used_f = os.path.join(m.CACHE_PATH, "fanarts", "used_f.jpg")
    orphan_f = os.path.join(m.CACHE_PATH, "fanarts", "orphan_f.jpg")
    for p in (used_p, orphan_p, used_f, orphan_f):
        with open(p, "wb") as f:
            f.write(b"jpegdata")

    conn = m.get_db_connection()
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
    m = server_env["main"]
    client = server_env["client"]
    headers = server_env["auth_headers"]

    # Avoid hitting real Plex.tv when checking Plex Pass during save_config
    monkeypatch.setattr(m.requests, "get", lambda *a, **kw: SimpleNamespace(status_code=500, json=lambda: {}))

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

    # Old password fails, new password logs in
    assert client.post("/api/login", json={"password": server_env["password"]}).status_code == 401
    r_login = client.post("/api/login", json={"password": "BrandNewPassword2026!"})
    assert r_login.status_code == 200
    assert client.get("/api/history").status_code == 200

    # UI config exposes app_version
    ui_cfg = client.get("/api/ui_config").json()
    assert "app_version" in ui_cfg and ui_cfg["app_version"]

    # Logout clears session cookie
    r_out = client.post("/api/logout")
    assert r_out.status_code == 200
    assert client.get("/api/history").status_code == 401
