"""
MemoryMesh — Ingestion, Embedding & Claim Conflict Engine (ingest.py)

Strictly implements Section 5.1 & Section 7 of the specification:
1. Format-specific extraction with provenance labels:
   - PDF (`pymupdf` / `fitz`): `Page {n}`
   - PPTX (`python-pptx`): `Slide {n}`
   - CSV (`pandas`): `Row {n}`
   - Web URL (`trafilatura`): `Section {n}`
   - YouTube (`youtube-transcript-api`): `MM:SS`
   - Plain Text / Markdown (`text`): `Section {n}`
2. Overlapping chunking via `RecursiveCharacterTextSplitter` (~600 chars, ~100 overlap).
3. Batched embedding via Ollama (`nomic-embed-text`) with `cancel_requested` checks
   between batches so deleted files abort immediately.
4. Atomic SQLite + `sqlite-vec` insertion via `db.insert_chunk_with_embedding`.
5. Ingestion-time atomic claim extraction and pairwise conflict/supersession
   resolution (`SUPPORTS`, `SUPERSEDES`, `CONFLICTS`) stored in `claims` and
   `claim_conflicts`.
"""

from __future__ import annotations

import json
import os
import re
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, urlparse

import fitz  # pymupdf
import httpx
import pandas as pd
import trafilatura
from langchain_text_splitters import RecursiveCharacterTextSplitter
from pptx import Presentation
from youtube_transcript_api import YouTubeTranscriptApi

from db import (
    DEFAULT_DB_PATH,
    db_session,
    insert_chunk_with_embedding,
    is_source_cancelled,
    utc_now_iso,
)

OLLAMA_BASE_URL = os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434")
EMBED_MODEL = os.getenv("OLLAMA_EMBED_MODEL", "nomic-embed-text")
CHAT_MODEL = os.getenv("OLLAMA_CHAT_MODEL", "qwen2.5-coder:7b")

CHUNK_SIZE = 600
CHUNK_OVERLAP = 100
EMBED_BATCH_SIZE = 16


class IngestionCancelledError(Exception):
    """Raised when `cancel_requested = 1` is detected mid-ingestion."""


# ---------------------------------------------------------------------------
# 1. Format-Specific Extractors (Section 5.1 Step 2)
# ---------------------------------------------------------------------------


def extract_pdf(file_path: str | Path) -> list[dict[str, str]]:
    """Extract page-by-page text from PDF using PyMuPDF (`Page {n}`)."""
    records: list[dict[str, str]] = []
    with fitz.open(str(file_path)) as doc:
        for page_number in range(1, doc.page_count + 1):
            page = doc.load_page(page_number - 1)
            extracted_text = page.get_text("text")
            text = extracted_text.strip() if isinstance(extracted_text, str) else ""
            if text:
                records.append({"text": text, "location_label": f"Page {page_number}"})
    return records


def extract_pptx(file_path: str | Path) -> list[dict[str, str]]:
    """Extract slide shapes and speaker notes using python-pptx (`Slide {n}`)."""
    prs = Presentation(str(file_path))
    records: list[dict[str, str]] = []
    for idx, slide in enumerate(prs.slides, start=1):
        parts: list[str] = []
        for shape in slide.shapes:
            if shape.has_text_frame:
                text_frame = getattr(shape, "text_frame", None)
                t = text_frame.text.strip() if text_frame is not None else ""
                if t:
                    parts.append(t)
            table = getattr(shape, "table", None)
            if table is not None:
                for row in table.rows:
                    row_txt = " | ".join(
                        cell.text.strip() for cell in row.cells if cell.text.strip()
                    )
                    if row_txt:
                        parts.append(row_txt)
        if slide.has_notes_slide and slide.notes_slide.notes_text_frame:
            notes = slide.notes_slide.notes_text_frame.text.strip()
            if notes:
                parts.append(f"Notes: {notes}")

        combined = "\n".join(parts).strip()
        if combined:
            records.append({"text": combined, "location_label": f"Slide {idx}"})
    return records


