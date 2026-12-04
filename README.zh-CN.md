<p align="center">
  <img src="assets/logo-banner.png" alt="Check-Mentor · 学术开盒" width="880">
</p>

# Check-Mentor

**把一组 PDF 论文，全自动变成一份学术画像报告。**

Check-Mentor 接受教授论文的 PDF（单文件、目录、ZIP 或 JSON 清单），将其解析为结构化
Markdown，通过 Crossref / arXiv 补全元数据，运行两条 LLM 分析工作流，并输出目标语言的报告。

**开源地址：<https://github.com/Srusru6/Check-Mentor-finnal>**

[English](README.md)

---

## 主要特性

- **一条命令，PDF 直接出报告** —— 无需手工准备 Markdown。
- **结构感知解析** —— 优先 `pymupdf4llm`，回退 PyMuPDF，扫描件可选 MinerU OCR。
- **自动元数据补全** —— DOI / arXiv 识别 + Crossref / arXiv 查询，支持离线模式。
- **公开网络信息检索** —— 前置模型自动生成检索词，查询 OpenAlex（可选 Tavily），
  把引用量、期刊、作者公开档案等证据写入带链接的“公开网络信息补充”章节。
- **完整发表记录** —— 通过 OpenAlex / Crossref / Semantic Scholar / ORCID
  交叉汇总教师全部公开论文；教师提交清单标记为“重要代表作”，其余公开记录
  作为总结 AI 的次要信息，并计入 Dashboard 的全部论文统计。
- **玻尔公开学者档案** —— 通过 Bohrium 官方 API（或 `data/<teacher>/bohrium_scholar.json`
  中配置的 scholar ID）抓取单位、引用、h-index、研究方向与教育/工作经历；
  论文列表并入公开记录，姓名/单位用于修正 OpenAlex 同名作者误匹配。
- **两级 LLM 分工** —— 前置模型负责单篇分析、聚类与评分；最终模型负责结构化综合、目标语言写作与 Dashboard 翻译。
- **两条分析工作流** —— 教授贡献与领域热点；本科生项目推荐已从流程中彻底删除，
  不会再生成。
- **集中式提示词配置** —— 全部 LLM 提示词位于 `config/prompts.yaml`，按可复用规则、
  system/user 消息对与单文本模板组织，自动处理占位符与花括号转义。
- **目标语言直接写作** —— 最终报告基于结构化论文级事实直接撰写，不再逐句翻译英文
  摘要；DOI / 文件名式标题会先从论文正文或公开元数据修复为真实标题。
