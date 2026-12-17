"""Project Brain 2.0 tools exposed to the LLM (Ollama tool calling).

Read tools run immediately and their result is fed back to the model.
Write tools never run during generation: they are stored as *proposals* and
executed only after the user approves them in the UI.
"""
from __future__ import annotations

from datetime import date, datetime

from .. import db
from . import analytics, events, insights, rag


def _fn(name: str, description: str, properties: dict | None = None, required: list[str] | None = None) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": properties or {}, "required": required or []},
        },
    }


TOOLS: list[dict] = [
    # --- read tools ---
    _fn("list_projects", "Lista todos os projetos com estado, prioridade, prazos e contagem de tarefas."),
    _fn("get_project", "Detalhes completos de um projeto: tarefas, milestones, objetivos, riscos, dependências, progresso e memória.",
        {"project_id": {"type": "integer", "description": "ID do projeto"}}, ["project_id"]),
    _fn("list_tasks", "Lista tarefas (opcionalmente filtradas por projeto e/ou estado: todo, in_progress, blocked, done, overdue).",
        {"project_id": {"type": "integer"}, "status": {"type": "string", "description": "todo|in_progress|blocked|done|overdue"}}),
    _fn("get_insights", "Análise automática de saúde: tarefas atrasadas, bloqueios, dependências, previsões e recomendações."),
    _fn("get_analytics", "Série de dados reais para um gráfico. Métricas: task_status, task_priority, project_progress, weekly_completed, tasks_by_project, project_status, workload, project_health.",
        {"metric": {"type": "string"}}, ["metric"]),
    _fn("search_knowledge", "Pesquisa na base de conhecimento (notas, documentos, PDFs importados). Usa pesquisa semântica quando disponível.",
        {"query": {"type": "string"}, "project_id": {"type": "integer"}}, ["query"]),
    _fn("list_board_summary", "Resumo do canvas de um projeto ou board: tipos de elementos e textos principais.",
        {"project_id": {"type": "integer"}, "board_id": {"type": "integer"}}),
    _fn("list_local_projects", "Lista projetos locais descobertos no computador (código real): stack, Git, testes, problemas e análise. Permitido filtrar por tecnologia (ex.: Next.js, Django, Python) ou por projetos sem testes.",
        {"technology": {"type": "string", "description": "Linguagem, framework ou tecnologia (ex.: Next.js, Django, Python, React)"},
         "has_tests": {"type": "boolean", "description": "true = só projetos com testes; false = só projetos sem testes"},
         "imported_only": {"type": "boolean", "description": "true = apenas projetos importados para gestão"}}),
    _fn("get_local_project", "Análise técnica completa de um projeto local: arquitetura, stack, estrutura, módulos, dependências, documentação, scripts, testes, build, Git, problemas e sugestões. Aceita nome do projeto, ID local ou ID de gestão.",
        {"project": {"type": "string", "description": "Nome do projeto (ex.: Flowty), ID local ou ID de gestão"}}, ["project"]),
    _fn("compare_local_projects", "Compara dois projetos locais: stack, arquitetura, testes, documentação, Git, dependências e problemas. Devolve factos e inferências.",
        {"project_a": {"type": "string"}, "project_b": {"type": "string"}}, ["project_a", "project_b"]),
    _fn("find_duplicate_files", "Encontra ficheiros com conteúdo idêntico (hash SHA-256) entre os projetos locais analisados.",
        {"projects": {"type": "array", "items": {"type": "string"}, "description": "Opcional: nomes/ids de projetos a limitar"}}),
    # --- write tools (require approval) ---
    _fn("create_task", "PROPOSTA: cria uma tarefa num projeto. Requer aprovação do utilizador.",
        {"project_id": {"type": "integer"}, "title": {"type": "string"}, "description": {"type": "string"},
         "priority": {"type": "string", "description": "low|medium|high|critical"},
         "assignee": {"type": "string"}, "due_date": {"type": "string", "description": "YYYY-MM-DD"}},
        ["project_id", "title"]),
    _fn("update_task_status", "PROPOSTA: altera o estado de uma tarefa (todo|in_progress|blocked|done). Requer aprovação do utilizador.",
        {"task_id": {"type": "integer"}, "status": {"type": "string"}}, ["task_id", "status"]),
    _fn("create_milestone", "PROPOSTA: cria um milestone num projeto. Requer aprovação do utilizador.",
        {"project_id": {"type": "integer"}, "title": {"type": "string"}, "due_date": {"type": "string"}}, ["project_id", "title"]),
    _fn("create_note", "PROPOSTA: cria uma nota/ideia na base de conhecimento. Requer aprovação do utilizador.",
        {"title": {"type": "string"}, "content": {"type": "string"}, "kind": {"type": "string", "description": "note|idea|link|doc"},
         "project_id": {"type": "integer"}}, ["title"]),
    _fn("add_canvas_sticky", "PROPOSTA: adiciona uma sticky note a um canvas (board). Requer aprovação do utilizador.",
        {"board_id": {"type": "integer"}, "text": {"type": "string"}, "color": {"type": "string"}}, ["board_id", "text"]),
    _fn("save_project_memory", "PROPOSTA: guarda uma nota na memória contextual de um projeto (decisões, preferências, factos-chave). Requer aprovação.",
        {"project_id": {"type": "integer"}, "memory": {"type": "string"}}, ["project_id", "memory"]),
]

