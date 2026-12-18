import asyncio
import concurrent.futures
import json
import os
import re
import socket
import threading
import time
import traceback
from collections import OrderedDict
from typing import Any, Optional

import httpx
import requests

import config
from db import get_db_connection

# --- LIGHTWEIGHT IN-MEMORY TTL CACHE (NO DB, NO DISK) ---


class _TTLCache:
    def __init__(self, maxsize: int = 256, default_ttl: int = 900):
        self._maxsize = maxsize
        self._default_ttl = default_ttl
        self._data: OrderedDict = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key):
        now = time.monotonic()
        with self._lock:
            entry = self._data.get(key)
            if entry is None:
                return None
            expires_at, value = entry
            if now >= expires_at:
                del self._data[key]
                return None
            self._data.move_to_end(key)
            return value

    def set(self, key, value, ttl: Optional[int] = None):
        expires_at = time.monotonic() + (ttl if ttl is not None else self._default_ttl)
        with self._lock:
            self._data[key] = (expires_at, value)
            self._data.move_to_end(key)
            while len(self._data) > self._maxsize:
                self._data.popitem(last=False)

    def clear(self):
        with self._lock:
            self._data.clear()


tmdb_detail_cache = _TTLCache(maxsize=256, default_ttl=900)  # 15 min
ratings_cache = _TTLCache(maxsize=256, default_ttl=1800)  # 30 min


def clear_detail_caches():
    tmdb_detail_cache.clear()
    ratings_cache.clear()


# --- UNIFIED ARTWORK & TMDB LOGIC ---


def tmdb_get(url, **kwargs):
    headers = kwargs.get("headers", {})
    if len(config.TMDB_API_KEY) > 40:
        headers["Authorization"] = f"Bearer {config.TMDB_API_KEY}"
        if "?" in url:
            url = re.sub(r"&?api_key=[^&]+", "", url)
            url = url.replace("?&", "?").rstrip("?")
    else:
        if "?" not in url:
            url += f"?api_key={config.TMDB_API_KEY}"
        elif "api_key=" not in url:
            url += f"&api_key={config.TMDB_API_KEY}"
    kwargs["headers"] = headers
    kwargs.setdefault("timeout", 15)
    return requests.get(url, **kwargs)


def _get_tmdb_size(desired_px, valid_sizes):
    for size in valid_sizes:
        if size == "original":
            return size
        try:
            px = int(size[1:])
            if px >= desired_px:
                return size
        except Exception:
            pass
    return "original"


def _get_artwork_sizes(poster_pref, fanart_pref, is_episode):
    poster_q = os.getenv("POSTER_QUALITY", "w185")
    fanart_q = os.getenv("FANART_QUALITY", "w300")
    ui_poster_w = int(os.getenv("UI_POSTER_W", "108"))
    ui_fanart_w = int(os.getenv("UI_FANART_W", "288"))

    p_size = poster_q
    if poster_q == "dynamic":
        p_size = _get_tmdb_size(ui_poster_w, ["w92", "w154", "w185", "w342", "w500", "w780", "original"])

    f_size = fanart_q
    if fanart_q == "dynamic":
        if is_episode:
            f_size = _get_tmdb_size(ui_fanart_w, ["w92", "w185", "w300", "original"])
        else:
            f_size = _get_tmdb_size(ui_fanart_w, ["w300", "w780", "w1280", "original"])

    return p_size, f_size