def extract_csv(file_path: str | Path) -> list[dict[str, str]]:
    """Extract row-formatted key-value strings using pandas (`Row {n}`)."""
    df = pd.read_csv(str(file_path))
    records: list[dict[str, str]] = []
    for row_number, (_, row) in enumerate(df.iterrows(), start=1):
        pairs = [
            f"{col}: {val}"
            for col, val in row.items()
            if pd.notna(val) and str(val).strip() != ""
        ]
        if pairs:
            records.append(
                {
                    "text": "; ".join(pairs),
                    "location_label": f"Row {row_number}",
                }
            )
    return records


def extract_url(source_url: str) -> list[dict[str, str]]:
    """Extract main article text from a web URL using trafilatura (`Section {n}`)."""
    downloaded = trafilatura.fetch_url(source_url)
    if not downloaded:
        raise ValueError(f"Failed to fetch URL content: {source_url}")

    extracted = trafilatura.extract(
        downloaded,
        include_comments=False,
        include_tables=True,
        no_fallback=False,
    )
    if not extracted or not extracted.strip():
        raise ValueError(f"No readable article text found at URL: {source_url}")

    paragraphs = [p.strip() for p in extracted.split("\n\n") if p.strip()]
    records: list[dict[str, str]] = []
    for idx, para in enumerate(paragraphs, start=1):
        records.append({"text": para, "location_label": f"Section {idx}"})
    return records


def _parse_youtube_video_id(url: str) -> str:
    """Extract 11-character YouTube video ID from standard, short, or embed URLs."""
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    if "youtu.be" in host:
        vid = parsed.path.lstrip("/").split("/")[0]
        if vid:
            return vid
    if "youtube.com" in host:
        if parsed.path == "/watch":
            qs = parse_qs(parsed.query)
            if "v" in qs and qs["v"]:
                return qs["v"][0]
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) >= 2 and parts[0] in ("embed", "shorts", "v"):
            return parts[1]
    raise ValueError(f"Could not extract YouTube video ID from URL: {url}")


def _format_mm_ss(seconds: float) -> str:
    total = max(0, int(seconds))
    mins, secs = divmod(total, 60)
    return f"{mins:02d}:{secs:02d}"


def extract_youtube(source_url: str) -> list[dict[str, str]]:
    """Extract timestamped caption segments via youtube-transcript-api (`MM:SS`)."""
    video_id = _parse_youtube_video_id(source_url)
    ytt_api = YouTubeTranscriptApi()
    fetched = ytt_api.fetch(video_id)

    records: list[dict[str, str]] = []
    bucket_texts: list[str] = []
    bucket_start: Optional[float] = None
    bucket_chars = 0

    # Group short caption lines into ~450-char timestamped windows for clean context
    for snippet in fetched:
        text = snippet.text.replace("\n", " ").strip()
        if not text:
            continue
        if bucket_start is None:
            bucket_start = snippet.start
        bucket_texts.append(text)
        bucket_chars += len(text) + 1

        if bucket_chars >= 450:
            records.append(
                {
                    "text": " ".join(bucket_texts),
                    "location_label": _format_mm_ss(bucket_start),
                }
            )
            bucket_texts = []
            bucket_start = None
            bucket_chars = 0

    if bucket_texts and bucket_start is not None:
        records.append(
            {
                "text": " ".join(bucket_texts),
                "location_label": _format_mm_ss(bucket_start),
            }
        )
    return records


def extract_text_file(file_path: str | Path) -> list[dict[str, str]]:
    """Extract plain text or Markdown files split by paragraph blocks (`Section {n}`)."""
    raw = Path(file_path).read_text(encoding="utf-8", errors="replace")
    blocks = [b.strip() for b in raw.split("\n\n") if b.strip()]
    return [
        {"text": block, "location_label": f"Section {idx}"}
        for idx, block in enumerate(blocks, start=1)
    ]