READ_TOOLS = {"list_projects", "get_project", "list_tasks", "get_insights", "get_analytics", "search_knowledge", "list_board_summary",
              "list_local_projects", "get_local_project", "compare_local_projects", "find_duplicate_files"}
WRITE_TOOLS = {"create_task", "update_task_status", "create_milestone", "create_note", "add_canvas_sticky", "save_project_memory"}

PRIORITIES = {"low", "medium", "high", "critical"}
TASK_STATUSES = {"todo", "in_progress", "blocked", "done"}


# ---------------------------------------------------------------------------
# read tools
# ---------------------------------------------------------------------------

def _project_stats(pid: int) -> dict:
    tasks = db.query("SELECT status, due_date, progress FROM tasks WHERE project_id=?", (pid,))
    today = date.today().isoformat()
    return {
        "tasks": len(tasks),
        "done": sum(1 for t in tasks if t["status"] == "done"),
        "overdue": sum(1 for t in tasks if t["status"] != "done" and t["due_date"] and t["due_date"][:10] < today),
    }


def _tool_list_projects() -> dict:
    out = []
    for p in db.query("SELECT * FROM projects ORDER BY id"):
        out.append({
            "id": p["id"], "name": p["name"], "status": p["status"], "priority": p["priority"],
            "category": p["category"], "owners": db.loads(p["owners"], []),
            "start_date": p["start_date"], "due_date": p["due_date"],
            "description": (p["description"] or "")[:200], **_project_stats(p["id"]),
        })
    return {"projects": out}


def _tool_get_project(project_id: int) -> dict:
    p = db.query_one("SELECT * FROM projects WHERE id=?", (int(project_id),))
    if not p:
        return {"error": f"Projeto {project_id} não existe."}
    tasks = db.query("SELECT id, title, status, priority, assignee, due_date, progress, milestone_id FROM tasks WHERE project_id=? ORDER BY COALESCE(due_date,'9999')", (p["id"],))
    deps = db.query("SELECT d.task_id, d.depends_on_task_id FROM task_dependencies d JOIN tasks t ON t.id=d.task_id WHERE t.project_id=?", (p["id"],))
    return {
        "project": {
            "id": p["id"], "name": p["name"], "description": p["description"], "category": p["category"],
            "status": p["status"], "priority": p["priority"], "owners": db.loads(p["owners"], []),
            "start_date": p["start_date"], "due_date": p["due_date"], "budget": p["budget"],
            "memory": p.get("memory") or "", **_project_stats(p["id"]),
        },
        "tasks": tasks,
        "dependencies": deps,
        "milestones": db.query("SELECT id, title, due_date, status FROM milestones WHERE project_id=?", (p["id"],)),
        "objectives": db.query("SELECT id, title, target_date, status FROM objectives WHERE project_id=?", (p["id"],)),
        "risks": db.query("SELECT id, title, likelihood, impact, mitigation, status FROM risks WHERE project_id=?", (p["id"],)),
    }