def _extract_filename(tmdb_id, is_poster, media_type, show_tmdb_id, season, episode, p_size, f_size):
    sync_lang = os.getenv("SYNC_LANGUAGE", "en")
    poster_pref = os.getenv("POSTER_PREF", "show")
    fanart_pref = os.getenv("FANART_PREF", "episode")
    pref_tag = poster_pref if is_poster else fanart_pref

    if media_type == "movie":
        size_str = p_size if is_poster else f_size
        return f"movie_{tmdb_id}_{sync_lang}_{size_str}.jpg"

    if is_poster:
        return (
            f"show_{show_tmdb_id}_s{season}_poster_{pref_tag}_{sync_lang}_{p_size}.jpg"
            if pref_tag == "season"
            else f"show_{show_tmdb_id}_poster_{pref_tag}_{sync_lang}_{p_size}.jpg"
        )

    if fanart_pref == "episode":
        return f"show_{show_tmdb_id}_s{season}e{episode}_fanart_{pref_tag}_{sync_lang}_{f_size}.jpg"

    return f"show_{show_tmdb_id}_fanart_{pref_tag}_{sync_lang}_{f_size}.jpg"


# Loop-safe asyncio semaphore for downloads
_artwork_semaphores = {}


def get_artwork_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    dead = [l for l in list(_artwork_semaphores.keys()) if l.is_closed()]
    for d in dead:
        _artwork_semaphores.pop(d, None)
    sem = _artwork_semaphores.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(15)
        _artwork_semaphores[loop] = sem
    return sem


async def _download_single_image(client, url_suffix, local_filename, folder, target_size):
    if not url_suffix:
        return False
    local_path = os.path.join(config.CACHE_PATH, folder, local_filename)
    if os.path.exists(local_path) and os.path.getsize(local_path) > 0:
        return True

    img_url = f"https://image.tmdb.org/t/p/{target_size}{url_suffix}"
    max_attempts = 15
    for attempt in range(max_attempts):
        try:
            async with get_artwork_semaphore():
                resp = await client.get(img_url, timeout=20)

            if resp.status_code == 200:
                os.makedirs(os.path.join(config.CACHE_PATH, folder), exist_ok=True)
                tmp_path = local_path + ".tmp"
                with open(tmp_path, "wb") as f:
                    f.write(resp.content)
                os.replace(tmp_path, local_path)
                return True

            if resp.status_code == 404:
                print(f"[TMDB Image] Image not found on CDN (HTTP 404): {img_url}", flush=True)
                return False

            if resp.status_code == 429:
                retry_after_str = resp.headers.get("Retry-After")
                try:
                    wait_time = int(retry_after_str) if retry_after_str else min(60, 2 ** attempt)
                except ValueError:
                    wait_time = min(60, 2 ** attempt)
                wait_time = max(5, wait_time)
                print(
                    f"⚠️ [TMDB Image] Rate limit (HTTP 429) on {img_url}. "
                    f"Waiting {wait_time}s before retrying (attempt {attempt + 1}/{max_attempts})...",
                    flush=True,
                )
                await asyncio.sleep(wait_time)
                continue

            wait_time = min(60, 2 ** attempt + 3)
            print(
                f"⚠️ [TMDB Image] Unexpected HTTP {resp.status_code} for {img_url}. "
                f"Waiting {wait_time}s before retrying (attempt {attempt + 1}/{max_attempts})...",
                flush=True,
            )
            await asyncio.sleep(wait_time)

        except Exception as e:
            wait_time = min(60, 2 ** attempt + 3)
            print(
                f"⚠️ [TMDB Image] Download error ({type(e).__name__}: {e}) for {local_filename}. "
                f"Waiting {wait_time}s before retrying (attempt {attempt + 1}/{max_attempts})...",
                flush=True,
            )
            await asyncio.sleep(wait_time)

    print(f"❌ [TMDB Image] FAILED to download {local_filename} from {img_url} after {max_attempts} attempts.", flush=True)
    return False


