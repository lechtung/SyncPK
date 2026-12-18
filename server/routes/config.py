import asyncio
import ctypes
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import string
import time
import urllib.request
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel

import auth
import config
import metadata

router = APIRouter()


class LoginRequest(BaseModel):
    password: str


class ConfigPayload(BaseModel):
    plex_url: str
    plex_token: str
    tmdb_api_key: str
    omdb_api_key: Optional[str] = ""
    mdblist_api_key: Optional[str] = ""
    sync_language: str
    dashboard_language: str
    plex_client_id: str
    debug_mode: Optional[bool] = False
    auto_update: Optional[bool] = True
    notify_updates: Optional[bool] = True
    master_password: Optional[str] = None
    force_rescan: Optional[bool] = False
    clear_cache: Optional[bool] = False
    poster_pref: Optional[str] = "show"
    fanart_pref: Optional[str] = "episode"
    poster_quality: Optional[str] = "w185"
    fanart_quality: Optional[str] = "w300"
    ui_poster_w: Optional[str] = "108"
    ui_poster_h: Optional[str] = "225"
    ui_fanart_w: Optional[str] = "288"
    ui_fanart_h: Optional[str] = "168"
    ui_grid_gap: Optional[str] = "15"
    ui_card_radius: Optional[str] = "8"
    ui_bg_color: Optional[str] = "#0d1117"
    ui_glass_bg: Optional[str] = "rgba(22,27,34,0.7)"
    ui_glass_border: Optional[str] = "rgba(255,255,255,0.1)"
    ui_edit_bg: Optional[str] = "rgba(22,27,34,0.85)"
    ui_combo_bg: Optional[str] = "rgba(13,17,23,0.95)"
    ui_panel_bg: Optional[str] = "rgba(255,255,255,0.03)"
    ui_accent_primary: Optional[str] = "#58a6ff"
    ui_accent_hover: Optional[str] = "#3182ce"
    ui_accent_dark: Optional[str] = "#2568a8"
    ui_danger: Optional[str] = "#f85149"
    ui_glass_blur: Optional[str] = "10"
    ui_font: Optional[str] = "inter"
    ui_text_primary: Optional[str] = "#c9d1d9"
    ui_text_secondary: Optional[str] = "#8b949e"
    ui_show_duration: Optional[bool] = True
    ui_show_watch_time: Optional[bool] = True
    ui_show_title: Optional[bool] = True
    ui_show_daily_duration: Optional[bool] = True
    fanart_mask_opacity: Optional[str] = "0.3"


class UpdateIgnoreRequest(BaseModel):
    ignore_version: Optional[str] = None
    never_notify: Optional[bool] = False


@router.post("/api/login")
def login(req: LoginRequest, request: Request):
    client_ip = auth.get_client_ip(request)
    auth._check_login_rate_limit(client_ip)

    if not config.WEB_HASH:
        return {"success": True, "token": "Basic no-auth"}

    if config.WEB_SALT:
        pwd_hash = hashlib.scrypt(
            req.password.encode(),
            salt=config.WEB_SALT.encode(),
            n=16384,
            r=8,
            p=1,
        ).hex()
    else:
        pwd_hash = hashlib.sha256((req.password + config.SALT).encode()).hexdigest()

    if hmac.compare_digest(pwd_hash, config.WEB_HASH):
        auth._login_failures.pop(client_ip, None)
        res = JSONResponse(content={"success": True})
        res.set_cookie(
            key="syncpk_session",
            value=auth.make_session_cookie(),
            httponly=True,
            samesite="lax",
            secure=auth.request_is_https(request),
            max_age=86400 * 30,
        )
        return res

    auth._login_failures.setdefault(client_ip, []).append(time.time())
    raise HTTPException(status_code=401, detail="Invalid password")


@router.post("/api/logout")
def logout_endpoint(response: Response):
    response.delete_cookie("syncpk_session")
    return {"status": "success"}


