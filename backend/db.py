"""
MemoryMesh — Unified SQLite + sqlite-vec Database Layer (db.py)

Handles:
1. Native Windows SQLite connections with WAL mode, busy timeout, and foreign keys.
2. Loading the `sqlite-vec` extension cleanly.
3. Initializing all relational tables (notebooks, sources, chunks, chunk_vectors,
   claims, claim_conflicts, chat_messages) and the 768-dim `vec_chunks` virtual table.
4. Transactional insertion of chunks + vector embeddings.
5. Scoped vector similarity search (filtered by notebook_id and active sources).
6. Cascading source deletion with `vec_chunks` cleanup and orphaned conflict healing.
"""

from __future__ import annotations

import json
import sqlite3
import struct
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Generator, Iterable, Optional

import sqlite_vec

# Embedding dimension for Ollama's `nomic-embed-text`
EMBEDDING_DIM = 768
DEFAULT_DB_PATH = Path("./data/memorymesh.db")


def utc_now_iso() -> str:
    """Return an ISO-8601 UTC timestamp string."""
    return datetime.now(timezone.utc).isoformat()


def serialize_f32(vector: list[float]) -> bytes:
    """
    Pack a list of Python floats into little-endian raw float32 bytes
    expected by `sqlite-vec` virtual tables.
    """
    if len(vector) != EMBEDDING_DIM:
        raise ValueError(
            f"Expected embedding of dimension {EMBEDDING_DIM}, got {len(vector)}."
        )
    return struct.pack(f"<{len(vector)}f", *vector)


