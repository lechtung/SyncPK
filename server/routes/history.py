import asyncio
import concurrent.futures
import datetime
import json
import math
import os
import random
import socket
import sqlite3
import time
import urllib.parse
from collections import deque
from typing import Optional

import httpx
import requests
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel

import auth
import config
import metadata
import plex
from db import get_db_connection

router = APIRouter()


class UpdateHistoryRequest(BaseModel):
    watched_at: str
    scope: Optional[str] = "episode"
    sync_remote: bool = True
    dist_mode: Optional[str] = "same"
    dist_order: Optional[str] = "asc"
    eps_per_day: Optional[int] = 1
    eps_min: Optional[int] = 1
    eps_max: Optional[int] = 3
    end_date: Optional[str] = None
    dist_between_type: Optional[str] = "fixed"


class RefreshMetadataRequest(BaseModel):
    id: int
    scope: Optional[str] = "item"
    days: Optional[int] = 7


class FixMatchRequest(BaseModel):
    id: int
    new_tmdb_id: int
    media_type: str  # "movie" or "tv" / "episode"
    season: Optional[int] = None
    episode: Optional[int] = None
    scope: Optional[str] = "item"  # "item" or "series"


class ManualAddRequest(BaseModel):
    tmdb_id: int
    media_type: str
    title: str
    watched_at: str
    sync_remote: bool
    season: Optional[int] = None
    episode: Optional[int] = None
    force_rewatch: bool = False


def get_items_for_scope(item: dict, scope: str, cursor) -> list:
    items_to_modify = []

    if item.get("media_type") == "episode" and scope != "episode":
        cloud_eps = plex.get_cloud_episodes_for_scope(
            item.get("plex_show_guid"), item.get("season"), item.get("episode"), scope
        )
        if cloud_eps:
            for ep in cloud_eps:
                items_to_modify.append(
                    {
                        "id": None,
                        "title": ep.get("title", f"Episodio {ep.get('index')}"),
                        "show_title": item.get("show_title"),
                        "media_type": "episode",
                        "season": ep.get("parentIndex"),
                        "episode": ep.get("index"),
                        "plex_guid": ep.get("guid"),
                        "plex_show_guid": item.get("plex_show_guid"),
                        "show_tmdb_id": item.get("show_tmdb_id"),
                        "duration": int(ep.get("duration", 0)) // 60000 if ep.get("duration") else 0,
                        "thumb": ep.get("thumb"),
                        "Guid": ep.get("Guid", []),
                        "poster_path": item.get("poster_path"),
                    }
                )
        else:
            show_tmdb_id = item.get("show_tmdb_id")
            show_title = item.get("show_title")
            base_where = (
                "(show_tmdb_id = ? OR (show_tmdb_id IS NULL AND show_title = ?))" if show_tmdb_id else "show_title = ?"
            )
            base_args = [show_tmdb_id, show_title] if show_tmdb_id else [show_title]

            if scope == "show":
                cursor.execute(f"SELECT * FROM watch_history WHERE {base_where}", base_args)
            elif scope == "season":
                cursor.execute(
                    f"SELECT * FROM watch_history WHERE {base_where} AND season = ?", base_args + [item.get("season")]
                )
            elif scope == "onwards":
                cursor.execute(
                    f"SELECT * FROM watch_history WHERE {base_where} AND (season > ? OR (season = ? AND episode >= ?))",
                    base_args + [item.get("season"), item.get("season"), item.get("episode")],
                )
            elif scope == "backwards":
                cursor.execute(
                    f"SELECT * FROM watch_history WHERE {base_where} AND (season < ? OR (season = ? AND episode <= ?))",
                    base_args + [item.get("season"), item.get("season"), item.get("episode")],
                )

            for r in cursor.fetchall():
                r_dict = dict(r)
                if not any(x.get("id") == r_dict["id"] for x in items_to_modify):
                    items_to_modify.append(r_dict)
    else:
        if item.get("id"):
            cursor.execute("SELECT * FROM watch_history WHERE id = ?", (item["id"],))
            items_to_modify = [dict(r) for r in cursor.fetchall()]
        else:
            items_to_modify = [item]

    return items_to_modify


