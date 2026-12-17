"""Sprint 2 integration tests: automations, knowledge/RAG uploads, AI tool proposals, board import/export, filters."""
import asyncio
from datetime import date, timedelta
from pathlib import Path

from app.services import automations as auto_svc
from app.services import tools as tools_svc

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _project(client, name):
    r = client.post("/api/projects", json={"name": name, "status": "active", "priority": "high"})
    assert r.status_code == 201, r.text
    return r.json()


def test_settings_embed_model_and_project_memory(client):
    s = client.put("/api/settings", json={"embed_model": "bge-m3:latest"}).json()
    assert s["embed_model"] == "bge-m3:latest"
    client.put("/api/settings", json={"embed_model": ""})
    p = _project(client, "Memory Project")
    r = client.patch(f"/api/projects/{p['id']}", json={"memory": "Decisão: usar SQLite local."}).json()
    assert r["memory"] == "Decisão: usar SQLite local."
    assert client.get(f"/api/projects/{p['id']}").json()["memory"] == "Decisão: usar SQLite local."


def test_automation_engine(client):
    meta = client.get("/api/automations/meta").json()
    assert "task_overdue" in meta["conditions"] and "notify" in meta["actions"]
    defaults = client.get("/api/automations").json()
    assert len(defaults) >= 3

    p = _project(client, "Automation Project")
    yesterday = (date.today() - timedelta(days=3)).isoformat()
    t = client.post("/api/tasks", json={"project_id": p["id"], "title": "Automação atrasada", "due_date": yesterday}).json()

    # notify action
    a = client.post("/api/automations", json={
        "name": "Avisar atrasos", "trigger_type": "condition", "config": {"condition": "task_overdue"},
        "action_type": "notify", "action_config": {"severity": "critical"},
    }).json()
    r = client.post(f"/api/automations/{a['id']}/run").json()
    assert r["status"] in ("ok", "idle") and r["alerts"] >= 1 and r["created"] >= 1, r
    notes = client.get("/api/notifications").json()
    mine = [n for n in notes if n["source"] == f"automation:{a['id']}"]
    assert any("Automação atrasada" in n["title"] for n in mine)
    assert mine[0]["severity"] == "critical"
    runs = client.get(f"/api/automations/{a['id']}/runs").json()
    assert len(runs) >= 1 and runs[0]["status"] == "ok"

    # automatic run dedupes unread notifications
    with_notif = len([n for n in client.get("/api/notifications").json() if n["source"] == f"automation:{a['id']}"])
    auto_svc.run_automation(a["id"], manual=False)
    after = len([n for n in client.get("/api/notifications").json() if n["source"] == f"automation:{a['id']}"])
    assert after == with_notif  # no duplicate

    # disabled automations are skipped by the scheduler
    client.patch(f"/api/automations/{a['id']}", json={"enabled": False})
    assert auto_svc.run_automation(a["id"], manual=False)["status"] == "disabled"

    # create_task action
    a2 = client.post("/api/automations", json={
        "name": "Criar tarefa de correção", "trigger_type": "condition", "config": {"condition": "task_due_soon", "days": 5},
        "action_type": "create_task", "action_config": {"project_id": p["id"], "title": "[Automação] Rever prazos"},
    }).json()
    soon = (date.today() + timedelta(days=2)).isoformat()
    client.post("/api/tasks", json={"project_id": p["id"], "title": "Prazo próximo automação", "due_date": soon})
    r2 = client.post(f"/api/automations/{a2['id']}/run").json()
    assert r2["created"] >= 1, r2
    created = [x for x in client.get(f"/api/tasks?project_id={p['id']}").json() if x["title"] == "[Automação] Rever prazos"]
    assert len(created) == 1 and created[0]["priority"] == "high"

    # invalid condition rejected
    assert client.post("/api/automations", json={"name": "X", "trigger_type": "condition", "config": {"condition": "nope"}}).status_code == 400
    # notify read
    nid = mine[0]["id"]
    assert client.post(f"/api/notifications/{nid}/read").json()["ok"] is True
    assert client.post("/api/notifications/read-all").json()["ok"] is True
    assert all(n["read"] == 1 for n in client.get("/api/notifications").json())
    # delete automation
    assert client.delete(f"/api/automations/{a['id']}").json()["ok"] is True
    assert t["id"] > 0


