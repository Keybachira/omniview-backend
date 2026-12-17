"""AI Provider Hub service.

Manages provider accounts (with encrypted credentials), model registry, routing
configuration and usage logging.
"""
from __future__ import annotations

import json
import time
from typing import Any

from .. import db
from . import providers, vault


def _row_to_account(row: dict, include_secret: bool = False) -> dict:
    from .vault import decrypt
    acc = {
        "id": row["id"],
        "kind": row["kind"],
        "name": row["name"],
        "base_url": row["base_url"],
        "enabled": bool(row["enabled"]),
        "config": db.loads(row["config"], {}),
        "secret_hint": row["secret_hint"] or "",
        "has_secret": bool(row["secret_ciphertext"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "last_tested_at": row["last_tested_at"],
        "last_status": row["last_status"],
        "last_error": row["last_error"],
        "last_latency_ms": row["last_latency_ms"],
    }
    if include_secret and row["secret_ciphertext"] and row["secret_nonce"]:
        try:
            acc["api_key"] = decrypt(row["secret_ciphertext"], row["secret_nonce"])
        except Exception:  # noqa: BLE001
            acc["api_key"] = ""
    else:
        acc["api_key"] = ""
    return acc


def list_accounts() -> list[dict]:
    rows = db.query("SELECT * FROM ai_provider_accounts ORDER BY id")
    return [_row_to_account(r) for r in rows]


def get_account(aid: int, include_secret: bool = False) -> dict | None:
    row = db.query_one("SELECT * FROM ai_provider_accounts WHERE id=?", (aid,))
    if not row:
        return None
    return _row_to_account(row, include_secret=include_secret)


def create_account(data: dict) -> dict:
    from .vault import encrypt, is_available
    if not is_available():
        raise RuntimeError("Master key unavailable; cannot store credentials.")
    t = db.now()
    kind = data["kind"]
    name = data["name"]
    base_url = data.get("base_url", "") or ""
    enabled = bool(data.get("enabled", True))
    config = data.get("config") or {}
    api_key = data.get("api_key") or ""
    ct = nonce = None
    hint = ""
    if api_key:
        ct, nonce = encrypt(api_key)
        hint = vault.mask(api_key)
    aid = db.execute(
        "INSERT INTO ai_provider_accounts(kind,name,base_url,enabled,config,secret_ciphertext,secret_nonce,secret_hint,created_at,updated_at,last_status) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (kind, name, base_url, 1 if enabled else 0, db.dumps(config), ct, nonce, hint, t, t, "unknown"),
    )
    return get_account(aid)


def update_account(aid: int, data: dict) -> dict | None:
    acc = get_account(aid)
    if not acc:
        return None
    from .vault import encrypt, is_available
    fields = []
    params = []
    if "name" in data and data["name"] is not None:
        fields.append("name=?"); params.append(data["name"])
    if "base_url" in data and data["base_url"] is not None:
        fields.append("base_url=?"); params.append(data["base_url"])
    if "enabled" in data and data["enabled"] is not None:
        fields.append("enabled=?"); params.append(1 if data["enabled"] else 0)
    if "config" in data and data["config"] is not None:
        fields.append("config=?"); params.append(db.dumps(data["config"]))
    if "api_key" in data:
        if data["api_key"] is None or data["api_key"] == "":
            # revoke if explicitly empty? only revoke if key provided as empty string intent; here keep existing unless provided empty with revoke flag
            pass
        else:
            if not is_available():
                raise RuntimeError("Master key unavailable.")
            ct, nonce = encrypt(data["api_key"])
            fields.append("secret_ciphertext=?"); params.append(ct)
            fields.append("secret_nonce=?"); params.append(nonce)
            fields.append("secret_hint=?"); params.append(vault.mask(data["api_key"]))
    if "revoke_secret" in data and data["revoke_secret"]:
        fields.append("secret_ciphertext=?"); params.append(None)
        fields.append("secret_nonce=?"); params.append(None)
        fields.append("secret_hint=?"); params.append("")
    fields.append("updated_at=?"); params.append(db.now())
    params.append(aid)
    db.execute(f"UPDATE ai_provider_accounts SET {', '.join(fields)} WHERE id=?", params)
    return get_account(aid)


def delete_account(aid: int) -> bool:
    db.execute("DELETE FROM ai_provider_accounts WHERE id=?", (aid,))
    return True


def to_provider_account(acc: dict) -> providers.ProviderAccount:
    include = get_account(acc["id"], include_secret=True)
    key = include.get("api_key", "") if include else ""
    return providers.ProviderAccount(
        id=acc["id"], kind=acc["kind"], name=acc["name"], base_url=acc["base_url"],
        enabled=acc["enabled"], config=acc["config"], api_key=key,
    )


async def test_account(aid: int) -> dict:
    acc = get_account(aid, include_secret=True)
    if not acc:
        raise ValueError("Account not found")
    pa = to_provider_account(acc)
    t0 = time.monotonic()
    kind = pa.kind
    if kind == "ollama":
        ok, err, lat = await providers.ollama_status(pa)
    elif kind == "anthropic":
        ok, err, lat = await providers.anthropic_status(pa)
    else:
        ok, err, lat = await providers.openai_status(pa)
    status = "connected" if ok else "error"
    db.execute(
        "UPDATE ai_provider_accounts SET last_tested_at=?, last_status=?, last_error=?, last_latency_ms=?, updated_at=? WHERE id=?",
        (db.now(), status, err or "", lat, db.now(), aid),
    )
    return {"ok": ok, "error": err, "latency_ms": lat, "status": status}


async def list_models_for(aid: int, refresh: bool = False) -> list[dict]:
    acc = get_account(aid, include_secret=True)
    if not acc:
        raise ValueError("Account not found")
    pa = to_provider_account(acc)
    kind = pa.kind
    if kind == "ollama":
        fetched = await providers.ollama_list_models(pa)
    elif kind == "anthropic":
        fetched = await providers.anthropic_list_models(pa)
    else:
        fetched = await providers.openai_list_models(pa)
    # upsert
    t = db.now()
    existing = {r["model_id"]: r for r in db.query("SELECT * FROM ai_models WHERE provider_id=?", (aid,))}
    seen = set()
    for m in fetched:
        mid = m["model_id"]
        seen.add(mid)
        if mid in existing:
            db.execute(
                "UPDATE ai_models SET display_name=?, capabilities=?, context_window=?, supports_images=?, supports_tools=?, available=1, last_seen_at=? WHERE provider_id=? AND model_id=?",
                (m["display_name"], db.dumps(m["capabilities"]), m["context_window"], 1 if m["supports_images"] else 0, 1 if m["supports_tools"] else 0, t, aid, mid),
            )
        else:
            db.execute(
                "INSERT INTO ai_models(provider_id,model_id,display_name,capabilities,context_window,supports_images,supports_tools,available,last_seen_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (aid, mid, m["display_name"], db.dumps(m["capabilities"]), m["context_window"], 1 if m["supports_images"] else 0, 1 if m["supports_tools"] else 0, 1, t),
            )
    # mark missing as unavailable? keep available=1 for cached; set available=0 for not seen
    for mid in existing:
        if mid not in seen:
            db.execute("UPDATE ai_models SET available=0, last_seen_at=? WHERE provider_id=? AND model_id=?", (t, aid, mid))
    rows = db.query("SELECT * FROM ai_models WHERE provider_id=? ORDER BY available DESC, model_id", (aid,))
    return [_model_row(r) for r in rows]


def _model_row(r: dict) -> dict:
    return {
        "id": r["id"],
        "provider_id": r["provider_id"],
        "model_id": r["model_id"],
        "display_name": r["display_name"],
        "capabilities": db.loads(r["capabilities"], []),
        "context_window": r["context_window"],
        "supports_images": bool(r["supports_images"]),
        "supports_tools": bool(r["supports_tools"]),
        "available": bool(r["available"]),
        "last_seen_at": r["last_seen_at"],
    }


def list_models(provider_id: int | None = None) -> list[dict]:
    if provider_id:
        rows = db.query("SELECT * FROM ai_models WHERE provider_id=? ORDER BY available DESC, model_id", (provider_id,))
    else:
        rows = db.query("SELECT * FROM ai_models ORDER BY available DESC, model_id")
    return [_model_row(r) for r in rows]


# ---------- Routing ----------

FUNCTION_KEYS = providers.FUNCTION_KEYS


def ensure_routing_rows():
    t = db.now()
    for key, _label in FUNCTION_KEYS:
        existing = db.query_one("SELECT function_key FROM ai_routing WHERE function_key=?", (key,))
        if not existing:
            db.execute("INSERT INTO ai_routing(function_key, model_id, updated_at) VALUES (?,?,?)", (key, "", t))


def get_routing() -> dict:
    ensure_routing_rows()
    rows = db.query("SELECT * FROM ai_routing")
    out = {}
    for r in rows:
        acc = get_account(r["provider_id"]) if r["provider_id"] else None
        fb = get_account(r["fallback_provider_id"]) if r["fallback_provider_id"] else None
        out[r["function_key"]] = {
            "function_key": r["function_key"],
            "provider_id": r["provider_id"],
            "provider_name": acc["name"] if acc else None,
            "provider_kind": acc["kind"] if acc else None,
            "model_id": r["model_id"],
            "fallback_provider_id": r["fallback_provider_id"],
            "fallback_provider_name": fb["name"] if fb else None,
            "fallback_model_id": r["fallback_model_id"],
            "timeout_seconds": r["timeout_seconds"],
            "max_tokens": r["max_tokens"],
            "params": db.loads(r["params"], {}),
            "updated_at": r["updated_at"],
        }
    return out


def set_routing(function_key: str, data: dict) -> dict:
    ensure_routing_rows()
    t = db.now()
    existing = db.query_one("SELECT * FROM ai_routing WHERE function_key=?", (function_key,))
    if not existing:
        db.execute("INSERT INTO ai_routing(function_key, updated_at) VALUES (?,?)", (function_key, t))
    fields = []
    params = []
    for k in ("provider_id", "model_id", "fallback_provider_id", "fallback_model_id", "timeout_seconds", "max_tokens"):
        if k in data:
            fields.append(f"{k}=?")
            params.append(data[k])
    if "params" in data and data["params"] is not None:
        fields.append("params=?")
        params.append(db.dumps(data["params"]))
    fields.append("updated_at=?")
    params.append(t)
    params.append(function_key)
    db.execute(f"UPDATE ai_routing SET {', '.join(fields)} WHERE function_key=?", params)
    return get_routing().get(function_key, {})


def get_project_routing(project_id: int) -> dict:
    rows = db.query("SELECT * FROM ai_project_routing WHERE project_id=?", (project_id,))
    out = {}
    for r in rows:
        out[r["function_key"]] = {"provider_id": r["provider_id"], "model_id": r["model_id"]}
    return out


def set_project_routing(project_id: int, function_key: str, provider_id, model_id) -> dict:
    existing = db.query_one("SELECT * FROM ai_project_routing WHERE project_id=? AND function_key=?", (project_id, function_key))
    if existing:
        db.execute("UPDATE ai_project_routing SET provider_id=?, model_id=? WHERE project_id=? AND function_key=?", (provider_id, model_id, project_id, function_key))
    else:
        db.execute("INSERT INTO ai_project_routing(project_id, function_key, provider_id, model_id) VALUES (?,?,?,?)", (project_id, function_key, provider_id, model_id))
    return {"project_id": project_id, "function_key": function_key, "provider_id": provider_id, "model_id": model_id}


def resolve(function_key: str, project_id: int | None = None) -> tuple[Any, str, dict]:
    """Return (ProviderAccount dict, model_id, params) for a function."""
    # project override
    provider_id = None
    model_id = ""
    if project_id:
        pr = db.query_one("SELECT * FROM ai_project_routing WHERE project_id=? AND function_key=?", (project_id, function_key))
        if pr:
            provider_id = pr["provider_id"]
            model_id = pr["model_id"] or ""
    routing = db.query_one("SELECT * FROM ai_routing WHERE function_key=?", (function_key,))
    if routing:
        if provider_id is None:
            provider_id = routing["provider_id"]
        if not model_id:
            model_id = routing["model_id"] or ""
        params = {"timeout": routing["timeout_seconds"], "max_tokens": routing["max_tokens"]}
        params.update(db.loads(routing["params"], {}))
    else:
        params = {}
    # fallback to global default model/provider if none
    if provider_id is None:
        # try ollama default account? create virtual? We'll handle in runtime: if None, use ollama settings
        pass
    acc = get_account(provider_id) if provider_id else None
    if acc:
        acc = get_account(provider_id, include_secret=True)
    return acc, model_id, params


def log_usage(provider_id, model_id, function_key, project_id, tokens_in, tokens_out, latency_ms, success, error="", cost_estimate=None, reported_cost=None):
    db.execute(
        "INSERT INTO ai_usage(provider_id,model_id,function_key,project_id,tokens_in,tokens_out,latency_ms,cost_estimate,reported_cost,success,error,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (provider_id, model_id, function_key, project_id, tokens_in, tokens_out, latency_ms, cost_estimate, reported_cost, 1 if success else 0, error, db.now()),
    )


def usage_summary(days: int = 30) -> dict:
    rows = db.query("SELECT * FROM ai_usage WHERE created_at >= datetime('now', ?)", (f"-{days} days",))
    # aggregate
    by_provider = {}
    total_tokens = 0
    total_calls = len(rows)
    errors = 0
    for r in rows:
        pid = r["provider_id"]
        by_provider.setdefault(pid, {"calls": 0, "tokens_in": 0, "tokens_out": 0, "errors": 0, "latency_ms": 0})
        by_provider[pid]["calls"] += 1
        by_provider[pid]["tokens_in"] += r["tokens_in"]
        by_provider[pid]["tokens_out"] += r["tokens_out"]
        by_provider[pid]["latency_ms"] += r["latency_ms"]
        if not r["success"]:
            by_provider[pid]["errors"] += 1
            errors += 1
        total_tokens += r["tokens_in"] + r["tokens_out"]
    # attach names
    for pid, agg in by_provider.items():
        acc = get_account(pid) if pid else None
        agg["provider_name"] = acc["name"] if acc else "Ollama/legacy"
        agg["provider_kind"] = acc["kind"] if acc else "ollama"
    return {"total_calls": total_calls, "total_tokens": total_tokens, "errors": errors, "by_provider": by_provider}