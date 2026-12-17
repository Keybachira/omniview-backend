"""Local project discovery: walks authorized directories (read-only) and extracts technical metadata."""
from __future__ import annotations

import hashlib
import json
import os
import re
import tomllib
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

from .. import db
from .local_common import (
    LANGUAGE_BY_EXT, MAX_READ_BYTES, ensure_authorized, git_info, is_config_path, is_sensitive_path,
    is_within, log_op, safe_read_text, walk_tree,
)

MARKER_NAMES = {"package.json", "pyproject.toml", "requirements.txt", "composer.json", "cargo.toml",
                "go.mod", "pom.xml", "build.gradle", "build.gradle.kts", "readme.md", "readme", ".git"}
MARKER_SUFFIXES = (".sln", ".csproj", ".uproject")
MAX_DISCOVERY_DEPTH = 5
MAX_DISCOVERY_DIRS = 15000

DEP_FRAMEWORKS = {
    "react": "React", "react-dom": "React", "next": "Next.js", "vue": "Vue", "nuxt": "Nuxt",
    "@angular/core": "Angular", "svelte": "Svelte", "@sveltejs/kit": "SvelteKit", "astro": "Astro",
    "solid-js": "SolidJS", "express": "Express", "fastify": "Fastify", "@nestjs/core": "NestJS",
    "koa": "Koa", "electron": "Electron", "@tauri-apps/api": "Tauri", "react-native": "React Native",
    "expo": "Expo", "vite": "Vite", "webpack": "Webpack", "tailwindcss": "Tailwind CSS",
    "typescript": "TypeScript", "prisma": "Prisma", "@prisma/client": "Prisma", "drizzle-orm": "Drizzle ORM",
    "mongoose": "MongoDB (Mongoose)", "sequelize": "Sequelize", "typeorm": "TypeORM", "jest": "Jest",
    "vitest": "Vitest", "mocha": "Mocha", "cypress": "Cypress", "@playwright/test": "Playwright",
    "eslint": "ESLint", "prettier": "Prettier", "django": "Django", "flask": "Flask", "fastapi": "FastAPI",
    "streamlit": "Streamlit", "pytest": "pytest", "sqlalchemy": "SQLAlchemy", "celery": "Celery",
    "pydantic": "Pydantic", "numpy": "NumPy", "pandas": "pandas", "torch": "PyTorch",
    "tensorflow": "TensorFlow", "laravel/framework": "Laravel", "symfony/framework-bundle": "Symfony",
    "djangorestframework": "Django REST Framework", "uvicorn": "Uvicorn", "gunicorn": "Gunicorn",
    "gin-gonic/gin": "Gin", "fiber": "Fiber", "jquery": "jQuery", "bootstrap": "Bootstrap",
    "storybook": "Storybook", "nx": "Nx", "turbo": "Turborepo", "lerna": "Lerna",
    "spring-boot-starter": "Spring Boot", "spring-boot-starter-web": "Spring Boot", "actix-web": "Actix Web",
    "axum": "Axum", "rocket": "Rocket", "tokio": "Tokio", "sqlite3": "SQLite", "psycopg2": "PostgreSQL",
    "psycopg2-binary": "PostgreSQL", "pymongo": "MongoDB", "redis": "Redis", "mysqlclient": "MySQL",
    "redux": "Redux", "@reduxjs/toolkit": "Redux Toolkit", "zustand": "Zustand", "axios": "Axios",
    "graphql": "GraphQL", "@apollo/client": "Apollo GraphQL", "socket.io": "Socket.IO", "three": "Three.js",
    "d3": "D3.js", "recharts": "Recharts", "@xyflow/react": "React Flow", "tauri": "Tauri",
    "electron-builder": "Electron Builder", "cmake": "CMake", "unity": "Unity",
}


def _dep_lookup(name: str) -> str:
    n = (name or "").strip().lower()
    for key in (n, n.replace("_", "-"), n.replace("-", "_")):
        if key in DEP_FRAMEWORKS:
            return DEP_FRAMEWORKS[key]
    if n.startswith("spring-boot-starter"):
        return "Spring Boot"
    if n.startswith("@angular/"):
        return "Angular"
    return ""


def _clean_dep_name(raw: str) -> str:
    raw = raw.strip().strip('"').strip("'")
    m = re.match(r"^([A-Za-z0-9@_.\-/]+)", raw)
    return m.group(1) if m else ""


def _dep_version(raw: str) -> str:
    raw = raw.strip().strip('"').strip("'")
    m = re.search(r"([<>=!~^].*|\d[\w.\-*]*)$", raw)
    return m.group(1).strip()[:40] if m else ""


def _add_dep(deps: list[dict], raw_name: str, version: str = "", dev: bool = False) -> None:
    name = _clean_dep_name(raw_name)
    if not name:
        return
    deps.append({"name": name[:120], "version": (version or "")[:40], "dev": bool(dev)})


