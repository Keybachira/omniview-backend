"""Ollama client: status, models, context building and streaming chat."""
from __future__ import annotations

import json
from datetime import date

import httpx

from .. import db
from .store import get_setting

DEFAULT_URL = "http://localhost:11434"


def base_url() -> str:
    return (get_setting("ollama_url", DEFAULT_URL) or DEFAULT_URL).rstrip("/")


def model() -> str:
    return get_setting("model", "llama3.2:3b") or "llama3.2:3b"


def temperature() -> float:
    try:
        return float(get_setting("temperature", "0.3") or 0.3)
    except ValueError:
        return 0.3


def num_ctx() -> int:
    try:
        return int(get_setting("num_ctx", "8192") or 8192)
    except ValueError:
        return 8192


async def status() -> dict:
    url = base_url()
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            r = await client.get(f"{url}/api/tags")
            r.raise_for_status()
            data = r.json()
        models = []
        for m in data.get("models", []):
            caps = m.get("capabilities") or []
            models.append({"name": m.get("name"), "size": m.get("size"), "capabilities": caps})
        return {"connected": True, "url": url, "models": models, "configured_model": model(), "error": None}
    except Exception as exc:  # noqa: BLE001 - report any connection problem to the UI
        return {
            "connected": False, "url": url, "models": [], "configured_model": model(),
            "error": f"Não foi possível ligar a {url}: {type(exc).__name__}",
        }


def build_context(project_id: int | None = None, max_chars: int = 5000) -> str:
    """Compact, factual snapshot of the workspace for the LLM prompt."""
    today = date.today().isoformat()
    lines = [f"Data de hoje: {today}"]
    projects = db.query("SELECT * FROM projects ORDER BY id")
    if project_id:
        projects = [p for p in projects if p["id"] == project_id]
    for p in projects:
        tasks = db.query("SELECT title, status, priority, due_date, assignee, progress FROM tasks WHERE project_id=? ORDER BY due_date", (p["id"],))
        done = sum(1 for t in tasks if t["status"] == "done")
        lines.append(
            f"\nPROJETO #{p['id']} '{p['name']}' | estado={p['status']} prioridade={p['priority']} "
            f"prazo={p['due_date'] or 'n/d'} início={p['start_date'] or 'n/d'} "
            f"responsáveis={db.loads(p['owners'], [])} orçamento={p['budget']} "
            f"tarefas={len(tasks)} concluídas={done}"
        )
        if p["description"]:
            lines.append(f"  descrição: {p['description'][:300]}")
        if p.get("memory"):
            lines.append(f"  memória do projeto (factos/decisões guardados): {p['memory'][:600]}")
        ms = db.query("SELECT title, due_date, status FROM milestones WHERE project_id=?", (p["id"],))
        if ms:
            lines.append("  milestones: " + "; ".join(f"{m['title']} ({m['due_date'] or 's/d'}, {m['status']})" for m in ms))
        if tasks:
            lines.append("  tarefas:")
            for t in tasks[:40]:
                lines.append(f"   - {t['title']} [{t['status']}/{t['priority']}] prazo={t['due_date'] or 'n/d'} resp={t['assignee'] or 'n/d'} {t['progress']}%")
        risks = db.query("SELECT title, likelihood, impact, status FROM risks WHERE project_id=?", (p["id"],))
        if risks:
            lines.append("  riscos: " + "; ".join(f"{r['title']} (P{r['likelihood']}xI{r['impact']}, {r['status']})" for r in risks))
        notes = db.query("SELECT title, content FROM notes WHERE project_id=? LIMIT 5", (p["id"],))
        for n in notes:
            lines.append(f"  nota: {n['title']} — {n['content'][:200]}")
        if len("\n".join(lines)) > max_chars:
            break
    # --- Sprint 3: local projects discovered on this computer (facts from real folders) ---
    local_lines: list[str] = []
    if project_id:
        lp = db.query_one("SELECT * FROM local_projects WHERE imported_project_id=?", (project_id,))
        if lp:
            an = db.query_one("SELECT status, stage, progress, report FROM project_analyses WHERE local_project_id=? ORDER BY id DESC LIMIT 1", (lp["id"],))
            rep = db.loads(an["report"], {}) if an else {}
            tests = rep.get("tests") or {}
            arch = rep.get("architecture") or {}
            local_lines.append(
                f"PROJETO LOCAL ASSOCIADO: '{lp['name']}' pasta={lp['path']} tipo={lp.get('app_type') or 'n/d'} "
                f"linguagens={db.loads(lp.get('languages'), [])} frameworks={db.loads(lp.get('frameworks'), [])} "
                f"git={lp.get('git_branch') or ('sim' if lp.get('git_present') else 'não')} último_commit={lp.get('git_last_commit_at') or 'n/d'} "
                f"análise={lp.get('analysis_status')} testes={(str(tests.get('has_tests')) if rep else 'n/d')} "
                f"problemas={len(rep.get('issues') or []) if rep else 'n/d'} arquitetura={arch.get('pattern') or 'n/d'}"
            )
            if rep.get("summary"):
                local_lines.append(f"  resumo: {rep['summary'][:400]}")
            if rep.get("issues"):
                local_lines.append("  problemas: " + "; ".join(str(i.get("title")) for i in rep["issues"][:8]))
            if rep.get("modules"):
                local_lines.append("  módulos: " + ", ".join(str(m.get("name")) for m in rep["modules"][:12]))
    else:
        locals_ = db.query("SELECT * FROM local_projects WHERE ignored=0 ORDER BY name COLLATE NOCASE LIMIT 25")
        if locals_:
            local_lines.append("PROJETOS LOCAIS DESCOBERTOS (metadados reais; usa list_local_projects/get_local_project para detalhes):")
            for lp in locals_:
                an = db.query_one("SELECT status, report FROM project_analyses WHERE local_project_id=? ORDER BY id DESC LIMIT 1", (lp["id"],))
                rep = db.loads(an["report"], {}) if an else {}
                tests = rep.get("tests") or {}
                extra = ""
                if rep:
                    extra = f" testes={'sim' if tests.get('has_tests') else 'não'} problemas={len(rep.get('issues') or [])}"
                local_lines.append(
                    f" - {lp['name']} | tipo={lp.get('app_type') or 'n/d'} | linguagens={db.loads(lp.get('languages'), [])} "
                    f"| frameworks={db.loads(lp.get('frameworks'), [])} | git={lp.get('git_branch') or ('sim' if lp.get('git_present') else 'não')} "
                    f"| último_commit={lp.get('git_last_commit_at') or 'n/d'} | análise={lp.get('analysis_status')}{extra} | pasta={lp['path']}"
                )
    local_block = "\n".join(local_lines)
    if local_block:
        lines.append("\n" + local_block[:2200])
    if not project_id:
        notes = db.query("SELECT title, content FROM notes ORDER BY updated_at DESC LIMIT 8")
        if notes:
            lines.append("\nNOTAS GLOBAIS:")
            for n in notes:
                lines.append(f" - {n['title']}: {n['content'][:160]}")
    text = "\n".join(lines)
    return text[:max_chars] + ("\n...[contexto truncado]" if len(text) > max_chars else "")