async def fetch_json(client, url, headers=None):
    max_attempts = 15
    for attempt in range(max_attempts):
        try:
            async with get_artwork_semaphore():
                resp = await client.get(url, headers=headers, timeout=20)

            if resp.status_code == 200:
                return resp.json()

            if resp.status_code in (401, 403):
                print(f"❌ [TMDB] Authentication error (HTTP {resp.status_code}) for {url}. Aborting request.", flush=True)
                return None

            if resp.status_code == 404:
                print(f"[TMDB] Resource not found (HTTP 404): {url}", flush=True)
                return None

            if resp.status_code == 429:
                retry_after_str = resp.headers.get("Retry-After")
                try:
                    wait_time = int(retry_after_str) if retry_after_str else min(60, 2 ** attempt)
                except ValueError:
                    wait_time = min(60, 2 ** attempt)
                wait_time = max(5, wait_time)
                print(
                    f"⚠️ [TMDB] Rate limit (HTTP 429) for {url}. "
                    f"Waiting {wait_time}s before retrying (attempt {attempt + 1}/{max_attempts})...",
                    flush=True,
                )
                await asyncio.sleep(wait_time)
                continue

            wait_time = min(60, 2 ** attempt + 3)
            print(
                f"⚠️ [TMDB] Unexpected HTTP {resp.status_code} for {url}. "
                f"Waiting {wait_time}s before retrying (attempt {attempt + 1}/{max_attempts})...",
                flush=True,
            )
            await asyncio.sleep(wait_time)

        except Exception as e:
            wait_time = min(60, 2 ** attempt + 3)
            print(
                f"⚠️ [TMDB] Connection error ({type(e).__name__}: {e}) for {url}. "
                f"Waiting {wait_time}s before retrying (attempt {attempt + 1}/{max_attempts})...",
                flush=True,
            )
            await asyncio.sleep(wait_time)

    print(f"❌ [TMDB] FAILED to fetch {url} after {max_attempts} attempts.", flush=True)
    return None


async def download_artwork_async(client, media_type, tmdb_id, show_tmdb_id, season, episode, title, show_title):
    sync_lang = os.getenv("SYNC_LANGUAGE", "en")
    poster_pref = os.getenv("POSTER_PREF", "show")
    fanart_pref = os.getenv("FANART_PREF", "episode")

    is_episode = media_type == "episode" and fanart_pref == "episode"
    p_size, f_size = _get_artwork_sizes(poster_pref, fanart_pref, is_episode)

    p_filename = _extract_filename(tmdb_id, True, media_type, show_tmdb_id, season, episode, p_size, f_size)
    f_filename = _extract_filename(tmdb_id, False, media_type, show_tmdb_id, season, episode, p_size, f_size)

    p_path = os.path.join(config.CACHE_PATH, "posters", p_filename)
    f_path = os.path.join(config.CACHE_PATH, "fanarts", f_filename)

    has_poster = os.path.exists(p_path) and os.path.getsize(p_path) > 0
    has_fanart = os.path.exists(f_path) and os.path.getsize(f_path) > 0

    current_title = title
    current_show_title = show_title
    poster_ok = has_poster
    fanart_ok = has_fanart

    if not config.TMDB_API_KEY:
        print("[TMDB] TMDB_API_KEY is not configured. Skipping artwork download.", flush=True)
        return {
            "title": title,
            "show_title": show_title,
            "poster_path": p_filename if has_poster else None,
            "fanart_path": f_filename if has_fanart else None,
        }

    tmdb_headers = {}
    if len(config.TMDB_API_KEY) > 40:
        tmdb_headers["Authorization"] = f"Bearer {config.TMDB_API_KEY}"
        auth_param = ""
    else:
        auth_param = f"api_key={config.TMDB_API_KEY}&"

    if media_type == "movie" and tmdb_id:
        data = await fetch_json(
            client, f"https://api.themoviedb.org/3/movie/{tmdb_id}?{auth_param}language={sync_lang}", headers=tmdb_headers
        )
        if data:
            current_title = data.get("title") or title
            if not has_poster:
                poster_ok = await _download_single_image(client, data.get("poster_path"), p_filename, "posters", p_size)
            if not has_fanart:
                fanart_ok = await _download_single_image(client, data.get("backdrop_path"), f_filename, "fanarts", f_size)

    elif media_type == "episode" and show_tmdb_id:
        ep_data, show_data, season_data = await asyncio.gather(
            fetch_json(
                client,
                f"https://api.themoviedb.org/3/tv/{show_tmdb_id}/season/{season}/episode/{episode}?{auth_param}language={sync_lang}",
                headers=tmdb_headers,
            ),
            fetch_json(
                client,
                f"https://api.themoviedb.org/3/tv/{show_tmdb_id}?{auth_param}language={sync_lang}",
                headers=tmdb_headers,
            ),
            fetch_json(
                client,
                f"https://api.themoviedb.org/3/tv/{show_tmdb_id}/season/{season}?{auth_param}language={sync_lang}",
                headers=tmdb_headers,
            )
            if (poster_pref == "season" and not has_poster)
            else asyncio.sleep(0),
        )

        if show_data:
            current_show_title = show_data.get("name") or show_title

        if ep_data:
            current_title = ep_data.get("name") or title

        if not has_fanart:
            f_url = None
            if fanart_pref == "show" and show_data:
                f_url = show_data.get("backdrop_path")
            elif ep_data:
                f_url = ep_data.get("still_path")
            if not f_url and show_data:
                f_url = show_data.get("backdrop_path")
            if f_url:
                fanart_ok = await _download_single_image(client, f_url, f_filename, "fanarts", f_size)

        if not has_poster:
            p_url = None
            if poster_pref == "season":
                if season_data:
                    p_url = season_data.get("poster_path")
                if not p_url and show_data:
                    p_url = show_data.get("poster_path")
            elif poster_pref == "show" and show_data:
                p_url = show_data.get("poster_path")
            if p_url:
                poster_ok = await _download_single_image(client, p_url, p_filename, "posters", p_size)

    return {
        "title": current_title,
        "show_title": current_show_title,
        "poster_path": p_filename if poster_ok else None,
        "fanart_path": f_filename if fanart_ok else None,
    }


