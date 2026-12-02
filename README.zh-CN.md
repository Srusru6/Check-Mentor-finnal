# Check-Mentor

**把一组 PDF 论文，全自动变成一份学术画像报告。**

Check-Mentor 接受教授论文的 PDF（单文件、目录、ZIP 或 JSON 清单），将其解析为结构化
Markdown，通过 Crossref / arXiv 补全元数据，运行三条 LLM 分析工作流，并输出目标语言的报告。

[English](README.md)

---

## 主要特性

- **一条命令，PDF 直接出报告** —— 无需手工准备 Markdown。
- **结构感知解析** —— 优先 `pymupdf4llm`，回退 PyMuPDF，扫描件可选 MinerU OCR。
- **自动元数据补全** —— DOI / arXiv 识别 + Crossref / arXiv 查询，支持离线模式。
- **公开网络信息检索** —— 前置模型自动生成检索词，查询 OpenAlex（可选 Tavily），
  把引用量、期刊、作者公开档案等证据写入带链接的“公开网络信息补充”章节。
- **两级 LLM 分工** —— 前置模型负责单篇分析、聚类与评分；最终模型负责综合、成文与翻译。
- **三条分析工作流** —— 教授贡献、领域热点、本科生可参与项目。
- **可扩展输入适配器** —— 新格式只需实现一个适配器类。
- **自动适配教师提交格式** —— 支持 `submission.json` 之外的任意常见教师/论文 JSON，
  自动识别中英文字段别名、嵌套 `sections[].items`，也能直接解析 `summary.md`；
  PDF 按 DOI、arXiv ID 或标题（含中文）自动匹配。
- **批量模式** —— `--all` 一次处理 `raw_data/` 中的每一位教师提交。
- **官方报告模式** —— 教师填写的要求在全部提示词中高于论文分析；
  正式公开展示风格，不输出公开网络检索章节。
- **以原论文为依据** —— 有 PDF 的先转 Markdown；只有 DOI / arXiv / 链接的
  先下载 PDF 再转 Markdown，确保分析读取的是论文全文而非教师备注。
- **内容哈希缓存** —— PDF 转换结果以 SHA-1 缓存，重复运行秒级返回。
- **可部署 Web 服务** —— FastAPI 上传/任务 API、浏览器界面、Dockerfile 与
  Compose 配置、可选 API Token 鉴权、任务状态持久化。

## 工作流程

```
 PDF / 目录 / ZIP / 清单 JSON / raw_data 提交包
                  │
                  ▼
        core/ingestion.py  ·  输入适配器
        本地 PDF → Markdown
        DOI / arXiv / 链接 → 下载 PDF → Markdown
        解析 → 去重 → 元数据补全
                  │
                  ▼
 data/<teacher>/{main,ref1,cited}/*.md + metadata_items.json
                  │
                  ▼
        core/workflow_orchestrator.py
        ┌──────────────────────────────────────────┐
        │ 工作流 1 —— 教授贡献分析                 │
        │ 工作流 2 —— 领域热点问题                 │  前置模型
        │ 工作流 3 —— 本科生项目建议               │
        └──────────────────────────────────────────┘
                  │
                  ▼  前置模型生成检索词 -> OpenAlex（可选 Tavily）
        公开网络证据（引用、期刊、作者档案）
                  │
                  ▼  最终模型（综合 + 翻译）
        output/<teacher>_final_report.md
```

## 环境要求

- Python **3.10+**（已在 Windows 11 + Python 3.12 验证）
- 一个 OpenAI 兼容的 Chat API Key
- 可选：扫描件 OCR 需要 `MINERU_TOKEN`

## 安装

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

Windows 用户也可直接运行 `setup_windows_env.bat` 自动创建环境并安装依赖。

## 配置

```bash
cp .env.example .env
```

```ini
OPENAI_API_KEY="sk-..."
OPENAI_API_BASE="https://api.openai.com/v1"

LLM_MODEL_FRONT="gpt-4.1-mini"    # 单篇分析 / 聚类 / 评分
LLM_MODEL_FINAL="gpt-4.1"         # 综合 / 报告正文 / 翻译
LLM_MODEL="gpt-4.1"               # 兼容旧配置
LLM_FALLBACK_MODEL="gpt-4.1-mini" # 解析或调用失败时的重试模型
LLM_TEMPERATURE="0.3"
```

