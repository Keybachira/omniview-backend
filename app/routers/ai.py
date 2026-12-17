"""AI endpoints: Ollama status, streaming chat with RAG + tool calling, action proposals, canvas plans."""
from __future__ import annotations

import json

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse, StreamingResponse

from .. import db
from ..schemas import ChatIn
from ..services import ai_runtime, canvas_ai, ollama, rag, tools
from ..services import events
from ..services.store import get_board

router = APIRouter(prefix="/api", tags=["ai"])

MAX_TOOL_ROUNDS = 5


@router.get("/ai/status")
async def ai_status():
    st = await ai_runtime.status("general")
    st["embed_model"] = await ollama.embed_model_name()
    return st


@router.get("/ai/tools")
def ai_tools():
    """List of tools the agent can call (read = automatic, write = needs approval)."""
    return {"tools": [
        {"name": t["function"]["name"], "description": t["function"]["description"],
         "kind": "write" if t["function"]["name"] in tools.WRITE_TOOLS else "read"}
        for t in tools.TOOLS
    ]}


@router.get("/ai/proposals")
def list_proposals(status: str | None = None, limit: int = 50):
    return tools.list_proposals(status, min(limit, 200))


@router.post("/ai/proposals/{pid}/approve")
async def approve_proposal(pid: int):
    prop = tools.get_proposal(pid)
    if not prop:
        raise HTTPException(404, "Proposal not found")
    res = await tools.approve(pid)
    return {"proposal": res}


@router.post("/ai/proposals/{pid}/reject")
def reject_proposal(pid: int):
    try:
        return {"proposal": tools.reject(pid)}
    except KeyError:
        raise HTTPException(404, "Proposal not found")


@router.get("/conversations")
def list_conversations():
    return db.query("SELECT * FROM conversations ORDER BY updated_at DESC")


@router.post("/conversations", status_code=201)
def create_conversation(body: dict | None = None):
    body = body or {}
    t = db.now()
    cid = db.execute("INSERT INTO conversations(project_id, title, created_at, updated_at) VALUES (?,?,?,?)",
                     (body.get("project_id"), body.get("title") or "Nova conversa", t, t))
    return db.query_one("SELECT * FROM conversations WHERE id=?", (cid,))


@router.get("/conversations/{cid}")
def get_conversation(cid: int):
    c = db.query_one("SELECT * FROM conversations WHERE id=?", (cid,))
    if not c:
        raise HTTPException(404, "Conversation not found")
    c["messages"] = db.query("SELECT * FROM messages WHERE conversation_id=? ORDER BY id", (cid,))
    c["proposals"] = db.query("SELECT * FROM ai_proposals WHERE conversation_id=? ORDER BY id", (cid,))
    for p in c["proposals"]:
        p["arguments"] = db.loads(p["arguments"], {})
    return c


@router.delete("/conversations/{cid}")
def delete_conversation(cid: int):
    db.execute("DELETE FROM conversations WHERE id=?", (cid,))
    return {"ok": True}


def _sse(obj: dict) -> str:
    return f"data: {json.dumps(obj, ensure_ascii=False, default=str)}\n\n"


