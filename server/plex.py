import asyncio
import datetime
import difflib
import json
import os
import time
import urllib.request

import requests

import config

_plex_items_cache = {"data": None, "ts": 0}
_CACHE_TTL = 300  # 5 minutes


def extract_ids(guid_array):
    imdb_id = tmdb_id = tvdb_id = None
    for g in guid_array:
        gid = g.get("id", "")
        if gid.startswith("imdb://"):
            imdb_id = gid.split("://")[1]
        elif gid.startswith("tmdb://"):
            tmdb_id = gid.split("://")[1]
        elif gid.startswith("tvdb://"):
            tvdb_id = gid.split("://")[1]
    return imdb_id, tmdb_id, tvdb_id


def get_show_ids_from_plex(grandparent_key):
    url = f"{config.PLEX_URL}{grandparent_key}"
    try:
        req = urllib.request.Request(url, headers=config.plex_headers)
        with urllib.request.urlopen(req, timeout=15) as response:
            data = json.loads(response.read())
            metadata = data.get("MediaContainer", {}).get("Metadata", [])
            if metadata:
                guids = metadata[0].get("Guid", [])
                return extract_ids(guids)
    except Exception as e:
        print(f"Error sacando IDs de la serie: {e}")
    return None, None, None


def get_my_plex_account_id() -> str:
    env_id = os.getenv("PLEX_ACCOUNT_ID", "").strip()
    if env_id:
        return env_id
    if config._my_plex_account_id:
        return config._my_plex_account_id
    try:
        r = requests.get(f"{config.PLEX_URL}/", headers=config.plex_headers, timeout=5)
        if r.status_code == 200:
            config._my_plex_account_id = str(r.json().get("MediaContainer", {}).get("myPlexUserId", ""))
    except Exception as e:
        print(f"[account] No se pudo obtener accountID: {e}")
    return config._my_plex_account_id or ""


def get_plex_libraries():
    try:
        r = requests.get(f"{config.PLEX_URL}/library/sections", headers=config.plex_headers, timeout=10)
        if r.status_code == 200:
            data = r.json()
            sections = data.get("MediaContainer", {}).get("Directory", [])
            return [{"key": s["key"], "type": s.get("type")} for s in sections if s.get("type") in ["movie", "show"]]
    except Exception as e:
        print(f"Error getting Plex libraries: {config.sanitize_log(str(e))}")
    return []


def get_real_plex_history_map():
    print("Fetching real playback history from Plex...")
    history_map = {}
    try:
        url = f"{config.PLEX_URL}/status/sessions/history/all"
        r = requests.get(url, headers=config.plex_headers, timeout=10)
        if r.status_code == 200:
            data = r.json()
            sessions = data.get("MediaContainer", {}).get("Metadata", [])
            for session in sessions:
                rating_key = session.get("ratingKey")
                viewed_at = session.get("viewedAt")
                if rating_key and viewed_at:
                    if rating_key not in history_map or viewed_at < history_map[rating_key]:
                        history_map[rating_key] = viewed_at
    except Exception as e:
        print(f"Error fetching real history: {config.sanitize_log(str(e))}")

    oldest_timestamp = 946684800
    if history_map:
        oldest_in_map = min(history_map.values())
        oldest_timestamp = oldest_in_map - 86400

    return history_map, oldest_timestamp