def download_artwork_sync(media_type, tmdb_id, show_tmdb_id, season, episode, title, show_title):
    async def wrapper():
        async with httpx.AsyncClient() as client:
            return await download_artwork_async(
                client, media_type, tmdb_id, show_tmdb_id, season, episode, title, show_title
            )

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    if loop and loop.is_running():
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(lambda: asyncio.run(wrapper())).result()
    return asyncio.run(wrapper())


async def execute_full_rescan(sync_lang, tmdb_key, poster_pref, fanart_pref, is_debug=False, main_loop=None):
    print(f"[rescan] Starting full library rescan for language: {sync_lang}")
    total = 0
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT id, tmdb_id, show_tmdb_id, media_type, season, episode, title, show_title, poster_path, fanart_path "
            "FROM watch_history"
        )
        rows = cursor.fetchall()
        total = len(rows)
        print(f"[rescan] {total} items to process.")

        await config.manager.broadcast(json.dumps({"type": "step3_init", "total": total}))

        for tmdb_host in ("api.themoviedb.org", "image.tmdb.org"):
            try:
                socket.getaddrinfo(tmdb_host, 443)
            except Exception:
                pass

        async def process_item(client, idx, row):
            h_id, m_tmdb_id, s_tmdb_id, m_type, s_season, s_ep, db_title, db_show_title, db_poster, db_fanart = row
            target_tmdb = m_tmdb_id if m_type == "movie" else s_tmdb_id
            updated_info = await download_artwork_async(
                client, m_type, target_tmdb, s_tmdb_id, s_season, s_ep, db_title, db_show_title
            )
            updated_info["id"] = h_id
            updated_info["m_type"] = m_type
            return updated_info

        async def _notify_frontend(batch_data):
            if not batch_data:
                return
            try:
                msg = json.dumps({"type": "batch_update", "items": batch_data, "total": total})
                await config.manager.broadcast(msg)
            except Exception:
                pass

        async with httpx.AsyncClient() as client:
            chunk_size = 50
            for i in range(0, len(rows), chunk_size):
                chunk_rows = rows[i : i + chunk_size]
                tasks = [process_item(client, i + idx, row) for idx, row in enumerate(chunk_rows, 1)]
                results = await asyncio.gather(*tasks)

                batch_updates = []
                for res in results:
                    if res["m_type"] == "movie":
                        cursor.execute(
                            """
                            UPDATE watch_history
                            SET title=?,
                                poster_path=COALESCE(?, poster_path),
                                fanart_path=COALESCE(?, fanart_path)
                            WHERE id=?
                            """,
                            (res["title"], res["poster_path"], res["fanart_path"], res["id"]),
                        )
                    else:
                        cursor.execute(
                            """
                            UPDATE watch_history
                            SET title=?,
                                show_title=?,
                                poster_path=COALESCE(?, poster_path),
                                fanart_path=COALESCE(?, fanart_path)
                            WHERE id=?
                            """,
                            (res["title"], res["show_title"], res["poster_path"], res["fanart_path"], res["id"]),
                        )

                    res.pop("m_type", None)
                    batch_updates.append(res)

                conn.commit()
                await _notify_frontend(batch_updates)
                print(
                    f"[Import TMDB] Processed chunk {i // chunk_size + 1}, "
                    f"items {i + 1} to {min(i + chunk_size, len(rows))}/{len(rows)}"
                )
                await asyncio.sleep(0.5)

        conn.close()
        done_msg = json.dumps({"type": "import_done", "total": total})
        await config.manager.broadcast(done_msg)
        print("[rescan] Full library rescan completed successfully.")
    except Exception as e:
        print(f"[rescan] Error during rescan: {e}")
        traceback.print_exc()
        try:
            err_msg = json.dumps({"type": "import_done", "total": total, "error": True})
            await config.manager.broadcast(err_msg)
        except Exception:
            pass


