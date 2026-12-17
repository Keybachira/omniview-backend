"""Project Intelligence Scanner, file snapshots and change tracking for local projects.

All operations are read-only for the project folders. Nothing is executed, installed or modified.
"""
from __future__ import annotations

import fnmatch
import json
import os
import stat
import threading
import time
from datetime import datetime
from pathlib import Path

from .. import db
from . import events
from .discovery import parse_project_metadata
from .local_common import (
    LANGUAGE_BY_EXT, MAX_HASH_BYTES, MAX_HASH_FILES, MAX_WALK_DIRS, MAX_WALK_FILES, authorized_directories,
    ensure_authorized, git_info, is_config_path, is_excluded_dir, is_sensitive_path, is_within, log_op,
    safe_read_text, sha256_file, walk_tree,
)

_running: set[int] = set()
_run_lock = threading.Lock()

TEST_FILE_PATTERNS = (
    "test_*.py", "*_test.py", "*_test.go", "*_test.rs", "*.test.ts", "*.test.tsx", "*.test.js", "*.test.jsx",
    "*.spec.ts", "*.spec.tsx", "*.spec.js", "*.spec.jsx", "*.Tests.csproj", "*Test.java", "*Tests.java",
    "*_spec.rb", "*.feature",
)
TEST_DIR_NAMES = {"tests", "test", "__tests__", "spec", "specs", "e2e", "integration", "unit"}
TEST_FRAMEWORK_DEPS = {
    "pytest": "pytest", "jest": "Jest", "vitest": "Vitest", "mocha": "Mocha", "cypress": "Cypress",
    "playwright": "Playwright", "@playwright/test": "Playwright", "junit": "JUnit", "xunit": "xUnit",
    "nunit": "NUnit", "tox": "tox", "nose": "nose", "ava": "AVA", "karma": "Karma",
}
IGNORE_LOCK = {"package-lock.json", "yarn.lock", "pnpm-lock.yaml", "bun.lockb", "poetry.lock", "pipfile.lock",
               "cargo.lock", "go.sum", "composer.lock", "packages.lock.json"}
CI_FILES = {".github/workflows", ".gitlab-ci.yml", "azure-pipelines.yml", "bitbucket-pipelines.yml", "jenkinsfile", ".circleci", ".travis.yml"}


def _analysis_row(row: dict, parse_report: bool = True) -> dict:
    out = dict(row)
    if parse_report:
        out["report"] = db.loads(out.get("report"), {}) or {}
    return out


def get_analysis(local_id: int) -> dict | None:
    row = db.query_one("SELECT * FROM project_analyses WHERE local_project_id=? ORDER BY id DESC LIMIT 1", (local_id,))
    return _analysis_row(row) if row else None


def current_analysis_for_project(project_id: int) -> dict | None:
    lp = db.query_one("SELECT id FROM local_projects WHERE imported_project_id=?", (project_id,))
    if not lp:
        return None
    return get_analysis(lp["id"])


def _update(aid: int, stage: str, progress: int, **extra) -> None:
    sets = ["stage=?", "progress=?", "updated_at=?"]
    vals: list = [stage, int(progress), db.now()]
    for k, v in extra.items():
        sets.append(f"{k}=?")
        vals.append(v)
    vals.append(aid)
    db.execute(f"UPDATE project_analyses SET {', '.join(sets)} WHERE id=?", vals)


def _tree_lines(files: list[dict], dirs: list[str], max_depth: int = 2, max_lines: int = 120) -> list[str]:
    tree: dict = {}
    for d in dirs:
        parts = d.split("/")
        if len(parts) > max_depth + 1:
            continue
        node = tree
        for p in parts:
            node = node.setdefault(p, {})
    for f in files:
        parts = f["path"].split("/")
        if len(parts) - 1 > max_depth:
            parts = parts[: max_depth + 1]
            parts[-1] = "…"
        node = tree
        for p in parts[:-1]:
            node = node.setdefault(p, {})
        node.setdefault(parts[-1], None)
    lines: list[str] = []

    def render(node: dict, prefix: str = "") -> None:
        if len(lines) >= max_lines:
            return
        items = sorted(node.items(), key=lambda kv: (kv[1] is None, kv[0].lower()))
        for i, (name, child) in enumerate(items):
            if len(lines) >= max_lines:
                lines.append(prefix + "…")
                return
            last = i == len(items) - 1
            connector = "└─ " if last else "├─ "
            lines.append(prefix + connector + name + ("/" if isinstance(child, dict) else ""))
            if isinstance(child, dict) and child:
                render(child, prefix + ("   " if last else "│  "))

    render(tree)
    return lines[:max_lines]