def system_prompt(context: str, knowledge: str = "") -> str:
    prompt = (
        "És o estratega de projetos do OMNIVIEW, um centro de comando local. "
        "Responde em português de Portugal, de forma direta e prática. "
        "Usa APENAS os dados fornecidos abaixo e os resultados das ferramentas; se um dado não existir, diz que não existe. "
        "Distingue sempre e explicitamente: Facto (medido nos dados ou ficheiros reais), Inferência (interpretação dos factos), "
        "Estimativa (aproximação), Previsão (projeção futura) e Sugestão (recomendação). "
        "Não inventes progresso, datas, ficheiros, tecnologias ou tarefas. Se um dado não foi recolhido, diz que não existe. "
        "Estrutura a resposta com títulos curtos e listas.\n\n"
        "FERRAMENTAS: podes chamar ferramentas para consultar projetos, tarefas, analytics, insights, canvas, conhecimento e "
        "projetos locais do computador (list_local_projects, get_local_project, compare_local_projects, find_duplicate_files). "
        "Para perguntas sobre projetos que existem no computador usa SEMPRE essas ferramentas e os dados recolhidos; nunca assumas "
        "que um projeto existe ou tem certa tecnologia sem consultar. Os projetos locais são apenas lidos: nunca executes comandos, "
        "builds, instalações ou scripts dentro deles. "
        "Usa as ferramentas quando precisares de dados atuais. As ferramentas com PROPOSTA (criar/alterar) NÃO são executadas: ficam "
        "pendentes de aprovação do utilizador; depois de as propores, informa claramente que a ação aguarda aprovação. "
        "Quando usares conhecimento da base documental, cita as fontes como [Fonte N].\n\n"
        f"=== DADOS REAIS ===\n{context}\n=== FIM DOS DADOS ==="
    )
    if knowledge:
        prompt += f"\n\n=== BASE DE CONHECIMENTO ===\n{knowledge}\n=== FIM DA BASE ==="
    return prompt


