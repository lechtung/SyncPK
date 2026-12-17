import asyncio
import datetime
import json
import os
import queue
import re
import sqlite3
import threading
import time

import httpx
import requests

import config
import metadata
import plex
from db import get_db_connection
from matching import classify_watch, find_existing_rows, normalize_kodi_ids

# --- BACKGROUND WORKER FOR HISTORICAL KODI -> PLEX DATE SURGERY ---
_kodi_plex_surgery_queue = queue.Queue()
_kodi_plex_surgery_started = False
_kodi_plex_surgery_lock = threading.Lock()


def _kodi_plex_surgery_worker():
    """Processes historical Kodi->Plex watches sequentially in the background:
    1) Plex Cloud scrobble + GraphQL updateActivity with the exact watched_at date.
    2) Local Plex /:/scrobble so the local library shows the watched state immediately."""
    while True:
        job = _kodi_plex_surgery_queue.get()
        try:
            title = job.get("title") or ""
            watched_at = job.get("watched_at")
            plex_guid = job.get("plex_guid")
            plex_rating_key = job.get("plex_rating_key")
            is_rewatch = job.get("is_rewatch", False)

            if plex_guid and watched_at:
                if is_rewatch:
                    metadata_id = plex_guid.split("/")[-1]
                    cloud_headers = {
                        "Accept": "application/json",
                        "Content-Type": "application/json",
                        "x-plex-client-identifier": config.PLEX_CLIENT_ID,
                        "x-plex-token": config.PLEX_TOKEN,
                    }
                    try:
                        sc_url = f"https://metadata.provider.plex.tv/actions/scrobble?key={metadata_id}&identifier=tv.plex.provider.metadata"
                        requests.get(sc_url, headers=cloud_headers, timeout=10)
                        time.sleep(3)
                    except Exception as e:
                        print(
                            f"⚠️ [Kodi→Plex Surgery] Error creando nuevo scrobble Cloud para '{title}': "
                            f"{config.sanitize_log(str(e))}"
                        )
                    ref_item = {
                        "plex_guid": plex_guid,
                        "title": title,
                        "watched_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    }
                else:
                    ref_item = {"plex_guid": plex_guid, "title": title, "watched_at": watched_at}

                ok = plex.perform_plex_surgery(ref_item, watched_at)
                if not ok:
                    print(f"⚠️ [Kodi→Plex Surgery] No se pudo fijar la fecha {watched_at} en Plex Cloud para '{title}'")

            if plex_rating_key:
                try:
                    r_sc = requests.get(
                        f"{config.PLEX_URL}/:/scrobble?identifier=com.plexapp.plugins.library&key={plex_rating_key}",
                        headers=config.plex_headers,
                        timeout=5,
                    )
                    if r_sc.status_code == 200:
                        print(f"✅ [Kodi→Plex] Marcado local tras cirugía ({watched_at}): '{title}'")
                    else:
                        print(f"⚠️ [Kodi→Plex] Plex local respondió HTTP {r_sc.status_code} para '{title}'")
                except Exception as e:
                    print(f"⚠️ [Kodi→Plex] Scrobble local fallido para '{title}': {config.sanitize_log(str(e))}")

            time.sleep(0.75)
        except Exception as e:
            print(f"❌ [Kodi→Plex Surgery] Error inesperado: {config.sanitize_log(str(e))}")
        finally:
            _kodi_plex_surgery_queue.task_done()


def _enqueue_kodi_plex_surgery(title, watched_at, plex_guid, plex_rating_key, is_rewatch=False):
    global _kodi_plex_surgery_started
    with _kodi_plex_surgery_lock:
        if not _kodi_plex_surgery_started:
            t = threading.Thread(target=_kodi_plex_surgery_worker, daemon=True)
            t.start()
            _kodi_plex_surgery_started = True
    _kodi_plex_surgery_queue.put(
        {
            "title": title,
            "watched_at": watched_at,
            "plex_guid": plex_guid,
            "plex_rating_key": plex_rating_key,
            "is_rewatch": is_rewatch,
        }
    )


# --- PAYLOAD PROCESSORS (PLEX & KODI) ---


def process_plex_payload(payload, cursor, is_bulk=False):
    if os.getenv("DEBUG") == "true":
        print(f"[DEBUG] process_plex_payload: Processing webhook event '{payload.get('event')}'")

    account = payload.get("Account", {})
    if account:
        my_id = plex.get_my_plex_account_id()
        if my_id and str(account.get("id", "")) != my_id:
            print(f"⏭️ Webhook ignorado: pertenece a otra cuenta ({account.get('title')})")
            return False

    if payload.get("event") != "media.scrobble":
        return False

    meta = payload.get("Metadata", {})
    media_type = meta.get("type")
    if media_type not in ["movie", "episode"]:
        return False
    title = meta.get("title")
    plex_guid = meta.get("guid")

    watched_at_payload = meta.get("watched_at")
    is_live_event = not watched_at_payload and not is_bulk

    watched_at = watched_at_payload
    if not watched_at:
        watched_at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    now_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    duration = int(meta.get("duration", 0)) // 60000
    year = meta.get("year")
    show_year = meta.get("show_year")

    imdb_id, tmdb_id, tvdb_id = plex.extract_ids(meta.get("Guid", []))

    show_title = season = episode = plex_show_guid = None
    show_imdb_id = show_tmdb_id = show_tvdb_id = None

    if media_type == "episode":
        show_title = meta.get("grandparentTitle")
        season = meta.get("parentIndex")
        episode = meta.get("index")
        plex_show_guid = meta.get("grandparentGuid")
        grandparent_key = meta.get("grandparentKey")

        grandparent_guids = meta.get("grandparentGuids")
        if grandparent_guids:
            show_imdb_id, show_tmdb_id, show_tvdb_id = plex.extract_ids(grandparent_guids)
        elif grandparent_key:
            show_imdb_id, show_tmdb_id, show_tvdb_id = plex.get_show_ids_from_plex(grandparent_key)

    rows = find_existing_rows(
        cursor,
        media_type,
        tmdb_id=tmdb_id,
        imdb_id=imdb_id,
        tvdb_id=tvdb_id,
        show_tmdb_id=show_tmdb_id,
        show_imdb_id=show_imdb_id,
        show_tvdb_id=show_tvdb_id,
        show_title=show_title,
        season=season,
        episode=episode,
        title=title,
        year=year,
    )
    decision, existing_id = classify_watch(rows, watched_at, is_bulk)

    if decision == "update" and is_live_event:
        print(f"🔁 Ignorando duplicado del mismo día (Plex): '{title}'")
        return False

    prefix = "Bulk Import" if is_bulk else "Plex PUSH"
    label = f"Serie '{show_title}' T{season}E{episode} - {title}" if media_type == "episode" else f"Película '{title}'"

    if decision == "update":
        cursor.execute(
            """
            UPDATE watch_history SET
                plex_guid=COALESCE(?, plex_guid), plex_show_guid=COALESCE(?, plex_show_guid),
                duration=COALESCE(NULLIF(?, 0), duration),
                year=COALESCE(?, year), show_year=COALESCE(?, show_year),
                imdb_id=COALESCE(imdb_id, ?), tmdb_id=COALESCE(tmdb_id, ?), tvdb_id=COALESCE(tvdb_id, ?),
                show_imdb_id=COALESCE(show_imdb_id, ?), show_tmdb_id=COALESCE(show_tmdb_id, ?),
                show_tvdb_id=COALESCE(show_tvdb_id, ?)
            WHERE id=?
            """,
            (
                plex_guid,
                plex_show_guid,
                duration,
                year,
                show_year,
                imdb_id,
                tmdb_id,
                tvdb_id,
                show_imdb_id,
                show_tmdb_id,
                show_tvdb_id,
                existing_id,
            ),
        )
        print(f"🔄 {prefix} (Update IDs) [{watched_at}]: {label}")
    else:
        action = "Re-visionado - NEW ROW" if rows else "Nuevo Registro"
        cursor.execute(
            """
            INSERT INTO watch_history (
                media_type, title, show_title, season, episode,
                plex_guid, plex_show_guid,
                imdb_id, tmdb_id, tvdb_id, show_imdb_id, show_tmdb_id, show_tvdb_id,
                watched_at, origin, created_at, duration, year, show_year
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                media_type,
                title,
                show_title,
                season,
                episode,
                plex_guid,
                plex_show_guid,
                imdb_id,
                tmdb_id,
                tvdb_id,
                show_imdb_id,
                show_tmdb_id,
                show_tvdb_id,
                watched_at,
                "plex",
                now_utc,
                duration,
                year,
                show_year,
            ),
        )
        print(f"✅ {prefix} ({action}) [{watched_at}]: {label}")

    cursor.connection.commit()

    try:
        db_id = existing_id if existing_id else cursor.lastrowid
        target_tmdb = tmdb_id if media_type == "movie" else show_tmdb_id
        if not target_tmdb and media_type == "episode":
            target_tmdb = tmdb_id

        if not is_bulk:
            target_movie = tmdb_id if media_type == "movie" else None
            target_show = target_tmdb if media_type == "episode" else None

            updated_info = metadata.download_artwork_sync(
                media_type, target_movie, target_show, season, episode, title, show_title
            )
            p_path = updated_info.get("poster_path") or None
            f_path = updated_info.get("fanart_path") or None
            u_title = updated_info.get("title") or None
            u_show_title = updated_info.get("show_title") or None

            cursor.execute(
                """
                UPDATE watch_history
                SET poster_path=COALESCE(?, poster_path),
                    fanart_path=COALESCE(?, fanart_path),
                    title=COALESCE(?, title),
                    show_title=COALESCE(?, show_title)
                WHERE id=?
                """,
                (p_path, f_path, u_title, u_show_title, db_id),
            )
            cursor.connection.commit()
    except Exception as e:
        print(f"Error asignando carátulas Plex: {e}")

    return True


def process_kodi_payload(payload, cursor, is_bulk=False):
    if os.getenv("DEBUG") == "true":
        print(f"[DEBUG] process_kodi_payload: Processing webhook event '{payload.get('event')}'")
    if payload.get("event") != "media.scrobble":
        return False

    meta = payload.get("Metadata", {})
    media_type = meta.get("type")
    if media_type not in ["movie", "episode"]:
        return False
    title = meta.get("title")
    kodi_id = meta.get("kodi_id")

    watched_at_payload = meta.get("watched_at")
    is_live_event = not is_bulk

    watched_at = watched_at_payload
    if not watched_at:
        watched_at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if is_bulk:
            print(f"⚠️ [Kodi] '{title}' no trae fecha de visionado (lastplayed vacío). Se usa la fecha de hoy.")

    now_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    duration = int(meta.get("duration", 0)) // 60
    year = meta.get("year")
    show_year = meta.get("show_year") or meta.get("year")

    imdb_id, tmdb_id, tvdb_id = normalize_kodi_ids(meta.get("unique_ids"), meta.get("imdbnumber"))

    show_title = season = episode = kodi_show_id = None
    show_imdb_id = show_tmdb_id = show_tvdb_id = None

    if media_type == "episode":
        show_title = meta.get("grandparentTitle")
        season = meta.get("parentIndex")
        episode = meta.get("index")
        kodi_show_id = meta.get("kodi_show_id")
        show_imdb_id, show_tmdb_id, show_tvdb_id = normalize_kodi_ids(meta.get("show_unique_ids"))

    plex_guid = None
    plex_rating_key = None
    plex_already_watched = False

    plex_movies, plex_shows = plex.get_plex_items_map()

    if media_type == "movie":
        matched = plex.match_movie(
            {"movie": {"title": title}}, plex_movies, tmdb_id, year=year, imdb_id=imdb_id, tvdb_id=tvdb_id
        )
        if matched:
            plex_guid = matched.get("guid")
            plex_rating_key = matched.get("ratingKey")
            plex_already_watched = (matched.get("viewCount") or 0) > 0
    elif media_type == "episode":
        s_season = int(season) if season is not None else None
        s_episode = int(episode) if episode is not None else None
        show_key = plex.match_show(
            {"show": {"title": show_title}},
            plex_shows,
            show_tmdb_id,
            year=show_year,
            show_imdb_id=show_imdb_id,
            show_tvdb_id=show_tvdb_id,
        )
        if show_key:
            try:
                r_eps = requests.get(
                    f"{config.PLEX_URL}/library/metadata/{show_key}/allLeaves", headers=config.plex_headers, timeout=10
                )
                if r_eps.status_code == 200:
                    for ep in r_eps.json().get("MediaContainer", {}).get("Metadata", []):
                        if ep.get("parentIndex") == s_season and ep.get("index") == s_episode:
                            plex_guid = ep.get("guid")
                            plex_rating_key = ep.get("ratingKey")
                            plex_already_watched = (ep.get("viewCount") or 0) > 0
                            break
            except Exception:
                pass

    if plex_guid is None:
        print(f"⚠️ [Kodi] No encontrado en Plex local: '{title}'. Guardando sin plex_guid.")

    rows = find_existing_rows(
        cursor,
        media_type,
        tmdb_id=tmdb_id,
        imdb_id=imdb_id,
        tvdb_id=tvdb_id,
        show_tmdb_id=show_tmdb_id,
        show_imdb_id=show_imdb_id,
        show_tvdb_id=show_tvdb_id,
        show_title=show_title,
        season=season,
        episode=episode,
        title=title,
        year=year,
    )
    decision, existing_id = classify_watch(rows, watched_at, is_bulk)

    if decision == "update" and is_live_event:
        print(f"🔁 Ignorando duplicado del mismo día: '{title}'")
        return False

    label = f"Serie '{show_title}' T{season}E{episode} - {title}" if media_type == "episode" else f"Película '{title}'"

    if decision == "update":
        cursor.execute(
            """
            UPDATE watch_history SET
                kodi_id=?, kodi_show_id=COALESCE(?, kodi_show_id),
                plex_guid=COALESCE(plex_guid, ?),
                duration=COALESCE(NULLIF(?, 0), duration),
                year=COALESCE(?, year), show_year=COALESCE(?, show_year),
                imdb_id=COALESCE(imdb_id, ?), tmdb_id=COALESCE(tmdb_id, ?), tvdb_id=COALESCE(tvdb_id, ?),
                show_imdb_id=COALESCE(show_imdb_id, ?), show_tmdb_id=COALESCE(show_tmdb_id, ?),
                show_tvdb_id=COALESCE(show_tvdb_id, ?)
            WHERE id=?
            """,
            (
                kodi_id,
                kodi_show_id,
                plex_guid,
                duration,
                year,
                show_year,
                imdb_id,
                tmdb_id,
                tvdb_id,
                show_imdb_id,
                show_tmdb_id,
                show_tvdb_id,
                existing_id,
            ),
        )
        print(f"🔄 Kodi PUSH (Update IDs): {label}")
    else:
        action = "Re-visionado - NEW ROW" if rows else "Nuevo Registro"
        cursor.execute(
            """
            INSERT INTO watch_history (
                media_type, title, show_title, season, episode,
                kodi_id, kodi_show_id,
                imdb_id, tmdb_id, tvdb_id, show_imdb_id, show_tmdb_id, show_tvdb_id,
                watched_at, origin, created_at, duration, year, show_year, plex_guid
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                media_type,
                title,
                show_title,
                season,
                episode,
                kodi_id,
                kodi_show_id,
                imdb_id,
                tmdb_id,
                tvdb_id,
                show_imdb_id,
                show_tmdb_id,
                show_tvdb_id,
                watched_at,
                "kodi",
                now_utc,
                duration,
                year,
                show_year,
                plex_guid,
            ),
        )
        print(f"✅ Kodi PUSH ({action}): {label}")

    cursor.connection.commit()

    if not is_bulk:
        try:
            db_id = existing_id if existing_id else cursor.lastrowid
            target_tmdb = tmdb_id if media_type == "movie" else show_tmdb_id
            if not target_tmdb and media_type == "episode":
                target_tmdb = tmdb_id

            target_movie = tmdb_id if media_type == "movie" else None
            target_show = target_tmdb if media_type == "episode" else None

            updated_info = metadata.download_artwork_sync(
                media_type, target_movie, target_show, season, episode, title, show_title
            )
            p_path = updated_info.get("poster_path") or None
            f_path = updated_info.get("fanart_path") or None
            u_title = updated_info.get("title") or None
            u_show_title = updated_info.get("show_title") or None

            cursor.execute(
                """
                UPDATE watch_history
                SET poster_path=COALESCE(?, poster_path),
                    fanart_path=COALESCE(?, fanart_path),
                    title=COALESCE(?, title),
                    show_title=COALESCE(?, show_title)
                WHERE id=?
                """,
                (p_path, f_path, u_title, u_show_title, db_id),
            )
            cursor.connection.commit()
        except Exception as e:
            print(f"Error asignando carátulas Kodi: {e}")

    if decision == "insert" and (plex_rating_key or plex_guid) and not (is_bulk and plex_already_watched):
        today_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
        is_historical = bool(watched_at) and str(watched_at)[:10] != today_utc
        is_rewatch = bool(rows)

        if is_historical and plex_guid:
            _enqueue_kodi_plex_surgery(title, watched_at, plex_guid, plex_rating_key, is_rewatch=is_rewatch)
            print(f"🕒 [Kodi→Plex] Encolada cirugía de fecha ({watched_at}) para '{title}'")
        elif plex_rating_key:
            try:
                r_sc = requests.get(
                    f"{config.PLEX_URL}/:/scrobble?identifier=com.plexapp.plugins.library&key={plex_rating_key}",
                    headers=config.plex_headers,
                    timeout=5,
                )
                if r_sc.status_code == 200:
                    print(f"✅ [Kodi→Plex] Marcado como visto: '{title}'")
                else:
                    print(f"⚠️ [Kodi→Plex] Plex respondió HTTP {r_sc.status_code} para '{title}'")
            except Exception as e:
                print(f"⚠️ [Kodi→Plex] Scrobble fallido para '{title}': {config.sanitize_log(str(e))}")

    return True


# --- PLEX FULL, INCREMENTAL & CLOUD SYNC ---


def push_all_to_db(main_loop=None):
    print("Starting FULL PUSH from Plex to local DB (Library Scan)...")

    scan_failed = False
    sections = plex.get_plex_libraries()

    total_items_to_process = 0
    lib_names = {}
    for sec in sections:
        headers = config.plex_headers.copy()
        headers["X-Plex-Container-Start"] = "0"
        headers["X-Plex-Container-Size"] = "0"
        try:
            if sec["type"] == "movie":
                r = requests.get(f"{config.PLEX_URL}/library/sections/{sec['key']}/all", headers=headers, timeout=10)
            elif sec["type"] == "show":
                r = requests.get(f"{config.PLEX_URL}/library/sections/{sec['key']}/all?type=4", headers=headers, timeout=10)
            else:
                continue
            if r.status_code == 200:
                mc = r.json().get("MediaContainer", {})
                total_items_to_process += mc.get("totalSize", 0)
                lib_names[sec["key"]] = mc.get("title1", sec.get("title", f"Library {sec['key']}"))
        except Exception as e:
            print(f"Error pre-flighting section {sec['key']}: {e}")

    def _notify_step1(current_count, lib_name):
        if not main_loop:
            return
        try:
            msg = json.dumps(
                {
                    "type": "import_progress",
                    "step": 0,
                    "library": lib_name,
                    "current": current_count,
                    "total": total_items_to_process,
                }
            )
            asyncio.run_coroutine_threadsafe(config.manager.broadcast(msg), main_loop)
        except Exception:
            pass

    processed_items_count = 0

    show_map = {}
    for sec in sections:
        if sec["type"] == "show":
            start = 0
            size = 500
            while True:
                headers = config.plex_headers.copy()
                headers["X-Plex-Container-Start"] = str(start)
                headers["X-Plex-Container-Size"] = str(size)
                try:
                    r = requests.get(
                        f"{config.PLEX_URL}/library/sections/{sec['key']}/all?includeGuids=1", headers=headers, timeout=60
                    )
                    if r.status_code == 200:
                        items = r.json().get("MediaContainer", {}).get("Metadata", [])
                        if not items:
                            break
                        for item in items:
                            show_map[item.get("ratingKey")] = {
                                "guid": item.get("guid"),
                                "Guid": item.get("Guid", []),
                                "year": item.get("year"),
                            }
                        start += size
                    else:
                        scan_failed = True
                        break
                except Exception as e:
                    print(f"Error mapping shows in section {sec['key']}: {e}")
                    scan_failed = True
                    break

    conn = get_db_connection()
    cursor = conn.cursor()
    count = 0
    seen_keys = set()

    for sec in sections:
        start = 0
        size = 500
        while True:
            headers = config.plex_headers.copy()
            headers["X-Plex-Container-Start"] = str(start)
            headers["X-Plex-Container-Size"] = str(size)

            try:
                if sec["type"] == "movie":
                    r = requests.get(
                        f"{config.PLEX_URL}/library/sections/{sec['key']}/all?includeGuids=1", headers=headers, timeout=60
                    )
                elif sec["type"] == "show":
                    r = requests.get(
                        f"{config.PLEX_URL}/library/sections/{sec['key']}/all?type=4&includeGuids=1",
                        headers=headers,
                        timeout=60,
                    )
                else:
                    break

                if r.status_code == 200:
                    items = r.json().get("MediaContainer", {}).get("Metadata", [])
                    if not items:
                        break

                    for item in items:
                        if item.get("viewCount", 0) > 0:
                            actual_media_type = "movie" if sec["type"] == "movie" else "episode"
                            if sec["type"] == "movie":
                                dedup_key = ("movie", item.get("title"), item.get("year"))
                            else:
                                dedup_key = ("episode", item.get("grandparentTitle"), item.get("parentIndex"), item.get("index"))

                            if dedup_key in seen_keys:
                                continue
                            seen_keys.add(dedup_key)

                            p = plex.build_payload_from_plex(item, actual_media_type, show_map)
                            if not p:
                                continue

                            if process_plex_payload(p, cursor, is_bulk=True):
                                count += 1
                            conn.commit()

                        processed_items_count += 1
                        if processed_items_count % 20 == 0 or processed_items_count == total_items_to_process:
                            lib_title = lib_names.get(sec["key"], f"Library {sec['key']}")
                            _notify_step1(processed_items_count, lib_title)
                            print(f"[Import Local] Processed {processed_items_count}/{total_items_to_process} ({lib_title})")

                    start += size
                else:
                    scan_failed = True
                    break
            except Exception as e:
                print(f"Error scanning section {sec['key']}: {e}")
                scan_failed = True
                break

    conn.close()
    _notify_step1(total_items_to_process, "Finished")
    print(f"✅ Initial Sync completed! {count} items processed.")
    return not scan_failed


def push_recent_to_db(last_sync_utc_str, main_loop=None):
    print("Starting INCREMENTAL PUSH from Plex to local DB...")
    try:
        last_sync_dt = datetime.datetime.strptime(last_sync_utc_str, "%Y-%m-%dT%H:%M:%SZ")
        last_sync_ts = int(last_sync_dt.replace(tzinfo=datetime.timezone.utc).timestamp())
    except Exception:
        last_sync_ts = 0
    last_sync_ts = max(0, last_sync_ts - 120)

    my_id = plex.get_my_plex_account_id()
    recent_sessions = []
    fetch_failed = False

    offset = 0
    limit = 50

    while True:
        url = (
            f"{config.PLEX_URL}/status/sessions/history/all"
            f"?sort=viewedAt:desc&X-Plex-Container-Start={offset}&X-Plex-Container-Size={limit}"
        )
        try:
            r = requests.get(url, headers=config.plex_headers, timeout=15)
        except Exception as e:
            print(f"Error fetching history: {config.sanitize_log(str(e))}")
            fetch_failed = True
            break

        if r.status_code != 200:
            print(f"Error fetching history: Plex answered HTTP {r.status_code}")
            fetch_failed = True
            break

        raw_sessions = r.json().get("MediaContainer", {}).get("Metadata", [])
        if not raw_sessions:
            break

        should_break = False
        for s in raw_sessions:
            if s.get("viewedAt", 0) < last_sync_ts:
                should_break = True
                break
            if not my_id or str(s.get("accountID", "")) == my_id:
                recent_sessions.append(s)

        if should_break or len(raw_sessions) < limit:
            break

        offset += limit

    if not recent_sessions:
        print("No new watches in Plex since last sync.")
        return not fetch_failed

    print(f"Found {len(recent_sessions)} recent watches in Plex. Processing...")

    detail_failed = False
    payloads = []
    for session in recent_sessions:
        r_key = session.get("ratingKey")
        viewed_at = session.get("viewedAt")
        if not r_key or not viewed_at:
            continue

        try:
            det_r = requests.get(f"{config.PLEX_URL}/library/metadata/{r_key}", headers=config.plex_headers, timeout=10)
            if det_r.status_code == 200:
                item_data = det_r.json().get("MediaContainer", {}).get("Metadata", [])[0]
                m_type = item_data.get("type")
                if m_type in ["movie", "episode"]:
                    payload = plex.build_payload_from_plex(item_data, m_type, exact_watched_at=viewed_at)
                    if payload:
                        payloads.append(payload)
            elif det_r.status_code != 404:
                detail_failed = True
        except Exception as e:
            print(f"[push_recent_to_db] Error processing ratingKey {r_key}: {config.sanitize_log(str(e))}")
            detail_failed = True

    if payloads:
        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            for p in payloads:
                process_plex_payload(p, cursor, is_bulk=False)
            conn.commit()
        finally:
            conn.close()
        print("🚀 Incremental items processed.")
        if main_loop:
            try:
                msg = json.dumps({"type": "reload_history"})
                asyncio.run_coroutine_threadsafe(config.manager.broadcast(msg), main_loop)
            except Exception:
                pass
    return not (fetch_failed or detail_failed)


def push_cloud_orphans_to_db(main_loop=None):
    print("Starting SMART EXTRACTOR V2 from Plex Cloud to local DB...")

    conn = get_db_connection()
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()

    cursor.execute("SELECT id, plex_guid, watched_at FROM watch_history WHERE plex_guid IS NOT NULL")
    local_items_by_guid = {}
    for r in cursor.fetchall():
        if r["plex_guid"]:
            local_items_by_guid[r["plex_guid"]] = {"id": r["id"], "watched_at": r["watched_at"]}

    url_graphql = "https://community.plex.tv/api"
    headers_fetch = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "x-plex-client-identifier": config.PLEX_CLIENT_ID,
        "x-plex-token": config.PLEX_TOKEN,
    }

    query_primary = """
    query GetActivityFeed($first: PaginationInt!, $after: String, $types: [ActivityType!]!) {
      activityFeed(first: $first, after: $after, types: $types) {
        pageInfo { hasNextPage endCursor }
        nodes {
          id date __typename
          metadataItem {
             __typename title type guid index
             parent { index title }
             grandparent { title guid }
          }
        }
      }
    }
    """

    query_secondary = """
    query GetActivityFeed($first: PaginationInt!, $after: String, $metadataID: ID, $types: [ActivityType!]!, $includeDescendants: Boolean = false) {
      activityFeed(
        first: $first
        after: $after
        metadataID: $metadataID
        types: $types
        includeDescendants: $includeDescendants
      ) {
        nodes {
          date
          metadataItem {
            title type index guid
            parent { index title }
            grandparent { title guid }
          }
        }
        pageInfo { endCursor hasNextPage }
      }
    }
    """

    has_next = True
    page_cursor = None
    lang = os.getenv("SYNC_LANGUAGE", "en")
    now_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    count_orphans = 0
    count_updates = 0
    items_notified = 0

    processed_shows = set()
    show_titles_cache = {}
    cloud_failed = False
    history_failed = [False]

    task_queue = queue.Queue()
    result_queue = queue.Queue()
    rate_limit_event = threading.Event()
    rate_limit_event.set()

    request_lock = threading.Lock()
    last_request_time = [0.0]

    def wait_for_rate_limit():
        rate_limit_event.wait()
        with request_lock:
            now = time.time()
            time_since_last = now - last_request_time[0]
            if time_since_last < 0.25:
                time.sleep(0.25 - time_since_last)
            last_request_time[0] = time.time()

    def _notify_step2(count, orphans, updates):
        if not main_loop:
            return
        try:
            msg = json.dumps(
                {"type": "import_progress", "step": 1, "count": count, "orphans": orphans, "updates": updates}
            )
            asyncio.run_coroutine_threadsafe(config.manager.broadcast(msg), main_loop)
        except Exception:
            pass

    def worker_loop():
        while True:
            task = task_queue.get()
            if task is None:
                task_queue.task_done()
                break

            task_type = task.get("type")
            try:
                if task_type == "orphan":
                    resolve_orphan(task["node"], task["meta"], task["guid"], task["cloud_date"])
                elif task_type == "show_history":
                    resolve_show_history(task["show_id"], task["show_title"])
            except Exception as e:
                print(f"❌ [Worker] Error en tarea {task_type}: {e}")
            task_queue.task_done()

    def resolve_orphan(node, meta, guid, cloud_date):
        try:
            plex_metadata_id = guid.split("/")[-1]
            meta_url = (
                f"https://metadata.provider.plex.tv/library/metadata/{plex_metadata_id}"
                f"?X-Plex-Token={config.PLEX_TOKEN}&X-Plex-Language={lang}"
            )

            wait_for_rate_limit()
            m_resp = requests.get(meta_url, headers={"Accept": "application/json"}, timeout=10)

            if m_resp.status_code == 429:
                retry = int(m_resp.headers.get("Retry-After", "60"))
                print(f"⏳ [Worker-429] Huérfano {meta.get('title')}: Esperando {retry}s...")
                rate_limit_event.clear()
                time.sleep(retry)
                rate_limit_event.set()
                task_queue.put({"type": "orphan", "node": node, "meta": meta, "guid": guid, "cloud_date": cloud_date})
                return

            if m_resp.status_code == 200:
                m_data = m_resp.json().get("MediaContainer", {}).get("Metadata", [])
                if m_data:
                    item = m_data[0]
                    m_type = item.get("type")
                    if m_type not in ["movie", "episode"]:
                        return
                    p = plex.build_payload_from_plex(item, m_type)
                    if not p:
                        return
                    p["Metadata"]["watched_at"] = cloud_date

                    if m_type == "episode" and "grandparentGuid" in item:
                        gp_guid = item["grandparentGuid"]
                        cloud_guids = []
                        cloud_title = None
                        gp_id = gp_guid.split("/")[-1]
                        try:
                            gp_url = (
                                f"https://metadata.provider.plex.tv/library/metadata/{gp_id}"
                                f"?X-Plex-Token={config.PLEX_TOKEN}&X-Plex-Language={lang}"
                            )
                            wait_for_rate_limit()
                            gp_resp = requests.get(gp_url, headers={"Accept": "application/json"}, timeout=5)
                            if gp_resp.status_code == 200:
                                gp_data = gp_resp.json().get("MediaContainer", {}).get("Metadata", [])
                                if gp_data:
                                    cloud_title = gp_data[0].get("title")
                                    cloud_guids = gp_data[0].get("Guid", [])
                        except Exception:
                            pass

                        p["_cloud_gp_title"] = cloud_title
                        p["_cloud_gp_guids"] = cloud_guids
                        p["_gp_guid"] = gp_guid

                    result_queue.put({"type": "insert_orphan", "payload": p, "guid": guid, "cloud_date": cloud_date, "meta": meta})
        except Exception as e:
            print(f"❌ [Worker] Error rescuing orphan {guid}: {e}")

    def resolve_show_history(show_id, show_title):
        h_next = True
        p_cursor = None

        while h_next:
            payload_sec = {
                "query": query_secondary,
                "variables": {
                    "first": 50,
                    "after": p_cursor,
                    "types": ["WATCH_HISTORY"],
                    "includeDescendants": True,
                    "metadataID": show_id,
                },
                "operationName": "GetActivityFeed",
            }
            start_time = time.time()
            success = False

            while True:
                try:
                    wait_for_rate_limit()
                    resp_sec = requests.post(url_graphql, headers=headers_fetch, json=payload_sec, timeout=30)
                    if resp_sec.status_code == 429:
                        retry = int(resp_sec.headers.get("Retry-After", "60"))
                        rate_limit_event.clear()
                        time.sleep(retry)
                        rate_limit_event.set()
                        continue
                    if resp_sec.status_code != 200:
                        if time.time() - start_time > 600:
                            break
                        time.sleep(3)
                        continue

                    body = resp_sec.json()
                    if not body or "errors" in body:
                        break
                    data_sec = (body.get("data") or {}).get("activityFeed")
                    if not data_sec:
                        break
                    nodes_sec = data_sec.get("nodes", [])

                    for n_sec in nodes_sec:
                        m_sec = n_sec.get("metadataItem")
                        if m_sec and m_sec.get("type") == "EPISODE":
                            result_queue.put({"type": "process_node", "node": n_sec})

                    p_info = data_sec.get("pageInfo", {})
                    h_next = p_info.get("hasNextPage", False)
                    p_cursor = p_info.get("endCursor")
                    success = True
                    break
                except Exception:
                    if time.time() - start_time > 600:
                        break
                    time.sleep(3)
            if not success:
                history_failed[0] = True
                break

    def writer_loop():
        nonlocal count_orphans, count_updates, items_notified
        while True:
            msg = result_queue.get()
            if msg is None:
                result_queue.task_done()
                break

            mtype = msg["type"]
            try:
                if mtype == "process_node":
                    node = msg["node"]
                    items_notified += 1

                    cloud_date = node.get("date")
                    meta = node.get("metadataItem")
                    if not meta or not meta.get("guid"):
                        continue

                    guid = meta.get("guid")
                    if guid in local_items_by_guid:
                        local_date = local_items_by_guid[guid]["watched_at"]
                        if cloud_date and local_date:
                            def parse_iso_to_dt(s: str):
                                clean = s.replace("Z", "").split(".")[0]
                                return datetime.datetime.strptime(clean, "%Y-%m-%dT%H:%M:%S")

                            try:
                                cloud_dt = parse_iso_to_dt(cloud_date)
                                local_dt = parse_iso_to_dt(local_date)
                                if cloud_dt < local_dt:
                                    print(f"🔄 Updating date from {local_date} to {cloud_date} for {meta.get('title')}")
                                    cursor.execute(
                                        "UPDATE watch_history SET watched_at = ?, created_at = ? WHERE id = ?",
                                        (cloud_date, now_utc, local_items_by_guid[guid]["id"]),
                                    )
                                    local_items_by_guid[guid]["watched_at"] = cloud_date
                                    count_updates += 1
                            except Exception:
                                pass
                    else:
                        task_queue.put({"type": "orphan", "node": node, "meta": meta, "guid": guid, "cloud_date": cloud_date})

                elif mtype == "insert_orphan":
                    p = msg["payload"]
                    guid = msg["guid"]
                    cloud_date = msg["cloud_date"]
                    meta = msg.get("meta", {})

                    if "_gp_guid" in p:
                        gp_guid = p["_gp_guid"]
                        if gp_guid not in show_titles_cache:
                            cursor.execute("SELECT show_title FROM watch_history WHERE plex_show_guid = ? LIMIT 1", (gp_guid,))
                            row_show = cursor.fetchone()
                            local_title = row_show["show_title"] if (row_show and row_show["show_title"]) else None
                            show_titles_cache[gp_guid] = {
                                "title": local_title or p.get("_cloud_gp_title"),
                                "guids": p.get("_cloud_gp_guids", []),
                            }
                        cached_data = show_titles_cache[gp_guid]
                        if cached_data["title"]:
                            p["Metadata"]["grandparentTitle"] = cached_data["title"]
                        if cached_data["guids"]:
                            p["Metadata"]["grandparentGuids"] = cached_data["guids"]
                        for k in ["_cloud_gp_title", "_cloud_gp_guids", "_gp_guid"]:
                            p.pop(k, None)

                    if process_plex_payload(p, cursor, is_bulk=True):
                        count_orphans += 1
                        cursor.execute("SELECT id FROM watch_history WHERE plex_guid=?", (guid,))
                        new_r = cursor.fetchone()
                        if new_r:
                            local_items_by_guid[guid] = {"id": new_r["id"], "watched_at": cloud_date}
                            print(f"✅ Orphan inserted: {meta.get('title')}")

                elif mtype == "commit":
                    conn.commit()
            except Exception as e:
                print(f"❌ [Writer] Error en {mtype}: {e}")
            finally:
                _notify_step2(items_notified, count_orphans, count_updates)
                result_queue.task_done()

    workers = []
    for _ in range(4):
        t = threading.Thread(target=worker_loop, daemon=True)
        t.start()
        workers.append(t)

    writer = threading.Thread(target=writer_loop, daemon=True)
    writer.start()

    total_nodes_processed = 0
    while has_next:
        payload = {
            "query": query_primary,
            "variables": {"first": 100, "after": page_cursor, "types": ["WATCH_HISTORY", "WATCH_SESSION"]},
            "operationName": "GetActivityFeed",
        }
        start_time = time.time()
        success = False
        resp_json = {}

        while True:
            try:
                wait_for_rate_limit()
                resp = requests.post(url_graphql, headers=headers_fetch, json=payload, timeout=20)

                if resp.status_code == 429:
                    retry = int(resp.headers.get("Retry-After", "5"))
                    print(f"⚠️ [Plex Rate Limit] Plex temporarily blocked us. Waiting {retry} seconds...")
                    rate_limit_event.clear()
                    time.sleep(retry)
                    rate_limit_event.set()
                    continue
                if resp.status_code != 200:
                    if resp.status_code in (401, 403):
                        print(f"❌ [Error API] HTTP {resp.status_code} (Unauthorized/Forbidden). Aborting sync.")
                        break
                    print(f"⚠️ [Error API] HTTP {resp.status_code}. Retrying in 3s...")
                    if time.time() - start_time > 600:
                        break
                    time.sleep(3)
                    continue

                resp_json = resp.json()
                if "errors" in resp_json:
                    FATAL_CODES = {"NOT_FOUND", "FORBIDDEN", "UNAUTHORIZED", "BAD_USER_INPUT"}
                    is_fatal = any(e.get("extensions", {}).get("code", "") in FATAL_CODES for e in resp_json["errors"])
                    if is_fatal or time.time() - start_time > 600:
                        break
                    time.sleep(3)
                    continue
                success = True
                break
            except Exception:
                if time.time() - start_time > 600:
                    break
                time.sleep(3)

        if not success:
            cloud_failed = True
            break

        data = resp_json.get("data")
        if not data:
            break

        data = data.get("activityFeed", {})
        nodes = data.get("nodes", [])
        page_info = data.get("pageInfo", {})

        if not nodes:
            break

        for node in nodes:
            total_nodes_processed += 1
            meta = node.get("metadataItem")
            if not meta:
                continue
            m_type = meta.get("type")

            if m_type == "MOVIE":
                result_queue.put({"type": "process_node", "node": node})
            elif m_type == "EPISODE":
                gp = meta.get("grandparent")
                if not gp:
                    result_queue.put({"type": "process_node", "node": node})
                    continue
                show_guid = gp.get("guid")
                if not show_guid:
                    result_queue.put({"type": "process_node", "node": node})
                    continue
                show_id = show_guid.split("/")[-1]
                if show_id not in processed_shows:
                    processed_shows.add(show_id)
                    task_queue.put({"type": "show_history", "show_id": show_id, "show_title": gp.get("title")})
            elif m_type == "SHOW":
                show_guid = meta.get("guid")
                if not show_guid:
                    continue
                show_id = show_guid.split("/")[-1]
                if show_id not in processed_shows:
                    processed_shows.add(show_id)
                    task_queue.put({"type": "show_history", "show_id": show_id, "show_title": meta.get("title")})

        has_next = page_info.get("hasNextPage", False)
        page_cursor = page_info.get("endCursor")
        result_queue.put({"type": "commit"})
        print(f"[Import Cloud] Processed {total_nodes_processed} items from cloud, found {count_orphans} new orphans so far...")

    while True:
        if task_queue.unfinished_tasks == 0 and result_queue.unfinished_tasks == 0:
            time.sleep(0.5)
            if task_queue.unfinished_tasks == 0 and result_queue.unfinished_tasks == 0:
                break
        time.sleep(0.5)

    for _ in range(4):
        task_queue.put(None)
    result_queue.put({"type": "commit"})
    result_queue.put(None)

    for w in workers:
        w.join()
    writer.join()

    conn.close()
    print(f"✅ Smart Extractor V2 completed! Inserted {count_orphans} orphans and updated {count_updates} dates.")
    return not (cloud_failed or history_failed[0])


