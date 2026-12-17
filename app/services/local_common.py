"""Shared helpers for local project discovery: safety filters, file walking, git metadata and logs."""
from __future__ import annotations

import fnmatch
import hashlib
import os
import re
import subprocess
from datetime import datetime
from pathlib import Path

from .. import db

# Directories never walked/analysed/monitored (normal analysis excludes caches and build output).
EXCLUDED_DIRS = {
    "node_modules", "vendor", "dist", "build", "out", "target", "bin", "obj", "coverage",
    ".git", ".svn", ".hg", ".next", ".nuxt", ".output", ".svelte-kit", ".angular", ".astro",
    ".venv", "venv", "env", ".env", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    ".tox", ".nox", ".cache", ".turbo", ".parcel-cache", ".gradle", ".dart_tool", ".expo",
    ".idea", ".vscode", "site-packages", "bower_components", "Pods", "DerivedData",
    ".ssh", ".aws", ".gnupg", ".azure", ".terraform", "tmp", "temp",
}

# Files that are never hashed, indexed, read or included in snapshots.
SENSITIVE_EXTENSIONS = {
    ".pem", ".key", ".p12", ".pfx", ".jks", ".keystore", ".kdbx", ".ppk", ".der", ".crt",
}
SENSITIVE_NAMES = {
    ".env", ".npmrc", ".pypirc", ".netrc", ".htpasswd", "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519",
    "authorized_keys", ".git-credentials", "credentials.json", "secrets.json", "secrets.yaml",
    "secrets.yml", "service-account.json", ".pgpass",
}
SENSITIVE_RE = re.compile(r"(^|[._-])(secret|secrets|credential|credentials|password|passwords|passwd|token|tokens|apikey|api_key)($|[._-])", re.I)

LANGUAGE_BY_EXT = {
    ".ts": "TypeScript", ".tsx": "TypeScript", ".mts": "TypeScript", ".cts": "TypeScript",
    ".js": "JavaScript", ".jsx": "JavaScript", ".mjs": "JavaScript", ".cjs": "JavaScript",
    ".py": "Python", ".pyi": "Python", ".rs": "Rust", ".go": "Go", ".java": "Java", ".kt": "Kotlin",
    ".kts": "Kotlin", ".cs": "C#", ".fs": "F#", ".vb": "Visual Basic", ".c": "C", ".h": "C",
    ".cpp": "C++", ".cc": "C++", ".cxx": "C++", ".hpp": "C++", ".php": "PHP", ".rb": "Ruby",
    ".swift": "Swift", ".m": "Objective-C", ".mm": "Objective-C++", ".dart": "Dart", ".lua": "Lua",
    ".r": "R", ".scala": "Scala", ".ex": "Elixir", ".exs": "Elixir", ".erl": "Erlang", ".hs": "Haskell",
    ".vue": "Vue", ".svelte": "Svelte", ".astro": "Astro", ".html": "HTML", ".htm": "HTML",
    ".css": "CSS", ".scss": "CSS", ".sass": "CSS", ".less": "CSS", ".sql": "SQL", ".sh": "Shell",
    ".bash": "Shell", ".ps1": "PowerShell", ".bat": "Batch", ".cmd": "Batch", ".glsl": "GLSL",
    ".hlsl": "HLSL", ".usf": "HLSL", ".ush": "HLSL", ".gd": "GDScript", ".sol": "Solidity",
    ".zig": "Zig", ".nim": "Nim", ".jl": "Julia", ".groovy": "Groovy", ".gradle": "Groovy",
}

CONFIG_NAMES = {
    "package.json", "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "bun.lockb",
    "pyproject.toml", "requirements.txt", "requirements-dev.txt", "pipfile", "pipfile.lock",
    "poetry.lock", "setup.py", "setup.cfg", "composer.json", "composer.lock", "cargo.toml",
    "cargo.lock", "go.mod", "go.sum", "pom.xml", "build.gradle", "build.gradle.kts",
    "settings.gradle", "settings.gradle.kts", "dockerfile", "makefile", "cmakelists.txt",
    "tsconfig.json", "jsconfig.json", "vite.config.ts", "vite.config.js", "next.config.js",
    "next.config.mjs", "next.config.ts", "nuxt.config.ts", "tailwind.config.js", "tailwind.config.ts",
    "webpack.config.js", "rollup.config.js", "eslint.config.js", ".eslintrc", ".prettierrc",
    "jest.config.js", "jest.config.ts", "vitest.config.ts", "playwright.config.ts",
    "docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml", ".gitignore",
    "pnpm-workspace.yaml", "lerna.json", "nx.json", "turbo.json", "go.work", "renovate.json",
    ".github-ci.yml", "vercel.json", "netlify.toml", "manifest.json",
}
CONFIG_PREFIXES = ("tsconfig", "vite.config", "next.config", "tailwind.config", "eslint", "prettier",
                   "jest.config", "vitest.config", "playwright.config", "docker-compose", "webpack.config")
