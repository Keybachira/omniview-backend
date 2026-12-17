"""Local workspace, discovery, import, analysis, monitoring, dashboard and local canvas endpoints (Sprint 3)."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException

from .. import db
from ..schemas import DirectoryIn, DirectoryPatch, IgnoreIn, ImportLocalIn, LocalCanvasPlanIn
from ..services import discovery, local_analysis, local_canvas, local_dashboard, workspace
from ..services import watcher

router = APIRouter(prefix="/api", tags=["local"])


def _fail(exc: Exception) -> HTTPException:
    if isinstance(exc, KeyError):
        return HTTPException(404, str(exc).strip("'\"") or "Não encontrado.")
    if isinstance(exc, (ValueError, FileNotFoundError)):
        return HTTPException(400, str(exc))
    if isinstance(exc, PermissionError):
        return HTTPException(403, str(exc))
    if isinstance(exc, RuntimeError):
        return HTTPException(409, str(exc))
    return HTTPException(500, f"Erro interno: {exc}")


def _detail(local_id: int) -> dict:
    lp = discovery.get_local_project(local_id)
    if not lp:
        raise HTTPException(404, "Projeto local não encontrado.")
    lp["analysis"] = local_analysis.get_analysis(local_id)
    lp["changes"] = local_analysis.list_changes(local_id, 20)
    if lp.get("imported_project_id"):
        p = db.query_one("SELECT id, name, status, priority, due_date FROM projects WHERE id=?", (lp["imported_project_id"],))
        if p:
            stats = db.query_one(
                """SELECT COUNT(*) AS total, SUM(CASE WHEN status='done' THEN 1 ELSE 0 END) AS done,
                          SUM(CASE WHEN status!='done' AND due_date IS NOT NULL AND due_date < date('now') THEN 1 ELSE 0 END) AS overdue
                   FROM tasks WHERE project_id=?""", (p["id"],),
            ) or {}
            p["task_total"] = int(stats.get("total") or 0)
            p["task_done"] = int(stats.get("done") or 0)
            p["task_overdue"] = int(stats.get("overdue") or 0)
        lp["project"] = p
    return lp


# ---------------------------------------------------------------------------
# Workspace Connection
# ---------------------------------------------------------------------------

@router.get("/workspace/status")
def workspace_status():
    return workspace.onboarding_status()


@router.post("/workspace/onboarding/complete")
def onboarding_complete():
    return workspace.complete_onboarding()


@router.get("/workspace/directories")
def list_directories():
    return workspace.list_directories()


@router.post("/workspace/directories", status_code=201)
def add_directory(body: DirectoryIn):
    try:
        return workspace.add_directory(body.path, body.label, body.enabled)
    except Exception as exc:  # noqa: BLE001
        raise _fail(exc)


@router.patch("/workspace/directories/{dir_id}")
def patch_directory(dir_id: int, body: DirectoryPatch):
    try:
        return workspace.update_directory(dir_id, body.model_dump(exclude_unset=True))
    except Exception as exc:  # noqa: BLE001
        raise _fail(exc)


@router.delete("/workspace/directories/{dir_id}")
def delete_directory(dir_id: int):
    try:
        return workspace.remove_directory(dir_id)
    except Exception as exc:  # noqa: BLE001
        raise _fail(exc)


@router.post("/workspace/pick-directory")
def pick_directory():
    """Open the real native folder picker on the local computer (Windows FolderBrowserDialog)."""
    try:
        return workspace.pick_directory_native()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(503, f"Não foi possível abrir o seletor nativo de pastas: {exc}")


@router.post("/workspace/directories/{dir_id}/scan")
def scan_directory(dir_id: int):
    try:
        res = workspace.scan_directory_safe(dir_id)
    except Exception as exc:  # noqa: BLE001
        raise _fail(exc)
    return {"scan": res, "projects": discovery.list_local_projects(directory_id=dir_id, include_ignored=True)}


@router.post("/workspace/scan")
def scan_all():
    results, errors = [], []
    for d in workspace.list_directories():
        if not d["exists"]:
            errors.append({"directory_id": d["id"], "path": d["path"], "error": "A pasta não existe."})
            continue
        try:
            results.append(discovery.scan_directory(d["id"]))
        except Exception as exc:  # noqa: BLE001
            errors.append({"directory_id": d["id"], "path": d["path"], "error": str(exc)})
    return {"results": results, "errors": errors, "projects": discovery.list_local_projects(include_ignored=True), "watching": watcher.watching()}


@router.get("/workspace/logs")
def workspace_logs(limit: int = 100):
    return workspace.recent_logs(min(limit, 500))


# ---------------------------------------------------------------------------
# Local projects
# ---------------------------------------------------------------------------

@router.get("/local/meta")
def local_meta():
    return {"diagram_kinds": local_canvas.KINDS, "stalled_days_default": 30}


@router.get("/local/dashboard")
def local_dashboard_view(stalled_days: int = 30):
    return local_dashboard.dashboard(max(1, min(stalled_days, 365)))


@router.get("/local/projects")
def list_local(directory_id: int | None = None, include_ignored: bool = False, imported: int | None = None, q: str | None = None):
    rows = discovery.list_local_projects(directory_id=directory_id, include_ignored=include_ignored, q=q)
    if imported is not None:
        rows = [r for r in rows if (bool(r.get("imported_project_id")) == bool(imported))]
    return rows


@router.post("/local/projects/import")
def import_local(body: ImportLocalIn):
    try:
        return workspace.import_local(body.ids, body.analyze)
    except Exception as exc:  # noqa: BLE001
        raise _fail(exc)


@router.get("/local/projects/{local_id}")
def get_local(local_id: int):
    return _detail(local_id)


@router.post("/local/projects/{local_id}/analyze")
def analyze_local(local_id: int):
    try:
        an = local_analysis.start_analysis(local_id)
    except Exception as exc:  # noqa: BLE001
        raise _fail(exc)
    return {"analysis": an}


@router.post("/local/projects/{local_id}/refresh")
def refresh_local(local_id: int):
    try:
        discovery.rescan_local_project(local_id)
        an = local_analysis.start_analysis(local_id)
    except Exception as exc:  # noqa: BLE001
        raise _fail(exc)
    return {"project": _detail(local_id), "analysis": an}


@router.get("/local/projects/{local_id}/analysis")
def get_local_analysis(local_id: int):
    if not db.query_one("SELECT id FROM local_projects WHERE id=?", (local_id,)):
        raise HTTPException(404, "Projeto local não encontrado.")
    return {"analysis": local_analysis.get_analysis(local_id)}


@router.get("/local/projects/{local_id}/changes")
def get_local_changes(local_id: int, limit: int = 100):
    if not db.query_one("SELECT id FROM local_projects WHERE id=?", (local_id,)):
        raise HTTPException(404, "Projeto local não encontrado.")
    return local_analysis.list_changes(local_id, min(limit, 500))


@router.delete("/local/projects/{local_id}/changes")
def clear_local_changes(local_id: int):
    if not db.query_one("SELECT id FROM local_projects WHERE id=?", (local_id,)):
        raise HTTPException(404, "Projeto local não encontrado.")
    return {"ok": True, "removed": local_analysis.clear_changes(local_id)}


@router.post("/local/projects/{local_id}/sync")
def sync_local(local_id: int):
    try:
        return local_analysis.sync_project(local_id, source="manual")
    except Exception as exc:  # noqa: BLE001
        raise _fail(exc)


@router.post("/local/projects/{local_id}/ignore")
def ignore_local(local_id: int, body: IgnoreIn):
    try:
        return workspace.set_ignored(local_id, body.ignored)
    except Exception as exc:  # noqa: BLE001
        raise _fail(exc)


@router.post("/local/projects/{local_id}/unlink")
def unlink_local(local_id: int):
    try:
        return workspace.unlink_local(local_id)
    except Exception as exc:  # noqa: BLE001
        raise _fail(exc)


@router.post("/local/projects/{local_id}/canvas/plan")
def local_canvas_plan(local_id: int, body: LocalCanvasPlanIn):
    try:
        if not db.query_one("SELECT id FROM local_projects WHERE id=?", (local_id,)):
            raise KeyError("Projeto local não encontrado.")
        if body.board_id is not None:
            if not db.query_one("SELECT id FROM boards WHERE id=?", (body.board_id,)):
                raise KeyError("Board não encontrado.")
            board = db.query_one("SELECT * FROM boards WHERE id=?", (body.board_id,))
        else:
            board = local_canvas.board_for_local(local_id, body.kind)
        plan = local_canvas.plan(board["id"], local_id, body.kind)
    except Exception as exc:  # noqa: BLE001
        raise _fail(exc)
    return {"board": board, "plan": plan}


@router.get("/local/duplicates")
def local_duplicates():
    return local_analysis.duplicate_files()