def run_sync(main_loop=None):
    settings = config.load_settings()
    last_sync = settings.get("last_sync_date")
    is_first_sync = not last_sync
    sync_ok = False
    sync_started_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    try:
        if is_first_sync:
            res1 = push_all_to_db(main_loop)
            res2 = push_cloud_orphans_to_db(main_loop)
            sync_ok = res1 is not False and res2 is not False
        else:
            res = push_recent_to_db(last_sync, main_loop=main_loop)
            sync_ok = res is not False
    except Exception as e:
        print(f"❌ Error during sync execution: {config.sanitize_log(str(e))}")
        sync_ok = False

    if sync_ok:
        settings = config.load_settings()
        settings["last_sync_date"] = sync_started_utc
        config.save_settings(settings)
        print(f"Sync completed. Date updated: {sync_started_utc}")
    else:
        print(f"⚠️ Sync failed or was incomplete. Preserving last_sync_date: {last_sync}")
    return sync_ok


async def sync_loop():
    while True:
        ok = True
        try:
            if not config.is_initial_syncing:
                loop = asyncio.get_running_loop()
                ok = await loop.run_in_executor(None, lambda: run_sync(loop))
        except Exception as e:
            print(f"Error in sync loop: {e}")
            ok = False

        sleep_time = 86400 if (config.HAS_PLEX_PASS and ok is not False) else config.SYNC_INTERVAL
        print(f"Sleeping {sleep_time} seconds...")
        await asyncio.sleep(sleep_time)