async def bulk_download_tmdb_images():
    print("Starting bulk TMDB image download (full rescan logic)...")
    lang = os.getenv("SYNC_LANGUAGE", "en")
    tmdb_key = os.getenv("TMDB_API_KEY", "")
    p_pref = os.getenv("POSTER_PREF", "show")
    f_pref = os.getenv("FANART_PREF", "episode")
    is_debug = os.getenv("DEBUG", "false") == "true"

    loop = asyncio.get_running_loop()
    await execute_full_rescan(lang, tmdb_key, p_pref, f_pref, is_debug, loop)

    settings = config.load_settings()
    if settings.get("sync_state") in [1, 3]:
        settings["sync_state"] = 2
        config.save_settings(settings)
    print("Bulk TMDB image download completed!")


_missing_artwork_running = False
_missing_artwork_rerun = False


async def download_missing_artwork_async():
    """Downloads missing posters/fanarts for rows inserted without artwork (e.g. Kodi bulk sync).
    Coalesces overlapping chunk triggers cleanly via _missing_artwork_running/_missing_artwork_rerun."""
    global _missing_artwork_running, _missing_artwork_rerun
    if _missing_artwork_running:
        _missing_artwork_rerun = True
        return

    _missing_artwork_running = True
    attempted_ids = set()
    try:
        while True:
            _missing_artwork_rerun = False
            conn = get_db_connection()
            try:
                cursor = conn.cursor()
                cursor.execute(
                    "SELECT id, tmdb_id, show_tmdb_id, media_type, season, episode, title, show_title, poster_path, fanart_path "
                    "FROM watch_history WHERE poster_path IS NULL OR fanart_path IS NULL"
                )
                rows = [r for r in cursor.fetchall() if r[0] not in attempted_ids]
            finally:
                conn.close()

            if not rows:
                if not _missing_artwork_rerun:
                    break
                continue

            print(f"[Artwork] Downloading missing artwork for {len(rows)} items...")
            for tmdb_host in ("api.themoviedb.org", "image.tmdb.org"):
                try:
                    socket.getaddrinfo(tmdb_host, 443)
                except Exception:
                    pass

            async with httpx.AsyncClient() as client:
                chunk_size = 50
                for i in range(0, len(rows), chunk_size):
                    chunk_rows = rows[i : i + chunk_size]
                    for r in chunk_rows:
                        attempted_ids.add(r[0])

                    async def _fetch_one(row):
                        h_id, m_tmdb_id, s_tmdb_id, m_type, s_season, s_ep, db_title, db_show_title, _, _ = row
                        target_tmdb = m_tmdb_id if m_type == "movie" else s_tmdb_id
                        updated_info = await download_artwork_async(
                            client, m_type, target_tmdb, s_tmdb_id, s_season, s_ep, db_title, db_show_title
                        )
                        updated_info["id"] = h_id
                        updated_info["m_type"] = m_type
                        return updated_info

                    results = await asyncio.gather(*[_fetch_one(row) for row in chunk_rows])

                    batch_updates = []
                    conn_upd = get_db_connection()
                    try:
                        c_upd = conn_upd.cursor()
                        for res in results:
                            if res["m_type"] == "movie":
                                c_upd.execute(
                                    """
                                    UPDATE watch_history
                                    SET title=COALESCE(?, title),
                                        poster_path=COALESCE(?, poster_path),
                                        fanart_path=COALESCE(?, fanart_path)
                                    WHERE id=?
                                    """,
                                    (res["title"], res["poster_path"], res["fanart_path"], res["id"]),
                                )
                            else:
                                c_upd.execute(
                                    """
                                    UPDATE watch_history
                                    SET title=COALESCE(?, title),
                                        show_title=COALESCE(?, show_title),
                                        poster_path=COALESCE(?, poster_path),
                                        fanart_path=COALESCE(?, fanart_path)
                                    WHERE id=?
                                    """,
                                    (
                                        res["title"],
                                        res["show_title"],
                                        res["poster_path"],
                                        res["fanart_path"],
                                        res["id"],
                                    ),
                                )
                            res.pop("m_type", None)
                            batch_updates.append(res)
                        conn_upd.commit()
                    finally:
                        conn_upd.close()

                    if batch_updates:
                        try:
                            await config.manager.broadcast(
                                json.dumps({"type": "batch_update", "items": batch_updates})
                            )
                        except Exception:
                            pass

            if not _missing_artwork_rerun:
                break
        if attempted_ids:
            print(f"[Artwork] Missing artwork download finished ({len(attempted_ids)} items checked).")
    except Exception as e:
        print(f"[Artwork] Error downloading missing artwork: {e}")
        traceback.print_exc()
    finally:
        _missing_artwork_running = False
        _missing_artwork_rerun = False


