import contextlib
import xbmc
import xbmcaddon
import xbmcvfs
import json
import urllib.request
import urllib.error
from urllib.parse import urlparse, parse_qs, urlencode
import os
import datetime
import time
import threading
import sqlite3
import re
import shutil
import uuid

ADDON = xbmcaddon.Addon()
ADDON_ID = ADDON.getAddonInfo('id')
ADDON_PATH = xbmcvfs.translatePath(ADDON.getAddonInfo('path'))
PROFILE_PATH = xbmcvfs.translatePath(ADDON.getAddonInfo('profile'))
QUEUE_DB = os.path.join(PROFILE_PATH, 'queue.db')

_queue_lock = threading.Lock()
_sync_lock = threading.Lock()
_suppressed_unwatch = {}  # (item_type, int_id) -> monotonic timestamp
_suppressed_unwatch_lock = threading.Lock()

def _suppress_unwatch(item_type, item_id, ttl=15.0):
    """Remember that SyncPuller just set playcount=0 on this Kodi item so
    SyncPKMonitor ignores the resulting VideoLibrary.OnUpdate notification."""
    now = time.monotonic()
    with _suppressed_unwatch_lock:
        expired = [k for k, exp in _suppressed_unwatch.items() if exp <= now]
        for k in expired:
            del _suppressed_unwatch[k]
        _suppressed_unwatch[(str(item_type), int(item_id))] = now + ttl

def _is_unwatch_suppressed(item_type, item_id):
    now = time.monotonic()
    key = (str(item_type), int(item_id))
    with _suppressed_unwatch_lock:
        exp = _suppressed_unwatch.get(key)
        if exp and exp > now:
            del _suppressed_unwatch[key]
            return True
    return False

def get_client_id():
    """Returns or generates a unique, persistent client UID for this Kodi instance."""
    cid = ADDON.getSetting('client_id')
    if not cid:
        cid = f"kodi_{uuid.uuid4().hex[:16]}"
        ADDON.setSetting('client_id', cid)
        log(f"Generated new persistent client UID: {cid}", xbmc.LOGINFO)
    return cid

