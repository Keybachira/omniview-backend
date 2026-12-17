"""Real metrics computed from SQLite. Chart-ready series for dashboards and canvas charts."""
from __future__ import annotations

from datetime import date, timedelta

from .. import db

CHART_METRICS = {
    "task_status": "Tarefas por estado",
    "task_priority": "Tarefas por prioridade",
    "project_progress": "Progresso por projeto",
    "weekly_completed": "Tarefas concluídas por semana",
    "cumulative_completed": "Tarefas concluídas (acumulado)",
    "tasks_by_project": "Tarefas por projeto",
    "project_status": "Projetos por estado",
    "workload": "Tarefas abertas por responsável",
    "project_health": "Progresso real vs esperado",
}


def _week_key(d: date) -> str:
    monday = d - timedelta(days=d.weekday())
    return monday.isoformat()


def chart(metric: str, project_id: int | None = None) -> dict:
    """Chart-ready series. `project_id` filters the data to one project when meaningful."""
    if metric not in CHART_METRICS:
        return {"metric": metric, "title": metric, "series": [], "available": list(CHART_METRICS)}
    title = CHART_METRICS[metric]
    series: list[dict] = []
    pid = int(project_id) if project_id else None
    pf = " AND project_id=?" if pid else ""
    params: tuple = (pid,) if pid else ()

    if metric == "task_status":
        rows = db.query(f"SELECT status, COUNT(*) AS n FROM tasks WHERE 1=1{pf} GROUP BY status", params)
        series = [{"name": r["status"], "value": r["n"]} for r in rows]
    elif metric == "task_priority":
        rows = db.query(f"SELECT priority, COUNT(*) AS n FROM tasks WHERE status != 'done'{pf} GROUP BY priority", params)
        series = [{"name": r["priority"], "value": r["n"]} for r in rows]
    elif metric == "project_status":
        if pid:
            rows = db.query("SELECT status, COUNT(*) AS n FROM projects WHERE id=? GROUP BY status", (pid,))
        else:
            rows = db.query("SELECT status, COUNT(*) AS n FROM projects GROUP BY status")
        series = [{"name": r["status"], "value": r["n"]} for r in rows]
    elif metric == "project_progress":
        rows = db.query(
            """SELECT p.name, COUNT(t.id) AS total, SUM(CASE WHEN t.status='done' THEN 1 ELSE 0 END) AS done
               FROM projects p LEFT JOIN tasks t ON t.project_id=p.id WHERE 1=1"""
            + (" AND p.id=?" if pid else "") + " GROUP BY p.id ORDER BY p.id",
            params,
        )
        series = [{"name": r["name"], "value": round((r["done"] or 0) / r["total"] * 100) if r["total"] else 0} for r in rows]
    elif metric == "tasks_by_project":
        rows = db.query(
            """SELECT p.name, COUNT(t.id) AS total, SUM(CASE WHEN t.status='done' THEN 1 ELSE 0 END) AS done,
                      SUM(CASE WHEN t.status!='done' THEN 1 ELSE 0 END) AS open
               FROM projects p LEFT JOIN tasks t ON t.project_id=p.id WHERE 1=1"""
            + (" AND p.id=?" if pid else "") + " GROUP BY p.id ORDER BY p.id",
            params,
        )
        series = [{"name": r["name"], "done": r["done"] or 0, "open": r["open"] or 0} for r in rows]
    elif metric in ("weekly_completed", "cumulative_completed"):
        today = date.today()
        start = today - timedelta(weeks=7, days=today.weekday())
        buckets: dict[str, int] = {}
        w = start
        while w <= today:
            buckets[w.isoformat()] = 0
            w += timedelta(days=7)
        rows = db.query("SELECT completed_at FROM tasks WHERE completed_at IS NOT NULL" + pf, params)
        for r in rows:
            try:
                d = date.fromisoformat(r["completed_at"][:10])
            except ValueError:
                continue
            k = _week_key(d)
            if k in buckets:
                buckets[k] += 1
        if metric == "cumulative_completed":
            total = 0
            series = []
            for k, v in buckets.items():
                total += v
                series.append({"name": k[5:], "acumulado": total})
        else:
            series = [{"name": k[5:], "value": v} for k, v in buckets.items()]
    elif metric == "workload":
        rows = db.query(
            "SELECT CASE WHEN assignee='' THEN 'Sem responsável' ELSE assignee END AS who, COUNT(*) AS n FROM tasks WHERE status!='done'"
            + pf + " GROUP BY who ORDER BY n DESC",
            params,
        )
        series = [{"name": r["who"], "value": r["n"]} for r in rows]
    elif metric == "project_health":
        today = date.today()
        rows = db.query(
            "SELECT * FROM projects WHERE status IN ('planning','active','on_hold')" + (" AND id=?" if pid else ""),
            params,
        )
        for p in rows:
            tasks = db.query("SELECT status FROM tasks WHERE project_id=?", (p["id"],))
            actual = round(sum(1 for t in tasks if t["status"] == "done") / len(tasks) * 100) if tasks else 0
            planned = 0
            if p["start_date"] and p["due_date"]:
                try:
                    s = date.fromisoformat(p["start_date"][:10])
                    e = date.fromisoformat(p["due_date"][:10])
                    if e > s:
                        planned = max(0, min(100, round((today - s).days / (e - s).days * 100)))
                except ValueError:
                    pass
            series.append({"name": p["name"], "real": actual, "planeado": planned})

    if pid:
        pname = db.query_one("SELECT name FROM projects WHERE id=?", (pid,))
        if pname:
            title = f"{title} — {pname['name']}"
    return {"metric": metric, "title": title, "series": series, "project_id": pid}


def overview() -> dict:
    today = date.today()
    tasks = db.query("SELECT * FROM tasks")
    projects = db.query("SELECT * FROM projects")
    done = [t for t in tasks if t["status"] == "done"]
    open_ = [t for t in tasks if t["status"] != "done"]
    overdue = [t for t in open_ if t["due_date"] and t["due_date"][:10] < today.isoformat()]
    due_week = [t for t in open_ if t["due_date"] and today.isoformat() <= t["due_date"][:10] <= (today + timedelta(days=7)).isoformat()]
    completion = round(len(done) / len(tasks) * 100) if tasks else 0
    return {
        "kpi": {
            "projects": len(projects),
            "active_projects": sum(1 for p in projects if p["status"] in ("planning", "active", "on_hold")),
            "open_tasks": len(open_),
            "done_tasks": len(done),
            "overdue_tasks": len(overdue),
            "due_this_week": len(due_week),
            "completion_rate": completion,
        },
        "charts": {
            "task_status": chart("task_status")["series"],
            "task_priority": chart("task_priority")["series"],
            "weekly_completed": chart("weekly_completed")["series"],
            "project_progress": chart("project_progress")["series"],
            "project_status": chart("project_status")["series"],
        },
        "projects": [
            {
                "id": p["id"], "name": p["name"], "status": p["status"], "priority": p["priority"],
                "due_date": p["due_date"],
                "total": sum(1 for t in tasks if t["project_id"] == p["id"]),
                "done": sum(1 for t in tasks if t["project_id"] == p["id"] and t["status"] == "done"),
            }
            for p in projects
        ],
    }