def test_knowledge_upload_pdf_and_search(client):
    p = _project(client, "Knowledge Project")
    pdf = (FIXTURES / "sample.pdf").read_bytes()
    r = client.post("/api/knowledge/upload", files={"file": ("sample.pdf", pdf, "application/pdf")}, data={"project_id": str(p["id"])})
    assert r.status_code == 201, r.text
    up = r.json()
    assert up["text_extracted"] is True
    assert "OmniView Knowledge Test" in up["note"]["content"]
    assert up["note"]["project_id"] == p["id"]
    assert up["indexed"]["chunks"] >= 1
    note_id = up["note"]["id"]

    # file downloadable
    dl = client.get(f"/api/knowledge/files/{up['attachment']['id']}/download")
    assert dl.status_code == 200 and dl.content[:4] == b"%PDF"

    # search returns the uploaded document (semantic or keyword fallback)
    res = client.get("/api/knowledge/search", params={"q": "Apollo launches in January", "project_id": p["id"]}).json()
    assert res["mode"] in ("semantic", "keyword")
    assert any(x["note_id"] == note_id for x in res["results"]), res

    # reindex
    idx = client.post("/api/knowledge/reindex").json()
    assert idx["notes"] >= 1 and idx["chunks"] >= 1

    # status endpoint
    st = client.get("/api/knowledge/status").json()
    assert st["files"] >= 1 and st["chunks"] >= 1

    # empty file rejected
    assert client.post("/api/knowledge/upload", files={"file": ("empty.txt", b"", "text/plain")}).status_code == 400

    # plain text upload
    r2 = client.post("/api/knowledge/upload", files={"file": ("nota.txt", b"Roadmap Q1: entregar beta em dezembro.", "text/plain")}, data={"title": "Nota TXT"})
    assert r2.status_code == 201 and r2.json()["text_extracted"] is True
    assert client.get("/api/knowledge/search", params={"q": "entregar beta dezembro"}).json()["results"]

    # image upload stored, no OCR
    r3 = client.post("/api/knowledge/upload", files={"file": ("diagrama.png", b"\x89PNG\r\n\x1a\nfake", "image/png")})
    assert r3.status_code == 201 and r3.json()["text_extracted"] is False
    assert "Imagem importada" in r3.json()["note"]["content"]


def test_tools_and_proposals(client):
    tools_list = client.get("/api/ai/tools").json()["tools"]
    kinds = {t["name"]: t["kind"] for t in tools_list}
    assert kinds["list_projects"] == "read" and kinds["create_task"] == "write"

    p = _project(client, "Tools Project")

    # read tool runs immediately
    res = asyncio.run(tools_svc.dispatch("list_projects", {}))
    assert res["status"] == "executed" and any(x["name"] == "Tools Project" for x in res["result"]["projects"])
    res = asyncio.run(tools_svc.dispatch("get_project", {"project_id": p["id"]}))
    assert res["status"] == "executed" and res["result"]["project"]["id"] == p["id"]

    # write tool -> proposal pending; not executed until approve
    prop_res = asyncio.run(tools_svc.dispatch("create_task", {"project_id": p["id"], "title": "Tarefa criada pela IA", "priority": "high"}, None))
    assert prop_res["status"] == "pending_approval"
    prop = prop_res["proposal"]
    assert prop["status"] == "pending"
    assert not any(t["title"] == "Tarefa criada pela IA" for t in client.get(f"/api/tasks?project_id={p['id']}").json())
    assert any(x["id"] == prop["id"] for x in client.get("/api/ai/proposals?status=pending").json())

    ap = client.post(f"/api/ai/proposals/{prop['id']}/approve").json()["proposal"]
    assert ap["status"] == "approved", ap
    created = [t for t in client.get(f"/api/tasks?project_id={p['id']}").json() if t["title"] == "Tarefa criada pela IA"]
    assert len(created) == 1 and created[0]["priority"] == "high"

    # update_task_status proposal -> approve
    prop2 = asyncio.run(tools_svc.dispatch("update_task_status", {"task_id": created[0]["id"], "status": "done"}, None))["proposal"]
    ap2 = client.post(f"/api/ai/proposals/{prop2['id']}/approve").json()["proposal"]
    assert ap2["status"] == "approved"
    assert client.get(f"/api/tasks?project_id={p['id']}").json()
    assert [t for t in client.get(f"/api/tasks?project_id={p['id']}").json() if t["id"] == created[0]["id"]][0]["status"] == "done"

    # reject flow leaves data untouched
    prop3 = asyncio.run(tools_svc.dispatch("create_note", {"title": "Nota rejeitada", "content": "x"}, None))["proposal"]
    rj = client.post(f"/api/ai/proposals/{prop3['id']}/reject").json()["proposal"]
    assert rj["status"] == "rejected"
    assert not any(n["title"] == "Nota rejeitada" for n in client.get("/api/notes").json())
    # approving a rejected proposal is a no-op
    assert client.post(f"/api/ai/proposals/{prop3['id']}/approve").json()["proposal"]["status"] == "rejected"

    # invalid arguments -> failed on approval
    prop4 = asyncio.run(tools_svc.dispatch("create_task", {"project_id": 999999, "title": "Sem projeto"}, None))["proposal"]
    ap4 = client.post(f"/api/ai/proposals/{prop4['id']}/approve").json()["proposal"]
    assert ap4["status"] == "failed" and "não existe" in ap4["result"]

    # project memory + canvas sticky
    prop5 = asyncio.run(tools_svc.dispatch("save_project_memory", {"project_id": p["id"], "memory": "Facto guardado pela IA."}, None))["proposal"]
    assert client.post(f"/api/ai/proposals/{prop5['id']}/approve").json()["proposal"]["status"] == "approved"
    assert client.get(f"/api/projects/{p['id']}").json()["memory"] == "Facto guardado pela IA."
    board = client.get("/api/boards").json()[0]
    prop6 = asyncio.run(tools_svc.dispatch("add_canvas_sticky", {"board_id": board["id"], "text": "Sticky da IA"}, None))["proposal"]
    assert client.post(f"/api/ai/proposals/{prop6['id']}/approve").json()["proposal"]["status"] == "approved"
    assert any(n["data"]["text"] == "Sticky da IA" for n in client.get(f"/api/boards/{board['id']}").json()["nodes"])

    # unknown tool refused
    assert asyncio.run(tools_svc.dispatch("delete_everything", {}))["status"] == "error"
    assert client.post("/api/ai/proposals/999999/approve").status_code == 404