- **面向本科生的官方报告** —— 使用通俗的第三人称介绍；正文每次提到教师都使用
  “姓名 + 敬称”（如“乔宏教授”）且不出现论文标题，`[^n]` 上标引用可点击跳转到
  文末的确定性参考文献表。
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
        └──────────────────────────────────────────┘
                  │
                  ▼  Bohrium 公开学者档案（可选）
        姓名 / 单位 / 引用 / h-index / 研究方向 / 论文列表
                  │
                  ▼  OpenAlex / Crossref / Semantic Scholar / ORCID
        完整公开发表记录（Bohrium + OpenAlex 作者作品 + 交叉验证）
        教师提交清单 → 重要代表作；其余记录 → 次要信息
                  │
                  ▼  最终模型（结构化综合 + 目标语言写作）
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
LLM_MODEL_FINAL="gpt-4.1"         # 综合 / 报告写作 / Dashboard 翻译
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
| `LLM_TIMEOUT` | 否 | `90` | OpenAI 兼容接口单次请求超时（秒） |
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
| `HOMEPAGE_LLM` | 否 | `1` | 设为 `0` 时主页只使用规则回退内容（不调用模型） |
| `HOMEPAGE_WEB` | 否 | `1` | 设为 `0` 时主页不使用公开网络证据 |
| `CHECK_MENTOR_AUTO_HOMEPAGE` | 否 | `1` | 上传完成报告后自动生成最新版个人主页；`0` 改为手动生成 |
| `CHECK_MENTOR_AI_EDIT_MONTHLY_QUOTA` | 否 | `100` | 每个账号每自然月（北京时间）AI 协同修改额度；`0` 表示不限 |
| `OPENALEX_MAILTO` | 否 | — | OpenAlex polite pool 联系邮箱 |
| `OPENALEX_API_KEY` | 否 | — | 可选的 OpenAlex API Key（更高配额） |
| `TAVILY_API_KEY` | 否 | — | 可选的通用网页搜索服务 |
| `PUBLICATION_CATALOG` | 否 | `1` | 汇总教师完整公开发表记录（OpenAlex / Crossref / Semantic Scholar / ORCID） |
| `PUBLICATION_CATALOG_MAX_WORKS` | 否 | `400` | 每个来源最多拉取的论文数 |
| `PUBLICATION_CATALOG_PROMPT_LIMIT` | 否 | `120` | 送入总结提示词的公开记录条数上限 |
| `PUBLICATION_CATALOG_TIMEOUT` | 否 | `20` | 公开发表记录单次请求超时（秒） |
| `SEMANTIC_SCHOLAR_API_KEY` | 否 | — | 可选；未配置时 Semantic Scholar 共享配额容易限流 |
| `SUPPLEMENT_PAPERS` | 否 | `1` | 论文不足时自动从公开记录下载最新论文补足 |
| `MIN_ANALYSIS_PAPERS` | 否 | `20` | 触发补充的目标 main 论文数 |
| `SUPPLEMENT_MAX_ATTEMPTS` | 否 | `40` | 最多尝试的公开记录条数（含下载失败） |
| `BOHRIUM` | 否 | `1` | 抓取 Bohrium 公开学者档案（设为 `0` 关闭） |
| `BOHR_ACCESS_KEY` | 否 | — | Bohrium 官方 OpenAPI Key；未配置时使用本地 scholar ID |
| `BOHRIUM_TIMEOUT` | 否 | `15` | Bohrium 单次请求超时（秒） |
| `BOHRIUM_MAX_PAPERS` | 否 | `200` | 最多抓取的 Bohrium 论文数 |
| `BOHRIUM_CACHE_TTL` | 否 | `604800` | Bohrium 响应缓存秒数 |
| `BOHRIUM_WEB_API_BASE` | 否 | `https://dicp.bohrium.com/bohrapi/v1` | 无 Key 时使用的公开接口 |
| `MINERU_TOKEN` | 否 | — | 扫描件 OCR |
| `CHECK_MENTOR_OFFLINE` | 否 | — | 设为 `1` 禁用 Crossref / arXiv / OpenAlex / Tavily / Bohrium |
| `CHECK_MENTOR_WORKSPACE` | 否 | 仓库根目录 | 服务端工作区（`data/`、`output/`、`log/`、任务状态） |
| `CHECK_MENTOR_PROMPTS_FILE` | 否 | `config/prompts.yaml` | 覆盖集中式提示词配置文件路径 |
| `CHECK_MENTOR_AUTH_MODE` | 否 | `session` | `session` 登录、`token` 旧版 Bearer、`off`（仅开发） |
| `CHECK_MENTOR_SESSION_HOURS` | 否 | `12` | 会话绝对有效期 |
| `CHECK_MENTOR_SESSION_IDLE_MINUTES` | 否 | `30` | 会话空闲超时 |
| `CHECK_MENTOR_MAX_SESSIONS` | 否 | `5` | 每用户并发会话数（超出淘汰最旧） |
| `CHECK_MENTOR_LOGIN_MAX_FAILS` | 否 | `5` | 账号锁定前的失败次数 |
| `CHECK_MENTOR_LOGIN_LOCK_SECONDS` | 否 | `900` | 账号锁定时间 |
| `CHECK_MENTOR_LOGIN_IP_MAX_FAILS` | 否 | `20` | 单 IP 在窗口内失败上限（超出返回 429） |
| `CHECK_MENTOR_LOGIN_IP_WINDOW_SECONDS` | 否 | `600` | 单 IP 失败统计窗口 |
| `CHECK_MENTOR_PASSWORD_MIN_LENGTH` | 否 | `12` | 密码最小长度 |
| `CHECK_MENTOR_SECURE_COOKIES` | 否 | 自动 | 强制 `Secure` Cookie（`1`）或关闭（`0`） |
| `CHECK_MENTOR_REQUIRE_HTTPS` | 否 | `0` | 将 HTTP 重定向到 HTTPS（TLS 部署时设 `1`） |
| `CHECK_MENTOR_ALLOW_API_TOKEN` | 否 | `0` | 会话模式下仅对 `/api/*` 接受静态 Token |
| `CHECK_MENTOR_ENABLE_DOCS` | 否 | `0` | 暴露 `/docs` + `/openapi.json`（仍需登录） |
| `FORWARDED_ALLOW_IPS` | 否 | `127.0.0.1` | 可信反向代理地址（用于 `X-Forwarded-*`） |
| `HOST` | 否 | `127.0.0.1` | `python server.py` 的绑定地址（Docker 内为 `0.0.0.0`） |
| `CHECK_MENTOR_API_TOKEN` | 否 | — | 旧版 Bearer Token（或可选机器 Token） |
| `CHECK_MENTOR_REVIEWER_PASSWORD` | 否 | — | 设置后启用共享审核登录（仅密码）；至少 6 位 |
| `CHECK_MENTOR_REVIEWER_USERNAME` | 否 | `reviewer` | 共享审核账号在 auth.db 中的用户名 |
| `CHECK_MENTOR_MAX_UPLOAD_MB` | 否 | `200` | 单次提交（批量时为单个文件）的上传大小上限 |
| `CHECK_MENTOR_MAX_BATCH_MB` | 否 | `500` | 单次批量上传的总大小上限 |
| `CHECK_MENTOR_MAX_BATCH_FILES` | 否 | `20` | 单次批量上传的文件数上限 |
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

# 基于已有材料生成非官方 AI 个人主页
python main.py homepage --teacher "张三"
python main.py homepage --teacher "张三" --refresh --open