def get_connection(db_path: Path | str = DEFAULT_DB_PATH) -> sqlite3.Connection:
    """
    Open a SQLite connection configured for concurrent background workers + UI reads,
    and load the `sqlite-vec` extension.
    """
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    # check_same_thread=False allows safe usage across FastAPI worker threads
    # when each thread opens its own short-lived connection via `db_session`.
    conn = sqlite3.connect(str(path), timeout=10.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row

    # Enable SQLite concurrency & integrity pragmas
    # conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    conn.execute("PRAGMA synchronous = NORMAL;")
    conn.execute("PRAGMA foreign_keys = ON;")

    # Load sqlite-vec extension safely
    try:
        conn.enable_load_extension(True)
        sqlite_vec.load(conn)
    finally:
        # Disable extension loading immediately after loading sqlite-vec
        conn.enable_load_extension(False)

    return conn


@contextmanager
def db_session(
    db_path: Path | str = DEFAULT_DB_PATH,
) -> Generator[sqlite3.Connection, None, None]:
    """
    Context manager providing an atomic transaction that commits on success,
    rolls back on error, and always closes the connection.
    """
    conn = get_connection(db_path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


SCHEMA_SQL = f"""
-- 1. Workspaces / Notebooks
CREATE TABLE IF NOT EXISTS notebooks (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- 2. Ingested Files, URLs, and Notes
CREATE TABLE IF NOT EXISTS sources (
    id TEXT PRIMARY KEY,
    notebook_id TEXT NOT NULL REFERENCES notebooks(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    source_type TEXT NOT NULL,              -- 'pdf' | 'docx' | 'csv' | 'url' | 'youtube' | 'text'
    file_path TEXT,                         -- ./storage/{{notebook_id}}/{{source_id}}_{{filename}}
    source_url TEXT,
    doc_date TEXT,                          -- Optional document/version timestamp
    status TEXT NOT NULL DEFAULT 'QUEUED',  -- 'QUEUED' | 'PROCESSING' | 'READY' | 'SUPERSEDED' | 'FAILED' | 'CANCELLED'
    error_message TEXT,
    is_active INTEGER NOT NULL DEFAULT 1,   -- 1 = included in RAG scope, 0 = excluded
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_sources_notebook_status
    ON sources(notebook_id, status);

-- 3. Normalized Text Chunks with Provenance Locations
CREATE TABLE IF NOT EXISTS chunks (
    id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    notebook_id TEXT NOT NULL REFERENCES notebooks(id) ON DELETE CASCADE,
    chunk_index INTEGER NOT NULL,
    content TEXT NOT NULL,
    location_label TEXT NOT NULL,           -- e.g., 'Page 4', 'Slide 2', 'Row 18', '04:12'
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_chunks_source ON chunks(source_id);
CREATE INDEX IF NOT EXISTS idx_chunks_notebook ON chunks(notebook_id);

-- 4. Virtual Vector Table via sqlite-vec (768-dim nomic-embed-text)
CREATE VIRTUAL TABLE IF NOT EXISTS vec_chunks USING vec0(
    embedding float[{EMBEDDING_DIM}]
);

-- Bridge Table Mapping Vector RowIDs to Relational IDs
CREATE TABLE IF NOT EXISTS chunk_vectors (
    vec_rowid INTEGER PRIMARY KEY,
    chunk_id TEXT NOT NULL UNIQUE REFERENCES chunks(id) ON DELETE CASCADE,
    source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    notebook_id TEXT NOT NULL REFERENCES notebooks(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_chunk_vectors_source ON chunk_vectors(source_id);
CREATE INDEX IF NOT EXISTS idx_chunk_vectors_notebook ON chunk_vectors(notebook_id);

-- 5. Extracted Claims & Temporal Lifecycle State (MemoryMesh)
CREATE TABLE IF NOT EXISTS claims (
    id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    chunk_id TEXT REFERENCES chunks(id) ON DELETE SET NULL,
    notebook_id TEXT NOT NULL REFERENCES notebooks(id) ON DELETE CASCADE,
    topic_key TEXT NOT NULL,                -- Normalized topic key (e.g., 'api_rate_limit')
    claim_text TEXT NOT NULL,
    effective_date TEXT,
    status TEXT NOT NULL DEFAULT 'ACTIVE',  -- 'ACTIVE' | 'SUPERSEDED' | 'CONFLICTED'
    confidence REAL NOT NULL DEFAULT 0.8,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_claims_notebook_topic ON claims(notebook_id, topic_key);
CREATE INDEX IF NOT EXISTS idx_claims_source ON claims(source_id);

-- 6. Pairwise Contradictions & Supersessions
CREATE TABLE IF NOT EXISTS claim_conflicts (
    id TEXT PRIMARY KEY,
    notebook_id TEXT NOT NULL REFERENCES notebooks(id) ON DELETE CASCADE,
    claim_a_id TEXT NOT NULL REFERENCES claims(id) ON DELETE CASCADE,
    claim_b_id TEXT NOT NULL REFERENCES claims(id) ON DELETE CASCADE,
    relation_type TEXT NOT NULL,            -- 'CONFLICTS' | 'SUPERSEDES' | 'SUPPORTS'
    reason TEXT,
    resolved INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    UNIQUE(claim_a_id, claim_b_id, relation_type)
);

-- 7. Persisted Conversation History & Turn Status
CREATE TABLE IF NOT EXISTS chat_messages (
    id TEXT PRIMARY KEY,
    notebook_id TEXT NOT NULL REFERENCES notebooks(id) ON DELETE CASCADE,
    role TEXT NOT NULL,                     -- 'user' | 'assistant'
    content TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'COMPLETE',-- 'STREAMING' | 'COMPLETE' | 'CANCELLED' | 'ERROR'
    citations_json TEXT,                    -- JSON array of provenance & conflict cards
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_chat_messages_notebook
    ON chat_messages(notebook_id, created_at);
"""


def init_db(db_path: Path | str = DEFAULT_DB_PATH) -> None:
    """Create all MemoryMesh tables and virtual vector tables if missing."""
    with db_session(db_path) as conn:
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.executescript(SCHEMA_SQL)

# ---------------------------------------------------------------------------
# Core Repository Helpers (Notebooks, Sources, Vectors, Claims, Deletion)
# ---------------------------------------------------------------------------


def create_notebook(
    conn: sqlite3.Connection, title: str, notebook_id: Optional[str] = None
) -> dict[str, Any]:
    """Insert a new notebook workspace and return it as a dict."""
    nb_id = notebook_id or str(uuid.uuid4())
    now = utc_now_iso()
    conn.execute(
        """
        INSERT INTO notebooks (id, title, created_at, updated_at)
        VALUES (?, ?, ?, ?)
        """,
        (nb_id, title, now, now),
    )
    return {"id": nb_id, "title": title, "created_at": now, "updated_at": now}


def create_source(
    conn: sqlite3.Connection,
    notebook_id: str,
    title: str,
    source_type: str,
    file_path: Optional[str] = None,
    source_url: Optional[str] = None,
    doc_date: Optional[str] = None,
    source_id: Optional[str] = None,
) -> dict[str, Any]:
    """Register a newly dropped file or URL in QUEUED state."""
    src_id = source_id or str(uuid.uuid4())
    now = utc_now_iso()
    conn.execute(
        """
        INSERT INTO sources (
            id, notebook_id, title, source_type, file_path, source_url,
            doc_date, status, is_active, cancel_requested, created_at, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, 'QUEUED', 1, 0, ?, ?)
        """,
        (
            src_id,
            notebook_id,
            title,
            source_type,
            file_path,
            source_url,
            doc_date,
            now,
            now,
        ),
    )
    return {
        "id": src_id,
        "notebook_id": notebook_id,
        "title": title,
        "source_type": source_type,
        "file_path": file_path,
        "source_url": source_url,
        "doc_date": doc_date,
        "status": "QUEUED",
        "is_active": 1,
        "created_at": now,
    }


def is_source_cancelled(conn: sqlite3.Connection, source_id: str) -> bool:
    """
    Check if the user deleted or cancelled a source while background ingestion
    was still running.
    """
    row = conn.execute(
        "SELECT cancel_requested FROM sources WHERE id = ?",
        (source_id,),
    ).fetchone()
    # If row no longer exists or cancel_requested == 1, abort ingestion
    return row is None or bool(row["cancel_requested"])


def insert_chunk_with_embedding(
    conn: sqlite3.Connection,
    notebook_id: str,
    source_id: str,
    chunk_index: int,
    content: str,
    location_label: str,
    embedding: list[float],
    chunk_id: Optional[str] = None,
) -> str:
    """
    Atomically insert a text chunk, its 768-dim vector into `vec_chunks`,
    and the mapping row into `chunk_vectors`.
    """
    c_id = chunk_id or str(uuid.uuid4())
    now = utc_now_iso()
    packed_vec = serialize_f32(embedding)

    conn.execute(
        """
        INSERT INTO chunks (id, source_id, notebook_id, chunk_index, content, location_label, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (c_id, source_id, notebook_id, chunk_index, content, location_label, now),
    )

    cursor = conn.execute(
        "INSERT INTO vec_chunks (embedding) VALUES (?)",
        (packed_vec,),
    )
    vec_rowid = cursor.lastrowid

    conn.execute(
        """
        INSERT INTO chunk_vectors (vec_rowid, chunk_id, source_id, notebook_id)
        VALUES (?, ?, ?, ?)
        """,
        (vec_rowid, c_id, source_id, notebook_id),
    )
    return c_id


def search_similar_chunks(
    conn: sqlite3.Connection,
    notebook_id: str,
    query_embedding: list[float],
    top_k: int = 5,
    source_ids: Optional[Iterable[str]] = None,
) -> list[dict[str, Any]]:
    """
    Perform KNN vector search via `sqlite-vec` and join back to `chunks` and
    active `sources` inside `notebook_id`.

    Note: Because `vec0` filters after KNN candidate selection if joined directly,
    we over-fetch `k` candidates from `vec_chunks` and filter by `notebook_id`
    and `sources.is_active = 1`.
    """
    packed_query = serialize_f32(query_embedding)
    candidate_limit = max(top_k * 6, 30)

    source_filter_sql = ""
    params: list[Any] = [packed_query, candidate_limit, notebook_id]

    if source_ids is not None:
        ids_list = list(source_ids)
        if not ids_list:
            return []
        placeholders = ",".join("?" for _ in ids_list)
        source_filter_sql = f" AND s.id IN ({placeholders})"
        params.extend(ids_list)

    params.append(top_k)

    sql = f"""
        WITH knn AS (
            SELECT rowid AS vec_rowid, distance
            FROM vec_chunks
            WHERE embedding MATCH ?
              AND k = ?
        )
        SELECT
            c.id AS chunk_id,
            c.source_id,
            s.title AS source_title,
            s.source_type,
            s.doc_date,
            c.chunk_index,
            c.location_label,
            c.content,
            knn.distance
        FROM knn
        JOIN chunk_vectors cv ON cv.vec_rowid = knn.vec_rowid
        JOIN chunks c ON c.id = cv.chunk_id
        JOIN sources s ON s.id = c.source_id
        WHERE c.notebook_id = ?
          AND s.is_active = 1
          AND s.status = 'READY'
          {source_filter_sql}
        ORDER BY knn.distance ASC
        LIMIT ?
    """

    rows = conn.execute(sql, params).fetchall()
    return [dict(row) for row in rows]


def get_first_chunks_for_notebook(
    conn: sqlite3.Connection,
    notebook_id: str,
) -> list[dict[str, Any]]:
    """Return each active, ready source's first embedded chunk for cover context."""
    rows = conn.execute(
        """
        SELECT
            c.id AS chunk_id,
            c.source_id,
            s.title AS source_title,
            s.source_type,
            s.doc_date,
            c.chunk_index,
            c.location_label,
            c.content,
            NULL AS distance
        FROM chunks c
        JOIN sources s ON s.id = c.source_id
        JOIN chunk_vectors cv ON cv.chunk_id = c.id
        WHERE c.notebook_id = ?
          AND c.chunk_index = 0
          AND s.is_active = 1
          AND s.status = 'READY'
        ORDER BY s.created_at DESC, s.id
        """,
        (notebook_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def get_boundary_chunks_for_notebook(
    conn: sqlite3.Connection,
    notebook_id: str,
) -> list[dict[str, Any]]:
    """Return each active, ready source's first and last embedded chunks."""
    rows = conn.execute(
        """
        SELECT
            c.id AS chunk_id,
            c.source_id,
            s.title AS source_title,
            s.source_type,
            s.doc_date,
            c.chunk_index,
            c.location_label,
            c.content,
            NULL AS distance
        FROM chunks c
        JOIN sources s ON s.id = c.source_id
        JOIN chunk_vectors cv ON cv.chunk_id = c.id
        WHERE c.notebook_id = ?
          AND s.is_active = 1
          AND s.status = 'READY'
          AND (
              c.chunk_index = 0
              OR c.chunk_index = (
                  SELECT MAX(c2.chunk_index)
                  FROM chunks c2
                  WHERE c2.source_id = c.source_id
              )
          )
        ORDER BY s.created_at DESC, c.chunk_index ASC
        """,
        (notebook_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def search_keyword_chunks(
    conn: sqlite3.Connection,
    notebook_id: str,
    words: Iterable[str],
    limit: int = 6,
) -> list[dict[str, Any]]:
    """Find exact keyword matches in active, ready sources in a notebook."""
    normalized_words = list(dict.fromkeys(
        word.strip().lower()
        for word in words
        if word and word.strip()
    ))
    if not normalized_words or limit < 1:
        return []

    match_conditions = " OR ".join(
        "lower(c.content) LIKE lower(?) ESCAPE '\\'"
        for _ in normalized_words
    )
    search_patterns: list[str] = []
    for word in normalized_words:
        escaped_word = (
            word.replace("\\", "\\\\")
            .replace("%", "\\%")
            .replace("_", "\\_")
        )
        search_patterns.append(f"%{escaped_word}%")
    rows = conn.execute(
        f"""
        SELECT
            c.id AS chunk_id,
            c.source_id,
            s.title AS source_title,
            s.source_type,
            s.doc_date,
            c.chunk_index,
            c.location_label,
            c.content,
            NULL AS distance
        FROM chunks c
        JOIN sources s ON s.id = c.source_id
        JOIN chunk_vectors cv ON cv.chunk_id = c.id
        WHERE c.notebook_id = ?
          AND s.is_active = 1
          AND s.status = 'READY'
          AND ({match_conditions})
        ORDER BY s.created_at DESC, c.chunk_index ASC
        LIMIT ?
        """,
        (notebook_id, *search_patterns, limit),
    ).fetchall()
    return [dict(row) for row in rows]


def search_contact_chunks(
    conn: sqlite3.Connection,
    notebook_id: str,
    limit: int = 6,
) -> list[dict[str, Any]]:
    """Find active chunks containing contact markers, email addresses, or phone digits."""
    if limit < 1:
        return []

    rows = conn.execute(
        """
        SELECT
            c.id AS chunk_id,
            c.source_id,
            s.title AS source_title,
            s.source_type,
            s.doc_date,
            c.chunk_index,
            c.location_label,
            c.content,
            NULL AS distance
        FROM chunks c
        JOIN sources s ON s.id = c.source_id
        JOIN chunk_vectors cv ON cv.chunk_id = c.id
        WHERE c.notebook_id = ?
          AND s.is_active = 1
          AND s.status = 'READY'
          AND (
              instr(lower(c.content), '@') > 0
              OR instr(lower(c.content), 'phone') > 0
              OR instr(lower(c.content), 'email') > 0
              OR instr(lower(c.content), 'e-mail') > 0
              OR instr(lower(c.content), 'mobile') > 0
              OR instr(lower(c.content), 'contact') > 0
              OR instr(lower(c.content), 'address') > 0
              OR instr(lower(c.content), 'linkedin') > 0
              OR instr(lower(c.content), 'github') > 0
              OR c.content GLOB '*[0-9][0-9][0-9][0-9][0-9][0-9][0-9]*'
          )
        ORDER BY s.created_at DESC, c.chunk_index ASC
        LIMIT ?
        """,
        (notebook_id, limit),
    ).fetchall()
    return [dict(row) for row in rows]


def delete_source_cascade(
    conn: sqlite3.Connection, source_id: str
) -> Optional[str]:
    """
    Remove a source and keep SQLite + `sqlite-vec` + remaining conflict flags
    consistent in one transaction:
    1. Set `cancel_requested = 1` so any in-flight worker stops immediately.
    2. Delete matching vector rows from virtual table `vec_chunks`.
    3. Delete the `sources` row (cascading to chunks, chunk_vectors, claims,
       and claim_conflicts).
    4. Heal any remaining `CONFLICTED` claims in the notebook whose conflict
       partner was deleted.

    Returns the `file_path` (if any) so the caller can remove the file on disk
    after commit.
    """
    row = conn.execute(
        "SELECT notebook_id, file_path FROM sources WHERE id = ?",
        (source_id,),
    ).fetchone()
    if row is None:
        return None

    notebook_id: str = row["notebook_id"]
    file_path: Optional[str] = row["file_path"]

    # Signal any background ingestion thread to halt
    conn.execute(
        "UPDATE sources SET cancel_requested = 1 WHERE id = ?",
        (source_id,),
    )

    # Virtual tables do not participate in SQLite ON DELETE CASCADE, so delete explicitly
    vec_rows = conn.execute(
        "SELECT vec_rowid FROM chunk_vectors WHERE source_id = ?",
        (source_id,),
    ).fetchall()
    if vec_rows:
        rowids = [r["vec_rowid"] for r in vec_rows]
        placeholders = ",".join("?" for _ in rowids)
        conn.execute(
            f"DELETE FROM vec_chunks WHERE rowid IN ({placeholders})",
            rowids,
        )

    # Delete source row -> cascades to chunks, chunk_vectors, claims, claim_conflicts
    conn.execute("DELETE FROM sources WHERE id = ?", (source_id,))

    # Restore remaining CONFLICTED claims to ACTIVE if no unresolved conflicts remain
    conn.execute(
        """
        UPDATE claims
        SET status = 'ACTIVE'
        WHERE notebook_id = ?
          AND status = 'CONFLICTED'
          AND id NOT IN (
              SELECT claim_a_id FROM claim_conflicts
              WHERE notebook_id = ? AND resolved = 0 AND relation_type = 'CONFLICTS'
              UNION
              SELECT claim_b_id FROM claim_conflicts
              WHERE notebook_id = ? AND resolved = 0 AND relation_type = 'CONFLICTS'
          )
        """,
        (notebook_id, notebook_id, notebook_id),
    )

    return file_path

def delete_notebook_cascade(conn: sqlite3.Connection, notebook_id: str) -> list[str]:
    """
    Purge an entire notebook/chat: sets cancel_requested on active sources,
    removes all matching rowids from virtual table `vec_chunks`, deletes the
    notebook row (cascading to sources, chunks, chunk_vectors, claims,
    claim_conflicts, and chat_messages), and returns file paths to unlink.
    """
    conn.execute(
        "UPDATE sources SET cancel_requested = 1 WHERE notebook_id = ?",
        (notebook_id,),
    )

    file_rows = conn.execute(
        "SELECT file_path FROM sources WHERE notebook_id = ? AND file_path IS NOT NULL",
        (notebook_id,),
    ).fetchall()
    file_paths = [r["file_path"] for r in file_rows]

    vec_rows = conn.execute(
        "SELECT vec_rowid FROM chunk_vectors WHERE notebook_id = ?",
        (notebook_id,),
    ).fetchall()
    if vec_rows:
        rowids = [r["vec_rowid"] for r in vec_rows]
        placeholders = ",".join("?" for _ in rowids)
        conn.execute(
            f"DELETE FROM vec_chunks WHERE rowid IN ({placeholders})",
            rowids,
        )

    conn.execute("DELETE FROM notebooks WHERE id = ?", (notebook_id,))
    return file_paths


# ---------------------------------------------------------------------------
# Smoke Test (Run `python db.py` directly on Windows to verify setup)
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    test_db = Path("./data/test_smoke.db")
    if test_db.exists():
        test_db.unlink()

    init_db(test_db)

    with db_session(test_db) as conn:
        vec_ver = conn.execute("SELECT vec_version()").fetchone()[0]
        print(f"[OK] SQLite initialized with sqlite-vec version: {vec_ver}")

        nb = create_notebook(conn, "Architecture Spec Test")
        src1 = create_source(conn, nb["id"], "Architecture_Update.md", "text")
        src2 = create_source(conn, nb["id"], "Intern_Sync_Notes.txt", "text")

        conn.execute(
            "UPDATE sources SET status = 'READY' WHERE id IN (?, ?)",
            (src1["id"], src2["id"]),
        )

        # Dummy 768-dim vectors for smoke testing KNN search + cascade delete
        emb1 = [0.9] + [0.01] * (EMBEDDING_DIM - 1)
        emb2 = [0.85] + [0.02] * (EMBEDDING_DIM - 1)

        c1 = insert_chunk_with_embedding(
            conn,
            nb["id"],
            src1["id"],
            0,
            "API rate limit is 500 requests/minute on SQLite-vec.",
            "Section 1",
            emb1,
        )
        c2 = insert_chunk_with_embedding(
            conn,
            nb["id"],
            src2["id"],
            0,
            "Unverified note mentions 250 req/min rate limit.",
            "Line 4",
            emb2,
        )

        # Seed a conflict between src1 and src2 claims
        now = utc_now_iso()
        claim1_id, claim2_id = str(uuid.uuid4()), str(uuid.uuid4())
        conn.execute(
            """
            INSERT INTO claims (id, source_id, chunk_id, notebook_id, topic_key, claim_text, status, created_at)
            VALUES (?, ?, ?, ?, 'api_rate_limit', '500 req/min', 'CONFLICTED', ?),
                   (?, ?, ?, ?, 'api_rate_limit', '250 req/min', 'CONFLICTED', ?)
            """,
            (claim1_id, src1["id"], c1, nb["id"], now, claim2_id, src2["id"], c2, nb["id"], now),
        )
        conn.execute(
            """
            INSERT INTO claim_conflicts (id, notebook_id, claim_a_id, claim_b_id, relation_type, reason, created_at)
            VALUES (?, ?, ?, ?, 'CONFLICTS', 'Conflicting rate limit figures', ?)
            """,
            (str(uuid.uuid4()), nb["id"], claim1_id, claim2_id, now),
        )

        hits = search_similar_chunks(conn, nb["id"], emb1, top_k=2)
        print(f"[OK] Vector search returned {len(hits)} chunks; top hit: {hits[0]['source_title']}")

        # Delete src2 and verify vec_chunks cleanup + claim1 healing back to ACTIVE
        delete_source_cascade(conn, src2["id"])
        remaining_vecs = conn.execute("SELECT COUNT(*) FROM vec_chunks").fetchone()[0]
        healed_status = conn.execute(
            "SELECT status FROM claims WHERE id = ?", (claim1_id,)
        ).fetchone()[0]
        print(f"[OK] After deleting src2 -> remaining vec_chunks={remaining_vecs}, claim1 status={healed_status}")

    # Clean up temporary smoke test DB files
    for suffix in ("", "-wal", "-shm"):
        p = Path(f"{test_db}{suffix}")
        if p.exists():
            p.unlink()
    print("[OK] Smoke test passed cleanly.")