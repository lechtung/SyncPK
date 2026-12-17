import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from matching import classify_watch, find_existing_rows, normalize_kodi_ids  # noqa: E402

SCHEMA = """
CREATE TABLE watch_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT, media_type TEXT, title TEXT, show_title TEXT,
    season INTEGER, episode INTEGER, imdb_id TEXT, tmdb_id TEXT, tvdb_id TEXT,
    show_imdb_id TEXT, show_tmdb_id TEXT, show_tvdb_id TEXT, watched_at TEXT, year INTEGER)
"""


@pytest.fixture
def cur():
    conn = sqlite3.connect(":memory:")
    conn.execute(SCHEMA)
    return conn.cursor()


def add(cur, **kw):
    cols = ",".join(kw)
    marks = ",".join("?" * len(kw))
    cur.execute(f"INSERT INTO watch_history ({cols}) VALUES ({marks})", tuple(kw.values()))


def test_movie_by_tmdb(cur):
    add(cur, media_type="movie", title="A", tmdb_id="1", watched_at="2024-01-01T10:00:00Z")
    assert len(find_existing_rows(cur, "movie", tmdb_id="1")) == 1


def test_movie_falls_back_to_imdb(cur):
    add(cur, media_type="movie", title="A", imdb_id="tt1", watched_at="2024-01-01T10:00:00Z")
    assert len(find_existing_rows(cur, "movie", tmdb_id="999", imdb_id="tt1")) == 1


def test_movie_title_and_year(cur):
    add(cur, media_type="movie", title="Dune", year=1984, watched_at="2024-01-01T10:00:00Z")
    assert find_existing_rows(cur, "movie", title="Dune", year=2021) == []
    assert len(find_existing_rows(cur, "movie", title="Dune", year=1985)) == 1


def test_episode_by_show_tvdb_and_numbers(cur):
    add(cur, media_type="episode", show_title="S", show_tvdb_id="7", season=1, episode=2,
        watched_at="2024-01-01T10:00:00Z")
    assert len(find_existing_rows(cur, "episode", show_tvdb_id="7", season="1", episode="2")) == 1
    assert find_existing_rows(cur, "episode", show_tvdb_id="7", season=1, episode=3) == []


def test_episode_never_matches_a_movie(cur):
    add(cur, media_type="movie", title="Pilot", tmdb_id="5", watched_at="2024-01-01T10:00:00Z")
    assert find_existing_rows(cur, "episode", tmdb_id="5") == []


def test_same_title_other_show_does_not_match(cur):
    add(cur, media_type="episode", show_title="Show A", title="Pilot", season=1, episode=1,
        watched_at="2024-01-01T10:00:00Z")
    assert find_existing_rows(cur, "episode", show_title="Show B", season=1, episode=1, title="Pilot") == []


def test_classify_same_day_is_update():
    rows = [(2, "2024-03-02T10:00:00Z"), (1, "2024-01-01T10:00:00Z")]
    assert classify_watch(rows, "2024-01-01T23:00:00Z", False) == ("update", 1)


def test_classify_other_day_is_rewatch():
    assert classify_watch([(1, "2024-01-01T10:00:00Z")], "2024-02-01T10:00:00Z", False) == ("insert", None)


def test_classify_bulk_never_rewatch():
    assert classify_watch([(1, "2024-01-01T10:00:00Z")], "2024-02-01T10:00:00Z", True) == ("update", 1)


def test_classify_no_rows_inserts():
    assert classify_watch([], "2024-02-01T10:00:00Z", False) == ("insert", None)


def test_normalize_kodi_ids():
    assert normalize_kodi_ids({"imdb": "tt1", "tmdb": 5}) == ("tt1", "5", None)
    assert normalize_kodi_ids({}, "tt9") == ("tt9", None, None)
    assert normalize_kodi_ids({}, "12345") == (None, "12345", None)
    assert normalize_kodi_ids({"tvdb": "77"}, "12345") == (None, None, "77")