# 重建所有已有教师的个人主页
python main.py homepage --all --refresh
```

### 非官方教师主页（AI）

`python main.py homepage` 生成 `output/<teacher>_homepage.html`：一个介绍教师
研究方向、代表工作、公开网络信息与给学生的寄语的个人主页。它由独立的 AI
流程基于 `data/<teacher>/` 下的原始材料生成：教师提交的论文元数据、公开学术
记录、Bohrium 档案、教师要求，以及可选的公开网络证据。

主页的 **AI 内容与官方报告分离**，但主页会把已生成的官方报告作为独立区块展示：

| | 非官方主页 | 官方报告 |
|---|---|---|
| 目的 | 向访问者介绍教师 | 正式的学术画像 |
| 语气 | 友好、欢迎、AI 撰写 | 正式、客观、中性 |
| 公开网络信息 | 允许出现 | 官方模式下隐藏 |
| 数据来源 | 原始 `data/<teacher>/` 材料 | 两条分析工作流 + 综合 |
| 对教师的评价 | 可作有依据的介绍 | 明确避免，只陈述研究事实 |
| 官方报告展示 | 文末“官方报告”区块嵌入全文（只读） | 独立 `/report/<teacher>` 页面 |
| 产物 | `output/<teacher>_homepage.html` | `output/<teacher>_final_report.md` |
| 缓存 | `data/<teacher>/homepage_content.json` | `output/<teacher>_final_report.md` |

主页的 AI 生成器不会读取 `log/<teacher>_*_output.json`、
`dashboard_i18n.json` 或最终报告，因此报告结论不会混入 AI 叙述。若
`output/<teacher>_final_report.md` 已存在，`render_homepage` 会在文末
“官方报告”区块中只读嵌入报告全文；该区块不参与 AI 生成，报告更新后重建
主页即可同步。没有可用模型时会基于同一批原始材料进行确定性回退；
`--no-ai` 强制使用回退内容，`--no-include-web` 关闭公开网络信息，
`--refresh` 忽略缓存重新生成。Web 界面在 `/home/<teacher>` 提供主页；
首页采用全屏沉浸式 Canvas“导师星图”：以北京大学物理学院为总中心、各系所为分中心，
水面般的网状结构缓慢起伏，教师名字作为星点；鼠标移入会形成科幻透镜并放大附近标签、
扰动网格，支持滚轮缩放、拖拽平移、单击选择并聚焦、双击进入主页；同时保留全屏卡片
视图与通过状态筛选。上传与审核分别位于 `/upload` 和 `/review`。新上传任务
在报告完成后会自动生成最新版主页（`CHECK_MENTOR_AUTO_HOMEPAGE=0` 可关闭），
也可在审核页手动点击“生成主页 / 重建主页”。

### 可视化 Dashboard

每次 `pdf` 运行都会同时生成 `output/<teacher>_dashboard.html`：一个自包含、
可离线打开的静态页面，包含核心指标卡片、全部论文年度分布（按重要代表作 /
公开来源分段）、期刊与来源结构、研究方向、领域热点、重点论文
四维雷达图，以及带 DOI 链接的全部论文清单。教师提交清单中的论文标记为
“重要代表作”，来自 OpenAlex / Crossref / Semantic Scholar / ORCID 的补充记录
标记为“公开来源”；公开来源表格默认折叠，便于先看代表作。

页面内联全部 CSS 与 SVG，不依赖 CDN、外部字体或统计脚本，可直接在浏览器
打开或原样分享。无需重新运行模型即可重建：
`python main.py dashboard --teacher <姓名>`。

### 输出

| 路径 | 内容 |
|---|---|
| `output/<teacher>_final_report.md` | 最终官方报告 |
| `output/<teacher>_homepage.html` | 非官方 AI 个人主页 |
| `output/<teacher>_dashboard.html` | 自包含可视化 Dashboard |
| `output/<teacher>_report_run.json` | 运行摘要（数量、输入、时间戳） |
| `output/<teacher>_regenerate_run.json` | 一键重生成运行摘要（Web 服务） |
| `output/pdf_report_batch.json` | 批量运行摘要（`--all`） |
| `data/<teacher>/main/` | 核心代表作（Markdown） |
| `data/<teacher>/ref1/` | 领域参考论文 |
| `data/<teacher>/cited/` | 额外参考论文 |
| `data/<teacher>/metadata_items.json` | 补全后的元数据 |
| `data/<teacher>/homepage_content.json` | 缓存的主页 AI 内容（与报告日志分离） |
| `data/<teacher>/publication_catalog.json` | 完整公开发表记录（重要代表作 + 公开来源补充） |
| `data/<teacher>/bohrium_profile.json` | Bohrium 公开学者档案与论文列表 |
| `data/<teacher>/bohrium_scholar.json` | 可选：手动指定 Bohrium scholar ID |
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
   `data/<teacher>/teacher_requirements.md`，并注入单篇分析、综合与最终写作的全部提示词；
   报告必须体现这些要求，且不得与之矛盾。
2. **教师提供的论文信息（第二优先级）**：全部分析以论文事实为依据，模型不得臆造。

官方模式同时使用正式标题、隐藏公开网络检索章节、去除机器流程措辞与不确定性声明。
报告面向本科生，以第三人称通俗介绍研究方向：正文不出现教师原名，不出现论文标题、
作者姓名或 DOI，也绝对不生成本科生项目推荐。研究内容通过 `[^n]` 上标引用标注，
点击后跳到文末；论文标题、期刊、年份与 DOI 链接只出现在由确定性代码生成的参考
文献表中。官方报告明确禁止评价教师本人：只陈述研究主题、方法与有据可查的结果，
删除赞扬、排名、声望等评价性语句，也不推断教师性别或使用带性别的代词。

“教授寄语”不经过模型改写，由确定性代码直接复制教师提交的原文；如果教师没有
提交寄语则省略该节。报告末尾还会附上教师提交原文，并自动剔除“导师备注”等内部
维护信息。更温暖、
可含公开网络信息的介绍放在非官方主页中，并始终标注为非官方版本。设置 `REPORT_OFFICIAL=0` 可恢复含网络章节的风格；单次运行可用
`--include-web-research` / `--no-include-web-research` 覆盖。

### 审核账号、报告编辑与版本历史

- 管理员在 `/admin/users` 创建多个**审核编辑**账号。每个账号独立登录；管理员可禁用、重置密码或删除账号。也可用 CLI：`python -m core.auth add-user <用户名> --editor`。
- `/review/<teacher>` 现在是**阅读模式**：只能查看现有报告与提交对比、发表审核意见，不能直接生成、修改或覆盖报告；修改统一在 `/report/<teacher>/edit` 进行。
- 审核编辑和管理员可从阅读页进入 `/report/<teacher>/edit`，用 Markdown 工具栏和实时预览直接修改报告；保存时作者由会话强制写入，不接受客户端伪造。源码与预览滚动同步：点击预览块会选中对应源码行，移动源码光标则会高亮并滚动到对应预览块。
- 每次保存都会在 `/report/<teacher>/versions` 留下新版本；支持查看、对比和恢复旧版本，恢复也会生成新版本，旧历史永不删除。
- 编辑器右侧是常驻的“AI 协同修改”对话栏：把当前报告与教师的 Skill 材料（提交说明、论文摘录、分析日志、发表记录）一起交给模型，支持多轮修改要求，生成完整修改稿和差异；采用后再由人工保存为版本。人工协同修改固定使用 `LLM_MODEL_FRONT`（生产环境为高性价比 Luna 模型），不占用最终报告模型；每次调用的模型、耗时与 Tokens 都会按账号记录。
- 管理员可在 `/admin/activity` 统一查看各账号提交的报告修改、审核意见、本月 AI 协同修改额度，以及每次调用的模型、耗时、Tokens 和错误。主页画廊支持“全部 / 已通过 / 未通过”筛选。所有界面时间均为北京时间（`Asia/Shanghai`）。
- `/api/teachers/<teacher>/skill` 可下载该教师的 Skill ZIP：包含 `SKILL.md`、提交原文、报告、论文 Markdown、分析日志、发表记录和 `manifest.json`，便于后续 Agent 使用或二次开发。

### 提示词与输出语言

单篇分析、聚类与评分仍使用英文提示词；**最终报告不再从英文稿逐句翻译**。新增的
写作步骤接收结构化论文级分析、修复后的论文元数据、教师要求、热点问题与引用编号，
直接用目标语言（默认 `Chinese`）撰写报告。这样能避免翻译腔，并生成面向本科生的
通俗第三人称介绍。写作输入不包含论文标题、DOI 或作者姓名；教师姓名以“姓名 +
敬称”的形式提供，正文每次提到教师都沿用该敬称。正文只用
`[^n]` 上标引用，文末由确定性代码生成一份去重的参考文献表，包含真实标题、期刊、
年份和 DOI/链接。教师论文与领域调研文献共用同一套脚注编号；未被正文点名的领域
文献也会保留在文末注释中。本研项目推荐既不请求也不渲染。

分析开始前，`core/title_repair.py` 会修复 DOI / 文件名式标题：先查公开发表记录，
再从论文 Markdown 正文提取真实标题，最后回退到 OpenAlex / Crossref / arXiv。修复
结果会写回 `metadata_items.json` 与 `publication_catalog.json`，并同步到已有的分析
缓存与日志，避免旧缓存把占位标题带进新报告。

**全部提示词集中在 [`config/prompts.yaml`](config/prompts.yaml)。** 加载器
`core/prompt_config.py` 负责替换 `{name}` 占位符并处理 LangChain 的花括号转义，
因此配置里的 JSON 示例可以直接使用普通 `{` / `}`。`rules.*` 是可复用的规则块
（英文输出、官方报告中性表述、教师要求优先级等），`messages.*` 是 system/user
消息对，`templates.*` 是单文本模板。设置
`CHECK_MENTOR_PROMPTS_FILE=/path/to/prompts.yaml` 可使用其他配置文件。

Dashboard 的叙述字段在同一次运行中翻译，并保存到
`data/<teacher>/dashboard_i18n.json`；`build_dashboard` 会用其中的译文覆盖分析
日志里的英文内容，使 Dashboard 与报告语言一致。Dashboard 的静态标签本身已是中文。
重新生成报告会刷新该翻译文件；英文报告会跳过翻译并删除旧的翻译文件。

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

### 完整发表记录与全部论文统计

即使官方模式不展示公开网络章节，生成画像时仍会汇总教师的完整公开发表记录
（`PUBLICATION_CATALOG=1`，默认开启）：

1. 用提交论文的 DOI / 标题在 OpenAlex 定位作者，获取 ORCID 与作者档案；
2. 按 ORCID 拉取 Crossref 作品，读取 ORCID 公开档案，并通过 Semantic Scholar
   补充作者作品；
3. 合并去重后，教师提交清单中的论文标记为 `representative = True`
   （**重要代表作**），其余记录作为**公开来源补充**；
4. OpenAlex 中无法被 Crossref / ORCID 或共同作者证实的记录会被过滤，
   降低同名作者误计入的风险；
5. 结果写入 `data/<teacher>/publication_catalog.json`。总结模型会把公开记录
   作为**次要信息**使用（拓宽长期轨迹、发表平台与影响力，不替代论文全文分析）；
   Dashboard 则以全部论文为口径统计年度分布、来源结构与引用量。

该步骤是尽力而为的：Semantic Scholar 未配置 Key 时容易限流，失败只记录在
`errors` 中，不影响报告。响应缓存 7 天，位于 `cache/publications/`。设置
`PUBLICATION_CATALOG=0` 或 `CHECK_MENTOR_OFFLINE=1` 可关闭。

### 自动补充论文（少于 20 篇时）

当 `data/<teacher>/main/` 中的论文少于 `MIN_ANALYSIS_PAPERS`（默认 20 篇）时，
流程会在分析前从公开发表记录中按年份从新到旧挑选尚未入库的论文：

1. 使用 DOI / 链接尝试下载开放获取全文；没有全文时至少获取公开摘要；
2. 入库到 `data/<teacher>/main/`，与教师提交论文一起参与分析；
3. 在 `metadata_items.json`、`ingestion_manifest.json` 和
   `data/<teacher>/supplement_manifest.json` 中标记 `supplemented: true`；
4. 审核页会把这些论文单独列为“自动补充论文”，标注来源（OpenAlex /
   Bohrium 等）和全文/摘要状态，方便维护人员核对作者身份与相关性。

设置 `SUPPLEMENT_PAPERS=0` 可关闭；补充依赖网络，`CHECK_MENTOR_OFFLINE=1`
时自动跳过。`SUPPLEMENT_MAX_ATTEMPTS` 控制最多尝试多少条公开记录。

### 玻尔（Bohrium）公开学者档案

`BOHRIUM=1`（默认）时，流程会在汇总公开发表记录前抓取教师的 Bohrium 档案：

1. 读取 `data/<teacher>/bohrium_scholar.json` 中配置的 scholar ID；
2. 未配置 ID 但设置了 `BOHR_ACCESS_KEY` 时，调用 Bohrium 官方搜索接口按姓名
   和单位定位作者；
3. 读取公开档案（单位、论文数、引用数、h-index、研究方向、教育/工作经历）
   与论文列表（最多 `BOHRIUM_MAX_PAPERS` 篇）；
4. 写入 `data/<teacher>/bohrium_profile.json`；
5. 把 Bohrium 论文并入 `publication_catalog.json`。如果原 catalog 的作者与
   Bohrium 姓名不一致、且原匹配置信度不是 `high`，会丢弃无法在 Bohrium
   论文列表中找到的“公开来源”记录，避免同名作者误计入；
6. 档案作为**次要信息**送入贡献总结，并显示在 Dashboard 的
   “公开学术档案 · Bohrium”区块。

手动指定 scholar ID（无官方 Key 时推荐）：

```json
{
  "scholar_id": "6972840Q",
  "name": "Hong Qiao",
  "institution": "University of Chicago"
}
```

保存为 `data/<teacher>/bohrium_scholar.json` 即可。官方 OpenAPI
（`https://open.bohrium.com/openapi/v2/paper-server/scholar/search`）需要
`Authorization: Bearer $BOHR_ACCESS_KEY`；未配置 Key 时使用站点公开的只读接口，
该接口未在公开文档中承诺稳定，可能随站点调整。可通过 `BOHRIUM_WEB_API_BASE`
覆盖。所有请求视为不可信数据，只提取已知字段；响应缓存 7 天，位于
`cache/bohrium/`。设置 `BOHRIUM=0` 或 `CHECK_MENTOR_OFFLINE=1` 可关闭。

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
export OPENAI_API_BASE="https://api.openai.com/v1"

