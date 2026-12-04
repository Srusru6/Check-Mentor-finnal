<p align="center">
  <img src="assets/logo-banner.png" alt="Check-Mentor · 学术开盒" width="880">
</p>

# Check-Mentor

**Turn a folder of PDFs into an academic profile report — fully automated.**

Check-Mentor ingests a professor's publications (single PDF, directory, ZIP, or JSON
manifest), parses them into clean Markdown, enriches the metadata through Crossref
and arXiv, runs two LLM-powered analysis workflows, and writes a coherent report
in your target language.

**Open source: <https://github.com/Srusru6/Check-Mentor-finnal>**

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
- **Complete publication record** — OpenAlex, Crossref, Semantic Scholar, and
  ORCID are cross-referenced to reconstruct the professor's full public record.
  Submitted publications are marked as *important representative works*; the rest
  become secondary context for the summarization model and feed all-paper
  Dashboard statistics.
- **Bohrium public scholar profile** — fetches affiliation, citations, h-index,
  research directions, education/work history, and the paper list via the Bohrium
  API (or a per-teacher scholar ID in `data/<teacher>/bohrium_scholar.json`).
  Bohrium papers are merged into the public record and its name/affiliation are
  used to correct OpenAlex same-name mismatches.
- **Cost-aware two-tier LLMs** — a cheaper/faster *front* model handles per-paper
  analysis, clustering, and scoring; a stronger *final* model handles synthesis,
  the report body, and dashboard translation.
- **Two analysis workflows** — professor contributions and field hot topics.
  Undergraduate project recommendations have been removed from the pipeline and
  are never generated again.
- **Central prompt configuration** — every LLM prompt lives in
  `config/prompts.yaml`, with reusable rules, system/user message pairs, and
  automatic placeholder/brace handling.
- **Direct target-language report writing** — the final report is written from
  structured per-paper facts, not translated sentence by sentence; weak DOI /
  filename titles are repaired from the paper text or public metadata first.