def _tool_list_tasks(project_id: int | None = None, status: str | None = None) -> dict:
    sql = "SELECT t.id, t.project_id, t.title, t.status, t.priority, t.assignee, t.due_date, t.progress FROM tasks t WHERE 1=1"
    params: list = []
    if project_id:
        sql += " AND t.project_id=?"
        params.append(int(project_id))
    if status == "overdue":
        sql += " AND t.status != 'done' AND t.due_date IS NOT NULL AND t.due_date < date('now')"
    elif status:
        sql += " AND t.status=?"
        params.append(status)
    sql += " ORDER BY COALESCE(t.due_date,'9999') LIMIT 60"
    return {"tasks": db.query(sql, params)}


def _tool_get_insights() -> dict:
    res = insights.run(trigger="tool")
    return {"summary": res["summary"], "findings": [
        {"title": f["title"], "detail": f["detail"], "kind": f["kind"], "severity": f["severity"], "project_id": f["project_id"]}
        for f in res["findings"][:20]
    ]}


def _tool_get_analytics(metric: str) -> dict:
    return analytics.chart(metric)


def _tool_list_board_summary(project_id: int | None = None, board_id: int | None = None) -> dict:
    if board_id:
        board = db.query_one("SELECT * FROM boards WHERE id=?", (int(board_id),))
    elif project_id:
        board = db.query_one("SELECT * FROM boards WHERE project_id=? ORDER BY id LIMIT 1", (int(project_id),))
    else:
        board = db.query_one("SELECT * FROM boards ORDER BY id LIMIT 1")
    if not board:
        return {"error": "Board não encontrado."}
    nodes = db.query("SELECT type, data FROM canvas_nodes WHERE board_id=?", (board["id"],))
    counts: dict[str, int] = {}
    texts = []
    for n in nodes:
        counts[n["type"]] = counts.get(n["type"], 0) + 1
        d = db.loads(n["data"], {})
        txt = d.get("text") or d.get("title") or d.get("metric")
        if txt:
            texts.append(f"{n['type']}: {str(txt)[:80]}")
    return {"board_id": board["id"], "name": board["name"], "node_counts": counts, "elements": texts[:25],
            "edges": db.query_one("SELECT COUNT(*) AS n FROM canvas_edges WHERE board_id=?", (board["id"],))["n"]}


# ---------------------------------------------------------------------------
# local project tools (Sprint 3)
# ---------------------------------------------------------------------------

def _resolve_local(identifier) -> dict | None:
    if identifier is None:
        return None
    s = str(identifier).strip()
    if not s:
        return None
    if s.isdigit():
        row = db.query_one("SELECT * FROM local_projects WHERE id=?", (int(s),))
        if row:
            return row
        row = db.query_one("SELECT * FROM local_projects WHERE imported_project_id=?", (int(s),))
        if row:
            return row
        p = db.query_one("SELECT id, source_path FROM projects WHERE id=?", (int(s),))
        if p and p.get("source_path"):
            row = db.query_one("SELECT * FROM local_projects WHERE path=?", (p["source_path"],))
            if row:
                return row
    low = s.casefold()
    rows = db.query("SELECT * FROM local_projects ORDER BY ignored, id")
    for r in rows:
        if (r["name"] or "").casefold() == low:
            return r
    for r in rows:
        if (r["rel_path"] or "").casefold() == low or (r["path"] or "").casefold() == low:
            return r
    for r in rows:
        if low in (r["name"] or "").casefold():
            return r
    return None