CONFIG_SUFFIXES = (".sln", ".csproj", ".uproject", ".gradle", ".xcodeproj", ".xcworkspace")

MAX_READ_BYTES = 512 * 1024       # manifests / README reads
MAX_HASH_BYTES = 2 * 1024 * 1024  # files larger than this are tracked by size+mtime
MAX_HASH_FILES = 3000
MAX_WALK_FILES = 12000
MAX_WALK_DIRS = 8000


def is_sensitive_path(rel_path: str) -> bool:
    """True for .env, private keys, token/password/credential files. Never read or index them."""
    p = rel_path.replace("\\", "/")
    parts = [x for x in p.split("/") if x]
    for part in parts[:-1]:
        if part.lower() in {".ssh", ".aws", ".gnupg", ".azure"}:
            return True
    name = parts[-1].lower() if parts else ""
    if name in SENSITIVE_NAMES or name.startswith(".env.") or name.endswith(".env"):
        return True
    suffix = Path(name).suffix
    if suffix in SENSITIVE_EXTENSIONS:
        return True
    if SENSITIVE_RE.search(name):
        return True
    return False


def is_config_path(rel_path: str) -> bool:
    p = rel_path.replace("\\", "/").lower()
    name = p.rsplit("/", 1)[-1]
    if name in CONFIG_NAMES or name.startswith(CONFIG_PREFIXES) or name.endswith(CONFIG_SUFFIXES):
        return True
    if p.startswith(".github/workflows/") or p.startswith(".github/") and name.endswith((".yml", ".yaml")):
        return True
    if name in {"jenkinsfile", ".gitlab-ci.yml", "azure-pipelines.yml", "bitbucket-pipelines.yml"}:
        return True
    if p.endswith(".github/workflows"):
        return True
    return False


def is_excluded_dir(name: str) -> bool:
    return name.lower() in EXCLUDED_DIRS


def is_sensitive_path_matched(rel_path: str) -> bool:
    return is_sensitive_path(rel_path)


def sha256_file(path: str | os.PathLike, max_bytes: int = MAX_HASH_BYTES) -> tuple[str, int]:
    """Hash a file (bounded by max_bytes). Returns (hash, size). Caller must exclude sensitive files."""
    try:
        st = os.stat(path)
        size = int(st.st_size)
        if size > max_bytes:
            return "", size
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        return h.hexdigest(), size
    except OSError:
        return "", 0


