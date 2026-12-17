"""Workspace Connection: authorized directories, native folder picker, import/ignore/unlink operations."""
from __future__ import annotations

import base64
import os
import re
import shutil
import subprocess
import sys

from .. import db
from . import discovery, events, local_analysis, watcher
from .local_common import authorized_directories, is_within, log_op
from .store import get_setting, set_setting, workspace_id


# ---------------------------------------------------------------------------
# Native directory picker
# ---------------------------------------------------------------------------

_PS_PICKER = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Add-Type -AssemblyName System.Windows.Forms
$owner = New-Object System.Windows.Forms.Form
$owner.TopMost = $true
$owner.StartPosition = 'CenterScreen'
$owner.WindowState = 'Minimized'
$owner.ShowInTaskbar = $false
$owner.Show()
try {
  $dlg = New-Object System.Windows.Forms.FolderBrowserDialog
  $dlg.Description = 'OMNIVIEW - Selecione uma pasta de trabalho (ex.: D:\Projects)'
  $dlg.ShowNewFolderButton = $false
  $res = $dlg.ShowDialog($owner)
  if ($res -eq [System.Windows.Forms.DialogResult]::OK) {
    [Console]::Out.Write($dlg.SelectedPath)
  } else {
    [Console]::Out.Write('__CANCELLED__')
  }
} finally {
  $owner.Close()
  $owner.Dispose()
}
"""


def pick_directory_native() -> dict:
    """Open the operating system folder picker on the local machine. No simulated paths."""
    if os.name == "nt":
        exe = shutil.which("powershell.exe") or shutil.which("powershell") or shutil.which("pwsh")
        if exe:
            encoded = base64.b64encode(_PS_PICKER.encode("utf-16le")).decode("ascii")
            kwargs: dict = {"capture_output": True, "timeout": 600}
            if hasattr(subprocess, "CREATE_NO_WINDOW"):
                # Keep the picker visible (topmost dialog) but hide the console window.
                kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
            try:
                res = subprocess.run([exe, "-NoProfile", "-STA", "-EncodedCommand", encoded], **kwargs)
            except subprocess.TimeoutExpired:
                raise RuntimeError("O seletor de pastas excedeu o tempo limite.")
            except OSError as exc:
                raise RuntimeError(f"Não foi possível abrir o seletor de pastas: {exc}") from exc
            out = (res.stdout or b"").decode("utf-8", "replace").strip()
            err = (res.stderr or b"").decode("utf-8", "replace").strip()
            if res.returncode != 0 and not out:
                raise RuntimeError(f"O seletor de pastas falhou: {err[:300] or 'erro desconhecido'}")
            if not out or out == "__CANCELLED__":
                return {"path": None, "cancelled": True}
            path = out.splitlines()[-1].strip().strip('"')
            if not os.path.isdir(path):
                return {"path": None, "cancelled": True}
            log_op("workspace.pick", path, "Pasta selecionada no seletor nativo")
            return {"path": os.path.realpath(path), "cancelled": False}
    # Non-Windows fallback: Tk native dialog (still a real OS picker)
    try:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        path = filedialog.askdirectory(title="OMNIVIEW - Selecione uma pasta de trabalho", mustexist=True)
        root.destroy()
        if not path:
            return {"path": None, "cancelled": True}
        if not os.path.isdir(path):
            return {"path": None, "cancelled": True}
        log_op("workspace.pick", path, "Pasta selecionada no seletor nativo")
        return {"path": os.path.realpath(path), "cancelled": False}
    except Exception as exc:  # noqa: BLE001 - no display server etc.
        raise RuntimeError(f"Seletor nativo indisponível neste sistema: {exc}") from exc


# ---------------------------------------------------------------------------
# Directory CRUD
# ---------------------------------------------------------------------------

def normalize_directory(raw: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("Indique o caminho de uma pasta.")
    value = raw.strip().strip('"').strip("'")
    value = os.path.expandvars(os.path.expanduser(value))
    if not os.path.isabs(value):
        raise ValueError("O caminho tem de ser absoluto (ex.: D:\\Projects).")
    if not os.path.isdir(value):
        raise ValueError(f"A pasta não existe: {value}")
    return os.path.realpath(value)


def serialize_directory(d: dict) -> dict:
    d = dict(d)
    d["enabled"] = bool(d["enabled"])
    d["exists"] = os.path.isdir(d["path"])
    stats = db.query_one("SELECT COUNT(*) AS total, SUM(CASE WHEN imported_project_id IS NOT NULL THEN 1 ELSE 0 END) AS imported FROM local_projects WHERE directory_id=? AND ignored=0", (d["id"],))
    d["project_count"] = int(stats["total"] or 0) if stats else 0
    d["imported_count"] = int(stats["imported"] or 0) if stats else 0
    d["watching"] = bool(d["enabled"] and d["exists"] and d["path"] in watcher.watching())
    return d


def list_directories() -> list[dict]:
    return [serialize_directory(r) for r in authorized_directories()]


def add_directory(raw: str, label: str = "", enabled: bool = True) -> dict:
    path = normalize_directory(raw)
    existing = db.query_one("SELECT * FROM workspace_directories WHERE path=?", (path,))
    if existing:
        raise ValueError("Esta pasta já está conectada.")
    t = db.now()
    did = db.execute(
        "INSERT INTO workspace_directories(path, label, enabled, created_at) VALUES (?,?,?,?)",
        (path, (label or "").strip()[:120], 1 if enabled else 0, t),
    )
    log_op("workspace.directory_added", path, f"Pasta conectada: {label or path}")
    events.log("workspace.directory_added", "workspace_directory", did, f"Pasta conectada: {path}")
    watcher.sync_all()
    return serialize_directory(db.query_one("SELECT * FROM workspace_directories WHERE id=?", (did,)))  # type: ignore[arg-type]


def update_directory(dir_id: int, data: dict) -> dict:
    row = db.query_one("SELECT * FROM workspace_directories WHERE id=?", (dir_id,))
    if not row:
        raise KeyError("Diretório não encontrado.")
    sets, vals = [], []
    if "enabled" in data and data["enabled"] is not None:
        sets.append("enabled=?")
        vals.append(1 if data["enabled"] else 0)
    if "label" in data and data["label"] is not None:
        sets.append("label=?")
        vals.append(str(data["label"])[:120])
    if sets:
        vals.append(dir_id)
        db.execute(f"UPDATE workspace_directories SET {', '.join(sets)} WHERE id=?", vals)
        if "enabled" in data:
            log_op("workspace.directory_toggled", row["path"], "Monitorização ligada" if data["enabled"] else "Monitorização desligada")
        watcher.sync_all()
    return serialize_directory(db.query_one("SELECT * FROM workspace_directories WHERE id=?", (dir_id,)))  # type: ignore[arg-type]


def remove_directory(dir_id: int) -> dict:
    row = db.query_one("SELECT * FROM workspace_directories WHERE id=?", (dir_id,))
    if not row:
        raise KeyError("Diretório não encontrado.")
    db.execute("DELETE FROM workspace_directories WHERE id=?", (dir_id,))
    log_op("workspace.directory_removed", row["path"], "Pasta desconectada do OMNIVIEW (ficheiros originais não foram alterados)")
    events.log("workspace.directory_removed", "workspace_directory", dir_id, f"Pasta desconectada: {row['path']}")
    watcher.sync_all()
    return {"ok": True, "path": row["path"]}


def scan_directory_safe(dir_id: int) -> dict:
    try:
        return discovery.scan_directory(dir_id)
    except KeyError as exc:
        raise
    except FileNotFoundError as exc:
        raise ValueError(str(exc)) from exc


def onboarding_status() -> dict:
    dirs = list_directories()
    discovered = db.query_one("SELECT COUNT(*) AS n FROM local_projects WHERE ignored=0")["n"]
    imported = db.query_one("SELECT COUNT(*) AS n FROM local_projects WHERE ignored=0 AND imported_project_id IS NOT NULL")["n"]
    done = (get_setting("onboarding_done", "false") or "false") == "true"
    return {
        "onboarding_done": done,
        "needs_onboarding": (not done) and len(dirs) == 0,
        "directories": len(dirs),
        "discovered_projects": discovered,
        "imported_projects": imported,
        "watching": len(watcher.watching()),
    }


def complete_onboarding() -> dict:
    set_setting("onboarding_done", "true")
    log_op("workspace.onboarding_done", "", "Onboarding concluído")
    return onboarding_status()


# ---------------------------------------------------------------------------
# Import / ignore / unlink
# ---------------------------------------------------------------------------

def import_local(ids: list[int], start_analysis: bool = True) -> dict:
    if not ids:
        raise ValueError("Selecione pelo menos um projeto.")
    ids = [int(x) for x in ids[:100]]
    results = []
    imported_ids = []
    wsid = workspace_id()
    for lid in ids:
        row = db.query_one("SELECT * FROM local_projects WHERE id=?", (lid,))
        if not row:
            continue
        existing_pid = row.get("imported_project_id")
        if existing_pid and db.query_one("SELECT id FROM projects WHERE id=?", (existing_pid,)):
            results.append({"local_id": lid, "project_id": existing_pid, "already_imported": True})
            continue
        if not os.path.isdir(row["path"]):
            results.append({"local_id": lid, "error": "A pasta do projeto já não existe."})
            continue
        if not is_within(row["path"], row["path"]):
            continue
        try:
            from .local_common import ensure_authorized
            ensure_authorized(row["path"])
        except PermissionError:
            results.append({"local_id": lid, "error": "Pasta fora dos diretórios autorizados."})
            continue
        t = db.now()
        desc = row.get("description") or row.get("readme_excerpt") or ""
        pid = db.execute(
            """INSERT INTO projects(workspace_id, name, description, category, owners, status, priority, start_date, due_date,
               budget, created_at, updated_at, memory, source_path, source_type, discovered_id)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (wsid, row["name"][:200], desc[:800], row.get("app_type") or "", "[]", "active", "medium", None, None,
             None, t, t, "", row["path"], "local", lid),
        )
        db.execute("INSERT INTO boards(workspace_id, name, project_id, created_at, updated_at) VALUES (?,?,?,?,?)",
                   (wsid, f"{row['name'][:180]} — Canvas", pid, t, t))
        db.execute("UPDATE local_projects SET imported_project_id=?, updated_at=? WHERE id=?", (pid, t, lid))
        events.log("project.imported", "project", pid, f"Projeto local importado: {row['name']} ({row['path']})",
                   {"local_id": lid, "path": row["path"]})
        log_op("project.import", row["path"], f"Importado como projeto #{pid} (referência ao diretório original, sem copiar ficheiros)")
        imported_ids.append(lid)
        res = {"local_id": lid, "project_id": pid, "already_imported": False}
        if start_analysis:
            try:
                an = local_analysis.start_analysis(lid)
                res["analysis"] = {"id": an["id"], "status": an["status"], "stage": an["stage"], "progress": an["progress"]}
            except Exception as exc:  # noqa: BLE001
                res["analysis_error"] = str(exc)
        results.append(res)
    return {"results": results, "imported": len(imported_ids)}


