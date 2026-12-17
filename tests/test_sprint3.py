"""Sprint 3 integration tests: workspace connection, discovery, import, analysis, monitoring, brain tools and local canvas."""
import asyncio
import json
import time
from pathlib import Path

import pytest

from app import db
from app.services import discovery, local_analysis, ollama, tools as tools_svc
from app.services import workspace as workspace_svc

SECRET = "fixture marker value for tests only"


def _write(path: Path, content: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _build_workspace(root: Path) -> None:
    # alpha-web: Node/Next/React project with tests, docs, git folder, secrets and dependency folders
    alpha = root / "alpha"
    _write(alpha / "package.json", json.dumps({
        "name": "alpha-web", "version": "1.0.0", "description": "Alpha web application",
        "scripts": {"dev": "next dev", "build": "next build", "test": "jest"},
        "dependencies": {"next": "14.0.0", "react": "18.2.0", "react-dom": "18.2.0"},
        "devDependencies": {"typescript": "5.4.0", "jest": "29.7.0", "tailwindcss": "3.4.0"},
    }, indent=2))
    _write(alpha / "README.md", "# Alpha Project\n\nAplicacao web de exemplo para testes de descoberta.\n")
    _write(alpha / "package-lock.json", "{}")
    _write(alpha / "tsconfig.json", "{}")
    _write(alpha / "src" / "app.tsx", "export default function App() { return <div>Alpha</div> }\n")
    _write(alpha / "src" / "old.ts", "export const old = 1\n")
    _write(alpha / "tests" / "app.test.tsx", "test('renders', () => { expect(true).toBe(true) })\n")
    _write(alpha / "duplicate.txt", "shared duplicate content\n")
    _write(alpha / ".gitignore", "node_modules\n.env\n")
    _write(alpha / ".git" / "HEAD", "ref: refs/heads/main\n")
    _write(alpha / ".git" / "logs" / "HEAD", "0" * 40 + " " + "0" * 40 + " Test <t@t> 1700000000 +0000\tinitial commit\n")
    # Never read/index these:
    _write(alpha / ".env", f"API_TOKEN={SECRET}\n")
    _write(alpha / "api_token.txt", f"token={SECRET}\n")
    _write(alpha / "cert.pem", f"PRIVATE KEY {SECRET}\n")
    _write(alpha / "node_modules" / "evil" / "package.json", '{"name":"evil"}')
    _write(alpha / "node_modules" / "evil" / "secret.js", f"// {SECRET}\n")
    _write(alpha / "vendor" / "lib" / "x.go", "package lib\n")

    # beta-api: Python/FastAPI without README, tests or git
    beta = root / "beta"
    _write(beta / "pyproject.toml", '[project]\nname = "beta-api"\ndescription = "Beta API"\ndependencies = ["fastapi>=0.110", "uvicorn>=0.29", "pydantic>=2.6"]\n')
    _write(beta / "requirements.txt", "fastapi>=0.110\nuvicorn>=0.29\n")
    _write(beta / "app" / "main.py", "from fastapi import FastAPI\napp = FastAPI()\n")
    _write(beta / "duplicate.txt", "shared duplicate content\n")

    # monorepo: workspaces in packages/* -> children are modules, not separate projects
    mono = root / "mono"
    _write(mono / "package.json", json.dumps({
        "name": "mono-root", "private": True, "workspaces": ["packages/*"],
        "scripts": {"build": "turbo build"},
        "devDependencies": {"turbo": "2.0.0"},
    }))
    _write(mono / "README.md", "# Mono Root\n\nMonorepo de exemplo.\n")
    _write(mono / "packages" / "web" / "package.json", json.dumps({"name": "web", "dependencies": {"react": "18.2.0", "vite": "5.0.0"}}))
    _write(mono / "packages" / "web" / "src" / "main.tsx", "console.log('web')\n")
    _write(mono / "packages" / "api" / "package.json", json.dumps({"name": "api", "dependencies": {"express": "4.19.0"}}))
    _write(mono / "packages" / "api" / "src" / "server.js", "console.log('api')\n")

    # README-only container folder with a nested Rust project -> container is skipped, nested project is found
    _write(root / "docs-group" / "README.md", "# Docs Group\n\nPasta de agrupamento, nao e um projeto.\n")
    _write(root / "docs-group" / "tool" / "Cargo.toml", '[package]\nname = "tool-rust"\nversion = "0.1.0"\n\n[dependencies]\nserde = "1.0"\n')
    _write(root / "docs-group" / "tool" / "src" / "main.rs", "fn main() {}\n")

    # not a project
    _write(root / "emptyfolder" / "notes.txt", "just some notes\n")


def _wait_analysis(client, local_id: int, timeout: float = 25.0) -> dict:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = client.get(f"/api/local/projects/{local_id}/analysis").json().get("analysis")
        if last and last.get("status") in ("done", "error"):
            return last
        time.sleep(0.1)
    raise AssertionError(f"analysis did not finish: {last}")


def _project_by_path(client, path: str) -> dict:
    rows = client.get("/api/local/projects?include_ignored=true").json()
    return next(r for r in rows if r["path"] == path)


@pytest.fixture(scope="module")
def env(client, tmp_path_factory):
    root = tmp_path_factory.mktemp("ov-local-ws")
    _build_workspace(root)
    r = client.post("/api/workspace/directories", json={"path": str(root), "label": "Test Workspace"})
    assert r.status_code == 201, r.text
    directory = r.json()
    scan = client.post(f"/api/workspace/directories/{directory['id']}/scan")
    assert scan.status_code == 200, scan.text
    scan_data = scan.json()
    alpha = _project_by_path(client, str(root / "alpha"))
    beta = _project_by_path(client, str(root / "beta"))
    mono = _project_by_path(client, str(root / "mono"))
    tool = _project_by_path(client, str(root / "docs-group" / "tool"))
    # import alpha + beta (auto analysis)
    imp = client.post("/api/local/projects/import", json={"ids": [alpha["id"], beta["id"]]})
    assert imp.status_code == 200, imp.text
    imp_data = imp.json()
    assert imp_data["imported"] == 2
    alpha_an = _wait_analysis(client, alpha["id"])
    beta_an = _wait_analysis(client, beta["id"])
    alpha = _project_by_path(client, str(root / "alpha"))
    beta = _project_by_path(client, str(root / "beta"))
    return {"root": root, "directory": directory, "scan": scan_data, "alpha": alpha, "beta": beta, "mono": mono, "tool": tool,
            "alpha_pid": alpha["imported_project_id"], "beta_pid": beta["imported_project_id"],
            "alpha_analysis": alpha_an, "beta_analysis": beta_an}


def test_workspace_directories_and_onboarding(client, env, tmp_path):
    status = client.get("/api/workspace/status").json()
    assert status["directories"] >= 1 and status["discovered_projects"] >= 4
    assert "onboarding_done" in status and "needs_onboarding" in status
    dirs = client.get("/api/workspace/directories").json()
    d = next(x for x in dirs if x["id"] == env["directory"]["id"])
    assert d["project_count"] == 4 and d["exists"] is True and d["label"] == "Test Workspace"
    # repeat/relative/missing paths rejected
    assert client.post("/api/workspace/directories", json={"path": str(env["root"])}).status_code == 400
    assert client.post("/api/workspace/directories", json={"path": "relative/path"}).status_code == 400
    assert client.post("/api/workspace/directories", json={"path": str(tmp_path / "does-not-exist")}).status_code == 400
    # rename + disable/enable
    upd = client.patch(f"/api/workspace/directories/{d['id']}", json={"label": "Renamed", "enabled": False}).json()
    assert upd["label"] == "Renamed" and upd["enabled"] is False and upd["watching"] is False
    upd = client.patch(f"/api/workspace/directories/{d['id']}", json={"enabled": True, "label": "Test Workspace"}).json()
    assert upd["enabled"] is True and upd["watching"] is True
    # separate directory lifecycle: add + remove does not touch disk
    extra = tmp_path / "extra-dir"
    _write(extra / "keep.txt", "keep me\n")
    r = client.post("/api/workspace/directories", json={"path": str(extra)})
    assert r.status_code == 201
    eid = r.json()["id"]
    rm = client.delete(f"/api/workspace/directories/{eid}").json()
    assert rm["ok"] is True and (extra / "keep.txt").is_file()
    assert all(x["id"] != eid for x in client.get("/api/workspace/directories").json())
    # onboarding completion flag
    c = client.post("/api/workspace/onboarding/complete").json()
    assert c["onboarding_done"] is True and c["needs_onboarding"] is False
    # invalid directory patch/delete
    assert client.patch("/api/workspace/directories/999999", json={"enabled": False}).status_code == 404
    assert client.delete("/api/workspace/directories/999999").status_code == 404


def test_discovery_metadata_and_safety(client, env):
    data = env["scan"]
    paths = {p["path"] for p in data["projects"]}
    root = env["root"]
    assert paths == {str(root / "alpha"), str(root / "beta"), str(root / "mono"), str(root / "docs-group" / "tool")}
    assert str(root / "emptyfolder") not in paths
    assert str(root / "docs-group") not in paths  # README-only container skipped
    assert str(root / "mono" / "packages" / "web") not in paths  # monorepo modules are not separate projects

    alpha = env["alpha"]
    assert alpha["name"] == "alpha-web"
    assert alpha["app_type"] == "Web app"
    assert "package.json" in alpha["markers"] and "README.md" in alpha["markers"] and ".git" in alpha["markers"]
    assert "TypeScript" in alpha["languages"]
    assert {"Next.js", "React", "Jest"}.issubset(set(alpha["frameworks"]))
    assert alpha["git_present"] is True and alpha["git_branch"] == "main"
    assert "Alpha Project" in alpha["readme_excerpt"]
    assert "tsconfig.json" in alpha["configs"] and "package-lock.json" in alpha["configs"]
    assert "node_modules" not in " ".join(alpha["configs"])

    beta = env["beta"]
    assert beta["name"] == "beta-api" and beta["app_type"] == "API / backend"
    assert "Python" in beta["languages"] and {"FastAPI"}.issubset(set(beta["frameworks"]))
    assert beta["git_present"] is False
    assert beta["imported_project_id"]

    mono = env["mono"]
    assert mono["is_monorepo"] is True and mono["app_type"] == "Monorepo"
    assert {"web", "api"}.issubset({m["name"] for m in mono["modules"]})

    tool = env["tool"]
    assert tool["name"] == "tool-rust" and "Rust" in tool["languages"] and ".csproj" not in tool["markers"]
    assert tool["parent_project_id"] is None

    # safety: never index or expose sensitive content / excluded folders
    blob = json.dumps(data)
    assert SECRET not in blob
    assert not any(row["path"].endswith((".env", ".pem")) for row in db.query("SELECT path FROM project_files"))
    assert not any("node_modules" in row["path"] or row["path"].startswith("vendor/") for row in db.query("SELECT path FROM project_files"))


def test_import_analysis_and_project_detail(client, env):
    alpha, beta = env["alpha"], env["beta"]
    alpha_pid, beta_pid = env["alpha_pid"], env["beta_pid"]
    assert alpha["imported_project_id"] == alpha_pid and alpha_pid > 0
    # project management record + canvas + source reference
    p = client.get(f"/api/projects/{alpha_pid}").json()
    assert p["source_type"] == "local" and p["source_path"] == str(env["root"] / "alpha")
    assert p["discovered_id"] == alpha["id"] and p["status"] == "active"
    boards = client.get("/api/boards").json()
    assert any(b["project_id"] == alpha_pid for b in boards)
    # no duplicated files: the project refers to the original folder, nothing copied
    assert not any("alpha" in n and n.endswith(".tsx") and "src" not in n for n in [x["name"] for x in boards])

    # idempotent import
    again = client.post("/api/local/projects/import", json={"ids": [alpha["id"]]}).json()
    assert again["imported"] == 0 and again["results"][0]["already_imported"] is True
    assert len(client.get("/api/projects").json()) == len([x for x in client.get("/api/projects").json()])  # no crash

    an = env["alpha_analysis"]
    assert an["status"] == "done" and an["stage"] == "done" and an["progress"] == 100, an.get("error")
    rep = an["report"]
    assert rep["name"] == "alpha-web" and rep["app_type"] == "Web app"
    for key in ("architecture", "stack", "structure", "modules", "dependencies", "docs", "scripts", "tests", "build", "git", "issues", "suggestions", "limits"):
        assert key in rep, key
    assert rep["tests"]["has_tests"] is True and "Jest" in rep["tests"]["frameworks"] and rep["tests"]["test_files_count"] >= 1
    assert rep["docs"]["readme_present"] is True and "Alpha Project" in rep["docs"]["readme_excerpt"]
    script_names = {s["name"] for s in rep["scripts"]["items"]}
    assert {"build", "test", "dev"}.issubset(script_names)
    assert "nunca são executados" in rep["scripts"]["note"].lower()
    assert rep["dependencies"]["total"] >= 5 and any(g["ecosystem"] == "Node.js" for g in rep["dependencies"]["by_ecosystem"])
    assert rep["git"]["present"] is True and rep["git"]["branch"] == "main" and rep["git"]["read_only"] is True
    assert rep["limits"]["executed_commands"] is False
    assert any(m["name"] == "src" for m in rep["modules"])
    assert rep["architecture"]["pattern"] and rep["architecture"]["kind"] == "inferencia"
    assert rep["structure"]["file_count"] >= 6 and rep["structure"]["tree_lines"]
    assert not any("node_modules" in line for line in rep["structure"]["tree_lines"])
    assert SECRET not in json.dumps(rep)
    assert "Sem testes automatizados" not in [i["title"] for i in rep["issues"]]
    assert "Sem documentação principal" not in [i["title"] for i in rep["issues"]]
    assert rep["suggestions"]  # CI, .gitignore? has gitignore; CI, license, etc.

    # beta: no tests, no README, no git
    ban = env["beta_analysis"]
    assert ban["status"] == "done", ban.get("error")
    brep = ban["report"]
    assert brep["tests"]["has_tests"] is False and brep["tests"]["test_files_count"] == 0
    assert brep["docs"]["readme_present"] is False
    assert brep["git"]["present"] is False
    titles = [i["title"] for i in brep["issues"]]
    assert "Sem testes automatizados" in titles and "Sem documentação principal" in titles and "Sem repositório Git" in titles
    assert brep["architecture"]["confidence"] in ("alta", "média", "baixa")
    assert any(s["title"].startswith(("Adicionar", "Criar", "Configurar", "Resolver")) for s in brep["suggestions"])
    assert not any("node_modules" in row["path"] for row in db.query("SELECT path FROM project_files WHERE local_project_id=?", (env["beta"]["id"],)))

    # project detail exposes the code dimension
    pd = client.get(f"/api/projects/{alpha_pid}").json()
    assert pd["local"]["discovered"]["id"] == alpha["id"]
    assert pd["local"]["analysis"]["status"] == "done" and pd["local"]["analysis"]["report"]["name"] == "alpha-web"
    # local detail
    ld = client.get(f"/api/local/projects/{alpha['id']}").json()
    assert ld["project"]["id"] == alpha_pid and ld["analysis"]["status"] == "done" and ld["exists"] is True
    # refresh re-runs discovery metadata + analysis
    rf = client.post(f"/api/local/projects/{alpha['id']}/refresh")
    assert rf.status_code == 200, rf.text
    done = _wait_analysis(client, alpha["id"])
    assert done["status"] == "done", done.get("error")
    # missing project 404
    assert client.get("/api/local/projects/999999").status_code == 404
    assert client.post("/api/local/projects/999999/analyze").status_code == 404


def test_monitoring_sync_and_watch(client, env):
    root: Path = env["root"]
    alpha_dir_id = env["alpha"]["directory_id"]
    lid = env["alpha"]["id"]
    # disable watcher for deterministic manual sync
    client.patch(f"/api/workspace/directories/{alpha_dir_id}", json={"enabled": False})
    (root / "alpha" / "src" / "app.tsx").write_text("export default function App() { return <div>Alpha v2</div> }\n", encoding="utf-8")
    (root / "alpha" / "src" / "new.ts").write_text("export const added = true\n", encoding="utf-8")
    (root / "alpha" / "tsconfig.extra.json").write_text('{"compilerOptions":{}}', encoding="utf-8")
    (root / "alpha" / "src" / "old.ts").unlink()
    res = client.post(f"/api/local/projects/{lid}/sync")
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["initialized"] is False
    assert data["added"] == 2 and data["modified"] == 1 and data["removed"] == 1, data
    changes = client.get(f"/api/local/projects/{lid}/changes").json()
    manual = {(c["change_type"], c["path"]): c for c in changes if c["source"] == "manual"}
    assert ("modified", "src/app.tsx") in manual and ("removed", "src/old.ts") in manual
    assert ("added", "src/new.ts") in manual and ("added", "tsconfig.extra.json") in manual
    assert manual[("added", "tsconfig.extra.json")]["is_config"] is True
    assert manual[("modified", "src/app.tsx")]["hash_before"] != manual[("modified", "src/app.tsx")]["hash_after"]
    # second sync without changes is a no-op
    noop = client.post(f"/api/local/projects/{lid}/sync").json()
    assert noop["added"] == 0 and noop["modified"] == 0 and noop["removed"] == 0
    # sensitive files are never tracked even if created
    (root / "alpha" / ".env.local").write_text("SECRET=1\n", encoding="utf-8")
    (root / "alpha" / "private.key").write_text("KEY\n", encoding="utf-8")
    noop2 = client.post(f"/api/local/projects/{lid}/sync").json()
    assert noop2["added"] == 0 and noop2["modified"] == 0 and noop2["removed"] == 0
    assert not any(".env" in c["path"] or c["path"].endswith(".key") for c in client.get(f"/api/local/projects/{lid}/changes").json())

    # real OS file events (watchdog)
    upd = client.patch(f"/api/workspace/directories/{alpha_dir_id}", json={"enabled": True})
    assert upd.json()["watching"] is True
    time.sleep(0.6)  # observer startup
    (root / "alpha" / "docs").mkdir(exist_ok=True)
    note = root / "alpha" / "docs" / "watch-note.md"
    note.write_text("# Watch note\n\nCreated by the monitoring test.\n", encoding="utf-8")
    # ignored paths must not appear even if events fire
    (root / "alpha" / "node_modules" / "evil" / "changed.js").write_text("ignored\n", encoding="utf-8")
    deadline = time.time() + 8
    found = None
    while time.time() < deadline:
        for c in client.get(f"/api/local/projects/{lid}/changes?limit=40").json():
            if c["path"] == "docs/watch-note.md" and c["source"] == "watch" and c["change_type"] == "added":
                found = c
        if found:
            break
        time.sleep(0.15)
    assert found is not None, "watchdog did not record the added file"
    time.sleep(0.4)
    all_changes = client.get(f"/api/local/projects/{lid}/changes?limit=100").json()
    assert not any("node_modules" in c["path"] for c in all_changes)
    assert any(c["path"] == "docs/watch-note.md" for c in all_changes)
    assert "Watch note" not in json.dumps(all_changes)  # metadata only, no file content
    # clear history
    cleared = client.delete(f"/api/local/projects/{lid}/changes").json()
    assert cleared["ok"] is True and cleared["removed"] >= 1
    assert client.get(f"/api/local/projects/{lid}/changes").json() == []


def test_dashboard_and_brain_tools(client, env):
    alpha_pid, beta_pid = env["alpha_pid"], env["beta_pid"]
    # management dimension: overdue task
    t = client.post("/api/tasks", json={"project_id": alpha_pid, "title": "Tarefa atrasada", "due_date": "2020-01-01"}).json()
    assert t["id"] > 0
    d = client.get("/api/local/dashboard").json()
    k = d["kpi"]
    assert k["discovered_projects"] >= 4 and k["imported_projects"] >= 2 and k["management_projects"] >= 2
    assert k["projects_with_problems"] >= 1
    assert any(x["name"] == "Next.js" and x["count"] >= 1 for x in d["tech_counts"])
    assert any(x["name"] == "Python" and x["count"] >= 1 for x in d["language_counts"])
    assert len(d["directory_distribution"]) >= 1 and any(x["id"] == env["directory"]["id"] for x in d["directory_distribution"])
    assert d["analysis_status"]["done"] >= 2
    proj = next(p for p in d["projects"] if p["id"] == alpha_pid)
    assert proj["management"]["task_total"] >= 1 and proj["management"]["task_overdue"] >= 1
    assert proj["code"] and proj["code"]["id"] == env["alpha"]["id"] and proj["has_problems"] is True
    loc = next(x for x in d["local_projects"] if x["id"] == env["alpha"]["id"])
    assert loc["app_type"] == "Web app" and loc["has_tests"] is True and loc["imported_project_id"] == alpha_pid
    assert isinstance(d["recent_changes"], list) and len(d["directory_distribution"]) > 0

    # tools exposed to the LLM
    tl = {x["name"]: x["kind"] for x in client.get("/api/ai/tools").json()["tools"]}
    for name in ("list_local_projects", "get_local_project", "compare_local_projects", "find_duplicate_files"):
        assert tl.get(name) == "read", name

    res = asyncio.run(tools_svc.dispatch("list_local_projects", {"technology": "Next.js"}))
    assert res["status"] == "executed"
    names = [p["name"] for p in res["result"]["projects"]]
    assert "alpha-web" in names and "beta-api" not in names
    res = asyncio.run(tools_svc.dispatch("list_local_projects", {"technology": "Django"}))
    assert res["result"]["count"] == 0
    res = asyncio.run(tools_svc.dispatch("list_local_projects", {"has_tests": False}))
    assert "beta-api" in [p["name"] for p in res["result"]["projects"]] and "alpha-web" not in [p["name"] for p in res["result"]["projects"]]
    res = asyncio.run(tools_svc.dispatch("list_local_projects", {"has_tests": True}))
    assert "alpha-web" in [p["name"] for p in res["result"]["projects"]]

    one = asyncio.run(tools_svc.dispatch("get_local_project", {"project": "ALPHA-WEB"}))["result"]
    assert one["project"]["local_id"] == env["alpha"]["id"]
    assert one["project"]["technical_report"]["tests"]["has_tests"] is True
    assert one["project"]["imported_project_id"] == alpha_pid
    assert one["project"]["management"]["tasks"] >= 1
    missing = asyncio.run(tools_svc.dispatch("get_local_project", {"project": "does-not-exist"}))["result"]
    assert "não encontrado" in missing["error"] and "alpha-web" in missing["error"]

    comp = asyncio.run(tools_svc.dispatch("compare_local_projects", {"project_a": "alpha-web", "project_b": "beta-api"}))["result"]["comparison"]
    facts = comp["facts"]
    assert facts["tests_a"] is True and facts["tests_b"] is False
    assert "Next.js" in facts["only_a_frameworks"] and "FastAPI" in facts["only_b_frameworks"]
    assert "TypeScript" in facts["only_a_languages"] and "Python" in facts["only_b_languages"]
    assert comp["inferences"] and any("testes" in x for x in comp["inferences"])
    err = asyncio.run(tools_svc.dispatch("compare_local_projects", {"project_a": "alpha-web", "project_b": "alpha-web"}))["result"]
    assert "dois projetos diferentes" in err["error"]

    dups = asyncio.run(tools_svc.dispatch("find_duplicate_files", {}))["result"]
    dup_paths = [(g["files"]) for g in dups["groups"]]
    assert any(any(f["path"] == "duplicate.txt" for f in files) and {f["project_name"] for f in files} >= {"alpha-web", "beta-api"} for files in dup_paths), dups

    # local context is injected into the LLM prompt and distinguishes fact/inference/suggestion
    ctx = ollama.build_context(None)
    assert "PROJETOS LOCAIS DESCOBERTOS" in ctx and "alpha-web" in ctx and "beta-api" in ctx
    pctx = ollama.build_context(alpha_pid)
    assert "PROJETO LOCAL ASSOCIADO" in pctx and "alpha-web" in pctx
    prompt = ollama.system_prompt(ctx)
    assert "Facto" in prompt and "Inferência" in prompt and "Sugestão" in prompt
    assert "get_local_project" in prompt and "nunca executes comandos" in prompt


def test_local_canvas_and_logs(client, env):
    root: Path = env["root"]
    alpha = env["alpha"]
    lid = alpha["id"]
    alpha_pid = env["alpha_pid"]
    kinds = ["architecture", "modules", "dependencies", "roadmap", "implementation", "features", "flowchart"]
    first_board = None
    for kind in kinds:
        r = client.post(f"/api/local/projects/{lid}/canvas/plan", json={"kind": kind})
        assert r.status_code == 200, f"{kind}: {r.text}"
        data = r.json()
        board, plan = data["board"], data["plan"]
        assert board["project_id"] == alpha_pid
        assert plan["kind"] == f"local_{kind}" and plan["creates"], kind
        assert plan["summary"] and plan["notes"], kind
        json.dumps(plan)
        if kind == "architecture":
            first_board = board
            assert any(e["source"] and e["target"] for e in plan["edges"])
            assert plan["creates"][0]["data"]["localProjectId"] == lid
            applied = client.post(f"/api/boards/{board['id']}/ai/apply", json=plan)
            assert applied.status_code == 200, applied.text
            bd = client.get(f"/api/boards/{board['id']}").json()
            assert len(bd["nodes"]) >= len(plan["creates"])
            assert len(bd["edges"]) == len(plan["edges"])
            assert any(n["data"].get("localProjectId") == lid for n in bd["nodes"])
        else:
            assert board["id"] == first_board["id"]
    # invalid kind
    assert client.post(f"/api/local/projects/{lid}/canvas/plan", json={"kind": "nope"}).status_code == 422
    # natural-language canvas command resolves the linked local project
    board_id = first_board["id"]
    plan = client.post(f"/api/boards/{board_id}/ai/plan", json={"command": "cria um diagrama de arquitetura", "project_id": alpha_pid}).json()
    assert plan["kind"] == "local_architecture" and plan["creates"]
    plan = client.post(f"/api/boards/{board_id}/ai/plan", json={"command": "fluxograma do projeto", "project_id": alpha_pid}).json()
    assert plan["kind"] == "local_flowchart" and plan["creates"]
    plan = client.post(f"/api/boards/{board_id}/ai/plan", json={"command": "mapa de dependências", "project_id": alpha_pid}).json()
    assert plan["kind"] == "local_dependencies" and plan["creates"]
    # a project without a local link still gets the regular canvas command behavior
    manual = client.post("/api/projects", json={"name": "Manual Only"}).json()
    mboard = next(b for b in client.get("/api/boards").json() if b["project_id"] == manual["id"])
    plan = client.post(f"/api/boards/{mboard['id']}/ai/plan", json={"command": "cria uma matriz SWOT", "project_id": manual["id"]}).json()
    assert plan["kind"] == "swot"
    # planned local analysis errors cleanly
    r = client.post(f"/api/local/projects/{env['mono']['id']}/canvas/plan", json={"kind": "architecture"})
    assert r.status_code == 400 and "análise" in r.json()["detail"].lower()
    # preferences are never written to original folders by canvas generation
    before = sorted(p.relative_to(root / "alpha").as_posix() for p in (root / "alpha").rglob("*") if ".git" not in p.parts)
    client.post(f"/api/local/projects/{lid}/canvas/plan", json={"kind": "modules"})
    after = sorted(p.relative_to(root / "alpha").as_posix() for p in (root / "alpha").rglob("*") if ".git" not in p.parts)
    assert before == after

    logs = client.get("/api/workspace/logs?limit=200").json()
    actions = {x["action"] for x in logs}
    assert {"discovery.scan", "project.import", "analysis.done", "monitor.sync"} <= actions or {"discovery.scan", "project.import", "analysis.done"} <= actions


def test_ignore_and_unlink_do_not_touch_files(client, env):
    root: Path = env["root"]
    tool = env["tool"]
    imp = client.post("/api/local/projects/import", json={"ids": [tool["id"]]}).json()
    assert imp["imported"] == 1
    pid = imp["results"][0]["project_id"]
    an = _wait_analysis(client, tool["id"])
    assert an["status"] == "done", an.get("error")
    tool_file = root / "docs-group" / "tool" / "src" / "main.rs"
    assert tool_file.is_file()
    # unlink removes OMNIVIEW records only
    r = client.post(f"/api/local/projects/{tool['id']}/unlink")
    assert r.status_code == 200, r.text
    assert r.json()["removed_project_id"] == pid and r.json()["ok"] is True
    assert client.get(f"/api/projects/{pid}").status_code == 404
    assert tool_file.is_file() and (root / "docs-group" / "tool" / "Cargo.toml").is_file()
    detail = client.get(f"/api/local/projects/{tool['id']}").json()
    assert detail["imported_project_id"] is None and detail["exists"] is True
    # ignore / unignore
    ig = client.post(f"/api/local/projects/{tool['id']}/ignore", json={"ignored": True}).json()
    assert ig["ignored"] is True
    listed = client.get("/api/local/projects").json()
    assert all(x["id"] != tool["id"] for x in listed)
    with_ignored = client.get("/api/local/projects?include_ignored=true").json()
    assert any(x["id"] == tool["id"] for x in with_ignored)
    ug = client.post(f"/api/local/projects/{tool['id']}/ignore", json={"ignored": False}).json()
    assert ug["ignored"] is False
    assert any(x["id"] == tool["id"] for x in client.get("/api/local/projects").json())
    # dashboard still works and does not contain untracked sensitive data
    d = client.get("/api/local/dashboard").json()
    assert d["kpi"]["directories"] >= 1
    assert SECRET not in json.dumps(d)