def get_oldest_date(rating_key, metadata_id, xml_watched_at):
    fechas = []
    if xml_watched_at:
        fechas.append(xml_watched_at)

    try:
        hist_url = f"{config.PLEX_URL}/status/sessions/history/all?metadataItemID={rating_key}"
        local_headers = {"Accept": "application/json", "X-Plex-Token": config.PLEX_TOKEN}
        hr = requests.get(hist_url, headers=local_headers, timeout=5)

        if hr.status_code == 200:
            try:
                sessions = hr.json().get("MediaContainer", {}).get("Metadata", [])
                for s in sessions:
                    vat = s.get("viewedAt")
                    if vat:
                        utc_dt = datetime.datetime.fromtimestamp(vat, tz=datetime.timezone.utc)
                        fechas.append(utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ"))
            except Exception as json_err:
                print(f"⚠️ Error parsing JSON from local history for {rating_key}: {json_err}", flush=True)
        elif hr.status_code == 401:
            print(f"❌ Access denied (401) in local API for {rating_key}. Check Token.", flush=True)
        elif hr.status_code == 404:
            pass
    except requests.exceptions.RequestException as req_err:
        print(f"❌ Connection error to local Plex server ({config.PLEX_URL}): {config.sanitize_log(str(req_err))}", flush=True)
    except Exception as e:
        print(f"❌ Unknown error processing local history for {rating_key}: {e}", flush=True)

    if not fechas:
        return xml_watched_at

    return min(fechas)


def build_payload_from_plex(item, media_type, show_map=None, exact_watched_at=None):
    if show_map is None:
        show_map = {}

    guid = item.get("guid", "")
    if "tv.plex.agents.none" in guid or "local://" in guid:
        return None

    if exact_watched_at:
        utc_dt = datetime.datetime.fromtimestamp(exact_watched_at, tz=datetime.timezone.utc)
        watched_at = utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    else:
        last_viewed_at = item.get("lastViewedAt")
        if last_viewed_at:
            utc_dt = datetime.datetime.fromtimestamp(last_viewed_at, tz=datetime.timezone.utc)
            watched_at = utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

            metadata_id = guid.split("/")[-1]
            rating_key = item.get("ratingKey")

            real_date = get_oldest_date(rating_key, metadata_id, watched_at)
            if real_date and real_date != watched_at:
                print(f"🔄 Date fixed from {watched_at} to {real_date} for: {item.get('title')}", flush=True)
                watched_at = real_date
        else:
            watched_at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    guids = item["Guid"] if item.get("Guid") else []

    payload = {
        "event": "media.scrobble",
        "Metadata": {
            "type": "episode" if media_type == "episode" else "movie",
            "title": item.get("title"),
            "guid": item.get("guid"),
            "Guid": guids,
            "thumb": item.get("thumb"),
            "watched_at": watched_at,
            "duration": item.get("duration", 0),
            "year": item.get("year"),
        },
    }

    if media_type == "episode":
        payload["Metadata"]["grandparentTitle"] = item.get("grandparentTitle")
        payload["Metadata"]["parentIndex"] = item.get("parentIndex")
        payload["Metadata"]["index"] = item.get("index")
        payload["Metadata"]["grandparentKey"] = item.get("grandparentKey")

        parent_key = item.get("grandparentRatingKey")
        if parent_key and parent_key in show_map:
            show_data = show_map[parent_key]
            payload["Metadata"]["grandparentGuid"] = show_data["guid"]
            payload["Metadata"]["grandparentGuids"] = show_data["Guid"]
            payload["Metadata"]["show_year"] = show_data.get("year")
        else:
            if "grandparentGuid" in item:
                payload["Metadata"]["grandparentGuid"] = item.get("grandparentGuid")
            if "grandparentGuids" in item:
                payload["Metadata"]["grandparentGuids"] = item.get("grandparentGuids")

    return payload


def get_plex_items_map(force_refresh=False):
    now = time.time()
    if not force_refresh and _plex_items_cache["data"] and (now - _plex_items_cache["ts"]) < _CACHE_TTL:
        return _plex_items_cache["data"]

    plex_movies = []
    plex_shows = []
    sections = get_plex_libraries()

    for sec in sections:
        try:
            sec_key = sec["key"]
            r = requests.get(
                f"{config.PLEX_URL}/library/sections/{sec_key}/all?includeGuids=1",
                headers=config.plex_headers,
                timeout=10,
            )
            if r.status_code == 200:
                items = r.json().get("MediaContainer", {}).get("Metadata", [])
                for item in items:
                    if item.get("type") == "movie":
                        plex_movies.append(item)
                    elif item.get("type") == "show":
                        plex_shows.append(item)
        except Exception as e:
            print(f"[get_plex_items_map] Error on section {sec}: {e}")

    _plex_items_cache["data"] = (plex_movies, plex_shows)
    _plex_items_cache["ts"] = now
    return plex_movies, plex_shows


def match_movie(movie_data, plex_movies, tmdb_id=None, year=None, imdb_id=None, tvdb_id=None):
    # 1. Strict cascade by external IDs: TMDB -> IMDb -> TVDB
    for idx, target_val in ((1, tmdb_id), (0, imdb_id), (2, tvdb_id)):
        if target_val:
            t_str = str(target_val)
            for pm in plex_movies:
                if extract_ids(pm.get("Guid", []))[idx] == t_str:
                    return pm
    # 2. Match by exact title + year
    title = (movie_data.get("movie", {}).get("title") or "").lower()
    candidates = []
    for pm in plex_movies:
        if (pm.get("title") or "").lower() == title:
            if year and pm.get("year") and abs(int(pm.get("year")) - int(year)) <= 1:
                return pm
            candidates.append(pm)
    # 3. Fallback: exact title without year (only if single candidate)
    if len(candidates) == 1:
        return candidates[0]
    return None


def match_show(show_data, plex_shows, show_tmdb_id=None, year=None, show_imdb_id=None, show_tvdb_id=None):
    # 1. Strict cascade by external IDs: TMDB -> IMDb -> TVDB
    for idx, target_val in ((1, show_tmdb_id), (0, show_imdb_id), (2, show_tvdb_id)):
        if target_val:
            t_str = str(target_val)
            for ps in plex_shows:
                if extract_ids(ps.get("Guid", []))[idx] == t_str:
                    return ps.get("ratingKey")
    # 2. Exact title + year
    title = (show_data.get("show", {}).get("title") or "").lower()
    candidates = []
    for ps in plex_shows:
        ps_title = (ps.get("title") or "").lower()
        if ps_title == title:
            if year and ps.get("year") and abs(int(ps.get("year")) - int(year)) <= 1:
                return ps.get("ratingKey")
            candidates.append(ps)
        elif difflib.SequenceMatcher(None, ps_title, title).ratio() > 0.92:
            candidates.append(ps)
    if len(candidates) == 1:
        return candidates[0].get("ratingKey")
    return None


# --- PLEX CLOUD GRAPHQL & SURGERY ---


def get_plex_activity_nodes(metadata_id, types=None, max_timeout=600):
    if types is None:
        types = ["WATCH_HISTORY", "WATCH_SESSION"]

    url_graphql = "https://community.plex.tv/api"
    headers_fetch = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "x-plex-client-identifier": config.PLEX_CLIENT_ID,
        "x-plex-token": config.PLEX_TOKEN,
    }

    query = """
    query GetActivityFeed($first: PaginationInt!, $metadataID: ID, $types: [ActivityType!]!, $includeDescendants: Boolean = false) {
      activityFeed(first: $first, metadataID: $metadataID, types: $types, includeDescendants: $includeDescendants) {
        nodes { id date }
      }
    }
    """
    payload = {
        "query": query,
        "variables": {"first": 24, "metadataID": metadata_id, "types": types, "includeDescendants": True},
        "operationName": "GetActivityFeed",
    }

    start_time = time.time()
    while True:
        try:
            r = requests.post(url_graphql, headers=headers_fetch, json=payload, timeout=20)
            if r.status_code == 200:
                return r.json().get("data", {}).get("activityFeed", {}).get("nodes", [])
            elif r.status_code in (401, 403):
                print(f"[Plex Activity] Authentication failed (HTTP {r.status_code}). Aborting.")
                return []
            elif r.status_code == 429:
                if (time.time() - start_time) >= max_timeout:
                    return []
                retry_after = int(r.headers.get("Retry-After", 5))
                time.sleep(retry_after)
                continue
        except Exception:
            pass

        if (time.time() - start_time) >= max_timeout:
            return []

        time.sleep(5)