def set_ignored(local_id: int, ignored: bool) -> dict:
    row = db.query_one("SELECT * FROM local_projects WHERE id=?", (local_id,))
    if not row:
        raise KeyError("Projeto local não encontrado.")
    db.execute("UPDATE local_projects SET ignored=?, updated_at=? WHERE id=?", (1 if ignored else 0, db.now(), local_id))
    log_op("project.ignored" if ignored else "project.unignored", row["path"], f"{row['name']}: {'ignorado' if ignored else 'reativado'}")
    return discovery.get_local_project(local_id) or {}


def unlink_local(local_id: int) -> dict:
    """Remove the OMNIVIEW association. NEVER touches files on disk."""
    row = db.query_one("SELECT * FROM local_projects WHERE id=?", (local_id,))
    if not row:
        raise KeyError("Projeto local não encontrado.")
    pid = row.get("imported_project_id")
    removed_project = None
    if pid and db.query_one("SELECT id FROM projects WHERE id=?", (pid,)):
        removed_project = pid
        # Remove only OMNIVIEW records (project, tasks via cascade, boards and their nodes/edges via cascade).
        db.execute("DELETE FROM boards WHERE project_id=?", (pid,))
        db.execute("DELETE FROM projects WHERE id=?", (pid,))
        events.log("project.unlinked", "project", pid, f"Associação removida: {row['name']} (ficheiros originais intactos)")
    db.execute("UPDATE local_projects SET imported_project_id=NULL, updated_at=? WHERE id=?", (db.now(), local_id))
    db.execute("UPDATE project_analyses SET project_id=NULL WHERE local_project_id=?", (local_id,))
    log_op("project.unlink", row["path"], f"Associação removida de {row['name']} (projeto #{pid or '-'}); ficheiros originais não foram alterados")
    return {"ok": True, "removed_project_id": removed_project, "local_id": local_id, "path": row["path"]}


def recent_logs(limit: int = 100) -> list[dict]:
    return db.query("SELECT * FROM workspace_logs ORDER BY id DESC LIMIT ?", (min(limit, 500),))


def safe_watching_for_path(path: str) -> bool:
    return any(is_within(path, d["path"]) and d["enabled"] for d in authorized_directories())