def _parse_package_json(path: Path) -> dict:
    try:
        data = json.loads(safe_read_text(path, MAX_READ_BYTES) or "{}")
    except (ValueError, TypeError):
        return {"errors": [f"{path.name} inválido"]}
    if not isinstance(data, dict):
        return {"errors": [f"{path.name} inválido"]}
    deps = []
    for key, dev in (("dependencies", False), ("devDependencies", True), ("peerDependencies", True), ("optionalDependencies", False)):
        section = data.get(key) or {}
        if isinstance(section, dict):
            for n, v in list(section.items())[:500]:
                _add_dep(deps, str(n), str(v or ""), dev)
    scripts = data.get("scripts") if isinstance(data.get("scripts"), dict) else {}
    workspaces = data.get("workspaces")
    ws_list: list[str] = []
    if isinstance(workspaces, list):
        ws_list = [str(x) for x in workspaces if isinstance(x, str)]
    elif isinstance(workspaces, dict) and isinstance(workspaces.get("packages"), list):
        ws_list = [str(x) for x in workspaces["packages"] if isinstance(x, str)]
    return {
        "ecosystem": "Node.js", "name": str(data.get("name") or "").strip(), "description": str(data.get("description") or "").strip(),
        "dependencies": deps, "scripts": {str(k): str(v)[:300] for k, v in list(scripts.items())[:60]},
        "workspaces": ws_list, "bin": data.get("bin"),
    }


def _parse_requirements(path: Path, dev: bool = False) -> dict:
    deps = []
    for line in safe_read_text(path, MAX_READ_BYTES).splitlines():
        line = line.strip()
        if not line or line.startswith(("#", "-", "git+", "http://", "https://")):
            continue
        if ";" in line:
            line = line.split(";", 1)[0].strip()
        name = _clean_dep_name(line.split("[")[0])
        _add_dep(deps, name, _dep_version(line.split("[")[0]), dev)
    return {"ecosystem": "Python", "dependencies": deps}


def _parse_pyproject(path: Path) -> dict:
    try:
        data = tomllib.loads(safe_read_text(path, MAX_READ_BYTES) or "")
    except (tomllib.TOMLDecodeError, ValueError):
        return {"errors": [f"{path.name} inválido"]}
    project = data.get("project") if isinstance(data.get("project"), dict) else {}
    poetry = (data.get("tool") or {}).get("poetry") if isinstance(data.get("tool"), dict) else {}
    poetry = poetry if isinstance(poetry, dict) else {}
    deps = []
    for raw in project.get("dependencies") or [] if isinstance(project.get("dependencies"), list) else []:
        if isinstance(raw, str):
            _add_dep(deps, raw.split("[")[0], _dep_version(raw.split("[")[0]))
    opt = project.get("optional-dependencies") if isinstance(project.get("optional-dependencies"), dict) else {}
    for group, raw_list in opt.items():
        if isinstance(raw_list, list):
            for raw in raw_list:
                if isinstance(raw, str):
                    _add_dep(deps, raw.split("[")[0], _dep_version(raw.split("[")[0]), dev=("dev" in str(group).lower() or "test" in str(group).lower()))
    for section, dev in (("dependencies", False), ("dev-dependencies", True), ("group", False)):
        block = poetry.get(section) if isinstance(poetry.get(section), dict) else {}
        if section == "group":
            for g in block.values():
                if isinstance(g, dict) and isinstance(g.get("dependencies"), dict):
                    for n, v in g["dependencies"].items():
                        _add_dep(deps, str(n), str(v) if not isinstance(v, dict) else str(v.get("version", "")), dev=True)
        else:
            for n, v in block.items():
                _add_dep(deps, str(n), str(v) if not isinstance(v, dict) else str(v.get("version", "")), dev)
    scripts = {}
    for src in (project.get("scripts"), poetry.get("scripts")):
        if isinstance(src, dict):
            for k, v in src.items():
                scripts[str(k)] = str(v)[:300]
    name = str(project.get("name") or poetry.get("name") or "").strip()
    desc = str(project.get("description") or poetry.get("description") or "").strip()
    return {"ecosystem": "Python", "name": name, "description": desc, "dependencies": deps, "scripts": scripts}


def _parse_composer(path: Path) -> dict:
    try:
        data = json.loads(safe_read_text(path, MAX_READ_BYTES) or "{}")
    except ValueError:
        return {"errors": [f"{path.name} inválido"]}
    if not isinstance(data, dict):
        return {}
    deps = []
    for key, dev in (("require", False), ("require-dev", True)):
        sec = data.get(key) if isinstance(data.get(key), dict) else {}
        for n, v in list(sec.items())[:300]:
            _add_dep(deps, str(n), str(v or ""), dev)
    scripts = data.get("scripts") if isinstance(data.get("scripts"), dict) else {}
    name = str(data.get("name") or "")
    return {"ecosystem": "PHP", "name": name.split("/")[-1], "description": str(data.get("description") or "").strip(),
            "dependencies": deps, "scripts": {str(k): str(v)[:300] for k, v in list(scripts.items())[:40]}}