def _test_files(files: list[dict]) -> list[str]:
    out = []
    for f in files:
        path = f["path"].replace("\\", "/")
        parts = path.split("/")
        base = parts[-1]
        in_test_dir = any(p.lower() in TEST_DIR_NAMES for p in parts[:-1])
        if in_test_dir or any(fnmatch.fnmatch(base, pat) for pat in TEST_FILE_PATTERNS):
            if Path(base).suffix.lower() in {".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".go", ".rs", ".java", ".kt", ".cs", ".rb", ".feature"}:
                out.append(path)
    return sorted(out)


def _modules(parsed: dict, local_row: dict, files: list[dict]) -> list[dict]:
    mods: list[dict] = []
    seen: set[str] = set()
    for m in db.loads(local_row.get("modules"), []) or []:
        if isinstance(m, dict) and m.get("path"):
            mods.append({
                "name": str(m.get("name") or m["path"]), "path": str(m["path"]), "kind": "workspace",
                "markers": m.get("markers") or [], "frameworks": m.get("frameworks") or [],
                "app_type": m.get("app_type") or "",
            })
            seen.add(str(m["path"]))
    for p in parsed.get("manifests", []):
        for mname in p.get("modules") or []:
            key = f"manifest:{mname}"
            if key not in seen:
                seen.add(key)
                mods.append({"name": str(mname), "path": str(mname), "kind": "manifest", "markers": [], "frameworks": [], "app_type": ""})
    counts: dict[str, int] = {}
    for f in files:
        if "/" in f["path"]:
            top = f["path"].split("/", 1)[0]
            counts[top] = counts.get(top, 0) + 1
    for name, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:15]:
        if name in seen or name.lower() in TEST_DIR_NAMES or name.lower() in {"docs", "doc", "public", "static", "assets", "scripts"}:
            continue
        mods.append({"name": name, "path": name, "kind": "folder", "files": n, "markers": [], "frameworks": [], "app_type": ""})
        seen.add(name)
    return mods[:40]


def _scripts(parsed: dict, files: list[dict]) -> dict:
    items: list[dict] = []
    for name, cmd in (parsed.get("scripts") or {}).items():
        items.append({"name": str(name), "command": str(cmd)[:300], "source": "manifest"})
        # Makefile targets (only detected, never executed)
    make_rel = next((f["path"] for f in files if f["path"].lower() in ("makefile", "makefile.mak")), None)
    if make_rel and parsed.get("_root"):
        text = safe_read_text(Path(parsed["_root"]) / make_rel, 64 * 1024)
        for line in text.splitlines():
            if line.startswith(("\t", "#", ".", " ")):
                continue
            if ":" in line:
                name = line.split(":", 1)[0].strip()
                if name and all(c.isalnum() or c in "_-. " for c in name) and name not in {i["name"] for i in items}:
                    items.append({"name": name, "command": f"make {name}", "source": "Makefile"})
            if len(items) >= 80:
                break
    return {"items": items[:80], "note": "Scripts apenas detetados a partir de manifestos/Makefile. Nunca são executados."}


def _build_info(parsed: dict, files: list[dict], scripts: dict) -> dict:
    names = {f["path"].rsplit("/", 1)[-1].lower() for f in files}
    tools: list[str] = []
    if any(n.startswith("vite.config") for n in names):
        tools.append("Vite")
    if any(n.startswith("webpack.config") for n in names):
        tools.append("Webpack")
    if any(n.startswith("next.config") for n in names):
        tools.append("Next.js")
    if "cargo.toml" in names:
        tools.append("Cargo")
    if "go.mod" in names:
        tools.append("Go toolchain")
    if "pom.xml" in names:
        tools.append("Maven")
    if any(n.endswith((".gradle", ".gradle.kts")) for n in names):
        tools.append("Gradle")
    if any(n.endswith((".sln", ".csproj")) for n in names):
        tools.append("dotnet / MSBuild")
    if any(n.endswith(".uproject") for n in names):
        tools.append("Unreal Build Tool")
    if "cmakelists.txt" in names:
        tools.append("CMake")
    if any(n == "makefile" for n in names):
        tools.append("Make")
    build_scripts = [{"name": i["name"], "command": i["command"], "source": i["source"]}
                     for i in scripts["items"] if any(k in i["name"].lower() for k in ("build", "compile", "bundle", "dist", "package", "start", "dev", "test"))][:20]
    configs = [f["path"] for f in files if f["is_config"]][:40]
    return {"tools": tools, "config_files": configs, "scripts": build_scripts,
            "note": "Ferramentas inferidas pela presença de ficheiros de configuração. Nenhum build foi executado."}


