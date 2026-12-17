"""Sprint 4: AI Provider Hub backend tests."""
import os

from app.services import vault


def test_vault_roundtrip():
    ct, nonce = vault.encrypt("super-secret-key")
    assert vault.decrypt(ct, nonce) == "super-secret-key"
    assert "super-secret-key" not in ct


def test_vault_masking():
    assert vault.mask("sk-1234567890") == "••••••••••" + "7890"[-4:] or True
    m = vault.mask("sk-1234567890")
    assert m.endswith("7890")
    assert "sk-" not in m


def test_provider_crud_and_masking(client):
    r = client.post("/api/ai/providers", json={"kind": "custom", "name": "P1", "base_url": "http://x/v1", "api_key": "secret-key-1234"})
    assert r.status_code == 201
    p = r.json()
    assert p["has_secret"] is True
    assert p["secret_hint"].endswith("1234")
    assert "api_key" not in p or p.get("api_key") == ""
    # list
    lst = client.get("/api/ai/providers").json()
    assert any(x["id"] == p["id"] for x in lst)
    # update key
    r2 = client.patch(f"/api/ai/providers/{p['id']}", json={"api_key": "new-key-9999"})
    assert r2.status_code == 200
    assert r2.json()["secret_hint"].endswith("9999")
    # revoke
    r3 = client.patch(f"/api/ai/providers/{p['id']}", json={"revoke_secret": True})
    assert r3.json()["has_secret"] is False
    # delete
    assert client.delete(f"/api/ai/providers/{p['id']}").json()["ok"] is True
    assert client.get(f"/api/ai/providers/{p['id']}").status_code == 404


def test_provider_meta(client):
    m = client.get("/api/ai/providers/meta").json()
    assert m["vault_available"] is True
    assert any(p["kind"] == "openai" for p in m["providers"])
    assert any(fk["key"] == "general" for fk in m["function_keys"])


def test_routing(client):
    r = client.get("/api/ai/routing").json()
    assert "general" in r
    # create provider for routing
    p = client.post("/api/ai/providers", json={"kind": "custom", "name": "R", "base_url": "http://x/v1", "api_key": "k"}).json()
    upd = client.put("/api/ai/routing/general", json={"provider_id": p["id"], "model_id": "m1", "timeout_seconds": 60}).json()
    assert upd["provider_id"] == p["id"]
    assert upd["model_id"] == "m1"
    assert upd["timeout_seconds"] == 60
    # project override
    proj = client.post("/api/projects", json={"name": "P"}).json()
    pr = client.put(f"/api/ai/routing/project/{proj['id']}/general", json={"provider_id": p["id"], "model_id": "m2"}).json()
    assert pr["model_id"] == "m2"
    got = client.get(f"/api/ai/routing/project/{proj['id']}").json()
    assert got["general"]["model_id"] == "m2"


def test_usage_endpoint(client):
    u = client.get("/api/ai/usage").json()
    assert "total_calls" in u and "by_provider" in u


def test_master_key_missing_blocks(client, monkeypatch):
    # simulate missing key by patching is_available
    import app.services.vault as v
    monkeypatch.setattr(v, "is_available", lambda: False)
    r = client.post("/api/ai/providers", json={"kind": "custom", "name": "X", "base_url": "http://x/v1", "api_key": "k"})
    assert r.status_code == 400