# 创建第一个登录账号（交互式，密码不会回显）
# CLI 会读取 .env，因此与服务端使用同一个 workspace
python -m core.auth add-user admin --admin

python server.py
```

浏览器打开 `http://localhost:8000` 登录。服务默认使用**会话登录**：除
`/healthz` 与 `/login` 外，所有页面和 API 都需要有效会话。OpenAPI 文档默认关闭；
设置 `CHECK_MENTOR_ENABLE_DOCS=1` 才会暴露 `/docs`（同样受访问控制保护）。

### 登录认证与访问控制

内置认证层面向公网部署设计：

- **账号只能通过命令行管理**，不提供 Web 注册：

  ```bash
  python -m core.auth list-users
  python -m core.auth add-user alice --admin
  python -m core.auth set-password alice
  python -m core.auth enable-totp alice      # 可选 TOTP 双因素
  python -m core.auth disable alice
  python -m core.auth revoke-sessions alice
  python -m core.auth unlock alice
  python -m core.auth tail-audit --lines 50
  ```

- **口令**使用标准库 salted scrypt 哈希，不保存明文，最短 12 位；**会话**为
  256 位随机令牌，服务端只存 SHA-256 摘要，具备绝对过期与空闲过期，
  Cookie 为 HttpOnly / SameSite，HTTPS 下附加 Secure；登出会撤销服务端会话。