def _parse_cargo(path: Path) -> dict:
    try:
        data = tomllib.loads(safe_read_text(path, MAX_READ_BYTES) or "")
    except (tomllib.TOMLDecodeError, ValueError):
        return {"errors": [f"{path.name} inválido"]}
    pkg = data.get("package") if isinstance(data.get("package"), dict) else {}
    deps = []
    for sec, dev in (("dependencies", False), ("dev-dependencies", True), ("build-dependencies", True)):
        block = data.get(sec) if isinstance(data.get(sec), dict) else {}
        for n, v in block.items():
            _add_dep(deps, str(n), str(v) if not isinstance(v, dict) else str(v.get("version", "")), dev)
    ws = data.get("workspace") if isinstance(data.get("workspace"), dict) else {}
    return {"ecosystem": "Rust", "name": str(pkg.get("name") or ""), "description": str(pkg.get("description") or ""),
            "dependencies": deps, "workspaces": [str(x) for x in ws.get("members", []) if isinstance(x, str)] if isinstance(ws.get("members"), list) else []}


def _parse_go_mod(path: Path) -> dict:
    text = safe_read_text(path, MAX_READ_BYTES)
    deps = []
    module = ""
    in_req = False
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("module "):
            module = s.split(None, 1)[1].strip()
        elif s.startswith("require ("):
            in_req = True
        elif in_req and s == ")":
            in_req = False
        elif in_req and s and not s.startswith("//"):
            parts = s.split()
            if parts:
                _add_dep(deps, parts[0], parts[1] if len(parts) > 1 else "")
        elif s.startswith("require ") and "(" not in s:
            parts = s.split()
            if len(parts) >= 2:
                _add_dep(deps, parts[1], parts[2] if len(parts) > 2 else "")
    return {"ecosystem": "Go", "name": module.split("/")[-1] if module else "", "description": "", "dependencies": deps, "module": module}


def _parse_pom(path: Path) -> dict:
    text = safe_read_text(path, MAX_READ_BYTES)
    deps = []
    try:
        root = ET.fromstring(text)
        def local(tag: str) -> str:
            return tag.rsplit("}", 1)[-1]
        artifact = ""
        for el in list(root):
            if local(el.tag) == "artifactId":
                artifact = (el.text or "").strip()
                break
        for dep in root.iter():
            if local(dep.tag) != "dependency":
                continue
            d = {local(c.tag): (c.text or "").strip() for c in list(dep)}
            if d.get("artifactId"):
                _add_dep(deps, d.get("groupId", "") + ":" + d["artifactId"] if d.get("groupId") else d["artifactId"], d.get("version", ""))
        description = ""
        for el in list(root):
            if local(el.tag) == "description" and el.text:
                description = el.text.strip()
                break
        return {"ecosystem": "Java", "name": artifact, "description": description, "dependencies": deps}
    except ET.ParseError:
        return {"ecosystem": "Java", "name": "", "description": "", "dependencies": deps, "errors": ["pom.xml inválido"]}


def _parse_gradle(path: Path) -> dict:
    text = safe_read_text(path, MAX_READ_BYTES)
    deps = []
    for m in re.finditer(r"(?:implementation|api|compileOnly|runtimeOnly|testImplementation|kapt|annotationProcessor)\s*[\(\s]?['\"]([^'\":]+):([^'\":]+)(?::([^'\"]+))?['\"]", text):
        _add_dep(deps, f"{m.group(1)}:{m.group(2)}", m.group(3) or "", dev=m.group(0).strip().startswith("test"))
    return {"ecosystem": "Java/Kotlin", "name": "", "description": "", "dependencies": deps}


def _parse_csproj(path: Path) -> dict:
    text = safe_read_text(path, MAX_READ_BYTES)
    deps = []
    info = {"ecosystem": ".NET", "name": path.stem, "description": "", "dependencies": deps, "target_frameworks": []}
    try:
        root = ET.fromstring(text)
        def local(tag: str) -> str:
            return tag.rsplit("}", 1)[-1]
        for el in root.iter():
            tag = local(el.tag)
            if tag in {"AssemblyName", "RootNamespace"} and (el.text or "").strip():
                info["name"] = (el.text or "").strip()
            if tag == "TargetFramework" and (el.text or "").strip():
                info["target_frameworks"].append((el.text or "").strip())
            if tag == "TargetFrameworks" and (el.text or "").strip():
                info["target_frameworks"] += [x.strip() for x in (el.text or "").split(";") if x.strip()]
            if tag == "PackageReference":
                _add_dep(deps, el.attrib.get("Include", ""), el.attrib.get("Version", ""))
    except ET.ParseError:
        info["errors"] = [f"{path.name} inválido"]
    return info


def _parse_sln(path: Path) -> dict:
    text = safe_read_text(path, MAX_READ_BYTES)
    projects = []
    for m in re.finditer(r'Project\("[^"]*"\)\s*=\s*"([^"]+)"\s*,\s*"([^"]+)"', text):
        projects.append({"name": m.group(1), "path": m.group(2)})
    return {"ecosystem": ".NET", "name": path.stem, "description": "", "dependencies": [], "solution_projects": projects[:60]}