任何 OpenAI 兼容网关均可使用：修改 `OPENAI_API_BASE` 并填写该网关的模型名即可。

| 变量 | 必填 | 默认值 | 说明 |
|---|---|---|---|
| `OPENAI_API_KEY` | 是 | — | Chat API Key |
| `OPENAI_API_BASE` | 否 | `https://api.openai.com/v1` | OpenAI 兼容端点 |
| `LLM_MODEL_FRONT` | 否 | `LLM_MODEL` | 前置模型 |
| `LLM_MODEL_FINAL` | 否 | `LLM_MODEL` | 最终模型 |
| `LLM_MODEL` | 否 | `gpt-4.1-mini` | 旧版默认模型 |
| `LLM_FALLBACK_MODEL` | 否 | — | 同一端点上的重试模型 |
| `LLM_TEMPERATURE` | 否 | `0.3` | 采样温度 |
| `GEMINI_API_KEY` | 否 | — | 可选的综合优先模型 |
| `DASHSCOPE_API_KEY` | 否 | — | `LLM_FALLBACK_MODEL` 为空时的可选回退 |
| `REPORT_OFFICIAL` | 否 | `1` | 官方报告模式；默认不输出公开网络检索章节 |
| `FETCH_PAPER_PDFS` | 否 | `1` | 为只有 DOI/arXiv 的论文自动下载开放获取 PDF |
| `PAPER_FETCH_TIMEOUT` | 否 | `30` | PDF 下载单次请求超时（秒） |
| `PAPER_FETCH_MAX_BYTES` | 否 | `83886080` | 超过该大小的 PDF 不下载 |
| `UNPAYWALL_EMAIL` | 否 | `OPENALEX_MAILTO` | Unpaywall API 联系邮箱 |
| `WEB_RESEARCH` | 否 | `1` | 设为 `0` 关闭公开网络检索 |
| `WEB_RESEARCH_MAX_PAPERS` | 否 | `8` | 查询 OpenAlex 的论文数上限 |
| `WEB_RESEARCH_MAX_QUERIES` | 否 | `6` | 模型生成的检索词上限 |
| `WEB_RESEARCH_TIMEOUT` | 否 | `12` | 单次请求超时（秒） |
| `OPENALEX_MAILTO` | 否 | — | OpenAlex polite pool 联系邮箱 |
| `OPENALEX_API_KEY` | 否 | — | 可选的 OpenAlex API Key（更高配额） |
| `TAVILY_API_KEY` | 否 | — | 可选的通用网页搜索服务 |
| `MINERU_TOKEN` | 否 | — | 扫描件 OCR |
| `CHECK_MENTOR_OFFLINE` | 否 | — | 设为 `1` 禁用 Crossref / arXiv / OpenAlex / Tavily |
| `CHECK_MENTOR_WORKSPACE` | 否 | 仓库根目录 | 服务端工作区（`data/`、`output/`、`log/`、任务状态） |
| `CHECK_MENTOR_API_TOKEN` | 否 | — | 上传 / 任务 API 的 Bearer Token |
| `CHECK_MENTOR_MAX_UPLOAD_MB` | 否 | `200` | 单个任务的上传总大小上限 |
| `CHECK_MENTOR_JOB_WORKERS` | 否 | `1` | 后台任务并发数 |
| `CHECK_MENTOR_KEEP_UPLOADS` | 否 | `0` | 任务结束后保留上传文件（调试用） |

`.env` 已被 git 忽略，请勿提交真实密钥。

## 快速开始：PDF 一键生成报告

```bash
# 单个 PDF
python main.py pdf --input "papers/zhang_san.pdf" --teacher "张三"

# 目录（递归扫描；main/、ref1/、cited/ 子目录决定论文角色）
python main.py pdf --input "papers/zhang_san" --teacher "张三"

# 快速冒烟：只处理少量论文
python main.py pdf --input "papers/zhang_san" --teacher "张三" --test-mode

# 忽略缓存，强制重新解析并覆盖同名 Markdown
python main.py pdf --input "papers/zhang_san" --teacher "张三" --force

# 扫描件：配置 MINERU_TOKEN 后
python main.py pdf --input "papers/scans" --teacher "张三" --use-mineru auto

# 批量：处理 raw_data/ 下的全部教师提交
python main.py pdf --input "raw_data" --all

# 基于已有分析结果重新生成可视化 Dashboard
python main.py dashboard --teacher "张三"
python main.py dashboard --teacher "张三" --open
```