def extract_records(
    source_type: str,
    file_path: Optional[str] = None,
    source_url: Optional[str] = None,
) -> list[dict[str, str]]:
    """Dispatch extraction by `source_type` per Section 5.1."""
    stype = source_type.lower().strip()
    if stype == "pdf":
        if not file_path:
            raise ValueError("file_path is required for PDF source.")
        return extract_pdf(file_path)
    if stype == "pptx":
        if not file_path:
            raise ValueError("file_path is required for PPTX source.")
        return extract_pptx(file_path)
    if stype == "csv":
        if not file_path:
            raise ValueError("file_path is required for CSV source.")
        return extract_csv(file_path)
    if stype == "url":
        if not source_url:
            raise ValueError("source_url is required for URL source.")
        return extract_url(source_url)
    if stype == "youtube":
        if not source_url:
            raise ValueError("source_url is required for YouTube source.")
        return extract_youtube(source_url)
    if stype == "text":
        if not file_path:
            raise ValueError("file_path is required for text source.")
        return extract_text_file(file_path)
    raise ValueError(f"Unsupported source_type: {source_type}")


# ---------------------------------------------------------------------------
# 2. Chunking (Section 5.1 Step 3)
# ---------------------------------------------------------------------------


def chunk_records(records: list[dict[str, str]]) -> list[dict[str, Any]]:
    """
    Split normalized records into overlapping chunks (~600 chars, ~100 overlap)
    while preserving each record's `location_label`.
    """
    splitter = RecursiveCharacterTextSplitter(
        chunk_size=CHUNK_SIZE,
        chunk_overlap=CHUNK_OVERLAP,
        separators=["\n\n", "\n", ". ", " ", ""],
    )
    chunks: list[dict[str, Any]] = []
    chunk_index = 0
    for rec in records:
        pieces = splitter.split_text(rec["text"])
        for piece in pieces:
            cleaned = piece.strip()
            if not cleaned:
                continue
            chunks.append(
                {
                    "chunk_index": chunk_index,
                    "content": cleaned,
                    "location_label": rec["location_label"],
                }
            )
            chunk_index += 1
    return chunks


# ---------------------------------------------------------------------------
# 3. Local Ollama Embedding & LLM Helpers
# ---------------------------------------------------------------------------

EMBED_BATCH_SIZE = 8
OLLAMA_TIMEOUT = httpx.Timeout(180.0, connect=10.0)


def embed_texts_batch(texts: list[str]) -> list[list[float]]:
    """Call Ollama `/api/embed` using `nomic-embed-text` for a batch of texts."""
    if not texts:
        return []
    try:
        with httpx.Client(timeout=OLLAMA_TIMEOUT) as client:
            resp = client.post(
                f"{OLLAMA_BASE_URL}/api/embed",
                json={
                    "model": EMBED_MODEL,
                    "input": texts,
                    "keep_alive": "10m",
                },
            )
            resp.raise_for_status()
            data = resp.json()
    except httpx.TimeoutException as exc:
        raise RuntimeError(
            f"[embed] Ollama timed out after {OLLAMA_TIMEOUT.read}s while embedding {len(texts)} chunks with '{EMBED_MODEL}'."
        ) from exc
    except httpx.HTTPStatusError as exc:
        raise RuntimeError(
            f"[embed] Ollama HTTP {exc.response.status_code}: {exc.response.text[:300]}"
        ) from exc

    embeddings = data.get("embeddings")
    if not embeddings or len(embeddings) != len(texts):
        raise RuntimeError(
            f"[embed] Ollama count mismatch: expected {len(texts)}, got {len(embeddings or [])}"
        )
    return embeddings


def _ollama_chat_json(system_prompt: str, user_prompt: str) -> Any:
    """Invoke local Ollama `/api/chat` with JSON format mode enabled."""
    with httpx.Client(timeout=OLLAMA_TIMEOUT) as client:
        resp = client.post(
            f"{OLLAMA_BASE_URL}/api/chat",
            json={
                "model": CHAT_MODEL,
                "format": "json",
                "stream": False,
                "keep_alive": "10m",
                "options": {"temperature": 0.1},
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
            },
        )
        resp.raise_for_status()
        raw_content = resp.json().get("message", {}).get("content", "{}")
        return json.loads(raw_content)

