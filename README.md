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
- **Public web research** — the front model generates search queries; OpenAlex
  (plus optional Tavily) supplies citation, venue, and author-profile evidence for
  a linked “Public Web Information” chapter.
- **Cost-aware two-tier LLMs** — a cheaper/faster *front* model handles per-paper
  analysis, clustering, and scoring; a stronger *final* model handles synthesis,
  the report body, and translation.
- **Three analysis workflows** — professor contributions, field hot topics, and
  undergraduate project ideas.
- **Extensible input adapter registry** — add a new format by implementing one class.
- **Schema-agnostic teacher submissions** — accepts `submission.json` or any
  teacher/publication JSON with common field aliases, nested sections, or a plain
  `summary.md`; PDFs are matched by DOI, arXiv ID, or title (including CJK).
- **Batch mode** — `--all` processes every teacher submission under `raw_data/`
  in one run.
- **Official report mode** — teacher-provided requirements rank above paper
  analysis in every prompt; formal public-facing style, no web-research chapter.
- **Content-addressed caching** — PDF conversion results are cached by SHA-1 and
  reused across runs.

## How It Works

```
 PDF / directory / ZIP / manifest JSON / raw_data submission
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
                     ▼  front model queries -> OpenAlex (+ optional Tavily)
        public web evidence (citations, venues, author profile)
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
| `REPORT_OFFICIAL` | No | `1` | Official public-report style; suppresses the web-research chapter |
| `WEB_RESEARCH` | No | `1` | Set `0` to disable public web research |
| `WEB_RESEARCH_MAX_PAPERS` | No | `8` | Papers looked up in OpenAlex |
| `WEB_RESEARCH_MAX_QUERIES` | No | `6` | Model-generated search queries |
| `WEB_RESEARCH_TIMEOUT` | No | `12` | Per-request timeout (seconds) |
| `OPENALEX_MAILTO` | No | — | Optional OpenAlex polite-pool email |
| `OPENALEX_API_KEY` | No | — | Optional OpenAlex API key (higher quota) |
| `TAVILY_API_KEY` | No | — | Optional general web search provider |
| `MINERU_TOKEN` | No | — | OCR for scanned PDFs |
| `CHECK_MENTOR_OFFLINE` | No | — | `1` disables Crossref / arXiv / OpenAlex / Tavily |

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

# Batch: every teacher submission under raw_data/
python main.py pdf --input "raw_data" --all
```

### Output

| Path | Contents |
|---|---|
| `output/<teacher>_final_report.md` | Final report |
| `output/<teacher>_report_run.json` | Run summary (counts, input, timestamps) |
| `output/pdf_report_batch.json` | Batch summary (`--all`) |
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
| `raw_data/` submission | `.zip` or directory containing `submission.json`, another teacher/publication JSON, or `summary.md` (see below) |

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
        ├── submission.json   # or info.json / data.json / any teacher JSON
        ├── papers/           # optional PDFs, matched to publications
        └── summary.md        # can replace the JSON (name, institute, papers)
```

```bash
# A single submission ZIP
python main.py pdf --input "raw_data/submission-CM-20261201-F5E06622.zip"

# The raw_data folder itself (one submission, or select one explicitly)
python main.py pdf --input "raw_data"

# Every teacher submission under raw_data/
python main.py pdf --input "raw_data" --all
```

The adapter does not depend on a fixed schema. It scans the bundle for a
recognizable teacher/publication JSON or `summary.md` and normalizes common
aliases:

| Data | Recognized examples |
|---|---|
| Teacher | `teacher`, `basicInfo`, `applicant`, `profile`; `name` / `teacherName` / `fullName`; `institute` / `affiliation` / `organization` |
| Publications | `publications`, `papers`, `works`, `achievements`, `representativeWorks`, or nested `sections[].items` |
| Paper fields | `title` / `paperTitle` / `articleTitle`; `url` / `link` / `href`; `doi`; `arxiv`; `importance` / `contribution`; `journal` / `venue`; `year` / `publishDate`; `authors`; `pdf` |
| `summary.md` | `- 姓名：`, `- 单位：`, `### 1. Title`, `- 链接：`, `- 重要性说明：` |

For publications without a PDF, the title, source URL, and the teacher's
importance statement are used as the paper content; DOI / arXiv IDs are extracted
from the URLs or dedicated fields. Any PDF inside the bundle is matched by DOI,
arXiv ID, or title — including Chinese titles and filenames. Unreferenced PDFs
are still included as main publications, and a bundle with only a research
description produces a minimal profile-based report instead of failing.

With `--all`, each submission is processed independently (teacher name inferred
per bundle), failures do not stop the remaining teachers, and a summary is
written to `output/pdf_report_batch.json`. Without `--all`, a folder containing
multiple submissions raises an error asking you to select one.

### Official Report Mode

`REPORT_OFFICIAL` is enabled by default. It produces a formal, public-facing
report with a strict information hierarchy:

1. **Teacher requirements (highest priority).** Text the teacher supplied in the
   submission bundle (research directions, expectations, messages) is extracted
   into `data/<teacher>/teacher_requirements.md` and injected into every analysis,
   synthesis, and translation prompt. It must be reflected and never contradicted.
2. **Teacher's paper information (second priority).** All paper-level analysis
   remains the factual basis; the model is instructed not to invent facts.

Official mode also uses a formal title, suppresses the public web-research
chapter, removes machine-process language and uncertainty disclaimers, and
aligns the undergraduate-project section with the teacher's stated directions.
Set `REPORT_OFFICIAL=0` to restore the web-enabled style; the per-run
`--include-web-research` / `--no-include-web-research` flag overrides it.

### Public Web Research

When `WEB_RESEARCH` is enabled and the report is not in official mode, the front
model reads the paper titles and proposes a few search queries. The pipeline then:

1. looks up each paper's DOI/title in [OpenAlex](https://openalex.org) for
   citation count, venue, year, authors, and abstract;
2. disambiguates the professor's author profile through DOI co-authorship first,
   then an exact-name author search;
3. optionally queries [Tavily](https://tavily.com) when `TAVILY_API_KEY` is set;
4. asks the final model to write a linked `## 四、公开网络信息补充` chapter using
   only the collected evidence, with every source also listed in the appendix.

The step is best-effort: timeouts or missing records are skipped and never block
the main report. Responses are cached for seven days under `cache/web_research/`.
Teacher names and paper titles are sent to OpenAlex (and to Tavily only when a
key is configured); no other personal data leaves the machine. Set
`WEB_RESEARCH=0` or `CHECK_MENTOR_OFFLINE=1` to disable all external research.
Automatically matched profiles can be wrong for common names — the chapter is
labeled as machine-collected and should be verified before publication.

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

The suite covers input adapters, alternate submission schemas and `summary.md`
fallback, identifier extraction, deduplication, metadata handling, public web
research (with fake HTTP), smart truncation, batch runs, and the end-to-end
PDF → report wiring with a mocked orchestrator. No API calls are made.

## Security

- Credentials are read from `.env` only; no keys are hardcoded in the source.
- `.env`, user data, and generated reports are git-ignored.
- Public web research is opt-out (`WEB_RESEARCH=0`) and only contacts OpenAlex /
  Tavily; it never reads local files other than the paper list and cache.
- Cross-check before publishing: `git grep -nE "(sk-|AIza)[A-Za-z0-9_-]{16,}"`.

## License

[MIT](LICENSE)