def mutate_plex_activity(node_id, action, watched_at_graphql=None, title="", max_timeout=600, main_loop=None):
    url = "https://community.plex.tv/api"
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "x-plex-token": config.PLEX_TOKEN,
        "x-plex-client-identifier": config.PLEX_CLIENT_ID,
        "origin": "https://app.plex.tv",
    }

    if action == "delete":
        payload = {
            "query": "mutation removeActivity($input: RemoveActivityInput!) {\n  removeActivity(input: $input)\n}\n",
            "variables": {"input": {"id": node_id, "type": "WATCH_HISTORY"}},
            "operationName": "removeActivity",
        }
        msg = f"🗑️ Deleting Plex Cloud activity {node_id}"
    elif action == "update_date":
        payload = {
            "query": "mutation updateActivityDate($id: ID!, $input: UpdateActivityInput!) {\n  updateActivity(id: $id, input: $input) { id }\n}\n",
            "variables": {"id": node_id, "input": {"date": watched_at_graphql}},
            "operationName": "updateActivityDate",
        }
        msg = f"💉 Surgery Plex Cloud (Date Update) {node_id}"
    else:
        return False

    start_time = time.time()
    while True:
        try:
            r = requests.post(url, headers=headers, json=payload, timeout=10)
            if r.status_code == 200:
                resp_json = r.json()
                if os.getenv("DEBUG") == "true":
                    print(f"[DEBUG] mutate_plex_activity response for '{title}': {resp_json}", flush=True)

                if "errors" in resp_json:
                    FATAL_CODES = {"NOT_FOUND", "FORBIDDEN", "UNAUTHORIZED", "BAD_USER_INPUT", "INVALID_ARGUMENT"}
                    for e in resp_json["errors"]:
                        code = e.get("extensions", {}).get("code", "")
                        if code in FATAL_CODES:
                            print(f"❌ [{action}] Error definitivo GraphQL ({code}) para '{title}'. Abortando.")
                            return False
                        if code == "RATE_LIMITED":
                            retry_s = int(e.get("extensions", {}).get("retryAfter", 10))
                            print(f"⚠️ [{action}] Rate Limit GraphQL. Esperando {retry_s}s...")
                            if main_loop:
                                try:
                                    asyncio.run_coroutine_threadsafe(
                                        config.manager.broadcast(json.dumps({"type": "bulk_update_wait", "seconds": retry_s})),
                                        main_loop,
                                    )
                                except Exception:
                                    pass
                            time.sleep(retry_s)
                            if main_loop:
                                try:
                                    asyncio.run_coroutine_threadsafe(
                                        config.manager.broadcast(json.dumps({"type": "bulk_update_resume"})),
                                        main_loop,
                                    )
                                except Exception:
                                    pass

                    print(f"⚠️ [{action}] Error GraphQL transitorio, reintentando: {resp_json['errors']}", flush=True)
                    time.sleep(2)
                else:
                    print(f"{msg} para '{title}': HTTP 200", flush=True)
                    return True
            elif r.status_code in (400, 401, 403, 404):
                print(f"❌ [{action}] HTTP {r.status_code} para '{title}'. No reintentable. Abortando.")
                return False
            elif r.status_code == 429:
                if (time.time() - start_time) >= max_timeout:
                    return False
                retry_after = int(r.headers.get("Retry-After", 5))
                if main_loop:
                    try:
                        asyncio.run_coroutine_threadsafe(
                            config.manager.broadcast(json.dumps({"type": "bulk_update_wait", "seconds": retry_after})),
                            main_loop,
                        )
                    except Exception:
                        pass
                time.sleep(retry_after)
                if main_loop:
                    try:
                        asyncio.run_coroutine_threadsafe(
                            config.manager.broadcast(json.dumps({"type": "bulk_update_resume"})),
                            main_loop,
                        )
                    except Exception:
                        pass
                continue
        except Exception:
            pass

        if (time.time() - start_time) >= max_timeout:
            print(f"❌ Error in mutation '{action}' for '{title}': Timeout", flush=True)
            return False

        time.sleep(5)


