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
- **Original-paper grounding** — every local PDF is converted to Markdown; entries
  with only a DOI, arXiv ID, or link are downloaded first, then converted, so the
  analysis always uses the paper's full text rather than a submission note.
- **Content-addressed caching** — PDF conversion results are cached by SHA-1 and
  reused across runs.
- **Deployable web service** — FastAPI upload/job APIs, a browser UI, Dockerfile
  and Compose setup, optional API-token protection, and persistent job state.

## How It Works

```
 PDF / directory / ZIP / manifest JSON / raw_data submission
                     │
                     ▼
        core/ingestion.py  ·  input adapters
        local PDF → Markdown
        DOI / arXiv / link → download PDF → Markdown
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
| `FETCH_PAPER_PDFS` | No | `1` | Download open-access PDFs for DOI/arXiv-only entries |
| `PAPER_FETCH_TIMEOUT` | No | `30` | Per-request timeout (seconds) for PDF downloads |
| `PAPER_FETCH_MAX_BYTES` | No | `83886080` | Reject PDFs larger than this |
| `UNPAYWALL_EMAIL` | No | `OPENALEX_MAILTO` | Contact email for the Unpaywall API |
| `WEB_RESEARCH` | No | `1` | Set `0` to disable public web research |
| `WEB_RESEARCH_MAX_PAPERS` | No | `8` | Papers looked up in OpenAlex |
| `WEB_RESEARCH_MAX_QUERIES` | No | `6` | Model-generated search queries |
| `WEB_RESEARCH_TIMEOUT` | No | `12` | Per-request timeout (seconds) |
| `OPENALEX_MAILTO` | No | — | Optional OpenAlex polite-pool email |
| `OPENALEX_API_KEY` | No | — | Optional OpenAlex API key (higher quota) |
| `TAVILY_API_KEY` | No | — | Optional general web search provider |
| `MINERU_TOKEN` | No | — | OCR for scanned PDFs |
| `CHECK_MENTOR_OFFLINE` | No | — | `1` disables Crossref / arXiv / OpenAlex / Tavily |
| `CHECK_MENTOR_WORKSPACE` | No | repo root | Workspace for `data/`, `output/`, `log/`, job state |
| `CHECK_MENTOR_API_TOKEN` | No | — | Require `Bearer` token for upload / job APIs |
| `CHECK_MENTOR_MAX_UPLOAD_MB` | No | `200` | Total upload size cap per job |
| `CHECK_MENTOR_JOB_WORKERS` | No | `1` | Background job concurrency |
| `CHECK_MENTOR_KEEP_UPLOADS` | No | `0` | Keep uploaded files after a job (debugging) |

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

# Rebuild the visual dashboard from existing analysis results
python main.py dashboard --teacher "Zhang San"
python main.py dashboard --teacher "Zhang San" --open
```

### Visual Dashboard

Every `pdf` run also writes `output/<teacher>_dashboard.html` — a
self-contained, offline-friendly page with KPI cards, the publication-year
distribution, venue and core-journal breakdown, research directions, hot
topics, undergraduate project ideas, top-paper radar charts, and the full
paper list with DOI links.

The file embeds all CSS and SVG inline: no CDN, external fonts, or tracking
scripts. Open it directly in a browser or share it as-is. Rebuild it without
re-running the models via `python main.py dashboard --teacher <name>`.

### Output

| Path | Contents |
|---|---|
| `output/<teacher>_final_report.md` | Final report |
| `output/<teacher>_dashboard.html` | Self-contained visual dashboard |
| `output/<teacher>_report_run.json` | Run summary (counts, input, timestamps) |
| `output/<teacher>_regenerate_run.json` | One-click regeneration summary (web service) |
| `output/pdf_report_batch.json` | Batch summary (`--all`) |
| `data/<teacher>/main/` | Core publications (Markdown) |
| `data/<teacher>/ref1/` | Related reference papers |
| `data/<teacher>/cited/` | Candidate papers for project ideas |
| `data/<teacher>/metadata_items.json` | Enriched metadata |
| `data/<teacher>/ingestion_manifest.json` | Ingestion record |
| `data/<teacher>/submission_snapshot.json` | Original submission snapshot for review |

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

### Paper Acquisition and PDF → Markdown

Every analysis is grounded in the original paper text:

- A publication that ships a local PDF is converted with `pymupdf4llm`, falling
  back to PyMuPDF, and optionally MinerU for scanned pages.
- A publication that only provides a DOI, arXiv ID, or link is downloaded first.
  Strategies, in order: explicit PDF URL → arXiv → Unpaywall / OpenAlex →
  INSPIRE-HEP → publisher landing page → DOI direct (`Accept: application/pdf`).
- Downloaded PDFs are cached in `cache/ingest/fetched/` and converted through the
  same PDF → Markdown path; the teacher's importance note is kept as a prefix,
  never as a replacement for the full text.
- If no open-access copy is reachable, the pipeline logs the DOI and falls back
  to the submission note so the run still completes.

Set `FETCH_PAPER_PDFS=0` or `CHECK_MENTOR_OFFLINE=1` to skip downloading.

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

## Deploy as a Web Service

The included FastAPI service turns the CLI into a browser-based application:
upload a submission, run the pipeline in a background queue, then browse the
report and dashboard. It is a single-process deployment by default.

### Run locally