@router.post("/ai/chat")
async def ai_chat(body: ChatIn):
    st = await ai_runtime.status("general", body.project_id)
    if not st["connected"]:
        return JSONResponse(status_code=503, content={"detail": "O provider de IA não está acessível. Verifique as Definições → AI Providers.", "code": "ai_offline"})
    if not st["models"] and not st.get("configured_model"):
        return JSONResponse(status_code=503, content={"detail": "O provider de IA não tem modelos disponíveis.", "code": "no_models"})

    t = db.now()
    if body.project_id and not db.query_one("SELECT id FROM projects WHERE id=?", (body.project_id,)):
        body.project_id = None
    cid = db.execute("INSERT INTO conversations(project_id, title, created_at, updated_at) VALUES (?,?,?,?)",
                     (body.project_id, body.message[:60], t, t))
    db.execute("INSERT INTO messages(conversation_id, role, content, created_at) VALUES (?,?,?,?)",
               (cid, "user", body.message, t))
    history = db.query("SELECT role, content FROM messages WHERE conversation_id=? ORDER BY id DESC LIMIT 12", (cid,))
    history = list(reversed(history))
    context = ollama.build_context(body.project_id)

    # RAG: retrieve relevant knowledge chunks (semantic when available, keyword fallback)
    try:
        kb = await rag.retrieve_context(body.message, limit=4, project_id=body.project_id)
    except Exception:  # noqa: BLE001
        kb = {"text": "", "sources": []}
    messages: list[dict] = [{"role": "system", "content": ollama.system_prompt(context, kb["text"])}] + history

    async def gen():
        yield _sse({"type": "meta", "conversation_id": cid, "model": ai_runtime.model("general", body.project_id),
                    "context_chars": len(context), "sources": kb["sources"]})
        final_parts: list[str] = []
        tool_trace: list[dict] = []
        proposal_ids: list[int] = []
        try:
            for _round in range(MAX_TOOL_ROUNDS):
                tool_calls: list[dict] = []
                round_tokens = 0
                async for kind, payload in ai_runtime.stream_round(messages, tools=tools.TOOLS, function_key="general", project_id=body.project_id):
                    if kind == "token":
                        round_tokens += 1
                        final_parts.append(payload)
                        yield _sse({"type": "token", "text": payload})
                    elif kind == "tool_calls":
                        tool_calls = payload
                if not tool_calls:
                    break
                # Tokens streamed before a tool call are not part of the final answer
                if round_tokens:
                    final_parts = []
                    yield _sse({"type": "reset"})
                messages.append({
                    "role": "assistant", "content": "",
                    "tool_calls": [{"function": {"name": c["name"], "arguments": c["arguments"]}} for c in tool_calls],
                })
                for call in tool_calls:
                    res = await tools.dispatch(call["name"], call["arguments"], conversation_id=cid)
                    trace = {"tool": call["name"], "arguments": call["arguments"], "status": res.get("status")}
                    if res["status"] == "pending_approval":
                        prop = res["proposal"]
                        proposal_ids.append(prop["id"])
                        trace["summary"] = prop["summary"]
                        trace["proposal_id"] = prop["id"]
                        yield _sse({"type": "proposal", "proposal": prop})
                        model_content = {
                            "status": "pending_approval",
                            "message": f"Ação registada como proposta #{prop['id']} ({prop['summary']}). "
                                       "Não foi executada. Informe o utilizador que deve aprová-la na interface.",
                        }
                    else:
                        model_content = res.get("result") if res["status"] == "executed" else res
                    if not trace.get("summary"):
                        trace["summary"] = str(trace.get("summary") or (res.get("error") if isinstance(res, dict) else "") or "")
                    tool_trace.append(trace)
                    yield _sse({"type": "tool", "tool": trace})
                    messages.append({
                        "role": "tool", "tool_name": call["name"],
                        "content": json.dumps(model_content, ensure_ascii=False, default=str)[:6000],
                    })
        except Exception as exc:  # noqa: BLE001
            yield _sse({"type": "error", "message": f"Falha na geração: {exc}"})
        finally:
            answer = "".join(final_parts).strip()
            if answer or proposal_ids:
                suffix = ""
                if tool_trace:
                    suffix = "\n\n<!-- tools:" + ",".join(t["tool"] for t in tool_trace) + " -->"
                db.execute("INSERT INTO messages(conversation_id, role, content, created_at) VALUES (?,?,?,?)",
                           (cid, "assistant", (answer or "(proposta de ação)") + suffix, db.now()))
                db.execute("UPDATE conversations SET updated_at=? WHERE id=?", (db.now(), cid))
            yield _sse({"type": "done", "conversation_id": cid, "sources": kb["sources"],
                        "tools": tool_trace, "proposals": proposal_ids})

    return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# --- Canvas AI commands (preview -> approve -> apply) ---
@router.post("/boards/{bid}/ai/plan")
def canvas_plan(bid: int, body: dict):
    if not db.query_one("SELECT id FROM boards WHERE id=?", (bid,)):
        raise HTTPException(404, "Board not found")
    command = str(body.get("command") or "")
    if not command.strip():
        raise HTTPException(400, "Command is required")
    p = canvas_ai.plan(bid, command, body.get("project_id"), body.get("selection") or [])
    events.log("canvas.plan", "board", bid, f"AI plan preview: {p['kind']} — {p['summary']}", {"command": command})
    return p


@router.post("/boards/{bid}/ai/apply")
def canvas_apply(bid: int, body: dict):
    try:
        res = canvas_ai.apply(bid, body)
    except ValueError as exc:
        raise HTTPException(404, str(exc))
    events.log("canvas.plan_applied", "board", bid, f"AI plan approved: {body.get('kind')} — {body.get('summary', '')}",
               {"kind": body.get("kind"), "command": body.get("command")})
    res["board"] = get_board(bid)
    return res
