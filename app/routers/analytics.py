"""Analytics, insights, notes, search, settings, export/import endpoints."""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException

from .. import db
from ..schemas import NoteIn, NotePatch, SettingsIn
from ..services import analytics as analytics_svc
from ..services import events, insights as insights_svc, rag
from ..services.store import get_setting, set_setting, workspace_id

router = APIRouter(prefix="/api", tags=["data"])


@router.get("/analytics/overview")
def analytics_overview():
    return analytics_svc.overview()


@router.get("/analytics/chart")
def analytics_chart(metric: str, project_id: int | None = None):
    return analytics_svc.chart(metric, project_id)


@router.get("/insights")
def get_insights(force: bool = False):
    return insights_svc.run(trigger="manual" if force else "auto", force=force)


@router.get("/events")
def get_events(limit: int = 100, entity: str | None = None):
    return events.recent(min(limit, 500), entity)


# --- Notes / Knowledge ---
@router.get("/notes")
def list_notes(q: str | None = None, project_id: int | None = None, kind: str | None = None):
    sql = "SELECT * FROM notes WHERE 1=1"
    params: list = []
    if q:
        sql += " AND (title LIKE ? OR content LIKE ? OR tags LIKE ?)"
        params += [f"%{q}%", f"%{q}%", f"%{q}%"]
    if project_id:
        sql += " AND project_id=?"
        params.append(project_id)
    if kind:
        sql += " AND kind=?"
        params.append(kind)
    sql += " ORDER BY updated_at DESC"
    rows = db.query(sql, params)
    for r in rows:
        r["tags"] = db.loads(r["tags"], [])
    return rows


def _schedule_index(note_id: int) -> None:
    """Best-effort background indexing (chunks + embeddings when Ollama is available)."""
    try:
        asyncio.get_running_loop().create_task(rag.index_note(note_id))
    except RuntimeError:
        pass


@router.post("/notes", status_code=201)
async def create_note(body: NoteIn):
    t = db.now()
    nid = db.execute(
        "INSERT INTO notes(workspace_id, project_id, title, content, kind, url, tags, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (workspace_id(), body.project_id, body.title, body.content, body.kind, body.url, db.dumps(body.tags), t, t),
    )
    events.log("note.created", "note", nid, f"Note created: {body.title}")
    _schedule_index(nid)
    row = db.query_one("SELECT * FROM notes WHERE id=?", (nid,))
    row["tags"] = db.loads(row["tags"], [])
    return row


@router.patch("/notes/{nid}")
async def update_note(nid: int, body: NotePatch):
    if not db.query_one("SELECT id FROM notes WHERE id=?", (nid,)):
        raise HTTPException(404, "Note not found")
    data = body.model_dump(exclude_unset=True)
    if "tags" in data:
        data["tags"] = db.dumps(data["tags"])
    if data:
        sets = ", ".join(f"{k}=?" for k in data)
        db.execute(f"UPDATE notes SET {sets}, updated_at=? WHERE id=?", (*data.values(), db.now(), nid))
        if "title" in data or "content" in data:
            _schedule_index(nid)
    row = db.query_one("SELECT * FROM notes WHERE id=?", (nid,))
    row["tags"] = db.loads(row["tags"], [])
    return row


@router.delete("/notes/{nid}")
def delete_note(nid: int):
    db.execute("DELETE FROM notes WHERE id=?", (nid,))
    return {"ok": True}


# --- Global search ---
@router.get("/search")
def global_search(q: str):
    like = f"%{q}%"
    return {
        "projects": db.query("SELECT id, name, status FROM projects WHERE name LIKE ? OR description LIKE ? LIMIT 10", (like, like)),
        "tasks": db.query("SELECT id, title, status, project_id FROM tasks WHERE title LIKE ? OR description LIKE ? LIMIT 15", (like, like)),
        "notes": db.query("SELECT id, title, kind FROM notes WHERE title LIKE ? OR content LIKE ? LIMIT 15", (like, like)),
    }


# --- Settings ---
SETTING_KEYS = {"ollama_url", "model", "temperature", "num_ctx", "monitoring_enabled", "embed_model"}


@router.get("/settings")
def read_settings():
    out = {}
    for k in SETTING_KEYS:
        out[k] = get_setting(k)
    out["temperature"] = float(out["temperature"] or 0.3)
    out["num_ctx"] = int(out["num_ctx"] or 8192)
    out["monitoring_enabled"] = (out["monitoring_enabled"] or "true") == "true"
    out["embed_model"] = out.get("embed_model") or ""
    return out


@router.put("/settings")
def write_settings(body: SettingsIn):
    data = body.model_dump(exclude_unset=True)
    for k, v in data.items():
        if k not in SETTING_KEYS or v is None:
            continue
        if isinstance(v, bool):
            v = "true" if v else "false"
        set_setting(k, str(v))
    events.log("settings.updated", "settings", "", f"Settings changed: {', '.join(data.keys())}")
    return read_settings()


# --- Export / import ---
@router.get("/export")
def export_all():
    tables = ["workspaces", "boards", "projects", "objectives", "milestones", "tasks", "task_dependencies",
              "risks", "canvas_nodes", "canvas_edges", "notes", "settings"]
    dump = {"format": "omniview-backup", "version": 1, "exported_at": db.now()}
    for t in tables:
        dump[t] = db.query(f"SELECT * FROM {t}")
    return dump


@router.post("/import")
def import_all(payload: dict):
    if payload.get("format") != "omniview-backup":
        raise HTTPException(400, "Unsupported backup format")
    tables = ["workspaces", "boards", "projects", "objectives", "milestones", "tasks", "task_dependencies",
              "risks", "canvas_nodes", "canvas_edges", "notes", "settings"]
    with db.tx() as conn:
        conn.execute("PRAGMA foreign_keys=OFF")
        for t in reversed(tables):
            conn.execute(f"DELETE FROM {t}")
        for t in tables:
            rows = payload.get(t) or []
            for r in rows:
                cols = list(r.keys())
                conn.execute(
                    f"INSERT INTO {t}({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})",
                    [r[c] for c in cols],
                )
        conn.execute("PRAGMA foreign_keys=ON")
    events.log("data.imported", "system", "", "Backup restored")
    return {"ok": True}
