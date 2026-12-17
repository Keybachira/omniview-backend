"""Projects, objectives, milestones, risks."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException

from .. import db
from ..schemas import MilestoneIn, ObjectiveIn, ProjectIn, ProjectPatch, RiskIn
from ..services import events
from ..services.store import row_project, workspace_id

router = APIRouter(prefix="/api", tags=["projects"])

PROJECT_STATUSES = {"planning", "active", "on_hold", "completed", "archived"}


def _get_project(pid: int) -> dict:
    row = db.query_one("SELECT * FROM projects WHERE id=?", (pid,))
    if not row:
        raise HTTPException(404, "Project not found")
    return row_project(row)


@router.get("/projects")
def list_projects():
    rows = db.query("SELECT * FROM projects ORDER BY CASE priority WHEN 'critical' THEN 0 WHEN 'high' THEN 1 WHEN 'medium' THEN 2 ELSE 3 END, created_at DESC")
    out = []
    for r in rows:
        p = row_project(r)
        stats = db.query_one(
            """SELECT COUNT(*) AS total,
                      SUM(CASE WHEN status='done' THEN 1 ELSE 0 END) AS done,
                      SUM(CASE WHEN status IN ('todo','in_progress','blocked') AND due_date IS NOT NULL AND due_date < date('now') THEN 1 ELSE 0 END) AS overdue
               FROM tasks WHERE project_id=?""",
            (p["id"],),
        )
        p["task_total"] = stats["total"] or 0
        p["task_done"] = stats["done"] or 0
        p["task_overdue"] = stats["overdue"] or 0
        out.append(p)
    return out


@router.post("/projects", status_code=201)
def create_project(body: ProjectIn):
    wsid = workspace_id()
    t = db.now()
    pid = db.execute(
        """INSERT INTO projects(workspace_id, name, description, category, owners, status, priority, start_date, due_date, budget, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        (wsid, body.name, body.description, body.category, db.dumps(body.owners), body.status, body.priority,
         body.start_date, body.due_date, body.budget, t, t),
    )
    db.execute("INSERT INTO boards(workspace_id, name, project_id, created_at, updated_at) VALUES (?,?,?,?,?)",
               (wsid, f"{body.name} — Canvas", pid, t, t))
    events.log("project.created", "project", pid, f"Project created: {body.name}")
    return _get_project(pid)


@router.get("/projects/{pid}")
def get_project(pid: int):
    p = _get_project(pid)
    tasks = db.query("SELECT * FROM tasks WHERE project_id=? ORDER BY CASE status WHEN 'in_progress' THEN 0 WHEN 'blocked' THEN 1 WHEN 'todo' THEN 2 ELSE 3 END, COALESCE(due_date, '9999'), id", (pid,))
    deps = db.query(
        "SELECT d.* FROM task_dependencies d JOIN tasks t ON t.id=d.task_id WHERE t.project_id=?", (pid,)
    )
    p["tasks"] = tasks
    p["dependencies"] = deps
    p["milestones"] = db.query("SELECT * FROM milestones WHERE project_id=? ORDER BY COALESCE(due_date,'9999'), id", (pid,))
    p["objectives"] = db.query("SELECT * FROM objectives WHERE project_id=? ORDER BY id", (pid,))
    p["risks"] = db.query("SELECT * FROM risks WHERE project_id=? ORDER BY (likelihood*impact) DESC, id", (pid,))
    p["boards"] = db.query("SELECT * FROM boards WHERE project_id=? ORDER BY id", (pid,))
    # Sprint 3: code dimension (local discovery + technical analysis + recent changes)
    lp = db.query_one("SELECT id FROM local_projects WHERE imported_project_id=?", (pid,))
    if not lp and p.get("source_path"):
        lp = db.query_one("SELECT id FROM local_projects WHERE path=?", (p["source_path"],))
    if lp:
        from ..services import discovery, local_analysis
        p["local"] = {
            "discovered": discovery.get_local_project(lp["id"]),
            "analysis": local_analysis.get_analysis(lp["id"]),
            "changes": local_analysis.list_changes(lp["id"], 15),
        }
    else:
        p["local"] = None
    return p


@router.patch("/projects/{pid}")
def update_project(pid: int, body: ProjectPatch):
    _get_project(pid)
    data = body.model_dump(exclude_unset=True)
    if "owners" in data:
        data["owners"] = db.dumps(data["owners"])
    if data:
        sets = ", ".join(f"{k}=?" for k in data)
        db.execute(f"UPDATE projects SET {sets}, updated_at=? WHERE id=?", (*data.values(), db.now(), pid))
        events.log("project.updated", "project", pid, f"Project updated: {', '.join(data.keys())}", data)
    return _get_project(pid)


