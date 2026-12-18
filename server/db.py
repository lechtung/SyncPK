import datetime
import sqlite3

import config

SCHEMA_VERSION = 2


def get_db_connection():
    conn = sqlite3.connect(config.DB_PATH, timeout=20, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def _ensure_column(cursor, table: str, col_name: str, col_def: str):
    existing = {row[1] for row in cursor.execute(f"PRAGMA table_info({table})").fetchall()}
    if col_name not in existing:
        cursor.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_def}")


def _run_migrations(cursor):
    """Applies ordered schema migrations tracked via SQLite PRAGMA user_version."""
    current_version = cursor.execute("PRAGMA user_version").fetchone()[0]

    if current_version < 1:
        # Ensure legacy databases created before PRAGMA user_version have all v1 columns
        for col_name, col_def in (
            ("created_at", "TEXT"),
            ("duration", "INTEGER DEFAULT 0"),
            ("poster_path", "TEXT"),
            ("fanart_path", "TEXT"),
            ("year", "INTEGER DEFAULT NULL"),
            ("show_year", "INTEGER DEFAULT NULL"),
        ):
            _ensure_column(cursor, "watch_history", col_name, col_def)
        cursor.execute("PRAGMA user_version = 1")

    if current_version < 2:
        for col_name, col_def in (
            ("imdb_id", "TEXT"),
            ("tvdb_id", "TEXT"),
            ("show_imdb_id", "TEXT"),
            ("show_tvdb_id", "TEXT"),
            ("year", "INTEGER DEFAULT NULL"),
            ("show_year", "INTEGER DEFAULT NULL"),
        ):
            _ensure_column(cursor, "deleted_history", col_name, col_def)
        cursor.execute("PRAGMA user_version = 2")


def init_db():
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS watch_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            media_type TEXT,
            title TEXT,
            show_title TEXT,
            season INTEGER,
            episode INTEGER,

            -- PLAYER INTERNAL IDS --
            plex_guid TEXT,
            plex_show_guid TEXT,
            kodi_id INTEGER,
            kodi_show_id INTEGER,

            -- GLOBAL IDS --
            imdb_id TEXT,
            tmdb_id TEXT,
            tvdb_id TEXT,
            show_imdb_id TEXT,
            show_tmdb_id TEXT,
            show_tvdb_id TEXT,

            watched_at TEXT,
            origin TEXT,
            created_at TEXT,
            duration INTEGER DEFAULT 0,
            poster_path TEXT,
            fanart_path TEXT,
            year INTEGER DEFAULT NULL,
            show_year INTEGER DEFAULT NULL
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS deleted_history (
            id INTEGER PRIMARY KEY,
            media_type TEXT,
            title TEXT,
            show_title TEXT,
            season INTEGER,
            episode INTEGER,
            tmdb_id TEXT,
            show_tmdb_id TEXT,
            imdb_id TEXT,
            tvdb_id TEXT,
            show_imdb_id TEXT,
            show_tvdb_id TEXT,
            year INTEGER DEFAULT NULL,
            show_year INTEGER DEFAULT NULL,
            deleted_at TEXT
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS deleted_history_acks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            deleted_history_id INTEGER NOT NULL,
            client_id TEXT NOT NULL,
            acked_at TEXT NOT NULL,
            UNIQUE(deleted_history_id, client_id)
        )
    """)

    _run_migrations(cursor)

    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_deleted_acks_client
        ON deleted_history_acks(client_id, deleted_history_id)
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_watch_history_imdb ON watch_history(imdb_id)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_watch_history_tvdb ON watch_history(tvdb_id)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_watch_history_show_tmdb ON watch_history(show_tmdb_id, season, episode)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_watch_history_show_title ON watch_history(show_title, season, episode)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_watch_history_kodi_id ON watch_history(kodi_id)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_watch_history_tmdb ON watch_history(tmdb_id)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_watch_history_plex_guid ON watch_history(plex_guid)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_watch_history_watched_at ON watch_history(watched_at)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_watch_history_created_at ON watch_history(created_at)")

    cursor.execute("""
        CREATE TRIGGER IF NOT EXISTS trg_cleanup_deleted_movie
        AFTER INSERT ON watch_history
        WHEN new.media_type = 'movie'
        BEGIN
            DELETE FROM deleted_history
            WHERE media_type = 'movie'
              AND (tmdb_id = new.tmdb_id OR (tmdb_id IS NULL AND title = new.title));
        END;
    """)
    cursor.execute("""
        CREATE TRIGGER IF NOT EXISTS trg_cleanup_deleted_episode
        AFTER INSERT ON watch_history
        WHEN new.media_type = 'episode'
        BEGIN
            DELETE FROM deleted_history
            WHERE media_type = 'episode'
              AND (show_tmdb_id = new.show_tmdb_id OR (show_tmdb_id IS NULL AND show_title = new.show_title))
              AND season = new.season
              AND episode = new.episode;
        END;
    """)

    # Cleanup old tombstones based on retention setting
    try:
        tombstone_cutoff = (
            datetime.datetime.now(datetime.timezone.utc)
            - datetime.timedelta(days=config.DELETED_HISTORY_RETENTION_DAYS)
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
        cursor.execute("DELETE FROM deleted_history WHERE deleted_at < ?", (tombstone_cutoff,))
    except Exception as e:
        print(f"Error cleaning up tombstones: {e}")

    conn.commit()
    conn.close()

