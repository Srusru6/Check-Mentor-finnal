# Check-Mentor

**Turn a folder of PDFs into an academic profile report — fully automated.**

Check-Mentor ingests a professor's publications (single PDF, directory, ZIP, or JSON
manifest), parses them into clean Markdown, enriches the metadata through Crossref
and arXiv, runs three LLM-powered analysis workflows, and writes a coherent report
in your target language.

[中文说明](README.zh-CN.md)

---

## Highlights

- **One command, PDF to report** — no manual Markdown preparation.
- **Structure-aware parsing** — `pymupdf4llm` first, PyMuPDF fallback, optional
  MinerU OCR for scanned PDFs.
- **Automatic metadata enrichment** — DOI / arXiv ID detection, Crossref and arXiv
  lookups, offline mode available.
- **Cost-aware two-tier LLMs** — a cheaper/faster *front* model handles per-paper
  analysis, clustering, and scoring; a stronger *final* model handles synthesis,
  the report body, and translation.
- **Three analysis workflows** — professor contributions, field hot topics, and
  undergraduate project ideas.
- **Extensible input adapter registry** — add a new format by implementing one class.
- **Content-addressed caching** — PDF conversion results are cached by SHA-1 and
  reused across runs.

## How It Works

```
 PDF file / directory / ZIP / manifest JSON
                     │
                     ▼
        core/ingestion.py  ·  input adapters
        parse → deduplicate → enrich metadata
                     │
                     ▼
 data/<teacher>/{main,ref1,cited}/*.md + metadata_items.json
                     │
                     ▼
        core/workflow_orchestrator.py
        ┌──────────────────────────────────────────┐
        │ Workflow 1 — contribution analysis       │
        │ Workflow 2 — field hot topics            │  front model
        │ Workflow 3 — undergraduate project ideas │
        └──────────────────────────────────────────┘
                     │
                     ▼  final model (synthesis + translation)
        output/<teacher>_final_report.md
```

## Requirements

- Python **3.10+** (tested on 3.12, Windows 11)
- An API key for an OpenAI-compatible chat endpoint
- Optional: `MINERU_TOKEN` for OCR of scanned PDFs

## Installation

```bash
git clone https://github.com/Srusru6/Check-Mentor-finnal.git
cd Check-Mentor-finnal

python -m venv .venv
# Windows
.venv\Scripts\activate
# macOS / Linux
# source .venv/bin/activate

pip install -r requirements.txt
```

On Windows, `setup_windows_env.bat` creates the virtual environment and installs
dependencies automatically.

## Configuration

Copy the template and edit it:

```bash
cp .env.example .env
```

```ini
OPENAI_API_KEY="sk-..."
OPENAI_API_BASE="https://api.openai.com/v1"

LLM_MODEL_FRONT="gpt-4.1-mini"   # per-paper analysis / clustering / scoring
LLM_MODEL_FINAL="gpt-4.1"        # synthesis / report body / translation
LLM_MODEL="gpt-4.1"              # legacy default
LLM_FALLBACK_MODEL="gpt-4.1-mini" # retry on parse/API failure
LLM_TEMPERATURE="0.3"
```

Any OpenAI-compatible gateway works; set `OPENAI_API_BASE` accordingly and use
that gateway's model identifiers.

| Variable | Required | Default | Purpose |
|---|---|---|---|
| `OPENAI_API_KEY` | Yes | — | Chat completion key |
| `OPENAI_API_BASE` | No | `https://api.openai.com/v1` | OpenAI-compatible endpoint |
| `LLM_MODEL_FRONT` | No | `LLM_MODEL` | Front model |
| `LLM_MODEL_FINAL` | No | `LLM_MODEL` | Final model |
| `LLM_MODEL` | No | `gpt-4.1-mini` | Legacy default model |
| `LLM_FALLBACK_MODEL` | No | — | Retry model on the same endpoint |
| `LLM_TEMPERATURE` | No | `0.3` | Sampling temperature |
| `GEMINI_API_KEY` | No | — | Optional synthesis-first model |
| `DASHSCOPE_API_KEY` | No | — | Optional fallback when `LLM_FALLBACK_MODEL` is empty |
| `MINERU_TOKEN` | No | — | OCR for scanned PDFs |
| `CHECK_MENTOR_OFFLINE` | No | — | `1` disables Crossref / arXiv lookups |

`.env` is git-ignored. Never commit real credentials.

## Quick Start: PDF → Report

```bash
# Single PDF
python main.py pdf --input "papers/zhang_san.pdf" --teacher "Zhang San"

# A directory (recursed; main/, ref1/, cited/ subfolders set paper roles)
python main.py pdf --input "papers/zhang_san" --teacher "Zhang San"

# Quick smoke run with a reduced paper set
python main.py pdf --input "papers/zhang_san" --teacher "Zhang San" --test-mode

# Force re-parsing and overwrite generated Markdown
python main.py pdf --input "papers/zhang_san" --teacher "Zhang San" --force

# Scanned PDFs: configure MINERU_TOKEN, then
python main.py pdf --input "papers/scans" --teacher "Zhang San" --use-mineru auto
```

### Output

| Path | Contents |
|---|---|
| `output/<teacher>_final_report.md` | Final report |
| `output/<teacher>_report_run.json` | Run summary (counts, input, timestamps) |
| `data/<teacher>/main/` | Core publications (Markdown) |
| `data/<teacher>/ref1/` | Related reference papers |
| `data/<teacher>/cited/` | Candidate papers for project ideas |
| `data/<teacher>/metadata_items.json` | Enriched metadata |
| `data/<teacher>/ingestion_manifest.json` | Ingestion record |

Existing manually curated Markdown files are preserved unless `--force` is used.

### Supported Inputs

| Input | Behavior |
|---|---|
| `.pdf` | Parsed as a single `main` paper |
| `.txt` / `.md` | Used directly as paper text |
| Directory | Recursed; `main/`, `ref1/`, `cited/` set roles (others default to `main`) |
| Directory of `.md` / `.txt` | Used directly as paper text, no PDF parsing |
| `.zip` | Extracted to a temporary directory, then handled as a directory |
| `.json` manifest | See the three accepted shapes below |
| `raw_data/` submission | `.zip` or directory containing `submission.json` (see below) |

Manifest shapes:

```json
{"teacher": "Zhang San", "papers": [{"path": "a.pdf", "role": "main"}]}
```

```json
{"main": ["a.pdf"], "ref1": ["b.pdf"], "cited": ["c.pdf"]}
```

```json
["a.pdf", "b.pdf"]
```

### Teacher Submission Bundles (`raw_data/`)

Submissions dropped into `raw_data/` use the following structure:

```
raw_data/
└── submission-CM-20261201-F5E06622.zip
    └── CM-20261201-F5E06622/
        ├── submission.json   # teacher info, publications, research description
        ├── papers/           # optional PDFs, matched to publications
        └── summary.md
```

```bash
# A single submission ZIP
python main.py pdf --input "raw_data/submission-CM-20261201-F5E06622.zip"

# The raw_data folder itself (works when it contains exactly one submission)
python main.py pdf --input "raw_data"
```

The teacher name is read from `submission.json` automatically. For publications
without a PDF, the title, source URL, and the teacher's importance statement are
used as the paper content; DOI / arXiv IDs are extracted from the URLs. If
`papers/` contains PDFs, they are matched to publications by DOI, arXiv ID, or
title. Passing a folder with multiple submissions requires selecting one
explicitly.

### Adding a New Input Format

All formats go through the adapter registry in
[`core/ingestion.py`](core/ingestion.py). Implement `can_handle` and `discover`,
then register the adapter — the analysis and reporting layers remain unchanged:

```python
from core.ingestion import SourcePaper, register_adapter

class DocxAdapter:
    name = "docx"

    def can_handle(self, path):
        return path.suffix.lower() == ".docx"

    def discover(self, path):
        return [SourcePaper(
            path=path,
            role="main",
            inline_text=convert_docx_to_markdown(path),
        )]

register_adapter(DocxAdapter())
```

## Other Commands

### Analyze existing data

```bash
# Single professor; reads data/<name> by default
python main.py analyze --target "Zhang San"

# Explicit data root
python main.py analyze --target "Zhang San" --data-root "data/Zhang San"

# Department batch analysis (one professor per line)
python main.py analyze --target "Physics" --list-file "data/professors.txt"

# Reduced paper set
python main.py analyze --target "Zhang San" --test-mode
```

### Data pipeline modules

```bash
# End-to-end: DOI discovery -> PDF download -> Markdown
python main.py run --module all --teacher "Zhang San"

# Individual modules
python main.py run --module auto_doi_gain --teacher "Zhang San"
python main.py run --module doi2pdf --teacher "Zhang San" --input state/.../doi_manifest.json
python main.py run --module pdf2md --teacher "Zhang San" --input state/.../pdf_manifest.json
python main.py run --module md2doi --teacher "Zhang San" --input "data/Zhang San/main"
python main.py run --module report --teacher "Zhang San"

# Same as `main.py pdf`
python main.py run --module pdf_report --teacher "Zhang San" --input "papers/Zhang San"
```

Pipeline state is written to `state/<module>/`, logs to `logs/<module>/`.

### GUI

```bash
python main.py gui
```

## Repository Layout

```
Check-Mentor-finnal/
├── main.py                    # CLI entry point (analyze / pdf / run / gui)
├── core/
│   ├── ingestion.py           # Input adapters, PDF parsing, metadata enrichment
│   ├── auto_report.py         # PDF -> normalized data -> report
│   ├── workflow_orchestrator.py
│   ├── workflows/             # Three analysis workflows + shared base
│   ├── final_analysis.py      # Synthesis and translation
│   ├── metadata_manager.py
│   ├── report.py
│   ├── llm.py                 # LLM factory (front / final / fallback / Gemini)
│   ├── text_utils.py          # Structure-aware truncation
│   ├── workflow.py            # Pipeline manager
│   └── app.py                 # Tkinter console
├── auto_doi_gain/             # DOI discovery
├── doi2pdf/                   # DOI -> PDF
├── pdf2md/                    # PDF -> Markdown (incl. MinerU)
├── md2doi/                    # Citation tracking
├── tests/                     # pytest suite (no LLM calls)
├── requirements.txt
├── setup_windows_env.bat
└── .env.example
```

Runtime and user-data directories (`data/`, `state/`, `logs/`, `output/`,
`cache/`, `raw_data/`, `temple/`) are created on demand and git-ignored.

## Testing

```bash
python -m pytest -q
```

The suite covers input adapters, identifier extraction, deduplication, metadata
handling, smart truncation, and the end-to-end PDF → report wiring with a mocked
orchestrator. No API calls are made.

## Security

- Credentials are read from `.env` only; no keys are hardcoded in the source.
- `.env`, user data, and generated reports are git-ignored.
- Cross-check before publishing: `git grep -nE "(sk-|AIza)[A-Za-z0-9_-]{16,}"`.

## License

[MIT](LICENSE)