def _local_brief(row: dict, report: dict | None) -> dict:
    lr = db.loads(row.get("languages"), [])
    fw = db.loads(row.get("frameworks"), [])
    tech = db.loads(row.get("technologies"), [])
    tests = (report or {}).get("tests") or {}
    issues = (report or {}).get("issues") or []
    out = {
        "local_id": row["id"], "name": row["name"], "path": row["path"], "imported_project_id": row.get("imported_project_id"),
        "ignored": bool(row.get("ignored")), "app_type": row.get("app_type") or "", "languages": lr, "frameworks": fw,
        "technologies": tech, "is_monorepo": bool(row.get("is_monorepo")), "git_present": bool(row.get("git_present")),
        "git_branch": row.get("git_branch") or "", "git_last_commit_at": row.get("git_last_commit_at"),
        "analysis_status": row.get("analysis_status") or "pending",
        "has_tests": bool(tests.get("has_tests")) if report else None,
        "test_frameworks": tests.get("frameworks") or [],
        "test_files": tests.get("test_files_count") if report else None,
        "issues_count": len(issues) if report else None,
        "issues": [i.get("title") for i in issues[:5]],
        "readme_present": bool(((report or {}).get("docs") or {}).get("readme_present")) if report else None,
        "architecture": ((report or {}).get("architecture") or {}).get("pattern") if report else None,
        "summary": (report or {}).get("summary") if report else "",
    }
    if row.get("imported_project_id"):
        out["management"] = _project_stats(row["imported_project_id"])
    if row.get("ignored"):
        out["warning"] = "Projeto ignorado pelo utilizador."
    return out


def _report_for(row: dict) -> dict | None:
    from . import local_analysis
    an = local_analysis.get_analysis(row["id"])
    return (an or {}).get("report") if an and an.get("status") == "done" else None


def _tool_list_local_projects(technology: str | None = None, has_tests: bool | None = None, imported_only: bool | None = None) -> dict:
    rows = db.query("SELECT * FROM local_projects WHERE ignored=0 ORDER BY name COLLATE NOCASE")
    if imported_only:
        rows = [r for r in rows if r.get("imported_project_id")]
    out = []
    for r in rows:
        report = _report_for(r)
        b = _local_brief(r, report)
        if technology:
            needle = str(technology).strip().casefold()
            hay = [str(x).casefold() for x in b["languages"] + b["frameworks"] + b["technologies"]] + [b["app_type"].casefold()]
            if not any(needle in h or (len(h) > 2 and h in needle) for h in hay if h):
                continue
        if has_tests is not None:
            if report is None or bool(b["has_tests"]) != bool(has_tests):
                continue
        out.append(b)
    return {"projects": out, "count": len(out),
            "filters": {"technology": technology, "has_tests": has_tests, "imported_only": bool(imported_only)},
            "note": "Factos recolhidos dos diretórios autorizados. Projetos sem análise concluída têm has_tests=null."}


def _tool_get_local_project(identifier) -> dict:
    row = _resolve_local(identifier)
    if not row:
        names = [r["name"] for r in db.query("SELECT name FROM local_projects WHERE ignored=0 ORDER BY name")]
        return {"error": f"Projeto local não encontrado: {identifier}. Projetos disponíveis: {', '.join(names[:30]) or 'nenhum'}. Verifique se a pasta está conectada e analisada."}
    from . import local_analysis
    report = _report_for(row)
    an = local_analysis.get_analysis(row["id"])
    out = _local_brief(row, report)
    out["description"] = row.get("description") or ""
    out["readme_excerpt"] = row.get("readme_excerpt") or ""
    out["last_modified_at"] = row.get("last_modified_at")
    out["modules"] = db.loads(row.get("modules"), [])
    out["recent_changes"] = local_analysis.list_changes(row["id"], 10)
    if an:
        out["analysis"] = {"status": an["status"], "stage": an["stage"], "progress": an["progress"], "updated_at": an["updated_at"]}
    if report:
        out["technical_report"] = {
            "architecture": report.get("architecture"), "stack": report.get("stack"), "structure": {k: v for k, v in (report.get("structure") or {}).items() if k != "tree_lines"},
            "tree_lines": (report.get("structure") or {}).get("tree_lines") or [],
            "modules": report.get("modules"), "dependencies": report.get("dependencies"), "docs": report.get("docs"),
            "scripts": report.get("scripts"), "tests": report.get("tests"), "build": report.get("build"), "git": report.get("git"),
            "issues": report.get("issues"), "suggestions": report.get("suggestions"), "limits": report.get("limits"),
        }
    else:
        out["technical_report"] = None
        out["warning"] = "Análise técnica ainda não concluída. Execute a análise para obter o relatório completo."
    return {"project": out}


