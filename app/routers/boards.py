"""Boards and canvas element persistence (autosave per element)."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException

from .. import db
from ..schemas import BoardIn, BoardSync, EdgeIn, NodeIn
from ..services import events
from ..services.store import get_board, workspace_id

router = APIRouter(prefix="/api", tags=["canvas"])


@router.get("/boards")
def list_boards():
    return db.query("SELECT * FROM boards ORDER BY id")


@router.post("/boards", status_code=201)
def create_board(body: BoardIn):
    t = db.now()
    bid = db.execute("INSERT INTO boards(workspace_id, name, project_id, created_at, updated_at) VALUES (?,?,?,?,?)",
                     (workspace_id(), body.name, body.project_id, t, t))
    events.log("board.created", "board", bid, f"Board created: {body.name}")
    return db.query_one("SELECT * FROM boards WHERE id=?", (bid,))


@router.delete("/boards/{bid}")
def delete_board(bid: int):
    if not db.query_one("SELECT id FROM boards WHERE id=?", (bid,)):
        raise HTTPException(404, "Board not found")
    db.execute("DELETE FROM boards WHERE id=?", (bid,))
    return {"ok": True}


@router.get("/boards/{bid}")
def read_board(bid: int):
    try:
        return get_board(bid)
    except KeyError:
        raise HTTPException(404, "Board not found")


@router.put("/boards/{bid}/nodes/{nid}")
def upsert_node(bid: int, nid: str, body: NodeIn):
    if not db.query_one("SELECT id FROM boards WHERE id=?", (bid,)):
        raise HTTPException(404, "Board not found")
    body.id = nid
    body.board_id = bid
    db.execute(
        """INSERT INTO canvas_nodes(id, board_id, type, x, y, width, height, data, z, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(id) DO UPDATE SET type=excluded.type, x=excluded.x, y=excluded.y, width=excluded.width,
             height=excluded.height, data=excluded.data, z=excluded.z, updated_at=excluded.updated_at""",
        (nid, bid, body.type, body.x, body.y, body.width, body.height, db.dumps(body.data), body.z, db.now()),
    )
    db.execute("UPDATE boards SET updated_at=? WHERE id=?", (db.now(), bid))
    return {"ok": True}


@router.delete("/boards/{bid}/nodes/{nid}")
def delete_node(bid: int, nid: str):
    db.execute("DELETE FROM canvas_nodes WHERE id=? AND board_id=?", (nid, bid))
    db.execute("DELETE FROM canvas_edges WHERE board_id=? AND (source=? OR target=?)", (bid, nid, nid))
    db.execute("UPDATE boards SET updated_at=? WHERE id=?", (db.now(), bid))
    return {"ok": True}


@router.put("/boards/{bid}/edges/{eid}")
def upsert_edge(bid: int, eid: str, body: EdgeIn):
    if not db.query_one("SELECT id FROM boards WHERE id=?", (bid,)):
        raise HTTPException(404, "Board not found")
    body.id = eid
    body.board_id = bid
    db.execute(
        """INSERT INTO canvas_edges(id, board_id, source, target, label, data, updated_at)
           VALUES (?,?,?,?,?,?,?)
           ON CONFLICT(id) DO UPDATE SET source=excluded.source, target=excluded.target, label=excluded.label,
             data=excluded.data, updated_at=excluded.updated_at""",
        (eid, bid, body.source, body.target, body.label, db.dumps(body.data), db.now()),
    )
    db.execute("UPDATE boards SET updated_at=? WHERE id=?", (db.now(), bid))
    return {"ok": True}


@router.delete("/boards/{bid}/edges/{eid}")
def delete_edge(bid: int, eid: str):
    db.execute("DELETE FROM canvas_edges WHERE id=? AND board_id=?", (eid, bid))
    db.execute("UPDATE boards SET updated_at=? WHERE id=?", (db.now(), bid))
    return {"ok": True}


@router.put("/boards/{bid}/sync")
def sync_board(bid: int, body: BoardSync):
    """Replace the whole board. Used for undo/redo restore and approved AI operations."""
    if not db.query_one("SELECT id FROM boards WHERE id=?", (bid,)):
        raise HTTPException(404, "Board not found")
    t = db.now()
    with db.tx() as conn:
        conn.execute("DELETE FROM canvas_edges WHERE board_id=?", (bid,))
        conn.execute("DELETE FROM canvas_nodes WHERE board_id=?", (bid,))
        for n in body.nodes:
            conn.execute(
                "INSERT INTO canvas_nodes(id, board_id, type, x, y, width, height, data, z, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (n.id, bid, n.type, n.x, n.y, n.width, n.height, db.dumps(n.data), n.z, t),
            )
        for e in body.edges:
            if e.source and e.target:
                conn.execute(
                    "INSERT INTO canvas_edges(id, board_id, source, target, label, data, updated_at) VALUES (?,?,?,?,?,?,?)",
                    (e.id, bid, e.source, e.target, e.label, db.dumps(e.data), t),
                )
        conn.execute("UPDATE boards SET updated_at=? WHERE id=?", (t, bid))
    events.log("board.synced", "board", bid, f"Canvas saved: {len(body.nodes)} elements, {len(body.edges)} connections")
    return {"ok": True}


# --- Diagram export / import (Sprint 2) ---
@router.get("/boards/{bid}/export")
def export_board(bid: int):
    try:
        data = get_board(bid)
    except KeyError:
        raise HTTPException(404, "Board not found")
    return {
        "format": "omniview-board",
        "version": 1,
        "name": data["board"]["name"],
        "exported_at": db.now(),
        "nodes": [{"id": n["id"], "type": n["type"], "x": n["x"], "y": n["y"], "width": n["width"],
                   "height": n["height"], "data": n["data"], "z": n["z"]} for n in data["nodes"]],
        "edges": [{"id": e["id"], "source": e["source"], "target": e["target"], "label": e["label"], "data": e["data"] or {}}
                  for e in data["edges"]],
    }


@router.post("/boards/import", status_code=201)
def import_board(payload: dict):
    """Create a NEW board from an exported diagram. Node/edge ids are remapped to avoid collisions."""
    if payload.get("format") != "omniview-board":
        raise HTTPException(400, "Formato inválido (esperado omniview-board).")
    raw_nodes = payload.get("nodes") or []
    raw_edges = payload.get("edges") or []
    if not isinstance(raw_nodes, list) or not isinstance(raw_edges, list) or len(raw_nodes) > 5000:
        raise HTTPException(400, "Diagrama inválido.")
    name = str(payload.get("name") or "Diagrama importado")[:200]
    t = db.now()
    bid = db.execute("INSERT INTO boards(workspace_id, name, project_id, created_at, updated_at) VALUES (?,?,?,?,?)",
                     (workspace_id(), name, None, t, t))
    id_map: dict[str, str] = {}
    with db.tx() as conn:
        for i, n in enumerate(raw_nodes):
            if not isinstance(n, dict) or not n.get("id") or not n.get("type"):
                continue
            new_id = f"n-imp{i:04d}{t[-6:].replace(':', '').replace('-', '')}"
            id_map[str(n["id"])] = new_id
            conn.execute(
                "INSERT INTO canvas_nodes(id, board_id, type, x, y, width, height, data, z, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (new_id, bid, str(n["type"])[:40], float(n.get("x", 0)), float(n.get("y", 0)),
                 float(n.get("width", 240)), float(n.get("height", 140)), db.dumps(n.get("data") or {}),
                 int(n.get("z", 1)), t),
            )
        for i, e in enumerate(raw_edges):
            if not isinstance(e, dict):
                continue
            src, dst = id_map.get(str(e.get("source"))), id_map.get(str(e.get("target")))
            if not src or not dst:
                continue
            conn.execute(
                "INSERT INTO canvas_edges(id, board_id, source, target, label, data, updated_at) VALUES (?,?,?,?,?,?,?)",
                (f"e-imp{i:04d}{t[-6:].replace(':', '').replace('-', '')}", bid, src, dst, str(e.get("label") or ""),
                 db.dumps(e.get("data") or {}), t),
            )
    events.log("board.imported", "board", bid, f"Diagrama importado: {name} ({len(id_map)} elementos)")
    return {"board": db.query_one("SELECT * FROM boards WHERE id=?", (bid,)), "imported_nodes": len(id_map), "imported_edges": len(raw_edges)}
