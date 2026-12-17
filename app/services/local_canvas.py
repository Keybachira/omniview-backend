"""Turn a local project's technical analysis into canvas diagram plans (preview -> approved apply)."""
from __future__ import annotations

import hashlib
import uuid
from datetime import datetime

from .. import db
from .local_analysis import get_analysis
from .store import workspace_id

COLORS = {
    "slate": "#1e293b", "indigo": "#312e81", "violet": "#3b0764", "emerald": "#064e3b",
    "amber": "#78350f", "rose": "#881337", "sky": "#0c4a6e", "zinc": "#27272a",
}
KINDS = {
    "architecture": "Diagrama de arquitetura",
    "modules": "Diagrama de módulos",
    "dependencies": "Mapa de dependências",
    "roadmap": "Roadmap",
    "implementation": "Plano de implementação",
    "features": "Mapa de funcionalidades",
    "flowchart": "Fluxograma",
}


def _nid() -> str:
    return "n-" + uuid.uuid4().hex[:10]


def _eid() -> str:
    return "e-" + uuid.uuid4().hex[:10]


def _node(type_: str, x: float, y: float, w: float, h: float, data: dict) -> dict:
    return {"id": _nid(), "type": type_, "x": x, "y": y, "width": w, "height": h, "data": data, "z": 1}


def _link(src: str, dst: str, label: str = "") -> dict:
    return {"id": _eid(), "source": src, "target": dst, "label": label}


def _base_y(board_id: int) -> float:
    rows = db.query("SELECT y, height FROM canvas_nodes WHERE board_id=?", (board_id,))
    return max((float(r["y"]) + float(r["height"]) for r in rows), default=0) + 120 if rows else 80.0


def _plan(board_id: int, kind: str, command: str, summary: str, creates: list[dict], edges: list[dict], notes: str = "") -> dict:
    return {
        "plan_id": hashlib.sha1(f"{board_id}{kind}{command}{datetime.now().isoformat()}".encode()).hexdigest()[:10],
        "kind": f"local_{kind}", "command": command, "summary": summary,
        "creates": creates, "moves": [], "edges": edges, "notes": notes,
    }


def _stack_text(report: dict) -> str:
    stack = report.get("stack") or {}
    langs = ", ".join(x["name"] for x in (stack.get("languages") or [])[:4]) or "n/d"
    fw = ", ".join((stack.get("frameworks") or [])[:6]) or "nenhum"
    return f"Linguagens: {langs}\nFrameworks: {fw}"


def _modules_list(report: dict) -> list[dict]:
    mods = report.get("modules") or []
    if mods:
        return mods
    out = []
    for g in (report.get("structure") or {}).get("top_level") or []:
        if g.get("name") and g.get("name") != "(raiz)" and g.get("files"):
            out.append({"name": g["name"], "path": g["name"], "kind": "folder", "files": g["files"]})
    return out