# --- EXTERNAL RATINGS (OMDb + MDBList) ---


def _parse_omdb_ratings(omdb_data: dict) -> dict:
    parsed = {}
    if not isinstance(omdb_data, dict) or omdb_data.get("Response") != "True":
        return parsed
    if omdb_data.get("imdbRating") and omdb_data["imdbRating"] != "N/A":
        parsed["imdb"] = {
            "score": omdb_data["imdbRating"],
            "votes": omdb_data.get("imdbVotes") if omdb_data.get("imdbVotes") != "N/A" else None,
        }
    for r in omdb_data.get("Ratings", []):
        src = r.get("Source", "").lower()
        val = r.get("Value", "")
        if "rotten tomatoes" in src and val:
            parsed["rotten_tomatoes"] = val if "%" in val else f"{val}%"
        elif "metacritic" in src and val:
            score_meta = val.replace("/100", "").strip()
            parsed["metacritic"] = f"{score_meta}%" if not score_meta.endswith("%") else score_meta
    if "metacritic" not in parsed and omdb_data.get("Metascore") and omdb_data["Metascore"] != "N/A":
        parsed["metacritic"] = f"{omdb_data['Metascore']}%"
    return parsed


def _parse_mdblist_ratings(m_data: dict) -> dict:
    parsed = {}
    if not isinstance(m_data, dict) or str(m_data.get("response", "")).lower() == "false":
        return parsed
    for item in m_data.get("ratings", []):
        src = str(item.get("source", "")).lower()
        if src == "imdb":
            val = item.get("value")
            if val:
                votes = item.get("votes")
                votes_str = f"{votes:,}" if isinstance(votes, int) else (str(votes) if votes else None)
                parsed["imdb"] = {"score": str(val), "votes": votes_str}
        elif src in ("tomatoes", "rotten_tomatoes"):
            val = item.get("value") or item.get("score")
            if val:
                parsed["rotten_tomatoes"] = f"{val}%"
        elif src == "metacritic":
            val = item.get("value") or item.get("score")
            if val:
                parsed["metacritic"] = f"{val}%"
    return parsed


