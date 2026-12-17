"""Tasks and dependencies."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException

from .. import db
from ..schemas import DependencyIn, TaskIn, TaskPatch
from ..services import events

router = APIRouter(prefix="/api", tags=["tasks"])


def _get_task(tid: int) -> dict:
    row = db.query_one("SELECT * FROM tasks WHERE id=?", (tid,))
    if not row:
        raise HTTPException(404, "Task not found")
    return row


@router.get("/tasks")
def list_tasks(project_id: int | None = None, status: str | None = None, assignee: str | None = None, q: str | None = None):
    sql = "SELECT t.*, p.name AS project_name FROM tasks t JOIN projects p ON p.id=t.project_id WHERE 1=1"
    params: list = []
    if project_id:
        sql += " AND t.project_id=?"
        params.append(project_id)
    if status:
        sql += " AND t.status=?"
        params.append(status)
    if assignee:
        sql += " AND t.assignee=?"
        params.append(assignee)
    if q:
        sql += " AND (t.title LIKE ? OR t.description LIKE ?)"
        params += [f"%{q}%", f"%{q}%"]
    sql += " ORDER BY CASE t.status WHEN 'in_progress' THEN 0 WHEN 'blocked' THEN 1 WHEN 'todo' THEN 2 ELSE 3 END, COALESCE(t.due_date,'9999'), t.id"
    return db.query(sql, params)


@router.post("/tasks", status_code=201)
def create_task(body: TaskIn):
    if not db.query_one("SELECT id FROM projects WHERE id=?", (body.project_id,)):
        raise HTTPException(404, "Project not found")
    t = db.now()
    progress = 100 if body.status == "done" else body.progress
    tid = db.execute(
        """INSERT INTO tasks(project_id, title, description, status, priority, assignee, start_date, due_date, milestone_id, progress, created_at, updated_at, completed_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (body.project_id, body.title, body.description, body.status, body.priority, body.assignee,
         body.start_date, body.due_date, body.milestone_id, progress, t, t, t if body.status == "done" else None),
    )
    events.log("task.created", "task", tid, f"Task created: {body.title}", {"project_id": body.project_id})
    return _get_task(tid)


@router.patch("/tasks/{tid}")
def update_task(tid: int, body: TaskPatch):
    old = _get_task(tid)
    data = body.model_dump(exclude_unset=True)
    now = db.now()
    if "status" in data:
        if data["status"] == "done" and old["status"] != "done":
            data.setdefault("progress", 100)
            data["completed_at"] = now
        elif data["status"] != "done":
            data["completed_at"] = None
    if data:
        sets = ", ".join(f"{k}=?" for k in data)
        db.execute(f"UPDATE tasks SET {sets}, updated_at=? WHERE id=?", (*data.values(), now, tid))
        changed = [k for k in data if k not in {"updated_at", "completed_at"}]
        events.log("task.updated", "task", tid, f"Task updated: {old['title']} ({', '.join(changed)})",
                   {"changes": {k: {"from": old.get(k), "to": v} for k, v in data.items() if old.get(k) != v}})
    return _get_task(tid)


@router.delete("/tasks/{tid}")
def delete_task(tid: int):
    old = _get_task(tid)
    db.execute("DELETE FROM tasks WHERE id=?", (tid,))
    events.log("task.deleted", "task", tid, f"Task deleted: {old['title']}")
    return {"ok": True}


@router.post("/dependencies", status_code=201)
def add_dependency(body: DependencyIn):
    if body.task_id == body.depends_on_task_id:
        raise HTTPException(400, "A task cannot depend on itself")
    a, b = _get_task(body.task_id), _get_task(body.depends_on_task_id)
    if a["project_id"] != b["project_id"]:
        raise HTTPException(400, "Dependencies must be inside the same project")
    # Cycle check: walk back from depends_on
    seen = set()
    stack = [body.depends_on_task_id]
    while stack:
        cur = stack.pop()
        if cur == body.task_id:
            raise HTTPException(400, "This dependency would create a cycle")
        if cur in seen:
            continue
        seen.add(cur)
        stack += [r["depends_on_task_id"] for r in db.query("SELECT depends_on_task_id FROM task_dependencies WHERE task_id=?", (cur,))]
    try:
        did = db.execute("INSERT INTO task_dependencies(task_id, depends_on_task_id) VALUES (?,?)",
                         (body.task_id, body.depends_on_task_id))
    except Exception:
        raise HTTPException(400, "Dependency already exists")
    events.log("dependency.added", "task", body.task_id, f"{a['title']} now depends on {b['title']}")
    return db.query_one("SELECT * FROM task_dependencies WHERE id=?", (did,))


@router.delete("/dependencies/{did}")
def remove_dependency(did: int):
    row = db.query_one("SELECT * FROM task_dependencies WHERE id=?", (did,))
    if not row:
        raise HTTPException(404, "Dependency not found")
    db.execute("DELETE FROM task_dependencies WHERE id=?", (did,))
    events.log("dependency.removed", "task", row["task_id"], "Dependency removed")
    return {"ok": True}
