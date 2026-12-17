"""Automation Engine: conditions, schedules, actions, notifications and run history.

Runs are idempotent per condition: an unread notification with the same
source + title is not created twice, so the periodic loop does not spam.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

from .. import db
from . import events

SEVERITIES = {"info", "warning", "critical", "opportunity"}

CONDITIONS = {
    "task_overdue": "Quando uma tarefa ultrapassa o prazo",
    "task_due_soon": "Quando uma tarefa entra no prazo de N dias",
    "project_stalled": "Quando um projeto fica sem atividade há N dias",
    "milestone_due_soon": "Quando um milestone entra no prazo de N dias",
    "risk_high": "Quando existe um risco com pontuação alta",
}
ACTIONS = {"notify": "Criar notificação", "create_task": "Criar tarefa"}


def _d(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return datetime.strptime(value[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def notify(title: str, message: str, severity: str = "info", source: str = "system", dedupe: bool = False) -> int | None:
    if severity not in SEVERITIES:
        severity = "info"
    if dedupe:
        existing = db.query_one(
            "SELECT id FROM notifications WHERE source=? AND title=? AND read=0 LIMIT 1", (source, title)
        )
        if existing:
            return None
    nid = db.execute(
        "INSERT INTO notifications(title, message, severity, source, read, created_at) VALUES (?,?,?,?,0,?)",
        (title, message, severity, source, db.now()),
    )
    events.log("notification.created", "notification", nid, title, {"severity": severity, "source": source})
    return nid


# ---------------------------------------------------------------------------
# Conditions (each returns a list of alert dicts)
# ---------------------------------------------------------------------------

def _alerts_task_overdue(cfg: dict) -> list[dict]:
    today = date.today()
    rows = db.query(
        """SELECT t.*, p.name AS project_name FROM tasks t JOIN projects p ON p.id=t.project_id
           WHERE t.status != 'done' AND t.due_date IS NOT NULL AND substr(t.due_date,1,10) < ?""",
        (today.isoformat(),),
    )
    out = []
    for t in rows:
        due = _d(t["due_date"])
        days = (today - due).days if due else 0
        out.append({
            "title": f"Tarefa em atraso: {t['title']}",
            "message": f"{days} dia(s) de atraso (prazo {t['due_date']}) no projeto {t['project_name']}. "
                       f"Recomendação: renegociar o prazo ou atribuir um responsável e desbloquear a tarefa.",
            "severity": "critical",
            "data": {"task_id": t["id"], "project_id": t["project_id"], "days_late": days},
        })
    return out


def _alerts_task_due_soon(cfg: dict) -> list[dict]:
    days = int(cfg.get("days") or 3)
    today = date.today()
    horizon = (today + timedelta(days=days)).isoformat()
    rows = db.query(
        """SELECT t.*, p.name AS project_name FROM tasks t JOIN projects p ON p.id=t.project_id
           WHERE t.status != 'done' AND t.due_date IS NOT NULL AND substr(t.due_date,1,10) >= ? AND substr(t.due_date,1,10) <= ?""",
        (today.isoformat(), horizon),
    )
    return [{
        "title": f"Prazo próximo: {t['title']}",
        "message": f"Termina a {t['due_date']} (projeto {t['project_name']}, progresso {t['progress']}%). Verifique se está no bom caminho.",
        "severity": "warning",
        "data": {"task_id": t["id"], "project_id": t["project_id"]},
    } for t in rows]


def _alerts_project_stalled(cfg: dict) -> list[dict]:
    days = int(cfg.get("days") or 14)
    cutoff = (date.today() - timedelta(days=days)).isoformat()
    projects = db.query("SELECT * FROM projects WHERE status IN ('planning','active','on_hold')")
    out = []
    for p in projects:
        tasks = db.query("SELECT status, updated_at FROM tasks WHERE project_id=?", (p["id"],))
        if not any(t["status"] != "done" for t in tasks):
            continue
        stamps = [t["updated_at"] for t in tasks if t["updated_at"]] + [p["updated_at"]]
        last = max((s[:10] for s in stamps if s), default="")
        if last and last < cutoff:
            out.append({
                "title": f"Projeto sem atividade: {p['name']}",
                "message": f"Sem alterações desde {last}. Considere reativar o projeto, redistribuir tarefas ou arquivá-lo.",
                "severity": "opportunity",
                "data": {"project_id": p["id"]},
            })
    return out


def _alerts_milestone_due_soon(cfg: dict) -> list[dict]:
    days = int(cfg.get("days") or 7)
    today = date.today()
    horizon = (today + timedelta(days=days)).isoformat()
    rows = db.query(
        """SELECT m.*, p.name AS project_name FROM milestones m JOIN projects p ON p.id=m.project_id
           WHERE m.status != 'done' AND m.due_date IS NOT NULL AND substr(m.due_date,1,10) >= ? AND substr(m.due_date,1,10) <= ?""",
        (today.isoformat(), horizon),
    )
    out = []
    for m in rows:
        open_tasks = db.query_one("SELECT COUNT(*) AS n FROM tasks WHERE milestone_id=? AND status != 'done'", (m["id"],))["n"]
        out.append({
            "title": f"Milestone próximo: {m['title']}",
            "message": f"Termina a {m['due_date']} ({m['project_name']}) com {open_tasks} tarefa(s) aberta(s).",
            "severity": "warning",
            "data": {"milestone_id": m["id"], "project_id": m["project_id"]},
        })
    return out


def _alerts_risk_high(cfg: dict) -> list[dict]:
    threshold = int(cfg.get("threshold") or 15)
    rows = db.query("SELECT r.*, p.name AS project_name FROM risks r JOIN projects p ON p.id=r.project_id WHERE r.status='open'")
    return [{
        "title": f"Risco elevado: {r['title']}",
        "message": f"Projeto {r['project_name']}: P{r['likelihood']}×I{r['impact']} = {r['likelihood'] * r['impact']}/25. Mitigação: {r['mitigation'] or 'não definida'}.",
        "severity": "warning",
        "data": {"risk_id": r["id"], "project_id": r["project_id"]},
    } for r in rows if r["likelihood"] * r["impact"] >= threshold]


ALERT_FUNCS = {
    "task_overdue": _alerts_task_overdue,
    "task_due_soon": _alerts_task_due_soon,
    "project_stalled": _alerts_project_stalled,
    "milestone_due_soon": _alerts_milestone_due_soon,
    "risk_high": _alerts_risk_high,
}


def _summary_alerts(cfg: dict) -> list[dict]:
    projects = db.query_one("SELECT COUNT(*) AS n FROM projects WHERE status IN ('planning','active','on_hold')")["n"]
    tasks = db.query_one("SELECT COUNT(*) AS n FROM tasks WHERE status != 'done'")["n"]
    done = db.query_one("SELECT COUNT(*) AS n FROM tasks WHERE status = 'done'")["n"]
    overdue = db.query_one("SELECT COUNT(*) AS n FROM tasks WHERE status != 'done' AND due_date IS NOT NULL AND substr(due_date,1,10) < date('now')")["n"]
    return [{
        "title": "Resumo diário de projetos",
        "message": f"{projects} projeto(s) ativo(s) · {tasks} tarefa(s) em aberto · {done} concluída(s) · {overdue} em atraso. "
                   + ("Recomendação: priorizar as tarefas em atraso." if overdue else "Sem atrasos: manter o ritmo."),
        "severity": "warning" if overdue else "info",
        "data": {"projects": projects, "open_tasks": tasks, "done_tasks": done, "overdue": overdue},
    }]


def _fmt(aid: int) -> dict:
    row = db.query_one("SELECT * FROM automations WHERE id=?", (aid,))
    if not row:
        return {}
    row["config"] = db.loads(row["config"], {})
    row["action_config"] = db.loads(row["action_config"], {})
    row["enabled"] = bool(row["enabled"])
    return row


def list_automations() -> list[dict]:
    return [_fmt(r["id"]) for r in db.query("SELECT id FROM automations ORDER BY id")]


def _is_due(a: dict, now: datetime) -> bool:
    last = a.get("last_run_at")
    if not last:
        return True
    try:
        last_dt = datetime.fromisoformat(last)
    except ValueError:
        return True
    if last_dt.tzinfo is not None:
        last_dt = last_dt.replace(tzinfo=None)
    minutes = int(a["config"].get("every_minutes") or 60)
    return (now - last_dt) >= timedelta(minutes=minutes)


def run_automation(aid: int, manual: bool = False) -> dict:
    a = _fmt(aid)
    if not a:
        raise KeyError("automation not found")
    now = datetime.now()
    if not manual:
        if not a["enabled"]:
            return {"automation_id": aid, "status": "disabled", "alerts": 0, "message": "Automação desativada"}
        if a["trigger_type"] == "schedule" and not _is_due(a, now):
            return {"automation_id": aid, "status": "skipped", "alerts": 0, "message": "Ainda não é altura de executar"}

    cfg = a["config"] or {}
    acfg = a["action_config"] or {}
    source = f"automation:{aid}"
    alerts: list[dict] = []
    if a["trigger_type"] == "schedule":
        if acfg.get("template") == "daily_summary" or not cfg.get("condition"):
            alerts = _summary_alerts(cfg)
    else:
        fn = ALERT_FUNCS.get(cfg.get("condition"))
        if not fn:
            db.execute("UPDATE automations SET last_run_at=?, updated_at=? WHERE id=?", (db.now(), db.now(), aid))
            return {"automation_id": aid, "status": "error", "alerts": 0, "message": f"Condição desconhecida: {cfg.get('condition')}"}
        alerts = fn(cfg)

    created = 0
    messages: list[str] = []
    if a["action_type"] == "notify":
        for al in alerts:
            sev = acfg.get("severity") or al["severity"]
            # keep condition severity, but allow action config to raise it
            if sev and sev != al["severity"]:
                sev = al["severity"] if al["severity"] == "critical" else sev
            nid = notify(al["title"], al["message"], sev, source=source, dedupe=not manual)
            if nid:
                created += 1
            messages.append(al["title"])
    elif a["action_type"] == "create_task":
        if alerts:
            project_id = acfg.get("project_id") or (alerts[0]["data"] or {}).get("project_id")
            if project_id and db.query_one("SELECT id FROM projects WHERE id=?", (project_id,)):
                title = (acfg.get("title") or f"[Automação] {a['name']}")[:300]
                dup = db.query_one("SELECT id FROM tasks WHERE project_id=? AND title=? AND status != 'done'", (project_id, title))
                if not dup or manual:
                    t = db.now()
                    tid = db.execute(
                        "INSERT INTO tasks(project_id, title, description, status, priority, assignee, progress, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                        (project_id, title, f"Gerada pela automação “{a['name']}”: {alerts[0]['message']}", "todo", "high", "", 0, t, t),
                    )
                    created += 1
                    messages.append(f"Tarefa #{tid} criada: {title}")
                    events.log("task.created", "task", tid, f"Tarefa criada pela automação “{a['name']}”")
    else:
        return {"automation_id": aid, "status": "error", "alerts": 0, "message": f"Ação desconhecida: {a['action_type']}"}

    status = "ok" if created or not alerts else "idle"
    message = (
        f"{len(alerts)} alerta(s) detetado(s), {created} notificação(ões) criada(s)." if a["action_type"] == "notify"
        else f"{len(alerts)} alerta(s) detetado(s), {created} ação(ões) executada(s)."
    )
    if alerts and created == 0 and a["action_type"] == "notify":
        message = f"{len(alerts)} alerta(s) detetado(s); notificações já existentes (sem duplicados)."
    db.execute("UPDATE automations SET last_run_at=?, updated_at=? WHERE id=?", (db.now(), db.now(), aid))
    db.execute("INSERT INTO automation_runs(automation_id, status, message, data, created_at) VALUES (?,?,?,?,?)",
               (aid, status, message, db.dumps({"alerts": messages[:30]}), db.now()))
    events.log("automation.run", "automation", aid, f"Automação “{a['name']}”: {message}")
    return {"automation_id": aid, "status": status, "alerts": len(alerts), "created": created, "message": message, "items": messages[:30]}


def run_due() -> dict:
    executed = 0
    for a in list_automations():
        try:
            r = run_automation(a["id"], manual=False)
            if r.get("status") in ("ok", "idle", "error"):
                executed += 1
        except Exception:  # noqa: BLE001 - one broken automation must not stop the loop
            continue
    return {"checked": len(list_automations()), "executed": executed}


def runs(aid: int | None = None, limit: int = 50) -> list[dict]:
    if aid:
        rows = db.query("SELECT * FROM automation_runs WHERE automation_id=? ORDER BY id DESC LIMIT ?", (aid, limit))
    else:
        rows = db.query("SELECT r.*, a.name AS automation_name FROM automation_runs r JOIN automations a ON a.id=r.automation_id ORDER BY r.id DESC LIMIT ?", (limit,))
    for r in rows:
        r["data"] = db.loads(r["data"], {})
    return rows


def list_notifications(limit: int = 50, unread_only: bool = False) -> list[dict]:
    if unread_only:
        return db.query("SELECT * FROM notifications WHERE read=0 ORDER BY id DESC LIMIT ?", (limit,))
    return db.query("SELECT * FROM notifications ORDER BY id DESC LIMIT ?", (limit,))


def mark_read(nid: int) -> None:
    db.execute("UPDATE notifications SET read=1 WHERE id=?", (nid,))


def mark_all_read() -> None:
    db.execute("UPDATE notifications SET read=1 WHERE read=0")