- **TOTP** 为可选双因素，按用户启用，并防止同一时间步验证码重放；启用时
  Secret / `otpauth://` URI 只在终端显示一次。
- **首次启动引导**（可选，适合无人值守部署）：没有任何用户时，可通过
  `CHECK_MENTOR_BOOTSTRAP_USER` + `CHECK_MENTOR_BOOTSTRAP_PASSWORD_FILE`
  （推荐）在启动时创建管理员。首次登录后请移除该密钥/配置。
- **暴力破解防护**：账号连续失败默认 5 次锁定 15 分钟；单 IP 默认 10 分钟内
  失败 20 次返回 HTTP 429。
- **CSRF**：会话登录下的写操作必须携带 `X-CSRF-Token`；登录采用双提交 Cookie，
  并校验 Origin / Sec-Fetch-Site；登出为带 CSRF 的 POST。
- **审计日志**：`<workspace>/runtime/auth/audit.jsonl` 记录登录成功/失败、锁定、
  登出、用户管理等事件，不记录密码、验证码或会话令牌。
- **静态 Token 模式**（`CHECK_MENTOR_AUTH_MODE=token`）保留给机器调用；若未配置
  `CHECK_MENTOR_API_TOKEN` 会失败关闭（503）。会话模式下可设置
  `CHECK_MENTOR_ALLOW_API_TOKEN=1`，仅对 `/api/*` 接受静态 Token，不能访问 HTML 页面。
  `off` 仅用于本地开发。
