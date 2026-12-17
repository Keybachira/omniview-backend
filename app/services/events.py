"""Audit/event log helper.

Every mutation writes an event so later analyses can explain what changed.
"""
from __future__ import annotations

from .. import db


def log(type_: str, entity: str = "", entity_id: object = "", message: str = "", data: dict | None = None) -> None:
    db.execute(
        "INSERT INTO events(type, entity, entity_id, message, data, created_at) VALUES (?,?,?,?,?,?)",
        (type_, entity, str(entity_id), message, db.dumps(data or {}), db.now()),
    )


def recent(limit: int = 100, entity: str | None = None) -> list[dict]:
    if entity:
        rows = db.query("SELECT * FROM events WHERE entity=? ORDER BY id DESC LIMIT ?", (entity, limit))
    else:
        rows = db.query("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,))
    for r in rows:
        r["data"] = db.loads(r["data"], {})
    return rows