def _parse_uproject(path: Path) -> dict:
    try:
        data = json.loads(safe_read_text(path, MAX_READ_BYTES) or "{}")
    except ValueError:
        return {"ecosystem": "Unreal Engine", "name": path.stem, "dependencies": []}
    if not isinstance(data, dict):
        return {"ecosystem": "Unreal Engine", "name": path.stem, "dependencies": []}
    modules = [str(m.get("Name")) for m in data.get("Modules", []) if isinstance(m, dict) and m.get("Name")]
    plugins = [str(p.get("Name")) for p in data.get("Plugins", []) if isinstance(p, dict) and p.get("Name")]
    deps = [{"name": f"plugin:{p}", "version": "", "dev": False} for p in plugins[:60]]
    return {"ecosystem": "Unreal Engine", "name": path.stem, "description": "", "dependencies": deps,
            "modules": modules[:30], "engine": str(data.get("EngineAssociation") or "")}


def _read_readme(path: Path) -> dict:
    content = safe_read_text(path, 8000).strip()
    if not content:
        return {"path": path.name, "title": "", "excerpt": ""}
    title = ""
    for line in content.splitlines():
        s = line.strip()
        if s.startswith("#"):
            title = s.lstrip("#").strip()
            break
        if s and not s.startswith(("[!", "<", "---", "===")):
            title = s[:120]
            break
    excerpt = re.sub(r"\s+", " ", content)[:1200]
    return {"path": path.name, "title": title[:160], "excerpt": excerpt}


def parse_project_metadata(project_path: str) -> dict:
    """Parse manifests, README and config files at the project root. Never executes project code."""
    root = Path(project_path)
    try:
        entries = sorted(os.scandir(root), key=lambda e: e.name.lower())
    except OSError:
        entries = []
    names = {e.name.lower(): e for e in entries if e.is_file(follow_symlinks=False)}
    parsed_manifests: list[dict] = []
    markers: list[str] = []
    configs: list[str] = []
    scripts: dict[str, str] = {}
    workspaces: list[str] = []
    readme: dict = {"path": "", "title": "", "excerpt": ""}

    for e in entries:
        low = e.name.lower()
        if is_config_path(e.name) and not is_sensitive_path(e.name):
            configs.append(e.name)
        if low in ("package.json",):
            markers.append("package.json")
            p = _parse_package_json(Path(e.path))
            parsed_manifests.append(p)
            scripts.update(p.get("scripts") or {})
            workspaces += p.get("workspaces") or []
        elif low == "pyproject.toml":
            markers.append("pyproject.toml")
            p = _parse_pyproject(Path(e.path))
            parsed_manifests.append(p)
            scripts.update(p.get("scripts") or {})
        elif low.startswith("requirements") and low.endswith(".txt"):
            markers.append("requirements.txt")
            parsed_manifests.append(_parse_requirements(Path(e.path), dev=("dev" in low or "test" in low)))
        elif low == "composer.json":
            markers.append("composer.json")
            p = _parse_composer(Path(e.path))
            parsed_manifests.append(p)
            scripts.update(p.get("scripts") or {})
        elif low == "cargo.toml":
            markers.append("Cargo.toml")
            p = _parse_cargo(Path(e.path))
            parsed_manifests.append(p)
            workspaces += p.get("workspaces") or []
        elif low == "go.mod":
            markers.append("go.mod")
            parsed_manifests.append(_parse_go_mod(Path(e.path)))
        elif low == "pom.xml":
            markers.append("pom.xml")
            parsed_manifests.append(_parse_pom(Path(e.path)))
        elif low in ("build.gradle", "build.gradle.kts"):
            markers.append("build.gradle")
            parsed_manifests.append(_parse_gradle(Path(e.path)))
        elif low.endswith(".csproj"):
            markers.append(".csproj")
            parsed_manifests.append(_parse_csproj(Path(e.path)))
        elif low.endswith(".sln"):
            markers.append(".sln")
            parsed_manifests.append(_parse_sln(Path(e.path)))
        elif low.endswith(".uproject"):
            markers.append(".uproject")
            parsed_manifests.append(_parse_uproject(Path(e.path)))
        elif low in ("readme.md", "readme") and "README.md" not in markers:
            markers.append("README.md")
            readme = _read_readme(Path(e.path))
            readme["path"] = e.name
    if any(e.name == ".git" for e in entries):
        markers.append(".git")
    for extra in ("pnpm-workspace.yaml", "lerna.json", "nx.json", "turbo.json", "go.work"):
        if extra in names and extra not in configs:
            configs.append(extra)
    markers = sorted(set(markers))
    deps: list[dict] = []
    for p in parsed_manifests:
        deps += p.get("dependencies") or []
    dep_names = [d["name"] for d in deps]
    frameworks = sorted({fw for d in deps if (fw := _dep_lookup(d["name"]))})
    errors: list[str] = []
    for p in parsed_manifests:
        errors += p.get("errors") or []
    # name/description preference
    name = ""
    description = ""
    for p in parsed_manifests:
        if not name and p.get("name"):
            name = str(p["name"]).strip()
        if not description and p.get("description"):
            description = str(p["description"]).strip()
    if not name:
        name = readme.get("title") or root.name
    if not description and readme.get("excerpt"):
        description = readme["excerpt"][:240]
    # language hints from manifests
    lang_hints: set[str] = set()
    for p in parsed_manifests:
        eco = p.get("ecosystem", "")
        if eco == "Node.js":
            lang_hints.update({"JavaScript", "TypeScript"} if any(d["name"] == "typescript" for d in deps) else {"JavaScript"})
        elif eco == "Python":
            lang_hints.add("Python")
        elif eco == "Rust":
            lang_hints.add("Rust")
        elif eco == "Go":
            lang_hints.add("Go")
        elif eco == "PHP":
            lang_hints.add("PHP")
        elif eco in (".NET",):
            lang_hints.add("C#")
        elif eco in ("Java", "Java/Kotlin"):
            lang_hints.add("Java")
        elif eco == "Unreal Engine":
            lang_hints.update({"C++", "C#"})
    technologies: set[str] = set(frameworks)
    for n in dep_names:
        nl = n.lower()
        if nl in {"typescript"}:
            technologies.add("TypeScript")
        if nl in {"sqlite", "sqlite3", "better-sqlite3"}:
            technologies.add("SQLite")
        if nl in {"postgres", "pg", "psycopg2", "psycopg2-binary", "postgresql"}:
            technologies.add("PostgreSQL")
        if nl in {"mysql", "mysql2", "mysqlclient"}:
            technologies.add("MySQL")
        if nl in {"mongodb", "mongoose", "pymongo"}:
            technologies.add("MongoDB")
        if nl in {"redis", "ioredis"}:
            technologies.add("Redis")
        if nl in {"docker", "dockerode"}:
            technologies.add("Docker")
    for cfg in configs:
        cl = cfg.lower()
        if cl in ("dockerfile", "docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml"):
            technologies.add("Docker")
        if cl.startswith("tailwind.config") or cl == "tailwindcss":
            technologies.add("Tailwind CSS")
        if cl in ("vite.config.ts", "vite.config.js"):
            technologies.add("Vite")
        if cl.startswith("next.config"):
            technologies.add("Next.js")
    if ".git" in markers:
        technologies.add("Git")
    return {
        "markers": markers, "configs": sorted(set(configs))[:60], "manifests": parsed_manifests,
        "dependencies": deps, "frameworks": frameworks, "technologies": sorted(technologies),
        "languages_hint": sorted(lang_hints), "scripts": scripts, "workspaces": workspaces,
        "readme": readme, "name": name[:200] or root.name, "description": description[:600],
        "errors": errors[:20], "ecosystems": sorted({p.get("ecosystem", "") for p in parsed_manifests if p.get("ecosystem")}),
    }