### 可视化 Dashboard

每次 `pdf` 运行都会同时生成 `output/<teacher>_dashboard.html`：一个自包含、
可离线打开的静态页面，包含核心指标卡片、论文年度分布、期刊与核心期刊结构、
研究方向、领域热点、本科生项目建议、重点论文四维雷达图，以及带 DOI 链接的
完整论文清单。

页面内联全部 CSS 与 SVG，不依赖 CDN、外部字体或统计脚本，可直接在浏览器
打开或原样分享。无需重新运行模型即可重建：
`python main.py dashboard --teacher <姓名>`。

### 输出

| 路径 | 内容 |
|---|---|
| `output/<teacher>_final_report.md` | 最终报告 |
| `output/<teacher>_dashboard.html` | 自包含可视化 Dashboard |
| `output/<teacher>_report_run.json` | 运行摘要（数量、输入、时间戳） |
| `output/<teacher>_regenerate_run.json` | 一键重生成运行摘要（Web 服务） |
| `output/pdf_report_batch.json` | 批量运行摘要（`--all`） |
| `data/<teacher>/main/` | 核心代表作（Markdown） |
| `data/<teacher>/ref1/` | 领域参考论文 |
| `data/<teacher>/cited/` | 潜在项目候选论文 |
| `data/<teacher>/metadata_items.json` | 补全后的元数据 |
| `data/<teacher>/ingestion_manifest.json` | 入库记录 |
| `data/<teacher>/submission_snapshot.json` | 教师原始提交快照（审核对比用） |

已有的人工整理 Markdown 默认保留，仅在 `--force` 时覆盖。

### 支持的输入

| 输入 | 行为 |
|---|---|
| `.pdf` | 作为单篇 `main` 论文解析 |
| `.txt` / `.md` | 直接作为论文文本使用 |
| 目录 | 递归扫描；`main/`、`ref1/`、`cited/` 决定角色，其余默认 `main` |
| `.md` / `.txt` 目录 | 直接作为论文文本使用，不再解析 PDF |
| `.zip` | 解压到临时目录后按目录处理 |
| `.json` 清单 | 支持下文三种结构 |
| `raw_data/` 提交包 | 含 `submission.json`、其他教师/论文 JSON 或 `summary.md` 的 ZIP/目录（见下文） |

清单结构：

```json
{"teacher": "张三", "papers": [{"path": "a.pdf", "role": "main"}]}
```

```json
{"main": ["a.pdf"], "ref1": ["b.pdf"], "cited": ["c.pdf"]}
```

```json
["a.pdf", "b.pdf"]
```

### 教师提交包（`raw_data/`）

放入 `raw_data/` 的提交包结构如下：

```
raw_data/
└── submission-CM-20261201-F5E06622.zip
    └── CM-20261201-F5E06622/
        ├── submission.json   # 也可为 info.json / data.json 等教师 JSON
        ├── papers/           # 可选 PDF，自动与论文条目匹配
        └── summary.md        # 可替代 JSON（姓名、单位、论文）
```

```bash
# 直接处理单个提交 ZIP
python main.py pdf --input "raw_data/submission-CM-20261201-F5E06622.zip"

# 直接传入 raw_data 目录（只有一份提交时；多份时需指定其中一份）
python main.py pdf --input "raw_data"

# 批量处理 raw_data/ 下的全部教师提交
python main.py pdf --input "raw_data" --all
```

适配器不绑定固定 schema。它会在提交包中寻找可识别的教师/论文 JSON 或
`summary.md`，并归一化常见字段别名：

| 数据 | 可识别的写法 |
|---|---|
| 教师 | `teacher`、`basicInfo`、`applicant`、`profile`；`name` / `teacherName` / `fullName`；`institute` / `affiliation` / `organization` |
| 论文列表 | `publications`、`papers`、`works`、`achievements`、`representativeWorks`，或嵌套的 `sections[].items` |
| 论文字段 | `title` / `paperTitle` / `articleTitle`；`url` / `link` / `href`；`doi`；`arxiv`；`importance` / `contribution`；`journal` / `venue`；`year` / `publishDate`；`authors`；`pdf` |
| `summary.md` | `- 姓名：`、`- 单位：`、`### 1. 论文标题`、`- 链接：`、`- 重要性说明：` |