def _architecture(board_id: int, local: dict, report: dict, base: float) -> dict:
    name = report.get("name") or local["name"]
    creates: list[dict] = []
    edges: list[dict] = []
    heading = _node("heading", 80, base, 720, 64, {"text": f"Arquitetura — {name}", "color": COLORS["indigo"], "localProjectId": local["id"], "kind": "architecture"})
    creates.append(heading)
    arch = report.get("architecture") or {}
    root = _node("sticky", 80, base + 100, 300, 130, {
        "text": f"APLICAÇÃO\n{report.get('app_type') or local.get('app_type') or 'n/d'}\n\n{arch.get('pattern') or ''}",
        "color": COLORS["sky"], "localProjectId": local["id"],
    })
    creates.append(root)
    mods = _modules_list(report)[:9]
    if mods:
        for i, m in enumerate(mods):
            col, row = i % 3, i // 3
            x, y = 440 + col * 280, base + 100 + row * 155
            fw = ", ".join((m.get("frameworks") or [])[:3])
            extra = f"{m.get('files', '')} ficheiro(s)" if m.get("files") else (m.get("app_type") or m.get("kind") or "")
            node = _node("sticky", x, y, 250, 125, {
                "text": f"MÓDULO · {m.get('name', '?')}\n{m.get('path', '')}\n{extra}{(' · ' + fw) if fw else ''}".strip(),
                "color": COLORS["violet"] if m.get("kind") == "workspace" else COLORS["emerald"], "localProjectId": local["id"],
            })
            creates.append(node)
            edges.append(_link(root["id"], node["id"], "contém"))
    else:
        # No modules: show layers inferred from the report
        stack = _node("sticky", 440, base + 100, 280, 125, {"text": "STACK TÉCNICA\n" + _stack_text(report), "color": COLORS["violet"], "localProjectId": local["id"]})
        tests = report.get("tests") or {}
        test_node = _node("sticky", 440, base + 245, 280, 110, {
            "text": "TESTES\n" + ("Sim · " + ", ".join(tests.get("frameworks") or []) if tests.get("has_tests") else "Não foram detetados testes"),
            "color": COLORS["emerald"] if tests.get("has_tests") else COLORS["rose"], "localProjectId": local["id"],
        })
        docs = report.get("docs") or {}
        docs_node = _node("sticky", 80, base + 270, 300, 110, {
            "text": "DOCUMENTAÇÃO\n" + ("README: " + str(docs.get("readme_path") or "sim") if docs.get("readme_present") else "Sem README.md"),
            "color": COLORS["slate"], "localProjectId": local["id"],
        })
        creates += [stack, test_node, docs_node]
        edges += [_link(root["id"], stack["id"], "stack"), _link(root["id"], docs_node["id"], "documenta"), _link(root["id"], test_node["id"], "valida")]
    tests = report.get("tests") or {}
    git = report.get("git") or {}
    side = _node("sticky", 1240, base + 100, 280, 125, {
        "text": "QUALIDADE E GIT\nTestes: " + ("sim" if tests.get("has_tests") else "não") + "\nGit: " + ("sim · " + (git.get("branch") or "?") if git.get("present") else "não") + f"\n{len(report.get('issues') or [])} ponto(s) identificado(s)",
        "color": COLORS["amber"] if report.get("issues") else COLORS["emerald"], "localProjectId": local["id"],
    })
    creates.append(side)
    edges.append(_link(root["id"], side["id"], "estado"))
    notes = "Inferência baseada na análise técnica: " + (arch.get("pattern") or "estrutura detetada") + ". Nenhum comando foi executado."
    return _plan(board_id, "architecture", "arquitetura", f"Diagrama de arquitetura de '{name}' ({len(creates)} elementos).", creates, edges, notes)


def _modules(board_id: int, local: dict, report: dict, base: float) -> dict:
    name = report.get("name") or local["name"]
    creates = [_node("heading", 80, base, 720, 64, {"text": f"Módulos — {name}", "color": COLORS["indigo"], "localProjectId": local["id"], "kind": "modules"})]
    edges = []
    root = _node("shape", 80, base + 110, 240, 100, {"text": f"{name}\n{report.get('app_type') or ''}", "color": COLORS["sky"], "localProjectId": local["id"]})
    creates.append(root)
    mods = _modules_list(report)[:18]
    if not mods:
        creates.append(_node("sticky", 420, base + 100, 300, 100, {"text": "Nenhum módulo ou pasta com ficheiros foi detetado na análise.", "color": COLORS["slate"], "localProjectId": local["id"]}))
    for i, m in enumerate(mods):
        col, row = i % 3, i // 3
        x, y = 420 + col * 280, base + 100 + row * 140
        detail = f"{m.get('files', '')} ficheiro(s)" if m.get("files") else (m.get("app_type") or m.get("kind") or "módulo")
        node = _node("sticky", x, y, 250, 110, {
            "text": f"{m.get('name', '?')}\n{m.get('path', '')}\n{detail}".strip(),
            "color": COLORS["violet"] if m.get("kind") == "workspace" else COLORS["emerald"], "localProjectId": local["id"],
        })
        creates.append(node)
        edges.append(_link(root["id"], node["id"], "módulo"))
    return _plan(board_id, "modules", "modulos", f"Diagrama de módulos de '{name}' ({len(mods)} módulo(s)).", creates, edges,
                 "Módulos detetados na estrutura de pastas/manifestos do projeto.")