@router.get("/api/ui_config")
def get_ui_config():
    return {
        "app_version": config.get_app_version(),
        "fanart_mask_opacity": os.getenv("FANART_MASK_OPACITY", "0.3"),
        "dashboard_language": os.getenv("DASHBOARD_LANGUAGE", "auto"),
        "ui_poster_w": os.getenv("UI_POSTER_W", "108"),
        "ui_poster_h": os.getenv("UI_POSTER_H", "225"),
        "ui_fanart_w": os.getenv("UI_FANART_W", "288"),
        "ui_fanart_h": os.getenv("UI_FANART_H", "168"),
        "ui_grid_gap": os.getenv("UI_GRID_GAP", "15"),
        "ui_card_radius": os.getenv("UI_CARD_RADIUS", "8"),
        "ui_bg_color": os.getenv("UI_BG_COLOR", "#0d1117"),
        "ui_glass_bg": os.getenv("UI_GLASS_BG", "rgba(22,27,34,0.7)"),
        "ui_glass_border": os.getenv("UI_GLASS_BORDER", "rgba(255,255,255,0.1)"),
        "ui_edit_bg": os.getenv("UI_EDIT_BG", "rgba(22,27,34,0.85)"),
        "ui_combo_bg": os.getenv("UI_COMBO_BG", "rgba(13,17,23,0.95)"),
        "ui_panel_bg": os.getenv("UI_PANEL_BG", "rgba(255,255,255,0.03)"),
        "ui_accent_primary": os.getenv("UI_ACCENT_PRIMARY", "#58a6ff"),
        "ui_accent_hover": os.getenv("UI_ACCENT_HOVER", "#3182ce"),
        "ui_accent_dark": os.getenv("UI_ACCENT_DARK", "#2568a8"),
        "ui_danger": os.getenv("UI_DANGER", "#f85149"),
        "ui_glass_blur": os.getenv("UI_GLASS_BLUR", "10"),
        "ui_font": os.getenv("UI_FONT", "inter"),
        "ui_text_primary": os.getenv("UI_TEXT_PRIMARY", "#c9d1d9"),
        "ui_text_secondary": os.getenv("UI_TEXT_SECONDARY", "#8b949e"),
        "ui_show_duration": os.getenv("UI_SHOW_DURATION", "true") == "true",
        "ui_show_watch_time": os.getenv("UI_SHOW_WATCH_TIME", "true") == "true",
        "ui_show_title": os.getenv("UI_SHOW_TITLE", "true") == "true",
        "ui_show_daily_duration": os.getenv("UI_SHOW_DAILY_DURATION", "true") == "true",
    }


@router.get("/api/config", dependencies=[Depends(auth.verify_api_key)])
def get_config():
    return {
        "plex_url": config.PLEX_URL,
        "plex_token": config.mask_secret(config.PLEX_TOKEN),
        "tmdb_api_key": config.mask_secret(config.TMDB_API_KEY),
        "omdb_api_key": config.mask_secret(config.OMDB_API_KEY),
        "mdblist_api_key": config.mask_secret(config.MDBLIST_API_KEY),
        "sync_language": os.getenv("SYNC_LANGUAGE", "es"),
        "dashboard_language": os.getenv("DASHBOARD_LANGUAGE", "auto"),
        "plex_client_id": config.PLEX_CLIENT_ID,
        "debug_mode": os.getenv("DEBUG", "false") == "true",
        "auto_update": os.getenv("AUTO_UPDATE", "true") == "true",
        "notify_updates": os.getenv("NOTIFY_UPDATES", "true").lower() == "true",
        "api_token_raw": os.getenv("API_TOKEN_RAW", ""),
        "has_plex_pass": os.getenv("HAS_PLEX_PASS", "false") == "true",
        "poster_pref": os.getenv("POSTER_PREF", "show"),
        "fanart_pref": os.getenv("FANART_PREF", "episode"),
        "poster_quality": os.getenv("POSTER_QUALITY", "w185"),
        "fanart_quality": os.getenv("FANART_QUALITY", "w300"),
        "ui_poster_w": os.getenv("UI_POSTER_W", "108"),
        "ui_poster_h": os.getenv("UI_POSTER_H", "225"),
        "ui_fanart_w": os.getenv("UI_FANART_W", "288"),
        "ui_fanart_h": os.getenv("UI_FANART_H", "168"),
        "ui_grid_gap": os.getenv("UI_GRID_GAP", "15"),
        "ui_card_radius": os.getenv("UI_CARD_RADIUS", "8"),
        "ui_bg_color": os.getenv("UI_BG_COLOR", "#0d1117"),
        "ui_glass_bg": os.getenv("UI_GLASS_BG", "rgba(22,27,34,0.7)"),
        "ui_glass_border": os.getenv("UI_GLASS_BORDER", "rgba(255,255,255,0.1)"),
        "ui_edit_bg": os.getenv("UI_EDIT_BG", "rgba(22,27,34,0.85)"),
        "ui_combo_bg": os.getenv("UI_COMBO_BG", "rgba(13,17,23,0.95)"),
        "ui_panel_bg": os.getenv("UI_PANEL_BG", "rgba(255,255,255,0.03)"),
        "ui_accent_primary": os.getenv("UI_ACCENT_PRIMARY", "#58a6ff"),
        "ui_accent_hover": os.getenv("UI_ACCENT_HOVER", "#3182ce"),
        "ui_accent_dark": os.getenv("UI_ACCENT_DARK", "#2568a8"),
        "ui_danger": os.getenv("UI_DANGER", "#f85149"),
        "ui_glass_blur": os.getenv("UI_GLASS_BLUR", "10"),
        "ui_font": os.getenv("UI_FONT", "inter"),
        "ui_text_primary": os.getenv("UI_TEXT_PRIMARY", "#c9d1d9"),
        "ui_text_secondary": os.getenv("UI_TEXT_SECONDARY", "#8b949e"),
        "ui_show_duration": os.getenv("UI_SHOW_DURATION", "true") == "true",
        "ui_show_watch_time": os.getenv("UI_SHOW_WATCH_TIME", "true") == "true",
        "ui_show_title": os.getenv("UI_SHOW_TITLE", "true") == "true",
        "ui_show_daily_duration": os.getenv("UI_SHOW_DAILY_DURATION", "true") == "true",
        "fanart_mask_opacity": os.getenv("FANART_MASK_OPACITY", "0.3"),
    }


