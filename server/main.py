import hashlib
import hmac
import os
import re
import time
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

import auth
import config
import db
import sync
from routes import config as config_routes
from routes import history as history_routes
from routes import setup as setup_routes
from routes import webhooks as webhooks_routes

# Initialize SQLite schema & versioned migrations on import
db.init_db()

STATIC_DIR = os.path.join(config.BASE_DIR, "static")


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    if os.path.exists(config.ENV_PATH):
        sync.start_background_tasks()
    else:
        print("Setup pending: Synchronization tasks paused until installation is complete.")
    yield


app = FastAPI(lifespan=lifespan)


# --- WEBSOCKET ---
@app.websocket("/ws/updates")
async def websocket_endpoint(websocket: WebSocket):
    if config.WEB_HASH:
        session = websocket.cookies.get("syncpk_session")
        if not session or not auth.is_valid_session(session):
            await websocket.close(code=1008)
            return
    await config.manager.connect(websocket)
    try:
        while True:
            msg = await websocket.receive_text()
            if msg == "ping":
                try:
                    await websocket.send_text("pong")
                except Exception:
                    pass
    except WebSocketDisconnect:
        config.manager.disconnect(websocket)


# --- MIDDLEWARES ---
@app.middleware("http")
async def setup_guard(request: Request, call_next):
    path = request.url.path
    if not os.path.exists(config.ENV_PATH):
        if path.startswith("/api/") and not path.startswith("/api/setup") and path != "/api/time":
            return JSONResponse(
                status_code=403,
                content={"error": "SyncPK is not configured yet. Complete the setup wizard first."},
            )
    return await call_next(request)


@app.middleware("http")
async def access_log_middleware(request: Request, call_next):
    start_time = time.time()
    response = await call_next(request)

    path = request.url.path
    if (path.startswith("/js/") and path.endswith(".js")) or path.endswith(".css"):
        response.headers["Cache-Control"] = "no-cache"
    if response.status_code in [200, 304] and (
        path.startswith("/cache/") or path.startswith("/static/") or path.startswith("/js/") or path == "/favicon.ico"
    ):
        return response

    process_time = (time.time() - start_time) * 1000
    client_ip = request.client.host if request.client else "127.0.0.1"
    config.access_logger.info(
        f'{client_ip} - "{request.method} {path} HTTP/1.1" {response.status_code} ({process_time:.2f}ms)'
    )
    return response


# --- INCLUDE ROUTERS ---
app.include_router(webhooks_routes.router)
app.include_router(history_routes.router)
app.include_router(config_routes.router)
app.include_router(setup_routes.router)


# --- SERVE FRONTEND WITH AUTOMATIC CACHE-BUSTING ---
def _serve_versioned_html(target_html: str) -> HTMLResponse:
    file_path = os.path.join(STATIC_DIR, target_html)
    if not os.path.exists(file_path):
        return HTMLResponse(f"{target_html} not found", status_code=404)

    with open(file_path, "r", encoding="utf-8") as f:
        content = f.read()

    app_ver = config.get_app_version()
    # Replace hardcoded ?v=... query strings on local static assets with the live version from .ver
    content = re.sub(
        r'(\b(?:href|src)=["\']/?(?:style|setup|import|app|syncpk)\.(?:css|js|svg))\?v=[^"\']*(["\'])',
        rf"\1?v={app_ver}\2",
        content,
    )

    dashboard_lang = os.getenv("DASHBOARD_LANGUAGE", "auto")
    inject_script = f"<script>window.DASHBOARD_LANG = '{dashboard_lang}'; window.APP_VERSION = '{app_ver}';</script>"
    content = content.replace("<head>", f"<head>\n    {inject_script}", 1)

    return HTMLResponse(
        content=content,
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


@app.get("/")
def serve_index():
    if not os.path.exists(config.ENV_PATH):
        target_html = "setup.html"
    else:
        settings = config.load_settings()
        target_html = "import.html" if not settings.get("last_sync_date") else "dashboard.html"
    return _serve_versioned_html(target_html)


@app.get("/dashboard.html")
def serve_dashboard_html():
    return _serve_versioned_html("dashboard.html")


@app.get("/setup.html")
def serve_setup_html():
    return _serve_versioned_html("setup.html")


@app.get("/import.html")
def serve_import_html():
    return _serve_versioned_html("import.html")


# --- CACHED ARTWORK ENDPOINT ---
os.makedirs(config.CACHE_PATH, exist_ok=True)


@app.get("/cache/{folder}/{filename}")
def get_cached_media(
    folder: str,
    filename: str,
    request: Request,
    token: Optional[str] = Query(None),
):
    if config.WEB_HASH:
        session = request.cookies.get("syncpk_session")
        auth_header = request.headers.get("Authorization")
        is_authed = False
        if session and auth.is_valid_session(session):
            is_authed = True
        elif auth_header and auth_header.startswith("Basic "):
            hdr_token = auth_header.replace("Basic ", "").strip()
            if config.API_HASH and hmac.compare_digest(
                hashlib.sha256((hdr_token + config.SALT).encode()).hexdigest(), config.API_HASH
            ):
                is_authed = True
        elif token:
            if config.API_HASH and hmac.compare_digest(
                hashlib.sha256((token + config.SALT).encode()).hexdigest(), config.API_HASH
            ):
                is_authed = True

        if not is_authed:
            raise HTTPException(status_code=401, detail="Unauthorized")

    if folder not in ("posters", "fanarts"):
        raise HTTPException(status_code=404, detail="Not Found")
    safe_base = os.path.abspath(config.CACHE_PATH)
    safe_target = os.path.abspath(os.path.join(config.CACHE_PATH, folder, filename))
    if os.path.commonpath([safe_base, safe_target]) != safe_base:
        raise HTTPException(status_code=403, detail="Forbidden")
    if not os.path.exists(safe_target) or not os.path.isfile(safe_target):
        raise HTTPException(status_code=404, detail="Not Found")

    return FileResponse(safe_target)


# Mount static files last so API and HTML routes take precedence
os.makedirs(os.path.join(config.DATA_DIR, "static"), exist_ok=True)
app.mount("/", StaticFiles(directory=STATIC_DIR), name="static")
