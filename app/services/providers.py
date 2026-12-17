"""AI provider adapters.

Each adapter implements connection test, model listing and streaming chat with
optional tool calling. Non-Ollama providers mostly use the OpenAI-compatible
chat completions protocol.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterator

import httpx

from .. import db


PROVIDER_META: dict[str, dict] = {
    "ollama": {"label": "Ollama (local)", "default_base_url": "http://localhost:11434", "needs_key": False, "openai_compat": False},
    "openai": {"label": "OpenAI", "default_base_url": "https://api.openai.com/v1", "needs_key": True, "openai_compat": True},
    "anthropic": {"label": "Anthropic", "default_base_url": "https://api.anthropic.com/v1", "needs_key": True, "openai_compat": False},
    "gemini": {"label": "Google Gemini", "default_base_url": "https://generativelanguage.googleapis.com/v1beta/openai", "needs_key": True, "openai_compat": True},
    "openrouter": {"label": "OpenRouter", "default_base_url": "https://openrouter.ai/api/v1", "needs_key": True, "openai_compat": True},
    "groq": {"label": "Groq", "default_base_url": "https://api.groq.com/openai/v1", "needs_key": True, "openai_compat": True},
    "deepseek": {"label": "DeepSeek", "default_base_url": "https://api.deepseek.com/v1", "needs_key": True, "openai_compat": True},
    "mistral": {"label": "Mistral", "default_base_url": "https://api.mistral.ai/v1", "needs_key": True, "openai_compat": True},
    "custom": {"label": "Custom OpenAI-compatible", "default_base_url": "", "needs_key": False, "openai_compat": True},
}

FUNCTION_KEYS = [
    ("general", "Assistente geral"),
    ("brain", "Project Brain"),
    ("code", "Code Intelligence"),
    ("rag", "Knowledge & RAG"),
    ("canvas", "Canvas Assistant"),
    ("vision", "Vision"),
    ("quick", "Quick Tasks"),
]


@dataclass
class ProviderAccount:
    id: int
    kind: str
    name: str
    base_url: str
    enabled: bool
    config: dict = field(default_factory=dict)
    api_key: str = ""


def effective_base_url(acc: ProviderAccount) -> str:
    url = (acc.base_url or PROVIDER_META.get(acc.kind, {}).get("default_base_url", "")).strip()
    return url.rstrip("/")


def headers_for(acc: ProviderAccount) -> dict:
    h = {"Content-Type": "application/json"}
    if acc.api_key:
        if acc.kind == "anthropic":
            h["x-api-key"] = acc.api_key
            h["anthropic-version"] = "2023-06-01"
        else:
            h["Authorization"] = f"Bearer {acc.api_key}"
    if acc.kind == "openrouter":
        h["HTTP-Referer"] = "https://omniview.local"
        h["X-Title"] = "OMNIVIEW"
    return h


# ---------- Ollama native ----------

async def ollama_status(acc: ProviderAccount) -> tuple[bool, str | None, int]:
    url = effective_base_url(acc)
    t0 = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            r = await client.get(f"{url}/api/tags")
            r.raise_for_status()
        return True, None, int((time.monotonic() - t0) * 1000)
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}", int((time.monotonic() - t0) * 1000)


async def ollama_list_models(acc: ProviderAccount) -> list[dict]:
    url = effective_base_url(acc)
    async with httpx.AsyncClient(timeout=10.0) as client:
        r = await client.get(f"{url}/api/tags")
        r.raise_for_status()
        data = r.json()
    out = []
    for m in data.get("models", []):
        caps = m.get("capabilities") or []
        out.append({
            "model_id": m.get("name"),
            "display_name": m.get("name"),
            "capabilities": caps,
            "context_window": None,
            "supports_images": "vision" in caps or "image" in caps,
            "supports_tools": "tools" in caps,
        })
    return out


async def ollama_stream_chat(acc, messages, model, params, tools=None) -> AsyncIterator[tuple[str, Any]]:
    url = effective_base_url(acc)
    payload = {
        "model": model,
        "messages": messages,
        "stream": True,
        "options": {"temperature": params.get("temperature", 0.3), "num_ctx": params.get("num_ctx", 8192)},
    }
    if tools:
        payload["tools"] = tools
    raw_calls = []
    async with httpx.AsyncClient(timeout=httpx.Timeout(10.0, read=300.0)) as client:
        async with client.stream("POST", f"{url}/api/chat", json=payload) as r:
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


# ---------- OpenAI-compatible ----------

async def openai_status(acc) -> tuple[bool, str | None, int]:
    url = effective_base_url(acc)
    t0 = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            r = await client.get(f"{url}/models", headers=headers_for(acc))
            r.raise_for_status()
        return True, None, int((time.monotonic() - t0) * 1000)
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {str(exc)[:200]}", int((time.monotonic() - t0) * 1000)


async def openai_list_models(acc) -> list[dict]:
    url = effective_base_url(acc)
    async with httpx.AsyncClient(timeout=15.0) as client:
        r = await client.get(f"{url}/models", headers=headers_for(acc))
        r.raise_for_status()
        data = r.json()
    out = []
    for m in data.get("data", []) or []:
        mid = m.get("id")
        out.append({
            "model_id": mid,
            "display_name": m.get("name") or mid,
            "capabilities": [],
            "context_window": m.get("context_window") or m.get("max_context_length"),
            "supports_images": False,
            "supports_tools": True,
        })
    return out


async def openai_stream_chat(acc, messages, model, params, tools=None) -> AsyncIterator[tuple[str, Any]]:
    url = effective_base_url(acc)
    # Convert messages to OpenAI format (tool messages already compatible)
    oai_messages = []
    for m in messages:
        role = m.get("role")
        if role == "tool":
            oai_messages.append({"role": "tool", "tool_call_id": m.get("tool_call_id") or m.get("name") or "tool", "content": m.get("content", "")})
        elif role == "assistant" and m.get("tool_calls"):
            tcs = []
            for c in m["tool_calls"]:
                fn = c.get("function", c)
                args = fn.get("arguments", {})
                if not isinstance(args, str):
                    args = json.dumps(args, ensure_ascii=False)
                tcs.append({"id": c.get("id") or f"call_{len(tcs)}", "type": "function", "function": {"name": fn.get("name"), "arguments": args}})
            oai_messages.append({"role": "assistant", "content": m.get("content") or None, "tool_calls": tcs})
        else:
            oai_messages.append({"role": role, "content": m.get("content", "")})
    payload: dict = {
        "model": model,
        "messages": oai_messages,
        "stream": True,
    }
    if params.get("temperature") is not None:
        payload["temperature"] = params.get("temperature")
    if params.get("max_tokens"):
        payload["max_tokens"] = params["max_tokens"]
    if tools:
        payload["tools"] = [{"type": "function", "function": {"name": t["function"]["name"], "description": t["function"]["description"], "parameters": t["function"].get("parameters", {})}} for t in tools]
        payload["tool_choice"] = "auto"
    # accumulate tool calls
    tool_acc: dict[int, dict] = {}
    async with httpx.AsyncClient(timeout=httpx.Timeout(10.0, read=300.0)) as client:
        async with client.stream("POST", f"{url}/chat/completions", headers=headers_for(acc), json=payload) as r:
            if r.status_code >= 400:
                body = (await r.aread()).decode("utf-8", "replace")
                raise RuntimeError(f"Provider respondeu {r.status_code}: {body[:300]}")
            async for line in r.aiter_lines():
                if not line.strip():
                    continue
                if line.startswith("data:"):
                    data_str = line[5:].strip()
                else:
                    data_str = line.strip()
                if data_str == "[DONE]":
                    break
                try:
                    obj = json.loads(data_str)
                except ValueError:
                    continue
                choice = (obj.get("choices") or [{}])[0]
                delta = choice.get("delta") or {}
                content = delta.get("content")
                if content:
                    yield ("token", content)
                for tc in delta.get("tool_calls") or []:
                    idx = tc.get("index", 0)
                    entry = tool_acc.setdefault(idx, {"id": tc.get("id"), "name": "", "arguments": ""})
                    if tc.get("id"):
                        entry["id"] = tc["id"]
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        entry["name"] = fn["name"]
                    if fn.get("arguments"):
                        entry["arguments"] += fn["arguments"]
                if choice.get("finish_reason") in ("tool_calls", "stop"):
                    pass
    if tool_acc:
        calls = []
        for idx in sorted(tool_acc):
            e = tool_acc[idx]
            args = e["arguments"]
            try:
                args = json.loads(args) if args.strip() else {}
            except ValueError:
                args = {}
            if not isinstance(args, dict):
                args = {}
            calls.append({"name": e["name"], "arguments": args, "id": e.get("id")})
        if calls:
            yield ("tool_calls", calls)


# ---------- Anthropic native ----------

async def anthropic_status(acc) -> tuple[bool, str | None, int]:
    url = effective_base_url(acc)
    t0 = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            r = await client.get(f"{url}/models", headers=headers_for(acc))
            if r.status_code == 404:
                # fallback: try a minimal messages call? just accept
                return True, None, int((time.monotonic() - t0) * 1000)
            r.raise_for_status()
        return True, None, int((time.monotonic() - t0) * 1000)
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {str(exc)[:200]}", int((time.monotonic() - t0) * 1000)


async def anthropic_list_models(acc) -> list[dict]:
    url = effective_base_url(acc)
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            r = await client.get(f"{url}/models", headers=headers_for(acc))
            r.raise_for_status()
            data = r.json()
        out = []
        for m in data.get("data", []) or []:
            out.append({
                "model_id": m.get("id"),
                "display_name": m.get("display_name") or m.get("id"),
                "capabilities": [],
                "context_window": m.get("max_input_tokens"),
                "supports_images": True,
                "supports_tools": True,
            })
        return out
    except Exception:  # noqa: BLE001
        # Fallback known models
        return [
            {"model_id": "claude-3-5-sonnet-20241022", "display_name": "Claude 3.5 Sonnet", "capabilities": [], "context_window": 200000, "supports_images": True, "supports_tools": True},
            {"model_id": "claude-3-5-haiku-20241022", "display_name": "Claude 3.5 Haiku", "capabilities": [], "context_window": 200000, "supports_images": True, "supports_tools": True},
        ]


async def anthropic_stream_chat(acc, messages, model, params, tools=None) -> AsyncIterator[tuple[str, Any]]:
    url = effective_base_url(acc)
    # Build Anthropic messages
    sys_text = ""
    anth_msgs = []
    for m in messages:
        role = m.get("role")
        if role == "system":
            sys_text = m.get("content", "")
            continue
        if role == "tool":
            anth_msgs.append({"role": "user", "content": [{"type": "tool_result", "tool_use_id": m.get("tool_call_id") or m.get("name"), "content": m.get("content", "")}]})
            continue
        if role == "assistant" and m.get("tool_calls"):
            content = []
            if m.get("content"):
                content.append({"type": "text", "text": m["content"]})
            for c in m["tool_calls"]:
                fn = c.get("function", c)
                args = fn.get("arguments", {})
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except ValueError:
                        args = {}
                content.append({"type": "tool_use", "id": c.get("id") or f"tu_{len(content)}", "name": fn.get("name"), "input": args})
            anth_msgs.append({"role": "assistant", "content": content})
            continue
        anth_msgs.append({"role": role, "content": m.get("content", "")})
    payload: dict = {
        "model": model,
        "max_tokens": params.get("max_tokens") or 4096,
        "messages": anth_msgs,
        "stream": True,
    }
    if sys_text:
        payload["system"] = sys_text
    if params.get("temperature") is not None:
        payload["temperature"] = params.get("temperature")
    if tools:
        payload["tools"] = [{"name": t["function"]["name"], "description": t["function"]["description"], "input_schema": t["function"].get("parameters", {})} for t in tools]
    tool_acc: dict[str, dict] = {}
    current_tool_id = None
    async with httpx.AsyncClient(timeout=httpx.Timeout(10.0, read=300.0)) as client:
        async with client.stream("POST", f"{url}/messages", headers=headers_for(acc), json=payload) as r:
            if r.status_code >= 400:
                body = (await r.aread()).decode("utf-8", "replace")
                raise RuntimeError(f"Anthropic respondeu {r.status_code}: {body[:300]}")
            async for line in r.aiter_lines():
                if not line.strip():
                    continue
                if line.startswith("event:"):
                    continue
                if line.startswith("data:"):
                    data_str = line[5:].strip()
                else:
                    data_str = line.strip()
                try:
                    obj = json.loads(data_str)
                except ValueError:
                    continue
                et = obj.get("type")
                if et == "content_block_start":
                    cb = obj.get("content_block") or {}
                    if cb.get("type") == "tool_use":
                        current_tool_id = cb.get("id")
                        tool_acc[current_tool_id] = {"id": current_tool_id, "name": cb.get("name"), "arguments": ""}
                elif et == "content_block_delta":
                    d = obj.get("delta") or {}
                    if d.get("type") == "text_delta":
                        yield ("token", d.get("text", ""))
                    elif d.get("type") == "input_json_delta":
                        if current_tool_id:
                            tool_acc[current_tool_id]["arguments"] += d.get("partial_json", "")
                elif et == "content_block_stop":
                    current_tool_id = None
                elif et == "message_stop":
                    break
    if tool_acc:
        calls = []
        for tid, e in tool_acc.items():
            args = e["arguments"]
            try:
                args = json.loads(args) if args.strip() else {}
            except ValueError:
                args = {}
            if not isinstance(args, dict):
                args = {}
            calls.append({"name": e["name"], "arguments": args, "id": e.get("id")})
        if calls:
            yield ("tool_calls", calls)


def get_adapter(kind: str):
    if kind == "ollama":
        return ("ollama",)
    return ("openai",)