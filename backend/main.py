"""
MemoryMesh — Unified FastAPI REST & SSE Backend (main.py)

Strictly implements Sections 3.2, 3.3, 5.1, 5.2, 5.3, and 6 of the specification:
1. Startup lifecycle:
   - Initializes SQLite WAL schema (`db.init_db`).
   - Probes `http://127.0.0.1:11434/api/tags`; if unreachable, launches `ollama serve`
     as a detached, windowless Windows process (`CREATE_NO_WINDOW | DETACHED_PROCESS`)
     and polls until ready.
2. REST Endpoints (Section 6):
   - `POST /notebooks` -> 201 Created
   - `GET /notebooks/{id}/sources` -> 200 OK (with lifecycle badges & conflict summaries)
   - `POST /notebooks/{id}/sources/upload` -> 202 Accepted (multipart file drop)
   - `POST /notebooks/{id}/sources/link` -> 202 Accepted (Web URL or YouTube link)
   - `PATCH /sources/{id}/toggle` -> 200 OK (toggle `is_active`)
   - `DELETE /sources/{id}` -> 204 No Content (cancel + SQLite/vec_chunks/file purge)
3. Conflict-Aware SSE Q&A (`POST /notebooks/{id}/chat/stream`):
   - Embeds query (`nomic-embed-text`) & searches `vec_chunks` scoped to `notebook_id`
     and `sources.is_active = 1` (`top_k = 5`).
   - Enriches passages with `ACTIVE`, `SUPERSEDED`, and `CONFLICTED` claim metadata.
   - Streams `token`, `cards`, and `done` SSE events while monitoring
     `await request.is_disconnected()` for immediate cancellation.
   - Logs per-query stage timings (`embed_query`, `vec_search`, `conflict_lookup`,
     `ttft`, `total_generation`).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncGenerator, Optional

import httpx
from fastapi import (
    BackgroundTasks,
    FastAPI,
    File,
    Form,
    HTTPException,
    Request,
    UploadFile,
    status,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, Field
# from db import delete_notebook_cascade

from db import (
    DEFAULT_DB_PATH,
    create_notebook,
    create_source,
    db_session,
    delete_notebook_cascade,
    delete_source_cascade,
    init_db,
    search_similar_chunks,
    utc_now_iso,
)
from ingest import (
    CHAT_MODEL,
    OLLAMA_BASE_URL,
    embed_texts_batch,
    process_source_ingestion,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("memorymesh.api")

STORAGE_ROOT = Path("./storage")
ALLOWED_UPLOAD_EXTENSIONS = {
    ".pdf": "pdf",
    ".pptx": "pptx",
    ".csv": "csv",
    ".txt": "text",
    ".md": "text",
}


# ---------------------------------------------------------------------------
# Pydantic Request/Response Models
# ---------------------------------------------------------------------------


class CreateNotebookRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)


class UpdateNotebookRequest(BaseModel):
    title: Optional[str] = Field(default=None, min_length=1, max_length=200)
    is_pinned: Optional[bool] = None


class AutoTitleRequest(BaseModel):
    first_prompt: str = Field(..., min_length=1)


class IngestLinkRequest(BaseModel):
    url: str = Field(..., min_length=5)
    title: Optional[str] = None
    doc_date: Optional[str] = None


class ToggleSourceRequest(BaseModel):
    is_active: Optional[bool] = None


class ChatStreamRequest(BaseModel):
    prompt: str = Field(..., min_length=1)
    top_k: int = Field(default=5, ge=1, le=10)


# ---------------------------------------------------------------------------
# Ollama Background Auto-Launch (Section 3.3)
# ---------------------------------------------------------------------------


async def _is_ollama_reachable(client: httpx.AsyncClient) -> bool:
    try:
        resp = await client.get(f"{OLLAMA_BASE_URL}/api/tags", timeout=2.0)
        return resp.status_code == 200
    except Exception:
        return False


def _find_ollama_app_or_cli() -> tuple[Optional[str], bool]:
    """
    Prefer Windows GUI tray binary `ollama app.exe` (zero console windows via os.startfile).
    Fallback to `ollama.exe` CLI path. Returns (path, is_gui_app).
    """
    local_app_data = os.environ.get("LOCALAPPDATA", "")
    if local_app_data:
        base_dir = Path(local_app_data) / "Programs" / "Ollama"
        gui_app = base_dir / "ollama app.exe"
        if gui_app.exists():
            return str(gui_app), True
        cli_exe = base_dir / "ollama.exe"
        if cli_exe.exists():
            return str(cli_exe), False

    found_cli = shutil.which("ollama")
    if found_cli:
        sibling_gui = Path(found_cli).parent / "ollama app.exe"
        if sibling_gui.exists():
            return str(sibling_gui), True
        return found_cli, False

    return None, False


async def ensure_ollama_running(max_wait_seconds: float = 20.0) -> None:
    """
    Probe `http://127.0.0.1:11434/api/tags`. If unreachable, launch `ollama app.exe`
    via Windows Shell (`os.startfile`) so zero CMD windows flash.
    """
    async with httpx.AsyncClient() as client:
        if await _is_ollama_reachable(client):
            logger.info("Ollama inference server reachable at %s", OLLAMA_BASE_URL)
            return

        target_path, is_gui_app = _find_ollama_app_or_cli()
        if not target_path:
            logger.warning("Ollama installation not found. Start Ollama manually.")
            return

        logger.info("Launching Ollama background daemon (%s)...", target_path)
        try:
            if sys.platform == "win32" and is_gui_app:
                os.startfile(target_path)
            else:
                # Never combine CREATE_NO_WINDOW with DETACHED_PROCESS on Windows
                subprocess.Popen(
                    [target_path, "serve"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    stdin=subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
                )
        except Exception as exc:
            logger.warning("Failed to auto-launch Ollama: %s", exc)
            return

        deadline = time.perf_counter() + max_wait_seconds
        while time.perf_counter() < deadline:
            await asyncio.sleep(0.5)
            if await _is_ollama_reachable(client):
                logger.info("Ollama server started and ready.")
                return

        logger.warning("Timed out waiting for Ollama HTTP API after %.1fs.", max_wait_seconds)


@asynccontextmanager
async def lifespan(app: FastAPI):
    STORAGE_ROOT.mkdir(parents=True, exist_ok=True)
    init_db(DEFAULT_DB_PATH)
    with db_session(DEFAULT_DB_PATH) as conn:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(notebooks)").fetchall()}
        if "is_pinned" not in cols:
            conn.execute("ALTER TABLE notebooks ADD COLUMN is_pinned INTEGER NOT NULL DEFAULT 0;")
    logger.info("SQLite WAL + sqlite-vec database initialized at %s", DEFAULT_DB_PATH)
    await ensure_ollama_running()
    yield


app = FastAPI(
    title="MemoryMesh Local Backend",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _sanitize_filename(filename: str) -> str:
    safe = Path(filename).name
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", safe).strip("._")
    return safe or "upload.bin"


def _detect_link_type(url: str) -> str:
    lower = url.lower()
    if "youtube.com/" in lower or "youtu.be/" in lower:
        return "youtube"
    return "url"


def _assert_notebook_exists(conn, notebook_id: str) -> None:
    row = conn.execute("SELECT id FROM notebooks WHERE id = ?", (notebook_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail=f"Notebook '{notebook_id}' not found.")


def _compute_source_badge(
    status_val: str,
    conflict_count: int,
    superseded_count: int,
    rejected_count: int,
    active_count: int,
) -> str:
    """
    Derive UI lifecycle badge:
    LATEST, CONFLICT, SUPERSEDED, REJECTED, PROCESSING, FAILED, QUEUED, CANCELLED
    """
    if status_val in ("QUEUED", "PROCESSING", "FAILED", "CANCELLED"):
        return status_val
    if conflict_count > 0:
        return "CONFLICT"
    if rejected_count > 0 and active_count == 0:
        return "REJECTED"
    if superseded_count > 0 and active_count == 0:
        return "SUPERSEDED"
    return "LATEST"


# ---------------------------------------------------------------------------
# Section 6 REST Endpoints
# ---------------------------------------------------------------------------


@app.post("/notebooks", status_code=status.HTTP_201_CREATED)
def api_create_notebook(payload: CreateNotebookRequest) -> dict[str, Any]:
    """Create a new workspace notebook."""
    with db_session(DEFAULT_DB_PATH) as conn:
        return create_notebook(conn, title=payload.title.strip())


@app.get("/notebooks")
def api_list_notebooks() -> list[dict[str, Any]]:
    """List notebooks ordered by pinned status first, then most recently updated."""
    with db_session(DEFAULT_DB_PATH) as conn:
        rows = conn.execute(
            """
            SELECT id, title, COALESCE(is_pinned, 0) AS is_pinned, created_at, updated_at
            FROM notebooks
            ORDER BY COALESCE(is_pinned, 0) DESC, updated_at DESC
            """
        ).fetchall()
        return [dict(r) for r in rows]


@app.patch("/notebooks/{notebook_id}")
def api_update_notebook(notebook_id: str, payload: UpdateNotebookRequest) -> dict[str, Any]:
    """Rename a chat or toggle its pinned state."""
    with db_session(DEFAULT_DB_PATH) as conn:
        _assert_notebook_exists(conn, notebook_id)
        now = utc_now_iso()
        if payload.title is not None:
            conn.execute(
                "UPDATE notebooks SET title = ?, updated_at = ? WHERE id = ?",
                (payload.title.strip(), now, notebook_id),
            )
        if payload.is_pinned is not None:
            conn.execute(
                "UPDATE notebooks SET is_pinned = ?, updated_at = ? WHERE id = ?",
                (1 if payload.is_pinned else 0, now, notebook_id),
            )
        row = conn.execute(
            """
            SELECT id, title, COALESCE(is_pinned, 0) AS is_pinned, created_at, updated_at
            FROM notebooks WHERE id = ?
            """,
            (notebook_id,),
        ).fetchone()
        return dict(row)


@app.delete("/notebooks/{notebook_id}", status_code=status.HTTP_204_NO_CONTENT)
def api_delete_notebook(notebook_id: str) -> Response:
    """Purge a notebook's database rows, vectors, and stored files."""
    with db_session(DEFAULT_DB_PATH) as conn:
        _assert_notebook_exists(conn, notebook_id)
        file_paths = delete_notebook_cascade(conn, notebook_id)

    for file_path in file_paths:
        try:
            path = Path(file_path)
            if path.exists():
                path.unlink()
        except OSError as exc:
            logger.warning("Failed to delete physical file %s: %s", file_path, exc)

    notebook_dir = STORAGE_ROOT / notebook_id
    try:
        if notebook_dir.exists():
            shutil.rmtree(notebook_dir)
    except OSError as exc:
        logger.warning("Failed to delete notebook storage directory %s: %s", notebook_dir, exc)

    return Response(status_code=status.HTTP_204_NO_CONTENT)


