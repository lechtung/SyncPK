import hashlib
import hmac
import os
import secrets
import time
from typing import Optional

from fastapi import Cookie, Header, HTTPException, Query, Request

import config


def _load_or_create_session_secret() -> str:
    path = os.path.join(config.DATA_DIR, ".session_secret")
    try:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                val = f.read().strip()
            if len(val) >= 32:
                return val
    except Exception:
        pass
    val = secrets.token_hex(32)
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(val)
        if os.name != "nt":
            os.chmod(path, 0o600)
    except Exception as e:
        print(f"⚠️ Could not persist session secret: {e}")
    return val


SESSION_SECRET = _load_or_create_session_secret()


def make_session_cookie() -> str:
    return hmac.new(SESSION_SECRET.encode(), config.WEB_HASH.encode(), hashlib.sha256).hexdigest()


def is_valid_session(cookie_val: Optional[str]) -> bool:
    if not cookie_val or not config.WEB_HASH:
        return False
    return hmac.compare_digest(cookie_val, make_session_cookie())


_login_failures = {}  # ip -> list of float timestamps
_basic_failures = {}  # ip -> list of float timestamps


def get_client_ip(request: Request) -> str:
    """Client IP. X-Forwarded-For / X-Real-IP are only trusted when TRUST_PROXY=true
    (otherwise anybody can fake them and bypass the login rate limit)."""
    if config.TRUST_PROXY:
        f_ip = request.headers.get("x-forwarded-for")
        if f_ip:
            return f_ip.split(",")[0].strip()
        r_ip = request.headers.get("x-real-ip")
        if r_ip:
            return r_ip.strip()
    return request.client.host if request.client else "unknown"


def request_is_https(request: Request) -> bool:
    if request.url.scheme == "https":
        return True
    return config.TRUST_PROXY and request.headers.get("x-forwarded-proto", "").lower() == "https"


def _check_login_rate_limit(client_ip: str):
    now = time.time()
    recent = [t for t in _login_failures.get(client_ip, []) if now - t < 300]
    if recent:
        _login_failures[client_ip] = recent
    else:
        _login_failures.pop(client_ip, None)
    if len(recent) >= 5:
        raise HTTPException(status_code=429, detail="Demasiados intentos fallidos. Por favor, espere 5 minutos.")


def _check_basic_rate_limit(client_ip: str):
    now = time.time()
    recent = [t for t in _basic_failures.get(client_ip, []) if now - t < 300]
    if recent:
        _basic_failures[client_ip] = recent
    else:
        _basic_failures.pop(client_ip, None)
    if len(recent) >= 20:
        raise HTTPException(status_code=429, detail="Too many failed attempts. Try again in 5 minutes.")


def verify_api_key(
    request: Request = None,
    authorization: str = Header(None),
    syncpk_session: str = Cookie(None),
):
    if not config.WEB_HASH:
        raise HTTPException(status_code=401, detail="Setup incomplete: Password not configured")

    token = None

    # 1. Try reading from Header (for external API clients or Kodi)
    if authorization and authorization.startswith("Basic "):
        token = authorization.replace("Basic ", "").strip()

    # 2. Try reading from Cookie (for web dashboard)
    elif syncpk_session:
        if is_valid_session(syncpk_session):
            return True
        raise HTTPException(status_code=401, detail="Invalid Session Cookie")

    # If header authentication is provided, verify against API_HASH or WEB_HASH (scrypt / SHA-256)
    if token:
        client_ip = get_client_ip(request) if request is not None else "unknown"
        _check_basic_rate_limit(client_ip)
        if config.API_HASH:
            token_sha = hashlib.sha256((token + config.SALT).encode()).hexdigest()
            if hmac.compare_digest(token_sha, config.API_HASH):
                _basic_failures.pop(client_ip, None)
                return True
        if config.WEB_SALT:
            token_hash = hashlib.scrypt(
                token.encode(),
                salt=config.WEB_SALT.encode(),
                n=16384,
                r=8,
                p=1,
            ).hex()
        else:
            token_hash = hashlib.sha256((token + config.SALT).encode()).hexdigest()
        if hmac.compare_digest(token_hash, config.WEB_HASH):
            _basic_failures.pop(client_ip, None)
            return True

        _basic_failures.setdefault(client_ip, []).append(time.time())
    raise HTTPException(status_code=401, detail="Missing or invalid authentication")


def verify_webhook_token(token: Optional[str] = Query(None)):
    if not config.API_HASH:
        raise HTTPException(status_code=401, detail="Webhook security token not configured")

    if not token:
        raise HTTPException(status_code=401, detail="Missing webhook token")

    token_hash = hashlib.sha256((token + config.SALT).encode()).hexdigest()
    if not hmac.compare_digest(token_hash, config.API_HASH):
        raise HTTPException(status_code=401, detail="Invalid API Token")
    return True