def _app_type(parsed: dict, is_monorepo: bool) -> str:
    deps = {d["name"].lower() for d in parsed.get("dependencies", [])}
    markers = set(parsed.get("markers", []))
    hubs = {v.lower() for v in parsed.get("frameworks", [])}
    if is_monorepo:
        return "Monorepo"
    if ".uproject" in markers or "unreal engine" in hubs:
        return "Game (Unreal Engine)"
    if deps & {"electron", "electron-builder"} or "@tauri-apps/api" in deps:
        return "Desktop app"
    if deps & {"react-native", "expo"}:
        return "Mobile app"
    web = bool(hubs & {"react", "next.js", "vue", "nuxt", "angular", "svelte", "sveltekit", "astro", "solidjs", "vite"})
    api = bool(hubs & {"express", "fastify", "nestjs", "koa", "django", "flask", "fastapi", "spring boot", "laravel", "symfony", "gin", "fiber", "actix web", "axum", "rocket", "django rest framework"})
    if web and api:
        return "Full-stack web app"
    if web:
        return "Web app"
    if api:
        return "API / backend"
    if markers & {".sln", ".csproj"}:
        return ".NET app"
    if hubs & {"streamlit"}:
        return "Web app"
    if parsed.get("scripts") and "Node.js" in parsed.get("ecosystems", []):
        return "CLI / scripts"
    if deps & {"commander", "yargs", "click", "typer", "cobra", "clap"}:
        return "CLI"
    if parsed.get("ecosystems") and not web and not api:
        if "Python" in parsed["ecosystems"] and any(p.get("scripts") for p in parsed["manifests"]):
            return "CLI / scripts"
        return "Library / package"
    if markers <= {"README.md"}:
        return "Documentação"
    return "Desconhecido"


def _quick_stats(path: str) -> dict:
    walk = walk_tree(path, max_depth=3, max_files=1500, max_dirs=2000)
    lang_counts: dict[str, int] = {}
    latest = 0.0
    for f in walk["files"]:
        lang = LANGUAGE_BY_EXT.get(f["ext"])
        if lang:
            lang_counts[lang] = lang_counts.get(lang, 0) + 1
        if f["mtime"] > latest:
            latest = f["mtime"]
    return {
        "file_count": len(walk["files"]), "dir_count": walk["dir_count"],
        "language_counts": lang_counts, "last_modified_at": datetime.fromtimestamp(latest).astimezone().isoformat(timespec="seconds") if latest else None,
        "truncated": walk["truncated"],
    }