@app.post("/notebooks/{notebook_id}/auto-title")
async def api_auto_title_notebook(
    notebook_id: str,
    payload: AutoTitleRequest,
) -> dict[str, Any]:
    """Generate a short title from the user's first question."""
    with db_session(DEFAULT_DB_PATH) as conn:
        _assert_notebook_exists(conn, notebook_id)

    first_prompt = payload.first_prompt.strip()
    prompt = (
        "Summarize the user's first question into a clean, single short chat title "
        "(maximum 7 words, no quotes, no trailing period).\n\n"
        f"Question: {first_prompt}"
    )

    generated_title = first_prompt[:48]
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(
                f"{OLLAMA_BASE_URL}/api/chat",
                json={
                    "model": CHAT_MODEL,
                    "stream": False,
                    "keep_alive": "30m",
                    "options": {"temperature": 0.2, "num_predict": 24},
                    "messages": [{"role": "user", "content": prompt}],
                },
            )
            resp.raise_for_status()
            response_body = resp.json()
            message = response_body.get("message") if isinstance(response_body, dict) else None
            content = message.get("content") if isinstance(message, dict) else None
            raw = content.strip().strip("\"'") if isinstance(content, str) else ""
            first_line = raw.splitlines()[0].strip() if raw else ""
            if first_line:
                generated_title = first_line[:60]
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Failed to generate notebook title with Ollama: %s", exc)

    with db_session(DEFAULT_DB_PATH) as conn:
        _assert_notebook_exists(conn, notebook_id)
        conn.execute(
            "UPDATE notebooks SET title = ?, updated_at = ? WHERE id = ?",
            (generated_title, utc_now_iso(), notebook_id),
        )
        row = conn.execute(
            """
            SELECT id, title, COALESCE(is_pinned, 0) AS is_pinned, created_at, updated_at
            FROM notebooks WHERE id = ?
            """,
            (notebook_id,),
        ).fetchone()
        return dict(row)