async def stream_chat(messages: list[dict], project_id: int | None = None):
    """Yield raw text chunks from Ollama /api/chat."""
    payload = {
        "model": model(),
        "messages": messages,
        "stream": True,
        "options": {"temperature": temperature(), "num_ctx": num_ctx()},
    }
    async with httpx.AsyncClient(timeout=httpx.Timeout(10.0, read=300.0)) as client:
        async with client.stream("POST", f"{base_url()}/api/chat", json=payload) as r:
            if r.status_code >= 400:
                body = (await r.aread()).decode("utf-8", "replace")
                raise RuntimeError(f"Ollama respondeu {r.status_code}: {body[:300]}")
            async for line in r.aiter_lines():
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if obj.get("error"):
                    raise RuntimeError(str(obj["error"]))
                chunk = (obj.get("message") or {}).get("content")
                if chunk:
                    yield chunk
                if obj.get("done"):
                    break


# ---------------------------------------------------------------------------
# Sprint 2: embeddings and tool-calling rounds
# ---------------------------------------------------------------------------

async def embed_model_name() -> str:
    configured = (get_setting("embed_model", "") or "").strip()
    if configured:
        return configured
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            r = await client.get(f"{base_url()}/api/tags")
            r.raise_for_status()
            for m in r.json().get("models", []):
                if "embedding" in (m.get("capabilities") or []):
                    return m["name"]
    except Exception:  # noqa: BLE001
        return ""
    return ""


async def embed(texts: list[str]) -> list[list[float]]:
    """Embed texts with the configured local embedding model. Raises RuntimeError when unavailable."""
    model_name = await embed_model_name()
    if not model_name:
        raise RuntimeError("Nenhum modelo de embeddings disponível no Ollama.")
    try:
        async with httpx.AsyncClient(timeout=120.0) as client:
            r = await client.post(f"{base_url()}/api/embed", json={"model": model_name, "input": texts})
            r.raise_for_status()
            data = r.json()
            vectors = data.get("embeddings")
            if not vectors or len(vectors) != len(texts):
                raise RuntimeError("Resposta de embeddings inválida.")
            return vectors
    except httpx.HTTPError as exc:
        raise RuntimeError(f"Falha nos embeddings: {type(exc).__name__}") from exc


async def stream_round(messages: list[dict], tools: list[dict] | None = None):
    """One Ollama chat round.

    Yields tuples: ("token", text) for content deltas and, at the end when the
    model requested tools, ("tool_calls", [{"name": str, "arguments": dict}]).
    """
    payload: dict = {
        "model": model(),
        "messages": messages,
        "stream": True,
        "options": {"temperature": temperature(), "num_ctx": num_ctx()},
    }
    if tools:
        payload["tools"] = tools
    raw_calls: list[dict] = []
    async with httpx.AsyncClient(timeout=httpx.Timeout(10.0, read=300.0)) as client:
        async with client.stream("POST", f"{base_url()}/api/chat", json=payload) as r:
            if r.status_code >= 400:
                body = (await r.aread()).decode("utf-8", "replace")
                raise RuntimeError(f"Ollama respondeu {r.status_code}: {body[:300]}")
            async for line in r.aiter_lines():
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if obj.get("error"):
                    raise RuntimeError(str(obj["error"]))
                msg = obj.get("message") or {}
                chunk = msg.get("content")
                if chunk:
                    yield ("token", chunk)
                for tc in msg.get("tool_calls") or []:
                    fn = tc.get("function") or {}
                    args = fn.get("arguments")
                    raw_calls.append({"name": fn.get("name") or "", "arguments": args if args is not None else {}})
                if obj.get("done"):
                    break
    if raw_calls:
        calls = []
        for c in raw_calls:
            args = c["arguments"]
            if isinstance(args, str):
                try:
                    args = json.loads(args) if args.strip() else {}
                except ValueError:
                    args = {}
            if not isinstance(args, dict):
                args = {}
            calls.append({"name": c["name"], "arguments": args})
        yield ("tool_calls", calls)