def _check_plex_pass_sync(plex_token: str, plex_client_id: str) -> Optional[bool]:
    try:
        req = urllib.request.Request("https://plex.tv/api/v2/user")
        req.add_header("Accept", "application/json")
        req.add_header("User-Agent", "curl/7.68.0")
        req.add_header("X-Plex-Client-Identifier", plex_client_id)
        req.add_header("X-Plex-Token", plex_token)
        with urllib.request.urlopen(req, timeout=5) as response:
            user_data = json.loads(response.read().decode())
            subscription = user_data.get("subscription") or {}
            return subscription.get("active") is True
    except Exception as e:
        print(f"Error checking plex pass: {e}")
        return None


@router.post("/api/config", dependencies=[Depends(auth.verify_api_key)])
async def save_config(payload: ConfigPayload, request: Request):
    try:
        env_path = config.ENV_PATH
        env_vars = {}

        if os.path.exists(env_path):
            with open(env_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        k, v = line.split("=", 1)
                        env_vars[k.strip()] = v.strip().strip('"').strip("'")

        old_plex_token = env_vars.get("PLEX_TOKEN")
        if not re.match(r"^https?://", (payload.plex_url or "").strip()):
            return {"status": "error", "message": "Plex URL must start with http:// or https://"}

        env_vars["PLEX_URL"] = payload.plex_url
        if not config.is_masked_secret(payload.plex_token):
            env_vars["PLEX_TOKEN"] = payload.plex_token
        if not config.is_masked_secret(payload.tmdb_api_key):
            env_vars["TMDB_API_KEY"] = payload.tmdb_api_key
        if not config.is_masked_secret(payload.omdb_api_key):
            env_vars["OMDB_API_KEY"] = payload.omdb_api_key or ""
        if not config.is_masked_secret(payload.mdblist_api_key):
            env_vars["MDBLIST_API_KEY"] = payload.mdblist_api_key or ""
        env_vars["SYNC_LANGUAGE"] = payload.sync_language
        env_vars["DASHBOARD_LANGUAGE"] = payload.dashboard_language
        env_vars["PLEX_CLIENT_ID"] = payload.plex_client_id
        env_vars["DEBUG"] = "true" if payload.debug_mode else "false"
        env_vars["AUTO_UPDATE"] = "true" if payload.auto_update else "false"
        env_vars["NOTIFY_UPDATES"] = "true" if payload.notify_updates else "false"

        has_plex_pass = env_vars.get("HAS_PLEX_PASS", "false").lower() == "true"

        if (
            payload.plex_token
            and payload.plex_client_id
            and not config.is_masked_secret(payload.plex_token)
            and payload.plex_token != old_plex_token
        ):
            checked = await run_in_threadpool(_check_plex_pass_sync, payload.plex_token, payload.plex_client_id)
            if checked is not None:
                env_vars["HAS_PLEX_PASS"] = "true" if checked else "false"
                has_plex_pass = checked
                config.HAS_PLEX_PASS = checked

        if payload.master_password:
            new_web_salt = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(16))

            def _hash_new_pwd():
                return hashlib.scrypt(
                    payload.master_password.encode(), salt=new_web_salt.encode(), n=16384, r=8, p=1
                ).hex()

            new_hash = await run_in_threadpool(_hash_new_pwd)
            env_vars["WEB_SALT"] = new_web_salt
            env_vars["WEB_HASH"] = new_hash

        env_lines = []
        if os.path.exists(env_path):
            with open(env_path, "r", encoding="utf-8") as f:
                env_lines = f.readlines()

        updates = {
            "PLEX_URL": payload.plex_url,
            "HAS_PLEX_PASS": "true" if has_plex_pass else "false",
            "PLEX_ACCOUNT_ID": env_vars.get("PLEX_ACCOUNT_ID", ""),
            "PLEX_TOKEN": env_vars.get("PLEX_TOKEN", payload.plex_token),
            "TMDB_API_KEY": env_vars.get("TMDB_API_KEY", payload.tmdb_api_key),
            "OMDB_API_KEY": env_vars.get("OMDB_API_KEY", payload.omdb_api_key or ""),
            "MDBLIST_API_KEY": env_vars.get("MDBLIST_API_KEY", payload.mdblist_api_key or ""),
            "SYNC_LANGUAGE": payload.sync_language,
            "DASHBOARD_LANGUAGE": payload.dashboard_language,
            "PLEX_CLIENT_ID": payload.plex_client_id,
            "DEBUG": "true" if payload.debug_mode else "false",
            "AUTO_UPDATE": "true" if payload.auto_update else "false",
            "NOTIFY_UPDATES": "true" if payload.notify_updates else "false",
            "POSTER_PREF": payload.poster_pref,
            "FANART_PREF": payload.fanart_pref,
            "POSTER_QUALITY": payload.poster_quality,
            "FANART_QUALITY": payload.fanart_quality,
            "UI_POSTER_W": payload.ui_poster_w,
            "UI_POSTER_H": payload.ui_poster_h,
            "UI_FANART_W": payload.ui_fanart_w,
            "UI_FANART_H": payload.ui_fanart_h,
            "UI_GRID_GAP": payload.ui_grid_gap,
            "UI_CARD_RADIUS": payload.ui_card_radius,
            "UI_BG_COLOR": payload.ui_bg_color,
            "UI_GLASS_BG": payload.ui_glass_bg,
            "UI_GLASS_BORDER": payload.ui_glass_border,
            "UI_EDIT_BG": payload.ui_edit_bg,
            "UI_COMBO_BG": payload.ui_combo_bg,
            "UI_PANEL_BG": payload.ui_panel_bg,
            "UI_ACCENT_PRIMARY": payload.ui_accent_primary,
            "UI_ACCENT_HOVER": payload.ui_accent_hover,
            "UI_ACCENT_DARK": payload.ui_accent_dark,
            "UI_DANGER": payload.ui_danger,
            "UI_GLASS_BLUR": payload.ui_glass_blur,
            "UI_FONT": payload.ui_font,
            "UI_TEXT_PRIMARY": payload.ui_text_primary,
            "UI_TEXT_SECONDARY": payload.ui_text_secondary,
            "UI_SHOW_DURATION": "true" if payload.ui_show_duration else "false",
            "UI_SHOW_WATCH_TIME": "true" if payload.ui_show_watch_time else "false",
            "UI_SHOW_TITLE": "true" if payload.ui_show_title else "false",
            "UI_SHOW_DAILY_DURATION": "true" if payload.ui_show_daily_duration else "false",
            "FANART_MASK_OPACITY": payload.fanart_mask_opacity,
        }
        if payload.master_password:
            updates["WEB_SALT"] = env_vars.get("WEB_SALT", "")
            updates["WEB_HASH"] = env_vars.get("WEB_HASH", "")

        unquoted_keys = {
            "PLEX_URL", "PLEX_TOKEN", "PLEX_CLIENT_ID", "HAS_PLEX_PASS",
            "TMDB_API_KEY", "OMDB_API_KEY", "MDBLIST_API_KEY",
            "SALT", "WEB_SALT", "WEB_HASH", "API_HASH", "API_TOKEN_RAW",
            "AUTO_UPDATE", "NOTIFY_UPDATES", "DEBUG", "FANART_MASK_OPACITY",
            "DELETED_HISTORY_RETENTION_DAYS",
        }

        new_env_lines = []
        updated_keys = set()

        for line in env_lines:
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                new_env_lines.append(line)
                continue

            k = stripped.split("=", 1)[0].strip()
            if k in updates:
                safe_val = str(updates[k]).replace("\n", "").replace("\r", "").strip()
                if not safe_val:
                    new_env_lines.append(f"{k}=\n")
                elif k in unquoted_keys:
                    new_env_lines.append(f"{k}={safe_val}\n")
                else:
                    new_env_lines.append(f'{k}="{safe_val}"\n')
                updated_keys.add(k)
                os.environ[k] = safe_val
            else:
                new_env_lines.append(line)

        for k, v in updates.items():
            if k not in updated_keys:
                safe_val = str(v).replace("\n", "").replace("\r", "").strip()
                if not safe_val:
                    new_env_lines.append(f"{k}=\n")
                elif k in unquoted_keys:
                    new_env_lines.append(f"{k}={safe_val}\n")
                else:
                    new_env_lines.append(f'{k}="{safe_val}"\n')
                os.environ[k] = safe_val

        if os.name == "nt" and os.path.exists(env_path):
            ctypes.windll.kernel32.SetFileAttributesW(env_path, 128)

        with open(env_path, "w", encoding="utf-8") as f:
            f.writelines(new_env_lines)

        if os.name == "nt":
            try:
                ctypes.windll.kernel32.SetFileAttributesW(env_path, 2)
            except Exception:
                pass

        config.reload_settings()

        if payload.force_rescan:
            if payload.clear_cache:
                print("[rescan] Vaciar caché solicitado. Limpiando directorios de imágenes...", flush=True)
                for folder in ["posters", "fanarts"]:
                    folder_path = os.path.join(config.CACHE_PATH, folder)
                    if os.path.exists(folder_path):
                        shutil.rmtree(folder_path, ignore_errors=True)

            config.rescan_status = {"running": True, "done": False}
            _sync_lang = payload.sync_language
            _tmdb_key = config.TMDB_API_KEY
            _is_debug = os.getenv("DEBUG") == "true"
            _poster_pref = payload.poster_pref or "show"
            _fanart_pref = payload.fanart_pref or "episode"

            async def _rescan_task():
                try:
                    await metadata.execute_full_rescan(_sync_lang, _tmdb_key, _poster_pref, _fanart_pref, _is_debug)
                finally:
                    config.rescan_status = {"running": False, "done": True}

            asyncio.create_task(_rescan_task())
            result_body = {"status": "success", "has_plex_pass": has_plex_pass, "rescan_started": True}
        else:
            result_body = {"status": "success", "has_plex_pass": has_plex_pass}

        if payload.master_password:
            res = JSONResponse(content=result_body)
            res.set_cookie(
                key="syncpk_session",
                value=auth.make_session_cookie(),
                httponly=True,
                samesite="lax",
                secure=auth.request_is_https(request),
                max_age=86400 * 30,
            )
            return res
        return result_body
    except Exception as e:
        print(f"Save config failed: {e}")
        return {"status": "error", "message": "Server error while saving configuration."}