- **Undergraduate-facing official report** — accessible third-person prose that
  uses the teacher's display name (name plus honorific) at every mention and no
  paper titles in the body; `[^n]` superscript citations jump to a deterministic
  reference table at the end.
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
        └──────────────────────────────────────────┘
                     │
                     ▼  Bohrium public scholar profile (optional)
        name / affiliation / citations / h-index / directions / papers
                     │
                     ▼  OpenAlex / Crossref / Semantic Scholar / ORCID
        full public publication record (Bohrium + OpenAlex, cross-verified)
        submitted list -> important representative works
        other records  -> secondary context
                     │
                     ▼  final model (synthesis + report writing)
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
LLM_MODEL_FINAL="gpt-4.1"        # synthesis / report writing / dashboard translation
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
| `LLM_TIMEOUT` | No | `90` | Per-request timeout (seconds) for OpenAI-compatible models |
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
| `HOMEPAGE_LLM` | No | `1` | Set `0` to force rule-based homepage content (no model) |
| `HOMEPAGE_WEB` | No | `1` | Set `0` to omit public web evidence from the homepage |
| `CHECK_MENTOR_AUTO_HOMEPAGE` | No | `1` | After an upload finishes its report, also build the latest homepage; `0` keeps it manual |
| `CHECK_MENTOR_AI_EDIT_MONTHLY_QUOTA` | No | `100` | Per-account monthly AI co-edit quota (China-time calendar month); `0` = unlimited |
| `OPENALEX_MAILTO` | No | — | Optional OpenAlex polite-pool email |
| `OPENALEX_API_KEY` | No | — | Optional OpenAlex API key (higher quota) |
| `TAVILY_API_KEY` | No | — | Optional general web search provider |
| `PUBLICATION_CATALOG` | No | `1` | Build the full public publication record (OpenAlex / Crossref / Semantic Scholar / ORCID) |
| `PUBLICATION_CATALOG_MAX_WORKS` | No | `400` | Maximum works fetched per source |
| `PUBLICATION_CATALOG_PROMPT_LIMIT` | No | `120` | Maximum public records injected into the synthesis prompt |
| `PUBLICATION_CATALOG_TIMEOUT` | No | `20` | Per-request timeout (seconds) |
| `SEMANTIC_SCHOLAR_API_KEY` | No | — | Optional; the shared Semantic Scholar quota is heavily rate-limited |
| `SUPPLEMENT_PAPERS` | No | `1` | Auto-download newest public papers when fewer than the target exist |
| `MIN_ANALYSIS_PAPERS` | No | `20` | Target number of `main` papers before supplementation stops |
| `SUPPLEMENT_MAX_ATTEMPTS` | No | `40` | Maximum public records attempted (including download failures) |
| `BOHRIUM` | No | `1` | Fetch the Bohrium public scholar profile (`0` disables) |
| `BOHR_ACCESS_KEY` | No | — | Bohrium OpenAPI key; without it, use a local scholar ID |
| `BOHRIUM_TIMEOUT` | No | `15` | Per-request timeout (seconds) |
| `BOHRIUM_MAX_PAPERS` | No | `200` | Maximum Bohrium papers fetched |
| `BOHRIUM_CACHE_TTL` | No | `604800` | Response cache TTL (seconds) |
| `BOHRIUM_WEB_API_BASE` | No | `https://dicp.bohrium.com/bohrapi/v1` | Public endpoint used without a key |
| `MINERU_TOKEN` | No | — | OCR for scanned PDFs |
| `CHECK_MENTOR_OFFLINE` | No | — | `1` disables Crossref / arXiv / OpenAlex / Tavily / Bohrium |
| `CHECK_MENTOR_WORKSPACE` | No | repo root | Workspace for `data/`, `output/`, `log/`, job state |
| `CHECK_MENTOR_PROMPTS_FILE` | No | `config/prompts.yaml` | Override the central prompt configuration file |
| `CHECK_MENTOR_AUTH_MODE` | No | `session` | `session` login, `token` legacy bearer, `off` (dev only) |
| `CHECK_MENTOR_SESSION_HOURS` | No | `12` | Absolute session lifetime |
| `CHECK_MENTOR_SESSION_IDLE_MINUTES` | No | `30` | Idle session timeout |
| `CHECK_MENTOR_MAX_SESSIONS` | No | `5` | Concurrent sessions per user (oldest evicted) |
| `CHECK_MENTOR_LOGIN_MAX_FAILS` | No | `5` | Per-account failures before lockout |
| `CHECK_MENTOR_LOGIN_LOCK_SECONDS` | No | `900` | Lockout duration |
| `CHECK_MENTOR_LOGIN_IP_MAX_FAILS` | No | `20` | Per-IP failures per window before `429` |
| `CHECK_MENTOR_LOGIN_IP_WINDOW_SECONDS` | No | `600` | Per-IP failure window |
| `CHECK_MENTOR_PASSWORD_MIN_LENGTH` | No | `12` | Minimum password length |
| `CHECK_MENTOR_SECURE_COOKIES` | No | auto | Force `Secure` cookies (`1`) or disable (`0`) |
| `CHECK_MENTOR_REQUIRE_HTTPS` | No | `0` | Redirect HTTP to HTTPS (set `1` behind TLS) |
| `CHECK_MENTOR_ALLOW_API_TOKEN` | No | `0` | In session mode, allow the static token for `/api/*` only |
| `CHECK_MENTOR_ENABLE_DOCS` | No | `0` | Expose `/docs` + `/openapi.json` (still authenticated) |
| `CHECK_MENTOR_REVIEWER_PASSWORD` | No | — | Enable shared reviewer login (password only); 6+ characters |
| `CHECK_MENTOR_REVIEWER_USERNAME` | No | `reviewer` | Username of the shared reviewer account in auth.db |
| `FORWARDED_ALLOW_IPS` | No | `127.0.0.1` | Trusted reverse-proxy IPs for `X-Forwarded-*` |
| `HOST` | No | `127.0.0.1` | Bind address for `python server.py` (Docker sets `0.0.0.0`) |
| `CHECK_MENTOR_API_TOKEN` | No | — | Legacy bearer token (or optional machine token) |
| `CHECK_MENTOR_MAX_UPLOAD_MB` | No | `200` | Upload cap per submission (per file in a batch) |
| `CHECK_MENTOR_MAX_BATCH_MB` | No | `500` | Total upload cap for one batch request |
| `CHECK_MENTOR_MAX_BATCH_FILES` | No | `20` | Files allowed in one batch request |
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

# Generate the unofficial AI homepage from existing materials
python main.py homepage --teacher "Zhang San"
python main.py homepage --teacher "Zhang San" --refresh --open