def _dependencies(board_id: int, local: dict, report: dict, base: float) -> dict:
    name = report.get("name") or local["name"]
    creates = [_node("heading", 80, base, 760, 64, {"text": f"Mapa de dependências — {name}", "color": COLORS["indigo"], "localProjectId": local["id"], "kind": "dependencies"})]
    edges = []
    root = _node("shape", 80, base + 100, 250, 100, {"text": f"{name}\n{report.get('app_type') or ''}", "color": COLORS["sky"], "localProjectId": local["id"]})
    creates.append(root)
    deps = report.get("dependencies") or {}
    groups = deps.get("by_ecosystem") or []
    if not groups or not deps.get("total"):
        creates.append(_node("sticky", 420, base + 100, 320, 100, {"text": "Nenhuma dependência declarada foi detetada nos manifestos.", "color": COLORS["slate"], "localProjectId": local["id"]}))
        return _plan(board_id, "dependencies", "dependencias", f"Mapa de dependências de '{name}' (sem dependências declaradas).", creates, edges,
                     "Dependências lidas dos manifestos. Nada foi instalado.")
    col_w, shown = 340, 0
    for ci, g in enumerate(groups[:5]):
        x = 420 + ci * col_w
        eco = str(g.get("ecosystem") or "Outro")
        head = _node("heading", x, base + 100, 300, 52, {"text": f"{eco} · {g.get('total', 0)}", "color": COLORS["slate"], "localProjectId": local["id"]})
        creates.append(head)
        edges.append(_link(root["id"], head["id"], "ecossistema"))
        for ri, d in enumerate((g.get("items") or [])[:8]):
            node = _node("sticky", x, base + 170 + ri * 82, 300, 68, {
                "text": f"{d['name']} {d.get('version') or ''}".strip() + ("  (dev)" if d.get("dev") else ""),
                "color": COLORS["amber"] if d.get("dev") else COLORS["emerald"], "localProjectId": local["id"],
            })
            creates.append(node)
            edges.append(_link(head["id"], node["id"], "depende de"))
            shown += 1
    return _plan(board_id, "dependencies", "dependencias", f"Mapa de dependências de '{name}' ({shown} dependência(s) mostrada(s) de {deps.get('total', 0)}).", creates, edges,
                 "Dependências lidas dos manifestos (produção a verde, desenvolvimento a âmbar). Nada foi instalado.")