@contextlib.contextmanager
def get_db_connection():
    """Initializes local SQLite database for webhook queue in the addon profile directory."""
    os.makedirs(PROFILE_PATH, exist_ok=True)
    
    # Migrate legacy queue.db from installation directory to addon profile directory if it exists
    old_queue_db = os.path.join(ADDON_PATH, 'queue.db')
    if os.path.exists(old_queue_db) and not os.path.exists(QUEUE_DB):
        try:
            shutil.copy2(old_queue_db, QUEUE_DB)
            os.remove(old_queue_db)
            log("Successfully migrated queue.db from ADDON_PATH to PROFILE_PATH.", xbmc.LOGINFO)
        except Exception as e:
            log(f"Error migrating queue.db to profile: {e}", xbmc.LOGWARNING)

    conn = sqlite3.connect(QUEUE_DB, timeout=5)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS webhook_queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            payload TEXT,
            created_at TEXT,
            attempts INTEGER DEFAULT 0,
            last_error TEXT,
            endpoint TEXT DEFAULT '/webhook/kodi'
        )
    """)
    cols = [r[1] for r in conn.execute("PRAGMA table_info(webhook_queue)").fetchall()]
    if "endpoint" not in cols:
        conn.execute("ALTER TABLE webhook_queue ADD COLUMN endpoint TEXT DEFAULT '/webhook/kodi'")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()

def _split_server_url(base_url):
    """Splits server base URL and authentication token (extracted from query parameter or settings)."""
    if not base_url:
        return "", ""
    host_url = base_url.split("/webhook/kodi")[0]
    parsed = urlparse(base_url)
    token = parse_qs(parsed.query).get("token", [""])[0]
    if not token:
        token = ADDON.getSetting('server_password') or ""
    return host_url, token

def _api_url(host_url, token, path, **params):
    """Constructs API endpoint URL retaining query parameters and authentication token."""
    clean_params = {k: v for k, v in params.items() if v is not None and v != ""}
    if token:
        clean_params["token"] = token
    query_str = urlencode(clean_params)
    return f"{host_url}{path}" + (f"?{query_str}" if query_str else "")

def _level_label(level):
    if level == getattr(xbmc, 'LOGDEBUG', 0):
        return 'DEBUG'
    if level == getattr(xbmc, 'LOGWARNING', 2):
        return 'WARN'
    if level == getattr(xbmc, 'LOGERROR', 3):
        return 'ERROR'
    return 'INFO'

def get_debug_log_path():
    return os.path.join(xbmcvfs.translatePath('special://temp'), 'syncpk.log')

def log(msg, level=xbmc.LOGINFO):
    """Logs message to Kodi log and optional debug log file, masking sensitive tokens."""
    msg_str = str(msg)
    msg_str = re.sub(r'(\?|&)token=[^&\s]+', r'\1token=***', msg_str)
    msg_str = re.sub(r'(Basic\s+)\S+', r'\1***', msg_str)
    
    debug_enabled = ADDON.getSetting('debug_log') == 'true'
    if debug_enabled:
        try:
            log_file = get_debug_log_path()
            if os.path.exists(log_file) and os.path.getsize(log_file) > 5 * 1024 * 1024:
                os.replace(log_file, log_file + '.old')
            with open(log_file, 'a', encoding='utf-8') as f:
                now = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                f.write(f"[{now}] [{_level_label(level)}] {msg_str}\n")
        except Exception:
            pass

    if level == xbmc.LOGDEBUG and not debug_enabled:
        return
    xbmc.log(f"[{ADDON_ID}] {msg_str}", level)

def notify(msg):
    """Displays on-screen toast notification if enabled in addon settings."""
    if ADDON.getSetting('show_notifications') == 'true':
        xbmc.executebuiltin(f"Notification(SyncPK, {msg}, 3000, '')")

def enqueue_webhook(payload, endpoint="/webhook/kodi"):
    """Enqueues failed or offline webhook payload into local SQLite queue for subsequent retries."""
    try:
        with get_db_connection() as conn:
            conn.execute(
                "INSERT INTO webhook_queue (payload, created_at, attempts, endpoint) VALUES (?, ?, 0, ?)",
                (json.dumps(payload), datetime.datetime.now(datetime.timezone.utc).isoformat(), endpoint)
            )
        log("Webhook enqueued locally.", xbmc.LOGDEBUG)
    except Exception as e:
        log(f"Error enqueuing webhook: {e}", xbmc.LOGERROR)

def process_queue():
    """Processes enqueued webhooks, discarding permanent 4xx errors and handling retries."""
    if not _queue_lock.acquire(blocking=False):
        return
    try:
        base_url = ADDON.getSetting('server_url')
        if not base_url or "/webhook/kodi" not in base_url:
            return

        host_url, token = _split_server_url(base_url)

        with get_db_connection() as conn:
            c = conn.cursor()
            c.execute("SELECT id, payload, attempts, endpoint FROM webhook_queue ORDER BY id ASC LIMIT 50")
            rows = c.fetchall()
            if not rows:
                return

            log(f"Processing {len(rows)} enqueued webhooks...", xbmc.LOGDEBUG)
            for row_id, payload_str, attempts, endpoint in rows:
                attempts = attempts or 0
                target_path = endpoint or "/webhook/kodi"
                webhook_url = _api_url(host_url, token, target_path)
                try:
                    req = urllib.request.Request(webhook_url, data=payload_str.encode('utf-8'))
                    req.add_header('Content-Type', 'application/json')
                    with urllib.request.urlopen(req, timeout=10) as response:
                        if response.status in [200, 201, 204]:
                            conn.execute("DELETE FROM webhook_queue WHERE id = ?", (row_id,))
                except urllib.error.HTTPError as he:
                    # Only discard malformed payloads (400/422). Keep 401/403 so the user can fix the token!
                    if he.code in [400, 422]:
                        log(f"Permanent HTTP {he.code} error on webhook ID {row_id}. Discarding from queue: {he}", xbmc.LOGERROR)
                        conn.execute("DELETE FROM webhook_queue WHERE id = ?", (row_id,))
                    else:
                        attempts += 1
                        conn.execute("UPDATE webhook_queue SET attempts = ?, last_error = ? WHERE id = ?", (attempts, str(he), row_id))
                        if he.code in [401, 403]:
                            log(f"Auth error HTTP {he.code} processing queue. Keeping items until token is fixed.", xbmc.LOGWARNING)
                        break
                except Exception as e:
                    attempts += 1
                    conn.execute("UPDATE webhook_queue SET attempts = ?, last_error = ? WHERE id = ?", (attempts, str(e), row_id))
                    break
    except Exception as e:
        log(f"Error processing webhook queue: {e}", xbmc.LOGERROR)
    finally:
        _queue_lock.release()

def json_rpc(method, params=None):
    """Executes a JSON-RPC method call on the local Kodi interface."""
    request = {"jsonrpc": "2.0", "method": method, "id": 1}
    if params: request["params"] = params
    response = xbmc.executeJSONRPC(json.dumps(request))
    return json.loads(response)

def _format_kodi_datetime(iso_str):
    """Converts UTC ISO-8601 string to Kodi local datetime format (YYYY-MM-DD HH:MM:SS)."""
    if not iso_str:
        return ""
    try:
        clean_str = iso_str.replace("Z", "+00:00")
        dt = datetime.datetime.fromisoformat(clean_str)
        local_dt = dt.astimezone()
        return local_dt.strftime('%Y-%m-%d %H:%M:%S')
    except Exception:
        return iso_str.replace("T", " ").replace("Z", "")[:19]

class PlayerMonitor(xbmc.Player):
    def __init__(self):
        super().__init__()
        self.reset()
        
    def reset(self):
        self.playing_file = None
        self.start_time = 0
        self.total_time = 0
        self.media_info = {}
        self.last_known_time = 0

    def onPlayBackStarted(self):
        self._handle_playback_start()

    def onAVStarted(self):
        # Audio/video stream is fully initialized and total playback duration is guaranteed available
        self._handle_playback_start()

    def _get_active_video_player_id(self):
        try:
            active_players = json_rpc("Player.GetActivePlayers").get("result", [])
            for ap in active_players:
                if ap.get("type") == "video":
                    return ap.get("playerid", 1)
            if active_players:
                return active_players[0].get("playerid", 1)
        except Exception:
            pass
        return 1

    def _handle_playback_start(self):
        new_file = None
        try:
            new_file = self.getPlayingFile()
        except Exception:
            pass

        # If Kodi switched directly to the next episode/item without calling onPlayBackStopped,
        # reset cached metadata so we never scrobble the previous item twice.
        if new_file and self.playing_file and new_file != self.playing_file:
            self.reset()
        if new_file:
            self.playing_file = new_file

        try:
            t = self.getTotalTime()
            if t > 0:
                self.total_time = t
        except Exception:
            pass

        try:
            cur_time = self.getTime()
            if self.start_time == 0:
                self.start_time = cur_time
            self.last_known_time = cur_time
        except Exception:
            pass
        
        # Avoid redundant JSON-RPC calls if metadata and duration are already properly captured
        if self.media_info and self.total_time > 0:
            return

        try:
            player_id = self._get_active_video_player_id()
            rpc_query = {
                "jsonrpc": "2.0", 
                "method": "Player.GetItem",
                "params": {"playerid": player_id, "properties": ["showtitle", "title", "season", "episode", "tvshowid", "imdbnumber", "uniqueid", "year"]},
                "id": 1
            }
            res = json.loads(xbmc.executeJSONRPC(json.dumps(rpc_query)))
            item = res.get("result", {}).get("item", {})
            media_type = item.get("type", "")
            
            if media_type == 'unknown' or not media_type:
                if int(item.get("season", -1)) > -1:
                    media_type = "episode"
                else:
                    media_type = "movie"
                    
            unique_ids = item.get("uniqueid", {})
            show_unique_ids = {}
            
            tvshowid = item.get('tvshowid', -1)
            if media_type == "episode" and tvshowid != -1:
                show_query = {
                    "jsonrpc": "2.0", "method": "VideoLibrary.GetTVShowDetails",
                    "params": {"tvshowid": int(tvshowid), "properties": ["uniqueid", "imdbnumber", "year"]}, "id": 1
                }
                show_res = json.loads(xbmc.executeJSONRPC(json.dumps(show_query)))
                show_details = show_res.get("result", {}).get("tvshowdetails", {})
                show_unique_ids = show_details.get("uniqueid", {})
                
                if not show_unique_ids and show_details.get("imdbnumber"):
                    f_id = show_details.get("imdbnumber")
                    if str(f_id).startswith("tt"): show_unique_ids["imdb"] = f_id
                    else: show_unique_ids["tmdb"] = f_id
                    
            self.media_info = {
                'media_type': media_type,
                'kodi_id': str(item.get('id', '')),
                'title': item.get('title', ''),
                'imdbnumber': item.get('imdbnumber', ''),
                'unique_ids': unique_ids,
                'show_title': item.get('showtitle', ''),
                'show_year': show_details.get('year') if 'show_details' in locals() else None,
                'season': str(item.get('season', '')),
                'episode': str(item.get('episode', '')),
                'show_id': str(tvshowid),
                'show_unique_ids': show_unique_ids,
                'year': item.get('year')
            }
        except Exception as e:
            log(f"Error reading playback metadata: {e}", xbmc.LOGERROR)
            self.media_info = {}
            
        log(f"Playback started: {self.playing_file} (Duration: {self.total_time}s) [Type: {self.media_info.get('media_type')}]", xbmc.LOGDEBUG)

    def onPlayBackEnded(self):
        self.process_stop(True)

    def onPlayBackStopped(self):
        self.process_stop(False)

    def process_stop(self, ended):
        if not self.playing_file:
            return

        if self.total_time <= 0:
            try:
                self.total_time = self.getTotalTime()
            except Exception:
                pass
            
        # If total duration is unavailable, never assume 100% completion; safely discard
        if self.total_time <= 0:
            log(f"Total duration unavailable ({self.total_time}s). Discarding scrobble.", xbmc.LOGDEBUG)
            self.reset()
            return

        current_time = self.total_time if ended else self.last_known_time
        percent_watched = (current_time / self.total_time) * 100
        start_percent = (self.start_time / self.total_time) * 100

        threshold_str = ADDON.getSetting('watched_percent')
        try:
            threshold = float(threshold_str)
        except Exception:
            threshold = 80.0

        log(f"Playback stopped. Start: {start_percent:.1f}%, End: {percent_watched:.1f}% (Threshold: {threshold}%)", xbmc.LOGDEBUG)

        if percent_watched >= threshold and start_percent < threshold:
            # Copy total_time BEFORE self.reset() wipes it to 0
            media_info_copy = dict(self.media_info)
            playing_file_copy = self.playing_file
            total_time_copy = self.total_time
            threading.Thread(
                target=self._send_webhook_async,
                args=(media_info_copy, playing_file_copy, total_time_copy),
                daemon=True
            ).start()
        else:
            log("Webhook denied. Does not fulfill watched threshold criteria.", xbmc.LOGDEBUG)
            
        self.reset()

    def _send_webhook_async(self, media_info, playing_file, total_time=0):
        payload = None
        try:
            if playing_file:
                path_lower = playing_file.lower()
                if 'plugin.video.youtube' in path_lower or 'plugin.video.tubed' in path_lower:
                    log(f"Ignoring scrobble for YouTube/Tubed stream: {playing_file}", xbmc.LOGDEBUG)
                    return
                
            kodi_id_str = media_info.get('kodi_id', '')
            try: kodi_id_int = int(kodi_id_str)
            except Exception: kodi_id_int = -1
            
            if kodi_id_int <= 0:
                log(f"Ignoring scrobble: file not cataloged in Kodi library (kodi_id={kodi_id_str})", xbmc.LOGDEBUG)
                return
                
            media_type = media_info.get('media_type')
            if not media_type or media_type not in ['movie', 'episode']:
                log(f"Ignoring scrobble: DBTYPE is not movie or episode ('{media_type}')", xbmc.LOGDEBUG)
                return
            
            if media_type == 'movie' and ADDON.getSetting('sync_movies') != 'true':
                log("Ignoring movie: synchronization disabled in settings", xbmc.LOGDEBUG)
                return
            if media_type == 'episode' and ADDON.getSetting('sync_shows') != 'true':
                log("Ignoring episode: synchronization disabled in settings", xbmc.LOGDEBUG)
                return
            
            payload = {
                "event": "media.scrobble",
                "Metadata": {
                    "type": media_type,
                    "title": media_info.get('title'),
                    "kodi_id": media_info.get('kodi_id'),
                    "imdbnumber": media_info.get('imdbnumber'),
                    "unique_ids": media_info.get('unique_ids', {}),
                    "watched_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                }
            }
            if media_info.get('year'):
                payload["Metadata"]["year"] = media_info.get('year')
            
            if total_time and total_time > 0:
                payload["Metadata"]["duration"] = int(total_time)

            if media_type == 'episode':
                payload["Metadata"]["grandparentTitle"] = media_info.get('show_title')
                if media_info.get('show_year'):
                    payload["Metadata"]["show_year"] = media_info.get('show_year')
                payload["Metadata"]["parentIndex"] = media_info.get('season')
                payload["Metadata"]["index"] = media_info.get('episode')
                payload["Metadata"]["kodi_show_id"] = media_info.get('show_id')
                payload["Metadata"]["show_unique_ids"] = media_info.get('show_unique_ids', {})

            base_url = ADDON.getSetting('server_url')
            if not base_url or "/webhook/kodi" not in base_url:
                log("Server URL not configured or invalid. Enqueuing webhook.", xbmc.LOGWARNING)
                enqueue_webhook(payload)
                return
            
            host_url, token = _split_server_url(base_url)
            webhook_url = _api_url(host_url, token, "/webhook/kodi")
            
            log(f"Sending webhook to {webhook_url} -> {json.dumps(payload)}", xbmc.LOGDEBUG)
            
            req = urllib.request.Request(webhook_url, data=json.dumps(payload).encode('utf-8'))
            req.add_header('Content-Type', 'application/json')
            
            with urllib.request.urlopen(req, timeout=10) as response:
                res = response.read()
                log(f"Server response: {res}", xbmc.LOGDEBUG)
                notify("Sincronizado con éxito")
                
        except Exception as e:
            log(f"Error sending webhook: {e}. Enqueuing locally...", xbmc.LOGERROR)
            if payload:
                enqueue_webhook(payload)

class SyncPuller:
    def __init__(self):
        self.kodi_movies = []
        self.kodi_shows = []
        self.movies_by_id = {}
        self.shows_by_id = {}
        self.movies_by_imdb = {}
        self.movies_by_tmdb = {}
        self.movies_by_tvdb = {}
        self.movies_by_title_year = {}
        self.movies_by_title = {}
        self.shows_by_imdb = {}
        self.shows_by_tmdb = {}
        self.shows_by_tvdb = {}
        self.shows_by_title_year = {}
        self.shows_by_title = {}

    def _cargar_catalogo_kodi(self):
        """Pre-indexes local Kodi library into O(1) hash maps for high-performance matching."""
        resp_m = json_rpc("VideoLibrary.GetMovies", {"properties": ["uniqueid", "imdbnumber", "title", "year", "playcount", "lastplayed"]})
        self.kodi_movies = resp_m.get("result", {}).get("movies", [])
        self.movies_by_id = {m["movieid"]: m for m in self.kodi_movies}
        self.movies_by_imdb = {}
        self.movies_by_tmdb = {}
        self.movies_by_tvdb = {}
        self.movies_by_title_year = {}
        self.movies_by_title = {}

        for m in self.kodi_movies:
            mid = m["movieid"]
            u_id = m.get("uniqueid", {})
            imdb = u_id.get("imdb")
            if not imdb and str(m.get("imdbnumber", "")).startswith("tt"):
                imdb = m.get("imdbnumber")
            if imdb:
                self.movies_by_imdb[str(imdb).lower()] = mid
            
            tmdb = u_id.get("tmdb")
            if tmdb:
                self.movies_by_tmdb[str(tmdb)] = mid
            tvdb = u_id.get("tvdb")
            if tvdb:
                self.movies_by_tvdb[str(tvdb)] = mid
            
            title = m.get("title", "").strip().lower()
            year = m.get("year")
            if title:
                if year:
                    try:
                        self.movies_by_title_year[(title, int(year))] = mid
                    except Exception:
                        pass
                if title not in self.movies_by_title:
                    self.movies_by_title[title] = mid

        resp_t = json_rpc("VideoLibrary.GetTVShows", {"properties": ["uniqueid", "imdbnumber", "title", "year"]})
        self.kodi_shows = resp_t.get("result", {}).get("tvshows", [])
        self.shows_by_id = {s["tvshowid"]: s for s in self.kodi_shows}
        self.shows_by_imdb = {}
        self.shows_by_tmdb = {}
        self.shows_by_tvdb = {}
        self.shows_by_title_year = {}
        self.shows_by_title = {}

        for s in self.kodi_shows:
            sid = s["tvshowid"]
            u_id = s.get("uniqueid", {})
            imdb = u_id.get("imdb")
            if not imdb and str(s.get("imdbnumber", "")).startswith("tt"):
                imdb = s.get("imdbnumber")
            if imdb:
                self.shows_by_imdb[str(imdb).lower()] = sid
            
            tmdb = u_id.get("tmdb")
            if tmdb:
                self.shows_by_tmdb[str(tmdb)] = sid
            tvdb = u_id.get("tvdb")
            if tvdb:
                self.shows_by_tvdb[str(tvdb)] = sid
            
            title = s.get("title", "").strip().lower()
            year = s.get("year")
            if title:
                if year:
                    try:
                        self.shows_by_title_year[(title, int(year))] = sid
                    except Exception:
                        pass
                if title not in self.shows_by_title:
                    self.shows_by_title[title] = sid

        log(
            f"[CATALOG] Loaded Kodi library: movies={len(self.kodi_movies)} "
            f"(imdb={len(self.movies_by_imdb)}, tmdb={len(self.movies_by_tmdb)}, tvdb={len(self.movies_by_tvdb)}), "
            f"shows={len(self.kodi_shows)} "
            f"(imdb={len(self.shows_by_imdb)}, tmdb={len(self.shows_by_tmdb)}, tvdb={len(self.shows_by_tvdb)})",
            xbmc.LOGDEBUG
        )

    def _buscar_pelicula(self, server_ids, titulo, year=None):
        """Resolves local Kodi movie ID by exact global IDs first, then by (title, year), then title."""
        if not server_ids:
            server_ids = {}
        if server_ids.get("imdb"):
            val = str(server_ids["imdb"]).lower()
            if val in self.movies_by_imdb:
                return self.movies_by_imdb[val]
        if server_ids.get("tmdb"):
            val = str(server_ids["tmdb"])
            if val in self.movies_by_tmdb:
                return self.movies_by_tmdb[val]
        if server_ids.get("tvdb"):
            val = str(server_ids["tvdb"])
            if val in self.movies_by_tvdb:
                return self.movies_by_tvdb[val]
        
        if titulo:
            t_norm = titulo.strip().lower()
            if year:
                try:
                    y_int = int(year)
                    for dy in (0, -1, 1):
                        if (t_norm, y_int + dy) in self.movies_by_title_year:
                            return self.movies_by_title_year[(t_norm, y_int + dy)]
                except Exception:
                    pass
                return None
            if t_norm in self.movies_by_title:
                return self.movies_by_title[t_norm]
        return None

    def _buscar_serie(self, server_ids, titulo, year=None):
        """Resolves local Kodi TV show ID by exact global IDs first, then by (title, year), then title."""
        if not server_ids:
            server_ids = {}
        if server_ids.get("imdb"):
            val = str(server_ids["imdb"]).lower()
            if val in self.shows_by_imdb:
                return self.shows_by_imdb[val]
        if server_ids.get("tmdb"):
            val = str(server_ids["tmdb"])
            if val in self.shows_by_tmdb:
                return self.shows_by_tmdb[val]
        if server_ids.get("tvdb"):
            val = str(server_ids["tvdb"])
            if val in self.shows_by_tvdb:
                return self.shows_by_tvdb[val]
        
        if titulo:
            t_norm = titulo.strip().lower()
            if year:
                try:
                    y_int = int(year)
                    for dy in (0, -1, 1):
                        if (t_norm, y_int + dy) in self.shows_by_title_year:
                            return self.shows_by_title_year[(t_norm, y_int + dy)]
                except Exception:
                    pass
                return None
            if t_norm in self.shows_by_title:
                return self.shows_by_title[t_norm]
        return None

    def _full_push_sync(self, host_url, token):
        """Pushes full local watched library to SyncPK server on initial addon setup."""
        t0 = time.monotonic()
        log("Starting initial FULL PUSH SYNC. Building bulk payload...", xbmc.LOGINFO)
        payloads = []
        movies_scanned = 0
        movies_watched = 0
        movies_missing_lp = 0
        eps_scanned = 0
        eps_watched = 0
        eps_missing_lp = 0
        
        if ADDON.getSetting('sync_movies') == 'true':
            resp_m = json_rpc("VideoLibrary.GetMovies", {"properties": ["uniqueid", "imdbnumber", "title", "year", "playcount", "lastplayed", "runtime"]})
            all_movies = resp_m.get("result", {}).get("movies", [])
            movies_scanned = len(all_movies)
            for m in all_movies:
                if m.get("playcount", 0) > 0:
                    movies_watched += 1
                    watched_at = ""
                    if m.get("lastplayed"):
                        try:
                            local_dt = datetime.datetime.strptime(m["lastplayed"], '%Y-%m-%d %H:%M:%S')
                            timestamp = time.mktime(local_dt.timetuple())
                            utc_dt = datetime.datetime.fromtimestamp(timestamp, tz=datetime.timezone.utc)
                            watched_at = utc_dt.strftime('%Y-%m-%dT%H:%M:%SZ')
                        except Exception as e:
                            log(f"[PUSH] Failed parsing movie lastplayed '{m.get('lastplayed')}' for '{m.get('title')}': {e}", xbmc.LOGDEBUG)
                    if not watched_at:
                        movies_missing_lp += 1
                    
                    payload = {
                        "event": "media.scrobble",
                        "Metadata": {
                            "type": "movie", "title": m.get("title"), "kodi_id": str(m.get("movieid")),
                            "imdbnumber": m.get("imdbnumber"), "unique_ids": m.get("uniqueid", {})
                        }
                    }
                    if m.get("year"):
                        payload["Metadata"]["year"] = m.get("year")
                    if m.get("runtime"):
                        payload["Metadata"]["duration"] = int(m["runtime"])
                    if watched_at: payload["Metadata"]["watched_at"] = watched_at
                    payloads.append(payload)
                    log(
                        f"[PUSH][MOVIE] '{m.get('title')}' ({m.get('year')}) watched_at={watched_at or 'NONE'} "
                        f"ids={m.get('uniqueid', {})} imdbnumber={m.get('imdbnumber')}",
                        xbmc.LOGDEBUG
                    )

        if ADDON.getSetting('sync_shows') == 'true':
            resp_e = json_rpc("VideoLibrary.GetEpisodes", {"properties": ["uniqueid", "title", "showtitle", "season", "episode", "tvshowid", "playcount", "lastplayed", "runtime"]})
            resp_s = json_rpc("VideoLibrary.GetTVShows", {"properties": ["uniqueid", "imdbnumber", "title", "year"]})
            shows_cache = {s["tvshowid"]: s for s in resp_s.get("result", {}).get("tvshows", [])}
            all_eps = resp_e.get("result", {}).get("episodes", [])
            eps_scanned = len(all_eps)
            
            for ep in all_eps:
                if ep.get("playcount", 0) > 0:
                    eps_watched += 1
                    watched_at = ""
                    if ep.get("lastplayed"):
                        try:
                            local_dt = datetime.datetime.strptime(ep["lastplayed"], '%Y-%m-%d %H:%M:%S')
                            timestamp = time.mktime(local_dt.timetuple())
                            utc_dt = datetime.datetime.fromtimestamp(timestamp, tz=datetime.timezone.utc)
                            watched_at = utc_dt.strftime('%Y-%m-%dT%H:%M:%SZ')
                        except Exception as e:
                            log(f"[PUSH] Failed parsing episode lastplayed '{ep.get('lastplayed')}' for '{ep.get('showtitle')}': {e}", xbmc.LOGDEBUG)
                    if not watched_at:
                        eps_missing_lp += 1
                    
                    tvshowid = ep.get("tvshowid")
                    show_info = shows_cache.get(tvshowid, {})
                    show_uids = dict(show_info.get("uniqueid", {}) or {})
                    if not show_uids and show_info.get("imdbnumber"):
                        f_id = show_info.get("imdbnumber")
                        if str(f_id).startswith("tt"): show_uids["imdb"] = f_id
                        else: show_uids["tmdb"] = f_id
                    
                    payload = {
                        "event": "media.scrobble",
                        "Metadata": {
                            "type": "episode", "title": ep.get("title"), "kodi_id": str(ep.get("episodeid")),
                            "unique_ids": ep.get("uniqueid", {}), "grandparentTitle": ep.get("showtitle"),
                            "parentIndex": str(ep.get("season")), "index": str(ep.get("episode")),
                            "kodi_show_id": str(tvshowid), "show_unique_ids": show_uids
                        }
                    }
                    if show_info.get("year"):
                        payload["Metadata"]["show_year"] = show_info.get("year")
                    if ep.get("runtime"):
                        payload["Metadata"]["duration"] = int(ep["runtime"])
                    if watched_at: payload["Metadata"]["watched_at"] = watched_at
                    payloads.append(payload)
                    log(
                        f"[PUSH][EP] '{ep.get('showtitle')}' S{ep.get('season')}E{ep.get('episode')} "
                        f"watched_at={watched_at or 'NONE'} show_ids={show_uids}",
                        xbmc.LOGDEBUG
                    )

        log(
            f"[PUSH] Library scan summary: movies={movies_watched}/{movies_scanned} watched (no_lastplayed={movies_missing_lp}), "
            f"episodes={eps_watched}/{eps_scanned} watched (no_lastplayed={eps_missing_lp}), total_payloads={len(payloads)}",
            xbmc.LOGINFO
        )
                
        if not payloads:
            log("Full Push completed: No local watched media found in Kodi.", xbmc.LOGINFO)
            return True

        bulk_url = _api_url(host_url, token, "/webhook/kodi/bulk")
        chunk_size = 100
        total_chunks = (len(payloads) + chunk_size - 1) // chunk_size
        all_ok = True
        total_processed = 0
        for i in range(0, len(payloads), chunk_size):
            chunk = payloads[i:i + chunk_size]
            chunk_num = i // chunk_size + 1
            ct0 = time.monotonic()
            try:
                req = urllib.request.Request(bulk_url, data=json.dumps(chunk).encode('utf-8'))
                req.add_header('Content-Type', 'application/json')
                with urllib.request.urlopen(req, timeout=30) as response:
                    res = json.loads(response.read())
                    proc = res.get('processed', 0)
                    total_processed += proc if isinstance(proc, int) else 0
                    log(
                        f"Full Push chunk {chunk_num}/{total_chunks} dispatched ({len(chunk)} items). "
                        f"Processed: {proc} ({time.monotonic() - ct0:.2f}s)",
                        xbmc.LOGINFO
                    )
            except Exception as e:
                all_ok = False
                log(f"Error in Full Push Bulk chunk {chunk_num}/{total_chunks}: {e}", xbmc.LOGERROR)
        log(
            f"[PUSH] Finished: ok={all_ok}, sent={len(payloads)}, server_processed={total_processed}, "
            f"elapsed={time.monotonic() - t0:.2f}s",
            xbmc.LOGINFO
        )
        return all_ok

    def run(self):
        """Runs the synchronization cycle, guarded by a non-blocking execution lock."""
        if not _sync_lock.acquire(blocking=False):
            log("SyncPuller cycle already running. Skipping this iteration.", xbmc.LOGDEBUG)
            return
        try:
            self._run_internal()
        except Exception as e:
            log(f"Fatal error in SyncPuller execution: {e}", xbmc.LOGERROR)
        finally:
            _sync_lock.release()

    def _run_internal(self):
        utc_sync = ADDON.getSetting('last_sync_date')
        base_url = ADDON.getSetting('server_url')
        if not base_url or "/webhook/kodi" not in base_url:
            log("Invalid network configuration. Please configure SyncPK Server URL in addon settings.", xbmc.LOGWARNING)
            notify("Configura la URL de SyncPK")
            return

        host_url, token = _split_server_url(base_url)
        is_first_sync = not utc_sync
        client_id = get_client_id()

        t_pull = time.monotonic()
        url = _api_url(
            host_url, token, "/sync/all-items", 
            client="kodi", client_id=client_id, 
            date_from=utc_sync if utc_sync else None
        )
        log(f"Starting Pull Sync (Initial={is_first_sync}, Client={client_id}, date_from={utc_sync or 'NONE'}). URL: {url}", xbmc.LOGDEBUG)
        
        server_time = None
        try:
            req = urllib.request.Request(url)
            with urllib.request.urlopen(req, timeout=30) as response:
                data = json.loads(response.read())
                server_time = data.get("server_time")
        except Exception as e:
            log(f"Error connecting to server for Pull Sync: {e}", xbmc.LOGERROR)
            return

        srv_movies = data.get("movies", [])
        srv_shows = data.get("shows", [])
        srv_del_movies = data.get("deleted_movies", [])
        srv_del_shows = data.get("deleted_shows", [])
        log(
            f"[PULL] Server returned: movies={len(srv_movies)}, shows={len(srv_shows)}, "
            f"deleted_movies={len(srv_del_movies)}, deleted_shows={len(srv_del_shows)}, server_time={server_time}",
            xbmc.LOGINFO
        )

        self._cargar_catalogo_kodi()
        confirm_ids = []
        episodes_cache = {}
        stats = {
            "m_marked": 0, "m_date_upd": 0, "m_same": 0, "m_miss": 0,
            "e_marked": 0, "e_date_upd": 0, "e_same": 0, "e_miss": 0, "s_miss": 0,
            "d_unwatched": 0, "d_already": 0, "d_miss": 0,
        }
        
        sync_movies = ADDON.getSetting('sync_movies') == 'true'
        sync_shows = ADDON.getSetting('sync_shows') == 'true'

        if sync_movies:
            for m in srv_movies:
                m_obj = m.get("movie", {})
                movieid = self._buscar_pelicula(m_obj.get("ids", {}), m_obj.get("title"), m_obj.get("year"))
                if movieid:
                    local_movie = self.movies_by_id.get(movieid, {})
                    local_playcount = local_movie.get("playcount", 0)
                    watched_at = m.get("watched_at")
                    if local_playcount > 0:
                        if watched_at:
                            new_lp = _format_kodi_datetime(watched_at)
                            if new_lp and new_lp != local_movie.get("lastplayed", ""):
                                resp = json_rpc("VideoLibrary.SetMovieDetails", {"movieid": movieid, "lastplayed": new_lp})
                                if resp.get("result") == "OK":
                                    local_movie["lastplayed"] = new_lp
                                    stats["m_date_upd"] += 1
                                    log(f"Movie lastplayed updated (Pull): {m_obj.get('title')} -> {new_lp}", xbmc.LOGDEBUG)
                                else:
                                    log(f"[PULL][WARN] Failed updating movie lastplayed for '{m_obj.get('title')}': {resp}", xbmc.LOGWARNING)
                            else:
                                stats["m_same"] += 1
                        else:
                            stats["m_same"] += 1
                    else:
                        details = {
                            "movieid": movieid,
                            "playcount": 1,
                            "resume": {"position": 0.0, "total": 0.0}
                        }
                        if watched_at:
                            details["lastplayed"] = _format_kodi_datetime(watched_at)
                        resp = json_rpc("VideoLibrary.SetMovieDetails", details)
                        if resp.get("result") == "OK":
                            local_movie["playcount"] = 1
                            if details.get("lastplayed"):
                                local_movie["lastplayed"] = details["lastplayed"]
                            stats["m_marked"] += 1
                            log(f"Movie marked as watched (Pull): {m_obj.get('title')}")
                        else:
                            log(f"[PULL][WARN] Failed marking movie watched '{m_obj.get('title')}': {resp}", xbmc.LOGWARNING)
                else:
                    stats["m_miss"] += 1
                    log(f"[PULL][SKIP] Movie not in Kodi library: '{m_obj.get('title')}' ({m_obj.get('year')}) ids={m_obj.get('ids', {})}", xbmc.LOGDEBUG)
                    
        if sync_shows:
            for s in srv_shows:
                s_obj = s.get("show", {})
                titulo = s_obj.get("title")
                s_year = s_obj.get("year")
                s_ids = s_obj.get("ids", {})
                cached_tvshowid = self._buscar_serie(s_ids, titulo, s_year)
                if not cached_tvshowid:
                    stats["s_miss"] += 1
                    log(f"[PULL][SKIP] Show not in Kodi library: '{titulo}' ({s_year}) ids={s_ids}", xbmc.LOGDEBUG)
                    continue
                for season in s.get("seasons", []):
                    s_num = season.get("number")
                    for ep in season.get("episodes", []):
                        cache_key = (cached_tvshowid, s_num)
                        if cache_key not in episodes_cache:
                            ep_resp = json_rpc("VideoLibrary.GetEpisodes", {
                                "tvshowid": cached_tvshowid,
                                "season": s_num,
                                "properties": ["season", "episode", "playcount", "lastplayed"]
                            })
                            episodes_cache[cache_key] = ep_resp.get("result", {}).get("episodes", [])
                        
                        ep_matched = False
                        for kodi_ep in episodes_cache[cache_key]:
                            if kodi_ep.get("season") == s_num and kodi_ep.get("episode") == ep.get("number"):
                                ep_matched = True
                                watched_at = ep.get("watched_at")
                                if kodi_ep.get("playcount", 0) > 0:
                                    if watched_at:
                                        new_lp = _format_kodi_datetime(watched_at)
                                        if new_lp and new_lp != kodi_ep.get("lastplayed", ""):
                                            resp = json_rpc("VideoLibrary.SetEpisodeDetails", {"episodeid": kodi_ep["episodeid"], "lastplayed": new_lp})
                                            if resp.get("result") == "OK":
                                                kodi_ep["lastplayed"] = new_lp
                                                stats["e_date_upd"] += 1
                                                log(f"Episode lastplayed updated (Pull): {titulo} S{s_num:02d}E{ep.get('number', 0):02d} -> {new_lp}", xbmc.LOGDEBUG)
                                            else:
                                                log(f"[PULL][WARN] Failed updating episode lastplayed {titulo} S{s_num}E{ep.get('number')}: {resp}", xbmc.LOGWARNING)
                                        else:
                                            stats["e_same"] += 1
                                    else:
                                        stats["e_same"] += 1
                                else:
                                    details = {
                                        "episodeid": kodi_ep["episodeid"],
                                        "playcount": 1,
                                        "resume": {"position": 0.0, "total": 0.0}
                                    }
                                    if watched_at:
                                        details["lastplayed"] = _format_kodi_datetime(watched_at)
                                    resp = json_rpc("VideoLibrary.SetEpisodeDetails", details)
                                    if resp.get("result") == "OK":
                                        kodi_ep["playcount"] = 1
                                        if details.get("lastplayed"):
                                            kodi_ep["lastplayed"] = details["lastplayed"]
                                        stats["e_marked"] += 1
                                        log(f"Episode marked as watched (Pull): {titulo} S{s_num:02d}E{ep.get('number', 0):02d}")
                                    else:
                                        log(f"[PULL][WARN] Failed marking episode watched {titulo} S{s_num}E{ep.get('number')}: {resp}", xbmc.LOGWARNING)
                                break
                        if not ep_matched:
                            stats["e_miss"] += 1
                            log(f"[PULL][SKIP] Episode not in Kodi library: '{titulo}' S{s_num}E{ep.get('number')}", xbmc.LOGDEBUG)

        if sync_movies:
            for m in srv_del_movies:
                movieid = self._buscar_pelicula({"tmdb": m.get("tmdb_id")}, m.get("title"), m.get("year"))
                if movieid:
                    local_movie = self.movies_by_id.get(movieid, {})
                    if local_movie.get("playcount", 0) > 0:
                        _suppress_unwatch("movie", movieid)
                        resp = json_rpc("VideoLibrary.SetMovieDetails", {"movieid": movieid, "playcount": 0})
                        if resp.get("result") == "OK":
                            local_movie["playcount"] = 0
                            confirm_ids.append(m.get("id"))
                            stats["d_unwatched"] += 1
                            log(f"Movie unmarked as watched (Pull - Deleted): {m.get('title')}")
                    else:
                        confirm_ids.append(m.get("id"))
                        stats["d_already"] += 1
                else:
                    stats["d_miss"] += 1
                    log(f"[PULL][SKIP] Deleted movie not in Kodi: '{m.get('title')}' tmdb={m.get('tmdb_id')}", xbmc.LOGDEBUG)

        if sync_shows:
            for s in srv_del_shows:
                titulo = s.get("show_title")
                s_num = s.get("season")
                ep_num = s.get("episode")
                tvshowid = self._buscar_serie({"tmdb": s.get("show_tmdb_id")}, titulo, s.get("year"))
                if tvshowid:
                    cache_key = (tvshowid, s_num)
                    if cache_key not in episodes_cache:
                        ep_resp = json_rpc("VideoLibrary.GetEpisodes", {
                            "tvshowid": tvshowid,
                            "season": s_num,
                            "properties": ["season", "episode", "playcount", "lastplayed"]
                        })
                        episodes_cache[cache_key] = ep_resp.get("result", {}).get("episodes", [])
                    
                    del_matched = False
                    for kodi_ep in episodes_cache[cache_key]:
                        if kodi_ep.get("season") == s_num and kodi_ep.get("episode") == ep_num:
                            del_matched = True
                            if kodi_ep.get("playcount", 0) > 0:
                                _suppress_unwatch("episode", kodi_ep["episodeid"])
                                if json_rpc("VideoLibrary.SetEpisodeDetails", {"episodeid": kodi_ep["episodeid"], "playcount": 0}).get("result") == "OK":
                                    kodi_ep["playcount"] = 0
                                    confirm_ids.append(s.get("id"))
                                    stats["d_unwatched"] += 1
                                    log(f"Episode unmarked as watched (Pull - Deleted): {titulo} S{s_num}E{ep_num}")
                            else:
                                confirm_ids.append(s.get("id"))
                                stats["d_already"] += 1
                            break
                    if not del_matched:
                        stats["d_miss"] += 1
                else:
                    stats["d_miss"] += 1
                    log(f"[PULL][SKIP] Deleted episode show not in Kodi: '{titulo}' S{s_num}E{ep_num}", xbmc.LOGDEBUG)

        log(
            f"[PULL] Summary ({time.monotonic() - t_pull:.2f}s): "
            f"movies(marked={stats['m_marked']}, date_upd={stats['m_date_upd']}, same={stats['m_same']}, not_in_kodi={stats['m_miss']}), "
            f"episodes(marked={stats['e_marked']}, date_upd={stats['e_date_upd']}, same={stats['e_same']}, not_in_kodi={stats['e_miss']}, shows_not_in_kodi={stats['s_miss']}), "
            f"deletes(unwatched={stats['d_unwatched']}, already={stats['d_already']}, not_in_kodi={stats['d_miss']}, acks={len(confirm_ids)})",
            xbmc.LOGINFO
        )

        if confirm_ids:
            try:
                confirm_url = _api_url(host_url, token, "/sync/confirm-kodi")
                confirm_payload = {
                    "client_id": client_id,
                    "ids": confirm_ids
                }
                req = urllib.request.Request(confirm_url, data=json.dumps(confirm_payload).encode('utf-8'))
                req.add_header('Content-Type', 'application/json')
                with urllib.request.urlopen(req, timeout=10) as response:
                    log(f"[PULL] Confirmed {len(confirm_ids)} deletion ACKs (HTTP {getattr(response, 'status', 200)})", xbmc.LOGDEBUG)
            except Exception as e:
                log(f"Error confirming synchronization ACKs: {e}", xbmc.LOGERROR)
                
        if is_first_sync:
            push_ok = self._full_push_sync(host_url, token)
            if not push_ok:
                log("Initial push had chunk errors. Retaining last_sync_date for retry on next boot.", xbmc.LOGWARNING)
                return
                
        if server_time:
            try:
                clean_time = server_time.replace("Z", "+00:00")
                dt = datetime.datetime.fromisoformat(clean_time)
                # Apply 5-minute clock drift margin to avoid race conditions with server timestamp
                adjusted_dt = dt - datetime.timedelta(minutes=5)
                saved_time = adjusted_dt.strftime('%Y-%m-%dT%H:%M:%SZ')
            except Exception:
                saved_time = server_time
            ADDON.setSetting('last_sync_date', saved_time)
            log(f"Synchronization completed. Saved server timestamp: {saved_time}")
        else:
            log("Synchronization completed but server_time was not returned. Retaining previous timestamp.", xbmc.LOGWARNING)

class SyncPKMonitor(xbmc.Monitor):
    def onSettingsChanged(self):
        global ADDON
        ADDON = xbmcaddon.Addon()
        debug_on = ADDON.getSetting('debug_log') == 'true'
        log(f"Addon settings reloaded (debug_log={debug_on}).", xbmc.LOGINFO if debug_on else xbmc.LOGDEBUG)
        if debug_on:
            log(f"Debug log file path: {get_debug_log_path()}", xbmc.LOGINFO)

    def onNotification(self, sender, method, data):
        if method == "VideoLibrary.OnUpdate":
            try:
                data_dict = json.loads(data) if isinstance(data, str) else (data or {})
                item = data_dict.get("item", {})
                item_type = item.get("type")
                item_id = item.get("id")
                playcount = data_dict.get("playcount")
                if playcount == 0 and item_id and item_type in ["movie", "episode"]:
                    if _is_unwatch_suppressed(item_type, item_id):
                        log(f"Ignoring self-triggered unwatch notification for {item_type} #{item_id}", xbmc.LOGDEBUG)
                        return
                    threading.Thread(target=self._handle_unwatch, args=(item_type, item_id), daemon=True).start()
            except Exception as e:
                log(f"Error handling OnUpdate notification: {e}", xbmc.LOGDEBUG)

    def _handle_unwatch(self, item_type, item_id):
        payload = None
        try:
            if item_type == "movie" and ADDON.getSetting('sync_movies') != 'true':
                return
            if item_type == "episode" and ADDON.getSetting('sync_shows') != 'true':
                return

            meta = {}
            if item_type == "movie":
                res = json_rpc("VideoLibrary.GetMovieDetails", {"movieid": item_id, "properties": ["uniqueid", "imdbnumber", "title", "year"]})
                details = res.get("result", {}).get("moviedetails", {})
                meta = {
                    "type": "movie",
                    "kodi_id": str(item_id),
                    "title": details.get("title"),
                    "year": details.get("year"),
                    "imdbnumber": details.get("imdbnumber"),
                    "unique_ids": details.get("uniqueid", {})
                }
            elif item_type == "episode":
                res = json_rpc("VideoLibrary.GetEpisodeDetails", {"episodeid": item_id, "properties": ["uniqueid", "imdbnumber", "title", "season", "episode", "tvshowid"]})
                details = res.get("result", {}).get("episodedetails", {})
                tvshowid = details.get("tvshowid", -1)
                show_details = {}
                if tvshowid != -1:
                    s_res = json_rpc("VideoLibrary.GetTVShowDetails", {"tvshowid": tvshowid, "properties": ["uniqueid", "imdbnumber", "title", "year"]})
                    show_details = s_res.get("result", {}).get("tvshowdetails", {})
                show_uids = dict(show_details.get("uniqueid", {}) or {})
                if not show_uids and show_details.get("imdbnumber"):
                    f_id = str(show_details.get("imdbnumber"))
                    if f_id.startswith("tt"): show_uids["imdb"] = f_id
                    else: show_uids["tmdb"] = f_id
                meta = {
                    "type": "episode",
                    "kodi_id": str(item_id),
                    "kodi_show_id": str(tvshowid),
                    "title": details.get("title"),
                    "parentIndex": details.get("season"),
                    "index": details.get("episode"),
                    "season": details.get("season"),
                    "episode": details.get("episode"),
                    "grandparentTitle": show_details.get("title"),
                    "show_year": show_details.get("year"),
                    "unique_ids": details.get("uniqueid", {}),
                    "show_unique_ids": show_uids
                }

            payload = {"event": "media.unscrobble", "Metadata": meta}
            base_url = ADDON.getSetting('server_url')
            if not base_url or "/webhook/kodi" not in base_url:
                enqueue_webhook(payload, endpoint="/webhook/kodi/unwatch")
                return
            host_url, token = _split_server_url(base_url)
            unwatch_url = _api_url(host_url, token, "/webhook/kodi/unwatch")
            req = urllib.request.Request(unwatch_url, data=json.dumps(payload).encode('utf-8'))
            req.add_header('Content-Type', 'application/json')
            with urllib.request.urlopen(req, timeout=10) as response:
                log(f"Unscrobble webhook sent for {item_type} #{item_id}: {response.status}", xbmc.LOGINFO)
        except Exception as e:
            log(f"Error sending unwatch webhook: {e}. Enqueuing locally...", xbmc.LOGERROR)
            if payload:
                enqueue_webhook(payload, endpoint="/webhook/kodi/unwatch")

if __name__ == '__main__':
    debug_on = ADDON.getSetting('debug_log') == 'true'
    log(
        f"SyncPK service started (client_id={get_client_id()}, debug_log={debug_on}, "
        f"sync_on_startup={ADDON.getSetting('sync_on_startup')}, sync_interval={ADDON.getSetting('sync_interval')}, "
        f"sync_movies={ADDON.getSetting('sync_movies')}, sync_shows={ADDON.getSetting('sync_shows')})"
    )
    if debug_on:
        log(f"Debug log file path: {get_debug_log_path()}", xbmc.LOGINFO)
    player = PlayerMonitor()
    monitor = SyncPKMonitor()
    
    sync_on_startup = ADDON.getSetting('sync_on_startup') == 'true'
        
    puller = SyncPuller()
    if sync_on_startup:
        threading.Thread(target=puller.run, daemon=True).start()
        
    ticks = 0
    while not monitor.abortRequested():
        if monitor.waitForAbort(1):
            break
            
        try:
            sync_interval = int(ADDON.getSetting('sync_interval'))
        except Exception:
            sync_interval = 15
            
        ticks += 1
        
        if player.isPlayingVideo():
            try:
                player.last_known_time = player.getTime()
            except Exception:
                pass

        if ticks % 60 == 0:
            threading.Thread(target=process_queue, daemon=True).start()
            
        if sync_interval > 0 and ticks >= (sync_interval * 60):
            threading.Thread(target=puller.run, daemon=True).start()
            ticks = 0
            
    log("SyncPK service stopped")
