
<div align="center">
  <img src="AppIcon.svg" alt="MetroMesh Logo" width="64" height="64" />
  <h1>MetroMesh</h1>
</div>

## Overview

**MetroMesh** is a native Windows desktop application for private, local-first document analysis and question answering. Users organize files, web pages, and YouTube videos into notebook-style workspaces, inspect extracted claims and contradictions in a visual memory graph, and query their sources with grounded, streaming answers powered by local Ollama models—keeping embeddings, metadata, and chat history strictly on-device.

---

## Key Features

* **100% Local AI & Storage:** Runs embeddings (`nomic-embed-text`) and chat synthesis (`qwen2.5-coder:7b` or any installed Ollama model) locally via Ollama, backed by an embedded SQLite + `sqlite-vec` database.
* **Multi-Format Ingestion:** Supports drag-and-drop or file-picker uploads for **PDF**, **DOCX**, **CSV**, **TXT**, and **Markdown**, alongside **web URL** extraction and **YouTube** transcript ingestion.
* **Conflict & Supersession Tracking:** Extracts factual claims during ingestion, flags contradictions across documents (**`CONFLICTS`**), and automatically marks outdated document revisions as **`SUPERSEDED`** while preserving historical provenance.
* **Visual Memory Graph:** Interactive graph view displaying extracted claims, supporting evidence, contradiction edges, and supersession lineage across active notebook sources.
* **Hybrid Retrieval Pipeline:** Combines 768-dimensional `sqlite-vec` cosine similarity search, exact SQL keyword matching, boundary chunk pinning, and regex-assisted contact extraction for reliable entity recall.
* **Hardware-Aware Model & Storage Management:** Detects local GPU VRAM and system RAM to recommend compatible Ollama models, supports in-app model downloads, and provides disk-usage visibility and workspace reset controls.
* **Live Turn Telemetry:** Streams responses via Server-Sent Events (SSE) with inline source citations, conflict cards, end-to-end response latency, and Ollama prompt/output token counts.

---

## Architecture

MetroMesh decouples its native WinUI 3 presentation layer from a local Python FastAPI worker over HTTP and SSE (`127.0.0.1:8000`):

```text
┌─────────────────────────────────────────────────────────────┐
│                WinUI 3 Desktop Client (.NET 10)             │
│  • Notebook & Source Lifecycle UI (ALL / CONFLICTS / SUPERSEDED)
│  • Streaming Conversation Timeline & Live Token/Latency HUD │
│  • Visual Memory Graph & Hardware-Aware Model Selector      │
└──────────────────────────────┬──────────────────────────────┘
                               │ HTTP + SSE (127.0.0.1:8000)
                               ▼
┌─────────────────────────────────────────────────────────────┐
│                   FastAPI Backend (Python)                  │
│  • Ingestion Pipeline: Extract → Chunk → Embed → Claim Diff │
│  • Hybrid RAG Engine: Vector + Keyword + Boundary + Claims  │
└──────────────┬───────────────────────────────┬──────────────┘
               │                               │ Local API (127.0.0.1:11434)
               ▼                               ▼
┌──────────────────────────────┐ ┌────────────────────────────┐
│     SQLite + sqlite-vec      │ │           Ollama           │
│  • notebooks & sources       │ │  • nomic-embed-text (768d) │
│  • chunks & vec_chunks       │ │  • qwen2.5-coder:7b (Chat) │
│  • claims & relationships    │ │  • Local model management  │
│  • chat_messages & citations │ └────────────────────────────┘
└──────────────────────────────┘

```

### How Ingestion Works

1. Uploaded files are saved under a notebook-scoped storage directory and queued as background ingestion tasks (`backend/main.py`).
2. Format-specific extractors (`backend/ingest.py`) parse text while preserving structural location metadata (PDF page numbers, DOCX paragraphs/tables/hyperlinks, CSV rows, and web/video sections).
3. Text is split into overlapping semantic chunks (~1,400 characters with 150-character overlap for general text, and a larger paragraph-aware window for `.docx` files) and embedded via Ollama (`nomic-embed-text`).
4. Factual claims are extracted and compared against existing notebook claims to record `SUPPORT`, `CONFLICT`, or `SUPERSEDED` edges. Older revisions matching a versioned filename stem or exceeding a `0.72` cosine similarity threshold are transitioned to `SUPERSEDED`.