@app.get("/notebooks/{notebook_id}/messages")
def api_list_messages(notebook_id: str) -> list[dict[str, Any]]:
    """Return persisted user & assistant turns for a notebook when switching chats."""
    with db_session(DEFAULT_DB_PATH) as conn:
        _assert_notebook_exists(conn, notebook_id)
        rows = conn.execute(
            """
            SELECT id, role, content, status, citations_json, created_at
            FROM chat_messages
            WHERE notebook_id = ?
            ORDER BY created_at ASC
            """,
            (notebook_id,),
        ).fetchall()
        return [dict(r) for r in rows]

@app.get("/notebooks/{notebook_id}/sources")
def api_list_sources(notebook_id: str) -> list[dict[str, Any]]:
    """
    List sources, statuses, chunk counts, and conflict/supersession/rejection badges
    for the left WinUI 3 Sources panel.
    """
    with db_session(DEFAULT_DB_PATH) as conn:
        _assert_notebook_exists(conn, notebook_id)
        rows = conn.execute(
            """
            SELECT
                s.id,
                s.notebook_id,
                s.title,
                s.source_type,
                s.file_path,
                s.source_url,
                s.doc_date,
                s.status,
                s.error_message,
                s.is_active,
                s.created_at,
                s.updated_at,
                (SELECT COUNT(*) FROM chunks c WHERE c.source_id = s.id) AS chunk_count,
                (SELECT COUNT(*) FROM claims cl WHERE cl.source_id = s.id AND cl.status = 'CONFLICTED') AS conflict_count,
                (SELECT COUNT(*) FROM claims cl WHERE cl.source_id = s.id AND cl.status = 'SUPERSEDED') AS superseded_count,
                (SELECT COUNT(*) FROM claims cl WHERE cl.source_id = s.id AND cl.status = 'REJECTED') AS rejected_count,
                (SELECT COUNT(*) FROM claims cl WHERE cl.source_id = s.id AND cl.status = 'ACTIVE') AS active_claim_count
            FROM sources s
            WHERE s.notebook_id = ?
            ORDER BY s.created_at DESC
            """,
            (notebook_id,),
        ).fetchall()

        results: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            item["badge"] = _compute_source_badge(
                status_val=item["status"],
                conflict_count=item["conflict_count"],
                superseded_count=item["superseded_count"],
                rejected_count=item["rejected_count"],
                active_count=item["active_claim_count"],
            )
            results.append(item)
        return results

