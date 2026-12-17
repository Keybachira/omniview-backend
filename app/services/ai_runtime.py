"""Unified AI runtime.

All AI features should call into this module instead of talking to a single
provider directly. It resolves the provider account + model for a given function
(and optional project override), applies fallback on connection errors, and
exposes a streaming interface compatible with the legacy Ollama stream_round.
"""
from __future__ import annotations

import time
from typing import Any, AsyncIterator

from .. import db
from . import ai_hub, ollama, providers, vault


def _legacy_ollama_account():
    from .providers import ProviderAccount
    return providers.ProviderAccount(
        id=0,
        kind="ollama",
        name="Ollama (legacy)",
        base_url=ollama.base_url(),
        enabled=True,
        config={},
        api_key="",
    )


def resolve_account(function_key: str = "general", project_id: int | None = None):
    acc, model_id, params = ai_hub.resolve(function_key, project_id)
    if isinstance(acc, dict):
        try:
            acc = ai_hub.to_provider_account(acc)
        except Exception:  # noqa: BLE001
            acc = None
    if acc is None:
        acc = _legacy_ollama_account()
        if not model_id:
            model_id = ollama.model()
    if acc is None:
        acc = _legacy_ollama_account()
    return acc, (model_id or ""), params or {}


def _params_to_opts(params: dict) -> dict:
    out = {"temperature": ollama.temperature(), "num_ctx": ollama.num_ctx()}
    if params.get("temperature") is not None:
        try:
            out["temperature"] = float(params["temperature"])
        except (TypeError, ValueError):
            pass
    if params.get("max_tokens"):
        out["max_tokens"] = params["max_tokens"]
    if params.get("num_ctx"):
        try:
            out["num_ctx"] = int(params["num_ctx"])
        except (TypeError, ValueError):
            pass
    if params.get("timeout"):
        out["timeout"] = params["timeout"]
    return out


async def status(function_key: str = "general", project_id: int | None = None) -> dict:
    acc, model_id, params = resolve_account(function_key, project_id)
    kind = acc.kind
    if kind == "ollama":
        ok, err, lat = await providers.ollama_status(acc)
        # list models
        try:
            models = await providers.ollama_list_models(acc)
        except Exception:  # noqa: BLE001
            models = []
        models_out = [{"name": m["model_id"], "size": 0, "capabilities": m["capabilities"]} for m in models]
    elif kind == "anthropic":
        ok, err, lat = await providers.anthropic_status(acc)
        try:
            models = await providers.anthropic_list_models(acc)
        except Exception:  # noqa: BLE001
            models = []
        models_out = [{"name": m["model_id"], "size": 0, "capabilities": m["capabilities"]} for m in models]
    else:
        ok, err, lat = await providers.openai_status(acc)
        try:
            models = await providers.openai_list_models(acc)
        except Exception:  # noqa: BLE001
            models = []
        models_out = [{"name": m["model_id"], "size": 0, "capabilities": m["capabilities"]} for m in models]
    configured = model_id or (models_out[0]["name"] if models_out else "")
    # fallback to legacy ollama model listing if no account
    if acc.id == 0 and kind == "ollama":
        st = await ollama.status()
        return {
            "connected": st["connected"],
            "url": st["url"],
            "models": st["models"],
            "configured_model": ollama.model(),
            "error": st["error"],
            "provider_id": 0,
            "provider_kind": "ollama",
            "provider_name": acc.name,
        }
    return {
        "connected": ok,
        "url": providers.effective_base_url(acc),
        "models": models_out,
        "configured_model": configured or acc.config.get("default_model", ""),
        "error": err,
        "provider_id": acc.id,
        "provider_kind": kind,
        "provider_name": acc.name,
    }


def model(function_key: str = "general", project_id: int | None = None) -> str:
    acc, model_id, params = resolve_account(function_key, project_id)
    if model_id:
        return model_id
    if acc.id == 0:
        return ollama.model()
    # try first model in registry
    rows = db.query("SELECT model_id FROM ai_models WHERE provider_id=? AND available=1 ORDER BY model_id LIMIT 1", (acc.id,))
    if rows:
        return rows[0]["model_id"]
    return ""


async def stream_round(messages, tools=None, function_key: str = "general", project_id: int | None = None) -> AsyncIterator[tuple[str, Any]]:
    acc, model_id, params = resolve_account(function_key, project_id)
    opts = _params_to_opts(params)
    # ensure model
    if not model_id:
        model_id = model(function_key, project_id)
    t0 = time.monotonic()
    success = True
    err = ""
    tokens_in = 0
    tokens_out = 0
    try:
        if acc.kind == "ollama":
            async for item in providers.ollama_stream_chat(acc, messages, model_id, opts, tools):
                yield item
        elif acc.kind == "anthropic":
            async for item in providers.anthropic_stream_chat(acc, messages, model_id, opts, tools):
                yield item
        else:
            async for item in providers.openai_stream_chat(acc, messages, model_id, opts, tools):
                yield item
    except Exception as exc:  # noqa: BLE001
        success = False
        err = str(exc)
        # fallback
        routing = db.query_one("SELECT * FROM ai_routing WHERE function_key=?", (function_key,))
        fb_pid = routing["fallback_provider_id"] if routing else None
        fb_model = routing["fallback_model_id"] if routing else ""
        if fb_pid:
            fb_acc = ai_hub.get_account(fb_pid, include_secret=True)
            if fb_acc:
                fpa = ai_hub.to_provider_account(fb_acc)
                fm = fb_model or model_id
                try:
                    if fpa.kind == "ollama":
                        async for item in providers.ollama_stream_chat(fpa, messages, fm, opts, tools):
                            yield item
                    elif fpa.kind == "anthropic":
                        async for item in providers.anthropic_stream_chat(fpa, messages, fm, opts, tools):
                            yield item
                    else:
                        async for item in providers.openai_stream_chat(fpa, messages, fm, opts, tools):
                            yield item
                    success = True
                    err = ""
                    acc = fpa
                    model_id = fm
                except Exception as exc2:  # noqa: BLE001
                    success = False
                    err = str(exc2)
        if not success:
            raise RuntimeError(err)
    finally:
        latency = int((time.monotonic() - t0) * 1000)
        try:
            ai_hub.log_usage(acc.id if acc.id else None, model_id, function_key, project_id, tokens_in, tokens_out, latency, success, err)
        except Exception:  # noqa: BLE001
            pass