# Rebuild homepages for every teacher already under data/
python main.py homepage --all --refresh
```

### Unofficial Teacher Homepage (AI)

`python main.py homepage` creates a self-contained
`output/<teacher>_homepage.html`: a personal homepage that introduces the
teacher through research areas, selected works, public web information, and a
message to prospective students. Unlike the dashboard, it is generated by a
dedicated AI flow from the raw materials under `data/<teacher>/` (submitted
metadata, publication catalog, Bohrium profile, teacher requirements, and
optional public web evidence).

The homepage **AI content is deliberately separate from the official report**,
while the rendered page displays the report in its own section:

| | Unofficial homepage | Official report |
|---|---|---|
| Purpose | Introduce the teacher to visitors | Formal academic profile |
| Tone | Warm, welcoming, AI-written | Formal, factual, neutral |
| Public web info | Allowed | Hidden in official mode |
| Source data | Raw `data/<teacher>/` materials | Two analysis workflows + synthesis |
| Evaluation of the teacher | May be descriptive, still grounded | Explicitly avoided; research facts only |
| Report display | Full report embedded read-only at the end | Standalone `/report/<teacher>` page |
| Output | `output/<teacher>_homepage.html` | `output/<teacher>_final_report.md` |
| Cache | `data/<teacher>/homepage_content.json` | `output/<teacher>_final_report.md` |

The homepage AI generator never reads `log/<teacher>_*_output.json`,
`dashboard_i18n.json`, or the final report, so report conclusions cannot leak
into the AI-written narrative. When `output/<teacher>_final_report.md` exists,
`render_homepage` embeds its full text in a separate read-only “Official
report” section at the end; that section is not part of AI generation, and
rebuilding the homepage picks up report updates. When no model is available,
the homepage falls back to a deterministic profile built from the same raw
materials. `--no-ai` forces that fallback, `--no-include-web` disables public
web evidence, and `--refresh` regenerates cached AI content. The web UI
exposes the same flow at `/home/<teacher>`; the landing page is a full-screen,
immersive Canvas star map centered on Peking University's School of Physics:
a slowly undulating water-like mesh connects departments (sub-centers) and
teachers (selectable stars). Moving the pointer opens a sci-fi lens that
magnifies nearby labels and ripples the mesh; wheel zooms, drag pans, click
selects/focuses, and double-click opens a homepage. A full-screen card library
and approved/unapproved filters remain available, while upload and review live
at `/upload` and `/review`. New upload jobs build the
latest homepage automatically after the report finishes (`CHECK_MENTOR_AUTO_HOMEPAGE=0` disables this); staff can
also use the “生成主页 / 重建主页” actions on the review page.

### Visual Dashboard

Every `pdf` run also writes `output/<teacher>_dashboard.html` — a
self-contained, offline-friendly page with KPI cards, the all-paper
publication-year distribution (segmented into important representative works vs.
public-source additions), venue and source breakdown, research directions, hot
topics, top-paper radar charts, and the full paper list with DOI links. Submitted papers carry an “important representative work”
badge; records retrieved from OpenAlex / Crossref / Semantic Scholar / ORCID
carry a “public source” badge and are collapsed by default.

The file embeds all CSS and SVG inline: no CDN, external fonts, or tracking
scripts. Open it directly in a browser or share it as-is. Rebuild it without
re-running the models via `python main.py dashboard --teacher <name>`.

### Output

| Path | Contents |
|---|---|
| `output/<teacher>_final_report.md` | Final official report |
| `output/<teacher>_homepage.html` | Unofficial AI-generated teacher homepage |
| `output/<teacher>_dashboard.html` | Self-contained visual dashboard |
| `output/<teacher>_report_run.json` | Run summary (counts, input, timestamps) |
| `output/<teacher>_regenerate_run.json` | One-click regeneration summary (web service) |
| `output/pdf_report_batch.json` | Batch summary (`--all`) |
| `data/<teacher>/main/` | Core publications (Markdown) |
| `data/<teacher>/ref1/` | Related reference papers |
| `data/<teacher>/cited/` | Additional reference papers |
| `data/<teacher>/metadata_items.json` | Enriched metadata |
| `data/<teacher>/homepage_content.json` | Cached AI homepage content (independent of report logs) |
| `data/<teacher>/publication_catalog.json` | Full public publication record (representative + public-source papers) |
| `data/<teacher>/bohrium_profile.json` | Bohrium public scholar profile and paper list |
| `data/<teacher>/bohrium_scholar.json` | Optional manual Bohrium scholar ID |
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
chapter, and removes machine-process language and uncertainty disclaimers. The
report is written for undergraduates in a third-person voice: every mention of
the teacher uses the display name (name plus honorific, e.g. “乔宏教授”), never a
bare name; it never puts paper titles, author names, or DOIs in the body, and
never generates undergraduate project recommendations. Research is
introduced through accessible prose with `[^n]` superscript citations; the
deterministic reference table at the end is the only place where paper titles,
venues, years, and DOI links appear. It explicitly forbids evaluating the
teacher as a person: the official report describes research topics, methods, and
documented results, and removes praise/ranking/prestige statements (and gendered
pronoun assumptions).

The “Message to Students” section is never model-rewritten: deterministic code
copies the teacher's submitted text verbatim, and omits the section when no
message was submitted. The report ends with an appendix containing the teacher's
original submission, with internal maintainer notes such as “导师备注” removed.
The unofficial homepage is the place for a warmer, AI-written introduction; it
may include public web information and is always labelled as unofficial.
Set `REPORT_OFFICIAL=0` to restore the web-enabled style; the per-run
`--include-web-research` / `--no-include-web-research` flag overrides it.

### Reviewer accounts, report editing, and version history

- Admins create multiple **review editor** accounts at `/admin/users`. Each
  account logs in independently; admins can disable accounts, reset passwords,
  or delete them. The CLI is also available:
  `python -m core.auth add-user <username> --editor`.
- `/review/<teacher>` is now a **read-only review mode**: view the existing
  report and submission comparison, leave review comments, and submit suggested
  edits. It no longer regenerates or overwrites the report.
- Review editors and admins can open `/report/<teacher>/edit` and edit the
  Markdown directly with a formatting toolbar and live preview. The author is
  forced from the authenticated session; clients cannot forge it. Source and
  preview scroll in lockstep and support two-way indexing: click a preview
  block to select its source lines, or move the source cursor to highlight and
  reveal the corresponding preview block.
- Every save appends a new version visible at `/report/<teacher>/versions`.
  Versions can be viewed, diffed, and restored; restoring also creates a new
  version, so history is never deleted.
- The editor's right sidebar hosts an always-on “AI co-edit” conversation. It
  sends the current report together with the teacher's Skill materials
  (submission text, paper excerpts, analysis logs, publication records) to the
  model, supports multi-turn instructions, and returns a complete revision plus
  a diff. Nothing is saved until a human applies and saves it. Co-edit calls use
  `LLM_MODEL_FRONT` (the high-value Luna model in production), not the final
  report model; each call and its token usage is recorded per account.
- Admins can open `/admin/activity` for a unified audit: each account's report
  edits, review comments, monthly AI co-edit quota usage, and per-call model,
  duration, tokens, and errors. The review-approval filter on the gallery
  switches between all / approved / unapproved teacher cards. All displayed
  times use China Standard Time (`Asia/Shanghai`).
- `/api/teachers/<teacher>/skill` downloads a Skill ZIP containing `SKILL.md`,
  the teacher's submitted text, report, paper Markdown, analysis logs,
  publication records, and `manifest.json` for later Agent use or development.

### Prompt and Output Language

Paper-level analysis, clustering, and scoring still use English prompts. The
**final report is no longer translated from an English draft**: a dedicated
writer pass receives the structured per-paper analyses, repaired paper metadata,
teacher requirements, hot topics, and citation IDs, then writes the report
directly in the requested language (`Chinese` by default). This avoids
sentence-by-sentence translation and produces accessible undergraduate-facing
prose. The writer input contains no paper titles, DOIs, or author names; the
teacher's name is supplied as the display name (name plus honorific) and is
repeated that way at every mention. It cites works as `[^n]` and a single
deduplicated reference table with
real titles, venues, years, and DOI/links is appended by deterministic code.
Teacher papers and field-research references share the same footnote numbering;
field references not cited in the body are still kept in the endnotes.
Undergraduate project recommendations are neither requested nor rendered.

Before the analysis starts, DOI-like or filename-like titles are repaired by
`core/title_repair.py`: it checks the public publication record, extracts the
real title from the paper Markdown, and falls back to OpenAlex / Crossref /
arXiv. Repaired titles are written back to `metadata_items.json` and
`publication_catalog.json` and propagated to existing analysis caches/logs, so
old caches cannot reintroduce placeholder titles.

**All prompts are centralized in [`config/prompts.yaml`](config/prompts.yaml).**
The loader `core/prompt_config.py` resolves `{name}` placeholders and handles
LangChain brace escaping, so JSON examples in prompts use normal `{` / `}`.
`rules.*` contains reusable blocks (English output, official-report neutrality,
teacher-requirement priority), `messages.*` contains system/user pairs, and
`templates.*` contains single-text prompts. Set
`CHECK_MENTOR_PROMPTS_FILE=/path/to/prompts.yaml` to use a different file.

The dashboard's narrative fields are translated in the same run and stored in
`data/<teacher>/dashboard_i18n.json`; `build_dashboard` overlays them onto the
analysis logs, so the dashboard matches the report language. Static dashboard
labels are already Chinese. Regenerating a report refreshes this translation
file (English reports skip translation and remove any stale file).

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

### Full Publication Record and All-Paper Statistics

Even when official mode suppresses the web-research chapter, report generation
builds the professor's complete public publication record (`PUBLICATION_CATALOG=1`,
enabled by default):

1. submitted paper DOIs/titles locate the author in OpenAlex, yielding an ORCID
   and author profile;
2. Crossref works are fetched by ORCID, the ORCID public record is read, and
   Semantic Scholar supplies additional author papers;
3. records are merged and deduplicated. Every paper in the teacher's submitted
   list is marked `representative = True` (**important representative work**);
   the rest are **public-source additions**;
4. OpenAlex records that cannot be corroborated by Crossref, ORCID, or a shared
   co-author are filtered out to reduce same-name confusion;
5. the result is written to `data/<teacher>/publication_catalog.json`. The
   summarization model receives public records as **secondary context** (career
   trajectory, venues, citation impact — never a replacement for full-text
   analysis), and the Dashboard computes all-paper statistics from the union.

The step is best-effort: without a Semantic Scholar key the shared quota may
return 429, and failures are recorded in `errors` without blocking the report.
Responses are cached for seven days under `cache/publications/`. Set
`PUBLICATION_CATALOG=0` or `CHECK_MENTOR_OFFLINE=1` to disable it.

### Automatic Paper Supplementation (fewer than 20 papers)

When `data/<teacher>/main/` contains fewer than `MIN_ANALYSIS_PAPERS` papers
(20 by default), the pipeline selects not-yet-ingested papers from the public
record, newest first, before analysis:

1. try to download open-access full text by DOI / URL; fall back to the public
   abstract when no PDF is available;
2. write the paper into `data/<teacher>/main/` and analyze it with the teacher's
   submitted papers;
3. mark it as `supplemented: true` in `metadata_items.json`,
   `ingestion_manifest.json`, and `data/<teacher>/supplement_manifest.json`;
4. the review page lists these separately as “automatic supplements”, with the
   public source and full-text/abstract status, so maintainers can verify author
   identity and relevance.

Set `SUPPLEMENT_PAPERS=0` to disable. Supplementation requires network access and
is skipped when `CHECK_MENTOR_OFFLINE=1`. `SUPPLEMENT_MAX_ATTEMPTS` controls how
many public records may be attempted.

### Bohrium Public Scholar Profile

With `BOHRIUM=1` (the default), report generation fetches the teacher's Bohrium
profile before building the publication catalog:

1. read the scholar ID from `data/<teacher>/bohrium_scholar.json`;
2. if no ID is configured but `BOHR_ACCESS_KEY` is set, search the official
   Bohrium API by name and affiliation;
3. fetch the public profile (affiliation, paper/citation counts, h-index,
   research directions, education/work history) and the paper list (up to
   `BOHRIUM_MAX_PAPERS`);
4. write `data/<teacher>/bohrium_profile.json`;
5. merge Bohrium papers into `publication_catalog.json`. When the existing
   catalog author does not match the Bohrium name and its confidence is not
   `high`, public-source records that cannot be found in the Bohrium paper list
   are dropped to avoid same-name contamination;
6. pass the profile to the synthesis model as **secondary context** and render a
   “Public Scholar Profile · Bohrium” section in the Dashboard.

A manual scholar ID (recommended without an official key):

```json
{
  "scholar_id": "6972840Q",
  "name": "Hong Qiao",
  "institution": "University of Chicago"
}
```

Save it as `data/<teacher>/bohrium_scholar.json`. The official OpenAPI
(`https://open.bohrium.com/openapi/v2/paper-server/scholar/search`) requires
`Authorization: Bearer $BOHR_ACCESS_KEY`; without a key the pipeline uses the
site's public read-only endpoint, which is undocumented and may change. Override
it with `BOHRIUM_WEB_API_BASE`. All responses are treated as untrusted data and
only known fields are extracted. Responses are cached for seven days under
`cache/bohrium/`. Set `BOHRIUM=0` or `CHECK_MENTOR_OFFLINE=1` to disable it.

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