def find_candidates(root: str, max_depth: int = MAX_DISCOVERY_DEPTH) -> tuple[list[dict], int]:
    """Find folders that contain project markers. Does not descend into excluded/cache directories."""
    candidates: list[dict] = []
    visited = 0
    truncated = False

    def rec(cur: str, depth: int) -> None:
        nonlocal visited, truncated
        if depth > max_depth or visited >= MAX_DISCOVERY_DIRS:
            if visited >= MAX_DISCOVERY_DIRS:
                truncated = True
            return
        visited += 1
        try:
            entries = sorted(os.scandir(cur), key=lambda e: e.name.lower())
        except (OSError, PermissionError):
            return
        markers: set[str] = set()
        subdirs: list[os.DirEntry] = []
        for e in entries:
            low = e.name.lower()
            try:
                is_dir = e.is_dir(follow_symlinks=False)
            except OSError:
                continue
            if e.is_symlink():
                continue
            if is_dir:
                if low in (".ssh", ".aws", ".gnupg", ".azure"):
                    continue
                if low not in ("node_modules", "vendor", "dist", "build", "out", "target", "bin", "obj",
                               "coverage", ".git", ".svn", ".hg", ".next", ".nuxt", ".output", ".venv", "venv",
                               "env", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox",
                               ".cache", ".turbo", ".parcel-cache", ".gradle", ".idea", ".vscode", "pods",
                               "bower_components", "site-packages", "deriveddata", ".terraform", ".dart_tool",
                               ".svelte-kit", ".angular", ".expo", "tmp", "temp"):
                    subdirs.append(e)
                if low == ".git":
                    markers.add(".git")
                continue
            if low in MARKER_NAMES:
                markers.add("README.md" if low in ("readme.md", "readme") else low)
            elif low.endswith(MARKER_SUFFIXES):
                markers.add(next(s for s in MARKER_SUFFIXES if low.endswith(s)))
        if markers:
            candidates.append({"path": os.path.realpath(cur), "markers": sorted(markers)})
        for d in subdirs:
            rec(d.path, depth + 1)

    rec(root, 0)
    return candidates, visited


def _is_monorepo(parsed: dict, project_path: str) -> bool:
    if parsed.get("workspaces"):
        return True
    root = Path(project_path)
    for fname in ("pnpm-workspace.yaml", "lerna.json", "nx.json", "turbo.json", "go.work"):
        if (root / fname).is_file():
            return True
    return False