@app.get("/notebooks/{notebook_id}/graph")
def api_get_memory_graph(notebook_id: str) -> dict[str, Any]:
    """Return claim nodes and human-readable pairwise relation edges for the Memory Graph view."""
    with db_session(DEFAULT_DB_PATH) as conn:
        _assert_notebook_exists(conn, notebook_id)
        nodes = [
            dict(r)
            for r in conn.execute(
                """
                SELECT cl.id, cl.topic_key, cl.claim_text, cl.effective_date,
                       cl.status, cl.confidence, s.title AS source_title
                FROM claims cl
                JOIN sources s ON s.id = cl.source_id
                WHERE cl.notebook_id = ?
                ORDER BY cl.topic_key, cl.created_at ASC
                """,
                (notebook_id,),
            ).fetchall()
        ]
        edges = [
            dict(r)
            for r in conn.execute(
                """
                SELECT
                    cc.id,
                    cc.claim_a_id,
                    cc.claim_b_id,
                    cc.relation_type,
                    cc.reason,
                    cc.resolved,
                    ca.topic_key,
                    ca.claim_text AS claim_a_text,
                    sa.title AS source_a_title,
                    cb.claim_text AS claim_b_text,
                    sb.title AS source_b_title
                FROM claim_conflicts cc
                JOIN claims ca ON ca.id = cc.claim_a_id
                JOIN sources sa ON sa.id = ca.source_id
                JOIN claims cb ON cb.id = cc.claim_b_id
                JOIN sources sb ON sb.id = cb.source_id
                WHERE cc.notebook_id = ?
                ORDER BY cc.created_at ASC
                """,
                (notebook_id,),
            ).fetchall()
        ]
        return {"nodes": nodes, "edges": edges}