def _merge_ratings(primary: dict, fallback: dict) -> dict:
    merged = dict(primary)
    for k in ("imdb", "rotten_tomatoes", "metacritic"):
        if k not in merged and k in fallback:
            merged[k] = fallback[k]
    return merged


def fetch_external_ratings(imdb_id: Optional[str] = None, tmdb_id: Optional[Any] = None, media_type: str = "movie") -> dict:
    """
    Fetch external ratings from OMDb and/or MDBList for movies or TV shows (in parallel + RAM cached).
    Returns only: 'imdb' ({score, votes}), 'rotten_tomatoes' ('XX%'), 'metacritic' ('XX%').
    """
    if not config.OMDB_API_KEY and not config.MDBLIST_API_KEY:
        return {}

    cache_key = (
        "media",
        media_type,
        str(tmdb_id or ""),
        str(imdb_id or ""),
        bool(config.OMDB_API_KEY),
        bool(config.MDBLIST_API_KEY),
    )
    cached = ratings_cache.get(cache_key)
    if cached is not None:
        return dict(cached)

    def _fetch_omdb() -> dict:
        if not config.OMDB_API_KEY or not imdb_id:
            return {}
        try:
            omdb_url = f"https://www.omdbapi.com/?apikey={config.OMDB_API_KEY}&i={imdb_id}"
            omdb_res = requests.get(omdb_url, timeout=4)
            if omdb_res.status_code == 200:
                return _parse_omdb_ratings(omdb_res.json())
        except Exception as e:
            print(f"[OMDb] Warning fetching ratings: {config.sanitize_log(str(e))}", flush=True)
        return {}

    def _fetch_mdblist() -> dict:
        if not config.MDBLIST_API_KEY:
            return {}
        try:
            mdblist_url = None
            if imdb_id:
                mdblist_url = f"https://mdblist.com/api/?apikey={config.MDBLIST_API_KEY}&i={imdb_id}"
            elif tmdb_id:
                m_type = "movie" if media_type == "movie" else "show"
                mdblist_url = f"https://mdblist.com/api/?apikey={config.MDBLIST_API_KEY}&tm={m_type}/{tmdb_id}"
            if mdblist_url:
                res = requests.get(mdblist_url, timeout=4)
                if res.status_code == 200:
                    return _parse_mdblist_ratings(res.json())
        except Exception as e:
            print(f"[MDBList] Warning fetching ratings: {config.sanitize_log(str(e))}", flush=True)
        return {}

    use_omdb = bool(config.OMDB_API_KEY and imdb_id)
    use_mdblist = bool(config.MDBLIST_API_KEY and (imdb_id or tmdb_id))

    if use_omdb and use_mdblist:
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f_omdb = pool.submit(_fetch_omdb)
            f_mdb = pool.submit(_fetch_mdblist)
            ratings = _merge_ratings(f_omdb.result(), f_mdb.result())
    elif use_omdb:
        ratings = _fetch_omdb()
    elif use_mdblist:
        ratings = _fetch_mdblist()
    else:
        ratings = {}

    ratings_cache.set(cache_key, ratings)
    return dict(ratings)