# Create the first login account (interactive; password is not echoed).
# The CLI reads .env, so it uses the same workspace as the server.
python -m core.auth add-user admin --admin

python server.py
```

Open `http://localhost:8000` and log in. The service defaults to **session
authentication**: every route except `/healthz` and `/login` requires a valid
session. API docs are disabled by default; set `CHECK_MENTOR_ENABLE_DOCS=1` to
expose `/docs` (protected by the same access control).

### Authentication and access control

The built-in auth layer is designed for public deployments:

- **Accounts are CLI-only.** There is no web registration. Create, disable,
  reset, delete, unlock, and revoke sessions with `python -m core.auth`:

  ```bash
  python -m core.auth list-users
  python -m core.auth add-user alice --admin
  python -m core.auth set-password alice
  python -m core.auth enable-totp alice      # optional TOTP second factor
  python -m core.auth disable alice
  python -m core.auth revoke-sessions alice
  python -m core.auth unlock alice
  python -m core.auth tail-audit --lines 50
  ```

- **Passwords** use salted `scrypt` (stdlib, no plaintext storage) and a
  12-character minimum. **Sessions** are random 256-bit tokens stored server-side
  as SHA-256 digests, with absolute and idle expiry, HttpOnly/SameSite cookies,
  and Secure cookies on HTTPS. Logout revokes the server-side session.