# ---------------------------------------------------------------------------
# 4. Ingestion-Time Claim & Conflict Engine (Section 5.1 Step 4)
# ---------------------------------------------------------------------------

_NUMBER_RE = re.compile(r"\b\d+(?:\.\d+)?\b")
_ISO_DATE_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")


def _normalize_topic_key(raw_key: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "_", raw_key.lower().strip()).strip("_")
    return cleaned[:64] or "general_fact"


def extract_claims_from_chunks(
    chunks_with_ids: list[dict[str, Any]],
    default_doc_date: Optional[str],
    existing_topic_keys: Optional[list[str]] = None,
) -> list[dict[str, Any]]:
    """
    Fast ingestion-time atomic claim extraction that reuses existing notebook
    `topic_key`s so cross-document contradictions and supersessions align reliably.
    """
    if not chunks_with_ids:
        return []

    extracted_claims: list[dict[str, Any]] = []
    window_size = 15
    known_keys_hint = ""
    if existing_topic_keys:
        known_keys_hint = (
            "Existing topic_keys in this notebook (MUST reuse an exact match if the claim is about the same subject): "
            + ", ".join(sorted(set(existing_topic_keys))[:50])
            + "\n"
        )

    system_prompt = (
        "Extract up to 6 key atomic factual claims (numbers, limits, dates, versions, architecture decisions) "
        "from these passages.\n"
        f"{known_keys_hint}"
        "Return JSON: {\"claims\": [{\"chunk_id\": \"...\", \"topic_key\": \"snake_case_key\", "
        "\"claim_text\": \"concise fact\", \"effective_date\": \"YYYY-MM-DD or null\", \"confidence\": 0.9}]}. "
        "Skip boilerplate and filler."
    )

    for i in range(0, len(chunks_with_ids), window_size):
        batch = chunks_with_ids[i : i + window_size]
        formatted_passages = "\n\n".join(
            f"[chunk_id={item['chunk_id']}] ({item['location_label']}): {item['content'][:450]}"
            for item in batch
        )
        valid_ids = {item["chunk_id"] for item in batch}

        try:
            parsed = _ollama_chat_json(system_prompt, formatted_passages)
            raw_list = parsed.get("claims", []) if isinstance(parsed, dict) else []
        except Exception:
            continue

        for item in raw_list[:6]:
            if not isinstance(item, dict):
                continue
            c_id = item.get("chunk_id")
            c_text = str(item.get("claim_text", "")).strip()
            t_key = str(item.get("topic_key", "")).strip()
            if not c_text or not t_key:
                continue
            if c_id not in valid_ids:
                c_id = batch[0]["chunk_id"]

            eff_date = item.get("effective_date") or default_doc_date
            try:
                conf = float(item.get("confidence", 0.8))
            except (TypeError, ValueError):
                conf = 0.8

            extracted_claims.append(
                {
                    "chunk_id": c_id,
                    "topic_key": _normalize_topic_key(t_key),
                    "claim_text": c_text,
                    "effective_date": eff_date,
                    "confidence": max(0.0, min(1.0, conf)),
                }
            )

    return extracted_claims


def _is_newer_date(new_date: Optional[str], old_date: Optional[str]) -> bool:
    """Return True if `new_date` is strictly later than `old_date` (ISO-8601 prefix)."""
    if not new_date or not old_date:
        return False
    try:
        d_new = datetime.fromisoformat(new_date[:10])
        d_old = datetime.fromisoformat(old_date[:10])
        return d_new > d_old
    except ValueError:
        return new_date[:10] > old_date[:10]