def unscrobble_plex(item):
    is_debug = os.getenv("DEBUG") == "true"

    plex_guid = item.get("plex_guid")
    metadata_id = plex_guid.split("/")[-1] if plex_guid else None

    success_cloud = True
    should_unscrobble_local = True
    title = item.get("title")

    if metadata_id:
        if is_debug:
            print(f"[DEBUG] [unscrobble] Fetching Plex activity nodes for '{title}' (metadata_id: {metadata_id})", flush=True)
        nodes = get_plex_activity_nodes(metadata_id)

        if nodes:
            total_nodes = len(nodes)
            if is_debug:
                print(f"[DEBUG] [unscrobble] Found {total_nodes} activity node(s) for '{title}'.", flush=True)

            target_date_str = item.get("watched_at")
            nodes_to_delete = []

            if target_date_str:
                try:
                    td_str = target_date_str.replace("Z", "").split(".")[0]
                    target_date = datetime.datetime.strptime(td_str, "%Y-%m-%dT%H:%M:%S")
                    if is_debug:
                        print(f"[DEBUG] [unscrobble] Looking for activity matching date: {target_date_str}", flush=True)

                    for node in nodes:
                        nd_str = node.get("date")
                        if nd_str:
                            nd_clean = nd_str.replace("Z", "").split(".")[0]
                            nd = datetime.datetime.strptime(nd_clean, "%Y-%m-%dT%H:%M:%S")
                            diff = abs((nd - target_date).total_seconds())
                            if diff < 3600:
                                nodes_to_delete.append(node)
                except Exception as e:
                    if is_debug:
                        print(f"[DEBUG] [unscrobble] Error parsing dates: {e}", flush=True)

            if not nodes_to_delete:
                print(f"⚠️ [unscrobble] No se encontró coincidencia de fecha para '{title}'. ABORTANDO para evitar borrado masivo.")
                return False
            else:
                try:
                    target_date_dt = datetime.datetime.strptime(
                        target_date_str.replace("Z", "").split(".")[0], "%Y-%m-%dT%H:%M:%S"
                    )
                    closest_node = min(
                        nodes_to_delete,
                        key=lambda x: abs(
                            (
                                datetime.datetime.strptime(x.get("date").replace("Z", "").split(".")[0], "%Y-%m-%dT%H:%M:%S")
                                - target_date_dt
                            ).total_seconds()
                        ),
                    )
                    nodes_to_delete = [closest_node]
                except Exception:
                    pass

                if is_debug:
                    print(f"[DEBUG] [unscrobble] Found {len(nodes_to_delete)} matching activit(ies) to delete.", flush=True)

            if len(nodes_to_delete) < total_nodes:
                remaining = total_nodes - len(nodes_to_delete)
                if is_debug:
                    print(
                        f"[DEBUG] [unscrobble] Warning: {remaining} other activity node(s) will remain. SKIPPING local unscrobble.",
                        flush=True,
                    )
                should_unscrobble_local = False
            else:
                if is_debug:
                    print("[DEBUG] [unscrobble] All activities will be deleted. Local unscrobble will proceed.", flush=True)

            for node in nodes_to_delete:
                node_id = node.get("id")
                if is_debug:
                    print(f"[DEBUG] [unscrobble] Deleting node {node_id} from Plex Cloud for '{title}'...", flush=True)
                res = mutate_plex_activity(node_id, "delete", title=title)
                if not res:
                    if is_debug:
                        print(f"[DEBUG] [unscrobble] FAILED to delete node {node_id}.", flush=True)
                    success_cloud = False
                else:
                    if is_debug:
                        print(f"[DEBUG] [unscrobble] Successfully deleted node {node_id}.", flush=True)
        else:
            if is_debug:
                print(f"[DEBUG] [unscrobble] No activity nodes found in Plex Cloud for '{title}'.", flush=True)

    if not success_cloud:
        if is_debug:
            print("[DEBUG] [unscrobble] Aborting unscrobble due to Cloud API failure.", flush=True)
        return False

    if should_unscrobble_local:
        if is_debug:
            print(f"[DEBUG] [unscrobble] Executing local Plex unscrobble for '{title}'...", flush=True)
        media_type = item.get("media_type")
        show_title = item.get("show_title")
        tmdb_id = item.get("tmdb_id")
        show_tmdb_id = item.get("show_tmdb_id")
        season = item.get("season")
        episode = item.get("episode")

        plex_movies, plex_shows = get_plex_items_map()
        rating_key = None

        if media_type == "movie":
            matched = match_movie(
                {"movie": {"title": title}},
                plex_movies,
                tmdb_id,
                year=item.get("year"),
                imdb_id=item.get("imdb_id"),
                tvdb_id=item.get("tvdb_id"),
            )
            if matched:
                rating_key = matched.get("ratingKey")
        else:
            matched = match_show(
                {"show": {"title": show_title}},
                plex_shows,
                show_tmdb_id,
                year=item.get("show_year"),
                show_imdb_id=item.get("show_imdb_id"),
                show_tvdb_id=item.get("show_tvdb_id"),
            )
            if matched:
                parent_key = matched
                ep_url = f"{config.PLEX_URL}/library/metadata/{parent_key}/allLeaves"
                try:
                    r_leaves = requests.get(ep_url, headers=config.plex_headers, timeout=10)
                    if r_leaves.status_code == 200:
                        leaves_data = r_leaves.json().get("MediaContainer", {}).get("Metadata", [])
                        for v in leaves_data:
                            if int(v.get("parentIndex", -1)) == season and int(v.get("index", -1)) == episode:
                                rating_key = v.get("ratingKey")
                                break
                except Exception as e:
                    if is_debug:
                        print(f"[DEBUG] [unscrobble] Error obteniendo episodios de Plex: {e}", flush=True)

        if rating_key:
            try:
                url = f"{config.PLEX_URL}/:/unscrobble?identifier=com.plexapp.plugins.library&key={rating_key}"
                r_un = requests.get(url, headers=config.plex_headers, timeout=10)
                if r_un.status_code == 200:
                    if is_debug:
                        print(f"[DEBUG] [unscrobble] Local unscrobble SUCCESS for '{title}' (key={rating_key})", flush=True)
                else:
                    if is_debug:
                        print(f"[DEBUG] [unscrobble] Local unscrobble returned status {r_un.status_code} for '{title}'", flush=True)
            except Exception as e:
                if is_debug:
                    print(f"[DEBUG] [unscrobble] Local unscrobble FAILED for '{title}': {e}", flush=True)
        else:
            if is_debug:
                print(f"[DEBUG] [unscrobble] Local unscrobble skipped. Could not find local ratingKey for '{title}'", flush=True)

    return True