- **TOTP** is optional per user and replay-protected. Enrollment prints the
  secret/`otpauth://` URI once to the terminal.
- **First-run bootstrap** (optional, for unattended deployments): when no users
  exist, `CHECK_MENTOR_BOOTSTRAP_USER` plus
  `CHECK_MENTOR_BOOTSTRAP_PASSWORD_FILE` (preferred) creates an admin at startup.
  Remove the secret/values after the first login.
- **Brute-force protection**: per-account lockout (default 5 failures → 15 min)
  and per-IP failure limiting (default 20 per 10 min → HTTP 429).
- **CSRF**: session-authenticated writes require the `X-CSRF-Token` header;
  login uses a double-submit cookie plus Origin/Sec-Fetch-Site checks. Logout is
  a POST with the session CSRF token.
- **Audit log**: `<workspace>/runtime/auth/audit.jsonl` records login success /
  failure, lockout, logout, and user-management events. Passwords, TOTP codes,
  and session tokens are never written.
- **Static token mode** (`CHECK_MENTOR_AUTH_MODE=token`) is kept for machine
  clients and fails closed if `CHECK_MENTOR_API_TOKEN` is empty. In session mode,
  set `CHECK_MENTOR_ALLOW_API_TOKEN=1` to accept the static token for `/api/*`
  only; it never grants HTML page access. Use `off` only for local development.