def _classify_claim_pair(
    existing_claim: dict[str, Any],
    new_claim: dict[str, Any],
) -> tuple[str, str]:
    """
    Classify relationship between an existing claim and a newly ingested claim
    on the same `topic_key` as `SUPPORTS`, `SUPERSEDES`, or `CONFLICTS`.

    Combines deterministic numeric/date mismatch checks with local LLM classification
    per Section 5.1 Step 4.
    """
    old_text = existing_claim["claim_text"]
    new_text = new_claim["claim_text"]

    old_nums = set(_NUMBER_RE.findall(old_text))
    new_nums = set(_NUMBER_RE.findall(new_text))
    old_dates = set(_ISO_DATE_RE.findall(old_text))
    new_dates = set(_ISO_DATE_RE.findall(new_text))

    deterministic_mismatch = (
        (old_nums and new_nums and old_nums != new_nums)
        or (old_dates and new_dates and old_dates != new_dates)
    )

    # Fast-path deterministic supersession when numbers/dates differ AND new source has a newer doc_date
    if deterministic_mismatch and _is_newer_date(
        new_claim.get("effective_date"), existing_claim.get("effective_date")
    ):
        return (
            "SUPERSEDES",
            f"Newer document ({new_claim.get('effective_date')}) updates baseline value from {existing_claim.get('effective_date')}.",
        )

    system_prompt = (
        "Compare two factual claims sharing the same topic_key. "
        "Classify their relationship into exactly one of:\n"
        "- 'SUPPORTS': claims agree or provide compatible detail.\n"
        "- 'SUPERSEDES': Claim B explicitly replaces, updates, or deprecates Claim A (e.g., newer version/policy/date).\n"
        "- 'CONFLICTS': Claim A and Claim B contradict each other with incompatible numbers, dates, or rules.\n"
        "Return JSON: {\"relation_type\": \"SUPPORTS\"|\"SUPERSEDES\"|\"CONFLICTS\", \"reason\": \"one concise sentence\"}"
    )
    user_prompt = (
        f"Topic: {new_claim['topic_key']}\n"
        f"Claim A (existing, date={existing_claim.get('effective_date')}): {old_text}\n"
        f"Claim B (new, date={new_claim.get('effective_date')}): {new_text}"
    )

    try:
        res = _ollama_chat_json(system_prompt, user_prompt)
        rel = str(res.get("relation_type", "")).upper().strip()
        reason = str(res.get("reason", "")).strip() or "Detected across notebook sources."
        if rel in ("SUPPORTS", "SUPERSEDES", "CONFLICTS"):
            if rel == "SUPPORTS" and deterministic_mismatch:
                return (
                    "CONFLICTS",
                    f"Numeric/date mismatch detected ({sorted(old_nums)} vs {sorted(new_nums)}).",
                )
            return rel, reason
    except Exception:
        pass

    if deterministic_mismatch:
        return (
            "CONFLICTS",
            f"Conflicting numeric/date values detected ({sorted(old_nums)} vs {sorted(new_nums)}).",
        )
    return "SUPPORTS", "Consistent with existing claim."