def _tool_compare_local_projects(a: str, b: str) -> dict:
    ra, rb = _resolve_local(a), _resolve_local(b)
    if not ra or not rb:
        missing = a if not ra else b
        return {"error": f"Projeto local não encontrado: {missing}."}
    if ra["id"] == rb["id"]:
        return {"error": "Escolha dois projetos diferentes para comparar."}
    rep_a, rep_b = _report_for(ra), _report_for(rb)
    if not rep_a or not rep_b:
        missing = ra["name"] if not rep_a else rb["name"]
        return {"error": f"O projeto '{missing}' ainda não tem análise concluída."}

    def view(row: dict, rep: dict) -> dict:
        st = rep.get("stack") or {}
        return {
            "local_id": row["id"], "name": row["name"], "path": row["path"], "app_type": rep.get("app_type"),
            "languages": [x["name"] for x in (st.get("languages") or [])],
            "frameworks": st.get("frameworks") or [], "technologies": st.get("technologies") or [],
            "dependencies_total": (rep.get("dependencies") or {}).get("total", 0),
            "modules": [m.get("name") for m in (rep.get("modules") or [])][:20],
            "architecture": (rep.get("architecture") or {}).get("pattern"), "architecture_confidence": (rep.get("architecture") or {}).get("confidence"),
            "tests": rep.get("tests") or {}, "docs": {"readme_present": (rep.get("docs") or {}).get("readme_present"), "documents": len((rep.get("docs") or {}).get("documents") or [])},
            "git": rep.get("git") or {}, "scripts_count": len((rep.get("scripts") or {}).get("items") or []),
            "issues": [i.get("title") for i in (rep.get("issues") or [])],
            "files": (rep.get("structure") or {}).get("file_count", 0), "dirs": (rep.get("structure") or {}).get("dir_count", 0),
        }

    va, vb = view(ra, rep_a), view(rb, rep_b)
    fw_a, fw_b = set(va["frameworks"]), set(vb["frameworks"])
    tech_a, tech_b = set(va["technologies"]), set(vb["technologies"])
    lang_a, lang_b = set(va["languages"]), set(vb["languages"])
    facts = {
        "a": va, "b": vb,
        "common_frameworks": sorted(fw_a & fw_b), "only_a_frameworks": sorted(fw_a - fw_b), "only_b_frameworks": sorted(fw_b - fw_a),
        "common_languages": sorted(lang_a & lang_b), "only_a_languages": sorted(lang_a - lang_b), "only_b_languages": sorted(lang_b - lang_a),
        "common_technologies": sorted(tech_a & tech_b), "only_a_technologies": sorted(tech_a - tech_b), "only_b_technologies": sorted(tech_b - tech_a),
        "tests_a": bool((va["tests"] or {}).get("has_tests")), "tests_b": bool((vb["tests"] or {}).get("has_tests")),
        "git_a": bool((va["git"] or {}).get("present")), "git_b": bool((vb["git"] or {}).get("present")),
    }
    inferences = []
    if facts["common_frameworks"]:
        inferences.append(f"Ambos usam {', '.join(facts['common_frameworks'])} (facto); a arquitetura pode ser comparável nesses módulos (inferência).")
    if lang_a and lang_b and not (lang_a & lang_b):
        inferences.append("Não partilham linguagens detetadas (facto); integração direta exige uma ponte/API (inferência).")
    if facts["tests_a"] != facts["tests_b"]:
        inferences.append(f"Apenas '{va['name'] if facts['tests_a'] else vb['name']}' tem testes detetados (facto); o outro projeto tem maior risco de regressões (inferência).")
    if va["issues"] and vb["issues"]:
        inferences.append("Os dois projetos têm pontos estruturais em aberto; priorizar os comuns (sugestão).")
    return {"comparison": {"project_a": ra["name"], "project_b": rb["name"], "facts": facts, "inferences": inferences},
            "note": "Factos = medidos nos ficheiros analisados. Inferências = interpretação desses factos."}