def safe_read_text(path: str | os.PathLike, max_bytes: int = MAX_READ_BYTES) -> str:
    try:
        with open(path, "rb") as fh:
            raw = fh.read(max_bytes + 1)
    except OSError:
        return ""
    if len(raw) > max_bytes:
        raw = raw[:max_bytes]
    for enc in ("utf-8", "utf-8-sig", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def walk_tree(root: str, max_depth: int = 6, max_files: int = MAX_WALK_FILES, max_dirs: int = MAX_WALK_DIRS) -> dict:
    """Walk an authorized project folder without following symlinks.

    Excludes dependency/build/cache directories and sensitive files. Returns files, dirs and truncation flag.
    """
    root_path = Path(root)
    files: list[dict] = []
    dirs: list[str] = []
    truncated = False
    visited = 0

    def rec(cur: Path, rel: str, depth: int) -> None:
        nonlocal truncated, visited
        if depth > max_depth:
            return
        try:
            entries = sorted(os.scandir(cur), key=lambda e: e.name.lower())
        except (OSError, PermissionError):
            return
        for entry in entries:
            if visited >= max_dirs or len(files) >= max_files:
                truncated = True
                return
            name = entry.name
            rel_child = f"{rel}/{name}" if rel else name
            try:
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if is_excluded_dir(name):
                        continue
                    visited += 1
                    dirs.append(rel_child)
                    rec(Path(entry.path), rel_child, depth + 1)
                elif entry.is_file(follow_symlinks=False):
                    if is_sensitive_path(rel_child):
                        continue
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    files.append({
                        "path": rel_child, "size": int(st.st_size), "mtime": float(st.st_mtime),
                        "is_config": is_config_path(rel_child),
                        "ext": Path(name).suffix.lower(),
                    })
            except OSError:
                continue

    rec(root_path, "", 0)
    return {"files": files, "dirs": dirs, "truncated": truncated, "dir_count": visited}


def git_read_only(path: str, args: list[str], timeout: float = 4.0) -> str | None:
    env = dict(os.environ)
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_TERMINAL_PROMPT"] = "0"
    kwargs: dict = {"capture_output": True, "timeout": timeout, "env": env, "cwd": path}
    if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW"):
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    try:
        res = subprocess.run(["git", "-C", path, *args], **kwargs)
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0:
        return None
    return res.stdout.decode("utf-8", "replace").strip()


def git_info(path: str) -> dict:
    """Read-only git metadata. Never writes to the repository (GIT_OPTIONAL_LOCKS=0)."""
    root = Path(path)
    git_marker = root / ".git"
    if not git_marker.exists():
        return {"present": False, "branch": "", "last_commit_at": None, "last_commit_msg": "",
                "dirty_count": None, "commit_count": None}
    info: dict = {"present": True, "branch": "", "last_commit_at": None, "last_commit_msg": "",
                  "dirty_count": None, "commit_count": None}
    branch = git_read_only(path, ["rev-parse", "--abbrev-ref", "HEAD"])
    if branch and branch != "HEAD":
        info["branch"] = branch
    elif (git_marker / "HEAD").is_file():
        head = safe_read_text(git_marker / "HEAD", 512).strip()
        if head.startswith("ref: refs/heads/"):
            info["branch"] = head[len("ref: refs/heads/"):].strip()
        elif branch:
            info["branch"] = branch
    log = git_read_only(path, ["log", "-1", "--format=%cI%x00%s"])
    if log and "\x00" in log:
        when, msg = log.split("\x00", 1)
        info["last_commit_at"] = when.strip() or None
        info["last_commit_msg"] = msg.strip()[:300]
    else:
        # Fallback when git is not installed: last entry in .git/logs/HEAD (read-only)
        logs = git_marker / "logs" / "HEAD"
        if logs.is_file():
            lines = safe_read_text(logs, 256 * 1024).strip().splitlines()
            if lines:
                last = lines[-1]
                m = re.match(r"^[0-9a-f]+ [0-9a-f]+ .*? (\d+) ([+-]\d+)\t(.*)$", last)
                if m:
                    try:
                        ts = datetime.fromtimestamp(int(m.group(1))).astimezone().isoformat(timespec="seconds")
                        info["last_commit_at"] = ts
                    except (ValueError, OSError):
                        pass
                    info["last_commit_msg"] = m.group(3).strip()[:300]
    if not info["last_commit_at"]:
        try:
            info["last_commit_at"] = datetime.fromtimestamp(git_marker.stat().st_mtime).astimezone().isoformat(timespec="seconds")
        except OSError:
            pass
    count = git_read_only(path, ["rev-list", "--count", "HEAD"])
    if count and count.isdigit():
        info["commit_count"] = int(count)
    status = git_read_only(path, ["status", "--porcelain", "--untracked-files=normal"], timeout=5.0)
    if status is not None:
        info["dirty_count"] = len([ln for ln in status.splitlines() if ln.strip()])
    return info


def log_op(action: str, target: str = "", detail: str = "") -> None:
    db.execute(
        "INSERT INTO workspace_logs(action, target, detail, created_at) VALUES (?,?,?,?)",
        (action, target, detail, db.now()),
    )


def is_within(child: str, root: str) -> bool:
    try:
        c = os.path.normcase(os.path.realpath(child))
        r = os.path.normcase(os.path.realpath(root))
        return os.path.commonpath([c, r]) == r
    except (ValueError, OSError):
        return False


def authorized_directories() -> list[dict]:
    return db.query("SELECT * FROM workspace_directories ORDER BY id")


def ensure_authorized(path: str) -> None:
    if not any(is_within(path, d["path"]) for d in authorized_directories()):
        raise PermissionError("A pasta não está dentro de um diretório autorizado.")


def parse_iso_date(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        try:
            return datetime.fromisoformat(value[:10] + "T00:00:00")
        except ValueError:
            return None


def age_days(value: str | None) -> int | None:
    dt = parse_iso_date(value)
    if not dt:
        return None
    try:
        now = datetime.now(dt.tzinfo) if dt.tzinfo else datetime.now()
        return max(0, int((now - dt).total_seconds() // 86400))
    except (ValueError, OverflowError):
        return None
