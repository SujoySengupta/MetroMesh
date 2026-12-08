"""
MemoryMesh — Ingestion, Embedding & Claim Conflict Engine (ingest.py)

Strictly implements Section 5.1 & Section 7 of the specification:
1. Format-specific extraction with provenance labels:
   - PDF (`pymupdf` / `fitz`): `Page {n}`
   - DOCX (WordprocessingML): `Paragraph {n}`
   - CSV (`pandas`): `Row {n}`
   - Web URL (`trafilatura`): `Section {n}`
   - YouTube (`youtube-transcript-api`): `MM:SS`
   - Plain Text / Markdown (`text`): `Section {n}`
2. Overlapping chunking via `RecursiveCharacterTextSplitter` (~1,400 chars, ~150 overlap).
3. Batched embedding via Ollama (`nomic-embed-text`) with `cancel_requested` checks
   between batches so deleted files abort immediately.
4. Atomic SQLite + `sqlite-vec` insertion via `db.insert_chunk_with_embedding`.
5. Ingestion-time atomic claim extraction and pairwise conflict/supersession
   resolution (`SUPPORTS`, `SUPERSEDES`, `CONFLICTS`) stored in `claims` and
   `claim_conflicts`.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import struct
import time
import uuid
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, unquote, urlparse
import xml.etree.ElementTree as ET

import fitz  # pymupdf
import httpx
import pandas as pd
import trafilatura
import yt_dlp
from langchain_text_splitters import RecursiveCharacterTextSplitter
from youtube_transcript_api import YouTubeTranscriptApi

from db import (
    DEFAULT_DB_PATH,
    db_session,
    insert_chunk_with_embedding,
    is_source_cancelled,
    utc_now_iso,
)

OLLAMA_BASE_URL = os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434")
EMBED_MODEL = "nomic-embed-text"
CHAT_MODEL = os.getenv("OLLAMA_CHAT_MODEL", "qwen2.5-coder:7b")
logger = logging.getLogger(__name__)

CHUNK_SIZE = 1400
CHUNK_OVERLAP = 150
DOCX_CHUNK_SIZE = 1800
DOCX_CHUNK_OVERLAP = 250
YOUTUBE_ENGLISH_LANGUAGES = ("en", "en-US", "en-IN", "en-GB")


class IngestionCancelledError(Exception):
    """Raised when `cancel_requested = 1` is detected mid-ingestion."""


def _normalized_source_stem(title: str) -> str:
    stem = Path(title).stem
    previous_stem = None
    while stem != previous_stem:
        previous_stem = stem
        stem = re.sub(
            r"[\s_-]*(?:v\d+|final|updates?|revised?|new|copy|\(\d+\))$",
            "",
            stem,
            flags=re.IGNORECASE,
        )
    return stem.strip().casefold()


def _cosine_similarity(first: list[float], second: tuple[float, ...]) -> float:
    if len(first) != len(second):
        raise ValueError("Cannot compare embeddings with different dimensions.")
    first_norm = math.sqrt(math.fsum(value * value for value in first))
    second_norm = math.sqrt(math.fsum(value * value for value in second))
    if first_norm == 0.0 or second_norm == 0.0:
        return 0.0
    dot_product = math.fsum(a * b for a, b in zip(first, second))
    return dot_product / (first_norm * second_norm)


def _source_has_semantic_overlap(
    conn,
    source_id: str,
    new_embeddings: list[list[float]],
    threshold: float = 0.72,
) -> bool:
    rows = conn.execute(
        """
        SELECT vec.embedding
        FROM chunk_vectors cv
        JOIN vec_chunks vec ON vec.rowid = cv.vec_rowid
        WHERE cv.source_id = ?
        """,
        (source_id,),
    ).fetchall()
    for row in rows:
        old_embedding = struct.unpack("<768f", row["embedding"])
        if any(
            _cosine_similarity(new_embedding, old_embedding) >= threshold
            for new_embedding in new_embeddings
        ):
            return True
    return False


def _supersede_matching_sources(
    conn,
    notebook_id: str,
    new_source_id: str,
    new_title: str,
    new_embeddings: list[list[float]],
) -> list[str]:
    new_source = conn.execute(
        "SELECT created_at FROM sources WHERE id = ? AND notebook_id = ?",
        (new_source_id, notebook_id),
    ).fetchone()
    if new_source is None:
        raise ValueError(f"Source '{new_source_id}' was not found in notebook '{notebook_id}'.")

    older_sources = conn.execute(
        """
        SELECT id, title
        FROM sources
        WHERE notebook_id = ?
          AND id != ?
          AND status = 'READY'
          AND is_active = 1
          AND created_at < ?
        ORDER BY created_at ASC, id ASC
        """,
        (notebook_id, new_source_id, new_source["created_at"]),
    ).fetchall()

    new_stem = _normalized_source_stem(new_title)
    superseded_ids: list[str] = []
    now = utc_now_iso()
    for old_source in older_sources:
        old_stem = _normalized_source_stem(old_source["title"])
        if (
            (new_stem and new_stem == old_stem)
            or _source_has_semantic_overlap(
                conn,
                old_source["id"],
                new_embeddings,
            )
        ):
            conn.execute(
                "UPDATE sources SET status = 'SUPERSEDED', updated_at = ? WHERE id = ?",
                (now, old_source["id"]),
            )
            superseded_ids.append(old_source["id"])
    return superseded_ids


# ---------------------------------------------------------------------------
# 1. Format-Specific Extractors (Section 5.1 Step 2)
# ---------------------------------------------------------------------------


def _replace_control_characters(text: str) -> str:
    return re.sub(
        r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]",
        " ",
        text.replace("\xa0", " "),
    )


def _sanitize_for_embedding(text: str, max_chars: int = 1800) -> str:
    cleaned = _replace_control_characters(text)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:max_chars]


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


def extract_docx_text(file_path: str | Path) -> str:
    """Extract Word text, DrawingML text, and contact links from a DOCX."""
    path = Path(file_path)
    if path.suffix.lower() == ".doc":
        raise ValueError(
            "Legacy binary .doc format is not supported. "
            "Please save as .docx in Word and re-upload."
        )

    word_namespace = (
        "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    )
    drawingml_namespace = (
        "{http://schemas.openxmlformats.org/drawingml/2006/main}"
    )
    office_relationship_namespace = (
        "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
    )
    package_relationship_namespace = (
        "{http://schemas.openxmlformats.org/package/2006/relationships}"
    )
    text_blocks: list[str] = []
    try:
        with zipfile.ZipFile(path, "r") as archive:
            names = archive.namelist()
            if "word/document.xml" not in names:
                raise ValueError(
                    "Invalid .docx archive: missing word/document.xml."
                )
            xml_targets = [
                name
                for name in names
                if name.startswith("word/") and name.endswith(".xml")
            ]
            xml_targets.sort(
                key=lambda name: (name != "word/document.xml", name)
            )
            relationship_targets: dict[str, dict[str, str]] = {}
            contact_links: list[str] = []
            seen_contact_links: set[str] = set()

            for relationship_name in names:
                if not (
                    relationship_name.startswith("word/")
                    and relationship_name.endswith(".rels")
                ):
                    continue
                relationships_root = ET.fromstring(
                    archive.read(relationship_name)
                )
                part_name = relationship_name.replace(
                    "/_rels/", "/", 1
                )[:-5]
                part_targets: dict[str, str] = {}
                for relationship in relationships_root.iter(
                    f"{package_relationship_namespace}Relationship"
                ):
                    relationship_id = relationship.get("Id")
                    raw_target = relationship.get("Target")
                    if not raw_target:
                        continue

                    target = unquote(raw_target).strip()
                    target_scheme = target.partition(":")[0].casefold()
                    if target_scheme in {"mailto", "tel"}:
                        label = "Email" if target_scheme == "mailto" else "Phone"
                        contact = f"{label}: {target.partition(':')[2].strip()}"
                        contact_key = contact.casefold()
                        if contact.partition(":")[1].strip() and (
                            contact_key not in seen_contact_links
                        ):
                            seen_contact_links.add(contact_key)
                            contact_links.append(contact)
                    elif (
                        relationship_id
                        and relationship.get("TargetMode", "").casefold()
                        == "external"
                    ):
                        part_targets[relationship_id] = target

                relationship_targets[part_name] = part_targets

            if contact_links:
                text_blocks.append(
                    "Document Contact Hyperlinks:\n" + "\n".join(contact_links)
                )

            for xml_name in xml_targets:
                root = ET.fromstring(archive.read(xml_name))
                external_links = relationship_targets.get(xml_name, {})
                for paragraph in root.iter():
                    if paragraph.tag == f"{word_namespace}p":
                        text_tag = f"{word_namespace}t"
                    elif paragraph.tag == f"{drawingml_namespace}p":
                        text_tag = f"{drawingml_namespace}t"
                    else:
                        continue
                    runs = [
                        text_node.text
                        for text_node in paragraph.iter(text_tag)
                        if text_node.text
                    ]
                    line = "".join(runs).replace("\xa0", " ").strip()
                    link_targets: list[str] = []
                    for hyperlink in paragraph.iter(f"{word_namespace}hyperlink"):
                        relationship_id = hyperlink.get(
                            f"{office_relationship_namespace}id"
                        )
                        target = external_links.get(relationship_id or "")
                        if target and target not in line:
                            link_targets.append(target)
                    if link_targets:
                        line = f"{line} {' '.join(link_targets)}".strip()
                    if line:
                        text_blocks.append(line)
    except zipfile.BadZipFile as exc:
        raise ValueError(f"Invalid or corrupted .docx archive: {exc}") from exc
    except ET.ParseError as exc:
        raise ValueError(f"Invalid or corrupted .docx XML: {exc}") from exc

    combined = "\n".join(text_blocks).strip()
    if not combined:
        raise ValueError("No readable text found in the Word document.")
    return combined


def extract_docx(file_path: str | Path) -> list[dict[str, str]]:
    """Extract DOCX paragraphs with paragraph provenance labels."""
    return [
        {"text": paragraph, "location_label": f"Paragraph {number}"}
        for number, paragraph in enumerate(
            extract_docx_text(file_path).splitlines(),
            start=1,
        )
        if paragraph.strip()
    ]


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


def _extract_youtube_video_id(url: str) -> Optional[str]:
    """Extract a video ID from standard, short, shorts, embed, and live URLs."""
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").lower()
    if host == "youtu.be" or host.endswith(".youtu.be"):
        return parsed.path.lstrip("/").split("/")[0] or None
    if (
        host == "youtube.com"
        or host.endswith(".youtube.com")
        or host == "youtube-nocookie.com"
    ):
        if parsed.path == "/watch":
            return parse_qs(parsed.query).get("v", [None])[0]
        for prefix in ("/shorts/", "/embed/", "/live/", "/v/"):
            if parsed.path.startswith(prefix):
                return parsed.path[len(prefix):].split("/")[0] or None
    return None


def _fetch_youtube_metadata(source_url: str, video_id: str) -> tuple[str, str]:
    fallback_title = f"YouTube Video ({video_id})"
    title = fallback_title
    description = ""
    try:
        options = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "noplaylist": True,
            "socket_timeout": 8,
        }
        with yt_dlp.YoutubeDL(options) as youtube_dl:
            info = youtube_dl.extract_info(source_url, download=False)
        if isinstance(info, dict):
            title = str(info.get("title") or title).strip()
            description = str(info.get("description") or "").strip()
    except Exception as exc:
        logger.warning(
            "yt-dlp metadata lookup failed for video %s: %s", video_id, exc
        )

    if description:
        return title, description

    try:
        response = httpx.get(
            "https://www.youtube.com/oembed",
            params={
                "url": f"https://www.youtube.com/watch?v={video_id}",
                "format": "json",
            },
            timeout=8.0,
        )
        response.raise_for_status()
        title = str(response.json().get("title") or title).strip()
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("YouTube oEmbed lookup failed for video %s: %s", video_id, exc)

    try:
        response = httpx.get(source_url, timeout=8.0, follow_redirects=True)
        response.raise_for_status()
        metadata = trafilatura.extract_metadata(response.text)
        if metadata:
            if title == fallback_title and metadata.title:
                title = metadata.title.strip()
            description = (metadata.description or "").strip()
    except Exception as exc:
        logger.warning(
            "YouTube page metadata lookup failed for video %s: %s", video_id, exc
        )

    return title or fallback_title, description


def _fetch_youtube_snippets(video_id: str) -> list[Any]:
    api = YouTubeTranscriptApi()
    transcript_list = None
    listing_error: Optional[Exception] = None

    if hasattr(api, "list"):
        try:
            transcript_list = api.list(video_id)
        except Exception as exc:
            listing_error = exc
    elif hasattr(YouTubeTranscriptApi, "list_transcripts"):
        try:
            transcript_list = YouTubeTranscriptApi.list_transcripts(video_id)
        except Exception as exc:
            listing_error = exc

    if transcript_list is not None:
        lookup_errors: list[Exception] = []
        for method_name in (
            "find_manually_created_transcript",
            "find_generated_transcript",
        ):
            finder = getattr(transcript_list, method_name, None)
            if finder is None:
                continue
            try:
                transcript = finder(list(YOUTUBE_ENGLISH_LANGUAGES))
                snippets = list(transcript.fetch())
                if snippets:
                    return snippets
                lookup_errors.append(RuntimeError("Transcript was empty."))
            except Exception as exc:
                lookup_errors.append(exc)

        transcript = None
        try:
            transcript = transcript_list.find_transcript(
                list(YOUTUBE_ENGLISH_LANGUAGES)
            )
        except Exception as exc:
            lookup_errors.append(exc)
            try:
                transcript = next(iter(transcript_list))
            except Exception as iteration_error:
                lookup_errors.append(iteration_error)

        if transcript is not None:
            language_code = getattr(transcript, "language_code", "")
            if language_code not in YOUTUBE_ENGLISH_LANGUAGES:
                if getattr(transcript, "is_translatable", False):
                    transcript = transcript.translate("en")
                else:
                    lookup_errors.append(
                        RuntimeError(
                            f"Transcript language {language_code!r} cannot be translated."
                        )
                    )
                    transcript = None
            if transcript is not None:
                try:
                    snippets = list(transcript.fetch())
                    if snippets:
                        return snippets
                    lookup_errors.append(RuntimeError("Transcript was empty."))
                except Exception as exc:
                    lookup_errors.append(exc)

        if lookup_errors:
            listing_error = lookup_errors[-1]

    if hasattr(api, "fetch"):
        try:
            return list(api.fetch(video_id, languages=YOUTUBE_ENGLISH_LANGUAGES))
        except Exception as exc:
            listing_error = exc

    legacy_get_transcript = getattr(YouTubeTranscriptApi, "get_transcript", None)
    if legacy_get_transcript is not None:
        try:
            return list(
                legacy_get_transcript(
                    video_id, languages=list(YOUTUBE_ENGLISH_LANGUAGES)
                )
            )
        except Exception as exc:
            listing_error = exc

    if listing_error:
        raise RuntimeError(
            f"Could not fetch YouTube captions: {listing_error}"
        ) from listing_error
    raise RuntimeError("The installed YouTube transcript API has no supported fetch method.")


def _format_mm_ss(seconds: float) -> str:
    total = max(0, int(seconds))
    mins, secs = divmod(total, 60)
    return f"{mins:02d}:{secs:02d}"


def extract_youtube_text(source_url: str) -> tuple[str, str]:
    """Return a clean title and transcript or metadata fallback for a YouTube URL."""
    video_id = _extract_youtube_video_id(source_url)
    if not video_id:
        raise ValueError(f"Could not parse YouTube video ID from URL: {source_url}")

    title, description = _fetch_youtube_metadata(source_url, video_id)
    transcript_lines: list[str] = []
    try:
        for snippet in _fetch_youtube_snippets(video_id):
            if isinstance(snippet, dict):
                raw_text = snippet.get("text", "")
                start = snippet.get("start", 0)
            else:
                raw_text = getattr(snippet, "text", "")
                start = getattr(snippet, "start", 0)
            text = re.sub(
                r"\s+", " ", _replace_control_characters(str(raw_text))
            ).strip()
            if text:
                transcript_lines.append(f"[{_format_mm_ss(float(start))}] {text}")
    except Exception as exc:
        logger.warning("YouTube captions unavailable for %s: %s", video_id, exc)

    if transcript_lines:
        text = (
            f"Video Title: {title}\n"
            f"Source URL: {source_url}\n\n"
            "Transcript:\n"
            + "\n".join(transcript_lines)
        )
    else:
        fallback_description = description or (
            "Captions and a video description were unavailable."
        )
        text = (
            f"Video Title: {title}\n"
            f"Source URL: {source_url}\n\n"
            f"Description:\n{fallback_description}"
        )
    return title, text


def extract_youtube(source_url: str) -> list[dict[str, str]]:
    title, text = extract_youtube_text(source_url)
    location = "Transcript" if "Transcript:\n" in text else "Video description"
    return [{"text": text, "location_label": f"{location}: {title}"}]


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
    if stype == "docx":
        if not file_path:
            raise ValueError("file_path is required for DOCX source.")
        return extract_docx(file_path)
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
    Split normalized records into overlapping chunks (~1,400 chars, ~150 overlap)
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
        normalized_text = _replace_control_characters(rec["text"])
        pieces = splitter.split_text(normalized_text)
        for piece in pieces:
            cleaned = _sanitize_for_embedding(piece)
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


def chunk_document_text(
    text: str,
    max_chars: int = DOCX_CHUNK_SIZE,
    overlap: int = DOCX_CHUNK_OVERLAP,
) -> list[str]:
    """Merge paragraphs into semantic chunks with bounded size and overlap."""
    if max_chars <= 0 or overlap < 0 or overlap >= max_chars:
        raise ValueError(
            "max_chars must be positive and overlap must be smaller than max_chars."
        )

    paragraphs = [part.strip() for part in text.split("\n\n") if part.strip()]
    if len(paragraphs) <= 1:
        paragraphs = [line.strip() for line in text.splitlines() if line.strip()]

    chunks: list[str] = []
    current = ""
    step = max_chars - overlap

    for paragraph in paragraphs:
        if len(paragraph) > max_chars:
            if current:
                chunks.append(current)
            windows = [
                paragraph[start : start + max_chars].strip()
                for start in range(0, len(paragraph), step)
            ]
            chunks.extend(window for window in windows[:-1] if window)
            current = windows[-1] if windows else ""
            continue

        if not current:
            current = paragraph
        elif len(current) + len(paragraph) + 2 <= max_chars:
            current = f"{current}\n\n{paragraph}"
        else:
            chunks.append(current)
            tail = current[-overlap:] if overlap else ""
            if tail and len(tail) + len(paragraph) + 2 <= max_chars:
                current = f"{tail}\n\n{paragraph}"
            else:
                current = paragraph

    if current:
        chunks.append(current)
    return chunks


def _chunk_docx_records(records: list[dict[str, str]]) -> list[dict[str, Any]]:
    """Chunk DOCX paragraphs together and retain paragraph-range provenance."""
    paragraphs = [
        record["text"].strip()
        for record in records
        if record["text"].strip()
    ]
    if not paragraphs:
        return []

    full_text = "\n\n".join(paragraphs)
    text_chunks = chunk_document_text(full_text)

    paragraph_ranges: list[tuple[int, int, int]] = []
    offset = 0
    for paragraph_number, paragraph in enumerate(paragraphs, start=1):
        paragraph_ranges.append((offset, offset + len(paragraph), paragraph_number))
        offset += len(paragraph) + 2

    chunks: list[dict[str, Any]] = []
    search_from = 0
    for chunk_index, content in enumerate(text_chunks):
        start = full_text.find(content, search_from)
        if start < 0:
            start = full_text.find(content)
        end = start + len(content) if start >= 0 else -1
        paragraph_numbers = [
            number
            for paragraph_start, paragraph_end, number in paragraph_ranges
            if start >= 0 and paragraph_start < end and paragraph_end > start
        ]
        if paragraph_numbers:
            first, last = paragraph_numbers[0], paragraph_numbers[-1]
            location_label = (
                f"Paragraph {first}"
                if first == last
                else f"Paragraphs {first}-{last}"
            )
        else:
            location_label = "Document"

        chunks.append(
            {
                "chunk_index": chunk_index,
                "content": _sanitize_for_embedding(content, max_chars=DOCX_CHUNK_SIZE),
                "location_label": location_label,
            }
        )
        if start >= 0:
            search_from = max(start + 1, end - DOCX_CHUNK_OVERLAP)

    return [chunk for chunk in chunks if chunk["content"]]


# ---------------------------------------------------------------------------
# 3. Local Ollama Embedding & LLM Helpers
# ---------------------------------------------------------------------------

EMBED_BATCH_SIZE = 8
OLLAMA_TIMEOUT = httpx.Timeout(180.0, connect=10.0)
EMBED_TIMEOUT = httpx.Timeout(60.0, connect=10.0)
EMBED_RETRIES = 3


def embed_texts_batch(texts: list[str]) -> list[list[float]]:
    """Call Ollama `/api/embed` using `nomic-embed-text` for a batch of texts."""
    if not texts:
        return []
    safe_texts = [_sanitize_for_embedding(text) for text in texts]
    if any(not text for text in safe_texts):
        raise ValueError("Cannot embed an empty text chunk.")

    last_error: Optional[Exception] = None
    with httpx.Client(timeout=EMBED_TIMEOUT) as client:
        for attempt in range(1, EMBED_RETRIES + 1):
            try:
                resp = client.post(
                    f"{OLLAMA_BASE_URL}/api/embed",
                    json={
                        "model": EMBED_MODEL,
                        "input": safe_texts,
                        "keep_alive": "10m",
                    },
                )
                resp.raise_for_status()
            except httpx.HTTPStatusError as exc:
                status_code = exc.response.status_code
                if status_code not in (408, 425, 429) and status_code < 500:
                    raise RuntimeError(
                        f"[embed] Ollama HTTP {exc.response.status_code}: {exc.response.text[:300]}"
                    ) from exc
                last_error = exc
            except (httpx.TimeoutException, httpx.RequestError) as exc:
                last_error = exc
            else:
                embeddings = resp.json().get("embeddings")
                if not embeddings or len(embeddings) != len(safe_texts):
                    raise RuntimeError(
                        "[embed] Ollama count mismatch: "
                        f"expected {len(safe_texts)}, got {len(embeddings or [])}"
                    )
                return embeddings

            if attempt < EMBED_RETRIES:
                time.sleep(0.8 * attempt)

    raise RuntimeError(
        f"[embed] Ollama failed after {EMBED_RETRIES} attempts: {last_error}"
    ) from last_error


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

        # Step 3a: Merge DOCX paragraphs into larger semantic chunks.
        if source["source_type"].lower().strip() == "docx":
            chunks = _chunk_docx_records(records)
        else:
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

            _supersede_matching_sources(
                conn=conn,
                notebook_id=notebook_id,
                new_source_id=source_id,
                new_title=source["title"],
                new_embeddings=all_embeddings,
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