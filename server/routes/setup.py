import hashlib
import os
import re
import secrets
import string
from typing import Optional
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, Cookie, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel

import auth
import config
import sync

router = APIRouter()


class SetupData(BaseModel):
    plex_url: str
    plex_token: str
    plex_client_id: str
    has_plex_pass: bool
    password: str
    tmdb_api_key: str
    omdb_api_key: Optional[str] = ""
    mdblist_api_key: Optional[str] = ""
    dashboard_language: str = "auto"
    sync_language: str = "en"
    poster_pref: str = "show"
    fanart_pref: str = "episode"
    poster_quality: str = "w185"
    fanart_quality: str = "w300"
    auto_update: bool = True
    debug: bool = False


class TestPlexRequest(BaseModel):
    url: str


class TestTmdbRequest(BaseModel):
    api_key: str


class TestApiKeyRequest(BaseModel):
    api_key: str


@router.post("/api/setup/test-plex")
async def test_plex(
    req: TestPlexRequest,
    request: Request,
    authorization: Optional[str] = Header(None),
    syncpk_session: Optional[str] = Cookie(None),
):
    if os.path.exists(config.ENV_PATH):
        try:
            auth.verify_api_key(request=request, authorization=authorization, syncpk_session=syncpk_session)
        except Exception:
            raise HTTPException(status_code=403, detail="Not authorized")
    try:
        clean_url = req.url.rstrip("/")
        parsed = urlparse(clean_url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return {"success": False, "error": "Invalid URL. Protocol must be http or https"}
        host_lower = parsed.hostname.lower()
        if host_lower in ("169.254.169.254", "metadata.google.internal") or host_lower.startswith("169.254."):
            return {"success": False, "error": "Access to cloud metadata addresses is prohibited"}
        async with httpx.AsyncClient(verify=False, timeout=5.0) as client:
            res = await client.get(f"{clean_url}/identity")
            if res.status_code == 200:
                return {"success": True}
            return {"success": False, "status": res.status_code}
    except Exception as e:
        return {"success": False, "error": config.sanitize_log(str(e))}


@router.post("/api/setup/test-tmdb")
async def test_tmdb(
    req: TestTmdbRequest,
    request: Request,
    authorization: Optional[str] = Header(None),
    syncpk_session: Optional[str] = Cookie(None),
):
    is_configured = os.path.exists(config.ENV_PATH)
    if is_configured:
        try:
            auth.verify_api_key(request=request, authorization=authorization, syncpk_session=syncpk_session)
        except Exception:
            raise HTTPException(status_code=403, detail="Not authorized")
    key = (req.api_key or "").strip()
    if is_configured and config.is_masked_secret(key):
        key = config.TMDB_API_KEY
    if not key:
        return {"success": False, "error": "API Key is required"}
    try:
        url = "https://api.themoviedb.org/3/authentication"
        headers = {"accept": "application/json"}
        if len(key) > 40:
            headers["Authorization"] = f"Bearer {key}"
        else:
            url += f"?api_key={key}"

        async with httpx.AsyncClient(verify=False, timeout=5.0) as client:
            res = await client.get(url, headers=headers)
            if res.status_code == 200:
                return {"success": True}
            return {"success": False, "status": res.status_code}
    except Exception as e:
        return {"success": False, "error": config.sanitize_log(str(e))}


@router.post("/api/setup/test-omdb")
async def test_omdb(
    req: TestApiKeyRequest,
    request: Request,
    authorization: Optional[str] = Header(None),
    syncpk_session: Optional[str] = Cookie(None),
):
    is_configured = os.path.exists(config.ENV_PATH)
    if is_configured:
        try:
            auth.verify_api_key(request=request, authorization=authorization, syncpk_session=syncpk_session)
        except Exception:
            raise HTTPException(status_code=403, detail="Not authorized")
    key = (req.api_key or "").strip()
    if is_configured and config.is_masked_secret(key):
        key = config.OMDB_API_KEY
    if not key:
        return {"success": False, "error": "API Key is required"}
    try:
        async with httpx.AsyncClient(verify=False, timeout=5.0) as client:
            res = await client.get(f"https://www.omdbapi.com/?apikey={key}&i=tt0944947")
            if res.status_code == 200:
                data = res.json()
                if data.get("Response") == "True":
                    return {"success": True}
                return {"success": False, "error": data.get("Error", "Invalid API key!")}
            elif res.status_code == 401:
                return {"success": False, "error": "Invalid API key!"}
            return {"success": False, "status": res.status_code}
    except Exception as e:
        return {"success": False, "error": config.sanitize_log(str(e))}


@router.post("/api/setup/test-mdblist")
async def test_mdblist(
    req: TestApiKeyRequest,
    request: Request,
    authorization: Optional[str] = Header(None),
    syncpk_session: Optional[str] = Cookie(None),
):
    is_configured = os.path.exists(config.ENV_PATH)
    if is_configured:
        try:
            auth.verify_api_key(request=request, authorization=authorization, syncpk_session=syncpk_session)
        except Exception:
            raise HTTPException(status_code=403, detail="Not authorized")
    key = (req.api_key or "").strip()
    if is_configured and config.is_masked_secret(key):
        key = config.MDBLIST_API_KEY
    if not key:
        return {"success": False, "error": "API Key is required"}
    try:
        async with httpx.AsyncClient(verify=False, timeout=5.0) as client:
            res = await client.get(f"https://mdblist.com/api/?apikey={key}&i=tt0944947")
            if res.status_code == 200:
                data = res.json()
                if isinstance(data, dict) and str(data.get("response", "")).lower() == "false":
                    return {"success": False, "error": data.get("error") or data.get("description") or "Invalid API Key"}
                return {"success": True}
            else:
                try:
                    data = res.json()
                    err = data.get("error") or data.get("description") or f"Error {res.status_code}"
                    return {"success": False, "error": err, "status": res.status_code}
                except Exception:
                    return {"success": False, "status": res.status_code}
    except Exception as e:
        return {"success": False, "error": config.sanitize_log(str(e))}


@router.post("/api/setup")
async def process_setup(data: SetupData, request: Request):
    if os.path.exists(config.ENV_PATH):
        return {"error": "La instalación ya ha sido completada previamente."}

    alphabet = string.ascii_letters + string.digits
    salt = "".join(secrets.choice(alphabet) for _ in range(16))
    web_salt = "".join(secrets.choice(alphabet) for _ in range(16))

    def _hash_pwd():
        return hashlib.scrypt(
            data.password.encode("utf-8"),
            salt=web_salt.encode("utf-8"),
            n=16384,
            r=8,
            p=1,
        ).hex()

    web_hash = await run_in_threadpool(_hash_pwd)

    api_token_raw = "".join(secrets.choice(alphabet) for _ in range(32))
    api_token = f"sk_{api_token_raw}"
    api_hash = hashlib.sha256((api_token + salt).encode("utf-8")).hexdigest()

    # Always resolve .env.example from BASE_DIR (independent of cwd)
    example_path = os.path.join(config.BASE_DIR, ".env.example")
    if not os.path.exists(example_path):
        example_path = ".env.example"
    if not os.path.exists(example_path):
        return {"error": "Plantilla .env.example no encontrada en el directorio base."}

    with open(example_path, "r", encoding="utf-8") as f:
        env_content = f.read()

    def _env_safe(v) -> str:
        return str(v if v is not None else "").replace("\r", "").replace("\n", "").replace('"', "").strip()

    if not re.match(r"^https?://", (data.plex_url or "").strip()):
        return {"error": "Plex URL must start with http:// or https://"}

    replacements = {
        "PLEX_URL=": f"PLEX_URL={_env_safe(data.plex_url)}",
        "PLEX_TOKEN=": f"PLEX_TOKEN={_env_safe(data.plex_token)}",
        "HAS_PLEX_PASS=": f"HAS_PLEX_PASS={str(data.has_plex_pass).lower()}",
        "SALT=": f"SALT={salt}",
        "WEB_SALT=": f"WEB_SALT={web_salt}",
        "WEB_HASH=": f"WEB_HASH={web_hash}",
        "API_HASH=": f"API_HASH={api_hash}",
        "TMDB_API_KEY=": f"TMDB_API_KEY={_env_safe(data.tmdb_api_key)}",
        "OMDB_API_KEY=": f"OMDB_API_KEY={_env_safe(data.omdb_api_key)}",
        "MDBLIST_API_KEY=": f"MDBLIST_API_KEY={_env_safe(data.mdblist_api_key)}",
        "SYNC_LANGUAGE=": f'SYNC_LANGUAGE="{_env_safe(data.sync_language)}"',
        "DASHBOARD_LANGUAGE=": f'DASHBOARD_LANGUAGE="{_env_safe(data.dashboard_language)}"',
        "POSTER_PREF=": f'POSTER_PREF="{_env_safe(data.poster_pref)}"',
        "FANART_PREF=": f'FANART_PREF="{_env_safe(data.fanart_pref)}"',
        "POSTER_QUALITY=": f'POSTER_QUALITY="{_env_safe(data.poster_quality)}"',
        "FANART_QUALITY=": f'FANART_QUALITY="{_env_safe(data.fanart_quality)}"',
        "AUTO_UPDATE=": f"AUTO_UPDATE={str(data.auto_update).lower()}",
        "DEBUG=": f"DEBUG={str(data.debug).lower()}",
        "API_TOKEN_RAW=": f"API_TOKEN_RAW={api_token}",
        "PLEX_CLIENT_ID=": f"PLEX_CLIENT_ID={_env_safe(data.plex_client_id)}",
    }

    for key, value in replacements.items():
        env_content = re.sub(rf"^{re.escape(key)}.*", lambda _, v=value: v, env_content, flags=re.MULTILINE)

    try:
        tmp_path = config.ENV_PATH + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write(env_content)
        os.replace(tmp_path, config.ENV_PATH)
        if os.name != "nt":
            os.chmod(config.ENV_PATH, 0o600)
    except Exception as e:
        return {"error": f"Error al escribir en disco: {str(e)}"}

    config.reload_settings()
    sync.start_background_tasks()

    response_data = {
        "status": "success",
        "message": "Configuración guardada correctamente.",
        "api_token": api_token,
    }
    response = JSONResponse(content=response_data)
    response.set_cookie(
        key="syncpk_session",
        value=auth.make_session_cookie(),
        httponly=True,
        samesite="lax",
        secure=auth.request_is_https(request),
        max_age=60 * 60 * 24 * 30,
    )
    return response