def _upsert_local_project(directory_id: int, rel_path: str, path: str, parsed: dict, stats: dict, git: dict,
                          app_type: str, is_monorepo: bool, modules: list[dict], fingerprint: str) -> tuple[int, bool]:
    existing = db.query_one("SELECT id FROM local_projects WHERE path=?", (path,))
    langs = sorted(stats["language_counts"].items(), key=lambda kv: (-kv[1], kv[0]))
    lang_names = [name for name, _ in langs] or parsed.get("languages_hint", [])
    t = db.now()
    if existing:
        db.execute(
            """UPDATE local_projects SET directory_id=?, name=?, rel_path=?, markers=?, languages=?, frameworks=?,
               technologies=?, app_type=?, description=?, readme_path=?, readme_excerpt=?, configs=?, structure=?,
               modules=?, is_monorepo=?, git_present=?, git_branch=?, git_last_commit_at=?, git_last_commit_msg=?,
               fingerprint=?, file_count=?, dir_count=?, last_modified_at=?, updated_at=? WHERE id=?""",
            (directory_id, parsed["name"], rel_path, db.dumps(parsed["markers"]), db.dumps(lang_names),
             db.dumps(parsed["frameworks"]), db.dumps(parsed["technologies"]), app_type,
             parsed.get("description", ""), parsed.get("readme", {}).get("path", ""), parsed.get("readme", {}).get("excerpt", ""),
             db.dumps(parsed["configs"]),
             db.dumps({"language_counts": dict(langs[:12]), "file_count": stats["file_count"], "dir_count": stats["dir_count"], "truncated": stats["truncated"]}),
             db.dumps(modules), 1 if is_monorepo else 0, 1 if git["present"] else 0, git.get("branch") or "",
             git.get("last_commit_at"), git.get("last_commit_msg") or "", fingerprint, stats["file_count"],
             stats["dir_count"], stats["last_modified_at"], t, existing["id"]),
        )
        return existing["id"], False
    lid = db.execute(
        """INSERT INTO local_projects(directory_id, name, path, rel_path, markers, languages, frameworks, technologies,
           app_type, description, readme_path, readme_excerpt, configs, structure, modules, is_monorepo, git_present,
           git_branch, git_last_commit_at, git_last_commit_msg, ignored, analysis_status, fingerprint, file_count,
           dir_count, last_modified_at, discovered_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (directory_id, parsed["name"], path, rel_path, db.dumps(parsed["markers"]), db.dumps(lang_names),
         db.dumps(parsed["frameworks"]), db.dumps(parsed["technologies"]), app_type, parsed.get("description", ""),
         parsed.get("readme", {}).get("path", ""), parsed.get("readme", {}).get("excerpt", ""), db.dumps(parsed["configs"]),
         db.dumps({"language_counts": dict(langs[:12]), "file_count": stats["file_count"], "dir_count": stats["dir_count"], "truncated": stats["truncated"]}),
         db.dumps(modules), 1 if is_monorepo else 0, 1 if git["present"] else 0, git.get("branch") or "",
         git.get("last_commit_at"), git.get("last_commit_msg") or "", 0, "pending", fingerprint, stats["file_count"],
         stats["dir_count"], stats["last_modified_at"], t, t),
    )
    return lid, True


def scan_directory(directory_id: int) -> dict:
    """Scan one authorized directory and upsert discovered project references. Read-only for the filesystem."""
    d = db.query_one("SELECT * FROM workspace_directories WHERE id=?", (directory_id,))
    if not d:
        raise KeyError("Diretório não encontrado.")
    root = d["path"]
    if not os.path.isdir(root):
        raise FileNotFoundError(f"A pasta não existe: {root}")
    ensure_authorized(root)
    raw_candidates, visited = find_candidates(root)
    candidates: list[dict] = []
    for c in raw_candidates:
        parsed = parse_project_metadata(c["path"])
        candidates.append({**c, "parsed": parsed})
    candidates.sort(key=lambda c: (len(Path(c["path"]).parts), c["path"]))
    # Determine monorepos/containers and nested modules
    skip_paths: set[str] = set()
    for c in candidates:
        c["descendants"] = [o for o in candidates if o["path"] != c["path"] and is_within(o["path"], c["path"])]
    for c in candidates:
        desc = c["descendants"]
        mono = _is_monorepo(c["parsed"], c["path"]) if desc else False
        readme_only = set(c["parsed"]["markers"]) <= {"README.md"}
        if desc and mono:
            c["is_monorepo"] = True
            mods = []
            for o in desc:
                if skip_paths and o["path"] in skip_paths:
                    pass
                rel = os.path.relpath(o["path"], c["path"]).replace("\\", "/")
                mods.append({
                    "name": o["parsed"]["name"], "path": rel, "markers": o["parsed"]["markers"][:8],
                    "frameworks": o["parsed"]["frameworks"][:10], "app_type": _app_type(o["parsed"], False),
                })
                skip_paths.add(o["path"])
            c["modules"] = mods
            c["app_type"] = "Monorepo"
        elif desc and readme_only:
            c["is_container"] = True
            skip_paths.add(c["path"])
        else:
            c["is_monorepo"] = False
            c["modules"] = []
            c["app_type"] = _app_type(c["parsed"], False)
    scan_paths: set[str] = set()
    new_count = 0
    updated_count = 0
    kept_paths: list[str] = []
    for c in candidates:
        if c["path"] in skip_paths:
            continue
        stats = _quick_stats(c["path"])
        git = git_info(c["path"])
        parsed = c["parsed"]
        fp_src = json.dumps({
            "name": parsed["name"], "markers": parsed["markers"], "deps": parsed["frameworks"],
            "tech": parsed["technologies"], "scripts": parsed["scripts"], "git": [git["present"], git.get("branch"), git.get("last_commit_at")],
            "files": stats["file_count"], "last": stats["last_modified_at"], "modules": c.get("modules", []),
        }, sort_keys=True)
        fp = hashlib.sha1(fp_src.encode()).hexdigest()[:16]
        rel = os.path.relpath(c["path"], root).replace("\\", "/")
        lid, is_new = _upsert_local_project(directory_id, rel, c["path"], parsed, stats, git, c["app_type"],
                                            bool(c.get("is_monorepo")), c.get("modules", []), fp)
        scan_paths.add(c["path"])
        kept_paths.append(c["path"])
        if is_new:
            new_count += 1
        else:
            updated_count += 1
    # Set parent_project_id for nested candidates (non-monorepo) to the nearest ancestor project kept in this scan
    rows = db.query("SELECT id, path FROM local_projects WHERE directory_id=?", (directory_id,))
    by_path = {r["path"]: r["id"] for r in rows}
    for c in candidates:
        if c["path"] in skip_paths:
            continue
        my_id = by_path.get(c["path"])
        if not my_id:
            continue
        parent = None
        cur = Path(c["path"]).parent
        while len(str(cur)) >= len(root):
            p = os.path.realpath(str(cur))
            if p in by_path and by_path[p] != my_id:
                parent = by_path[p]
                break
            if os.path.normcase(p) == os.path.normcase(os.path.realpath(root)):
                break
            nxt = cur.parent
            if nxt == cur:
                break
            cur = nxt
        db.execute("UPDATE local_projects SET parent_project_id=? WHERE id=?", (parent, my_id))
    # Remove stale non-imported records
    removed = 0
    for r in rows:
        if r["path"] not in scan_paths:
            full = db.query_one("SELECT imported_project_id, ignored FROM local_projects WHERE id=?", (r["id"],))
            if full and full["imported_project_id"] is None:
                db.execute("DELETE FROM local_projects WHERE id=?", (r["id"],))
                removed += 1
    t = db.now()
    db.execute("UPDATE workspace_directories SET last_scan_at=? WHERE id=?", (t, directory_id))
    log_op("discovery.scan", root, f"{len(kept_paths)} projeto(s), {new_count} novo(s), {updated_count} atualizado(s), {removed} removido(s), {visited} pasta(s) analisada(s)")
    return {"directory_id": directory_id, "path": root, "scanned": visited, "found": len(kept_paths),
            "new": new_count, "updated": updated_count, "removed": removed, "truncated": visited >= MAX_DISCOVERY_DIRS}


def rescan_local_project(local_id: int) -> dict:
    """Refresh metadata for a single discovered project."""
    row = db.query_one("SELECT * FROM local_projects WHERE id=?", (local_id,))
    if not row:
        raise KeyError("Projeto local não encontrado.")
    ensure_authorized(row["path"])
    if not os.path.isdir(row["path"]):
        raise FileNotFoundError("A pasta do projeto já não existe.")
    directory = db.query_one("SELECT * FROM workspace_directories WHERE id=?", (row["directory_id"],))
    parsed = parse_project_metadata(row["path"])
    stats = _quick_stats(row["path"])
    git = git_info(row["path"])
    app_type = row["app_type"] if row["app_type"] else _app_type(parsed, bool(row["is_monorepo"]))
    if not row["is_monorepo"]:
        app_type = _app_type(parsed, False)
    fp = hashlib.sha1(json.dumps({
        "name": parsed["name"], "markers": parsed["markers"], "deps": parsed["frameworks"], "tech": parsed["technologies"],
        "scripts": parsed["scripts"], "git": [git["present"], git.get("branch"), git.get("last_commit_at")],
        "files": stats["file_count"], "last": stats["last_modified_at"],
    }, sort_keys=True).encode()).hexdigest()[:16]
    _upsert_local_project(row["directory_id"], row["rel_path"], row["path"], parsed, stats, git, app_type,
                          bool(row["is_monorepo"]), db.loads(row["modules"], []), fp)
    log_op("discovery.refresh", row["path"], f"Metadados atualizados: {parsed['name']}")
    return get_local_project(local_id) or {}


def serialize_local(row: dict) -> dict:
    row = dict(row)
    for key in ("markers", "languages", "frameworks", "technologies", "configs", "structure", "modules"):
        row[key] = db.loads(row.get(key), [] if key not in ("structure",) else {})
    row["is_monorepo"] = bool(row.get("is_monorepo"))
    row["git_present"] = bool(row.get("git_present"))
    row["ignored"] = bool(row.get("ignored"))
    row["exists"] = os.path.isdir(row["path"]) if row.get("path") else False
    return row


def get_local_project(local_id: int) -> dict | None:
    row = db.query_one("SELECT * FROM local_projects WHERE id=?", (local_id,))
    if not row:
        return None
    out = serialize_local(row)
    if out.get("imported_project_id"):
        p = db.query_one("SELECT id, name, status, priority, due_date FROM projects WHERE id=?", (out["imported_project_id"],))
        out["project"] = p
    else:
        out["project"] = None
    return out


def list_local_projects(directory_id: int | None = None, include_ignored: bool = False, q: str | None = None) -> list[dict]:
    sql = "SELECT lp.*, wd.label AS directory_label FROM local_projects lp JOIN workspace_directories wd ON wd.id=lp.directory_id WHERE 1=1"
    params: list = []
    if directory_id:
        sql += " AND lp.directory_id=?"
        params.append(directory_id)
    if not include_ignored:
        sql += " AND lp.ignored=0"
    if q:
        sql += " AND (lp.name LIKE ? OR lp.path LIKE ? OR lp.frameworks LIKE ? OR lp.languages LIKE ?)"
        like = f"%{q}%"
        params += [like, like, like, like]
    sql += " ORDER BY lp.name COLLATE NOCASE"
    rows = db.query(sql, params)
    out = []
    for r in rows:
        item = serialize_local(r)
        item["project"] = db.query_one("SELECT id, name, status, priority, due_date FROM projects WHERE id=?", (item["imported_project_id"],)) if item.get("imported_project_id") else None
        latest = db.query_one(
            "SELECT id, status, stage, progress, updated_at, report FROM project_analyses WHERE local_project_id=? ORDER BY id DESC LIMIT 1",
            (item["id"],),
        )
        if latest:
            report = db.loads(latest.pop("report"), {}) or {}
            latest["issue_count"] = len(report.get("issues") or [])
            latest["has_tests"] = bool((report.get("tests") or {}).get("has_tests"))
            latest["test_frameworks"] = (report.get("tests") or {}).get("frameworks") or []
            latest["architecture"] = (report.get("architecture") or {}).get("pattern") or ""
            item["analysis"] = latest
        else:
            item["analysis"] = None
        item["changes_count"] = db.query_one("SELECT COUNT(*) AS n FROM project_changes WHERE local_project_id=?", (item["id"],))["n"]
        out.append(item)
    return out
