"""Deterministic project health analysis.

Every finding is computed from stored data. Each finding is labelled:
  fact     -> measured directly from database fields
  estimate -> derived with a simple rule (e.g. pace projection)
  forecast -> projection about the future
No finding invents progress. Evidence lists the exact rows used.
"""
from __future__ import annotations

import hashlib
from datetime import date, datetime, timedelta

from .. import db
from .store import data_version

ACTIVE_PROJECT_STATUSES = {"planning", "active", "on_hold"}


def _d(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return datetime.strptime(value[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def _iid(*parts) -> str:
    return "ins-" + hashlib.sha1("|".join(str(p) for p in parts).encode()).hexdigest()[:10]


def _finding(kind, severity, category, title, detail, reason, evidence, project_id=None):
    return {
        "id": _iid(category, title, project_id),
        "kind": kind,
        "severity": severity,
        "category": category,
        "title": title,
        "detail": detail,
        "reason": reason,
        "evidence": evidence,
        "project_id": project_id,
    }


def analyze() -> dict:
    today = date.today()
    projects = {p["id"]: p for p in db.query("SELECT * FROM projects")}
    tasks = db.query("SELECT * FROM tasks")
    milestones = db.query("SELECT * FROM milestones")
    deps = db.query("SELECT * FROM task_dependencies")
    risks = db.query("SELECT * FROM risks WHERE status='open'")
    task_by_id = {t["id"]: t for t in tasks}
    findings: list[dict] = []

    active_tasks = [t for t in tasks if t["status"] != "done"]

    # 1. Overdue tasks (fact)
    for t in active_tasks:
        due = _d(t["due_date"])
        if due and due < today:
            late = (today - due).days
            findings.append(_finding(
                "fact", "critical", "deadline",
                f"Tarefa atrasada: {t['title']}",
                f"Prazo {t['due_date']} passou há {late} dia(s). Estado atual: {t['status']}, progresso {t['progress']}%.",
                "due_date < hoje e status != done",
                [{"table": "tasks", "id": t["id"], "due_date": t["due_date"], "status": t["status"]}],
                t["project_id"],
            ))

    # 2. Blocked tasks (fact)
    for t in active_tasks:
        if t["status"] == "blocked":
            findings.append(_finding(
                "fact", "critical", "blocker",
                f"Tarefa bloqueada: {t['title']}",
                "A tarefa está marcada como bloqueada e precisa de intervenção.",
                "status = 'blocked'",
                [{"table": "tasks", "id": t["id"], "status": "blocked"}],
                t["project_id"],
            ))

    # 3. Waiting on unfinished dependency (fact)
    for dep in deps:
        task = task_by_id.get(dep["task_id"])
        pre = task_by_id.get(dep["depends_on_task_id"])
        if not task or not pre:
            continue
        if task["status"] != "done" and pre["status"] != "done":
            findings.append(_finding(
                "fact", "warning", "dependency",
                f"Dependência aberta: {task['title']} ← {pre['title']}",
                f"'{task['title']}' depende de '{pre['title']}', que ainda está em '{pre['status']}'.",
                "task_dependencies com pré-requisito não concluído",
                [{"table": "task_dependencies", "id": dep["id"]}],
                task["project_id"],
            ))

    # 4. Dependency order conflict (fact)
    for dep in deps:
        task = task_by_id.get(dep["task_id"])
        pre = task_by_id.get(dep["depends_on_task_id"])
        if not task or not pre:
            continue
        td, pd = _d(task["due_date"]), _d(pre["due_date"])
        if td and pd and pd > td:
            findings.append(_finding(
                "fact", "warning", "inconsistency",
                f"Ordem de prazos inválida: {pre['title']} termina depois de {task['title']}",
                f"'{task['title']}' termina a {task['due_date']}, mas depende de '{pre['title']}', que termina a {pre['due_date']}.",
                "due_date do pré-requisito > due_date da tarefa dependente",
                [{"table": "tasks", "id": task["id"]}, {"table": "tasks", "id": pre["id"]}],
                task["project_id"],
            ))

    # 5. Due soon (fact)
    horizon = today + timedelta(days=7)
    for t in active_tasks:
        due = _d(t["due_date"])
        if due and today <= due <= horizon:
            findings.append(_finding(
                "fact", "warning", "deadline",
                f"Prazo próximo: {t['title']}",
                f"Termina a {t['due_date']} ({(due - today).days} dia(s)) com progresso de {t['progress']}%.",
                "due_date entre hoje e hoje+7 dias e status != done",
                [{"table": "tasks", "id": t["id"], "due_date": t["due_date"], "progress": t["progress"]}],
                t["project_id"],
            ))

    # 6. Milestones (fact)
    for m in milestones:
        if m["status"] == "done":
            continue
        due = _d(m["due_date"])
        if not due:
            continue
        related = [t for t in active_tasks if t["milestone_id"] == m["id"]]
        if due < today:
            findings.append(_finding(
                "fact", "critical", "milestone",
                f"Milestone em atraso: {m['title']}",
                f"Data era {m['due_date']}. Ainda existem {len(related)} tarefa(s) aberta(s) associada(s).",
                "due_date < hoje e status != done",
                [{"table": "milestones", "id": m["id"], "due_date": m["due_date"]}],
                m["project_id"],
            ))
        elif due <= horizon and related:
            findings.append(_finding(
                "fact", "warning", "milestone",
                f"Milestone em risco: {m['title']}",
                f"Termina a {m['due_date']} e tem {len(related)} tarefa(s) aberta(s).",
                "due_date <= hoje+7 e existem tarefas abertas",
                [{"table": "milestones", "id": m["id"]}] + [{"table": "tasks", "id": t["id"]} for t in related],
                m["project_id"],
            ))

    # 7. Per-project checks
    for p in projects.values():
        if p["status"] not in ACTIVE_PROJECT_STATUSES:
            continue
        p_tasks = [t for t in tasks if t["project_id"] == p["id"]]
        done = [t for t in p_tasks if t["status"] == "done"]
        open_ = [t for t in p_tasks if t["status"] != "done"]
        p_due = _d(p["due_date"])

        if p_due and p_due < today and open_:
            findings.append(_finding(
                "fact", "critical", "project",
                f"Projeto fora do prazo: {p['name']}",
                f"Prazo do projeto era {p['due_date']} e restam {len(open_)} tarefa(s) aberta(s).",
                "due_date do projeto < hoje e tarefas abertas",
                [{"table": "projects", "id": p["id"], "due_date": p["due_date"]}],
                p["id"],
            ))

        if not p_tasks:
            findings.append(_finding(
                "fact", "info", "planning",
                f"Projeto sem tarefas: {p['name']}",
                "O projeto não tem tarefas. Defina tarefas para o plano ser mensurável.",
                "COUNT(tasks) = 0",
                [{"table": "projects", "id": p["id"]}],
                p["id"],
            ))

        # Planned vs actual (estimate)
        start = _d(p["start_date"])
        if start and p_due and p_due > start and p_tasks:
            total_span = (p_due - start).days
            elapsed = (today - start).days
            planned = max(0, min(100, round(elapsed / total_span * 100)))
            actual = round(len(done) / len(p_tasks) * 100)
            gap = actual - planned
            if gap <= -15:
                findings.append(_finding(
                    "estimate", "warning", "progress",
                    f"Progresso abaixo do plano: {p['name']}",
                    f"Progresso real {actual}% (tarefas concluídas) vs {planned}% esperado pelo calendário. Diferença: {gap} pontos.",
                    "real = concluídas/total; esperado = tempo decorrido/prazo",
                    [{"table": "projects", "id": p["id"]}, {"done": len(done), "total": len(p_tasks)}],
                    p["id"],
                ))
            elif gap >= 15:
                findings.append(_finding(
                    "estimate", "opportunity", "progress",
                    f"Progresso acima do plano: {p['name']}",
                    f"Progresso real {actual}% vs {planned}% esperado (+{gap} pontos). Pode antecipar entregas ou rever prazos.",
                    "real = concluídas/total; esperado = tempo decorrido/prazo",
                    [{"table": "projects", "id": p["id"]}, {"done": len(done), "total": len(p_tasks)}],
                    p["id"],
                ))

        # Forecast: pace over last 30 days (forecast)
        if open_ and done:
            cutoff = today - timedelta(days=30)
            recent_done = [t for t in done if t.get("completed_at") and _d(t["completed_at"]) and _d(t["completed_at"]) >= cutoff]
            pace = len(recent_done) / 30.0  # tasks per day
            if pace > 0:
                days_needed = round(len(open_) / pace)
                est = today + timedelta(days=days_needed)
                over = p_due and est > p_due
                findings.append(_finding(
                    "forecast", "warning" if over else "info", "forecast",
                    f"Previsão de conclusão: {p['name']} → {est.isoformat()}",
                    f"{len(recent_done)} tarefa(s) concluída(s) nos últimos 30 dias ({pace:.2f}/dia). "
                    f"{len(open_)} abertas implicam ~{days_needed} dia(s) a este ritmo."
                    + (f" Prazo planeado: {p['due_date']} — previsão excede o prazo." if over else
                       (f" Dentro do prazo planeado ({p['due_date']})." if p_due else "")),
                    "ritmo = concluídas nos últimos 30 dias / 30; dias = abertas / ritmo",
                    [{"table": "projects", "id": p["id"]}, {"recent_done": len(recent_done), "open": len(open_)}],
                    p["id"],
                ))

        # Stalled (fact)
        updates = [t["updated_at"] for t in p_tasks if t.get("updated_at")] + [p["updated_at"]]
        last = max((_d(u) for u in updates if _d(u)), default=None)
        if last and (today - last).days >= 14 and open_:
            findings.append(_finding(
                "fact", "opportunity", "activity",
                f"Projeto sem atividade: {p['name']}",
                f"Sem alterações há {(today - last).days} dias e com {len(open_)} tarefa(s) aberta(s).",
                "último updated_at >= 14 dias atrás",
                [{"table": "projects", "id": p["id"], "updated_at": p["updated_at"]}],
                p["id"],
            ))

        # Unassigned high-priority (fact)
        unassigned = [t for t in open_ if t["priority"] in ("high", "critical") and not t["assignee"]]
        if unassigned:
            findings.append(_finding(
                "fact", "warning", "planning",
                f"{len(unassigned)} tarefa(s) prioritária(s) sem responsável em {p['name']}",
                "Tarefas de prioridade alta/crítica sem assignee.",
                "priority in (high, critical) AND assignee = '' AND status != done",
                [{"table": "tasks", "id": t["id"], "title": t["title"]} for t in unassigned],
                p["id"],
            ))

        # High risks (fact)
        for r in [r for r in risks if r["project_id"] == p["id"] and r["likelihood"] * r["impact"] >= 15]:
            findings.append(_finding(
                "fact", "warning", "risk",
                f"Risco elevado: {r['title']}",
                f"Probabilidade {r['likelihood']}/5 × Impacto {r['impact']}/5 = {r['likelihood'] * r['impact']}/25. Mitigação: {r['mitigation'] or 'não definida'}.",
                "likelihood × impact >= 15",
                [{"table": "risks", "id": r["id"]}],
                p["id"],
            ))

        # Forecast: missing dates (fact)
        if open_ and not p_due:
            findings.append(_finding(
                "fact", "info", "planning",
                f"Projeto sem prazo definido: {p['name']}",
                "Defina um prazo para permitir comparar progresso planeado e real.",
                "projects.due_date IS NULL",
                [{"table": "projects", "id": p["id"]}],
                p["id"],
            ))

    # 8. Workload concentration (estimate)
    by_assignee: dict[str, int] = {}
    for t in active_tasks:
        if t["assignee"]:
            by_assignee[t["assignee"]] = by_assignee.get(t["assignee"], 0) + 1
    total_assigned = sum(by_assignee.values())
    for name, count in sorted(by_assignee.items(), key=lambda kv: -kv[1]):
        if total_assigned >= 3 and count / total_assigned > 0.6:
            findings.append(_finding(
                "estimate", "warning", "workload",
                f"Carga concentrada em {name}",
                f"{count} de {total_assigned} tarefa(s) abertas atribuídas ({round(count / total_assigned * 100)}%). Considere redistribuir.",
                "tarefa(s) abertas por assignee > 60% do total atribuído",
                [{"assignee": name, "open_tasks": count}],
            ))

    order = {"critical": 0, "warning": 1, "opportunity": 2, "info": 3}
    findings.sort(key=lambda f: (order.get(f["severity"], 9), f["project_id"] or 0, f["title"]))

    counts = {k: sum(1 for f in findings if f["severity"] == k) for k in order}
    kinds = {k: sum(1 for f in findings if f["kind"] == k) for k in ("fact", "estimate", "forecast")}
    summary = {
        "projects": len(projects),
        "active_projects": sum(1 for p in projects.values() if p["status"] in ACTIVE_PROJECT_STATUSES),
        "open_tasks": len(active_tasks),
        "done_tasks": sum(1 for t in tasks if t["status"] == "done"),
        "overdue_tasks": sum(1 for f in findings if f["category"] == "deadline" and f["title"].startswith("Tarefa atrasada")),
        "counts": counts,
        "kinds": kinds,
    }
    return {"generated_at": datetime.now().isoformat(timespec="seconds"), "data_version": data_version(),
            "summary": summary, "findings": findings}


def run(trigger: str = "manual", force: bool = False) -> dict:
    ver = data_version()
    if not force:
        last = db.query_one("SELECT * FROM insight_runs ORDER BY id DESC LIMIT 1")
        if last and last["data_version"] == ver:
            cached = db.loads(last["payload"])
            cached["cached"] = True
            return cached
    result = analyze()
    result["cached"] = False
    db.execute("INSERT INTO insight_runs(trigger, data_version, payload, created_at) VALUES (?,?,?,?)",
               (trigger, ver, db.dumps(result), db.now()))
    # Keep only the last 30 runs
    db.execute("DELETE FROM insight_runs WHERE id NOT IN (SELECT id FROM insight_runs ORDER BY id DESC LIMIT 30)")
    return result