def test_board_export_import(client):
    b = client.post("/api/boards", json={"name": "Export Source"}).json()
    n1 = {"id": "n-src1", "board_id": b["id"], "type": "sticky", "x": 10, "y": 20, "width": 200, "height": 120, "data": {"text": "one"}}
    n2 = {"id": "n-src2", "board_id": b["id"], "type": "heading", "x": 300, "y": 20, "width": 240, "height": 60, "data": {"text": "two"}}
    assert client.put(f"/api/boards/{b['id']}/nodes/n-src1", json=n1).status_code == 200
    assert client.put(f"/api/boards/{b['id']}/nodes/n-src2", json=n2).status_code == 200
    assert client.put(f"/api/boards/{b['id']}/edges/e-src1", json={"board_id": b["id"], "source": "n-src1", "target": "n-src2", "label": "liga"}).status_code == 200

    exp = client.get(f"/api/boards/{b['id']}/export").json()
    assert exp["format"] == "omniview-board" and len(exp["nodes"]) == 2 and len(exp["edges"]) == 1
    exp["name"] = "Imported Copy"
    imp = client.post("/api/boards/import", json=exp)
    assert imp.status_code == 201, imp.text
    new_id = imp.json()["board"]["id"]
    assert new_id != b["id"] and imp.json()["imported_nodes"] == 2
    nb = client.get(f"/api/boards/{new_id}").json()
    assert len(nb["nodes"]) == 2 and len(nb["edges"]) == 1
    ids = {n["id"] for n in nb["nodes"]}
    assert all(n["id"].startswith("n-imp") for n in nb["nodes"])  # ids remapped, no collision
    assert nb["edges"][0]["source"] in ids and nb["edges"][0]["target"] in ids
    assert nb["edges"][0]["label"] == "liga"
    # original untouched
    assert len(client.get(f"/api/boards/{b['id']}").json()["nodes"]) == 2
    assert client.post("/api/boards/import", json={"format": "bad"}).status_code == 400


def test_analytics_filter_and_history(client):
    p1 = _project(client, "Chart Project A")
    p2 = _project(client, "Chart Project B")
    client.post("/api/tasks", json={"project_id": p1["id"], "title": "A1", "status": "done"})
    client.post("/api/tasks", json={"project_id": p1["id"], "title": "A2"})
    client.post("/api/tasks", json={"project_id": p2["id"], "title": "B1"})
    s1 = client.get(f"/api/analytics/chart?metric=task_status&project_id={p1['id']}").json()
    assert sum(x["value"] for x in s1["series"]) == 2
    assert "Chart Project A" in s1["title"]
    s2 = client.get("/api/analytics/chart?metric=weekly_completed").json()
    assert len(s2["series"]) == 8
    cum = client.get(f"/api/analytics/chart?metric=cumulative_completed&project_id={p1['id']}").json()
    assert cum["series"] and "acumulado" in cum["series"][0]