def perform_plex_surgery(item: dict, watched_at_local: str, main_loop=None):
    plex_guid = item.get("plex_guid")
    if not plex_guid:
        return False
    metadata_id = plex_guid.split("/")[-1]
    watched_at_graphql = watched_at_local.replace("Z", ".000Z")

    node_id = None
    nodes = get_plex_activity_nodes(metadata_id)

    if nodes:
        node_id = nodes[0].get("id")
        try:
            ref_date_str = item.get("watched_at") or watched_at_local
            if ref_date_str:
                ref_dt = datetime.datetime.strptime(ref_date_str.replace("Z", "").split(".")[0], "%Y-%m-%dT%H:%M:%S")
                dated_nodes = [n for n in nodes if n.get("date")]
                if dated_nodes:
                    best = min(
                        dated_nodes,
                        key=lambda n: abs(
                            (
                                datetime.datetime.strptime(n["date"].replace("Z", "").split(".")[0], "%Y-%m-%dT%H:%M:%S")
                                - ref_dt
                            ).total_seconds()
                        ),
                    )
                    node_id = best.get("id")
        except Exception:
            pass
    else:
        print(f"🎬 Item {item.get('title')} has no activity in Plex Cloud. Sending Cloud Scrobble...")
        headers_fetch = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "x-plex-client-identifier": config.PLEX_CLIENT_ID,
            "x-plex-token": config.PLEX_TOKEN,
        }
        scrobble_url = f"https://metadata.provider.plex.tv/actions/scrobble?key={metadata_id}&identifier=tv.plex.provider.metadata"

        start_time = time.time()
        scrobble_sent = False
        while (time.time() - start_time) < 600:
            if not scrobble_sent:
                try:
                    s_res = requests.get(scrobble_url, headers=headers_fetch, timeout=10)
                    if s_res.status_code == 200:
                        print(f"  ✅ Cloud Scrobble executed for {item.get('title')}")
                        scrobble_sent = True
                    elif s_res.status_code == 429:
                        print(f"  ⚠️ Rate limited (429) for {item.get('title')}. Response: {s_res.text}. Retrying in 15s...")
                        if main_loop:
                            try:
                                asyncio.run_coroutine_threadsafe(
                                    config.manager.broadcast(json.dumps({"type": "bulk_update_wait", "seconds": 15})),
                                    main_loop,
                                )
                            except Exception:
                                pass
                        time.sleep(15)
                        if main_loop:
                            try:
                                asyncio.run_coroutine_threadsafe(
                                    config.manager.broadcast(json.dumps({"type": "bulk_update_resume"})),
                                    main_loop,
                                )
                            except Exception:
                                pass
                        continue
                    elif s_res.status_code in (401, 403):
                        print(f"  ❌ Auth failure HTTP {s_res.status_code} for {item.get('title')}. Aborting surgery.")
                        return False
                    else:
                        print(f"  ❌ Failed with HTTP {s_res.status_code} for {item.get('title')}. Response: {s_res.text}. Retrying in 15s...")
                        time.sleep(15)
                        continue
                except Exception as e:
                    print(f"  ❌ Exception: {e}. Retrying in 15s...")
                    time.sleep(15)
                    continue

            nodes = get_plex_activity_nodes(metadata_id)
            if nodes:
                node_id = nodes[0].get("id")
                break
            time.sleep(5)

    if node_id:
        success = mutate_plex_activity(
            node_id, "update_date", watched_at_graphql=watched_at_graphql, title=item.get("title"), main_loop=main_loop
        )
        if success:
            print(f"💉 Surgery success in Plex Cloud for {item.get('title')} -> {watched_at_local}")
            return True
    else:
        print(f"❌ Surgery failed: Could not get Activity Node for {item.get('title')} after waiting")
    return False


