"""Automation Engine and notifications endpoints."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException

from .. import db
from ..schemas import AutomationIn, AutomationPatch
from ..services import automations as svc
from ..services import events

router = APIRouter(prefix="/api", tags=["automations"])


def _serialize(a: dict) -> dict:
    a["config"] = db.loads(a["config"], {})
    a["action_config"] = db.loads(a["action_config"], {})
    a["enabled"] = bool(a["enabled"])
    return a


@router.get("/automations/meta")
def automations_meta():
    return {"conditions": svc.CONDITIONS, "actions": svc.ACTIONS}


@router.get("/automations")
def list_automations():
    rows = db.query("SELECT * FROM automations ORDER BY id")
    out = [_serialize(r) for r in rows]
    for a in out:
        last = db.query_one("SELECT status, message, created_at FROM automation_runs WHERE automation_id=? ORDER BY id DESC LIMIT 1", (a["id"],))
        a["last_run"] = last
    return out


@router.post("/automations", status_code=201)
def create_automation(body: AutomationIn):
    if body.trigger_type == "condition" and body.config.get("condition") not in svc.ALERT_FUNCS:
        raise HTTPException(400, "Condição inválida.")
    t = db.now()
    aid = db.execute(
        "INSERT INTO automations(name, trigger_type, config, action_type, action_config, enabled, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
        (body.name.strip(), body.trigger_type, db.dumps(body.config), body.action_type, db.dumps(body.action_config), 1 if body.enabled else 0, t, t),
    )
    events.log("automation.created", "automation", aid, f"Automação criada: {body.name}")
    return _serialize(db.query_one("SELECT * FROM automations WHERE id=?", (aid,)))


@router.patch("/automations/{aid}")
def update_automation(aid: int, body: AutomationPatch):
    row = db.query_one("SELECT * FROM automations WHERE id=?", (aid,))
    if not row:
        raise HTTPException(404, "Automation not found")
    data = body.model_dump(exclude_unset=True)
    if data.get("trigger_type") == "condition" and data.get("config") and data["config"].get("condition") not in svc.ALERT_FUNCS:
        raise HTTPException(400, "Condição inválida.")
    if "config" in data and data["config"] is not None:
        data["config"] = db.dumps(data["config"])
    if "action_config" in data and data["action_config"] is not None:
        data["action_config"] = db.dumps(data["action_config"])
    if "enabled" in data and data["enabled"] is not None:
        data["enabled"] = 1 if data["enabled"] else 0
    if data:
        sets = ", ".join(f"{k}=?" for k in data)
        db.execute(f"UPDATE automations SET {sets}, updated_at=? WHERE id=?", (*data.values(), db.now(), aid))
        events.log("automation.updated", "automation", aid, f"Automação atualizada: {', '.join(data.keys())}")
    return _serialize(db.query_one("SELECT * FROM automations WHERE id=?", (aid,)))


@router.delete("/automations/{aid}")
def delete_automation(aid: int):
    row = db.query_one("SELECT * FROM automations WHERE id=?", (aid,))
    if not row:
        raise HTTPException(404, "Automation not found")
    db.execute("DELETE FROM automations WHERE id=?", (aid,))
    events.log("automation.deleted", "automation", aid, f"Automação apagada: {row['name']}")
    return {"ok": True}


@router.post("/automations/{aid}/run")
def run_automation(aid: int):
    if not db.query_one("SELECT id FROM automations WHERE id=?", (aid,)):
        raise HTTPException(404, "Automation not found")
    return svc.run_automation(aid, manual=True)


@router.get("/automations/{aid}/runs")
def automation_runs(aid: int, limit: int = 30):
    return svc.runs(aid, min(limit, 100))


@router.get("/automation-runs")
def all_runs(limit: int = 60):
    return svc.runs(None, min(limit, 200))


@router.get("/notifications")
def list_notifications(limit: int = 50, unread_only: bool = False):
    return svc.list_notifications(min(limit, 200), unread_only)


@router.post("/notifications/{nid}/read")
def mark_notification_read(nid: int):
    svc.mark_read(nid)
    return {"ok": True}


@router.post("/notifications/read-all")
def mark_all_notifications_read():
    svc.mark_all_read()
    return {"ok": True}


@router.delete("/notifications/{nid}")
def delete_notification(nid: int):
    db.execute("DELETE FROM notifications WHERE id=?", (nid,))
    return {"ok": True}