### How Question Answering Works

1. Incoming prompts are embedded via Ollama and matched against active, `READY` sources in the current notebook using a hybrid retriever (`retrieve_hybrid_context` in `backend/main.py`):
* `sqlite-vec` cosine similarity search (`db.py`),
* case-insensitive keyword matching,
* contact-targeted pattern matching when contact details are requested,
* first and last chunk pinning from active sources.


2. Retrieved excerpts and relevant claim/conflict relationships are assembled into a grounded prompt instructing the model to cite source titles.
3. Responses stream back to the WinUI client over SSE (`token`, `cards`, `done`, and `error` events) and persist to `chat_messages`.

---

## Tech Stack

| Layer | Technologies |
| --- | --- |
| **Frontend** | C#, XAML, WinUI 3, Windows App SDK, .NET 10, `CommunityToolkit.Mvvm` |
| **Backend** | Python 3.11+, FastAPI, Uvicorn, Pydantic, HTTPX |
| **Database & Vectors** | SQLite (WAL mode), `sqlite-vec` (768-dim float vectors) |
| **Local LLM Runtime** | Ollama (`nomic-embed-text`, `qwen2.5-coder:7b`) |
| **Document Parsers** | PyMuPDF (`fitz`), `pandas`, `trafilatura`, `youtube-transcript-api`, `yt-dlp`, custom XML `.docx` parser |

---

## Repository Structure

```text
MetroMesh/
├── Frontend/                  # WinUI 3 desktop application (.NET 10)
│   ├── App.xaml.cs            # Backend process lifecycle & startup orchestration
│   ├── MainWindow.xaml(.cs)   # Main shell, drawers, graph & telemetry UI
│   ├── MainViewModel.cs       # MVVM state, source filters, model & chat logic
│   ├── BackendClient.cs       # Typed HTTP & SSE client for FastAPI
│   ├── BackendProcessTree.cs  # Child-process cleanup on app exit
│   └── MetroMesh.csproj       # WinUI 3 project & packaging configuration
├── backend/                   # Python FastAPI service & RAG engine
│   ├── main.py                # REST/SSE endpoints, hybrid retrieval & hardware checks
│   ├── ingest.py              # Multi-format extraction, chunking, embeddings & claim diffing
│   ├── db.py                  # SQLite schema, sqlite-vec queries & graph persistence
│   └── test_retrieval.py      # Backend retrieval test suite
├── req.txt                    # Python dependencies
├── setup.ps1                  # Environment setup helper script
└── metromesh-logo.svg         # Application icon

```

---

## Getting Started

### Prerequisites

* **Windows 10 (1809+) or Windows 11**
* **[.NET 10 SDK](https://dotnet.microsoft.com/)** (with Windows App SDK workload)
* **[Python 3.11+](https://www.python.org/)**
* **[Ollama](https://ollama.com/)** installed and available on your `PATH`

### 1. Pull Required Ollama Models

```powershell
ollama pull nomic-embed-text
ollama pull qwen2.5-coder:7b

```

*(You can also override the default chat model via the `OLLAMA_CHAT_MODEL` environment variable or download additional models directly inside the app.)*

### 2. Set Up the Python Backend

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r req.txt

```

### 3. Build & Run the Application

When launched, `MetroMesh.exe` automatically checks `[http://127.0.0.1:8000](http://127.0.0.1:8000)` and spawns the FastAPI backend (and Ollama if needed) in the background:

```powershell
# Run the WinUI 3 client directly
dotnet run --project .\Frontend\MetroMesh.csproj

```

To start the backend manually for API development or testing:

```powershell
cd backend
uvicorn main:app --host 127.0.0.1 --port 8000

```

To run backend retrieval tests:

```powershell
pytest backend/test_retrieval.py

```

---

## Operational Notes

* **Network Scope:** The backend binds exclusively to `127.0.0.1:8000` without user authentication and is intended solely for local desktop execution.
* **Offline vs. External Sources:** All embeddings, vector search, and LLM inference run locally via Ollama; ingesting web URLs or YouTube links requires internet access to fetch remote content.
* **Session Telemetry:** Latency and token metrics (`prompt_eval_count` / `eval_count`) are displayed live on each completed turn via SSE and are not persisted in historical `chat_messages` rows.

Most of the code was generated with AI assistance. I specified the architecture and features, then integrated, ran and tested the system. 
