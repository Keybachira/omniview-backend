"""Knowledge Intelligence: file text extraction, chunking, local embeddings and semantic search.

Vectors are stored as JSON in SQLite (kb_chunks.embedding). Similarity is computed
in Python (cosine), which is fast enough for local note collections. When the
embedding model is unavailable the search falls back to keyword matching and
says so in the response (`mode`).
"""
from __future__ import annotations

import io
import math
import re
import uuid
from datetime import datetime

from .. import db
from . import ollama

FILES_DIR = db.DATA_DIR / "files"
CHUNK_SIZE = 900
CHUNK_OVERLAP = 150
TEXT_EXTENSIONS = {".txt", ".md", ".markdown", ".csv", ".json", ".log", ".py", ".ts", ".tsx", ".js", ".html", ".css", ".xml", ".yaml", ".yml", ".sql"}
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg"}


def extract_text(filename: str, content: bytes) -> tuple[str, bool]:
    """Return (text, extractable). Images return empty text (no OCR)."""
    low = filename.lower()
    ext = "." + low.rsplit(".", 1)[-1] if "." in low else ""
    if ext == ".pdf":
        try:
            from pypdf import PdfReader
            reader = PdfReader(io.BytesIO(content))
            pages = [(p.extract_text() or "") for p in reader.pages]
            text = "\n\n".join(p.strip() for p in pages if p.strip())
            return text, True
        except Exception:  # noqa: BLE001
            return "", False
    if ext in TEXT_EXTENSIONS:
        try:
            return content.decode("utf-8", "replace"), True
        except Exception:  # noqa: BLE001
            return "", False
    if ext in IMAGE_EXTENSIONS:
        return "", False
    # Unknown binary: try UTF-8 once
    try:
        return content.decode("utf-8"), True
    except UnicodeDecodeError:
        return "", False


def save_file(filename: str, content: bytes) -> str:
    FILES_DIR.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", filename)[-80:] or "file"
    stored = f"{uuid.uuid4().hex[:10]}-{safe}"
    (FILES_DIR / stored).write_bytes(content)
    return stored


def chunk_text(text: str, size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP) -> list[str]:
    text = re.sub(r"[ \t]+", " ", text or "").strip()
    if not text:
        return []
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    chunks: list[str] = []
    current = ""
    for para in paragraphs:
        if len(para) > size:
            if current:
                chunks.append(current)
                current = ""
            step = size - overlap
            for i in range(0, len(para), step):
                part = para[i:i + size].strip()
                if part:
                    chunks.append(part)
            continue
        if current and len(current) + 2 + len(para) > size:
            chunks.append(current)
            current = current[-overlap:] + "\n\n" + para if overlap else para
        else:
            current = f"{current}\n\n{para}" if current else para
    if current.strip():
        chunks.append(current.strip())
    return chunks[:400]


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)


async def index_note(note_id: int) -> dict:
    note = db.query_one("SELECT * FROM notes WHERE id=?", (note_id,))
    if not note:
        return {"note_id": note_id, "chunks": 0, "embedded": 0, "error": "note not found"}
    db.execute("DELETE FROM kb_chunks WHERE note_id=?", (note_id,))
    source = f"{note['title']}\n\n{note['content']}".strip()
    chunks = chunk_text(source)
    if not chunks:
        return {"note_id": note_id, "chunks": 0, "embedded": 0, "error": None}
    t = db.now()
    ids = []
    for i, chunk in enumerate(chunks):
        cid = db.execute(
            "INSERT INTO kb_chunks(note_id, chunk_index, content, embedding, model, created_at) VALUES (?,?,?,?,?,?)",
            (note_id, i, chunk, None, "", t),
        )
        ids.append(cid)
    embedded, model_name, error = 0, "", None
    try:
        model_name = await ollama.embed_model_name()
        vectors = await ollama.embed(chunks)
        for cid, vec in zip(ids, vectors):
            db.execute("UPDATE kb_chunks SET embedding=?, model=? WHERE id=?", (db.dumps(vec), model_name, cid))
        embedded = len(vectors)
        db.execute("DELETE FROM kb_chunks WHERE model != ? AND embedding IS NOT NULL AND note_id=?", (model_name, note_id))
    except Exception as exc:  # noqa: BLE001 - keyword fallback stays available
        error = str(exc)
    return {"note_id": note_id, "chunks": len(chunks), "embedded": embedded, "model": model_name, "error": error}


async def index_all() -> dict:
    notes = db.query("SELECT id FROM notes ORDER BY id")
    total_chunks = total_embedded = 0
    errors: list[str] = []
    model_name = await ollama.embed_model_name()
    for n in notes:
        r = await index_note(n["id"])
        total_chunks += r["chunks"]
        total_embedded += r["embedded"]
        if r.get("error"):
            errors.append(r["error"])
    return {"notes": len(notes), "chunks": total_chunks, "embedded": total_embedded,
            "model": model_name, "error": errors[0] if errors else None}


