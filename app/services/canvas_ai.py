"""Deterministic canvas command planner.

Turns natural-language canvas commands into a *preview plan* of structural
changes. Nothing is written until the user approves the plan (apply endpoint).
This works fully offline and never invents data: task, milestone and metric
content comes from the database.
"""
from __future__ import annotations

import hashlib
import re
import unicodedata
import uuid
from datetime import datetime


def _fold(text: str) -> str:
    """Lowercase and strip accents so commands work with or without diacritics."""
    norm = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in norm if not unicodedata.combining(c)).lower()

from .. import db
from .store import get_board

COLORS = {
    "slate": "#1e293b", "indigo": "#312e81", "violet": "#3b0764", "emerald": "#064e3b",
    "amber": "#78350f", "rose": "#881337", "sky": "#0c4a6e", "zinc": "#27272a",
}


def _nid() -> str:
    return "n-" + uuid.uuid4().hex[:10]


def _eid() -> str:
    return "e-" + uuid.uuid4().hex[:10]


def _node(type_: str, x: float, y: float, w: float, h: float, data: dict, z: int = 1) -> dict:
    return {"id": _nid(), "type": type_, "x": x, "y": y, "width": w, "height": h, "data": data, "z": z}


def _month(d: str | None) -> str:
    return (d or "")[:7] if d else "Sem data"


def _project(pid: int | None) -> dict | None:
    if not pid:
        return None
    return db.query_one("SELECT * FROM projects WHERE id=?", (pid,))


def _existing_nodes(board_id: int) -> list[dict]:
    rows = db.query("SELECT * FROM canvas_nodes WHERE board_id=?", (board_id,))
    for r in rows:
        r["data"] = db.loads(r["data"], {})
    return rows


def _max_y(nodes: list[dict]) -> float:
    return max((n["y"] + n["height"] for n in nodes), default=0) + 120


def _grid_moves(nodes: list[dict], start_x=80.0, start_y=80.0, cols: int = 4, gap_x=60, gap_y=60) -> list[dict]:
    ordered = sorted(nodes, key=lambda n: (n["y"], n["x"]))
    moves, x, y, row_h = [], start_x, start_y, 0.0
    for i, n in enumerate(ordered):
        col = i % cols
        if col == 0 and i > 0:
            y += row_h + gap_y
            row_h = 0
            x = start_x
        moves.append({"id": n["id"], "x": x, "y": y})
        x += n["width"] + gap_x
        row_h = max(row_h, n["height"])
    return moves


