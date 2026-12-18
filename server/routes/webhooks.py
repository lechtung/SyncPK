import asyncio
import datetime
import json
import os
import sqlite3
from collections import defaultdict
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, Depends, Query, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel

import config
import metadata
import plex
import sync
from auth import verify_webhook_token
from db import get_db_connection
from matching import find_existing_rows, normalize_kodi_ids

router = APIRouter()


@router.post("/webhook/plex", dependencies=[Depends(verify_webhook_token)])
async def plex_webhook(request: Request):
    form = await request.form()
    payload_str = form.get("payload")
    if not payload_str:
        return {"status": "ignored"}

    payload = json.loads(payload_str)

    def _db_task():
        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            if sync.process_plex_payload(payload, cursor):
                conn.commit()
                return True
            return False
        finally:
            conn.close()

    changed = await run_in_threadpool(_db_task)
    if changed:
        asyncio.create_task(config.manager.broadcast(json.dumps({"type": "reload_history"})))
    return {"status": "success"}


@router.post("/webhook/kodi", dependencies=[Depends(verify_webhook_token)])
async def kodi_webhook(request: Request):
    try:
        payload = await request.json()
    except Exception:
        return {"status": "error", "message": "Invalid JSON"}

    def _db_task():
        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            if sync.process_kodi_payload(payload, cursor):
                conn.commit()
                return True
            return False
        finally:
            conn.close()

    changed = await run_in_threadpool(_db_task)
    if changed:
        asyncio.create_task(config.manager.broadcast(json.dumps({"type": "reload_history"})))
    return {"status": "success"}