@router.post("/api/config/restore", dependencies=[Depends(auth.verify_api_key)])
def restore_config():
    """Reset appearance/behaviour settings to the template defaults but KEEP
    credentials, tokens and hashes (otherwise the server locks the user out)."""
    example_path = os.path.join(config.DATA_DIR, ".env.example")
    if not os.path.exists(example_path):
        example_path = os.path.join(config.BASE_DIR, ".env.example")
    if not os.path.exists(example_path):
        return {"status": "error", "message": "Default configuration template (.env.example) not found."}

    PRESERVE = {
        "PLEX_URL", "PLEX_TOKEN", "PLEX_CLIENT_ID", "HAS_PLEX_PASS", "PLEX_ACCOUNT_ID",
        "TMDB_API_KEY", "OMDB_API_KEY", "MDBLIST_API_KEY",
        "SALT", "WEB_SALT", "WEB_HASH", "API_HASH", "API_TOKEN_RAW",
        "IGNORED_UPDATE_VERSION", "DELETED_HISTORY_RETENTION_DAYS", "TRUST_PROXY",
    }
    current = {}
    if os.path.exists(config.ENV_PATH):
        with open(config.ENV_PATH, "r", encoding="utf-8") as f:
            for line in f:
                s = line.strip()
                if s and not s.startswith("#") and "=" in s:
                    k, v = s.split("=", 1)
                    current[k.strip()] = v

    with open(example_path, "r", encoding="utf-8") as f:
        example_lines = f.readlines()

    new_lines = []
    for line in example_lines:
        s = line.strip()
        if s and not s.startswith("#") and "=" in s:
            k = s.split("=", 1)[0].strip()
            if k in PRESERVE and k in current:
                new_lines.append(f"{k}={current[k]}\n")
                continue
        new_lines.append(line if line.endswith("\n") else line + "\n")

    if os.name == "nt" and os.path.exists(config.ENV_PATH):
        ctypes.windll.kernel32.SetFileAttributesW(config.ENV_PATH, 128)

    tmp_path = config.ENV_PATH + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.writelines(new_lines)
    os.replace(tmp_path, config.ENV_PATH)

    if os.name == "nt":
        ctypes.windll.kernel32.SetFileAttributesW(config.ENV_PATH, 2)
    else:
        try:
            os.chmod(config.ENV_PATH, 0o600)
        except Exception:
            pass

    config.reload_settings()
    return {"status": "success"}


