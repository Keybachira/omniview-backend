"""Shared data helpers: serialization, workspace bootstrap, data version."""
from __future__ import annotations

import hashlib
import json

from .. import db


def ensure_workspace() -> int:
    ws = db.query_one("SELECT id FROM workspaces ORDER BY id LIMIT 1")
    if ws:
        return ws["id"]
    wsid = db.execute("INSERT INTO workspaces(name, created_at) VALUES (?,?)", ("My Workspace", db.now()))
    # Default board
    db.execute(
        "INSERT INTO boards(workspace_id, name, project_id, created_at, updated_at) VALUES (?,?,?,?,?)",
        (wsid, "Main Canvas", None, db.now(), db.now()),
    )
    db.execute("INSERT OR IGNORE INTO settings(key, value) VALUES ('ollama_url', 'http://localhost:11434')")
    db.execute("INSERT OR IGNORE INTO settings(key, value) VALUES ('model', 'llama3.2:3b')")
    db.execute("INSERT OR IGNORE INTO settings(key, value) VALUES ('temperature', '0.3')")
    db.execute("INSERT OR IGNORE INTO settings(key, value) VALUES ('num_ctx', '8192')")
    db.execute("INSERT OR IGNORE INTO settings(key, value) VALUES ('monitoring_enabled', 'true')")
    db.execute("INSERT OR IGNORE INTO settings(key, value) VALUES ('embed_model', '')")
    # Default automations (only on a fresh workspace)
    if not db.query_one("SELECT id FROM automations LIMIT 1"):
        t = db.now()
        defaults = [
            ("Tarefas em atraso", "condition", {"condition": "task_overdue"}, "notify",
             {"severity": "critical", "template": "task_overdue"}),
            ("Projeto sem atividade", "condition", {"condition": "project_stalled", "days": 14}, "notify",
             {"severity": "opportunity", "template": "project_stalled"}),
            ("Resumo diário de projetos", "schedule", {"every_minutes": 1440}, "notify",
             {"severity": "info", "template": "daily_summary"}),
        ]
        for name, trig, cfg, act, acfg in defaults:
            db.execute(
                "INSERT INTO automations(name, trigger_type, config, action_type, action_config, enabled, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                (name, trig, db.dumps(cfg), act, db.dumps(acfg), 1, t, t),
            )
    return wsid


def workspace_id() -> int:
    return ensure_workspace()


def row_project(r: dict) -> dict:
    r = dict(r)
    r["owners"] = db.loads(r.get("owners"), [])
    r["budget"] = r["budget"] if r.get("budget") is not None else None
    return r


def row_task(r: dict) -> dict:
    return dict(r)


def board_or_404(board_id: int) -> dict:
    b = db.query_one("SELECT * FROM boards WHERE id=?", (board_id,))
    if not b:
        raise KeyError("board not found")
    return b


def get_board(board_id: int) -> dict:
    board = board_or_404(board_id)
    nodes = db.query("SELECT * FROM canvas_nodes WHERE board_id=? ORDER BY z, id", (board_id,))
    for n in nodes:
        n["data"] = db.loads(n["data"], {})
    edges = db.query("SELECT * FROM canvas_edges WHERE board_id=? ORDER BY id", (board_id,))
    for e in edges:
        e["data"] = db.loads(e["data"], {})
    return {"board": board, "nodes": nodes, "edges": edges}


def data_version() -> str:
    """Hash of mutable project/task state. Used to cache insight runs."""
    rows = db.query(
        "SELECT id, updated_at, status, progress, due_date FROM tasks ORDER BY id"
    ) + db.query("SELECT id, updated_at, status, due_date FROM projects ORDER BY id") + db.query(
        "SELECT id, due_date, status FROM milestones ORDER BY id"
    )
    blob = json.dumps(rows, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


def get_setting(key: str, default: str | None = None) -> str | None:
    row = db.query_one("SELECT value FROM settings WHERE key=?", (key,))
    return row["value"] if row else default


def set_setting(key: str, value: str) -> None:
    db.execute(
        "INSERT INTO settings(key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )
