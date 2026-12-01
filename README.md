# Local Context Engine (My Context v3)

A **local-first, privacy-preserving chat and knowledge archive engine** built with `Python`, `FastAPI`, `SQLite`, and zero-build vanilla `HTML/CSS/JS`.

Designed for importing large unstructured AI conversation exports and local documents into an auditable archive where **plain Markdown files remain the authoritative long-term knowledge store** and **SQLite handles metadata, indexing, and human-in-the-loop review state**.

## Engineering Highlights

- **Local-First & Zero Cloud Lock-In**: Runs strictly on `127.0.0.1` (no external telemetry or cloud upload). Long-term knowledge lives in readable YAML-frontmatter Markdown files under `vault/`.
- **Idempotent Hash-Verified Ingestion**: Deduplicates repeated imports by source ID and SHA hash; preserves message branches, edits, and non-text attachment metadata without silently deleting missing batches.
- **Security & Integrity Guardrails**:
  - Session-scoped `X-CSRF-Token` validation for all mutating endpoints.
  - Strict origin, DNS-rebinding host, path-traversal, and ZIP-bomb pre-read checks.
  - Optimistic concurrency hash checks prevent overwriting external Markdown edits.
  - Snapshot backup + isolated-directory restore verification (`backup.py`).
- **Automated Verification Suite**: **113 automated unit & API workflow tests** covering ingestion, security boundaries, review state machines, conflict detection, and backup/restore integrity.
- **Reproducible Synthetic Demo**: Includes `scripts/demo.py` to spin up a self-contained demo archive with synthetic conversations, branches, edge cases, and candidate review payloads.

## Quick Start (Reproducible Synthetic Demo)

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
# macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt

# 1. Run the full automated test suite
python -m unittest discover -s tests -v

# 2. Generate a synthetic demo workspace and launch locally
python scripts/demo.py --root .local/demo
python -m app.cli serve --home .local/demo --allow-import .local/demo/example-input
```

Then open `http://127.0.0.1:8765` in your browser.

## CLI Commands

```bash
python -m app.cli doctor                 # Environment & storage health check
python -m app.cli reindex --home <dir>   # Rebuild SQLite index from authoritative Markdown
python -m app.cli backup  --home <dir>   # Create hash-verified snapshot backup
```

## Project Layout

```text
local-context-engine/
├── app/                 # FastAPI backend, SQLite store, importer, integrity & vanilla JS UI
├── scripts/             # Synthetic demo generator, launcher & workflow helpers
├── tests/               # 113 automated unit, security & end-to-end API tests
├── docs/                # Architecture spec (PRODUCT_SPEC_v3.md) & JSON schema
├── requirements.txt     # Python dependencies
├── start.ps1 / start.sh # Local launcher scripts
└── LICENSE              # MIT License
```

## Stack

`Python 3.11+` · `FastAPI` · `SQLite` · `PyYAML` · `jsonschema` · `Vanilla JS / HTML / CSS`