- **HTTPS**：在反向代理终止 TLS，设置 `CHECK_MENTOR_REQUIRE_HTTPS=1`，并把
  `FORWARDED_ALLOW_IPS` 限定为代理地址，切勿在公网 socket 上使用 `*`。
  HTTPS 响应会附加 HSTS。

| 端点 | 用途 |
|---|---|
| `GET /login`、`POST /login` | 登录页 / 提交账号密码与可选 TOTP |
| `POST /logout` | 撤销当前会话（CSRF 保护） |
| `GET /` | 导师主页画廊（按院系分组、搜索与筛选） |
| `GET /upload` | 上传生成页：提交表单、处理流程说明与处理队列 |
| `GET /review` | 审核工作台：待审核修改与教师审核列表 |
| `GET /healthz` | 健康检查（公开） |
| `GET /api/teachers` | 教师列表（通过状态、主页 / 报告 / Dashboard 状态） |
| `POST /api/teachers/{teacher}/homepage` | 使用已有 `data/<teacher>` 排队生成非官方主页 |
| `POST /api/homepages/rebuild` | 管理员：为所有已有教师批量重建主页 |
| `POST /api/teachers/{teacher}/status` | 管理员设置教师画像是否通过（`approved`） |
| `DELETE /api/teachers/{teacher}` | 管理员删除教师画像及其数据、报告、Dashboard、审核记录与任务记录（请求体 `{"confirm": "<教师姓名>"}`） |
| `POST /api/analyze` | 多文件上传（`files`、`teacher`、`test_mode`、`language`、`use_mineru`）→ 单个任务；完成后自动生成最新版主页 |
| `POST /api/analyze/batch` | 批量上传：每个文件作为独立提交分别入队（仅单文件时可指定 `teacher`）；每份完成后自动生成主页 |
| `GET /api/queue` | 队列快照：运行中任务、按位置排序的排队任务、最近完成 |
| `GET /api/jobs/{id}` | 任务状态、排队位置、论文数量、产物链接 |
| `POST /api/teachers/{teacher}/generate` | 使用已有 `data/<teacher>` 一键重新生成（无需重传） |
| `GET /review/{teacher}` | 只读的提交内容 × 生成报告对比，可提交审核意见 |
| `POST /api/reviews/{teacher}/comments` | 提交审核意见（所有登录用户可见） |
| `GET /api/reviews/{teacher}/files` | 审核员 / 管理员查看教师入库文件、任务记录与保留的上传文件 |
| `GET /api/reviews/{teacher}/files/download` | 下载 / 查看上述文件（`scope=data` 或 `scope=upload` + `job`） |
| `GET /home/{teacher}` | 非官方 AI 个人主页（缺失时规则回退生成） |
| `GET /dashboard/{teacher}` | 自包含可视化数据看板（缺失时按需生成） |
| `GET /report/{teacher}` | 渲染后的官方报告页面（阅读模式） |
| `GET /report/{teacher}/edit` | 审核编辑 / 管理员：Markdown 报告编辑器 |
| `GET /report/{teacher}/versions` | 审核编辑 / 管理员：版本历史、差异与恢复 |
| `GET /report/{teacher}/download` | 下载 Markdown 原文 |
| `GET /api/teachers/{teacher}/skill` | 下载教师 Skill ZIP |
| `GET /admin/users` | 管理员：审核账号管理 |
| `GET /admin/activity` | 管理员：账号提交更改、AI 额度与调用明细 |
| `GET/POST /api/reports/{teacher}/versions` | 版本列表 / 保存新版本（强制署名） |
| `POST /api/reports/{teacher}/ai-edit` | 使用教师 Skill 上下文进行 AI 协同修改 |