```bash
pip install -r requirements-server.txt

export OPENAI_API_KEY="sk-..."
export OPENAI_API_BASE="https://api.openai.com/v1"
export CHECK_MENTOR_API_TOKEN="change-me"   # optional, recommended

uvicorn server:app --host 0.0.0.0 --port 8000 --workers 1
```

Open `http://localhost:8000` for the UI, or `http://localhost:8000/docs` for the
OpenAPI explorer.

| Endpoint | Purpose |
|---|---|
| `GET /` | Upload UI and teacher gallery |
| `GET /healthz` | Liveness probe |
| `GET /api/teachers` | Teachers with report/dashboard availability |
| `POST /api/analyze` | Multipart upload (`files`, `teacher`, `test_mode`, `language`, `use_mineru`) → job |
| `GET /api/jobs/{id}` | Job status, counts, artifact links |
| `POST /api/teachers/{teacher}/generate` | One-click regeneration from existing `data/<teacher>` (no re-upload) |
| `GET /review/{teacher}` | Submission × report review page with the generate button |
| `GET /dashboard/{teacher}` | Self-contained visual dashboard (generated on demand) |
| `GET /report/{teacher}` | Rendered Markdown report |
| `GET /report/{teacher}/download` | Download the Markdown source |

Operational behavior:

- Jobs run one at a time in a `ThreadPoolExecutor`; state is persisted under
  `<workspace>/runtime/jobs/`, so status survives a restart.
- `CHECK_MENTOR_API_TOKEN` protects upload, job, review, and regenerate APIs.
  The review page also accepts `?token=...` for browser access. Dashboard and
  report routes are read-only and intentionally public for sharing; put the
  whole service behind TLS and proxy-level auth if the data is private.
- Upload file names are sanitized, teacher names are validated, and the total
  request size is capped by `CHECK_MENTOR_MAX_UPLOAD_MB`.
- Generated artifacts live in `output/` under the workspace; the service creates
  missing dashboards on first request.
- Ingestion stores `data/<teacher>/submission_snapshot.json` with the teacher's
  profile, requirements, and per-paper importance notes. The review page compares
  that snapshot with the generated report and flags potentially missing
  requirements or papers. Coverage is estimated from DOI / title / keyword hits
  and is meant as a human-review aid, not a semantic guarantee. Historical
  workspaces without a snapshot fall back to `metadata_items.json` plus the
  teacher requirements file.
- “Regenerate” reuses the ingested `data/<teacher>` directory, leaves the
  snapshot untouched, and does not require uploading the submission again.

### Docker

```bash
cp .env.example .env        # fill in OPENAI_API_KEY and optionally the API token
docker compose up -d --build
docker compose logs -f
```

The app is exposed on `http://localhost:8000` (override with
`CHECK_MENTOR_PORT`). Persistent named volumes:

| Volume | Container path | Contents |
|---|---|---|
| `checkmentor_workspace` | `/app/workspace` | `data/`, `output/`, `runtime/` |
| `checkmentor_output` | `/app/output` | Raw report output from the pipeline |
| `checkmentor_log` | `/app/log` | Per-workflow JSON logs |
| `checkmentor_cache` | `/app/cache` | PDF conversion / download cache |

To copy artifacts out of the container:

```bash
mkdir -p docker-output
docker compose cp check-mentor:/app/workspace/output/. ./docker-output/
```

### Reverse proxy

Terminate TLS at Caddy, Nginx, or your cloud load balancer. Example Caddyfile:

```caddyfile
example.com {
    reverse_proxy 127.0.0.1:8000
}
```

Run **one** application worker per container: the job queue is in-process. To
scale horizontally, replace the executor in `core/webapp.py` with an external
queue (Celery/RQ) and move job state to shared storage.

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
├── main.py                    # CLI entry point (analyze / pdf / dashboard / run / gui)
├── server.py                  # FastAPI production entry point
├── core/
│   ├── ingestion.py           # Input adapters, PDF parsing, metadata enrichment
│   ├── auto_report.py         # PDF -> normalized data -> report
│   ├── paper_fetch.py         # DOI / arXiv -> open-access PDF + abstract
│   ├── dashboard.py           # Self-contained HTML dashboard
│   ├── review.py              # Submission snapshot × report coverage review
│   ├── webapp.py              # Web UI, upload/job APIs, auth, job store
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
├── requirements-server.txt
├── Dockerfile
├── docker-compose.yml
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
research (with fake HTTP), smart truncation, batch runs, dashboard rendering,
submission snapshots and report-coverage review, web-service
routes/auth/uploads/jobs/regeneration, and the end-to-end PDF → report wiring
with a mocked orchestrator. No API calls are made.

## Security

- Credentials are read from `.env` only; no keys are hardcoded in the source.
- `.env`, user data, and generated reports are git-ignored.
- Public web research is opt-out (`WEB_RESEARCH=0`) and only contacts OpenAlex /
  Tavily; it never reads local files other than the paper list and cache.
- The web service sanitizes upload names and teacher names, enforces an upload
  size cap, and supports `CHECK_MENTOR_API_TOKEN` for upload, job, review, and
  regenerate APIs. The review page shows the teacher's original submission, so
  when the token is enabled it requires `?token=` or a Bearer header. Dashboard
  and report pages are read-only; put the service behind TLS and proxy-level auth
  if those artifacts are private.
- Cross-check before publishing: `git grep -nE "(sk-|AIza)[A-Za-z0-9_-]{16,}"`.

## License

[MIT](LICENSE)