没有 PDF 的论文使用标题、来源链接和教师填写的重要性说明作为分析内容，并从链接或
专门字段中提取 DOI / arXiv ID。提交包内的任意 PDF 都会按 DOI、arXiv ID 或标题
（包括中文标题与文件名）自动匹配；未被论文条目引用的 PDF 仍会作为代表作纳入分析。
如果提交包只有研究方向自述，也会生成一份最小可分析报告，而不是直接失败。

使用 `--all` 时，每份提交独立推导教师姓名并生成报告，单份失败不会中断其余教师，
汇总结果写入 `output/pdf_report_batch.json`。不加 `--all` 时，包含多份提交的目录会
提示你先指定其中一份。

### 论文获取与 PDF → Markdown

所有分析都以原论文正文为依据：

- 提交包内有 PDF 的论文先转成 Markdown：优先 `pymupdf4llm`，回退 PyMuPDF，
  扫描件可走 MinerU。
- 只提供 DOI、arXiv ID 或链接的论文先下载 PDF，再走同一套转换流程。下载顺序：
  显式 PDF 链接 → arXiv → Unpaywall / OpenAlex → INSPIRE-HEP → 出版商落地页 →
  直接以 `Accept: application/pdf` 请求 DOI。
- 下载的 PDF 缓存在 `cache/ingest/fetched/`；教师填写的重要性说明会作为正文前缀
  保留，但不会替代论文全文。
- 若没有可获取的开放获取版本，会记录 DOI 并回退到提交说明，保证流程不中断。

设置 `FETCH_PAPER_PDFS=0` 或 `CHECK_MENTOR_OFFLINE=1` 可关闭自动下载。

### 官方报告模式

`REPORT_OFFICIAL` 默认开启，生成适合公开展示的正式报告，信息优先级严格如下：

1. **教师要求（最高优先级）**：提交包中教师填写的研究方向、期望与寄语会被提取到
   `data/<teacher>/teacher_requirements.md`，并注入单篇分析、综合与翻译的全部提示词；
   报告必须体现这些要求，且不得与之矛盾。
2. **教师提供的论文信息（第二优先级）**：全部分析以论文事实为依据，模型不得臆造。

官方模式同时使用正式标题、隐藏公开网络检索章节、去除机器流程措辞与不确定性声明，
并让本科生项目建议对齐教师给出的研究方向。设置 `REPORT_OFFICIAL=0` 可恢复含网络
章节的风格；单次运行可用 `--include-web-research` / `--no-include-web-research` 覆盖。

### 公开网络信息检索

`WEB_RESEARCH` 默认开启，但官方报告模式不会展示该章节。前置模型读取论文标题后
生成少量检索词，流程随后：