运行特性：

- **删除教师画像**：管理员在教师列表点击“删除”并输入教师姓名确认后，会清理
  `data/<teacher>`、个人主页 / 报告 / Dashboard / 运行摘要、日志与分析缓存、
  审核意见、报告版本、通过状态、任务记录和保留的上传文件。有排队或运行中任务时
  拒绝删除。
- **主页生成**是独立的任务类型（`homepage`）：可以为其他教师同时生成报告，但同一
  教师不能同时有多个任务。首页的教师卡片画廊展示主页状态，管理员还可使用“重建全部
  主页”为 `data/` 下的每位教师批量入队。主页内容有缓存，只有显式 `refresh` 时才重新
  调用模型；模型不可用时规则回退保证 `/home/<teacher>` 仍可访问。
- 任务在 `ThreadPoolExecutor` 中按提交顺序排队，状态持久化到
  `<workspace>/runtime/jobs/`，服务重启后仍可查询（未完成任务会标记失败，
  需重新提交）。
- 首页“处理队列”面板每 2 秒刷新，明确显示处理中任务、排队位置与最近完成；
  也可直接调用 `GET /api/queue` 获取同样的队列快照。
- **批量上传**：在提交模式中选择“批量提交”，每个文件会作为一份独立提交
  分别推导教师姓名并入队；`/api/analyze/batch` 一次最多接受
  `CHECK_MENTOR_MAX_BATCH_FILES` 个文件，总大小受 `CHECK_MENTOR_MAX_BATCH_MB`
  限制。批量入队的任务按提交顺序依次处理。
- 报告、Dashboard、审核页与任务 API 全部位于登录之后；分享报告需要分享账号，
  或在反向代理层再加一层访问白名单。
- 设置 `CHECK_MENTOR_REVIEWER_PASSWORD` 后，登录页会出现“审核人员登录”入口：
  审核员共用一个简单密码，只能查看报告、Dashboard、提交对比，可下载 Markdown，
  并可在对比页提交审核意见；共享审核账号为只读，不能修改报告。报告编辑与
  版本历史仅对审核编辑 / 管理员开放。审核员不能上传、生成或访问任务 API。
  修改密码会自动更新共享账号并撤销审核员的旧会话。
- **教师通过状态**：每位教师在“已有教师画像”列表中显示“已通过 / 未通过”标记
  （默认未通过），记录更新人与更新时间；只有管理员可以点击“标记通过 /
  取消通过”修改状态，审核员和普通用户只能查看。状态保存在
  `<workspace>/runtime/reviews/teacher_status.db`，重启后仍然有效。
- **上传文件与记录**：审核员和管理员可在审核页查看该教师的全部入库文件
  （Markdown、元数据、提交快照、ingestion 清单等，支持在线查看 / 下载）、
  历史任务记录（上传分析 / 重新生成、状态、时间、批次、错误），以及保留的
  原始上传文件。原始文件保留由 `CHECK_MENTOR_KEEP_UPLOADS=1` 控制；
  未开启时仅能看到入库后的文件，历史已清理的上传无法恢复。
- **报告编辑与版本历史**：审核编辑和管理员直接在 `/report/<teacher>/edit`
  中修改报告；每次保存都会在 `<workspace>/runtime/reports/versions.db` 追加
  新版本，支持查看、对比和恢复，历史永不删除。审核页本身只读，仅接收审核
  意见。旧的修改建议 API 保留用于兼容，但界面已不再展示。
- 上传文件名会被清洗，教师名会做路径穿越校验，上传总量受
  `CHECK_MENTOR_MAX_UPLOAD_MB` 限制。
- 产物写入工作区的 `output/`；Dashboard 缺失时首次访问自动生成。
- 入库时会保存 `data/<teacher>/submission_snapshot.json`，记录教师自述、
  要求和论文重要性说明。提交包中的 Markdown 会先做分段清洗：删除提交模板、
  “使用说明”和论文清单，保留个人简介、研究方向、导师寄语与招生要求；即使
  导师寄语排在论文清单之后也不会被截掉。审核页突出展示教师自述和导师寄语，
  逐条覆盖检查收进可展开明细，避免模板文字淹没教师原话。覆盖比例按 DOI /
  标题 / 关键词自动估计，仅作为人工复核提示。功能上线前的历史数据没有快照时
  会退化为 `metadata_items.json` + 教师要求。
