"""Knowledge Intelligence: file upload, text extraction, embeddings index and semantic search."""
from __future__ import annotations

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse

from .. import db
from ..services import events, ollama, rag
from ..services.store import workspace_id

router = APIRouter(prefix="/api/knowledge", tags=["knowledge"])

MAX_UPLOAD = 25 * 1024 * 1024  # 25 MB


@router.get("/status")
async def knowledge_status():
    notes = db.query_one("SELECT COUNT(*) AS n FROM notes")["n"]
    chunks = db.query_one("SELECT COUNT(*) AS n FROM kb_chunks")["n"]
    embedded = db.query_one("SELECT COUNT(*) AS n FROM kb_chunks WHERE embedding IS NOT NULL")["n"]
    files = db.query_one("SELECT COUNT(*) AS n FROM attachments")["n"]
    model_name = await ollama.embed_model_name()
    return {"notes": notes, "chunks": chunks, "embedded_chunks": embedded, "files": files,
            "embed_model": model_name, "semantic_ready": bool(model_name and embedded > 0)}


@router.post("/upload", status_code=201)
async def upload_file(file: UploadFile = File(...), project_id: int | None = Form(default=None), title: str | None = Form(default=None)):
    filename = (file.filename or "documento").strip()
    content = await file.read()
    if not content:
        raise HTTPException(400, "Ficheiro vazio.")
    if len(content) > MAX_UPLOAD:
        raise HTTPException(413, "Ficheiro demasiado grande (máx. 25 MB).")
    if project_id and not db.query_one("SELECT id FROM projects WHERE id=?", (project_id,)):
        project_id = None
    stored = rag.save_file(filename, content)
    text, extractable = rag.extract_text(filename, content)
    mime = file.content_type or ""
    is_image = mime.startswith("image/")
    kind = "doc"
    note_title = (title or filename).strip()[:200]
    if is_image:
        body = f"![{filename}](/api/knowledge/files/{{attachment_id}})\n\nImagem importada ({filename}). Sem extração de texto (OCR não disponível)."
    elif extractable and text.strip():
        body = text[:120000]
    elif extractable:
        body = f"Ficheiro importado ({filename}) sem texto extraído."
    else:
        body = f"Ficheiro importado ({filename}). Não foi possível extrair texto deste formato."
    t = db.now()
    nid = db.execute(
        "INSERT INTO notes(workspace_id, project_id, title, content, kind, url, tags, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (workspace_id(), project_id, note_title, body, kind, "", db.dumps(["upload", filename.rsplit(".", 1)[-1].lower()]), t, t),
    )
    aid = db.execute(
        "INSERT INTO attachments(note_id, filename, stored_name, mime, size, created_at) VALUES (?,?,?,?,?,?)",
        (nid, filename, stored, mime, len(content), t),
    )
    db.execute("UPDATE notes SET content=? WHERE id=?", (body.replace("{attachment_id}", str(aid)), nid))
    events.log("knowledge.uploaded", "note", nid, f"Ficheiro importado: {filename} ({len(content)} bytes)", {"attachment_id": aid})
    indexed = {"chunks": 0, "embedded": 0, "error": None}
    if body and "Sem extração" not in body[:80] and not is_image:
        indexed = await rag.index_note(nid)
    note = db.query_one("SELECT * FROM notes WHERE id=?", (nid,))
    note["tags"] = db.loads(note["tags"], [])
    att = db.query_one("SELECT * FROM attachments WHERE id=?", (aid,))
    return {"note": note, "attachment": att, "text_extracted": bool(text.strip()) and not is_image, "indexed": indexed}


@router.get("/files")
def list_files():
    return db.query("SELECT a.*, n.title AS note_title FROM attachments a JOIN notes n ON n.id=a.note_id ORDER BY a.id DESC")


@router.get("/files/{aid}/download")
def download_file(aid: int):
    att = db.query_one("SELECT * FROM attachments WHERE id=?", (aid,))
    if not att:
        raise HTTPException(404, "File not found")
    path = rag.FILES_DIR / att["stored_name"]
    if not path.is_file():
        raise HTTPException(404, "Stored file not found")
    return FileResponse(path, media_type=att["mime"] or "application/octet-stream", filename=att["filename"])


@router.post("/reindex")
async def reindex(project_id: int | None = None):
    if project_id:
        notes = db.query("SELECT id FROM notes WHERE project_id=?", (project_id,))
        total = {"notes": 0, "chunks": 0, "embedded": 0, "error": None, "model": await ollama.embed_model_name()}
        for n in notes:
            r = await rag.index_note(n["id"])
            total["notes"] += 1
            total["chunks"] += r["chunks"]
            total["embedded"] += r["embedded"]
            if r.get("error"):
                total["error"] = r["error"]
        res = total
    else:
        res = await rag.index_all()
    events.log("knowledge.reindexed", "knowledge", "", f"Indexação: {res['notes']} nota(s), {res['chunks']} chunk(s), {res['embedded']} embedding(s)")
    return res


@router.get("/search")
async def search(q: str, project_id: int | None = None, limit: int = 6):
    return await rag.semantic_search(q, limit=min(limit, 20), project_id=project_id)


@router.post("/notes/{nid}/index")
async def index_single_note(nid: int):
    if not db.query_one("SELECT id FROM notes WHERE id=?", (nid,)):
        raise HTTPException(404, "Note not found")
    return await rag.index_note(nid)