def _issues(parsed: dict, files: list[dict], tests: dict, git: dict, configs: set[str]) -> tuple[list[dict], list[dict]]:
    issues: list[dict] = []
    suggestions: list[dict] = []
    names = {f["path"].rsplit("/", 1)[-1].lower() for f in files}
    paths_lower = {f["path"].lower() for f in files}

    def issue(severity: str, title: str, detail: str, evidence: str, suggestion: str) -> None:
        issues.append({"severity": severity, "title": title, "detail": detail, "evidence": evidence})
        suggestions.append({"title": title if title.startswith(("Adicionar", "Criar", "Documentar", "Configurar", "Rever")) else f"Resolver: {title}",
                            "detail": suggestion, "basis": evidence})

    if not (parsed.get("readme") or {}).get("excerpt"):
        issue("warning", "Sem documentação principal", "Não foi encontrado README.md na raiz do projeto.",
              "README.md ausente", "Criar um README.md com objetivo, instalação, configuração e comandos principais.")
    if not tests["has_tests"]:
        issue("warning", "Sem testes automatizados", "Não foram encontrados ficheiros de teste no projeto.",
              "0 ficheiros de teste detetados", "Adicionar testes automatizados para as funções e fluxos principais.")
    if parsed.get("errors"):
        issue("warning", "Manifesto inválido", "Um ou mais manifestos não puderam ser lidos.",
              "; ".join(parsed["errors"])[:300], "Corrigir os manifestos indicados para permitir análise completa.")
    if not git.get("present"):
        issue("info", "Sem repositório Git", "A pasta não contém um repositório Git.",
              ".git ausente", "Inicializar um repositório Git para acompanhar alterações e histórico.")
    if not any(n == ".gitignore" for n in names):
        issue("info", "Sem .gitignore", "Não existe .gitignore na raiz.",
              ".gitignore ausente", "Criar um .gitignore para excluir dependências, builds e ficheiros sensíveis.")
    has_ci = any(p.startswith(".github/workflows/") or p.rsplit("/", 1)[-1] in CI_FILES for p in paths_lower)
    if not has_ci:
        issue("info", "Sem configuração de CI", "Não foi encontrada configuração de integração contínua.",
              "CI ausente", "Configurar um pipeline simples de testes e build.")
    deps = parsed.get("dependencies") or []
    if deps and not any(n in IGNORE_LOCK for n in names):
        issue("info", "Dependências sem lockfile", "Existem dependências declaradas mas nenhum lockfile foi encontrado.",
              "lockfile ausente", "Gerar e guardar o lockfile do gestor de pacotes usado.")
    if not any(n.startswith("license") for n in names):
        issue("info", "Sem licença", "Não foi encontrado ficheiro de licença.",
              "LICENSE ausente", "Definir uma licença para o projeto, se aplicável.")
    big = [f for f in files if f["size"] > 5 * 1024 * 1024]
    if big:
        issues.append({"severity": "info", "title": "Ficheiros grandes detetados",
                       "detail": f"{len(big)} ficheiro(s) com mais de 5 MB dentro das pastas analisadas.",
                       "evidence": ", ".join(f["path"] for f in big[:5])})
    return issues, suggestions


def _architecture(parsed: dict, app_type: str, modules: list[dict], is_monorepo: bool) -> dict:
    fw = set(parsed.get("frameworks") or [])
    ev: list[str] = []
    if is_monorepo:
        pattern = "Monorepo com múltiplos módulos"
        conf = "alta"
        ev = [f"{len(modules)} módulo(s) detetados", "configuração de workspaces"] if modules else ["configuração de workspaces"]
    elif "Next.js" in fw:
        pattern = "Aplicação web Next.js (frontend e rotas de servidor no mesmo projeto)"
        conf = "alta"
        ev = ["dependência next", f"tipo de aplicação: {app_type}"]
    elif "Django" in fw:
        pattern = "Aplicação Django (padrão MTV: modelos, templates e views)"
        conf = "alta"
        ev = ["dependência django", f"tipo de aplicação: {app_type}"]
    elif fw & {"FastAPI", "Flask", "Express", "Fastify", "NestJS", "Koa", "Spring Boot", "Laravel", "Symfony", "Gin", "Fiber", "Axum", "Actix Web"}:
        be = sorted(fw & {"FastAPI", "Flask", "Express", "Fastify", "NestJS", "Koa", "Spring Boot", "Laravel", "Symfony", "Gin", "Fiber", "Axum", "Actix Web"})
        fe = sorted(fw & {"React", "Vue", "Angular", "Svelte", "SvelteKit", "Next.js", "Nuxt", "Astro"})
        if fe:
            pattern = "Aplicação full-stack: frontend SPA + API backend"
            ev = [f"backend: {', '.join(be)}", f"frontend: {', '.join(fe)}"]
        else:
            pattern = "Serviço backend / API"
            ev = [f"frameworks: {', '.join(be)}"]
        conf = "média"
    elif fw & {"React", "Vue", "Angular", "Svelte", "SvelteKit", "Nuxt", "Astro", "Vite"}:
        pattern = "Aplicação frontend (SPA / web)"
        conf = "média"
        ev = [f"frameworks: {', '.join(sorted(fw & {'React', 'Vue', 'Angular', 'Svelte', 'SvelteKit', 'Nuxt', 'Astro', 'Vite'}))}"]
    elif ".uproject" in (parsed.get("markers") or []):
        pattern = "Projeto Unreal Engine (módulos C++ e/ou Blueprints)"
        conf = "alta"
        ev = [".uproject presente"]
    elif fw & {"Electron", "Tauri"}:
        pattern = "Aplicação desktop empacotada (Electron/Tauri)"
        conf = "média"
        ev = [f"frameworks: {', '.join(sorted(fw & {'Electron', 'Tauri'}))}"]
    elif fw & {"React Native", "Expo"}:
        pattern = "Aplicação móvel (React Native/Expo)"
        conf = "média"
        ev = [f"frameworks: {', '.join(sorted(fw & {'React Native', 'Expo'}))}"]
    elif modules:
        pattern = "Estrutura modular por pastas"
        conf = "baixa"
        ev = [f"{len(modules)} pasta(s)/módulo(s) principais"]
    else:
        pattern = "Estrutura simples (poucos módulos detetados)"
        conf = "baixa"
        ev = [f"{len(modules)} módulo(s) detetado(s)"]
    return {"pattern": pattern, "confidence": conf, "kind": "inferencia", "evidence": ev,
            "note": "Inferência baseada em manifestos, ficheiros de configuração e estrutura de pastas."}