def fetch_episode_external_ratings(
    ep_imdb_id: Optional[str] = None,
    show_imdb_id: Optional[str] = None,
    show_tmdb_id: Optional[Any] = None,
    season: Optional[int] = None,
    episode: Optional[int] = None,
) -> dict:
    """
    Fetch external ratings from OMDb and/or MDBList for TV episodes (in parallel + RAM cached).
    Returns only: 'imdb' ({score, votes}), 'rotten_tomatoes' ('XX%'), 'metacritic' ('XX%').
    """
    if not config.OMDB_API_KEY and not config.MDBLIST_API_KEY:
        return {}

    cache_key = (
        "episode",
        str(show_tmdb_id or ""),
        season,
        episode,
        str(ep_imdb_id or ""),
        str(show_imdb_id or ""),
        bool(config.OMDB_API_KEY),
        bool(config.MDBLIST_API_KEY),
    )
    cached = ratings_cache.get(cache_key)
    if cached is not None:
        return dict(cached)

    def _fetch_omdb_ep() -> dict:
        if not config.OMDB_API_KEY:
            return {}
        try:
            omdb_data = None
            if ep_imdb_id:
                res = requests.get(f"https://www.omdbapi.com/?apikey={config.OMDB_API_KEY}&i={ep_imdb_id}", timeout=4)
                if res.status_code == 200:
                    d = res.json()
                    if d.get("Response") == "True" and d.get("imdbRating") and d.get("imdbRating") != "N/A":
                        omdb_data = d

            if not omdb_data and show_imdb_id and season is not None and episode is not None:
                res = requests.get(
                    f"https://www.omdbapi.com/?apikey={config.OMDB_API_KEY}&i={show_imdb_id}&Season={season}&Episode={episode}",
                    timeout=4,
                )
                if res.status_code == 200:
                    d = res.json()
                    if d.get("Response") == "True" and d.get("imdbRating") and d.get("imdbRating") != "N/A":
                        omdb_data = d

            if not omdb_data and show_imdb_id:
                res = requests.get(f"https://www.omdbapi.com/?apikey={config.OMDB_API_KEY}&i={show_imdb_id}", timeout=4)
                if res.status_code == 200:
                    d = res.json()
                    if d.get("Response") == "True":
                        omdb_data = d

            return _parse_omdb_ratings(omdb_data) if omdb_data else {}
        except Exception as e:
            print(f"[OMDb] Warning fetching episode ratings: {config.sanitize_log(str(e))}", flush=True)
            return {}

    def _fetch_mdblist_ep() -> dict:
        if not config.MDBLIST_API_KEY:
            return {}
        try:
            mdblist_url = None
            if ep_imdb_id:
                mdblist_url = f"https://mdblist.com/api/?apikey={config.MDBLIST_API_KEY}&i={ep_imdb_id}"
            elif show_imdb_id:
                mdblist_url = f"https://mdblist.com/api/?apikey={config.MDBLIST_API_KEY}&i={show_imdb_id}"
            elif show_tmdb_id:
                mdblist_url = f"https://mdblist.com/api/?apikey={config.MDBLIST_API_KEY}&tm=show/{show_tmdb_id}"
            if mdblist_url:
                res = requests.get(mdblist_url, timeout=4)
                if res.status_code == 200:
                    return _parse_mdblist_ratings(res.json())
        except Exception as e:
            print(f"[MDBList] Warning fetching episode ratings: {config.sanitize_log(str(e))}", flush=True)
        return {}

    use_omdb = bool(config.OMDB_API_KEY and (ep_imdb_id or show_imdb_id))
    use_mdblist = bool(config.MDBLIST_API_KEY and (ep_imdb_id or show_imdb_id or show_tmdb_id))

    if use_omdb and use_mdblist:
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f_omdb = pool.submit(_fetch_omdb_ep)
            f_mdb = pool.submit(_fetch_mdblist_ep)
            ratings = _merge_ratings(f_omdb.result(), f_mdb.result())
    elif use_omdb:
        ratings = _fetch_omdb_ep()
    elif use_mdblist:
        ratings = _fetch_mdblist_ep()
    else:
        ratings = {}

    ratings_cache.set(cache_key, ratings)
    return dict(ratings)