- “一键生成”直接复用已入库数据重新运行分析，不修改提交快照，也不需要重新上传。

### Docker

```bash
cp .env.example .env        # 填写 OPENAI_API_KEY 与认证配置
docker compose up -d --build
docker compose logs -f

# 在容器内创建第一个管理员（交互式）
docker compose exec check-mentor python -m core.auth \
  --workspace /app/workspace add-user admin --admin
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

设置 `CHECK_MENTOR_REQUIRE_HTTPS=1`、`CHECK_MENTOR_SECURE_COOKIES=1`，让应用
只监听回环地址（`HOST=127.0.0.1`，`server.py` 部署默认值），并把
`FORWARDED_ALLOW_IPS` 限定为代理地址（上面的 Caddy 示例为 `127.0.0.1`）。
代理需转发 `X-Forwarded-Proto`、`X-Forwarded-For` 与 `Host`。不要在向 `*`
信任转发头的同时把 Uvicorn 端口直接暴露到公网。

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
├── main.py                    # CLI 入口（analyze / pdf / homepage / dashboard / run / gui）
├── server.py                  # FastAPI 生产入口
├── config/
│   └── prompts.yaml           # 全部 LLM 提示词（rules / messages / templates）
├── core/
│   ├── prompt_config.py       # 提示词配置加载与占位符渲染
│   ├── ingestion.py           # 输入适配器、PDF 解析、元数据补全
│   ├── auth.py                # 登录会话、scrypt/TOTP、锁定、审计、命令行
│   ├── auto_report.py         # PDF -> 规范化数据 -> 报告
│   ├── paper_fetch.py         # DOI / arXiv -> 开放获取 PDF 与摘要
│   ├── homepage.py            # 非官方 AI 教师主页（与报告分离）
│   ├── title_repair.py        # 修复 DOI / 文件名式论文标题
│   ├── report_writer.py       # 结构化事实 -> 目标语言报告
│   ├── dashboard.py           # 自包含 HTML Dashboard
│   ├── review.py              # 提交快照 × 报告覆盖对比
│   ├── webapp.py              # Web UI、上传/任务 API、鉴权、任务存储
│   ├── workflow_orchestrator.py
│   ├── workflows/             # 两条分析工作流与共用基类
│   ├── final_analysis.py      # 综合、最终写作与确定性回退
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
元数据处理、公开网络检索与完整发表记录（使用假 HTTP）、智能截断、批量运行、Dashboard 渲染、
提交快照与报告覆盖审核、Web 服务路由/上传/任务/一键重生成、教师画像删除、
批量上传与队列位置、报告版本历史与编辑、审核意见，以及登录会话、CSRF、TOTP、
账号锁定/审计、Token 模式访问控制，还有使用模拟编排器的 PDF → 报告端到端
流程；不会发起任何 API 调用。

## 安全

- 凭据仅从 `.env` 读取，源码中不含硬编码密钥。
- `.env`、用户数据与生成的报告均已被 git 忽略。
- 公开网络检索可关闭（`WEB_RESEARCH=0`），且只访问 OpenAlex / Tavily；
  完整发表记录检索可单独关闭（`PUBLICATION_CATALOG=0`），只访问 OpenAlex /
  Crossref / Semantic Scholar / ORCID。两者都不会读取论文列表与缓存之外的
  本地文件。
- Web 服务会清洗上传文件名与教师名、限制上传总量，并默认用服务端会话保护
  全部页面与 API；口令使用 salted scrypt 哈希，会话令牌只存 SHA-256 摘要，
  Cookie 为 HttpOnly / SameSite，HTTPS 下附加 Secure。登录具备账号锁定与
  IP 限速，写操作校验 CSRF，响应附加 CSP、HSTS、`X-Frame-Options: DENY` 等
  安全头，审计日志位于 `<workspace>/runtime/auth/audit.jsonl`。
- 请在 TLS 反向代理后运行，设置 `CHECK_MENTOR_REQUIRE_HTTPS=1`，并将
  `FORWARDED_ALLOW_IPS` 限定为代理地址；不要把应用进程直接暴露到公网。
- 发布前建议自查：`git grep -nE "(sk-|AIza)[A-Za-z0-9_-]{16,}"`。

## 品牌资源

- `assets/logo-mark.svg`：主标志（同时作为网站 favicon）。
- `assets/logo-banner.svg` / `.png`：README 使用的横向品牌组合。
- `assets/logo-512.png`：可作为 GitHub 仓库头像。
- `.github/social-preview.png`：GitHub 社交预览图（1280×640），可在仓库设置中上传。
- `assets/site.webmanifest` 与各尺寸 PNG 用于 PWA / 主屏幕图标。

## 许可证

[MIT](LICENSE)