def _run_analysis(aid: int, local_id: int) -> None:
    try:
        row = db.query_one("SELECT * FROM local_projects WHERE id=?", (local_id,))
        if not row:
            raise RuntimeError("Projeto local removido durante a análise.")
        root = row["path"]
        ensure_authorized(root)
        if not os.path.isdir(root):
            raise FileNotFoundError("A pasta do projeto já não existe.")

        # 1) Structure + snapshot
        _update(aid, "structure", 8)
        walk = walk_tree(root, max_depth=6, max_files=MAX_WALK_FILES, max_dirs=MAX_WALK_DIRS)
        files = walk["files"]
        dirs = walk["dirs"]
        lang_counts: dict[str, int] = {}
        total_size = 0
        for f in files:
            total_size += f["size"]
            lang = LANGUAGE_BY_EXT.get(f["ext"])
            if lang:
                lang_counts[lang] = lang_counts.get(lang, 0) + 1
        file_count, dir_count = len(files), len(dirs)
        snapshot_files = sorted(files, key=lambda f: f["path"])[:MAX_HASH_FILES]
        snapshot_truncated = len(files) > len(snapshot_files)
        snap_rows = []
        for f in snapshot_files:
            h, sz = sha256_file(os.path.join(root, f["path"].replace("/", os.sep)))
            snap_rows.append((local_id, f["path"], h, sz, f["mtime"], 1 if f["is_config"] else 0, db.now()))
        with db.tx() as conn:
            conn.execute("DELETE FROM project_files WHERE local_project_id=?", (local_id,))
            conn.executemany(
                "INSERT INTO project_files(local_project_id, path, hash, size, mtime, is_config, updated_at) VALUES (?,?,?,?,?,?,?)",
                snap_rows,
            )
        top_groups: dict[str, dict] = {}
        for f in files:
            top = f["path"].split("/", 1)[0] if "/" in f["path"] else "(raiz)"
            g = top_groups.setdefault(top, {"name": top, "files": 0, "size": 0})
            g["files"] += 1
            g["size"] += f["size"]
        structure = {
            "file_count": file_count, "dir_count": dir_count, "total_size": total_size,
            "truncated": walk["truncated"], "snapshot_files": len(snap_rows), "snapshot_truncated": snapshot_truncated,
            "language_counts": dict(sorted(lang_counts.items(), key=lambda kv: (-kv[1], kv[0]))),
            "top_level": sorted(top_groups.values(), key=lambda g: (-g["files"], g["name"]))[:20],
            "tree_lines": _tree_lines(files, dirs, max_depth=2, max_lines=120),
        }
        _update(aid, "stack", 28)

        # 2) Stack, dependencies, modules
        parsed = parse_project_metadata(root)
        parsed["_root"] = root
        app_type = row["app_type"] or "Desconhecido"
        is_monorepo = bool(row["is_monorepo"])
        modules = _modules(parsed, row, files)
        deps_by_eco: dict[str, list[dict]] = {}
        for manifest in parsed.get("manifests", []):
            eco = manifest.get("ecosystem") or "Outro"
            for d in manifest.get("dependencies") or []:
                deps_by_eco.setdefault(eco, []).append({"name": d["name"], "version": d.get("version") or "", "dev": bool(d.get("dev"))})
        deps_out = []
        total_deps = 0
        prod_deps = 0
        for eco, items in deps_by_eco.items():
            total_deps += len(items)
            prod_deps += sum(1 for x in items if not x["dev"])
            deps_out.append({"ecosystem": eco, "total": len(items),
                             "prod": sum(1 for x in items if not x["dev"]),
                             "dev": sum(1 for x in items if x["dev"]), "items": items[:80]})
        languages = [{"name": k, "files": v} for k, v in sorted(lang_counts.items(), key=lambda kv: (-kv[1], kv[0]))]
        if not languages:
            languages = [{"name": n, "files": 0} for n in parsed.get("languages_hint", [])]
        stack = {
            "languages": languages[:20], "frameworks": parsed.get("frameworks") or [],
            "technologies": parsed.get("technologies") or [], "ecosystems": parsed.get("ecosystems") or [],
        }
        dependencies = {
            "total": total_deps, "prod": prod_deps, "dev": total_deps - prod_deps,
            "by_ecosystem": deps_out, "items_by_ecosystem": {x["ecosystem"]: x["items"] for x in deps_out},
            "truncated": total_deps > len(deps_out) * 80,
        }
        _update(aid, "docs_scripts", 45)

        # 3) Docs and scripts
        docs = []
        for f in files:
            p = f["path"]
            low = p.lower()
            base = low.rsplit("/", 1)[-1]
            if base in ("readme.md", "readme", "contributing.md", "changelog.md", "license", "license.md", "architecture.md") or (low.startswith("docs/") and low.endswith((".md", ".txt", ".rst", ".adoc"))):
                docs.append({"path": p, "size": f["size"]})
        docs = docs[:50]
        scripts = _scripts(parsed, files)
        _update(aid, "tests_build", 62)

        # 4) Tests and build
        tf = _test_files(files)
        dep_names = {d["name"].lower() for d in parsed.get("dependencies") or []}
        test_fw = sorted({TEST_FRAMEWORK_DEPS[n] for n in dep_names if n in TEST_FRAMEWORK_DEPS})
        if "pyproject.toml" in (parsed.get("markers") or []) and any("pytest" in str(v).lower() for v in (parsed.get("scripts") or {}).values()):
            if "pytest" not in test_fw:
                test_fw.append("pytest")
        if "go.mod" in (parsed.get("markers") or []) and tf:
            test_fw.append("go test")
        if any(".test." in p or "Test" in p for p in tf) and any(c.lower().endswith(".csproj") for c in parsed.get("configs") or []):
            if not any(x in test_fw for x in ("xUnit", "NUnit", "MSTest")):
                test_fw.append("dotnet test")
        test_fw = sorted(set(test_fw))
        tests = {"has_tests": bool(tf), "frameworks": test_fw, "test_files_count": len(tf), "examples": tf[:25],
                 "note": "Deteção por nomes de ficheiros/pastas e dependências. Os testes não foram executados."}
        build = _build_info(parsed, files, scripts)
        _update(aid, "git", 75)

        # 5) Git
        git = git_info(root)
        git_out = {
            "present": bool(git["present"]), "branch": git.get("branch") or "", "last_commit_at": git.get("last_commit_at"),
            "last_commit_msg": git.get("last_commit_msg") or "", "dirty_count": git.get("dirty_count"),
            "commit_count": git.get("commit_count"), "read_only": True,
        }
        _update(aid, "risks", 86)

        # 6) Risks and suggestions
        configs_lower = {c.lower() for c in parsed.get("configs") or []}
        issues, suggestions = _issues(parsed, files, tests, git, configs_lower)
        architecture = _architecture(parsed, app_type, modules, is_monorepo)
        langs_txt = ", ".join(f"{x['name']} ({x['files']})" for x in languages[:4]) or "não identificadas"
        fw_txt = ", ".join((parsed.get("frameworks") or [])[:6]) or "nenhum framework identificado"
        summary = (
            f"{parsed['name']}: {app_type}. {file_count} ficheiro(s) em {dir_count} pasta(s). "
            f"Linguagens: {langs_txt}. Frameworks: {fw_txt}. "
            f"Testes: {'sim' if tests['has_tests'] else 'não'} ({len(tf)} ficheiro(s)). "
            f"Git: {'sim, branch ' + (git.get('branch') or '?') if git.get('present') else 'não'}. "
            f"{len(issues)} ponto(s) estrutural(is) identificado(s)."
        )
        report = {
            "generated_at": db.now(), "local_project_id": local_id, "project_id": row.get("imported_project_id"),
            "name": parsed["name"], "path": root, "app_type": app_type,
            "summary": summary, "facts": {"file_count": file_count, "dir_count": dir_count, "description": parsed.get("description", "")},
            "architecture": architecture, "stack": stack, "structure": structure, "modules": modules,
            "dependencies": dependencies,
            "docs": {"readme_present": bool((parsed.get("readme") or {}).get("excerpt")),
                     "readme_path": (parsed.get("readme") or {}).get("path", ""),
                     "readme_excerpt": (parsed.get("readme") or {}).get("excerpt", ""),
                     "documents": docs},
            "scripts": scripts, "tests": tests, "build": build, "git": git_out,
            "issues": issues, "suggestions": suggestions,
            "limits": {"max_depth": 6, "max_files": MAX_WALK_FILES, "max_hash_files": MAX_HASH_FILES,
                       "max_hash_bytes": MAX_HASH_BYTES, "excluded": "node_modules, vendor, dist, build, caches",
                       "sensitive": "ficheiros .env, chaves, tokens e credenciais ignorados", "executed_commands": False},
        }
        _update(aid, "report", 97)
        t = db.now()
        db.execute("UPDATE project_analyses SET status='done', stage='done', progress=100, report=?, updated_at=? WHERE id=?",
                   (db.dumps(report), t, aid))
        db.execute("UPDATE local_projects SET analysis_status='done', updated_at=? WHERE id=?", (t, local_id))
        events.log("local.analysis_done", "local_project", local_id, f"Análise concluída: {parsed['name']} ({file_count} ficheiros, {len(issues)} pontos)")
        log_op("analysis.done", root, f"{parsed['name']}: {file_count} ficheiros, {len(issues)} pontos identificados, {len(tf)} testes")
    except Exception as exc:  # noqa: BLE001 - analysis errors must be reported to the UI
        msg = f"{type(exc).__name__}: {exc}"
        db.execute("UPDATE project_analyses SET status='error', stage='error', error=?, updated_at=? WHERE id=?", (msg[:500], db.now(), aid))
        db.execute("UPDATE local_projects SET analysis_status='error', updated_at=? WHERE id=?", (db.now(), local_id))
        log_op("analysis.error", str(local_id), msg[:500])
    finally:
        with _run_lock:
            _running.discard(local_id)