- **Reviewer access**: setting `CHECK_MENTOR_REVIEWER_PASSWORD` adds a
  password-only reviewer login. All reviewers share the password and can only
  view reports, dashboards, and submission comparisons, download Markdown, and
  submit review comments. Shared reviewer accounts are read-only: report edits
  and version history are available only to review-editor/admin accounts. They
  cannot upload, regenerate, or access job APIs. Changing the password updates
  the shared account and revokes existing reviewer sessions.
- **Teacher approval flag**: every teacher in the gallery shows an
  approved/not-approved badge (default not approved), along with who changed it
  and when. Only admins can toggle it; reviewers and regular users can view it.
  Status is stored in `<workspace>/runtime/reviews/teacher_status.db` and
  survives restarts.
- **Uploaded files and records**: reviewers and admins can open a teacher's
  review page and inspect every stored file (Markdown, metadata, submission
  snapshot, ingestion manifest, etc.), the full job/upload history, and any
  retained original uploads. Original uploads are kept only when
  `CHECK_MENTOR_KEEP_UPLOADS=1`; otherwise the converted/stored files remain
  available but already-cleaned uploads cannot be recovered.
- **HTTPS**: terminate TLS at your reverse proxy, enable
  `CHECK_MENTOR_REQUIRE_HTTPS=1`, and set `FORWARDED_ALLOW_IPS` to the proxy's
  address. Do not use `*` on a publicly reachable socket. HSTS is emitted on
  HTTPS responses.