async def background_initial_task():
    config.is_initial_syncing = True
    try:
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, lambda: run_sync(loop))
    finally:
        config.is_initial_syncing = False

    settings = config.load_settings()
    settings["sync_state"] = 3
    config.save_settings(settings)

    config.rescan_status = {"running": True, "done": False}
    try:
        await metadata.bulk_download_tmdb_images()
    finally:
        config.rescan_status = {"running": False, "done": True}


async def docker_update_checker():
    while True:
        try:
            if os.getenv("SYNC_IS_DOCKER", "false").lower() == "true":
                async with httpx.AsyncClient(timeout=20.0) as client:
                    resp = await client.get("https://api.github.com/repos/lechtung/SyncPK/releases/latest")
                    if resp.status_code == 200:
                        data = resp.json()
                        remote_ver = data.get("tag_name", "").lstrip("vV")
                        local_ver = config.get_app_version()
                        if local_ver == "dev":
                            local_ver = "0.0.0"

                        ignored_version = os.getenv("IGNORED_UPDATE_VERSION", "").lstrip("vV")
                        notify_updates = os.getenv("NOTIFY_UPDATES", "true").lower() == "true"

                        status_file = os.path.join(config.DATA_DIR, "update_status.json")

                        def _ver_tuple(v: str):
                            return tuple(int(x) for x in re.findall(r"\d+", v or "0"))

                        is_newer = bool(remote_ver and _ver_tuple(remote_ver) > _ver_tuple(local_ver))
                        has_new = bool(is_newer and remote_ver != ignored_version and notify_updates)
                        try:
                            with open(status_file, "w", encoding="utf-8") as f:
                                json.dump({"update_available": remote_ver if has_new else False}, f)
                        except Exception as e:
                            print(f"[Docker Update] Error writing update_status.json: {e}")
        except Exception as e:
            print(f"[Docker Update] Error checking GitHub releases: {e}")

        await asyncio.sleep(86400)


def start_background_tasks():
    settings = config.load_settings()
    last_sync = settings.get("last_sync_date")

    if not last_sync:
        print("First time setup: Triggering initial sync in background...")
        settings["sync_state"] = 1
        config.save_settings(settings)
        asyncio.create_task(background_initial_task())

    if os.getenv("SYNC_IS_DOCKER", "false").lower() == "true":
        asyncio.create_task(docker_update_checker())

    if config.HAS_PLEX_PASS:
        print("Plex Pass detected: Background sync loop active as safety polling (24h).")
    else:
        print("Plex Pass NOT detected: Starting incremental sync loop (15m).")
    asyncio.create_task(sync_loop())