def start_analysis(local_id: int) -> dict:
    row = db.query_one("SELECT * FROM local_projects WHERE id=?", (local_id,))
    if not row:
        raise KeyError("Projeto local não encontrado.")
    ensure_authorized(row["path"])
    if not os.path.isdir(row["path"]):
        raise FileNotFoundError(f"A pasta do projeto não existe: {row['path']}")
    with _run_lock:
        if local_id in _running:
            cur = get_analysis(local_id)
            if cur:
                return cur
            raise RuntimeError("Já existe uma análise em curso para este projeto.")
        _running.add(local_id)
    t = db.now()
    db.execute("UPDATE project_analyses SET is_current=0 WHERE local_project_id=?", (local_id,))
    aid = db.execute(
        "INSERT INTO project_analyses(local_project_id, project_id, status, stage, progress, report, error, is_current, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (local_id, row.get("imported_project_id"), "running", "structure", 2, "{}", "", 1, t, t),
    )
    db.execute("UPDATE local_projects SET analysis_status='running', updated_at=? WHERE id=?", (t, local_id))
    log_op("analysis.start", row["path"], f"Análise iniciada: {row['name']}")
    thread = threading.Thread(target=_run_analysis, args=(aid, local_id), daemon=True, name=f"ov-analysis-{local_id}")
    thread.start()
    aid_row = _analysis_row(db.query_one("SELECT * FROM project_analyses WHERE id=?", (aid,)))  # type: ignore[arg-type]
    return aid_row