def get_cloud_episodes_for_scope(plex_show_guid, ref_season, ref_episode, scope):
    if not plex_show_guid:
        return []
    show_id = plex_show_guid.split("/")[-1]

    lang = os.getenv("SYNC_LANGUAGE", "en")
    headers = {
        "Accept": "application/json",
        "X-Plex-Token": config.PLEX_TOKEN,
        "X-Plex-Language": lang,
        "X-Plex-Container-Start": "0",
        "X-Plex-Container-Size": "500",
    }

    seasons_url = f"https://metadata.provider.plex.tv/library/metadata/{show_id}/children"
    try:
        r = requests.get(seasons_url, headers=headers, timeout=10)
        if r.status_code != 200:
            return []
    except Exception as e:
        print(f"Error fetching seasons from Cloud: {e}")
        return []

    seasons_data = r.json().get("MediaContainer", {}).get("Metadata", [])

    episodes = []
    try:
        ref_season = int(ref_season)
        ref_episode = int(ref_episode)
    except Exception:
        pass

    for s in seasons_data:
        s_index = s.get("index")
        if s_index is None:
            continue
        try:
            s_index = int(s_index)
        except Exception:
            continue

        if scope == "season" and s_index != ref_season:
            continue
        if scope == "exact_episode" and s_index != ref_season:
            continue
        if scope == "onwards" and s_index < ref_season:
            continue
        if scope == "backwards" and s_index > ref_season:
            continue

        season_rating_key = s.get("ratingKey")
        ep_url = f"https://metadata.provider.plex.tv/library/metadata/{season_rating_key}/children"
        try:
            r_ep = requests.get(ep_url, headers=headers, timeout=10)
            if r_ep.status_code == 200:
                eps_data = r_ep.json().get("MediaContainer", {}).get("Metadata", [])
                for ep in eps_data:
                    ep_index = ep.get("index")
                    if ep_index is None:
                        continue
                    try:
                        ep_index = int(ep_index)
                    except Exception:
                        continue

                    if scope == "exact_episode" and ep_index != ref_episode:
                        continue
                    if scope == "onwards" and s_index == ref_season and ep_index < ref_episode:
                        continue
                    if scope == "backwards" and s_index == ref_season and ep_index > ref_episode:
                        continue
                    episodes.append(ep)
        except Exception as e:
            print(f"Error fetching episodes for season {s_index}: {e}")

    return episodes