| Endpoint | Purpose |
|---|---|
| `GET /login`, `POST /login` | Login form / credential + optional TOTP submission |
| `POST /logout` | Revoke the current session (CSRF-protected) |
| `GET /` | Teacher homepage gallery grouped by department, with search and filters |
| `GET /upload` | Upload page: submission form, pipeline summary, and processing queue |
| `GET /review` | Review workbench: pending edits and teacher review list |
| `GET /healthz` | Liveness probe (public) |
| `GET /api/teachers` | Teachers with approval flag, homepage/report/dashboard availability |
| `POST /api/teachers/{teacher}/homepage` | Queue AI generation of the unofficial homepage from existing `data/<teacher>` |
| `POST /api/homepages/rebuild` | Admin: queue homepage regeneration for every teacher under `data/` |
| `POST /api/teachers/{teacher}/status` | Admin sets whether a teacher profile is approved (`approved`) |
| `DELETE /api/teachers/{teacher}` | Admin deletes a teacher profile and its data, report, dashboard, review records, and jobs (body `{"confirm": "<teacher name>"}`) |
| `POST /api/analyze` | Multipart upload (`files`, `teacher`, `test_mode`, `language`, `use_mineru`) → one job; builds the latest homepage when the report finishes |
| `POST /api/analyze/batch` | Batch upload: each file becomes an independent queued job (only single-file batches may set `teacher`); each finished job builds its homepage |
| `GET /api/queue` | Queue snapshot: running jobs, queued jobs with positions, recent completions |
| `GET /api/jobs/{id}` | Job status, queue position, counts, artifact links |
| `POST /api/teachers/{teacher}/generate` | One-click regeneration from existing `data/<teacher>` (no re-upload) |
| `GET /review/{teacher}` | Read-only submission × report comparison with review comments |
| `POST /api/reviews/{teacher}/comments` | Submit a review comment (visible to all logged-in users) |
| `GET /api/reviews/{teacher}/files` | Reviewers/admins list stored files, job records, and retained uploads |
| `GET /api/reviews/{teacher}/files/download` | View/download a listed file (`scope=data` or `scope=upload` + `job`) |
| `GET /home/{teacher}` | Unofficial AI homepage (rule-based fallback on first request) |
| `GET /dashboard/{teacher}` | Self-contained visual data dashboard (generated on demand) |
| `GET /report/{teacher}` | Rendered official Markdown report (read-only) |
| `GET /report/{teacher}/edit` | Review editor / admin: Markdown report editor |
| `GET /report/{teacher}/versions` | Review editor / admin: version history, diff, and restore |
| `GET /report/{teacher}/download` | Download the Markdown source |
| `GET /api/teachers/{teacher}/skill` | Download the teacher Skill ZIP |
| `GET /admin/users` | Admin: reviewer account management |
| `GET /admin/activity` | Admin: per-account edits, AI quota usage, and call ledger |
| `GET/POST /api/reports/{teacher}/versions` | List versions / save a new version (forced author) |
| `POST /api/reports/{teacher}/ai-edit` | AI co-edit using the teacher Skill context |

> AI quota is counted per authenticated account per China-time calendar month.
> Legacy routes `/api/reviews/{teacher}/changes`, `/api/reviews/changes`, and
> `/api/reviews/changes/{id}/apply|reject` remain for API compatibility, but
> the review UI uses the versioned editor at `/report/{teacher}/edit`.

Operational behavior:

- **Deleting a teacher profile**: an admin clicks “Delete” in the teacher list
  and types the teacher name to confirm. This removes `data/<teacher>`, the
  homepage/report/dashboard/run summaries, logs, analysis caches, review
  comments, report versions, approval status, job records, and retained
  uploads. Deletion is rejected while a job for that teacher is queued or
  running.
- **Homepage generation** is a separate queued job kind (`homepage`). It can run
  alongside report generation for other teachers but not for the same teacher.
  The landing page shows a card gallery; admins also get “重建全部主页”, which
  queues a homepage job for every teacher directory. Homepage content is cached
  and only regenerated when explicitly requested (`refresh`), while the
  rule-based fallback keeps `/home/<teacher>` available without a model.
- Jobs are queued in submission order in a `ThreadPoolExecutor`; state is
  persisted under `<workspace>/runtime/jobs/`, so status survives a restart
  (unfinished jobs are marked failed after a restart and must be resubmitted).
- The home page has a queue panel that refreshes every 2 seconds and shows the
  running job, queue positions, and recent completions. `GET /api/queue`
  exposes the same snapshot.
- **Batch upload**: choose batch mode in the upload form and each file becomes
  an independent submission that derives its own teacher name and joins the
  queue. A batch request is limited to `CHECK_MENTOR_MAX_BATCH_FILES` files and
  `CHECK_MENTOR_MAX_BATCH_MB` in total.
- All pages, reports, dashboards, review views, and job APIs are behind the same
  login; sharing a report means sharing a login or placing the service behind
  an additional proxy-level allowlist.
- **Report editing**: review editors and admins edit reports directly in
  `/report/<teacher>/edit`; every save appends a version under
  `<workspace>/runtime/reports/versions.db`. The review page itself is
  read-only and only accepts review comments. Legacy change-proposal API
  routes remain for compatibility but are no longer exposed in the UI.
- Upload file names are sanitized, teacher names are validated, and the total
  request size is capped by `CHECK_MENTOR_MAX_UPLOAD_MB`.
- Generated artifacts live in `output/` under the workspace; the service creates
  missing dashboards on first request.
- Ingestion stores `data/<teacher>/submission_snapshot.json` with the teacher's
  profile, requirements, and per-paper importance notes. Submitted Markdown is
  cleaned section by section before storage: template instructions, “usage”
  callouts, and publication lists are removed, while the personal profile,
  research directions, message to students, and admission requirements are kept.
  A message placed after the publication table is preserved instead of being
  truncated. The review page highlights the teacher's own description and message
  and folds the per-item coverage checklist into an expandable list. Coverage is
  estimated from DOI / title / keyword hits and is meant as a human-review aid,
  not a semantic guarantee. Historical workspaces without a snapshot fall back to
  `metadata_items.json` plus the teacher requirements file.