def _tool_find_duplicate_files(projects=None) -> dict:
    from . import local_analysis
    ids = None
    if projects:
        if isinstance(projects, str):
            projects = [projects]
        ids = []
        for p in projects:
            row = _resolve_local(p)
            if row:
                ids.append(row["id"])
        if not ids:
            return {"error": "Nenhum dos projetos indicados foi encontrado."}
    return local_analysis.duplicate_files(ids)


async def dispatch_read(name: str, args: dict) -> dict:
    try:
        if name == "list_projects":
            return _tool_list_projects()
        if name == "get_project":
            return _tool_get_project(args.get("project_id", 0))
        if name == "list_tasks":
            return _tool_list_tasks(args.get("project_id"), args.get("status"))
        if name == "get_insights":
            return _tool_get_insights()
        if name == "get_analytics":
            return _tool_get_analytics(str(args.get("metric", "task_status")))
        if name == "search_knowledge":
            res = await rag.semantic_search(str(args.get("query", "")), limit=5, project_id=args.get("project_id"))
            return {"mode": res["mode"], "results": [
                {"note_id": r["note_id"], "title": r["title"], "snippet": r["snippet"], "score": r["score"], "method": r.get("method")}
                for r in res["results"]
            ]}
        if name == "list_board_summary":
            return _tool_list_board_summary(args.get("project_id"), args.get("board_id"))
        if name == "list_local_projects":
            return _tool_list_local_projects(args.get("technology"), args.get("has_tests"), args.get("imported_only"))
        if name == "get_local_project":
            return _tool_get_local_project(args.get("project") or args.get("project_id") or args.get("name"))
        if name == "compare_local_projects":
            return _tool_compare_local_projects(args.get("project_a") or args.get("a") or args.get("project_1"), args.get("project_b") or args.get("b") or args.get("project_2"))
        if name == "find_duplicate_files":
            return _tool_find_duplicate_files(args.get("projects"))
        return {"error": f"Ferramenta desconhecida: {name}"}
    except Exception as exc:  # noqa: BLE001
        return {"error": f"Falha na ferramenta {name}: {exc}"}


# ---------------------------------------------------------------------------
# write tools -> proposals
# ---------------------------------------------------------------------------

def _summary_for(name: str, args: dict) -> str:
    if name == "create_task":
        return f"Criar tarefa “{args.get('title', '?')}” no projeto #{args.get('project_id', '?')}"
    if name == "update_task_status":
        return f"Alterar estado da tarefa #{args.get('task_id', '?')} para “{args.get('status', '?')}”"
    if name == "create_milestone":
        return f"Criar milestone “{args.get('title', '?')}” no projeto #{args.get('project_id', '?')}"
    if name == "create_note":
        return f"Criar nota “{args.get('title', '?')}” na base de conhecimento"
    if name == "add_canvas_sticky":
        return f"Adicionar sticky note ao canvas #{args.get('board_id', '?')}: “{str(args.get('text', ''))[:60]}”"
    if name == "save_project_memory":
        return f"Guardar memória no projeto #{args.get('project_id', '?')}: “{str(args.get('memory', ''))[:80]}”"
    return name


def create_proposal(tool: str, args: dict, conversation_id: int | None = None) -> dict:
    summary = _summary_for(tool, args)
    pid = db.execute(
        "INSERT INTO ai_proposals(conversation_id, tool, arguments, summary, status, created_at) VALUES (?,?,?,?,?,?)",
        (conversation_id, tool, db.dumps(args), summary, "pending", db.now()),
    )
    events.log("ai.proposal_created", "proposal", pid, summary, {"tool": tool, "arguments": args})
    return get_proposal(pid)


def get_proposal(pid: int) -> dict | None:
    row = db.query_one("SELECT * FROM ai_proposals WHERE id=?", (pid,))
    if not row:
        return None
    row["arguments"] = db.loads(row["arguments"], {})
    return row


