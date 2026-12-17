"""AI Provider Hub endpoints."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException

from .. import db
from ..services import ai_hub, providers, vault

router = APIRouter(prefix="/api", tags=["ai-providers"])


@router.get("/ai/providers/meta")
def meta():
    return {
        "vault_available": vault.is_available(),
        "master_key_env": "OMNIVIEW_MASTER_KEY",
        "providers": [
            {"kind": k, "label": v["label"], "default_base_url": v["default_base_url"], "needs_key": v["needs_key"]}
            for k, v in providers.PROVIDER_META.items()
        ],
        "function_keys": [{"key": k, "label": lbl} for k, lbl in providers.FUNCTION_KEYS],
    }


@router.get("/ai/providers")
def list_accounts():
    return ai_hub.list_accounts()


@router.post("/ai/providers", status_code=201)
def create_account(body: dict):
    try:
        return ai_hub.create_account(body)
    except RuntimeError as exc:
        raise HTTPException(400, str(exc))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, str(exc))


@router.get("/ai/providers/{aid}")
def get_account(aid: int):
    acc = ai_hub.get_account(aid)
    if not acc:
        raise HTTPException(404, "Provider not found")
    return acc


@router.patch("/ai/providers/{aid}")
def update_account(aid: int, body: dict):
    try:
        res = ai_hub.update_account(aid, body)
    except RuntimeError as exc:
        raise HTTPException(400, str(exc))
    if not res:
        raise HTTPException(404, "Provider not found")
    return res


@router.delete("/ai/providers/{aid}")
def delete_account(aid: int):
    ai_hub.delete_account(aid)
    return {"ok": True}


@router.post("/ai/providers/{aid}/test")
async def test_account(aid: int):
    try:
        return await ai_hub.test_account(aid)
    except ValueError as exc:
        raise HTTPException(404, str(exc))


@router.get("/ai/providers/{aid}/models")
async def list_models(aid: int, refresh: bool = False):
    try:
        if refresh:
            return await ai_hub.list_models_for(aid, refresh=True)
        rows = ai_hub.list_models(aid)
        if not rows:
            return await ai_hub.list_models_for(aid, refresh=True)
        return rows
    except ValueError as exc:
        raise HTTPException(404, str(exc))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, str(exc))


@router.get("/ai/models")
def all_models(provider_id: int | None = None):
    return ai_hub.list_models(provider_id)


@router.get("/ai/routing")
def get_routing():
    return ai_hub.get_routing()


@router.put("/ai/routing/{function_key}")
def set_routing(function_key: str, body: dict):
    return ai_hub.set_routing(function_key, body)


@router.get("/ai/routing/project/{project_id}")
def get_project_routing(project_id: int):
    return ai_hub.get_project_routing(project_id)


@router.put("/ai/routing/project/{project_id}/{function_key}")
def set_project_routing(project_id: int, function_key: str, body: dict):
    return ai_hub.set_project_routing(project_id, function_key, body.get("provider_id"), body.get("model_id", ""))


@router.get("/ai/usage")
def usage(days: int = 30):
    return ai_hub.usage_summary(days)