- “Regenerate” reuses the ingested `data/<teacher>` directory, leaves the
  snapshot untouched, and does not require uploading the submission again.

### Docker

```bash
cp .env.example .env        # fill in OPENAI_API_KEY and auth settings
docker compose up -d --build
docker compose logs -f

# create the first admin inside the container (interactive)
docker compose exec check-mentor python -m core.auth \
  --workspace /app/workspace add-user admin --admin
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

Set `CHECK_MENTOR_REQUIRE_HTTPS=1`, `CHECK_MENTOR_SECURE_COOKIES=1`, bind the app
to loopback (`HOST=127.0.0.1`, the default in `server.py` deployments), and set
`FORWARDED_ALLOW_IPS` to the proxy address (`127.0.0.1` for the Caddy example).
The proxy should send `X-Forwarded-Proto`, `X-Forwarded-For`, and `Host`. Never
expose the Uvicorn port directly while trusting forwarded headers from `*`.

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
├── main.py                    # CLI entry point (analyze / pdf / homepage / dashboard / run / gui)
├── server.py                  # FastAPI production entry point
├── config/
│   └── prompts.yaml           # All LLM prompts (rules / messages / templates)
├── core/
│   ├── prompt_config.py       # Prompt config loader and placeholder renderer
│   ├── ingestion.py           # Input adapters, PDF parsing, metadata enrichment
│   ├── auth.py                # Login sessions, scrypt/TOTP, lockout, audit, CLI
│   ├── auto_report.py         # PDF -> normalized data -> report
│   ├── paper_fetch.py         # DOI / arXiv -> open-access PDF + abstract
│   ├── homepage.py            # Unofficial AI teacher homepage (separate from report)
│   ├── title_repair.py        # Repair DOI/filename-style paper titles
│   ├── report_writer.py       # Structured facts -> target-language report
│   ├── dashboard.py           # Self-contained HTML dashboard
│   ├── review.py              # Submission snapshot × report coverage review
│   ├── webapp.py              # Web UI, upload/job APIs, auth, job store
│   ├── workflow_orchestrator.py
│   ├── workflows/             # Two analysis workflows + shared base
│   ├── final_analysis.py      # Synthesis, report writing, deterministic fallback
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
research and the full publication catalog (with fake HTTP), smart truncation,
batch runs, dashboard rendering,
submission snapshots and report-coverage review, web-service
routes/uploads/jobs/regeneration, teacher-profile deletion, batch uploads and queue positions,
report version history and the review editor, login/session/CSRF/TOTP/
lockout/audit and token-mode access control, and the end-to-end PDF → report
wiring with a mocked orchestrator. No API calls are made.

## Security

- Credentials are read from `.env` only; no keys are hardcoded in the source.
- `.env`, user data, and generated reports are git-ignored.
- Public web research is opt-out (`WEB_RESEARCH=0`) and only contacts OpenAlex /
  Tavily. The full publication catalog is separately opt-out
  (`PUBLICATION_CATALOG=0`) and only contacts OpenAlex / Crossref / Semantic
  Scholar / ORCID. Neither reads local files other than the paper list and cache.
- The web service sanitizes upload names and teacher names, enforces an upload
  size cap, and protects every page/API with server-side login sessions by
  default. Passwords are stored as salted scrypt hashes; session tokens are
  stored as SHA-256 digests; cookies are HttpOnly/SameSite/Secure on HTTPS.
  Login is rate-limited and locked out per account and per IP; write requests
  require CSRF tokens; CSP, HSTS, `X-Frame-Options: DENY`, and related headers
  are applied to responses. Audit events are written to
  `<workspace>/runtime/auth/audit.jsonl`.
- Run behind TLS, set `CHECK_MENTOR_REQUIRE_HTTPS=1`, and restrict
  `FORWARDED_ALLOW_IPS` to your reverse proxy. Do not expose the app worker
  directly to the public internet.
- Cross-check before publishing: `git grep -nE "(sk-|AIza)[A-Za-z0-9_-]{16,}"`.

## Brand assets

- `assets/logo-mark.svg` — primary square mark (also served as the site favicon).
- `assets/logo-banner.svg` / `.png` — horizontal lockup used in this README.
- `assets/logo-512.png` — use as the GitHub repository avatar.
- `.github/social-preview.png` — ready-to-upload GitHub social preview (1280×640).
- `assets/site.webmanifest` and the icon PNGs provide PWA / home-screen icons.

## License

[MIT](LICENSE)
