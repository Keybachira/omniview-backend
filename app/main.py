"""OMNIVIEW backend entry point."""
from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from . import db
from .routers import ai, ai_providers, analytics, automations, boards, knowledge, local, projects, tasks
from .services import automations as automation_svc
from .services import watcher
from .services.store import ensure_workspace

FRONTEND_DIST = Path(__file__).resolve().parents[2] / "frontend" / "dist"
AUTOMATION_INTERVAL = int(os.environ.get("OMNIVIEW_AUTOMATION_INTERVAL", "60"))


async def _automation_loop():
    """Periodic check of automation conditions and schedules (no external scheduler needed)."""
    while True:
        try:
            await asyncio.to_thread(automation_svc.run_due)
        except Exception:  # noqa: BLE001 - the loop must survive individual failures
            pass
        await asyncio.sleep(max(10, AUTOMATION_INTERVAL))


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.migrate()
    ensure_workspace()
    # Sprint 3: start filesystem watchers for enabled workspace directories
    try:
        watcher.sync_all()
    except Exception:  # noqa: BLE001 - monitoring must not block startup
        pass
    loop_task = asyncio.create_task(_automation_loop())
    try:
        yield
    finally:
        loop_task.cancel()
        try:
            watcher.stop_all()
        except Exception:  # noqa: BLE001
            pass
        db.close()


app = FastAPI(title="OMNIVIEW API", version="0.4.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173", "http://localhost:8765", "http://127.0.0.1:8765"],
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(projects.router)
app.include_router(tasks.router)
app.include_router(boards.router)
app.include_router(analytics.router)
app.include_router(ai.router)
app.include_router(ai_providers.router)
app.include_router(knowledge.router)
app.include_router(automations.router)
app.include_router(local.router)


@app.get("/api/health")
def health():
    return {"ok": True, "db": str(db.DB_PATH), "version": "0.4.0"}


# Serve the built frontend (single-command production mode)
if FRONTEND_DIST.exists():
    app.mount("/assets", StaticFiles(directory=FRONTEND_DIST / "assets"), name="assets")

    @app.get("/{full_path:path}")
    def spa(full_path: str):
        target = FRONTEND_DIST / full_path
        if full_path and target.is_file():
            return FileResponse(target)
        return FileResponse(FRONTEND_DIST / "index.html")
