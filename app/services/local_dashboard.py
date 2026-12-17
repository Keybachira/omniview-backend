"""Central project dashboard combining the management dimension (projects/tasks) and code dimension (local discovery)."""
from __future__ import annotations

from collections import Counter
from datetime import date, datetime, timedelta, timezone

from .. import db
from .local_common import age_days
from .workspace import list_directories


def _latest_activity(local: dict) -> tuple[str | None, str]:
    candidates = [
        (local.get("git_last_commit_at"), "git"),
        (local.get("last_change_at"), "alterações"),
        (local.get("last_modified_at"), "ficheiros"),
        (local.get("updated_at"), "descoberta"),
    ]
    valid = [(v, src) for v, src in candidates if v]
    if not valid:
        return None, ""
    return max(valid, key=lambda x: str(x[0]))[0], max(valid, key=lambda x: str(x[0]))[1]


def dashboard(stalled_days: int = 30) -> dict:
    today = date.today().isoformat()
    dirs = list_directories()
    local_rows = db.query("SELECT * FROM local_projects WHERE ignored=0 ORDER BY name COLLATE NOCASE")
    dir_paths = {d["id"]: d["path"] for d in dirs}
    tech: Counter = Counter()
    langs: Counter = Counter()
    local_out: list[dict] = []
    for r in local_rows:
        row = dict(r)
        markers = db.loads(row.get("markers"), [])
        frameworks = db.loads(row.get("frameworks"), [])
        technologies = db.loads(row.get("technologies"), [])
        languages = db.loads(row.get("languages"), [])
        modules = db.loads(row.get("modules"), [])
        for t in set(frameworks + technologies):
            tech[t] += 1
        for lang in set(languages):
            langs[lang] += 1
        latest_analysis = db.query_one(
            "SELECT id, status, stage, progress, updated_at, report FROM project_analyses WHERE local_project_id=? ORDER BY id DESC LIMIT 1",
            (row["id"],),
        )
        report = db.loads(latest_analysis["report"], {}) if latest_analysis else {}
        issues = report.get("issues") or []
        tests = report.get("tests") or {}
        arch = report.get("architecture") or {}
        last_change = db.query_one("SELECT detected_at, summary FROM project_changes WHERE local_project_id=? ORDER BY id DESC LIMIT 1", (row["id"],))
        row["last_change_at"] = last_change["detected_at"] if last_change else None
        row["last_change_summary"] = last_change["summary"] if last_change else ""
        activity_at, activity_source = _latest_activity(row)
        age = age_days(activity_at)
        proj = db.query_one("SELECT id, name, status, priority, due_date FROM projects WHERE id=?", (row["imported_project_id"],)) if row.get("imported_project_id") else None
        local_out.append({
            "id": row["id"], "name": row["name"], "path": row["path"], "directory_id": row["directory_id"],
            "directory_path": dir_paths.get(row["directory_id"], ""), "rel_path": row.get("rel_path", ""),
            "app_type": row.get("app_type") or "", "languages": languages, "frameworks": frameworks,
            "technologies": technologies, "markers": markers, "is_monorepo": bool(row.get("is_monorepo")),
            "modules_count": len(modules), "file_count": row.get("file_count") or 0,
            "git_present": bool(row.get("git_present")), "git_branch": row.get("git_branch") or "",
            "git_last_commit_at": row.get("git_last_commit_at"), "last_modified_at": row.get("last_modified_at"),
            "description": row.get("description") or "", "imported_project_id": row.get("imported_project_id"),
            "imported_project": proj, "analysis_status": row.get("analysis_status") or "pending",
            "analysis": {"id": latest_analysis["id"], "status": latest_analysis["status"], "stage": latest_analysis["stage"],
                         "progress": latest_analysis["progress"], "updated_at": latest_analysis["updated_at"]} if latest_analysis else None,
            "analysis_summary": report.get("summary") or "", "architecture": arch.get("pattern") or "",
            "architecture_confidence": arch.get("confidence") or "", "has_tests": bool(tests.get("has_tests")),
            "issues_count": len(issues), "issues": issues[:5], "suggestions_count": len(report.get("suggestions") or []),
            "last_activity_at": activity_at, "last_activity_source": activity_source, "inactive_days": age,
            "preview": bool(report), "changes_count": db.query_one("SELECT COUNT(*) AS n FROM project_changes WHERE local_project_id=?", (row["id"],))["n"],
            "last_change_summary": row["last_change_summary"],
        })

    # Management projects (including manual projects without local reference)
    project_rows = db.query("SELECT * FROM projects ORDER BY updated_at DESC")
    projects_out: list[dict] = []
    for p in project_rows:
        stats = db.query_one(
            """SELECT COUNT(*) AS total, SUM(CASE WHEN status='done' THEN 1 ELSE 0 END) AS done,
                      SUM(CASE WHEN status != 'done' AND due_date IS NOT NULL AND due_date < date('now') THEN 1 ELSE 0 END) AS overdue,
                      MIN(CASE WHEN status != 'done' AND due_date IS NOT NULL THEN due_date END) AS next_due
               FROM tasks WHERE project_id=?""", (p["id"],),
        ) or {}
        ms = db.query_one(
            """SELECT COUNT(*) AS total, SUM(CASE WHEN status='open' THEN 1 ELSE 0 END) AS open,
                      MIN(CASE WHEN status='open' AND due_date IS NOT NULL THEN due_date END) AS next_due
               FROM milestones WHERE project_id=?""", (p["id"],),
        ) or {}
        total = int(stats.get("total") or 0)
        done = int(stats.get("done") or 0)
        overdue = int(stats.get("overdue") or 0)
        local = next((x for x in local_out if x["imported_project_id"] == p["id"]), None)
        problem_count = overdue + (local["issues_count"] if local else 0) + (1 if local and local["analysis_status"] == "error" else 0)
        projects_out.append({
            "id": p["id"], "name": p["name"], "description": p.get("description") or "",
            "category": p.get("category") or "", "status": p["status"], "priority": p["priority"],
            "start_date": p.get("start_date"), "due_date": p.get("due_date"), "source_type": p.get("source_type") or "manual",
            "source_path": p.get("source_path"), "updated_at": p["updated_at"],
            "management": {
                "task_total": total, "task_done": done, "task_overdue": overdue,
                "progress": round(done / total * 100) if total else 0, "next_due": stats.get("next_due"),
                "milestones_total": int(ms.get("total") or 0), "milestones_open": int(ms.get("open") or 0),
                "next_milestone": ms.get("next_due"),
            },
            "code": local,
            "problem_count": problem_count,
            "has_problems": problem_count > 0,
            "inactive_days": local["inactive_days"] if local else age_days(p["updated_at"]),
        })

    # Stalled projects across discovered local projects + manual projects without local reference
    stalled: list[dict] = []
    for loc in local_out:
        if loc["inactive_days"] is not None and loc["inactive_days"] > stalled_days:
            stalled.append({"kind": "local", "id": loc["id"], "name": loc["name"], "path": loc["path"],
                            "last_activity_at": loc["last_activity_at"], "inactive_days": loc["inactive_days"],
                            "imported_project_id": loc["imported_project_id"]})
    linked_pids = {x["imported_project_id"] for x in local_out if x["imported_project_id"]}
    for p in projects_out:
        if p["id"] not in linked_pids and p["status"] in ("active", "planning", "on_hold"):
            age = age_days(p["updated_at"])
            if age is not None and age > stalled_days:
                stalled.append({"kind": "project", "id": p["id"], "name": p["name"], "path": p["source_path"],
                                "last_activity_at": p["updated_at"], "inactive_days": age, "imported_project_id": p["id"]})
    stalled.sort(key=lambda x: -(x["inactive_days"] or 0))

    problems = [x for x in local_out if x["issues_count"] > 0 or x["analysis_status"] == "error"]
    for p in projects_out:
        if p["management"]["task_overdue"] > 0 and not (p["code"] and (p["code"]["issues_count"] > 0 or p["code"]["analysis_status"] == "error")):
            problems.append({"kind": "project", "id": p["id"], "name": p["name"], "issue_count": p["management"]["task_overdue"],
                             "issues": [{"severity": "warning", "title": f"{p['management']['task_overdue']} tarefa(s) em atraso", "detail": "Prazos de tarefas já passaram."}],
                             "imported_project_id": p["id"]})
    recent_changes = db.query(
        """SELECT pc.*, lp.name AS project_name, lp.path AS project_path
           FROM project_changes pc JOIN local_projects lp ON lp.id=pc.local_project_id
           WHERE lp.ignored=0 ORDER BY pc.id DESC LIMIT 20"""
    )
    for c in recent_changes:
        c["is_config"] = bool(c["is_config"])
        c["is_structural"] = bool(c["is_structural"])
    cutoff = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat(timespec="seconds")
    changes_7d = db.query_one("SELECT COUNT(*) AS n FROM project_changes WHERE detected_at >= ?", (cutoff,))["n"]
    status_counts = Counter(x["analysis_status"] for x in local_out)
    activity_limit = (datetime.now(timezone.utc) - timedelta(days=stalled_days)).isoformat(timespec="seconds")
    recent_active = [x for x in local_out if x["last_activity_at"] and str(x["last_activity_at"]) >= activity_limit[:19]]
    return {
        "generated_at": db.now(), "stalled_days": stalled_days,
        "kpi": {
            "discovered_projects": len(local_out),
            "imported_projects": sum(1 for x in local_out if x["imported_project_id"]),
            "active_projects": sum(1 for p in projects_out if p["status"] == "active"),
            "management_projects": len(projects_out),
            "recent_active_projects": len(recent_active),
            "stalled_projects": len(stalled),
            "projects_with_problems": len(problems),
            "directories": len(dirs),
            "changes_last_7d": changes_7d,
            "analyses_done": status_counts.get("done", 0),
            "analyses_running": status_counts.get("running", 0),
            "analyses_pending": status_counts.get("pending", 0),
            "analyses_error": status_counts.get("error", 0),
        },
        "tech_counts": [{"name": k, "count": v} for k, v in tech.most_common(30)],
        "language_counts": [{"name": k, "count": v} for k, v in langs.most_common(20)],
        "directory_distribution": [
            {"id": d["id"], "path": d["path"], "label": d.get("label") or "", "enabled": d["enabled"],
             "exists": d["exists"], "watching": d["watching"], "last_scan_at": d.get("last_scan_at"),
             "projects": sum(1 for x in local_out if x["directory_id"] == d["id"]),
             "imported": sum(1 for x in local_out if x["directory_id"] == d["id"] and x["imported_project_id"]),
             "analysis_status": dict(Counter(x["analysis_status"] for x in local_out if x["directory_id"] == d["id"]))}
            for d in dirs
        ],
        "analysis_status": {k: status_counts.get(k, 0) for k in ("pending", "running", "done", "error")},
        "projects": projects_out,
        "local_projects": local_out,
        "stalled": stalled[:30],
        "problems": problems[:30],
        "recent_changes": recent_changes,
    }