@app.post("/notebooks/{notebook_id}/sources/upload", status_code=status.HTTP_202_ACCEPTED)
async def api_upload_source(
    notebook_id: str,
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    doc_date: Optional[str] = Form(default=None),
) -> dict[str, Any]:
    """
    Multipart file upload from WinUI 3 drag-and-drop:
    Saves raw file to `./storage/{notebook_id}/{source_id}_{filename}`,
    inserts a QUEUED `sources` row, schedules background worker, returns 202 Accepted.
    """
    if not file.filename:
        raise HTTPException(status_code=400, detail="Uploaded file must have a filename.")

    ext = Path(file.filename).suffix.lower()
    source_type = ALLOWED_UPLOAD_EXTENSIONS.get(ext)
    if not source_type:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file extension '{ext}'. Allowed: {sorted(ALLOWED_UPLOAD_EXTENSIONS.keys())}",
        )

    source_id = str(uuid.uuid4())
    safe_name = _sanitize_filename(file.filename)
    notebook_dir = STORAGE_ROOT / notebook_id
    notebook_dir.mkdir(parents=True, exist_ok=True)
    dest_path = notebook_dir / f"{source_id}_{safe_name}"

    raw_bytes = await file.read()
    dest_path.write_bytes(raw_bytes)

    with db_session(DEFAULT_DB_PATH) as conn:
        _assert_notebook_exists(conn, notebook_id)
        src = create_source(
            conn=conn,
            notebook_id=notebook_id,
            title=Path(file.filename).name,
            source_type=source_type,
            file_path=str(dest_path),
            doc_date=doc_date,
            source_id=source_id,
        )

    background_tasks.add_task(process_source_ingestion, source_id, DEFAULT_DB_PATH)
    return {"source_id": src["id"], "status": "QUEUED", "source": src}


@app.post("/notebooks/{notebook_id}/sources/link", status_code=status.HTTP_202_ACCEPTED)
def api_ingest_link(
    notebook_id: str,
    payload: IngestLinkRequest,
    background_tasks: BackgroundTasks,
) -> dict[str, Any]:
    """Ingest a Web URL (`url`) or YouTube video link (`youtube`)."""
    clean_url = payload.url.strip()
    source_type = _detect_link_type(clean_url)
    title = (payload.title or clean_url).strip()

    with db_session(DEFAULT_DB_PATH) as conn:
        _assert_notebook_exists(conn, notebook_id)
        src = create_source(
            conn=conn,
            notebook_id=notebook_id,
            title=title,
            source_type=source_type,
            source_url=clean_url,
            doc_date=payload.doc_date,
        )

    background_tasks.add_task(process_source_ingestion, src["id"], DEFAULT_DB_PATH)
    return {"source_id": src["id"], "status": "QUEUED", "source": src}


@app.patch("/sources/{source_id}/toggle")
def api_toggle_source(
    source_id: str,
    payload: Optional[ToggleSourceRequest] = None,
) -> dict[str, Any]:
    """Toggle `is_active` (0 or 1) to include/exclude a source from Q&A RAG scope."""
    with db_session(DEFAULT_DB_PATH) as conn:
        row = conn.execute(
            "SELECT id, is_active FROM sources WHERE id = ?",
            (source_id,),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail=f"Source '{source_id}' not found.")

        if payload is not None and payload.is_active is not None:
            new_val = 1 if payload.is_active else 0
        else:
            new_val = 0 if int(row["is_active"]) == 1 else 1

        conn.execute(
            "UPDATE sources SET is_active = ?, updated_at = ? WHERE id = ?",
            (new_val, utc_now_iso(), source_id),
        )
        return {"id": source_id, "is_active": new_val}


