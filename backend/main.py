"""
Industrial Gateway – FastAPI application entry point.

Startup sequence
----------------
1. Initialize SQLite database (create tables if missing).
2. Start DriverManager   – connects enabled protocol drivers.
3. Start TagEngine       – begins async polling loops.
4. Start ForwardEngine   – forwards values to external sinks (if configured).

Shutdown sequence (reverse order):
1. Stop ForwardEngine
2. Stop TagEngine
3. Stop DriverManager
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from api import connections, logs, tags, websocket, opcua_api, forward_api, history_api, system_api, usr_m100_api, auth_api
from core.auth_service import ensure_default_users, get_user_by_token
from core.data_logger import DataLogger
from core.driver_manager import DriverManager
from core.forward_engine import ForwardEngine
from core.tag_engine import TagEngine
from core.opcua_server import OpcUaServerService
from core.usr_m100_service import UsrM100Service
from db.database import init_db

# ---------------------------------------------------------------------------
# Logging configuration
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logging.getLogger("opcua").setLevel(logging.WARNING)
logging.getLogger("snap7").setLevel(logging.WARNING)
logging.getLogger("pymodbus").setLevel(logging.WARNING)
logger = logging.getLogger("gateway")


# ---------------------------------------------------------------------------
# Lifespan (startup / shutdown)
# ---------------------------------------------------------------------------

@asynccontextmanager
async def lifespan(app: FastAPI):
    # --- STARTUP ---
    logger.info("=== Industrial Gateway starting ===")

    # 1. Initialize database & seed default RBAC users
    await init_db()
    await ensure_default_users()
    logger.info("Database initialized")

    # 2. Start DriverManager
    dm = DriverManager()
    await dm.start()

    # 3. Start TagEngine
    engine = TagEngine()
    await engine.start()

    # 4. Start ForwardEngine
    fe = ForwardEngine()
    await fe.start()

    # 5. Start OPC-UA Server
    opc_server = OpcUaServerService()
    await opc_server.start(host="0.0.0.0")

    # 6. Start DataLogger (Historian)
    dl = DataLogger()
    await dl.start()

    # 7. Start USR-M100 Buffer & Control Service
    m100_svc = UsrM100Service()
    await m100_svc.start()

    logger.info("=== Industrial Gateway ready ===")
    yield

    # --- SHUTDOWN ---
    logger.info("=== Industrial Gateway shutting down ===")
    await m100_svc.stop()
    await dl.stop()
    await opc_server.stop()
    await fe.stop()
    await engine.stop()
    await dm.stop()
    logger.info("=== Industrial Gateway stopped ===")


# ---------------------------------------------------------------------------
# Application factory
# ---------------------------------------------------------------------------

app = FastAPI(
    title="Industrial Gateway",
    description="Kepware-like industrial protocol gateway with REST + WebSocket API",
    version="1.0.0",
    docs_url="/api/docs",
    redoc_url="/api/redoc",
    openapi_url="/api/openapi.json",
    lifespan=lifespan,
)

_PUBLIC_API_PATHS = {
    "/api/health",
    "/api/auth/login",
    "/api/auth/login/",
}

_VIEWER_ALLOWED_POST_PATHS = {
    "/api/auth/logout",
    "/api/auth/logout/",
    "/api/auth/change-password",
    "/api/auth/change-password/",
}

_ADMIN_ONLY_GET_EXACT = {
    "/api/system/backup",
    "/api/connections/opc-da/servers",
    "/api/tags/s7/tia-env",
    "/api/auth/users",
}


@app.middleware("http")
async def auth_rbac_middleware(request: Request, call_next):
    path = request.url.path or "/"
    method = request.method.upper()

    if method == "OPTIONS" or not path.startswith("/api/"):
        return await call_next(request)

    if path in _PUBLIC_API_PATHS:
        return await call_next(request)

    auth_header = request.headers.get("authorization") or ""
    token = ""
    if auth_header.lower().startswith("bearer "):
        token = auth_header[7:].strip()
    if not token and method == "GET" and path in {"/api/docs", "/api/redoc", "/api/openapi.json"}:
        token = (request.cookies.get("gw_token") or "").strip()

    user = await get_user_by_token(token)
    if not user:
        return JSONResponse(
            status_code=401,
            content={"detail": "Vui lòng đăng nhập để tiếp tục."},
        )

    request.state.user = user
    request.state.token = token

    if user.get("role") != "admin":
        norm_path = path.rstrip("/") or "/"
        if method in ("POST", "PUT", "PATCH", "DELETE"):
            if not (method == "POST" and path in _VIEWER_ALLOWED_POST_PATHS):
                return JSONResponse(
                    status_code=403,
                    content={"detail": "Chỉ tài khoản Quản trị viên (Admin) mới có quyền cấu hình hoặc điều khiển thiết bị."},
                )
        elif method == "GET":
            is_admin_get = (
                norm_path in _ADMIN_ONLY_GET_EXACT
                or norm_path.startswith("/api/auth/users/")
                or "/opc-da/browse" in norm_path
                or "/opc-da/scan" in norm_path
                or "/opcua/browse" in norm_path
                or "/opcua/scan" in norm_path
            )
            if is_admin_get:
                return JSONResponse(
                    status_code=403,
                    content={"detail": "Chỉ tài khoản Quản trị viên (Admin) mới có quyền truy cập mục này."},
                )

    return await call_next(request)


# CORS – registered after auth_rbac_middleware so CORSMiddleware wraps 401/403 responses cleanly
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",
        "http://127.0.0.1:5173",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

from pathlib import Path

# ---------------------------------------------------------------------------
# Routers & API
# ---------------------------------------------------------------------------

app.include_router(auth_api.router)
app.include_router(connections.router)
app.include_router(tags.router)
app.include_router(logs.router)
app.include_router(websocket.router)   # provides /ws and /api/ws/status
app.include_router(opcua_api.router)
app.include_router(forward_api.router)
app.include_router(history_api.router)
app.include_router(system_api.router)
app.include_router(usr_m100_api.router)


@app.get("/api/health", tags=["health"])
async def health():
    """Simple health-check endpoint."""
    return {"status": "ok", "service": "Industrial Gateway"}


# ---------------------------------------------------------------------------
# Static Web UI (Single Page Application)
# ---------------------------------------------------------------------------
import sys

dist_dir = None
candidate_dirs = [
    getattr(sys, "_MEIPASS", None) and Path(sys._MEIPASS) / "frontend" / "dist",
    Path(sys.executable).parent / "frontend" / "dist",
    Path(sys.executable).parent / "_internal" / "frontend" / "dist",
    Path(__file__).parent.parent / "frontend" / "dist",
]
for d in candidate_dirs:
    if d and Path(d).exists() and (Path(d) / "index.html").exists():
        dist_dir = Path(d)
        break

if dist_dir and (dist_dir / "index.html").exists():
    dist_root = dist_dir.resolve()
    if (dist_dir / "assets").exists():
        app.mount("/assets", StaticFiles(directory=str(dist_dir / "assets")), name="assets")

    @app.get("/{full_path:path}", include_in_schema=False)
    async def serve_spa(full_path: str):
        from fastapi import HTTPException
        if full_path.startswith(("api/", "ws/")) or full_path in ("api", "ws"):
            raise HTTPException(status_code=404, detail="Not found")
        if "\\" in full_path or ".." in Path(full_path).parts:
            raise HTTPException(status_code=404, detail="Not found")
        if full_path:
            try:
                candidate = (dist_root / full_path).resolve()
            except Exception:
                raise HTTPException(status_code=404, detail="Not found")
            if not candidate.is_relative_to(dist_root):
                raise HTTPException(status_code=404, detail="Not found")
            if candidate.is_file():
                return FileResponse(candidate)
        return FileResponse(dist_root / "index.html")
else:
    @app.get("/", tags=["health"])
    async def root_health():
        return {"status": "ok", "service": "Industrial Gateway (Web UI not built)"}


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def _find_available_web_port(host: str = "0.0.0.0", preferred_port: int = 8000, max_tries: int = 20) -> int:
    """Return preferred_port if free, otherwise scan consecutive ports up to preferred_port + max_tries."""
    import socket
    for port in range(preferred_port, preferred_port + max_tries):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind((host, port))
                return port
            except OSError:
                continue
    return preferred_port


if __name__ == "__main__":
    import os
    preferred = int(os.environ.get("GATEWAY_PORT", "8000"))
    selected_port = _find_available_web_port("0.0.0.0", preferred)
    if selected_port != preferred:
        logger.warning(
            "Web UI port %d is already in use. Auto-switching Web UI to http://localhost:%d",
            preferred,
            selected_port,
        )
    else:
        logger.info("Web UI available at http://localhost:%d", selected_port)
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=selected_port,
        log_level="info",
    )