@router.get("/api/rescan/status", dependencies=[Depends(auth.verify_api_key)])
def get_rescan_status():
    return config.rescan_status


@router.get("/api/update/status", dependencies=[Depends(auth.verify_api_key)])
def update_status():
    status_file = os.path.join(config.DATA_DIR, "update_status.json")
    update_available = ""
    if os.path.exists(status_file):
        try:
            with open(status_file, "r", encoding="utf-8") as f:
                data = json.load(f)
                val = data.get("update_available")
                if val and isinstance(val, str):
                    update_available = val.strip().lstrip("vV")
        except Exception:
            pass

    ignored_version = os.getenv("IGNORED_UPDATE_VERSION", "").strip().lstrip("vV")
    notify_updates = os.getenv("NOTIFY_UPDATES", "true").lower() == "true"
    is_docker = os.getenv("SYNC_IS_DOCKER", "false").lower() == "true"

    if update_available and update_available != ignored_version and notify_updates:
        return {"has_update": True, "version": update_available, "is_docker": is_docker}
    return {"has_update": False, "is_docker": is_docker}


@router.post("/api/update/ignore", dependencies=[Depends(auth.verify_api_key)])
def update_ignore(req: UpdateIgnoreRequest):
    env_path = config.ENV_PATH
    env_lines = []
    if os.path.exists(env_path):
        with open(env_path, "r", encoding="utf-8") as f:
            env_lines = f.readlines()

    new_env_lines = []
    for line in env_lines:
        if line.startswith("IGNORED_UPDATE_VERSION="):
            continue
        if line.startswith("NOTIFY_UPDATES="):
            continue
        if line.startswith("UPDATE_AVAILABLE="):
            continue
        new_env_lines.append(line)

    if req.ignore_version:
        new_env_lines.append(f"IGNORED_UPDATE_VERSION={req.ignore_version}\n")
        os.environ["IGNORED_UPDATE_VERSION"] = req.ignore_version

    if req.never_notify:
        new_env_lines.append("NOTIFY_UPDATES=false\n")
        os.environ["NOTIFY_UPDATES"] = "false"
    else:
        new_env_lines.append("NOTIFY_UPDATES=true\n")
        os.environ["NOTIFY_UPDATES"] = "true"

    if os.name == "nt" and os.path.exists(env_path):
        ctypes.windll.kernel32.SetFileAttributesW(env_path, 128)

    tmp_path = env_path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.writelines(new_env_lines)
    os.replace(tmp_path, env_path)
    if os.name == "nt":
        try:
            ctypes.windll.kernel32.SetFileAttributesW(env_path, 2)
        except Exception:
            pass
    else:
        try:
            os.chmod(env_path, 0o600)
        except Exception:
            pass

    status_file = os.path.join(config.DATA_DIR, "update_status.json")
    try:
        with open(status_file, "w", encoding="utf-8") as f:
            json.dump({"update_available": False}, f)
    except Exception:
        pass

    return {"status": "success"}


@router.post("/api/update/trigger", dependencies=[Depends(auth.verify_api_key)])
def update_trigger():
    if os.path.exists("/.dockerenv"):
        return {
            "status": "info",
            "message": "In Docker, updates are performed by downloading the new image (e.g., Watchtower or manual pull).",
        }

    trigger_file = os.path.join(config.DATA_DIR, ".trigger_update")
    try:
        with open(trigger_file, "w", encoding="utf-8") as f:
            f.write("update_requested")
        return {"status": "success", "message": "Update process started in the background."}
    except Exception as e:
        return {"status": "error", "message": f"Error requesting update: {e}"}