def _keyword_rows(query: str, limit: int) -> list[dict]:
    q = (query or "").strip()
    terms = [t for t in re.findall(r"[\wÀ-ÿ]{3,}", q)][:6]
    if not terms:
        return []
    rows = db.query(
        "SELECT c.id, c.note_id, c.content, c.embedding, n.title, n.kind, n.project_id FROM kb_chunks c JOIN notes n ON n.id=c.note_id"
    )
    note_rows = db.query("SELECT id, title, content, kind, project_id FROM notes")
    scored: dict[int, dict] = {}
    for r in rows:
        hay = f"{r['title']} {r['content']}".lower()
        hits = sum(1 for t in terms if t.lower() in hay)
        if hits:
            scored[r["note_id"]] = {
                "note_id": r["note_id"], "title": r["title"], "kind": r["kind"], "project_id": r["project_id"],
                "snippet": _snippet(r["content"], terms[0]), "content": r["content"],
                "score": round(hits / len(terms), 3),
            }
    # Notes without chunks (not indexed yet) are still searchable
    for n in note_rows:
        if n["id"] in scored:
            continue
        hay = f"{n['title']} {n['content']}".lower()
        hits = sum(1 for t in terms if t.lower() in hay)
        if hits:
            scored[n["id"]] = {
                "note_id": n["id"], "title": n["title"], "kind": n["kind"], "project_id": n["project_id"],
                "snippet": _snippet(n["content"] or n["title"], terms[0]), "content": n["content"],
                "score": round(hits / len(terms), 3),
            }
    return sorted(scored.values(), key=lambda x: -x["score"])[:limit]


def _snippet(text: str, term: str, width: int = 220) -> str:
    text = (text or "").replace("\n", " ").strip()
    pos = text.lower().find(term.lower())
    if pos < 0:
        return text[:width]
    start = max(0, pos - width // 3)
    return ("…" if start > 0 else "") + text[start:start + width] + ("…" if start + width < len(text) else "")


async def semantic_search(query: str, limit: int = 6, project_id: int | None = None) -> dict:
    query = (query or "").strip()
    if not query:
        return {"mode": "none", "results": [], "note": ""}
    rows = db.query(
        "SELECT c.id, c.note_id, c.content, c.embedding, n.title, n.kind, n.project_id FROM kb_chunks c JOIN notes n ON n.id=c.note_id"
    )
    if project_id:
        rows = [r for r in rows if r["project_id"] == project_id]
    embedded = [r for r in rows if r["embedding"]]
    semantic_hits: list[dict] = []
    mode, note = "keyword", ""
    if embedded:
        try:
            qvec = (await ollama.embed([query]))[0]
            for r in embedded:
                vec = db.loads(r["embedding"], [])
                score = _cosine(qvec, vec)
                semantic_hits.append({
                    "note_id": r["note_id"], "title": r["title"], "kind": r["kind"], "project_id": r["project_id"],
                    "snippet": _snippet(r["content"], query.split()[0] if query.split() else ""),
                    "content": r["content"], "score": round(score, 4), "chunk_id": r["id"], "method": "semantic",
                })
            semantic_hits.sort(key=lambda x: -x["score"])
            # keep best chunk per note
            best: dict[int, dict] = {}
            for h in semantic_hits:
                if h["note_id"] not in best:
                    best[h["note_id"]] = h
            semantic_hits = list(best.values())
            mode = "semantic"
        except Exception as exc:  # noqa: BLE001
            note = f"Embeddings indisponíveis ({exc}); usada pesquisa por palavras-chave."
    else:
        note = "Ainda não existem embeddings. Indexe a base de conhecimento para ativar a pesquisa semântica."

    kw = _keyword_rows(query, limit)
    for k in kw:
        k["method"] = "keyword"
    results = semantic_hits[:limit]
    seen = {r["note_id"] for r in results}
    for k in kw:
        if len(results) >= limit:
            break
        if k["note_id"] not in seen:
            results.append(k)
            seen.add(k["note_id"])
    return {"mode": mode if semantic_hits else "keyword", "results": results, "note": note}


async def retrieve_context(query: str, limit: int = 4, project_id: int | None = None, min_score: float = 0.25) -> dict:
    """RAG step: get relevant knowledge chunks to inject in the LLM prompt."""
    res = await semantic_search(query, limit=limit, project_id=project_id)
    picked = []
    for r in res["results"]:
        if r.get("method") == "semantic" and r.get("score", 0) < min_score:
            continue
        picked.append(r)
    if not picked:
        return {"text": "", "sources": []}
    lines = ["CONHECIMENTO RELEVANTE (base de conhecimento local):"]
    sources = []
    for i, r in enumerate(picked, 1):
        lines.append(f"[Fonte {i}] {r['title']} ({r['kind']}):\n{r['content'][:1200]}")
        sources.append({"index": i, "note_id": r["note_id"], "title": r["title"], "kind": r["kind"],
                        "method": r.get("method", "keyword"), "score": r.get("score", 0), "snippet": r.get("snippet", "")})
    return {"text": "\n\n".join(lines), "sources": sources}