def plan(board_id: int, command: str, project_id: int | None = None, selection: list[str] | None = None) -> dict:
    cmd = (command or "").strip()
    low = _fold(cmd)
    board = get_board(board_id)
    nodes = board["nodes"]
    selection = selection or []
    pid = project_id or board["board"].get("project_id")
    base_y = _max_y(nodes) if nodes else 80.0

    def result(kind: str, summary: str, creates=None, moves=None, edges=None, notes=""):
        return {
            "plan_id": hashlib.sha1(f"{board_id}{cmd}{datetime.now().isoformat()}".encode()).hexdigest()[:10],
            "kind": kind, "command": cmd, "summary": summary,
            "creates": creates or [], "moves": moves or [], "edges": edges or [], "notes": notes,
        }

    # 0) Local project diagrams (Sprint 3) — derived from the technical analysis of the project folder
    if pid:
        lp = db.query_one("SELECT id FROM local_projects WHERE imported_project_id=?", (pid,))
        if lp:
            local_kind = None
            if re.search(r"arquitetura|architecture|diagrama de modulos|mapa de modulos", low):
                local_kind = "architecture"
            elif re.search(r"mapa de dependencias|dependencias do (projeto|codigo|local)|grafo de dependencias", low):
                local_kind = "dependencies"
            elif re.search(r"funcionalidades|mapa de features|feature map", low):
                local_kind = "features"
            elif re.search(r"fluxograma|flowchart", low):
                local_kind = "flowchart"
            elif re.search(r"plano de implementa", low):
                local_kind = "implementation"
            if local_kind:
                from . import local_canvas
                try:
                    return local_canvas.plan(board_id, lp["id"], local_kind)
                except ValueError as exc:
                    return result("error", str(exc))

    # 1) SWOT
    if re.search(r"\bswot\b|forcas.*fraquezas|matriz", low):
        w, h, g = 300, 220, 24
        items = [("heading", "Matriz SWOT", 0, 0, 520, 60, {"text": "Matriz SWOT", "color": COLORS["slate"]})]
        quads = [("Forças", COLORS["emerald"]), ("Fraquezas", COLORS["rose"]), ("Oportunidades", COLORS["sky"]), ("Ameaças", COLORS["amber"])]
        for i, (title, color) in enumerate(quads):
            col, row = i % 2, i // 2
            items.append(("sticky", title, 80 + col * (w + g), base_y + 80 + row * (h + g), w, h,
                          {"text": title + "\n\n- ", "color": color}))
        creates = [_node(t, x, y, ww, hh, d) for t, _, x, y, ww, hh, d in items]
        return result("swot", "Criar matriz SWOT (4 quadrantes editáveis).", creates,
                      notes="Preencha cada quadrante com base em dados do projeto ou notas existentes.")

    # 2) Roadmap / timeline from project milestones or tasks
    if re.search(r"roadmap|cronograma|timeline|plano de implementa|road map", low):
        if not pid:
            return result("error", "Selecione um projeto para gerar o roadmap a partir de milestones e tarefas.")
        p = _project(pid)
        if not p:
            return result("error", "Projeto não encontrado.")
        milestones = db.query("SELECT * FROM milestones WHERE project_id=? ORDER BY COALESCE(due_date,'9999')", (pid,))
        tasks = db.query("SELECT * FROM tasks WHERE project_id=? AND due_date IS NOT NULL ORDER BY due_date", (pid,))
        buckets: dict[str, list[dict]] = {}
        for m in milestones:
            buckets.setdefault(_month(m["due_date"]), []).append({
                "type": "milestone", "title": m["title"], "status": m["status"], "due_date": m["due_date"], "id": m["id"],
            })
        if not milestones:
            for t in tasks:
                buckets.setdefault(_month(t["due_date"]), []).append({
                    "type": "task", "title": t["title"], "status": t["status"], "priority": t["priority"],
                    "due_date": t["due_date"], "id": t["id"],
                })
        if not buckets:
            return result("error", "Este projeto não tem milestones nem tarefas com data. Adicione datas primeiro.")
        creates = [_node("heading", 80, base_y, 560, 64, {"text": f"Roadmap — {p['name']}", "color": COLORS["indigo"]})]
        col_w = 320
        for ci, (month, items) in enumerate(sorted(buckets.items())):
            x = 80 + ci * col_w
            creates.append(_node("heading", x, base_y + 100, col_w - 40, 52, {"text": f"📅 {month}", "color": COLORS["slate"]}))
            for ri, it in enumerate(items):
                is_ms = it["type"] == "milestone"
                color = COLORS["violet"] if is_ms else (COLORS["emerald"] if it["status"] == "done" else COLORS["sky"])
                text = f"{'◆ MILESTONE' if is_ms else '• TASK'}  {it['title']}\n{it['due_date'] or 'sem data'} · {it['status']}"
                creates.append(_node("sticky", x, base_y + 172 + ri * 140, col_w - 40, 118,
                                     {"text": text, "color": color, "refTaskId": it["id"] if it["type"] == "task" else None,
                                      "refMilestoneId": it["id"] if is_ms else None}))
        return result("roadmap", f"Criar roadmap de '{p['name']}' com {sum(len(v) for v in buckets.values())} item(ns) em {len(buckets)} período(s).", creates)

    # 3) Kanban from project tasks
    if re.search(r"kanban|quadro de tarefas", low):
        if not pid:
            return result("error", "Selecione um projeto para gerar o kanban a partir das tarefas.")
        p = _project(pid)
        tasks = db.query("SELECT * FROM tasks WHERE project_id=? ORDER BY priority", (pid,))
        if not tasks:
            return result("error", "Este projeto não tem tarefas.")
        cols = [("todo", "A fazer", COLORS["slate"]), ("in_progress", "Em progresso", COLORS["sky"]),
                ("blocked", "Bloqueado", COLORS["rose"]), ("done", "Concluído", COLORS["emerald"])]
        creates = [_node("heading", 80, base_y, 560, 64, {"text": f"Kanban — {p['name']}", "color": COLORS["indigo"]})]
        for ci, (status, label, color) in enumerate(cols):
            x = 80 + ci * 300
            creates.append(_node("heading", x, base_y + 100, 260, 52, {"text": f"{label} ({sum(1 for t in tasks if t['status'] == status)})", "color": COLORS["slate"]}))
            for ri, t in enumerate([t for t in tasks if t["status"] == status]):
                creates.append(_node("task", x, base_y + 172 + ri * 130, 260, 110,
                                     {"title": t["title"], "status": t["status"], "priority": t["priority"],
                                      "taskId": t["id"], "due_date": t["due_date"], "color": color}))
        return result("kanban", f"Criar kanban de '{p['name']}' com {len(tasks)} tarefa(s).", creates)

    # 4) Chart
    if re.search(r"grafic|chart|evolucao|produtividade|distribui", low):
        metric = "weekly_completed"
        if re.search(r"prioridade", low):
            metric = "task_priority"
        elif re.search(r"estado|status", low):
            metric = "task_status"
        elif re.search(r"projeto", low) and re.search(r"progresso", low):
            metric = "project_progress"
        elif re.search(r"respons|equipa|carga", low):
            metric = "workload"
        elif re.search(r"planeado|real|sa[úu]de", low):
            metric = "project_health"
        elif re.search(r"tarefa", low):
            metric = "tasks_by_project"
        titles = {
            "weekly_completed": "Tarefas concluídas por semana", "task_priority": "Distribuição de prioridades",
            "task_status": "Tarefas por estado", "project_progress": "Progresso por projeto",
            "workload": "Carga por responsável", "project_health": "Progresso real vs planeado",
            "tasks_by_project": "Tarefas por projeto",
        }
        n = _node("chart", 80, base_y, 520, 340, {"title": titles[metric], "metric": metric, "color": COLORS["indigo"]})
        return result("chart", f"Criar gráfico '{titles[metric]}' ligado aos dados reais.", [n],
                      notes="O gráfico atualiza quando os dados dos projetos mudam.")

    # 5) Organize / reorganize board
    if re.search(r"organiza|reorganiza|arruma|grelha|grid|leitura", low):
        moves = _grid_moves(nodes, cols=4)
        return result("organize", f"Organizar {len(nodes)} elemento(s) em grelha (4 colunas), por ordem de leitura.", moves=moves)

    # 6) Dependencies between project tasks
    if re.search(r"dependencia|dependencias|conecta.*tarefa", low):
        if not pid:
            return result("error", "Selecione um projeto para identificar dependências entre tarefas.")
        p = _project(pid)
        tasks = db.query("SELECT * FROM tasks WHERE project_id=?", (pid,))
        deps = db.query("SELECT d.* FROM task_dependencies d JOIN tasks t ON t.id=d.task_id WHERE t.project_id=?", (pid,))
        if not tasks:
            return result("error", "Este projeto não tem tarefas.")
        creates = [_node("heading", 80, base_y, 560, 64, {"text": f"Dependências — {p['name']}", "color": COLORS["indigo"]})]
        pos: dict[int, tuple[float, float]] = {}
        for i, t in enumerate(tasks):
            col, row = i % 4, i // 4
            x, y = 80 + col * 300, base_y + 110 + row * 160
            pos[t["id"]] = (x, y)
            creates.append(_node("task", x, y, 260, 110,
                                 {"title": t["title"], "status": t["status"], "priority": t["priority"],
                                  "taskId": t["id"], "color": COLORS["emerald"] if t["status"] == "done" else COLORS["sky"]}))
        # Resolve via lookup of created nodes: map taskId -> node id
        by_task = {n["data"].get("taskId"): n["id"] for n in creates if n["type"] == "task"}
        edges = [{"id": _eid(), "source": by_task.get(d["task_id"]), "target": by_task.get(d["depends_on_task_id"]),
                  "label": "depende de"} for d in deps if by_task.get(d["task_id"]) and by_task.get(d["depends_on_task_id"])]
        return result("dependencies", f"Mostrar {len(tasks)} tarefa(s) e {len(edges)} dependência(s) de '{p['name']}'.", creates, edges=edges)

    # 7) Ideas/stickies -> plan (creates real tasks or task cards)
    if re.search(r"ideias|plano de implementa|subtarefa|divide|transforma", low):
        picked = [n for n in nodes if n["id"] in selection] if selection else [n for n in nodes if n["type"] == "sticky"]
        ideas = []
        for n in picked:
            for line in str(n["data"].get("text", "")).splitlines():
                line = re.sub(r"^[\s\-\*•]+", "", line).strip()
                if line:
                    ideas.append(line)
        if not ideas:
            return result("error", "Não encontrei notas/ideias. Selecione sticky notes ou escreva ideias no canvas.")
        creates = [_node("heading", 80, base_y, 560, 64, {"text": "Plano de implementação", "color": COLORS["indigo"]})]
        for i, idea in enumerate(ideas[:24]):
            creates.append(_node("task", 80 + (i % 3) * 300, base_y + 100 + (i // 3) * 130, 260, 110,
                                 {"title": idea[:120], "status": "todo", "priority": "medium", "color": COLORS["sky"]}))
        for i in range(len(creates) - 1):
            creates[i + 1]["data"].setdefault("order", i + 1)
        return result("ideas_to_tasks", f"Transformar {len(ideas)} ideia(s) em {min(len(ideas), 24)} cartão(ões) de tarefa.", creates)

    return result("unknown", "Comando não reconhecido. Exemplos: 'cria uma matriz SWOT', 'organiza este projeto numa roadmap', "
                             "'cria um gráfico de evolução', 'identifica dependências entre tarefas', 'transforma estas ideias num plano', 'reorganiza este canvas'.")


def apply(board_id: int, payload: dict) -> dict:
    """Apply a previously previewed plan. Backend validates every action."""
    if not db.query_one("SELECT id FROM boards WHERE id=?", (board_id,)):
        raise ValueError("Board not found")
    creates = payload.get("creates") or []
    moves = payload.get("moves") or []
    edges = payload.get("edges") or []
    t = db.now()
    applied_nodes = 0
    with db.tx() as conn:
        for n in moves:
            cur = conn.execute("SELECT id FROM canvas_nodes WHERE id=? AND board_id=?", (n.get("id"), board_id)).fetchone()
            if cur:
                conn.execute("UPDATE canvas_nodes SET x=?, y=?, updated_at=? WHERE id=? AND board_id=?",
                             (float(n["x"]), float(n["y"]), t, n["id"], board_id))
                applied_nodes += 1
        for n in creates:
            if not isinstance(n, dict) or not n.get("type") or not n.get("id"):
                continue
            conn.execute(
                """INSERT INTO canvas_nodes(id, board_id, type, x, y, width, height, data, z, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET type=excluded.type, x=excluded.x, y=excluded.y, width=excluded.width,
                     height=excluded.height, data=excluded.data, updated_at=excluded.updated_at""",
                (str(n["id"]), board_id, str(n["type"]), float(n.get("x", 0)), float(n.get("y", 0)),
                 float(n.get("width", 240)), float(n.get("height", 140)), db.dumps(n.get("data") or {}),
                 int(n.get("z", 1)), t),
            )
            applied_nodes += 1
        for e in edges:
            if not isinstance(e, dict) or not e.get("source") or not e.get("target"):
                continue
            conn.execute(
                """INSERT INTO canvas_edges(id, board_id, source, target, label, data, updated_at)
                   VALUES (?,?,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET source=excluded.source, target=excluded.target, label=excluded.label,
                     data=excluded.data, updated_at=excluded.updated_at""",
                (str(e["id"]), board_id, str(e["source"]), str(e["target"]), str(e.get("label", "")),
                 db.dumps(e.get("data") or {}), t),
            )
        conn.execute("UPDATE boards SET updated_at=? WHERE id=?", (t, board_id))
    return {"ok": True, "applied_nodes": applied_nodes, "applied_edges": len(edges)}
