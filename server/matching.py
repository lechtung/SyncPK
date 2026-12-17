"""Pure helpers that decide whether an incoming watch event already exists in
watch_history. No globals and no network access, so they are easy to test."""


def same_day(date_a, date_b):
    """True if both ISO strings exist and fall on the same (UTC) day."""
    return bool(date_a) and bool(date_b) and str(date_a)[:10] == str(date_b)[:10]


def _to_int(value):
    try:
        if value is None or value == "":
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


def normalize_kodi_ids(unique_ids, imdbnumber=None):
    """Return (imdb, tmdb, tvdb) from Kodi's uniqueid dict plus the legacy
    'imdbnumber' field. A legacy value that does not start with 'tt' is only
    trusted as a TMDB id when Kodi gave no other id at all."""
    unique_ids = unique_ids or {}
    imdb = unique_ids.get("imdb")
    tmdb = unique_ids.get("tmdb")
    tvdb = unique_ids.get("tvdb")
    if imdbnumber and not imdb:
        legacy = str(imdbnumber)
        if legacy.startswith("tt"):
            imdb = legacy
        elif not tmdb and not tvdb:
            tmdb = legacy
    return (
        str(imdb) if imdb else None,
        str(tmdb) if tmdb else None,
        str(tvdb) if tvdb else None,
    )


def find_existing_rows(cursor, media_type, tmdb_id=None, imdb_id=None, tvdb_id=None,
                       show_tmdb_id=None, show_imdb_id=None, show_tvdb_id=None,
                       show_title=None, season=None, episode=None,
                       title=None, year=None):
    """Find the watch_history rows that are the same movie/episode.

    Cascade, most reliable first:
      movie  : tmdb -> imdb -> tvdb -> title + year (+-1) -> title (only if no year)
      episode: episode ids -> show ids + season + episode -> show title + season + episode
    Returns a list of (id, watched_at), newest first. Empty list if not found."""
    order = " ORDER BY watched_at DESC, id DESC"

    def _run(where, args):
        cursor.execute("SELECT id, watched_at FROM watch_history WHERE " + where + order, args)
        return cursor.fetchall()

    season = _to_int(season)
    episode = _to_int(episode)
    year = _to_int(year)
    id_cols = (("tmdb_id", tmdb_id), ("imdb_id", imdb_id), ("tvdb_id", tvdb_id))

    if media_type == "movie":
        for col, val in id_cols:
            if val:
                rows = _run("media_type='movie' AND " + col + "=?", (str(val),))
                if rows:
                    return rows
        if title:
            if year:
                return _run(
                    "media_type='movie' AND title=? AND (year IS NULL OR ABS(year - ?) <= 1)",
                    (title, year),
                )
            return _run("media_type='movie' AND title=?", (title,))
        return []

    # episode
    for col, val in id_cols:
        if val:
            rows = _run("media_type='episode' AND " + col + "=?", (str(val),))
            if rows:
                return rows
    if season is not None and episode is not None:
        show_cols = (("show_tmdb_id", show_tmdb_id), ("show_imdb_id", show_imdb_id),
                     ("show_tvdb_id", show_tvdb_id))
        for col, val in show_cols:
            if val:
                rows = _run(
                    "media_type='episode' AND " + col + "=? AND season=? AND episode=?",
                    (str(val), season, episode),
                )
                if rows:
                    return rows
        if show_title:
            return _run(
                "media_type='episode' AND show_title=? AND season=? AND episode=?",
                (show_title, season, episode),
            )
    return []


def classify_watch(rows, watched_at, is_bulk):
    """Decide what to do with an incoming watch event.

    Returns ("update", row_id) -> only refresh ids/metadata of that row
            ("insert", None)   -> create a new row (first watch, or a re-watch)
    Rules: any row on the same day => update; no rows => insert;
    rows only on other days => re-watch => insert, except in bulk imports
    (a bulk import never creates re-watches)."""
    if not rows:
        return "insert", None
    for row_id, row_date in rows:
        if same_day(row_date, watched_at):
            return "update", row_id
    if is_bulk:
        return "update", rows[0][0]
    return "insert", None