def resolve_and_store_claims(
    conn,
    notebook_id: str,
    source_id: str,
    extracted_claims: list[dict[str, Any]],
) -> None:
    """
    Insert extracted claims into `claims`, compare against existing claims in the
    same `notebook_id`, classify into Replace (SUPERSEDES), Coexist (SUPPORTS/CONFLICTS),
    or Reject (REJECTED for low-confidence/unverified claims), and record edges.
    """
    now = utc_now_iso()

    for item in extracted_claims:
        new_claim_id = str(uuid.uuid4())
        topic_key = item["topic_key"]
        new_conf = float(item["confidence"])
        new_status = "REJECTED" if new_conf < 0.60 else "ACTIVE"

        existing_rows = conn.execute(
            """
            SELECT id, source_id, topic_key, claim_text, effective_date, status, confidence
            FROM claims
            WHERE notebook_id = ?
              AND topic_key = ?
              AND source_id != ?
              AND status IN ('ACTIVE', 'CONFLICTED')
            """,
            (notebook_id, topic_key, source_id),
        ).fetchall()

        pairwise_links: list[tuple[str, str, str]] = []

        for row in existing_rows:
            existing_dict = dict(row)
            rel_type, reason = _classify_claim_pair(existing_dict, item)

            # Reject low-confidence incoming claim when it contradicts a high-confidence baseline
            if (
                rel_type == "CONFLICTS"
                and new_conf < 0.70
                and float(existing_dict.get("confidence", 0.8)) >= 0.85
            ):
                new_status = "REJECTED"
                pairwise_links.append(
                    (existing_dict["id"], "REJECTS", f"Rejected low-confidence claim ({new_conf:.2f}): {reason}")
                )
                continue

            pairwise_links.append((existing_dict["id"], rel_type, reason))

            if new_status != "REJECTED":
                if rel_type == "CONFLICTS":
                    new_status = "CONFLICTED"
                    conn.execute(
                        "UPDATE claims SET status = 'CONFLICTED' WHERE id = ?",
                        (existing_dict["id"],),
                    )
                elif rel_type == "SUPERSEDES":
                    conn.execute(
                        "UPDATE claims SET status = 'SUPERSEDED' WHERE id = ?",
                        (existing_dict["id"],),
                    )

        conn.execute(
            """
            INSERT INTO claims (
                id, source_id, chunk_id, notebook_id, topic_key,
                claim_text, effective_date, status, confidence, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                new_claim_id,
                source_id,
                item["chunk_id"],
                notebook_id,
                topic_key,
                item["claim_text"],
                item.get("effective_date"),
                new_status,
                new_conf,
                now,
            ),
        )

        for existing_id, rel_type, reason in pairwise_links:
            conn.execute(
                """
                INSERT OR IGNORE INTO claim_conflicts (
                    id, notebook_id, claim_a_id, claim_b_id, relation_type, reason, resolved, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, 0, ?)
                """,
                (str(uuid.uuid4()), notebook_id, existing_id, new_claim_id, rel_type, reason, now),
            )

# ---------------------------------------------------------------------------
# 5. End-to-End Background Ingestion Pipeline (Section 5.1)
# ---------------------------------------------------------------------------


def process_source_ingestion(
    source_id: str,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> None:
    """
    Execute the full ingestion workflow for a queued source:
      QUEUED -> PROCESSING -> extract -> chunk -> embed in batches (with cancel checks)
      -> atomic SQLite + vec_chunks insert -> claim/conflict resolution -> READY (or FAILED/CANCELLED).
    """
    with db_session(db_path) as conn:
        row = conn.execute(
            """
            SELECT id, notebook_id, title, source_type, file_path, source_url, doc_date, cancel_requested
            FROM sources
            WHERE id = ?
            """,
            (source_id,),
        ).fetchone()

        if row is None or bool(row["cancel_requested"]):
            return

        source = dict(row)
        conn.execute(
            "UPDATE sources SET status = 'PROCESSING', progress = 10, updated_at = ? WHERE id = ?",
            (utc_now_iso(), source_id),
        )

    notebook_id: str = source["notebook_id"]

    try:
        # Step 2: Format-specific extraction with provenance locations
        records = extract_records(
            source_type=source["source_type"],
            file_path=source["file_path"],
            source_url=source["source_url"],
        )
        with db_session(db_path) as check_conn:
            if is_source_cancelled(check_conn, source_id):
                raise IngestionCancelledError("Source cancelled during extraction.")
        if not records:
            raise ValueError("No extractable text content found in source.")

        # Step 3a: Overlapping chunking (~600 chars, ~100 overlap)
        chunks = chunk_records(records)
        if not chunks:
            raise ValueError("Source produced zero non-empty chunks after splitting.")
        with db_session(db_path) as conn:
            if is_source_cancelled(conn, source_id):
                raise IngestionCancelledError("Source cancelled after chunking.")
            conn.execute(
                "UPDATE sources SET progress = 20, updated_at = ? WHERE id = ?",
                (utc_now_iso(), source_id),
            )

        # Step 3b: Batched Ollama embedding with mid-flight cancellation checks
        all_embeddings: list[list[float]] = []
        for start in range(0, len(chunks), EMBED_BATCH_SIZE):
            with db_session(db_path) as check_conn:
                if is_source_cancelled(check_conn, source_id):
                    raise IngestionCancelledError("Source cancelled or deleted during embedding.")

            batch_texts = [c["content"] for c in chunks[start : start + EMBED_BATCH_SIZE]]
            batch_vectors = embed_texts_batch(batch_texts)
            all_embeddings.extend(batch_vectors)
            pct = 20 + int(((start + len(batch_texts)) / len(chunks)) * 55)
            with db_session(db_path) as conn:
                if is_source_cancelled(conn, source_id):
                    raise IngestionCancelledError("Source cancelled during embedding.")
                conn.execute(
                    "UPDATE sources SET progress = ?, updated_at = ? WHERE id = ?",
                    (pct, utc_now_iso(), source_id),
                )

        # Check cancellation once more right before committing vectors
        with db_session(db_path) as check_conn:
            if is_source_cancelled(check_conn, source_id):
                raise IngestionCancelledError("Source cancelled before database commit.")

        # Step 3c: Insert chunks, vec_chunks, and chunk_vectors in a single transaction
        chunks_with_ids: list[dict[str, Any]] = []
        with db_session(db_path) as conn:
            if is_source_cancelled(conn, source_id):
                raise IngestionCancelledError("Source cancelled before chunk commit.")

            for chunk_obj, vec in zip(chunks, all_embeddings):
                c_id = insert_chunk_with_embedding(
                    conn=conn,
                    notebook_id=notebook_id,
                    source_id=source_id,
                    chunk_index=chunk_obj["chunk_index"],
                    content=chunk_obj["content"],
                    location_label=chunk_obj["location_label"],
                    embedding=vec,
                )
                chunks_with_ids.append(
                    {
                        "chunk_id": c_id,
                        "location_label": chunk_obj["location_label"],
                        "content": chunk_obj["content"],
                    }
                )
        with db_session(db_path) as conn:
            key_rows = conn.execute(
                "SELECT DISTINCT topic_key FROM claims WHERE notebook_id = ?",
                (notebook_id,),
            ).fetchall()
            existing_keys = [r["topic_key"] for r in key_rows]        

        # Step 4: Ingestion-time claim & conflict detection
        with db_session(db_path) as conn:
            if is_source_cancelled(conn, source_id):
                raise IngestionCancelledError("Source cancelled before claim extraction.")
            conn.execute(
                "UPDATE sources SET progress = 80, updated_at = ? WHERE id = ?",
                (utc_now_iso(), source_id),
            )

        extracted_claims = extract_claims_from_chunks(
            chunks_with_ids=chunks_with_ids,
            default_doc_date=source.get("doc_date"),
            existing_topic_keys=existing_keys,
        )

        with db_session(db_path) as conn:
            if is_source_cancelled(conn, source_id):
                raise IngestionCancelledError("Source cancelled before claim commit.")

            if extracted_claims:
                resolve_and_store_claims(
                    conn=conn,
                    notebook_id=notebook_id,
                    source_id=source_id,
                    extracted_claims=extracted_claims,
                )

            # Step 5: Flip status to READY
            conn.execute(
                "UPDATE sources SET status = 'READY', progress = 100, error_message = NULL, updated_at = ? WHERE id = ?",
                (utc_now_iso(), source_id),
            )

    except IngestionCancelledError:
        with db_session(db_path) as conn:
            conn.execute(
                "UPDATE sources SET status = 'CANCELLED', updated_at = ? WHERE id = ?",
                (utc_now_iso(), source_id),
            )
    except Exception as exc:
        with db_session(db_path) as conn:
            if not is_source_cancelled(conn, source_id):
                conn.execute(
                    """
                    UPDATE sources
                    SET status = 'FAILED', error_message = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (str(exc)[:500], utc_now_iso(), source_id),
                )