def list_proposals(status: str | None = None, limit: int = 50) -> list[dict]:
    if status:
        rows = db.query("SELECT * FROM ai_proposals WHERE status=? ORDER BY id DESC LIMIT ?", (status, limit))
    else:
        rows = db.query("SELECT * FROM ai_proposals ORDER BY id DESC LIMIT ?", (limit,))
    for r in rows:
        r["arguments"] = db.loads(r["arguments"], {})
    return rows


def _validate(name: str, args: dict) -> str | None:
    if name == "create_task":
        if not str(args.get("title") or "").strip():
            return "Título da tarefa é obrigatório."
        if not db.query_one("SELECT id FROM projects WHERE id=?", (args.get("project_id"),)):
            return f"Projeto {args.get('project_id')} não existe."
        if args.get("priority") and args["priority"] not in PRIORITIES:
            return "Prioridade inválida."
    elif name == "update_task_status":
        if not db.query_one("SELECT id FROM tasks WHERE id=?", (args.get("task_id"),)):
            return f"Tarefa {args.get('task_id')} não existe."
        if args.get("status") not in TASK_STATUSES:
            return "Estado inválido."
    elif name == "create_milestone":
        if not str(args.get("title") or "").strip():
            return "Título do milestone é obrigatório."
        if not db.query_one("SELECT id FROM projects WHERE id=?", (args.get("project_id"),)):
            return f"Projeto {args.get('project_id')} não existe."
    elif name == "create_note":
        if not str(args.get("title") or "").strip():
            return "Título da nota é obrigatório."
    elif name == "add_canvas_sticky":
        if not db.query_one("SELECT id FROM boards WHERE id=?", (args.get("board_id"),)):
            return f"Board {args.get('board_id')} não existe."
        if not str(args.get("text") or "").strip():
            return "Texto da sticky note é obrigatório."
    elif name == "save_project_memory":
        if not db.query_one("SELECT id FROM projects WHERE id=?", (args.get("project_id"),)):
            return f"Projeto {args.get('project_id')} não existe."
    else:
        return f"Ferramenta desconhecida: {name}"
    return None