@router.delete("/projects/{pid}")
def delete_project(pid: int):
    p = _get_project(pid)
    db.execute("DELETE FROM projects WHERE id=?", (pid,))
    events.log("project.deleted", "project", pid, f"Project deleted: {p['name']}")
    return {"ok": True}


# --- Milestones ---
@router.post("/milestones", status_code=201)
def create_milestone(body: MilestoneIn):
    if not db.query_one("SELECT id FROM projects WHERE id=?", (body.project_id,)):
        raise HTTPException(404, "Project not found")
    mid = db.execute("INSERT INTO milestones(project_id, title, due_date, status, created_at) VALUES (?,?,?,?,?)",
                     (body.project_id, body.title, body.due_date, body.status, db.now()))
    events.log("milestone.created", "milestone", mid, f"Milestone added: {body.title}")
    return db.query_one("SELECT * FROM milestones WHERE id=?", (mid,))


@router.patch("/milestones/{mid}")
def update_milestone(mid: int, body: dict):
    row = db.query_one("SELECT * FROM milestones WHERE id=?", (mid,))
    if not row:
        raise HTTPException(404, "Milestone not found")
    allowed = {k: v for k, v in body.items() if k in {"title", "due_date", "status"}}
    if allowed:
        sets = ", ".join(f"{k}=?" for k in allowed)
        db.execute(f"UPDATE milestones SET {sets} WHERE id=?", (*allowed.values(), mid))
        events.log("milestone.updated", "milestone", mid, "Milestone updated", allowed)
    return db.query_one("SELECT * FROM milestones WHERE id=?", (mid,))


@router.delete("/milestones/{mid}")
def delete_milestone(mid: int):
    db.execute("DELETE FROM milestones WHERE id=?", (mid,))
    return {"ok": True}


# --- Objectives ---
@router.post("/objectives", status_code=201)
def create_objective(body: ObjectiveIn):
    if not db.query_one("SELECT id FROM projects WHERE id=?", (body.project_id,)):
        raise HTTPException(404, "Project not found")
    oid = db.execute("INSERT INTO objectives(project_id, title, description, target_date, status, created_at) VALUES (?,?,?,?,?,?)",
                     (body.project_id, body.title, body.description, body.target_date, body.status, db.now()))
    events.log("objective.created", "objective", oid, f"Objective added: {body.title}")
    return db.query_one("SELECT * FROM objectives WHERE id=?", (oid,))


@router.patch("/objectives/{oid}")
def update_objective(oid: int, body: dict):
    row = db.query_one("SELECT * FROM objectives WHERE id=?", (oid,))
    if not row:
        raise HTTPException(404, "Objective not found")
    allowed = {k: v for k, v in body.items() if k in {"title", "description", "target_date", "status"}}
    if allowed:
        sets = ", ".join(f"{k}=?" for k in allowed)
        db.execute(f"UPDATE objectives SET {sets} WHERE id=?", (*allowed.values(), oid))
    return db.query_one("SELECT * FROM objectives WHERE id=?", (oid,))


@router.delete("/objectives/{oid}")
def delete_objective(oid: int):
    db.execute("DELETE FROM objectives WHERE id=?", (oid,))
    return {"ok": True}


# --- Risks ---
@router.post("/risks", status_code=201)
def create_risk(body: RiskIn):
    if not db.query_one("SELECT id FROM projects WHERE id=?", (body.project_id,)):
        raise HTTPException(404, "Project not found")
    rid = db.execute("INSERT INTO risks(project_id, title, likelihood, impact, mitigation, status, created_at) VALUES (?,?,?,?,?,?,?)",
                     (body.project_id, body.title, body.likelihood, body.impact, body.mitigation, body.status, db.now()))
    events.log("risk.created", "risk", rid, f"Risk added: {body.title}")
    return db.query_one("SELECT * FROM risks WHERE id=?", (rid,))


@router.patch("/risks/{rid}")
def update_risk(rid: int, body: dict):
    row = db.query_one("SELECT * FROM risks WHERE id=?", (rid,))
    if not row:
        raise HTTPException(404, "Risk not found")
    allowed = {k: v for k, v in body.items() if k in {"title", "likelihood", "impact", "mitigation", "status"}}
    if allowed:
        sets = ", ".join(f"{k}=?" for k in allowed)
        db.execute(f"UPDATE risks SET {sets} WHERE id=?", (*allowed.values(), rid))
    return db.query_one("SELECT * FROM risks WHERE id=?", (rid,))


@router.delete("/risks/{rid}")
def delete_risk(rid: int):
    db.execute("DELETE FROM risks WHERE id=?", (rid,))
    return {"ok": True}