1. 按 DOI / 标题在 [OpenAlex](https://openalex.org) 查询引用量、期刊、年份、作者与摘要；
2. 优先通过 DOI 论文的作者关系定位教师本人，失败时再用精确姓名检索作者档案；
3. 配置 `TAVILY_API_KEY` 时，额外补充通用网页搜索结果；
4. 由最终模型仅依据这些证据撰写 `## 四、公开网络信息补充`，所有来源同步列入附录。

该步骤是尽力而为的：超时、查无结果或 API 限流都会被跳过，不会阻塞主报告。
响应缓存 7 天，位于 `cache/web_research/`。教师姓名与论文标题会发送给 OpenAlex；
只有配置了 Tavily 时才会再发送给 Tavily，其他个人数据不会外传。设置
`WEB_RESEARCH=0` 或 `CHECK_MENTOR_OFFLINE=1` 可完全关闭外部检索。自动匹配的
同名作者可能出错，该章节会标注“机器检索、未经人工核验”，正式使用前请自行复核。

### 扩展新输入格式

所有格式统一经过 [`core/ingestion.py`](core/ingestion.py) 的适配器注册表。实现
`can_handle` 与 `discover` 后注册即可，分析与报告层无需改动：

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

## 部署为 Web 服务

内置 FastAPI 服务，把命令行流程变成浏览器应用：上传提交包，后台排队生成，
然后直接查看报告与 Dashboard。默认单进程部署。

### 本地运行

```bash
pip install -r requirements-server.txt

export OPENAI_API_KEY="sk-..."
export OPENAI_API_BASE="https://api.ofox.io/v1"
export CHECK_MENTOR_API_TOKEN="change-me"   # 可选，建议启用

uvicorn server:app --host 0.0.0.0 --port 8000 --workers 1
```

浏览器打开 `http://localhost:8000`；OpenAPI 文档在 `http://localhost:8000/docs`。

| 端点 | 用途 |
|---|---|
| `GET /` | 上传界面与教师画像列表 |
| `GET /healthz` | 健康检查 |
| `GET /api/teachers` | 教师列表（报告 / Dashboard 状态） |
| `POST /api/analyze` | 多文件上传（`files`、`teacher`、`test_mode`、`language`、`use_mineru`）→ 任务 |
| `GET /api/jobs/{id}` | 任务状态、论文数量、产物链接 |
| `POST /api/teachers/{teacher}/generate` | 使用已有 `data/<teacher>` 一键重新生成（无需重传） |
| `GET /review/{teacher}` | 提交内容 × 生成报告审核对比，含一键生成按钮 |
| `GET /dashboard/{teacher}` | 自包含可视化 Dashboard（缺失时按需生成） |
| `GET /report/{teacher}` | 渲染后的报告页面 |
| `GET /report/{teacher}/download` | 下载 Markdown 原文 |

运行特性：

- 任务在 `ThreadPoolExecutor` 中单线程排队，状态持久化到
  `<workspace>/runtime/jobs/`，服务重启后仍可查询。
- 设置 `CHECK_MENTOR_API_TOKEN` 后，上传、任务、审核与一键生成 API 需要
  Bearer Token；审核页也支持 `?token=...` 便于浏览器访问。Dashboard / 报告
  为只读产物，默认公开以便分享。若数据需要保密，请在反向代理层为整个服务加认证。
- 上传文件名会被清洗，教师名会做路径穿越校验，上传总量受
  `CHECK_MENTOR_MAX_UPLOAD_MB` 限制。
- 产物写入工作区的 `output/`；Dashboard 缺失时首次访问自动生成。
- 入库时会保存 `data/<teacher>/submission_snapshot.json`，记录教师自述、
  要求和论文重要性说明。审核页据此与报告逐条对照，标记可能遗漏的要求和论文；
  覆盖比例按 DOI / 标题 / 关键词自动估计，仅作为人工复核提示。功能上线前的
  历史数据没有快照时会退化为 `metadata_items.json` + 教师要求。
- “一键生成”直接复用已入库数据重新运行分析，不修改提交快照，也不需要重新上传。

### Docker

```bash
cp .env.example .env        # 填写 OPENAI_API_KEY，可选填写 API Token
docker compose up -d --build
docker compose logs -f
```

服务默认暴露在 `http://localhost:8000`（可用 `CHECK_MENTOR_PORT` 修改）。
持久化命名卷：

| 卷 | 容器路径 | 内容 |
|---|---|---|
| `checkmentor_workspace` | `/app/workspace` | `data/`、`output/`、`runtime/` |
| `checkmentor_output` | `/app/output` | 流水线原始输出 |
| `checkmentor_log` | `/app/log` | 各工作流 JSON 日志 |
| `checkmentor_cache` | `/app/cache` | PDF 转换与下载缓存 |

导出产物：

```bash
mkdir -p docker-output
docker compose cp check-mentor:/app/workspace/output/. ./docker-output/
```

### 反向代理

在 Caddy / Nginx / 云负载均衡上终止 TLS。Caddyfile 示例：

```caddyfile
example.com {
    reverse_proxy 127.0.0.1:8000
}
```

每个容器只运行 **一个** 应用 worker：任务队列在进程内。若需水平扩容，
请把 `core/webapp.py` 中的执行器替换为外部队列（Celery/RQ），并把任务状态
迁移到共享存储。

## 其他命令

### 分析已有数据

```bash
# 单人：默认读取 data/<name>
python main.py analyze --target "张三"

# 指定数据目录
python main.py analyze --target "张三" --data-root "data/张三"

# 系所批量分析（名单文件每行一个教授）
python main.py analyze --target "物理系" --list-file "data/professors.txt"

# 测试模式
python main.py analyze --target "张三" --test-mode
```

### 数据流水线模块

```bash
# 一条龙：DOI 获取 -> PDF 下载 -> Markdown
python main.py run --module all --teacher "张三"

# 单独运行
python main.py run --module auto_doi_gain --teacher "张三"
python main.py run --module doi2pdf --teacher "张三" --input state/.../doi_manifest.json
python main.py run --module pdf2md --teacher "张三" --input state/.../pdf_manifest.json
python main.py run --module md2doi --teacher "张三" --input "data/张三/main"
python main.py run --module report --teacher "张三"

# 等价于 main.py pdf
python main.py run --module pdf_report --teacher "张三" --input "papers/张三"
```

模块状态保存在 `state/<module>/`，日志保存在 `logs/<module>/`。

### 可视化控制台

```bash
python main.py gui
```

## 目录结构

```
Check-Mentor-finnal/
├── main.py                    # CLI 入口（analyze / pdf / dashboard / run / gui）
├── server.py                  # FastAPI 生产入口
├── core/
│   ├── ingestion.py           # 输入适配器、PDF 解析、元数据补全
│   ├── auto_report.py         # PDF -> 规范化数据 -> 报告
│   ├── paper_fetch.py         # DOI / arXiv -> 开放获取 PDF 与摘要
│   ├── dashboard.py           # 自包含 HTML Dashboard
│   ├── review.py              # 提交快照 × 报告覆盖对比
│   ├── webapp.py              # Web UI、上传/任务 API、鉴权、任务存储
│   ├── workflow_orchestrator.py
│   ├── workflows/             # 三条分析工作流与共用基类
│   ├── final_analysis.py      # 综合与翻译
│   ├── metadata_manager.py
│   ├── report.py
│   ├── llm.py                 # LLM 工厂（前置 / 最终 / 回退 / Gemini）
│   ├── text_utils.py          # 结构感知截断
│   ├── workflow.py            # 流水线调度器
│   └── app.py                 # Tkinter 控制台
├── auto_doi_gain/             # DOI 获取
├── doi2pdf/                   # DOI -> PDF
├── pdf2md/                    # PDF -> Markdown（含 MinerU）
├── md2doi/                    # 引文追踪
├── tests/                     # pytest 测试（不调用 LLM）
├── requirements.txt
├── requirements-server.txt
├── Dockerfile
├── docker-compose.yml
├── setup_windows_env.bat
└── .env.example
```

运行期与用户数据目录（`data/`、`state/`、`logs/`、`output/`、`cache/`、
`raw_data/`、`temple/`）按需创建，均已被 git 忽略。

## 测试

```bash
python -m pytest -q
```

测试覆盖输入适配器、多种提交 schema 与 `summary.md` 兜底、标识符提取、去重、
元数据处理、公开网络检索（使用假 HTTP）、智能截断、批量运行、Dashboard 渲染、
提交快照与报告覆盖审核、Web 服务路由/鉴权/上传/任务/一键重生成，以及使用
模拟编排器的 PDF → 报告端到端流程；不会发起任何 API 调用。

## 安全

- 凭据仅从 `.env` 读取，源码中不含硬编码密钥。
- `.env`、用户数据与生成的报告均已被 git 忽略。
- 公开网络检索可关闭（`WEB_RESEARCH=0`），且只访问 OpenAlex / Tavily，
  不会读取论文列表与缓存之外的本地文件。
- Web 服务会清洗上传文件名与教师名、限制上传总量，并支持
  `CHECK_MENTOR_API_TOKEN` 保护上传、任务、审核与一键生成 API；审核页包含
  教师原始提交内容，启用 Token 后需通过 `?token=` 或 Bearer 访问。
  Dashboard 与报告为只读页面；若产物需要保密，请在 TLS 反向代理层增加整体认证。
- 发布前建议自查：`git grep -nE "(sk-|AIza)[A-Za-z0-9_-]{16,}"`。

## 许可证

[MIT](LICENSE)