@router.post("/webhook/kodi/unwatch", dependencies=[Depends(verify_webhook_token)])
async def kodi_unwatch_webhook(request: Request):
    """Handles Kodi unwatch (playcount == 0) events.
    Unscrobbles in Plex, adds tombstone to deleted_history, and deletes from watch_history."""
    try:
        payload = await request.json()
    except Exception:
        return {"status": "error", "message": "Invalid JSON"}

    meta = payload.get("Metadata", {})
    media_type = meta.get("type")
    if media_type not in ("movie", "episode"):
        return {"status": "ignored", "reason": "unsupported_type"}
    title = meta.get("title")
    kodi_id = meta.get("kodi_id")
    imdb_id, tmdb_id, tvdb_id = normalize_kodi_ids(meta.get("unique_ids"), meta.get("imdbnumber"))
    show_imdb_id, show_tmdb_id, show_tvdb_id = normalize_kodi_ids(meta.get("show_unique_ids"))
    year = meta.get("year")

    show_title = meta.get("grandparentTitle")
    season = meta.get("parentIndex", meta.get("season"))
    episode = meta.get("index", meta.get("episode"))

    def _unwatch_task():
        conn = get_db_connection()
        conn.row_factory = sqlite3.Row
        try:
            cursor = conn.cursor()
            row = None
            found = find_existing_rows(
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
            if found:
                cursor.execute("SELECT * FROM watch_history WHERE id = ?", (found[0][0],))
                row = cursor.fetchone()
            if not row and kodi_id:
                cursor.execute(
                    "SELECT * FROM watch_history WHERE kodi_id = ? AND media_type = ? "
                    "ORDER BY watched_at DESC, id DESC LIMIT 1",
                    (kodi_id, media_type),
                )
                row = cursor.fetchone()

            if not row:
                return {"status": "ignored", "reason": "item_not_found"}

            item = dict(row)
            try:
                plex.unscrobble_plex(item)
            except Exception as e:
                print(f"[unwatch] Error unscrobbling Plex: {e}")

            now_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            cursor.execute(
                """
                INSERT OR REPLACE INTO deleted_history (
                    id, media_type, title, show_title, season, episode,
                    tmdb_id, imdb_id, tvdb_id, show_tmdb_id, show_imdb_id, show_tvdb_id,
                    year, show_year, deleted_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    item.get("id"),
                    item.get("media_type"),
                    item.get("title"),
                    item.get("show_title"),
                    item.get("season"),
                    item.get("episode"),
                    item.get("tmdb_id"),
                    item.get("imdb_id"),
                    item.get("tvdb_id"),
                    item.get("show_tmdb_id"),
                    item.get("show_imdb_id"),
                    item.get("show_tvdb_id"),
                    item.get("year"),
                    item.get("show_year"),
                    now_utc,
                ),
            )

            cursor.execute("DELETE FROM watch_history WHERE id = ?", (item["id"],))

            p_path = item.get("poster_path")
            f_path = item.get("fanart_path")
            if p_path:
                cursor.execute("SELECT COUNT(*) FROM watch_history WHERE poster_path = ?", (p_path,))
                if cursor.fetchone()[0] == 0:
                    try:
                        os.remove(os.path.join(config.CACHE_PATH, "posters", p_path))
                    except Exception:
                        pass
            if f_path:
                cursor.execute("SELECT COUNT(*) FROM watch_history WHERE fanart_path = ?", (f_path,))
                if cursor.fetchone()[0] == 0:
                    try:
                        os.remove(os.path.join(config.CACHE_PATH, "fanarts", f_path))
                    except Exception:
                        pass

            conn.commit()
            print(f"🗑️ Kodi UNWATCH processed: '{title or show_title}' removed from sync and Plex.")
            return {"status": "success", "unwatched": True}
        finally:
            conn.close()

    result = await run_in_threadpool(_unwatch_task)
    if isinstance(result, dict) and result.get("unwatched"):
        asyncio.create_task(config.manager.broadcast(json.dumps({"type": "reload_history"})))
    return result


@router.post("/webhook/kodi/bulk", dependencies=[Depends(verify_webhook_token)])
async def kodi_webhook_bulk(request: Request, background_tasks: BackgroundTasks):
    try:
        payloads = await request.json()
    except Exception:
        return {"status": "error", "message": "Invalid JSON"}

    if not isinstance(payloads, list):
        return {"status": "error", "message": "Expected a list"}

    def _bulk_process():
        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            count = 0
            for i, p in enumerate(payloads, 1):
                if sync.process_kodi_payload(p, cursor, is_bulk=True):
                    count += 1
                if i % 100 == 0:
                    conn.commit()
            conn.commit()
            return count
        finally:
            conn.close()

    count = await run_in_threadpool(_bulk_process)
    if count > 0:
        background_tasks.add_task(metadata.download_missing_artwork_async)
        asyncio.create_task(config.manager.broadcast(json.dumps({"type": "reload_history"})))
    return {"status": "success", "processed": count}


class ConfirmSyncRequest(BaseModel):
    client_id: Optional[str] = None
    ids: list[int]


@router.post("/sync/confirm-kodi", dependencies=[Depends(verify_webhook_token)])
def confirm_kodi_sync(req: ConfirmSyncRequest):
    if not req.ids:
        return {"status": "success", "confirmed": 0, "deleted": 0}

    conn = get_db_connection()
    cursor = conn.cursor()
    now_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    client_id = req.client_id or "default_client"
    for item_id in req.ids:
        cursor.execute(
            """
            INSERT OR IGNORE INTO deleted_history_acks (deleted_history_id, client_id, acked_at)
            VALUES (?, ?, ?)
            """,
            (item_id, client_id, now_utc),
        )

    tombstone_cutoff = (
        datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=config.DELETED_HISTORY_RETENTION_DAYS)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    cursor.execute("DELETE FROM deleted_history WHERE deleted_at < ?", (tombstone_cutoff,))
    cursor.execute(
        """
        DELETE FROM deleted_history_acks
        WHERE deleted_history_id NOT IN (SELECT id FROM deleted_history)
        """
    )

    conn.commit()
    conn.close()
    return {"status": "success", "confirmed": len(req.ids), "deleted": len(req.ids)}


@router.get("/sync/all-items", dependencies=[Depends(verify_webhook_token)])
def get_all_items(
    client: Optional[str] = Query("kodi"),
    client_id: Optional[str] = Query(None),
    date_from: Optional[str] = Query(None),
):
    now_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn = get_db_connection()
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()

    query = "SELECT * FROM watch_history WHERE 1=1"
    params = []

    if date_from:
        query += " AND created_at >= ?"
        params.append(date_from)

    cursor.execute(query, params)
    rows = cursor.fetchall()

    movies = []
    shows = defaultdict(lambda: {"title": "", "seasons": {}})

    for row in rows:
        item = dict(row)
        if item["media_type"] == "movie":
            movies.append(
                {
                    "id": item["id"],
                    "movie": {
                        "title": item["title"],
                        "year": item.get("year"),
                        "ids": {
                            "imdb": item["imdb_id"],
                            "tmdb": item["tmdb_id"],
                            "tvdb": item["tvdb_id"],
                        },
                    },
                    "watched_at": item["watched_at"],
                }
            )
        elif item["media_type"] == "episode":
            show_key = f"{item['show_title']}_{item['show_tmdb_id']}"
            if not shows[show_key]["title"]:
                shows[show_key]["title"] = item["show_title"]
                shows[show_key]["year"] = item.get("show_year")
                shows[show_key]["ids"] = {
                    "imdb": item.get("show_imdb_id"),
                    "tmdb": item.get("show_tmdb_id"),
                    "tvdb": item.get("show_tvdb_id"),
                }

            season_num = item["season"]
            if season_num not in shows[show_key]["seasons"]:
                shows[show_key]["seasons"][season_num] = []

            shows[show_key]["seasons"][season_num].append(
                {"id": item["id"], "number": item["episode"], "watched_at": item["watched_at"]}
            )

    shows_list = []
    for _, show_data in shows.items():
        seasons_list = [{"number": s_num, "episodes": eps} for s_num, eps in show_data["seasons"].items()]
        shows_list.append(
            {
                "show": {"title": show_data["title"], "year": show_data.get("year"), "ids": show_data.get("ids", {})},
                "seasons": seasons_list,
            }
        )

    target_client = client_id or "default_client"
    deleted_query = """
        SELECT d.* FROM deleted_history d
        LEFT JOIN deleted_history_acks a
          ON d.id = a.deleted_history_id AND a.client_id = ?
        WHERE a.id IS NULL
    """
    deleted_params = [target_client]

    if date_from:
        deleted_query += " AND d.deleted_at >= ?"
        deleted_params.append(date_from)

    cursor.execute(deleted_query, deleted_params)
    deleted_rows = cursor.fetchall()
    deleted_movies = []
    deleted_shows = []

    for row in deleted_rows:
        item = dict(row)
        if item["media_type"] == "movie":
            deleted_movies.append(item)
        elif item["media_type"] == "episode":
            deleted_shows.append(item)

    conn.close()
    return {
        "movies": movies,
        "shows": shows_list,
        "deleted_movies": deleted_movies,
        "deleted_shows": deleted_shows,
        "server_time": now_utc,
    }


@router.get("/api/time")
def get_server_time():
    now_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"server_time": now_utc}