async def approve(pid: int) -> dict:
    prop = get_proposal(pid)
    if not prop:
        raise KeyError("proposal not found")
    if prop["status"] != "pending":
        return prop
    name, args = prop["tool"], prop["arguments"]
    problem = _validate(name, args)
    if problem:
        db.execute("UPDATE ai_proposals SET status='failed', result=?, decided_at=? WHERE id=?", (problem, db.now(), pid))
        events.log("ai.proposal_failed", "proposal", pid, f"{prop['summary']} — {problem}")
        return get_proposal(pid)  # type: ignore[return-value]
    t = db.now()
    result = ""
    try:
        if name == "create_task":
            progress = 100 if args.get("status") == "done" else 0
            tid = db.execute(
                """INSERT INTO tasks(project_id, title, description, status, priority, assignee, start_date, due_date, milestone_id, progress, created_at, updated_at, completed_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (int(args["project_id"]), str(args["title"]).strip()[:300], str(args.get("description") or ""),
                 args.get("status") if args.get("status") in TASK_STATUSES else "todo",
                 args.get("priority") if args.get("priority") in PRIORITIES else "medium",
                 str(args.get("assignee") or ""), None, args.get("due_date") or None, None, progress, t, t, None),
            )
            result = f"Tarefa #{tid} criada."
            events.log("task.created", "task", tid, f"Tarefa criada por IA (aprovada): {args['title']}")
        elif name == "update_task_status":
            old = db.query_one("SELECT * FROM tasks WHERE id=?", (int(args["task_id"]),))
            status = args["status"]
            db.execute("UPDATE tasks SET status=?, progress=?, completed_at=?, updated_at=? WHERE id=?",
                       (status, 100 if status == "done" else int(old["progress"] or 0),
                        t if status == "done" else None, t, int(args["task_id"])))
            result = f"Estado alterado de {old['status']} para {status}."
            events.log("task.updated", "task", args["task_id"], f"Estado alterado por IA (aprovada): {old['status']} → {status}")
        elif name == "create_milestone":
            mid = db.execute("INSERT INTO milestones(project_id, title, due_date, status, created_at) VALUES (?,?,?,?,?)",
                             (int(args["project_id"]), str(args["title"]).strip()[:200], args.get("due_date") or None, "open", t))
            result = f"Milestone #{mid} criado."
            events.log("milestone.created", "milestone", mid, f"Milestone criado por IA (aprovada): {args['title']}")
        elif name == "create_note":
            nid = db.execute(
                "INSERT INTO notes(workspace_id, project_id, title, content, kind, url, tags, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (1, args.get("project_id"), str(args["title"]).strip()[:200], str(args.get("content") or ""),
                 args.get("kind") if args.get("kind") in {"note", "idea", "link", "doc"} else "note", "", "[]", t, t),
            )
            result = f"Nota #{nid} criada."
            events.log("note.created", "note", nid, f"Nota criada por IA (aprovada): {args['title']}")
            try:
                await rag.index_note(nid)
            except Exception:  # noqa: BLE001
                pass
        elif name == "add_canvas_sticky":
            bid = int(args["board_id"])
            row = db.query_one("SELECT COALESCE(MAX(y + height), 0) AS maxy FROM canvas_nodes WHERE board_id=?", (bid,))
            y = float(row["maxy"] or 0) + 80
            nid = "n-" + datetime.now().strftime("%H%M%S") + f"{db.execute('SELECT COALESCE(MAX(rowid),0)+1 AS n FROM canvas_nodes')}"
            db.execute(
                """INSERT INTO canvas_nodes(id, board_id, type, x, y, width, height, data, z, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (nid, bid, "sticky", 80.0, y, 240.0, 160.0, db.dumps({"text": str(args["text"])[:500], "color": args.get("color") or "#1e293b"}), 1, t),
            )
            db.execute("UPDATE boards SET updated_at=? WHERE id=?", (t, bid))
            result = f"Sticky note {nid} adicionada ao canvas #{bid}."
            events.log("canvas.node_created", "board", bid, "Sticky note adicionada por IA (aprovada)")
        elif name == "save_project_memory":
            db.execute("UPDATE projects SET memory=?, updated_at=? WHERE id=?", (str(args["memory"])[:4000], t, int(args["project_id"])))
            result = "Memória do projeto atualizada."
            events.log("project.memory_updated", "project", args["project_id"], "Memória do projeto atualizada por IA (aprovada)")
    except Exception as exc:  # noqa: BLE001
        db.execute("UPDATE ai_proposals SET status='failed', result=?, decided_at=? WHERE id=?", (f"Erro: {exc}", db.now(), pid))
        return get_proposal(pid)  # type: ignore[return-value]
    db.execute("UPDATE ai_proposals SET status='approved', result=?, decided_at=? WHERE id=?", (result, db.now(), pid))
    events.log("ai.proposal_approved", "proposal", pid, f"Aprovada: {prop['summary']}", {"result": result})
    return get_proposal(pid)  # type: ignore[return-value]


def reject(pid: int) -> dict:
    prop = get_proposal(pid)
    if not prop:
        raise KeyError("proposal not found")
    if prop["status"] == "pending":
        db.execute("UPDATE ai_proposals SET status='rejected', decided_at=? WHERE id=?", (db.now(), pid))
        events.log("ai.proposal_rejected", "proposal", pid, f"Rejeitada: {prop['summary']}")
    return get_proposal(pid)  # type: ignore[return-value]


async def dispatch(name: str, args: dict, conversation_id: int | None = None) -> dict:
    """Run a tool call from the model. Writes become pending proposals."""
    args = args or {}
    if name in READ_TOOLS:
        data = await dispatch_read(name, args)
        return {"status": "executed", "result": data}
    if name in WRITE_TOOLS:
        prop = create_proposal(name, args, conversation_id)
        return {"status": "pending_approval", "proposal": prop}
    return {"status": "error", "error": f"Ferramenta não autorizada: {name}"}


def project_memory(project_id: int | None) -> str:
    if not project_id:
        return ""
    row = db.query_one("SELECT memory FROM projects WHERE id=?", (project_id,))
    return (row["memory"] or "") if row else ""