def _update_in_background(item_id: int, req: UpdateHistoryRequest, main_loop=None):
    conn = get_db_connection()
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()

    cursor.execute("SELECT * FROM watch_history WHERE id = ?", (item_id,))
    item_row = cursor.fetchone()

    if not item_row:
        conn.close()
        raise HTTPException(status_code=404, detail="Item not found")

    item = dict(item_row)
    scope = req.scope or "episode"

    if os.getenv("DEBUG") == "true":
        print(f"[DEBUG] update_history_item: Modifying {item['title']}, Scope: {scope}, Dist: {getattr(req, 'dist_mode', 'same')}")

    items_to_modify = get_items_for_scope(item, scope, cursor)
    total_items = len(items_to_modify)
    conn.close()

    if total_items == 0:
        return {"success": True}

    sorted_items = sorted(items_to_modify, key=lambda x: (x.get("season") or 0, x.get("episode") or 0))

    if main_loop:
        try:
            asyncio.run_coroutine_threadsafe(
                config.manager.broadcast(
                    json.dumps(
                        {
                            "type": "bulk_update_start",
                            "total": total_items,
                            "scope": scope,
                            "season": item.get("season", ""),
                            "show_title": item.get("show_title", item.get("title", "")),
                        }
                    )
                ),
                main_loop,
            )
        except Exception:
            pass

    now_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    clean_date = req.watched_at
    if "." in clean_date:
        clean_date = clean_date.split(".")[0] + "Z"

    current_date = datetime.datetime.strptime(clean_date, "%Y-%m-%dT%H:%M:%SZ")

    dist_mode = getattr(req, "dist_mode", "same")
    if scope == "episode":
        dist_mode = "same"

    order = getattr(req, "dist_order", "asc")
    end_date = current_date
    if dist_mode == "between":
        if hasattr(req, "end_date") and req.end_date:
            clean_end = req.end_date.split(".")[0] + "Z" if "." in req.end_date else req.end_date
            end_date = datetime.datetime.strptime(clean_end, "%Y-%m-%dT%H:%M:%SZ")
        order = "asc" if end_date >= current_date else "desc"

    days_counts = []
    if dist_mode == "same":
        days_counts = [total_items]
    elif dist_mode == "fixed":
        eps = max(1, getattr(req, "eps_per_day", 1))
        days_counts = [eps] * (total_items // eps)
        if total_items % eps > 0:
            days_counts.append(total_items % eps)
    elif dist_mode == "random":
        eps_min = max(1, getattr(req, "eps_min", 1))
        eps_max = max(eps_min, getattr(req, "eps_max", 3))
        c_sum = 0
        while c_sum < total_items:
            r = random.randint(eps_min, eps_max)
            if c_sum + r > total_items:
                r = total_items - c_sum
            days_counts.append(r)
            c_sum += r
    elif dist_mode == "between":
        diff = abs((end_date.date() - current_date.date()).days) + 1
        if diff <= 0:
            diff = 1
        btype = getattr(req, "dist_between_type", "fixed")
        if btype == "fixed":
            base_r = total_items // diff
            rem = total_items % diff
            days_counts = [base_r] * diff
            for i in range(rem):
                days_counts[i] += 1
        else:
            base_r = total_items / diff
            eps_max = getattr(req, "eps_max", 3)
            max_allowed = max(eps_max, math.ceil(base_r) + 1)
            days_counts = [random.randint(1, max_allowed) for _ in range(diff)]
            while sum(days_counts) > total_items:
                m_val = max(days_counts)
                idx = days_counts.index(m_val)
                days_counts[idx] -= 1
            while sum(days_counts) < total_items:
                m_val = min(days_counts)
                idx = days_counts.index(m_val)
                days_counts[idx] += 1

    assigned_dates = []
    base_date = current_date
    for count in days_counts:
        if count <= 0:
            continue
        if count == 1:
            assigned_dates.append(base_date)
        else:
            if order == "asc":
                avail = (24 * 3600) - (base_date.hour * 3600 + base_date.minute * 60 + base_date.second) - 60
                if avail <= 0:
                    avail = 3600
                interval = avail / count
                for i in range(count):
                    assigned_dates.append(base_date + datetime.timedelta(seconds=int(interval * i)))
            else:
                avail = (base_date.hour * 3600 + base_date.minute * 60 + base_date.second) - 60
                if avail <= 0:
                    avail = 3600
                interval = avail / count
                for i in range(count):
                    assigned_dates.append(base_date - datetime.timedelta(seconds=int(interval * i)))

        if order == "asc":
            base_date += datetime.timedelta(days=1)
        else:
            base_date -= datetime.timedelta(days=1)

    if order == "desc":
        sorted_items.reverse()

    success_count = 0
    errors = []

    if len(sorted_items) != len(assigned_dates):
        print(f"⚠️ [dist] {len(sorted_items)} ítems pero {len(assigned_dates)} fechas generadas.")

    for target_item, assign_dt in zip(sorted_items, assigned_dates):
        watched_str = assign_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

        should_update_db = True
        if req.sync_remote:
            success = plex.perform_plex_surgery(target_item, watched_str, main_loop=main_loop)
            if not success:
                should_update_db = False
                errors.append(f"Fallo en Plex Cloud para: {target_item.get('title')}")
                print(f"Skipping DB update for {target_item.get('title')} because Plex surgery failed.")

        p_guid = target_item.get("plex_guid") or target_item.get("guid")
        if should_update_db:
            success_count += 1
            conn_update = get_db_connection()
            conn_update.row_factory = sqlite3.Row
            c_update = conn_update.cursor()

            row = None
            if target_item.get("id"):
                c_update.execute("SELECT id FROM watch_history WHERE id = ?", (target_item["id"],))
                row = c_update.fetchone()
            elif p_guid:
                c_update.execute("SELECT id FROM watch_history WHERE plex_guid = ?", (p_guid,))
                row = c_update.fetchone()
            elif (
                target_item.get("show_tmdb_id")
                and target_item.get("season") is not None
                and target_item.get("episode") is not None
            ):
                c_update.execute(
                    "SELECT id FROM watch_history WHERE media_type='episode' AND show_tmdb_id = ? AND season = ? AND episode = ?",
                    (target_item["show_tmdb_id"], target_item["season"], target_item["episode"]),
                )
                row = c_update.fetchone()
            elif (
                target_item.get("show_title")
                and target_item.get("season") is not None
                and target_item.get("episode") is not None
            ):
                c_update.execute(
                    "SELECT id FROM watch_history WHERE media_type='episode' AND show_title = ? AND season = ? AND episode = ?",
                    (target_item["show_title"], target_item["season"], target_item["episode"]),
                )
                row = c_update.fetchone()

            if row:
                if req.sync_remote:
                    c_update.execute(
                        "UPDATE watch_history SET watched_at = ?, created_at = ? WHERE id = ?",
                        (watched_str, now_utc, row["id"]),
                    )
                else:
                    c_update.execute("UPDATE watch_history SET watched_at = ? WHERE id = ?", (watched_str, row["id"]))
            else:
                imdb_id, tmdb_id, tvdb_id = plex.extract_ids(target_item.get("Guid", []))
                c_update.execute(
                    """
                    INSERT INTO watch_history (origin, title, show_title, media_type, season, episode, plex_guid, plex_show_guid, imdb_id, tmdb_id, tvdb_id, show_tmdb_id, watched_at, created_at, duration, poster_path)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        "manual",
                        target_item.get("title"),
                        target_item.get("show_title"),
                        "episode",
                        target_item.get("season"),
                        target_item.get("episode"),
                        p_guid,
                        target_item.get("plex_show_guid"),
                        imdb_id,
                        tmdb_id,
                        tvdb_id,
                        target_item.get("show_tmdb_id"),
                        watched_str,
                        now_utc,
                        target_item.get("duration", 0),
                        target_item.get("poster_path"),
                    ),
                )
                new_id = c_update.lastrowid

                try:
                    target_show = target_item.get("show_tmdb_id")
                    if target_show and config.TMDB_API_KEY:
                        updated_info = metadata.download_artwork_sync(
                            "episode",
                            tmdb_id,
                            target_show,
                            target_item.get("season"),
                            target_item.get("episode"),
                            target_item.get("title"),
                            target_item.get("show_title"),
                        )
                        p_art = updated_info.get("poster_path") or None
                        f_art = updated_info.get("fanart_path") or None
                        u_title = updated_info.get("title") or None
                        u_show_title = updated_info.get("show_title") or None
                        c_update.execute(
                            """
                            UPDATE watch_history
                            SET poster_path = COALESCE(?, poster_path),
                                fanart_path = COALESCE(?, fanart_path),
                                title = COALESCE(?, title),
                                show_title = COALESCE(?, show_title)
                            WHERE id = ?
                            """,
                            (p_art, f_art, u_title, u_show_title, new_id),
                        )
                except Exception as e:
                    print(f"Error descargando carátulas TMDB para episodio {target_item.get('title')}: {e}")

            conn_update.commit()
            conn_update.close()

        time.sleep(0.75)

        if main_loop:
            try:
                asyncio.run_coroutine_threadsafe(
                    config.manager.broadcast(
                        json.dumps(
                            {
                                "type": "bulk_update_progress",
                                "current": success_count,
                                "total": total_items,
                                "item_title": target_item.get("title"),
                                "season": target_item.get("season", ""),
                                "episode": target_item.get("episode", ""),
                            }
                        )
                    ),
                    main_loop,
                )
            except Exception:
                pass

    if success_count == total_items:
        print("[background] Update success")
    elif success_count > 0:
        print(f"[background] Update partial errors: {errors}")
    else:
        print(f"[background] Update error: {errors}")

    if main_loop:
        try:
            msg = json.dumps({"type": "reload_history"})
            asyncio.run_coroutine_threadsafe(config.manager.broadcast(msg), main_loop)
        except Exception as e:
            print(f"[background] Error broadcasting reload: {e}")


@router.get("/api/history")
def get_history(
    limit: int = 20,
    offset: int = 0,
    type: str = "all",
    year: str = "all",
    month: str = "all",
    search: str = "",
    authorization: str = Depends(auth.verify_api_key),
):
    limit = max(1, min(limit, 100))
    offset = max(0, offset)
    conn = get_db_connection()
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()

    query = "SELECT * FROM watch_history WHERE 1=1"
    params = []

    if type != "all":
        query += " AND media_type = ?"
        params.append(type)
    if year != "all":
        query += " AND strftime('%Y', watched_at) = ?"
        params.append(year)
    if month != "all":
        month_str = str(month).zfill(2)
        query += " AND strftime('%m', watched_at) = ?"
        params.append(month_str)
    if search:
        query += " AND (title LIKE ? OR show_title LIKE ?)"
        params.extend([f"%{search}%", f"%{search}%"])

    query += " ORDER BY watched_at DESC, id DESC LIMIT ? OFFSET ?"
    params.extend([limit, offset])

    cursor.execute(query, params)
    items = [dict(row) for row in cursor.fetchall()]
    conn.close()
    return {"items": items}


@router.get("/api/stats")
def get_stats(
    type: str = "all",
    year: str = "all",
    month: str = "all",
    search: str = "",
    authorization: str = Depends(auth.verify_api_key),
):
    conn = get_db_connection()
    cursor = conn.cursor()

    base_query = " FROM watch_history WHERE 1=1"
    params = []

    if type != "all":
        base_query += " AND media_type = ?"
        params.append(type)
    if year != "all":
        base_query += " AND strftime('%Y', watched_at) = ?"
        params.append(year)
    if month != "all":
        month_str = str(month).zfill(2)
        base_query += " AND strftime('%m', watched_at) = ?"
        params.append(month_str)
    if search:
        base_query += " AND (title LIKE ? OR show_title LIKE ?)"
        params.extend([f"%{search}%", f"%{search}%"])

    cursor.execute("SELECT COUNT(*), SUM(duration)" + base_query + " AND media_type = 'movie'", params)
    row = cursor.fetchone()
    movies_count = row[0] or 0
    movies_hours = round((row[1] or 0) / 60.0, 1)

    cursor.execute("SELECT COUNT(*), SUM(duration)" + base_query + " AND media_type = 'episode'", params)
    row = cursor.fetchone()
    episodes_count = row[0] or 0
    episodes_hours = round((row[1] or 0) / 60.0, 1)

    cursor.execute("SELECT DISTINCT strftime('%Y', watched_at) FROM watch_history WHERE watched_at IS NOT NULL ORDER BY 1 DESC")
    available_years = [str(r[0]) for r in cursor.fetchall() if r[0]]

    conn.close()
    settings = config.load_settings()
    return {
        "movies_count": movies_count,
        "movies_hours": movies_hours,
        "episodes_count": episodes_count,
        "episodes_hours": episodes_hours,
        "sync_state": settings.get("sync_state", 0),
        "available_years": available_years,
    }


@router.get("/api/logs")
def get_logs(authorization: str = Depends(auth.verify_api_key)):
    try:
        if os.path.exists(config.LOG_FILE):
            with open(config.LOG_FILE, "r", encoding="utf-8") as f:
                lines = deque(f, maxlen=200)
            return {"logs": "".join(lines)}
        return {"logs": "No logs available."}
    except Exception as e:
        return {"logs": f"Error leyendo logs: {e}"}


@router.get("/api/download_logs", dependencies=[Depends(auth.verify_api_key)])
def download_logs():
    try:
        if os.path.exists(config.LOG_FILE):
            return FileResponse(path=config.LOG_FILE, filename="syncpk_logs.txt", media_type="text/plain")
        return Response(content="No logs available.", media_type="text/plain")
    except Exception as e:
        return {"error": f"Error descargando logs: {config.sanitize_log(str(e))}"}


@router.delete("/api/history/{item_id}")
def delete_history_item(
    item_id: int,
    scope: str = "episode",
    sync_remote: bool = False,
    authorization: str = Depends(auth.verify_api_key),
):
    if os.getenv("DEBUG") == "true":
        print(f"[DEBUG] delete_history_item: Deleting item_id {item_id}, scope={scope}, sync_remote={sync_remote}")
    conn = get_db_connection()
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()

    cursor.execute("SELECT * FROM watch_history WHERE id = ?", (item_id,))
    row = cursor.fetchone()
    if not row:
        conn.close()
        return {"success": False, "status": "error", "errors": ["Item not found"]}

    item = dict(row)
    items_to_delete = get_items_for_scope(item, scope, cursor)

    total_items = len(items_to_delete)
    success_count = 0
    errors = []

    for d_item in items_to_delete:
        should_delete_db = True
        if sync_remote:
            success = plex.unscrobble_plex(d_item)
            if not success:
                should_delete_db = False
                errors.append(f"Fallo al eliminar en Plex para: {d_item.get('title')}")
                print(f"Skipping DB delete for {d_item.get('title')} because Plex unscrobble failed.")

        if should_delete_db:
            success_count += 1
            if sync_remote:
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
                        d_item.get("id"),
                        d_item.get("media_type"),
                        d_item.get("title"),
                        d_item.get("show_title"),
                        d_item.get("season"),
                        d_item.get("episode"),
                        d_item.get("tmdb_id"),
                        d_item.get("imdb_id"),
                        d_item.get("tvdb_id"),
                        d_item.get("show_tmdb_id"),
                        d_item.get("show_imdb_id"),
                        d_item.get("show_tvdb_id"),
                        d_item.get("year"),
                        d_item.get("show_year"),
                        now_utc,
                    ),
                )

            if d_item.get("id"):
                cursor.execute("DELETE FROM watch_history WHERE id = ?", (d_item["id"],))
            elif d_item.get("plex_guid"):
                cursor.execute("DELETE FROM watch_history WHERE plex_guid = ?", (d_item.get("plex_guid"),))

            p_path = d_item.get("poster_path")
            f_path = d_item.get("fanart_path")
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

    conn.commit()
    conn.close()

    if success_count == total_items:
        return {"success": True, "status": "success"}
    elif success_count > 0:
        return {"success": True, "status": "partial", "errors": errors}
    return {"success": False, "status": "error", "errors": errors}


@router.post("/api/cache/clean")
def clean_image_cache(authorization: str = Depends(auth.verify_api_key)):
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT DISTINCT poster_path FROM watch_history WHERE poster_path IS NOT NULL")
    used_posters = {row[0] for row in cursor.fetchall()}
    cursor.execute("SELECT DISTINCT fanart_path FROM watch_history WHERE fanart_path IS NOT NULL")
    used_fanarts = {row[0] for row in cursor.fetchall()}
    conn.close()

    deleted_count = 0
    posters_dir = os.path.join(config.CACHE_PATH, "posters")
    if os.path.exists(posters_dir):
        for filename in os.listdir(posters_dir):
            if filename.endswith(".jpg") and filename not in used_posters:
                try:
                    os.remove(os.path.join(posters_dir, filename))
                    deleted_count += 1
                except Exception:
                    pass

    fanarts_dir = os.path.join(config.CACHE_PATH, "fanarts")
    if os.path.exists(fanarts_dir):
        for filename in os.listdir(fanarts_dir):
            if filename.endswith(".jpg") and filename not in used_fanarts:
                try:
                    os.remove(os.path.join(fanarts_dir, filename))
                    deleted_count += 1
                except Exception:
                    pass

    return {"status": "success", "deleted": deleted_count}


@router.put("/api/history/{item_id}")
async def update_history_item(
    item_id: int,
    req: UpdateHistoryRequest,
    background_tasks: BackgroundTasks,
    authorization: str = Depends(auth.verify_api_key),
):
    loop = asyncio.get_running_loop()
    background_tasks.add_task(_update_in_background, item_id, req, loop)
    return {"success": True, "status": "success", "message": "Procesando en segundo plano..."}


def _prewarm_tmdb_dns():
    for tmdb_host in ("api.themoviedb.org", "image.tmdb.org"):
        try:
            socket.getaddrinfo(tmdb_host, 443)
        except Exception:
            pass


@router.post("/api/history/refresh_metadata")
async def refresh_history_metadata(req: RefreshMetadataRequest, authorization: str = Depends(auth.verify_api_key)):
    conn = get_db_connection()
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM watch_history WHERE id = ?", (req.id,))
    target_row = cursor.fetchone()
    if not target_row:
        conn.close()
        return JSONResponse(status_code=404, content={"status": "error", "message": "Item not found"})

    target_item = dict(target_row)

    if req.scope == "item":
        cursor.execute(
            "SELECT id, tmdb_id, show_tmdb_id, media_type, season, episode, title, show_title, poster_path, fanart_path FROM watch_history WHERE id = ?",
            (req.id,),
        )
    elif req.scope == "series" and target_item.get("media_type") == "episode":
        s_id = target_item.get("show_tmdb_id")
        s_title = target_item.get("show_title")
        if s_id:
            cursor.execute(
                "SELECT id, tmdb_id, show_tmdb_id, media_type, season, episode, title, show_title, poster_path, fanart_path FROM watch_history WHERE media_type = 'episode' AND (show_tmdb_id = ? OR show_title = ?)",
                (s_id, s_title),
            )
        else:
            cursor.execute(
                "SELECT id, tmdb_id, show_tmdb_id, media_type, season, episode, title, show_title, poster_path, fanart_path FROM watch_history WHERE media_type = 'episode' AND show_title = ?",
                (s_title,),
            )
    elif req.scope == "day":
        day_str = (target_item.get("watched_at") or "")[:10]
        cursor.execute(
            "SELECT id, tmdb_id, show_tmdb_id, media_type, season, episode, title, show_title, poster_path, fanart_path FROM watch_history WHERE substr(watched_at, 1, 10) = ?",
            (day_str,),
        )
    elif req.scope == "days":
        d_val = max(1, min(365, int(req.days or 7)))
        cutoff = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=d_val)).strftime("%Y-%m-%dT%H:%M:%SZ")
        cursor.execute(
            "SELECT id, tmdb_id, show_tmdb_id, media_type, season, episode, title, show_title, poster_path, fanart_path FROM watch_history WHERE watched_at >= ?",
            (cutoff,),
        )
    else:
        cursor.execute(
            "SELECT id, tmdb_id, show_tmdb_id, media_type, season, episode, title, show_title, poster_path, fanart_path FROM watch_history WHERE id = ?",
            (req.id,),
        )

    rows = cursor.fetchall()
    conn.close()

    total = len(rows)
    if total == 0:
        return {"status": "success", "updated": 0, "total": 0}

    updated_count = 0
    await run_in_threadpool(_prewarm_tmdb_dns)

    async with httpx.AsyncClient() as client:
        chunk_size = 10
        conn = get_db_connection()
        cursor = conn.cursor()

        for i in range(0, total, chunk_size):
            chunk = rows[i : i + chunk_size]
            tasks = []
            for r in chunk:
                r_id, m_tmdb, s_tmdb, m_type, season, episode, title, show_title, p_path, f_path = r
                t_movie = m_tmdb if m_type == "movie" else None
                t_show = (s_tmdb or m_tmdb) if m_type == "episode" else None
                tasks.append(metadata.download_artwork_async(client, m_type, t_movie, t_show, season, episode, title, show_title))

            results = await asyncio.gather(*tasks, return_exceptions=True)

            for r, res in zip(chunk, results):
                if isinstance(res, Exception) or not isinstance(res, dict):
                    continue
                r_id = r[0]
                p_p = res.get("poster_path") or None
                f_p = res.get("fanart_path") or None
                u_t = res.get("title") or None
                u_st = res.get("show_title") or None

                cursor.execute(
                    """
                    UPDATE watch_history
                    SET poster_path = COALESCE(?, poster_path),
                        fanart_path = COALESCE(?, fanart_path),
                        title = COALESCE(?, title),
                        show_title = COALESCE(?, show_title)
                    WHERE id = ?
                    """,
                    (p_p, f_p, u_t, u_st, r_id),
                )
                updated_count += 1

            conn.commit()

            if total > 1:
                try:
                    await config.manager.broadcast(
                        json.dumps({"type": "bulk_update_progress", "current": min(i + chunk_size, total), "total": total})
                    )
                except Exception:
                    pass
            await asyncio.sleep(0.1)

        conn.close()

    try:
        await config.manager.broadcast(json.dumps({"type": "reload_history"}))
    except Exception:
        pass

    return {"status": "success", "updated": updated_count, "total": total}


@router.post("/api/history/fix_match")
async def fix_history_match(req: FixMatchRequest, authorization: str = Depends(auth.verify_api_key)):
    conn = get_db_connection()
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM watch_history WHERE id = ?", (req.id,))
    target_row = cursor.fetchone()
    if not target_row:
        conn.close()
        return JSONResponse(status_code=404, content={"status": "error", "message": "Item not found"})

    target_item = dict(target_row)
    sync_lang = os.getenv("SYNC_LANGUAGE", "en")
    target_media_type = "episode" if req.media_type in ["tv", "episode"] else "movie"
    same_media_type = target_item.get("media_type") == target_media_type
    now_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    tmdb_headers = {}
    if len(config.TMDB_API_KEY) > 40:
        tmdb_headers["Authorization"] = f"Bearer {config.TMDB_API_KEY}"
        auth_param = ""
    else:
        auth_param = f"api_key={config.TMDB_API_KEY}&"

    updated_count = 0
    await run_in_threadpool(_prewarm_tmdb_dns)

    async with httpx.AsyncClient() as client:
        if target_media_type == "movie":
            updated_info = await metadata.download_artwork_async(
                client, "movie", req.new_tmdb_id, None, None, None, "", ""
            )

            m_data = await metadata.fetch_json(
                client,
                f"https://api.themoviedb.org/3/movie/{req.new_tmdb_id}?{auth_param}language={sync_lang}&append_to_response=external_ids",
                headers=tmdb_headers,
            )
            new_year = None
            new_imdb_id = None
            if m_data:
                if m_data.get("release_date"):
                    try:
                        new_year = int(m_data["release_date"].split("-")[0])
                    except Exception:
                        pass
                new_imdb_id = (m_data.get("external_ids") or {}).get("imdb_id") or m_data.get("imdb_id")

            p_p = updated_info.get("poster_path")
            f_p = updated_info.get("fanart_path")
            new_title = updated_info.get("title") or (m_data.get("title") if m_data else None) or target_item.get("title")

            # Recalculate plex_guid against fresh local Plex library so subsequent edits/deletes target the corrected movie
            new_plex_guid = None
            try:
                plex_movies, _ = await run_in_threadpool(plex.get_plex_items_map, True)
                matched = plex.match_movie(
                    {"movie": {"title": new_title}},
                    plex_movies,
                    tmdb_id=req.new_tmdb_id,
                    year=new_year,
                    imdb_id=new_imdb_id,
                )
                if matched:
                    new_plex_guid = matched.get("guid")
            except Exception as e:
                print(f"[fix_match] Could not refresh Plex movie GUID: {e}")

            keep_kodi_id = target_item.get("kodi_id") if same_media_type else None

            cursor.execute(
                """
                UPDATE watch_history
                SET media_type = 'movie',
                    tmdb_id = ?,
                    show_tmdb_id = NULL,
                    show_imdb_id = NULL,
                    show_tvdb_id = NULL,
                    imdb_id = ?,
                    tvdb_id = NULL,
                    plex_guid = ?,
                    plex_show_guid = NULL,
                    kodi_id = ?,
                    kodi_show_id = NULL,
                    season = NULL,
                    episode = NULL,
                    show_title = NULL,
                    show_year = NULL,
                    title = ?,
                    year = COALESCE(?, year),
                    poster_path = COALESCE(?, poster_path),
                    fanart_path = COALESCE(?, fanart_path),
                    created_at = ?
                WHERE id = ?
                """,
                (req.new_tmdb_id, new_imdb_id, new_plex_guid, keep_kodi_id, new_title, new_year, p_p, f_p, now_utc, req.id),
            )
            conn.commit()
            updated_count = 1
        else:
            new_show_id = req.new_tmdb_id
            new_season = req.season or target_item.get("season") or 1
            new_episode = req.episode or target_item.get("episode") or 1

            s_data = await metadata.fetch_json(
                client,
                f"https://api.themoviedb.org/3/tv/{new_show_id}?{auth_param}language={sync_lang}&append_to_response=external_ids",
                headers=tmdb_headers,
            )
            new_show_year = None
            new_show_imdb_id = None
            new_show_tvdb_id = None
            tmdb_show_name = None
            if s_data:
                if s_data.get("first_air_date"):
                    try:
                        new_show_year = int(s_data["first_air_date"].split("-")[0])
                    except Exception:
                        pass
                ext_ids = s_data.get("external_ids") or {}
                new_show_imdb_id = ext_ids.get("imdb_id")
                if ext_ids.get("tvdb_id"):
                    new_show_tvdb_id = str(ext_ids["tvdb_id"])
                tmdb_show_name = s_data.get("name") or s_data.get("original_name")

            new_plex_show_guid = None
            plex_ep_guids = {}
            try:
                _, plex_shows = await run_in_threadpool(plex.get_plex_items_map, True)
                s_key = plex.match_show(
                    {"show": {"title": tmdb_show_name or target_item.get("show_title") or ""}},
                    plex_shows,
                    show_tmdb_id=new_show_id,
                    year=new_show_year,
                    show_imdb_id=new_show_imdb_id,
                    show_tvdb_id=new_show_tvdb_id,
                )
                if s_key:
                    for ps in plex_shows:
                        if str(ps.get("ratingKey")) == str(s_key):
                            new_plex_show_guid = ps.get("guid")
                            break

                    def _fetch_show_leaves():
                        r = requests.get(
                            f"{config.PLEX_URL}/library/metadata/{s_key}/allLeaves",
                            headers=config.plex_headers,
                            timeout=10,
                        )
                        if r.status_code == 200:
                            return r.json().get("MediaContainer", {}).get("Metadata", [])
                        return []

                    for pep in await run_in_threadpool(_fetch_show_leaves):
                        if pep.get("parentIndex") is not None and pep.get("index") is not None:
                            plex_ep_guids[(int(pep["parentIndex"]), int(pep["index"]))] = pep.get("guid")
            except Exception as e:
                print(f"[fix_match] Could not refresh Plex show GUID: {e}")

            if req.scope == "series" and target_item.get("media_type") == "episode":
                old_show_id = target_item.get("show_tmdb_id")
                old_show_title = target_item.get("show_title")
                if old_show_id:
                    cursor.execute(
                        "SELECT id, season, episode, title, show_title, kodi_id, kodi_show_id FROM watch_history WHERE media_type = 'episode' AND (show_tmdb_id = ? OR show_title = ?)",
                        (old_show_id, old_show_title),
                    )
                else:
                    cursor.execute(
                        "SELECT id, season, episode, title, show_title, kodi_id, kodi_show_id FROM watch_history WHERE media_type = 'episode' AND show_title = ?",
                        (old_show_title,),
                    )
                rows_to_update = cursor.fetchall()
            else:
                rows_to_update = [
                    (
                        req.id,
                        new_season,
                        new_episode,
                        target_item.get("title"),
                        target_item.get("show_title"),
                        target_item.get("kodi_id"),
                        target_item.get("kodi_show_id"),
                    )
                ]

            for r_id, s_num, e_num, old_t, old_st, old_kodi_id, old_kodi_show_id in rows_to_update:
                updated_info = await metadata.download_artwork_async(
                    client, "episode", None, new_show_id, s_num, e_num, old_t, old_st
                )
                p_p = updated_info.get("poster_path")
                f_p = updated_info.get("fanart_path")
                u_title = updated_info.get("title")
                u_show_title = updated_info.get("show_title") or tmdb_show_name
                ep_plex_guid = (
                    plex_ep_guids.get((int(s_num), int(e_num)))
                    if s_num is not None and e_num is not None
                    else None
                )
                keep_kodi_id = old_kodi_id if same_media_type else None
                keep_kodi_show_id = old_kodi_show_id if same_media_type else None

                cursor.execute(
                    """
                    UPDATE watch_history
                    SET media_type = 'episode',
                        show_tmdb_id = ?,
                        show_imdb_id = ?,
                        show_tvdb_id = ?,
                        show_year = COALESCE(?, show_year),
                        tmdb_id = NULL,
                        imdb_id = NULL,
                        tvdb_id = NULL,
                        plex_guid = ?,
                        plex_show_guid = ?,
                        kodi_id = ?,
                        kodi_show_id = ?,
                        season = ?,
                        episode = ?,
                        title = COALESCE(?, title),
                        show_title = COALESCE(?, show_title),
                        poster_path = COALESCE(?, poster_path),
                        fanart_path = COALESCE(?, fanart_path),
                        created_at = ?
                    WHERE id = ?
                    """,
                    (
                        new_show_id,
                        new_show_imdb_id,
                        new_show_tvdb_id,
                        new_show_year,
                        ep_plex_guid,
                        new_plex_show_guid,
                        keep_kodi_id,
                        keep_kodi_show_id,
                        s_num,
                        e_num,
                        u_title,
                        u_show_title,
                        p_p,
                        f_p,
                        now_utc,
                        r_id,
                    ),
                )
                updated_count += 1

            conn.commit()

    conn.close()

    try:
        await config.manager.broadcast(json.dumps({"type": "reload_history"}))
    except Exception:
        pass

    return {"status": "success", "updated": updated_count}


@router.get("/api/tmdb/search")
def search_tmdb(q: str, lang: str = None, authorization: str = Depends(auth.verify_api_key)):
    if not q or len(q) < 3:
        return {"results": []}

    sync_lang = os.getenv("SYNC_LANGUAGE", "es")
    url = f"https://api.themoviedb.org/3/search/multi?language={sync_lang}&query={requests.utils.quote(q)}&page=1&include_adult=false"
    try:
        res = metadata.tmdb_get(url, timeout=5)
        if res.status_code == 200:
            results = res.json().get("results", [])
            filtered = [r for r in results if r.get("media_type") in ["movie", "tv"]]
            return {"results": filtered}
    except Exception as e:
        print(f"Error searching TMDB: {config.sanitize_log(str(e))}")
    return {"results": []}


def _fetch_tmdb_cached(cache_key: tuple, url: str, timeout: int = 8):
    cached = metadata.tmdb_detail_cache.get(cache_key)
    if cached is not None:
        return 200, cached
    res = metadata.tmdb_get(url, timeout=timeout)
    if res.status_code == 200:
        payload = res.json()
        metadata.tmdb_detail_cache.set(cache_key, payload)
        return 200, payload
    return res.status_code, None


def _get_tv_full_cached(show_tmdb_id: int, sync_lang: str, timeout: int = 8):
    show_url = f"https://api.themoviedb.org/3/tv/{show_tmdb_id}?language={sync_lang}&append_to_response=credits,external_ids,content_ratings"
    return _fetch_tmdb_cached(("tv_full", show_tmdb_id, sync_lang), show_url, timeout=timeout)


@router.get("/api/media/ratings")
def get_media_ratings(
    media_type: str,
    tmdb_id: Optional[int] = None,
    show_tmdb_id: Optional[int] = None,
    imdb_id: Optional[str] = None,
    ep_imdb_id: Optional[str] = None,
    show_imdb_id: Optional[str] = None,
    season: Optional[int] = None,
    episode: Optional[int] = None,
    authorization: str = Depends(auth.verify_api_key),
):
    if media_type == "episode":
        ratings = metadata.fetch_episode_external_ratings(
            ep_imdb_id=ep_imdb_id,
            show_imdb_id=show_imdb_id,
            show_tmdb_id=show_tmdb_id or tmdb_id,
            season=season,
            episode=episode,
        )
    else:
        target_type = "movie" if media_type == "movie" else "tv"
        ratings = metadata.fetch_external_ratings(
            imdb_id=imdb_id,
            tmdb_id=tmdb_id,
            media_type=target_type,
        )
    return {"ratings": ratings}


@router.get("/api/media/details_live")
def get_media_details_live(
    media_type: str,
    tmdb_id: int,
    include_ratings: bool = True,
    authorization: str = Depends(auth.verify_api_key),
):
    sync_lang = os.getenv("SYNC_LANGUAGE", "es")
    target_type = "movie" if media_type == "movie" else "tv"

    try:
        if target_type == "tv":
            status_code, data = _get_tv_full_cached(tmdb_id, sync_lang, timeout=8)
        else:
            tmdb_url = f"https://api.themoviedb.org/3/movie/{tmdb_id}?language={sync_lang}&append_to_response=credits,external_ids,release_dates"
            status_code, data = _fetch_tmdb_cached(("movie_full", tmdb_id, sync_lang), tmdb_url, timeout=8)
        if status_code != 200 or data is None:
            return JSONResponse(status_code=status_code, content={"status": "error", "message": "TMDB error"})
    except Exception as e:
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})

    age_rating = None
    if target_type == "tv":
        cr_results = data.get("content_ratings", {}).get("results", [])
        for cr in cr_results:
            if cr.get("iso_3166_1") == "ES" and cr.get("rating"):
                age_rating = cr["rating"]
                break
        if not age_rating:
            for cr in cr_results:
                if cr.get("iso_3166_1") == "US" and cr.get("rating"):
                    age_rating = cr["rating"]
                    break
        if not age_rating and cr_results:
            age_rating = cr_results[0].get("rating")
    else:
        rd_results = data.get("release_dates", {}).get("results", [])
        for rd in rd_results:
            if rd.get("iso_3166_1") == "ES":
                for item in rd.get("release_dates", []):
                    if item.get("certification"):
                        age_rating = item["certification"]
                        break
                if age_rating:
                    break
        if not age_rating:
            for rd in rd_results:
                if rd.get("iso_3166_1") == "US":
                    for item in rd.get("release_dates", []):
                        if item.get("certification"):
                            age_rating = item["certification"]
                            break
                    if age_rating:
                        break

    cast_list = [
        {
            "name": c.get("name"),
            "character": c.get("character"),
            "profile_path": f"https://image.tmdb.org/t/p/w185{c['profile_path']}" if c.get("profile_path") else None,
        }
        for c in data.get("credits", {}).get("cast", [])[:10]
    ]

    if target_type == "tv":
        creators = [cr["name"] for cr in data.get("created_by", []) if cr.get("name")]
    else:
        creators = [
            crew["name"]
            for crew in data.get("credits", {}).get("crew", [])
            if crew.get("job") == "Director" and crew.get("name")
        ]

    genres = [g.get("name") for g in data.get("genres", []) if g.get("name")]
    imdb_id = data.get("external_ids", {}).get("imdb_id") or data.get("imdb_id")
    has_provider = bool(config.OMDB_API_KEY or config.MDBLIST_API_KEY)
    omdb_ratings = (
        metadata.fetch_external_ratings(imdb_id=imdb_id, tmdb_id=tmdb_id, media_type=target_type)
        if include_ratings
        else {}
    )

    return {
        "media_type": target_type,
        "tmdb_id": tmdb_id,
        "imdb_id": imdb_id,
        "has_external_ratings_provider": has_provider,
        "title": data.get("name" if target_type == "tv" else "title"),
        "original_title": data.get("original_name" if target_type == "tv" else "original_title"),
        "tagline": data.get("tagline"),
        "overview": data.get("overview") or data.get("tagline") or "",
        "poster_path": f"https://image.tmdb.org/t/p/w500{data['poster_path']}" if data.get("poster_path") else None,
        "backdrop_path": f"https://image.tmdb.org/t/p/w1280{data['backdrop_path']}" if data.get("backdrop_path") else None,
        "release_year": (data.get("first_air_date") or data.get("release_date") or "")[:4],
        "status": data.get("status"),
        "genres": genres,
        "age_rating": age_rating,
        "tmdb_vote_average": round(data.get("vote_average", 0), 1),
        "tmdb_vote_count": data.get("vote_count", 0),
        "ratings": omdb_ratings,
        "creators": creators,
        "cast": cast_list,
        "number_of_seasons": data.get("number_of_seasons"),
        "number_of_episodes": data.get("number_of_episodes"),
        "runtime": data.get("runtime") or (data.get("episode_run_time", [None])[0] if data.get("episode_run_time") else None),
    }


@router.get("/api/history/watch_date")
def get_watch_date(
    media_type: str,
    tmdb_id: int = None,
    show_tmdb_id: int = None,
    season: int = None,
    episode: int = None,
    authorization: str = Depends(auth.verify_api_key),
):
    try:
        conn = get_db_connection()
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        if media_type == "episode" and show_tmdb_id and season is not None and episode is not None:
            cur.execute(
                "SELECT watched_at, origin FROM watch_history WHERE media_type='episode' AND show_tmdb_id=? AND season=? AND episode=? ORDER BY watched_at DESC LIMIT 1",
                (show_tmdb_id, season, episode),
            )
        elif media_type == "movie" and tmdb_id:
            cur.execute(
                "SELECT watched_at, origin FROM watch_history WHERE media_type='movie' AND tmdb_id=? ORDER BY watched_at DESC LIMIT 1",
                (tmdb_id,),
            )
        else:
            conn.close()
            return JSONResponse(status_code=400, content={"status": "error", "message": "Invalid parameters"})
        row = cur.fetchone()
        conn.close()
        if row:
            return {"watched_at": row["watched_at"], "origin": row["origin"]}
        return {"watched_at": None, "origin": None}
    except Exception as e:
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})


@router.get("/api/media/episode_details")
def get_episode_details(
    show_tmdb_id: int,
    season: int,
    episode: int,
    include_ratings: bool = True,
    authorization: str = Depends(auth.verify_api_key),
):
    sync_lang = os.getenv("SYNC_LANGUAGE", "es")
    ep_url = f"https://api.themoviedb.org/3/tv/{show_tmdb_id}/season/{season}/episode/{episode}?language={sync_lang}&append_to_response=credits,external_ids"

    def _safe_show():
        try:
            st, d = _get_tv_full_cached(show_tmdb_id, sync_lang, timeout=6)
            return d if st == 200 and d else {}
        except Exception:
            return {}

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f_ep = pool.submit(_fetch_tmdb_cached, ("ep_full", show_tmdb_id, season, episode, sync_lang), ep_url, 8)
            f_show = pool.submit(_safe_show)
            ep_status, ep = f_ep.result()
            show_data = f_show.result()
        if ep_status != 200 or ep is None:
            return JSONResponse(status_code=ep_status, content={"status": "error", "message": "TMDB episode error"})
    except Exception as e:
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})

    age_rating = None
    cr_results = show_data.get("content_ratings", {}).get("results", [])
    for cr in cr_results:
        if cr.get("iso_3166_1") == "ES" and cr.get("rating"):
            age_rating = cr["rating"]
            break
    if not age_rating:
        for cr in cr_results:
            if cr.get("iso_3166_1") == "US" and cr.get("rating"):
                age_rating = cr["rating"]
                break
    if not age_rating and cr_results:
        age_rating = cr_results[0].get("rating")

    cast_list = [
        {
            "name": c.get("name"),
            "character": c.get("character"),
            "profile_path": f"https://image.tmdb.org/t/p/w185{c['profile_path']}" if c.get("profile_path") else None,
        }
        for c in ep.get("credits", {}).get("cast", [])[:10]
    ]
    guest_stars_list = [
        {
            "name": c.get("name"),
            "character": c.get("character"),
            "profile_path": f"https://image.tmdb.org/t/p/w185{c['profile_path']}" if c.get("profile_path") else None,
        }
        for c in ep.get("guest_stars", [])[:10]
    ]
    directors = [c.get("name") for c in ep.get("credits", {}).get("crew", []) if c.get("job") == "Director" and c.get("name")]

    still_path = ep.get("still_path")
    backdrop_path = show_data.get("backdrop_path")
    show_poster_path = show_data.get("poster_path")

    season_poster_path = None
    for s in show_data.get("seasons", []):
        if s.get("season_number") == season:
            season_poster_path = s.get("poster_path")
            break
    if not season_poster_path:
        season_poster_path = show_poster_path

    ep_imdb_id = ep.get("external_ids", {}).get("imdb_id")
    show_imdb_id = show_data.get("external_ids", {}).get("imdb_id")
    has_provider = bool(config.OMDB_API_KEY or config.MDBLIST_API_KEY)
    omdb_ratings = (
        metadata.fetch_episode_external_ratings(
            ep_imdb_id=ep_imdb_id,
            show_imdb_id=show_imdb_id,
            show_tmdb_id=show_tmdb_id,
            season=season,
            episode=episode,
        )
        if include_ratings
        else {}
    )

    return {
        "media_type": "episode",
        "show_tmdb_id": show_tmdb_id,
        "ep_imdb_id": ep_imdb_id,
        "show_imdb_id": show_imdb_id,
        "has_external_ratings_provider": has_provider,
        "show_name": show_data.get("name") or show_data.get("original_name"),
        "show_year": (show_data.get("first_air_date") or "")[:4],
        "show_poster_path": f"https://image.tmdb.org/t/p/w500{show_poster_path}" if show_poster_path else None,
        "season_poster_path": f"https://image.tmdb.org/t/p/w500{season_poster_path}" if season_poster_path else None,
        "backdrop_path": f"https://image.tmdb.org/t/p/w1280{backdrop_path}" if backdrop_path else None,
        "still_path": f"https://image.tmdb.org/t/p/w780{still_path}" if still_path else None,
        "title": ep.get("name"),
        "season": season,
        "episode": episode,
        "overview": ep.get("overview") or "",
        "air_date": ep.get("air_date"),
        "runtime": ep.get("runtime"),
        "tmdb_vote_average": round(ep.get("vote_average", 0), 1),
        "tmdb_vote_count": ep.get("vote_count", 0),
        "ratings": omdb_ratings,
        "directors": directors,
        "cast": cast_list,
        "guest_stars": guest_stars_list,
        "genres": [g.get("name") for g in show_data.get("genres", []) if g.get("name")],
        "age_rating": age_rating,
        "number_of_seasons": show_data.get("number_of_seasons"),
    }


@router.get("/api/media/season_details")
def get_season_details(show_tmdb_id: int, season: int, authorization: str = Depends(auth.verify_api_key)):
    sync_lang = os.getenv("SYNC_LANGUAGE", "es")
    season_url = f"https://api.themoviedb.org/3/tv/{show_tmdb_id}/season/{season}?language={sync_lang}"

    def _safe_show():
        try:
            st, d = _get_tv_full_cached(show_tmdb_id, sync_lang, timeout=6)
            return d if st == 200 and d else {}
        except Exception:
            return {}

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f_season = pool.submit(_fetch_tmdb_cached, ("season_full", show_tmdb_id, season, sync_lang), season_url, 8)
            f_show = pool.submit(_safe_show)
            season_status, season_data = f_season.result()
            show_data = f_show.result()
        if season_status != 200 or season_data is None:
            return JSONResponse(status_code=season_status, content={"status": "error", "message": "TMDB season error"})
    except Exception as e:
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})

    poster_path = season_data.get("poster_path") or show_data.get("poster_path")
    backdrop_path = show_data.get("backdrop_path")

    overview = season_data.get("overview") or ""
    if not overview:
        try:
            st_en, en_data = _fetch_tmdb_cached(
                ("season_en", show_tmdb_id, season),
                f"https://api.themoviedb.org/3/tv/{show_tmdb_id}/season/{season}?language=en-US",
                timeout=4,
            )
            if st_en == 200 and en_data:
                overview = en_data.get("overview") or ""
        except Exception:
            pass
    if not overview:
        overview = show_data.get("overview") or ""

    episodes_out = [
        {
            "episode_number": ep.get("episode_number"),
            "name": ep.get("name"),
            "overview": ep.get("overview"),
            "air_date": ep.get("air_date"),
            "runtime": ep.get("runtime"),
            "still_path": f"https://image.tmdb.org/t/p/w300{ep['still_path']}" if ep.get("still_path") else None,
            "vote_average": round(ep.get("vote_average", 0), 1),
        }
        for ep in season_data.get("episodes", [])
    ]

    season_vote_avg = round(season_data.get("vote_average", 0), 1)
    season_vote_cnt = season_data.get("vote_count", 0)
    show_vote_avg = round(show_data.get("vote_average", 0), 1)
    show_vote_cnt = show_data.get("vote_count", 0)

    return {
        "show_tmdb_id": show_tmdb_id,
        "show_name": show_data.get("name") or show_data.get("original_name"),
        "show_year": (show_data.get("first_air_date") or "")[:4],
        "season_number": season,
        "season_name": season_data.get("name"),
        "overview": overview,
        "air_date": season_data.get("air_date"),
        "vote_average": season_vote_avg if season_vote_avg > 0 else show_vote_avg,
        "vote_count": season_vote_cnt if season_vote_cnt > 0 else show_vote_cnt,
        "poster_path": f"https://image.tmdb.org/t/p/w500{poster_path}" if poster_path else None,
        "backdrop_path": f"https://image.tmdb.org/t/p/w1280{backdrop_path}" if backdrop_path else None,
        "episodes": episodes_out,
    }


@router.get("/api/media/show_seasons")
def get_show_seasons(show_tmdb_id: int, authorization: str = Depends(auth.verify_api_key)):
    sync_lang = os.getenv("SYNC_LANGUAGE", "es")
    try:
        status_code, show_data = _get_tv_full_cached(show_tmdb_id, sync_lang, timeout=8)
        if status_code != 200 or show_data is None:
            return JSONResponse(status_code=status_code, content={"status": "error", "message": "TMDB show error"})
    except Exception as e:
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})

    backdrop_path = show_data.get("backdrop_path")
    poster_path = show_data.get("poster_path")
    seasons_out = [
        {
            "season_number": s.get("season_number"),
            "name": s.get("name"),
            "overview": s.get("overview"),
            "air_date": s.get("air_date"),
            "episode_count": s.get("episode_count"),
            "poster_path": f"https://image.tmdb.org/t/p/w342{s['poster_path']}" if s.get("poster_path") else None,
            "vote_average": round(s.get("vote_average", 0), 1),
        }
        for s in show_data.get("seasons", [])
    ]

    return {
        "show_tmdb_id": show_tmdb_id,
        "show_name": show_data.get("name") or show_data.get("original_name"),
        "show_year": (show_data.get("first_air_date") or "")[:4],
        "poster_path": f"https://image.tmdb.org/t/p/w500{poster_path}" if poster_path else None,
        "backdrop_path": f"https://image.tmdb.org/t/p/w1280{backdrop_path}" if backdrop_path else None,
        "seasons": seasons_out,
    }


@router.post("/api/manual_add")
def manual_add(req: ManualAddRequest, authorization: str = Depends(auth.verify_api_key)):
    if os.getenv("DEBUG") == "true":
        print(f"[DEBUG] manual_add: Triggered for {req.media_type} '{req.title}', sync_remote={req.sync_remote}")
    try:
        conn_check = get_db_connection()
        conn_check.row_factory = sqlite3.Row
        cur_check = conn_check.cursor()
        if req.media_type == "movie":
            cur_check.execute("SELECT id, watched_at FROM watch_history WHERE media_type='movie' AND tmdb_id=?", (req.tmdb_id,))
        else:
            cur_check.execute(
                "SELECT id, watched_at FROM watch_history WHERE media_type='episode' AND show_tmdb_id=? AND season=? AND episode=?",
                (req.tmdb_id, req.season, req.episode),
            )
        existing = cur_check.fetchone()
        conn_check.close()

        if existing and not req.force_rewatch:
            print(f"[manual_add] Duplicate detected for '{req.title}' - asking for re-watch confirmation.")
            return {"status": "confirm_rewatch", "last_watched": existing["watched_at"]}

        plex_guid = None
        target_rating_key = None
        target_year = None
        target_imdb_id = None
        target_tvdb_id = None
        found_duration = 0
        found_show_guid = None
        cloud_headers = {
            "Accept": "application/json",
            "x-plex-token": config.PLEX_TOKEN,
            "x-plex-client-identifier": config.PLEX_CLIENT_ID,
        }

        def _norm_title(val: str) -> str:
            return "".join(ch for ch in (val or "").lower().strip() if ch.isalnum())

        try:
            search_type = "movies" if req.media_type == "movie" else "tv"
            search_lang = os.getenv("SYNC_LANGUAGE", "es")
            if search_lang:
                cloud_headers["x-plex-language"] = search_lang

            search_titles = [req.title]

            if req.tmdb_id and config.TMDB_API_KEY:
                tmdb_type = "movie" if req.media_type == "movie" else "tv"
                tmdb_url = f"https://api.themoviedb.org/3/{tmdb_type}/{req.tmdb_id}?append_to_response=external_ids"
                try:
                    tmdb_res = metadata.tmdb_get(tmdb_url, timeout=5)
                    if tmdb_res.status_code == 200:
                        data = tmdb_res.json()
                        tmdb_title = data.get("title" if req.media_type == "movie" else "name")
                        if tmdb_title and tmdb_title.lower() not in [t.lower() for t in search_titles]:
                            search_titles.append(tmdb_title)
                        orig_title = data.get("original_title" if req.media_type == "movie" else "original_name")
                        if orig_title and orig_title.lower() not in [t.lower() for t in search_titles]:
                            search_titles.append(orig_title)

                        date_str = data.get("release_date" if req.media_type == "movie" else "first_air_date", "")
                        if date_str and len(date_str) >= 4:
                            target_year = int(date_str[:4])

                        ext_ids = data.get("external_ids") or {}
                        target_imdb_id = ext_ids.get("imdb_id") or data.get("imdb_id")
                        if ext_ids.get("tvdb_id"):
                            target_tvdb_id = str(ext_ids["tvdb_id"])

                        if req.media_type == "movie":
                            found_duration = data.get("runtime") or 0
                        else:
                            ep_runs = data.get("episode_run_time", [])
                            if ep_runs:
                                found_duration = ep_runs[0]
                except Exception as e:
                    print(f"[manual_add] Failed getting extra data from TMDB: {config.sanitize_log(str(e))}")

            # 1. Search local Plex library FIRST by TMDB/IMDb/TVDB ID (instant and unambiguous)
            if config.PLEX_URL and config.PLEX_TOKEN:
                try:
                    plex_movies, plex_shows = plex.get_plex_items_map()
                    if req.media_type == "movie":
                        matched = plex.match_movie(
                            {"movie": {"title": req.title}},
                            plex_movies,
                            tmdb_id=req.tmdb_id,
                            year=target_year,
                            imdb_id=target_imdb_id,
                            tvdb_id=target_tvdb_id,
                        )
                        if matched and matched.get("guid"):
                            plex_guid = matched.get("guid")
                            if plex_guid.startswith("plex://"):
                                target_rating_key = plex_guid.split("/")[-1]
                            if matched.get("duration"):
                                found_duration = int(matched.get("duration")) // 60000
                            print(f"[manual_add] Matched movie in local Plex by ID: {matched.get('title')} (guid={plex_guid})")
                    else:
                        s_key = plex.match_show(
                            {"show": {"title": req.title}},
                            plex_shows,
                            show_tmdb_id=req.tmdb_id,
                            year=target_year,
                            show_imdb_id=target_imdb_id,
                            show_tvdb_id=target_tvdb_id,
                        )
                        if s_key:
                            for ps in plex_shows:
                                if str(ps.get("ratingKey")) == str(s_key):
                                    found_show_guid = ps.get("guid")
                                    break
                            r_eps = requests.get(
                                f"{config.PLEX_URL}/library/metadata/{s_key}/allLeaves",
                                headers=config.plex_headers,
                                timeout=10,
                            )
                            if r_eps.status_code == 200:
                                for pep in r_eps.json().get("MediaContainer", {}).get("Metadata", []):
                                    if pep.get("parentIndex") == req.season and pep.get("index") == req.episode:
                                        plex_guid = pep.get("guid")
                                        if plex_guid and plex_guid.startswith("plex://"):
                                            target_rating_key = plex_guid.split("/")[-1]
                                        if pep.get("duration"):
                                            found_duration = int(pep.get("duration")) // 60000
                                        print(f"[manual_add] Matched episode in local Plex by ID: {req.title} S{req.season}E{req.episode} (guid={plex_guid})")
                                        break
                            if not target_rating_key and found_show_guid:
                                eps = plex.get_cloud_episodes_for_scope(found_show_guid, req.season, req.episode, "exact_episode")
                                if eps:
                                    target_ep = eps[0]
                                    target_rating_key = target_ep.get("ratingKey")
                                    plex_guid = target_ep.get("guid")
                                    if target_ep.get("duration"):
                                        found_duration = int(target_ep.get("duration")) // 60000
                except Exception as e:
                    print(f"[manual_add] Local Plex lookup failed (will try Cloud): {e}")

            # 2. Fallback to Plex Cloud (Discover) ONLY if not found locally, verifying tmdb:// / imdb:// IDs
            if not target_rating_key and config.PLEX_TOKEN:
                norm_targets = {_norm_title(t) for t in search_titles if t}
                checked_keys = set()

                for title_to_search in search_titles:
                    print(f"[manual_add] Searching '{title_to_search}' in Plex Cloud (Discover)...")
                    cloud_search_url = (
                        f"https://discover.provider.plex.tv/library/search"
                        f"?query={urllib.parse.quote(title_to_search)}&limit=15"
                        f"&searchTypes={search_type}&includeMetadata=1&searchProviders=discover"
                    )
                    c_res = requests.get(cloud_search_url, headers=cloud_headers, timeout=15)
                    if c_res.status_code != 200:
                        continue

                    cloud_meta = []
                    for sr in c_res.json().get("MediaContainer", {}).get("SearchResults", []):
                        for item in sr.get("SearchResult", []):
                            if "Metadata" in item:
                                cloud_meta.append(item["Metadata"])

                    candidates = []
                    for item in cloud_meta:
                        item_year = item.get("year")
                        if target_year and item_year and abs(int(item_year) - target_year) > 1:
                            continue
                        candidates.append(item)

                    # Prioritize exact title matches first, then closest year
                    candidates.sort(
                        key=lambda it: (
                            0
                            if (
                                _norm_title(it.get("title")) in norm_targets
                                or _norm_title(it.get("originalTitle")) in norm_targets
                            )
                            else 1,
                            abs(int(it.get("year")) - target_year) if (target_year and it.get("year")) else 99,
                        )
                    )

                    for item in candidates[:5]:
                        cand_key = item.get("ratingKey")
                        if not cand_key or cand_key in checked_keys:
                            continue
                        checked_keys.add(cand_key)

                        title_matches = (
                            _norm_title(item.get("title")) in norm_targets
                            or _norm_title(item.get("originalTitle")) in norm_targets
                        )
                        verified = False

                        # Check external IDs on metadata.provider.plex.tv so we never pick a wrong title from the same year
                        try:
                            meta_url = f"https://metadata.provider.plex.tv/library/metadata/{cand_key}"
                            m_res = requests.get(meta_url, headers=cloud_headers, timeout=10)
                            if m_res.status_code == 200:
                                m_list = m_res.json().get("MediaContainer", {}).get("Metadata", [])
                                guids = m_list[0].get("Guid", []) if m_list else []
                                c_imdb, c_tmdb, _ = plex.extract_ids(guids)
                                if req.tmdb_id and c_tmdb and str(c_tmdb) == str(req.tmdb_id):
                                    verified = True
                                elif target_imdb_id and c_imdb and c_imdb == target_imdb_id:
                                    verified = True
                                elif c_tmdb or c_imdb:
                                    # Candidate explicitly has different IDs -> reject!
                                    continue
                                elif title_matches:
                                    verified = True
                            elif title_matches:
                                verified = True
                        except Exception:
                            if title_matches:
                                verified = True

                        if not verified:
                            continue

                        item_year = item.get("year")
                        if req.media_type == "movie":
                            target_rating_key = cand_key
                            plex_guid = item.get("guid")
                            if item.get("duration"):
                                found_duration = int(item.get("duration")) // 60000
                            print(f"[manual_add] Verified match in Plex Cloud: {item.get('title')} ({item_year}) (key={target_rating_key})")
                            break
                        else:
                            show_guid = item.get("guid")
                            found_show_guid = show_guid
                            print(f"[manual_add] Verified show in Plex Cloud: {item.get('title')} ({item_year}) (key={cand_key})")
                            eps = plex.get_cloud_episodes_for_scope(show_guid, req.season, req.episode, "exact_episode")
                            if eps:
                                target_ep = eps[0]
                                target_rating_key = target_ep.get("ratingKey")
                                plex_guid = target_ep.get("guid")
                                if target_ep.get("duration"):
                                    found_duration = int(target_ep.get("duration")) // 60000
                                break
                    if target_rating_key:
                        break
        except Exception as e:
            print(f"[manual_add] Error in Plex lookup for '{req.title}': {e}")

        if req.sync_remote and target_rating_key and plex_guid:
            try:
                activity_id = None
                ep_meta_id = plex_guid.split("/")[-1]
                existing_nodes = None
                if not req.force_rewatch:
                    existing_nodes = plex.get_plex_activity_nodes(ep_meta_id)

                if existing_nodes:
                    activity_id = existing_nodes[0].get("id")
                    print(f"[manual_add] Found existing activity for '{req.title}', skipping scrobble.")
                else:
                    scrobble_url = f"https://metadata.provider.plex.tv/actions/scrobble?key={target_rating_key}&identifier=tv.plex.provider.metadata"
                    s_res = requests.get(scrobble_url, headers=cloud_headers, timeout=10)
                    print(f"[manual_add] Cloud Scrobble executed for '{req.title}': HTTP {s_res.status_code}")
                    time.sleep(3)

                    start_time = time.time()
                    while (time.time() - start_time) < 600:
                        nodes = plex.get_plex_activity_nodes(ep_meta_id)
                        if nodes:
                            activity_id = nodes[0].get("id")
                            break
                        time.sleep(5)

                if activity_id:
                    d_obj = datetime.datetime.fromisoformat(req.watched_at.replace("Z", "+00:00"))
                    watched_at_graphql = d_obj.strftime("%Y-%m-%dT%H:%M:%S.000Z")
                    plex.mutate_plex_activity(activity_id, "update_date", watched_at_graphql=watched_at_graphql, title=req.title)
                else:
                    print(f"[manual_add] Activity ID not found for surgery in '{req.title}' after waiting")
            except Exception as e:
                print(f"[manual_add] Error in Plex scrobble/surgery for '{req.title}': {e}")

            try:
                ep_title = f"Episode {req.episode}" if req.media_type == "episode" else req.title
                s_season = int(req.season) if req.season is not None else None
                s_episode = int(req.episode) if req.episode is not None else None
                movie_tmdb = req.tmdb_id if req.media_type == "movie" else None
                show_tmdb = req.tmdb_id if req.media_type == "episode" else None

                plex_movies, plex_shows = plex.get_plex_items_map()
                if req.media_type == "movie":
                    matched = plex.match_movie({"movie": {"title": ep_title}}, plex_movies, movie_tmdb, year=target_year)
                    if matched:
                        r_key = matched.get("ratingKey")
                        requests.get(
                            f"{config.PLEX_URL}/:/scrobble?identifier=com.plexapp.plugins.library&key={r_key}",
                            headers=config.plex_headers,
                            timeout=10,
                        )
                        print(f"✅ [Local Scrobble] Marked movie in Plex: {ep_title}")
                elif req.media_type == "episode":
                    s_key = plex.match_show({"show": {"title": req.title}}, plex_shows, show_tmdb, year=target_year)
                    if s_key:
                        r_eps = requests.get(
                            f"{config.PLEX_URL}/library/metadata/{s_key}/allLeaves", headers=config.plex_headers, timeout=10
                        )
                        if r_eps.status_code == 200:
                            for pep in r_eps.json().get("MediaContainer", {}).get("Metadata", []):
                                if pep.get("parentIndex") == s_season and pep.get("index") == s_episode:
                                    requests.get(
                                        f"{config.PLEX_URL}/:/scrobble?identifier=com.plexapp.plugins.library&key={pep['ratingKey']}",
                                        headers=config.plex_headers,
                                        timeout=10,
                                    )
                                    print(f"✅ [Local Scrobble] Marked episode in Plex: {req.title} T{s_season}E{s_episode}")
                                    break
            except Exception as e:
                print(f"[manual_add] Error triggering local scrobble: {e}")

        poster_path = None
        fanart_path = None
        updated_info = None
        now_created = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        try:
            target_tmdb = None if req.media_type == "episode" else req.tmdb_id
            show_tmdb = req.tmdb_id if req.media_type == "episode" else None
            updated_info = metadata.download_artwork_sync(
                req.media_type, target_tmdb, show_tmdb, req.season, req.episode, req.title, req.title
            )
            poster_path = updated_info.get("poster_path")
            fanart_path = updated_info.get("fanart_path")
        except Exception as e:
            print(f"[manual_add] Error downloading images for '{req.title}': {e}")

        conn = get_db_connection()
        cursor = conn.cursor()
        d_obj = datetime.datetime.fromisoformat(req.watched_at.replace("Z", "+00:00"))
        final_watched_at = d_obj.strftime("%Y-%m-%dT%H:%M:%SZ")
        final_origin = "manual" if req.sync_remote else "kodi"

        if req.media_type == "movie":
            m_title = (updated_info.get("title") if updated_info else None) or req.title
            cursor.execute(
                """
                INSERT INTO watch_history (origin, title, media_type, tmdb_id, imdb_id, tvdb_id, watched_at, created_at, poster_path, fanart_path, plex_guid, duration, year)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (final_origin, m_title, req.media_type, req.tmdb_id, target_imdb_id, target_tvdb_id, final_watched_at, now_created, poster_path, fanart_path, plex_guid, found_duration, target_year),
            )
        else:
            ep_title = (updated_info.get("title") if updated_info else None) or f"Episode {req.episode}"
            s_title = (updated_info.get("show_title") if updated_info else None) or req.title
            cursor.execute(
                """
                INSERT INTO watch_history (origin, title, show_title, media_type, show_tmdb_id, show_imdb_id, show_tvdb_id, season, episode, watched_at, created_at, poster_path, fanart_path, plex_guid, plex_show_guid, duration, show_year)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (final_origin, ep_title, s_title, req.media_type, req.tmdb_id, target_imdb_id, target_tvdb_id, req.season, req.episode, final_watched_at, now_created, poster_path, fanart_path, plex_guid, found_show_guid, found_duration, target_year),
            )

        conn.commit()
        conn.close()
        print(f"[manual_add] '{req.title}' saved to local DB successfully.")
        return {"status": "success"}
    except Exception as e:
        print(f"[manual_add] Unexpected error: {e}")
        return {"status": "error", "message": str(e)}