def _roadmap(board_id: int, local: dict, report: dict, project: dict | None, base: float) -> dict:
    name = report.get("name") or local["name"]
    creates = [_node("heading", 80, base, 760, 64, {"text": f"Roadmap — {name}", "color": COLORS["indigo"], "localProjectId": local["id"], "kind": "roadmap"})]
    edges: list[dict] = []
    buckets: dict[str, list[tuple[str, str, str]]] = {}
    if project:
        for m in db.query("SELECT * FROM milestones WHERE project_id=? ORDER BY COALESCE(due_date,'9999')", (project["id"],)):
            key = (m.get("due_date") or "")[:7] or "Sem data"
            buckets.setdefault(key, []).append(("milestone", m["title"], f"{m.get('due_date') or 's/d'} · {m.get('status')}"))
        if not buckets:
            for t in db.query("SELECT * FROM tasks WHERE project_id=? AND due_date IS NOT NULL ORDER BY due_date", (project["id"],)):
                key = (t.get("due_date") or "")[:7] or "Sem data"
                buckets.setdefault(key, []).append(("task", t["title"], f"{t.get('due_date') or 's/d'} · {t.get('status')}"))
    inferred = False
    if not buckets:
        inferred = True
        sugg = report.get("suggestions") or []
        issues = report.get("issues") or []
        items = [s.get("title") or s.get("detail") for s in sugg] or [i.get("title") for i in issues]
        items = [str(x) for x in items if x]
        if not items:
            items = ["Validar o projeto manualmente (a análise não encontrou lacunas estruturais)."]
        third = max(1, (len(items) + 2) // 3)
        buckets = {"Agora": [], "Próximo": [], "Depois": []}
        for i, title in enumerate(items[:9]):
            phase = "Agora" if i < third else ("Próximo" if i < third * 2 else "Depois")
            buckets[phase].append(("sugestao", title, "sugestão da análise"))
    col_w = 330
    phase_heads: list[dict] = []
    for ci, (period, items) in enumerate(buckets.items()):
        x = 80 + ci * col_w
        head = _node("heading", x, base + 100, col_w - 40, 52, {"text": f"{'Fase' if inferred else 'Período'} · {period}", "color": COLORS["slate"], "localProjectId": local["id"]})
        creates.append(head)
        if ci > 0:
            edges.append(_link(phase_heads[-1]["id"], head["id"], "depois"))
        phase_heads.append(head)
        for ri, (kind, title, sub) in enumerate(items[:6]):
            color = COLORS["violet"] if kind == "milestone" else COLORS["emerald"] if kind == "task" else COLORS["amber"]
            creates.append(_node("sticky", x, base + 172 + ri * 130, col_w - 40, 112, {
                "text": f"{'◆ MILESTONE' if kind == 'milestone' else '• TAREFA' if kind == 'task' else '• SUGESTÃO'}  {title}\n{sub}",
                "color": color, "localProjectId": local["id"],
            }))
    notes = "Fases inferidas a partir das sugestões da análise; não representam datas planeadas." if inferred else "Roadmap baseado em milestones/tarefas com data do projeto."
    return _plan(board_id, "roadmap", "roadmap", f"Roadmap de '{name}' com {len(buckets)} coluna(s){' (fases inferidas)' if inferred else ''}.", creates, edges, notes)


def _implementation(board_id: int, local: dict, report: dict, base: float) -> dict:
    name = report.get("name") or local["name"]
    creates = [_node("heading", 80, base, 760, 64, {"text": f"Plano de implementação — {name}", "color": COLORS["indigo"], "localProjectId": local["id"], "kind": "implementation"})]
    edges: list[dict] = []
    sugg = list(report.get("suggestions") or [])
    phases = [("Fase 1 · Corrigir lacunas", COLORS["rose"]), ("Fase 2 · Melhorar qualidade", COLORS["sky"]), ("Fase 3 · Evoluir", COLORS["emerald"])]
    if not sugg:
        sugg = [{"title": "Validar manualmente", "detail": "A análise não identificou problemas estruturais. Definir próximos passos com a equipa.", "basis": "análise técnica"}]
    third = max(1, (len(sugg) + 2) // 3)
    heads = []
    for ci, (label, color) in enumerate(phases):
        x = 80 + ci * 350
        head = _node("heading", x, base + 100, 310, 52, {"text": label, "color": COLORS["slate"], "localProjectId": local["id"]})
        creates.append(head)
        heads.append(head)
        if ci > 0:
            edges.append(_link(heads[ci - 1]["id"], head["id"], "depois"))
        items = sugg[ci * third:(ci + 1) * third] if ci < 2 else sugg[2 * third:]
        if not items:
            continue
        for ri, s in enumerate(items[:5]):
            creates.append(_node("task", x, base + 172 + ri * 135, 310, 115, {
                "title": str(s.get("title") or "Ação")[:120], "status": "todo", "priority": "high" if ci == 0 else "medium",
                "color": color, "localProjectId": local["id"], "detail": str(s.get("basis") or "")[:160],
            }))
    return _plan(board_id, "implementation", "plano de implementação", f"Plano de implementação de '{name}' com {len(sugg)} ação(ões) sugerida(s) pela análise.", creates, edges,
                 "Sugestões determinísticas baseadas nos pontos identificados. Nada foi alterado no projeto original.")


def _features(board_id: int, local: dict, report: dict, project: dict | None, base: float) -> dict:
    name = report.get("name") or local["name"]
    creates = [_node("heading", 80, base, 760, 64, {"text": f"Mapa de funcionalidades — {name} (inferido)", "color": COLORS["indigo"], "localProjectId": local["id"], "kind": "features"})]
    edges: list[dict] = []
    root = _node("shape", 80, base + 100, 240, 96, {"text": f"{name}\n{report.get('app_type') or ''}", "color": COLORS["sky"], "localProjectId": local["id"]})
    creates.append(root)
    scripts = ((report.get("scripts") or {}).get("items") or [])[:8]
    mods = _modules_list(report)[:6]
    cards: list[tuple[str, str, str]] = []
    for s in scripts:
        cards.append((f"Script · {s.get('name')}", f"{s.get('command') or ''}"[:120], COLORS["emerald"]))
    for m in mods:
        cards.append((f"Módulo · {m.get('name')}", str(m.get("path") or ""), COLORS["violet"]))
    if not cards and project:
        for t in db.query("SELECT title, status FROM tasks WHERE project_id=? LIMIT 6", (project["id"],)):
            cards.append((f"Tarefa · {t['title']}"[:80], str(t.get("status") or ""), COLORS["sky"]))
        for o in db.query("SELECT title, status FROM objectives WHERE project_id=? LIMIT 6", (project["id"],)):
            cards.append((f"Objetivo · {o['title']}"[:80], str(o.get("status") or ""), COLORS["emerald"]))
        for ms in db.query("SELECT title, status FROM milestones WHERE project_id=? LIMIT 6", (project["id"],)):
            cards.append((f"Milestone · {ms['title']}"[:80], str(ms.get("status") or ""), COLORS["violet"]))
    if not cards:
        creates.append(_node("sticky", 420, base + 100, 320, 100, {"text": "Sem funcionalidades detetadas automaticamente. Adicione scripts, módulos ou tarefas para enriquecer este mapa.", "color": COLORS["slate"], "localProjectId": local["id"]}))
    for i, (title, sub, color) in enumerate(cards[:15]):
        col, row = i % 3, i // 3
        x, y = 420 + col * 280, base + 100 + row * 135
        node = _node("sticky", x, y, 250, 110, {"text": f"{title}\n{sub}".strip(), "color": color, "localProjectId": local["id"]})
        creates.append(node)
        edges.append(_link(root["id"], node["id"], "funcionalidade"))
    return _plan(board_id, "features", "funcionalidades", f"Mapa de funcionalidades de '{name}' com {len(cards[:15])} elemento(s) inferido(s).", creates, edges,
                 "Inferido a partir de scripts, módulos e dados de gestão. Não é uma lista validada de funcionalidades.")


def _flowchart(board_id: int, local: dict, report: dict, base: float) -> dict:
    name = report.get("name") or local["name"]
    creates = [_node("heading", 80, base, 760, 64, {"text": f"Fluxograma — {name}", "color": COLORS["indigo"], "localProjectId": local["id"], "kind": "flowchart"})]
    edges: list[dict] = []
    steps: list[tuple[str, str]] = []
    start = _node("shape", 80, base + 110, 180, 80, {"text": "Início", "color": COLORS["sky"], "localProjectId": local["id"]})
    creates.append(start)
    scripts = ((report.get("scripts") or {}).get("items") or [])
    picked = [s for s in scripts if any(k in str(s.get("name", "")).lower() for k in ("start", "dev", "build", "test", "serve", "run", "lint"))][:5]
    if picked:
        for s in picked:
            steps.append((f"Script: {s.get('name')}", str(s.get("command") or "")[:90]))
    else:
        for m in _modules_list(report)[:4]:
            steps.append((f"Módulo: {m.get('name')}", str(m.get("path") or "")))
    tests = report.get("tests") or {}
    steps.append((f"Testes: {'sim' if tests.get('has_tests') else 'não'}", f"{tests.get('test_files_count', 0)} ficheiro(s) de teste detetado(s)"))
    git = report.get("git") or {}
    steps.append((f"Git: {'sim' if git.get('present') else 'não'}", f"branch {git.get('branch') or '?'} · último commit {(git.get('last_commit_at') or 'n/d')[:10]}"))
    prev = start
    for i, (title, sub) in enumerate(steps):
        col, row = i % 3, i // 3
        node = _node("sticky", 340 + col * 280, base + 100 + row * 150, 250, 110, {
            "text": f"{title}\n{sub}", "color": COLORS["emerald"] if "sim" in title else COLORS["sky"], "localProjectId": local["id"],
        })
        creates.append(node)
        edges.append(_link(prev["id"], node["id"], "seguinte"))
        prev = node
    end = _node("shape", 80, base + 240 + (len(steps) // 3) * 150, 180, 80, {"text": "Fim", "color": COLORS["slate"], "localProjectId": local["id"]})
    creates.append(end)
    edges.append(_link(prev["id"], end["id"], "fim"))
    return _plan(board_id, "flowchart", "fluxograma", f"Fluxograma de '{name}' com {len(steps)} passo(s) baseado em scripts/módulos/testes/Git detetados.", creates, edges,
                 "Fluxo inferido pela ordem de deteção (scripts ou módulos → testes → Git). Não representa uma execução real.")


def plan(board_id: int, local_id: int, kind: str) -> dict:
    if kind not in KINDS:
        raise ValueError(f"Tipo de diagrama desconhecido: {kind}")
    local_row = db.query_one("SELECT * FROM local_projects WHERE id=?", (local_id,))
    if not local_row:
        raise KeyError("Projeto local não encontrado.")
    an = get_analysis(local_id)
    if not an or an.get("status") != "done" or not an.get("report"):
        raise ValueError("A análise técnica ainda não está concluída. Execute a análise primeiro.")
    report = an["report"]
    project = db.query_one("SELECT * FROM projects WHERE id=?", (local_row["imported_project_id"],)) if local_row.get("imported_project_id") else None
    base = _base_y(board_id)
    if kind == "architecture":
        return _architecture(board_id, local_row, report, base)
    if kind == "modules":
        return _modules(board_id, local_row, report, base)
    if kind == "dependencies":
        return _dependencies(board_id, local_row, report, base)
    if kind == "roadmap":
        return _roadmap(board_id, local_row, report, project, base)
    if kind == "implementation":
        return _implementation(board_id, local_row, report, base)
    if kind == "features":
        return _features(board_id, local_row, report, project, base)
    return _flowchart(board_id, local_row, report, base)


def plan_for_project(project_id: int, kind: str, board_id: int | None = None) -> dict:
    """CanvasPage integration: local project linked to a management project."""
    lp = db.query_one("SELECT * FROM local_projects WHERE imported_project_id=?", (project_id,))
    if not lp:
        p = db.query_one("SELECT source_path FROM projects WHERE id=?", (project_id,))
        if p and p.get("source_path"):
            lp = db.query_one("SELECT * FROM local_projects WHERE path=?", (p["source_path"],))
    if not lp:
        return {"plan_id": "", "kind": "error", "command": kind, "summary": "Este projeto não está associado a uma pasta local analisada.", "creates": [], "moves": [], "edges": [], "notes": ""}
    if board_id is None:
        b = db.query_one("SELECT id FROM boards WHERE project_id=? ORDER BY id LIMIT 1", (project_id,))
        if not b:
            return {"plan_id": "", "kind": "error", "command": kind, "summary": "O projeto não tem canvas. Crie um board primeiro.", "creates": [], "moves": [], "edges": [], "notes": ""}
        board_id = b["id"]
    try:
        return plan(board_id, lp["id"], kind)
    except ValueError as exc:
        return {"plan_id": "", "kind": "error", "command": kind, "summary": str(exc), "creates": [], "moves": [], "edges": [], "notes": ""}


def board_for_local(local_id: int, kind: str) -> dict:
    """Return (creating if needed) the board linked to the project (or a new board for discovered-only projects)."""
    row = db.query_one("SELECT * FROM local_projects WHERE id=?", (local_id,))
    if not row:
        raise KeyError("Projeto local não encontrado.")
    pid = row.get("imported_project_id")
    if pid:
        b = db.query_one("SELECT * FROM boards WHERE project_id=? ORDER BY id LIMIT 1", (pid,))
        if b:
            return b
    label = KINDS.get(kind, "Diagrama")
    t = db.now()
    bid = db.execute("INSERT INTO boards(workspace_id, name, project_id, created_at, updated_at) VALUES (?,?,?,?,?)",
                     (workspace_id(), f"{row['name'][:150]} — {label}"[:200], pid, t, t))
    return db.query_one("SELECT * FROM boards WHERE id=?", (bid,))  # type: ignore[return-value]