@app.delete("/sources/{source_id}", status_code=status.HTTP_204_NO_CONTENT)
def api_delete_source(source_id: str) -> Response:
    """
    Cancel active ingestion, purge SQLite rows + `vec_chunks` vectors + heal orphaned
    conflicts in one transaction, then remove the physical file from `./storage/`.
    """
    with db_session(DEFAULT_DB_PATH) as conn:
        row = conn.execute("SELECT id FROM sources WHERE id = ?", (source_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail=f"Source '{source_id}' not found.")

        file_path = delete_source_cascade(conn, source_id)

    if file_path:
        try:
            p = Path(file_path)
            if p.exists():
                p.unlink()
        except OSError as exc:
            logger.warning("Failed to delete physical file %s: %s", file_path, exc)

    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---------------------------------------------------------------------------
# Section 5.3 Conflict-Aware Q&A & SSE Streaming
# ---------------------------------------------------------------------------


def _lookup_provenance_and_conflicts(
    conn,
    notebook_id: str,
    retrieved_chunks: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """
    Fetch claims and pairwise conflict/supersession edges linked to the retrieved
    `chunk_id`s or `source_id`s (active sources only).
    """
    if not retrieved_chunks:
        return [], []

    chunk_ids = list({c["chunk_id"] for c in retrieved_chunks})
    source_ids = list({c["source_id"] for c in retrieved_chunks})

    c_placeholders = ",".join("?" for _ in chunk_ids)
    s_placeholders = ",".join("?" for _ in source_ids)

    claim_rows = conn.execute(
        f"""
        SELECT
            cl.id,
            cl.source_id,
            s.title AS source_title,
            cl.chunk_id,
            cl.topic_key,
            cl.claim_text,
            cl.effective_date,
            cl.status,
            cl.confidence
        FROM claims cl
        JOIN sources s ON s.id = cl.source_id
        WHERE cl.notebook_id = ?
          AND s.is_active = 1
          AND (cl.chunk_id IN ({c_placeholders}) OR cl.source_id IN ({s_placeholders}))
        ORDER BY cl.created_at DESC
        """,
        [notebook_id, *chunk_ids, *source_ids],
    ).fetchall()

    claims = [dict(r) for r in claim_rows]
    if not claims:
        return [], []

    claim_ids = [c["id"] for c in claims]
    cl_placeholders = ",".join("?" for _ in claim_ids)

    conflict_rows = conn.execute(
        f"""
        SELECT
            cc.id,
            cc.relation_type,
            cc.reason,
            cc.resolved,
            ca.id AS claim_a_id,
            ca.topic_key AS topic_key,
            ca.claim_text AS claim_a_text,
            ca.effective_date AS claim_a_date,
            sa.title AS source_a_title,
            cb.id AS claim_b_id,
            cb.claim_text AS claim_b_text,
            cb.effective_date AS claim_b_date,
            sb.title AS source_b_title
        FROM claim_conflicts cc
        JOIN claims ca ON ca.id = cc.claim_a_id
        JOIN sources sa ON sa.id = ca.source_id
        JOIN claims cb ON cb.id = cc.claim_b_id
        JOIN sources sb ON sb.id = cb.source_id
        WHERE cc.notebook_id = ?
          AND cc.resolved = 0
          AND sa.is_active = 1
          AND sb.is_active = 1
          AND (cc.claim_a_id IN ({cl_placeholders}) OR cc.claim_b_id IN ({cl_placeholders}))
        """,
        [notebook_id, *claim_ids, *claim_ids],
    ).fetchall()

    conflicts = [dict(r) for r in conflict_rows]
    return claims, conflicts


def _build_grounded_messages(
    user_prompt: str,
    chunks: list[dict[str, Any]],
    claims: list[dict[str, Any]],
    conflicts: list[dict[str, Any]],
) -> list[dict[str, str]]:
    """Construct compact system + user messages per Section 5.3 Step 3."""
    system_prompt = (
        "You are MemoryMesh, a local-first temporal knowledge assistant. "
        "Answer ONLY using the provided Context Passages and Claim Graph.\n"
        "Rules:\n"
        "1. Cite sources inline as [Source Title, Location] for every factual statement.\n"
        "2. Prioritize ACTIVE latest facts over SUPERSEDED baselines, and note when a newer document superseded an older one.\n"
        "3. If unresolved CONFLICTS exist across active sources, explicitly call out both conflicting values and their sources rather than averaging or guessing.\n"
        "4. If the retrieved context does not contain the answer, state clearly what is missing."
    )

    passage_lines: list[str] = []
    for idx, ch in enumerate(chunks, start=1):
        date_tag = f", Date: {ch['doc_date']}" if ch.get("doc_date") else ""
        passage_lines.append(
            f"[{idx}] [{ch['source_title']}, {ch['location_label']}{date_tag}]\n{ch['content']}"
        )

    claim_lines: list[str] = []
    for cl in claims:
        claim_lines.append(
            f"- [{cl['status']}] ({cl['topic_key']}) {cl['claim_text']} — [{cl['source_title']}]"
        )

    conflict_lines: list[str] = []
    for cf in conflicts:
        conflict_lines.append(
            f"- [{cf['relation_type']}] Topic '{cf['topic_key']}': "
            f"\"{cf['claim_a_text']}\" ({cf['source_a_title']}) vs "
            f"\"{cf['claim_b_text']}\" ({cf['source_b_title']}) — {cf['reason']}"
        )

    context_blob = (
        "=== CONTEXT PASSAGES ===\n"
        + ("\n\n".join(passage_lines) if passage_lines else "(No active passages retrieved)")
        + "\n\n=== CLAIM LIFECYCLE STATES ===\n"
        + ("\n".join(claim_lines) if claim_lines else "(None)")
        + "\n\n=== DETECTED CONFLICTS & SUPERSESSIONS ===\n"
        + ("\n".join(conflict_lines) if conflict_lines else "(None)")
        + f"\n\n=== USER QUESTION ===\n{user_prompt}"
    )

    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": context_blob},
    ]


def _format_sse(event_name: str, data_obj: Any) -> str:
    return f"event: {event_name}\ndata: {json.dumps(data_obj, ensure_ascii=False)}\n\n"


def _build_provenance_cards(
    chunks: list[dict[str, Any]],
    claims: list[dict[str, Any]],
    conflicts: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Build structured provenance & conflict cards emitted at end of SSE stream."""
    conflict_source_titles = {c["source_a_title"] for c in conflicts if c["relation_type"] == "CONFLICTS"} | {
        c["source_b_title"] for c in conflicts if c["relation_type"] == "CONFLICTS"
    }
    superseded_source_titles = {
        c["source_a_title"] for c in conflicts if c["relation_type"] == "SUPERSEDES"
    }

    cards: list[dict[str, Any]] = []
    for ch in chunks:
        s_title = ch["source_title"]
        if s_title in conflict_source_titles:
            badge = "CONFLICT"
        elif s_title in superseded_source_titles:
            badge = "SUPERSEDED"
        else:
            badge = "ACTIVE"

        cards.append(
            {
                "type": "provenance",
                "status": badge,
                "chunk_id": ch["chunk_id"],
                "source_id": ch["source_id"],
                "source_title": s_title,
                "location_label": ch["location_label"],
                "doc_date": ch.get("doc_date"),
                "distance": round(float(ch["distance"]), 4),
                "excerpt": ch["content"],
            }
        )

    for cf in conflicts:
        cards.append(
            {
                "type": "conflict_edge",
                "status": "CONFLICT" if cf["relation_type"] == "CONFLICTS" else "SUPERSEDED",
                "relation_type": cf["relation_type"],
                "topic_key": cf["topic_key"],
                "reason": cf["reason"],
                "claim_a": {
                    "source_title": cf["source_a_title"],
                    "text": cf["claim_a_text"],
                    "effective_date": cf["claim_a_date"],
                },
                "claim_b": {
                    "source_title": cf["source_b_title"],
                    "text": cf["claim_b_text"],
                    "effective_date": cf["claim_b_date"],
                },
            }
        )

    return cards


@app.post("/notebooks/{notebook_id}/chat/stream")
async def api_chat_stream(
    notebook_id: str,
    payload: ChatStreamRequest,
    request: Request,
) -> StreamingResponse:
    """
    Stream grounded answer tokens + provenance/conflict cards over SSE (`text/event-stream`),
    persisting user & assistant messages and handling client disconnection immediately.
    """
    user_msg_id = str(uuid.uuid4())
    assistant_msg_id = str(uuid.uuid4())

    with db_session(DEFAULT_DB_PATH) as conn:
        _assert_notebook_exists(conn, notebook_id)
        now = utc_now_iso()
        conn.execute(
            """
            INSERT INTO chat_messages (id, notebook_id, role, content, status, created_at)
            VALUES (?, ?, 'user', ?, 'COMPLETE', ?)
            """,
            (user_msg_id, notebook_id, payload.prompt, now),
        )
        conn.execute(
            """
            INSERT INTO chat_messages (id, notebook_id, role, content, status, created_at)
            VALUES (?, ?, 'assistant', '', 'STREAMING', ?)
            """,
            (assistant_msg_id, notebook_id, now),
        )

    async def event_generator() -> AsyncGenerator[str, None]:
        t_start = time.perf_counter()
        accumulated_tokens: list[str] = []
        ttft_ms: Optional[float] = None

        try:
            # Stage 1: Embed user query (run blocking httpx call in threadpool)
            t0 = time.perf_counter()
            query_vecs = await asyncio.to_thread(embed_texts_batch, [payload.prompt])
            query_embedding = query_vecs[0]
            embed_ms = (time.perf_counter() - t0) * 1000.0

            # Stage 2 & 3: Scoped vector search + conflict lookup
            t1 = time.perf_counter()
            with db_session(DEFAULT_DB_PATH) as conn:
                retrieved_chunks = search_similar_chunks(
                    conn=conn,
                    notebook_id=notebook_id,
                    query_embedding=query_embedding,
                    top_k=payload.top_k,
                )
                vec_search_ms = (time.perf_counter() - t1) * 1000.0

                t2 = time.perf_counter()
                claims, conflicts = _lookup_provenance_and_conflicts(
                    conn=conn,
                    notebook_id=notebook_id,
                    retrieved_chunks=retrieved_chunks,
                )
                conflict_lookup_ms = (time.perf_counter() - t2) * 1000.0

            messages = _build_grounded_messages(
                user_prompt=payload.prompt,
                chunks=retrieved_chunks,
                claims=claims,
                conflicts=conflicts,
            )
            cards = _build_provenance_cards(retrieved_chunks, claims, conflicts)

            # Stage 4: Stream tokens from Ollama /api/chat
            t_gen_start = time.perf_counter()
            async with httpx.AsyncClient(timeout=None) as client:
                async with client.stream(
                    "POST",
                    f"{OLLAMA_BASE_URL}/api/chat",
                    json={
                        "model": CHAT_MODEL,
                        "stream": True,
                        "keep_alive": "10m",
                        "options": {"temperature": 0.2},
                        "messages": messages,
                    },
                ) as ollama_resp:
                    ollama_resp.raise_for_status()

                    async for line in ollama_resp.aiter_lines():
                        if await request.is_disconnected():
                            logger.info(
                                "Client disconnected mid-stream (assistant_msg_id=%s); closing Ollama stream.",
                                assistant_msg_id,
                            )
                            await ollama_resp.aclose()
                            with db_session(DEFAULT_DB_PATH) as conn:
                                conn.execute(
                                    """
                                    UPDATE chat_messages
                                    SET content = ?, status = 'CANCELLED'
                                    WHERE id = ?
                                    """,
                                    ("".join(accumulated_tokens), assistant_msg_id),
                                )
                            return

                        if not line:
                            continue

                        chunk_json = json.loads(line)
                        delta = chunk_json.get("message", {}).get("content", "")
                        if delta:
                            if ttft_ms is None:
                                ttft_ms = (time.perf_counter() - t_gen_start) * 1000.0
                            accumulated_tokens.append(delta)
                            yield _format_sse("token", {"text": delta})

                        if chunk_json.get("done"):
                            break

            total_gen_ms = (time.perf_counter() - t_gen_start) * 1000.0
            full_text = "".join(accumulated_tokens)

            with db_session(DEFAULT_DB_PATH) as conn:
                conn.execute(
                    """
                    UPDATE chat_messages
                    SET content = ?, status = 'COMPLETE', citations_json = ?
                    WHERE id = ?
                    """,
                    (full_text, json.dumps(cards, ensure_ascii=False), assistant_msg_id),
                )

            timings = {
                "embed_query_ms": round(embed_ms, 1),
                "vec_search_ms": round(vec_search_ms, 1),
                "conflict_lookup_ms": round(conflict_lookup_ms, 1),
                "ttft_ms": round(ttft_ms or 0.0, 1),
                "total_generation_ms": round(total_gen_ms, 1),
                "total_pipeline_ms": round((time.perf_counter() - t_start) * 1000.0, 1),
            }
            logger.info("Chat turn timings: %s", timings)

            yield _format_sse("cards", {"cards": cards, "timings": timings})
            yield _format_sse(
                "done",
                {
                    "user_message_id": user_msg_id,
                    "assistant_message_id": assistant_msg_id,
                    "status": "COMPLETE",
                },
            )

        except asyncio.CancelledError:
            with db_session(DEFAULT_DB_PATH) as conn:
                conn.execute(
                    "UPDATE chat_messages SET content = ?, status = 'CANCELLED' WHERE id = ?",
                    ("".join(accumulated_tokens), assistant_msg_id),
                )
            raise
        except Exception as exc:
            logger.exception("Error during SSE chat stream: %s", exc)
            with db_session(DEFAULT_DB_PATH) as conn:
                conn.execute(
                    "UPDATE chat_messages SET content = ?, status = 'ERROR' WHERE id = ?",
                    ("".join(accumulated_tokens), assistant_msg_id),
                )
            yield _format_sse("error", {"detail": str(exc)})

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host="127.0.0.1", port=8000, reload=False)