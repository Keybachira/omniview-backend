"""API integration tests against a temporary SQLite database (fixture `client` in conftest.py)."""
from datetime import date, timedelta


def _mk_project(client, name="Apollo"):
    r = client.post("/api/projects", json={"name": name, "priority": "high", "status": "active",
                                           "start_date": (date.today() - timedelta(days=10)).isoformat(),
                                           "due_date": (date.today() + timedelta(days=20)).isoformat()})
    assert r.status_code == 201, r.text
    return r.json()


def test_health_and_workspace(client):
    assert client.get("/api/health").json()["ok"] is True
    boards = client.get("/api/boards").json()
    assert len(boards) >= 1  # default board created


def test_project_crud_and_validation(client):
    p = _mk_project(client, "CRUD Test")
    assert p["owners"] == []
    r = client.patch(f"/api/projects/{p['id']}", json={"status": "completed"})
    assert r.json()["status"] == "completed"
    assert client.post("/api/projects", json={"name": ""}).status_code == 422
    assert client.delete(f"/api/projects/{p['id']}").json()["ok"] is True
    assert client.get(f"/api/projects/{p['id']}").status_code == 404


def test_tasks_dependencies_and_cycle(client):
    p = _mk_project(client, "Tasks Test")
    t1 = client.post("/api/tasks", json={"project_id": p["id"], "title": "A", "due_date": date.today().isoformat()}).json()
    t2 = client.post("/api/tasks", json={"project_id": p["id"], "title": "B"}).json()
    t3 = client.post("/api/tasks", json={"project_id": p["id"], "title": "C"}).json()
    d = client.post("/api/dependencies", json={"task_id": t2["id"], "depends_on_task_id": t1["id"]})
    assert d.status_code == 201
    # t3 depends on t2 (valid: chain t3 -> t2 -> t1)
    assert client.post("/api/dependencies", json={"task_id": t3["id"], "depends_on_task_id": t2["id"]}).status_code == 201
    # direct cycle: t1 depends on t2
    assert client.post("/api/dependencies", json={"task_id": t1["id"], "depends_on_task_id": t2["id"]}).status_code == 400
    # indirect cycle: t1 depends on t3 (t3 -> t2 -> t1 -> t3)
    assert client.post("/api/dependencies", json={"task_id": t1["id"], "depends_on_task_id": t3["id"]}).status_code == 400
    # self dependency
    assert client.post("/api/dependencies", json={"task_id": t1["id"], "depends_on_task_id": t1["id"]}).status_code == 400
    # duplicate
    assert client.post("/api/dependencies", json={"task_id": t2["id"], "depends_on_task_id": t1["id"]}).status_code == 400
    done = client.patch(f"/api/tasks/{t3['id']}", json={"status": "done"}).json()
    assert done["progress"] == 100 and done["completed_at"]


def test_canvas_autosave_and_sync(client):
    board = client.get("/api/boards").json()[0]
    bid = board["id"]
    node = {"board_id": bid, "type": "sticky", "x": 10, "y": 20, "width": 200, "height": 120, "data": {"text": "hello"}}
    assert client.put(f"/api/boards/{bid}/nodes/n-test1", json=node).status_code == 200
    assert client.put(f"/api/boards/{bid}/nodes/n-test2", json={**node, "x": 400}).status_code == 200
    edge = {"board_id": bid, "source": "n-test1", "target": "n-test2", "label": "goes to"}
    assert client.put(f"/api/boards/{bid}/edges/e-test1", json=edge).status_code == 200
    b = client.get(f"/api/boards/{bid}").json()
    assert any(n["id"] == "n-test1" and n["data"]["text"] == "hello" for n in b["nodes"])
    # persistence across re-read: delete node cascades its edges
    client.delete(f"/api/boards/{bid}/nodes/n-test1")
    b = client.get(f"/api/boards/{bid}").json()
    assert all(e["id"] != "e-test1" for e in b["edges"])
    # full sync restore
    sync = {"nodes": [{"id": "n-s1", "board_id": bid, "type": "text", "x": 1, "y": 2, "width": 100, "height": 50, "data": {"text": "x"}}], "edges": []}
    assert client.put(f"/api/boards/{bid}/sync", json=sync).json()["ok"] is True
    assert client.get(f"/api/boards/{bid}").json()["nodes"][0]["id"] == "n-s1"


def test_insights_detect_overdue_and_forecast(client):
    p = _mk_project(client, "Insights Test")
    yesterday = (date.today() - timedelta(days=2)).isoformat()
    client.post("/api/tasks", json={"project_id": p["id"], "title": "Tarefa atrasada", "due_date": yesterday, "priority": "critical"})
    r = client.get("/api/insights?force=true").json()
    assert r["data_version"]
    findings = r["findings"]
    assert any(f["category"] == "deadline" and "Tarefa atrasada" in f["title"] and f["kind"] == "fact" for f in findings)
    assert all(f["kind"] in ("fact", "estimate", "forecast") for f in findings)
    # cached second call
    r2 = client.get("/api/insights").json()
    assert r2["cached"] is True or r2["data_version"] != r["data_version"]


def test_analytics_chart(client):
    c = client.get("/api/analytics/chart?metric=task_status").json()
    assert c["metric"] == "task_status" and isinstance(c["series"], list)
    ov = client.get("/api/analytics/overview").json()
    assert "kpi" in ov and ov["kpi"]["projects"] >= 1


def test_notes_search_settings_export(client):
    n = client.post("/api/notes", json={"title": "Ideia X", "content": "conteúdo sobre roadmap", "tags": ["a"]}).json()
    assert n["tags"] == ["a"]
    assert any(x["id"] == n["id"] for x in client.get("/api/notes?q=roadmap").json())
    s = client.put("/api/settings", json={"temperature": 0.5, "model": "llama3.2:3b"}).json()
    assert s["temperature"] == 0.5
    dump = client.get("/api/export").json()
    assert dump["format"] == "omniview-backup" and dump["projects"]
    assert client.post("/api/import", json=dump).json()["ok"] is True
    assert client.post("/api/import", json={"format": "bad"}).status_code == 400


def test_canvas_ai_plan_and_apply(client):
    p = _mk_project(client, "AI Plan Test")
    bid = client.get("/api/boards").json()[0]["id"]
    swot = client.post(f"/api/boards/{bid}/ai/plan", json={"command": "Cria uma matriz SWOT"}).json()
    assert swot["kind"] == "swot" and len(swot["creates"]) == 5
    before = len(client.get(f"/api/boards/{bid}").json()["nodes"])
    res = client.post(f"/api/boards/{bid}/ai/apply", json=swot).json()
    assert res["ok"] is True
    after = client.get(f"/api/boards/{bid}").json()["nodes"]
    assert len(after) == before + 5  # not applied until approved
    client.post("/api/tasks", json={"project_id": p["id"], "title": "Design", "due_date": date.today().isoformat()})
    roadmap = client.post(f"/api/boards/{bid}/ai/plan", json={"command": "organiza numa roadmap", "project_id": p["id"]}).json()
    assert roadmap["kind"] == "roadmap" and len(roadmap["creates"]) >= 2
    org = client.post(f"/api/boards/{bid}/ai/plan", json={"command": "reorganiza este canvas"}).json()
    assert org["kind"] == "organize" and len(org["moves"]) == len(after)
    unknown = client.post(f"/api/boards/{bid}/ai/plan", json={"command": "faz magia"}).json()
    assert unknown["kind"] == "unknown"