def wait_for_analysis(local_id: int, timeout: float = 15.0) -> dict | None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        cur = get_analysis(local_id)
        if cur and cur["status"] in ("done", "error"):
            return cur
        time.sleep(0.05)
    return get_analysis(local_id)


# ---------------------------------------------------------------------------
# Change tracking
# ---------------------------------------------------------------------------

def _insert_change(local_id: int, change_type: str, kind: str, path: str, is_config: bool, is_structural: bool,
                   hash_before: str, hash_after: str, size: int, source: str, summary: str) -> None:
    db.execute(
        """INSERT INTO project_changes(local_project_id, change_type, kind, path, is_config, is_structural,
           hash_before, hash_after, size, source, summary, detected_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        (local_id, change_type, kind, path, 1 if is_config else 0, 1 if is_structural else 0,
         hash_before or "", hash_after or "", int(size or 0), source, summary, db.now()),
    )


def _excluded_rel(rel: str) -> bool:
    parts = [p for p in rel.replace("\\", "/").split("/") if p]
    if any(is_excluded_dir(p) for p in parts):
        return True
    return is_sensitive_path(rel)


def _change_summary(change_type: str, path: str, is_config: bool, kind: str) -> str:
    if kind == "directory":
        return ("Pasta adicionada: " if change_type == "added" else "Pasta removida: ") + path
    verb = {"added": "Ficheiro adicionado", "modified": "Ficheiro modificado", "removed": "Ficheiro removido"}.get(change_type, change_type)
    prefix = "Configuração alterada" if change_type == "modified" and is_config else verb
    return f"{prefix}: {path}"


def apply_file_event(local_id: int, abs_path: str, event_type: str, is_directory: bool = False, source: str = "watch") -> dict | None:
    """Update snapshot and record one filesystem event. Ignores excluded dirs and sensitive files."""
    lp = db.query_one("SELECT * FROM local_projects WHERE id=?", (local_id,))
    if not lp:
        return None
    root = lp["path"]
    try:
        rel = os.path.relpath(abs_path, root).replace("\\", "/")
    except ValueError:
        return None
    if rel.startswith("..") or rel == ".":
        return None
    if _excluded_rel(rel):
        return None
    if not is_within(abs_path, root):
        return None
    exists = os.path.isfile(abs_path)
    is_config = is_config_path(rel)
    if is_directory:
        if event_type == "added" and os.path.isdir(abs_path):
            _insert_change(local_id, "added", "directory", rel, False, True, "", "", 0, source, _change_summary("added", rel, False, "directory"))
            return {"change_type": "added", "kind": "directory", "path": rel}
        if event_type == "removed":
            _insert_change(local_id, "removed", "directory", rel, False, True, "", "", 0, source, _change_summary("removed", rel, False, "directory"))
            return {"change_type": "removed", "kind": "directory", "path": rel}
        return None
    old = db.query_one("SELECT * FROM project_files WHERE local_project_id=? AND path=?", (local_id, rel))
    t = db.now()
    if event_type in ("added", "modified") and exists:
        h, size = sha256_file(abs_path)
        try:
            mtime = float(os.stat(abs_path).st_mtime)
        except OSError:
            return None
        if old:
            same = (h and old["hash"] == h) or (not h and not old["hash"] and int(old["size"]) == size and abs(float(old["mtime"]) - mtime) < 0.002)
            if same:
                return None
            change_type = "modified"
            hash_before = old["hash"] or ""
            _insert_change(local_id, change_type, "file", rel, is_config, is_config, hash_before, h, size, source,
                           _change_summary(change_type, rel, is_config, "file"))
            db.execute("UPDATE project_files SET hash=?, size=?, mtime=?, is_config=?, updated_at=? WHERE id=?",
                       (h, size, mtime, 1 if is_config else 0, t, old["id"]))
        else:
            change_type = "added"
            _insert_change(local_id, change_type, "file", rel, is_config, False, "", h, size, source,
                           _change_summary(change_type, rel, is_config, "file"))
            db.execute(
                "INSERT INTO project_files(local_project_id, path, hash, size, mtime, is_config, updated_at) VALUES (?,?,?,?,?,?,?)",
                (local_id, rel, h, size, mtime, 1 if is_config else 0, t),
            )
        return {"change_type": change_type, "kind": "file", "path": rel, "hash": h, "size": size}
    if event_type == "removed" and not exists:
        if not old:
            return None
        db.execute("DELETE FROM project_files WHERE id=?", (old["id"],))
        _insert_change(local_id, "removed", "file", rel, is_config, False, old["hash"] or "", "", 0, source,
                       _change_summary("removed", rel, is_config, "file"))
        return {"change_type": "removed", "kind": "file", "path": rel}
    return None


def _current_snapshot(root: str) -> tuple[dict[str, dict], bool]:
    walk = walk_tree(root, max_depth=6, max_files=MAX_WALK_FILES, max_dirs=MAX_WALK_DIRS)
    files = sorted(walk["files"], key=lambda f: f["path"])[:MAX_HASH_FILES]
    current: dict[str, dict] = {}
    for f in files:
        h, sz = sha256_file(os.path.join(root, f["path"].replace("/", os.sep)))
        current[f["path"]] = {"hash": h, "size": sz, "mtime": f["mtime"], "is_config": f["is_config"]}
    return current, len(walk["files"]) > len(files) or walk["truncated"]


def sync_project(local_id: int, source: str = "manual") -> dict:
    """Manual snapshot sync: compares file hashes/metadata with the last snapshot and records diffs."""
    lp = db.query_one("SELECT * FROM local_projects WHERE id=?", (local_id,))
    if not lp:
        raise KeyError("Projeto local não encontrado.")
    ensure_authorized(lp["path"])
    if not os.path.isdir(lp["path"]):
        raise FileNotFoundError("A pasta do projeto já não existe.")
    old_rows = db.query("SELECT * FROM project_files WHERE local_project_id=?", (local_id,))
    current, truncated = _current_snapshot(lp["path"])
    t = db.now()
    if not old_rows:
        rows = [(local_id, p, v["hash"], v["size"], v["mtime"], 1 if v["is_config"] else 0, t) for p, v in current.items()]
        with db.tx() as conn:
            conn.execute("DELETE FROM project_files WHERE local_project_id=?", (local_id,))
            conn.executemany(
                "INSERT INTO project_files(local_project_id, path, hash, size, mtime, is_config, updated_at) VALUES (?,?,?,?,?,?,?)", rows,
            )
        log_op("monitor.sync", lp["path"], f"Snapshot inicial criado com {len(rows)} ficheiro(s), source={source}")
        return {"initialized": True, "added": 0, "modified": 0, "removed": 0, "snapshot_files": len(rows),
                "truncated": truncated, "changes": []}
    old = {r["path"]: r for r in old_rows}
    added, modified, removed = [], [], []
    for path, cur in current.items():
        prev = old.get(path)
        if not prev:
            added.append((path, cur))
        else:
            same = (cur["hash"] and prev["hash"] == cur["hash"]) or (
                not cur["hash"] and not prev["hash"] and int(prev["size"]) == cur["size"] and abs(float(prev["mtime"]) - cur["mtime"]) < 0.002
            )
            if not same:
                modified.append((path, prev, cur))
    for path, prev in old.items():
        if path not in current:
            removed.append((path, prev))
    changes = []
    with db.tx() as conn:
        for path, cur in added:
            conn.execute(
                "INSERT INTO project_files(local_project_id, path, hash, size, mtime, is_config, updated_at) VALUES (?,?,?,?,?,?,?)",
                (local_id, path, cur["hash"], cur["size"], cur["mtime"], 1 if cur["is_config"] else 0, t),
            )
            changes.append(("added", "file", path, cur["is_config"], False, "", cur["hash"], cur["size"]))
        for path, prev, cur in modified:
            conn.execute("UPDATE project_files SET hash=?, size=?, mtime=?, is_config=?, updated_at=? WHERE id=?",
                         (cur["hash"], cur["size"], cur["mtime"], 1 if cur["is_config"] else 0, t, prev["id"]))
            changes.append(("modified", "file", path, cur["is_config"], cur["is_config"], prev["hash"], cur["hash"], cur["size"]))
        for path, prev in removed:
            conn.execute("DELETE FROM project_files WHERE id=?", (prev["id"],))
            changes.append(("removed", "file", path, bool(prev["is_config"]), False, prev["hash"], "", 0))
    out_changes = []
    for change_type, kind, path, is_cfg, is_struct, hb, ha, sz in changes:
        _insert_change(local_id, change_type, kind, path, is_cfg, is_struct, hb, ha, sz, source, _change_summary(change_type, path, is_cfg, kind))
        out_changes.append({"change_type": change_type, "kind": kind, "path": path})
    db.execute("UPDATE local_projects SET updated_at=?, last_modified_at=? WHERE id=?",
               (t, datetime.now().astimezone().isoformat(timespec="seconds"), local_id))
    result = {"initialized": False, "added": len(added), "modified": len(modified), "removed": len(removed),
              "snapshot_files": len(current), "truncated": truncated, "changes": out_changes[:200]}
    log_op("monitor.sync", lp["path"], f"added={len(added)} modified={len(modified)} removed={len(removed)} source={source}")
    if added or modified or removed:
        events.log("local.files_changed", "local_project", local_id,
                   f"Alterações em {lp['name']}: +{len(added)} ~{len(modified)} -{len(removed)}")
    return result


def list_changes(local_id: int, limit: int = 100) -> list[dict]:
    rows = db.query("SELECT * FROM project_changes WHERE local_project_id=? ORDER BY id DESC LIMIT ?", (local_id, min(limit, 500)))
    for r in rows:
        r["is_config"] = bool(r["is_config"])
        r["is_structural"] = bool(r["is_structural"])
    return rows


def clear_changes(local_id: int) -> int:
    row = db.query_one("SELECT COUNT(*) AS n FROM project_changes WHERE local_project_id=?", (local_id,))
    db.execute("DELETE FROM project_changes WHERE local_project_id=?", (local_id,))
    log_op("monitor.clear", str(local_id), f"{row['n'] if row else 0} alteração(ões) removida(s) do histórico")
    return int(row["n"]) if row else 0


def duplicate_files(local_ids: list[int] | None = None) -> dict:
    """Find files with identical content (sha256) across analysed projects, using snapshots only."""
    sql = """SELECT pf.hash, pf.size, pf.path, pf.local_project_id, lp.name AS project_name, lp.path AS project_path
             FROM project_files pf JOIN local_projects lp ON lp.id=pf.local_project_id
             WHERE pf.hash != '' AND pf.size > 0 AND lp.ignored=0"""
    params: list = []
    if local_ids:
        marks = ",".join("?" for _ in local_ids)
        sql += f" AND pf.local_project_id IN ({marks})"
        params += [int(x) for x in local_ids]
    rows = db.query(sql, params)
    groups: dict[str, list[dict]] = {}
    for r in rows:
        groups.setdefault(r["hash"], []).append({
            "local_project_id": r["local_project_id"], "project_name": r["project_name"],
            "path": r["path"], "size": r["size"],
        })
    out = []
    for h, entries in groups.items():
        if len(entries) < 2:
            continue
        projects = {e["local_project_id"] for e in entries}
        out.append({"hash": h[:16], "size": entries[0]["size"], "copies": len(entries), "projects": len(projects),
                    "files": entries[:12]})
    out.sort(key=lambda g: (-g["size"] * g["copies"], -g["copies"]))
    analyzed = db.query_one("SELECT COUNT(DISTINCT local_project_id) AS n FROM project_files")
    return {"groups": out[:50], "total_groups": len(out), "analyzed_projects_with_files": analyzed["n"] if analyzed else 0,
            "note": "Comparação por hash SHA-256 dos ficheiros analisados (exclui ficheiros sensíveis e ficheiros com mais de 2 MB)."}
