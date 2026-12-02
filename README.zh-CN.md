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
- **两级 LLM 分工** —— 前置模型负责单篇分析、聚类与评分；最终模型负责综合、成文与翻译。
- **三条分析工作流** —— 教授贡献、领域热点、本科生可参与项目。
- **可扩展输入适配器** —— 新格式只需实现一个适配器类。
- **内容哈希缓存** —— PDF 转换结果以 SHA-1 缓存，重复运行秒级返回。

## 工作流程

```
 PDF 文件 / 目录 / ZIP / 清单 JSON
                  │
                  ▼
        core/ingestion.py  ·  输入适配器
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
| `MINERU_TOKEN` | 否 | — | 扫描件 OCR |
| `CHECK_MENTOR_OFFLINE` | 否 | — | 设为 `1` 禁用 Crossref / arXiv 查询 |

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
```

### 输出

| 路径 | 内容 |
|---|---|
| `output/<teacher>_final_report.md` | 最终报告 |
| `output/<teacher>_report_run.json` | 运行摘要（数量、输入、时间戳） |
| `data/<teacher>/main/` | 核心代表作（Markdown） |
| `data/<teacher>/ref1/` | 领域参考论文 |
| `data/<teacher>/cited/` | 潜在项目候选论文 |
| `data/<teacher>/metadata_items.json` | 补全后的元数据 |
| `data/<teacher>/ingestion_manifest.json` | 入库记录 |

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
| `raw_data/` 提交包 | 含 `submission.json` 的 ZIP 或目录（见下文） |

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
        ├── submission.json   # 教师信息、论文列表、研究方向自述
        ├── papers/           # 可选 PDF，自动与论文条目匹配
        └── summary.md
```

```bash
# 直接处理单个提交 ZIP
python main.py pdf --input "raw_data/submission-CM-20261201-F5E06622.zip"

# 直接传入 raw_data 目录（目录中只有一份提交时）
python main.py pdf --input "raw_data"
```

教师姓名会自动从 `submission.json` 读取。没有 PDF 的论文使用标题、来源链接和教师填写的
重要性说明作为分析内容，并从链接中提取 DOI / arXiv ID；`papers/` 中的 PDF 会按
DOI、arXiv ID 或标题自动匹配。目录中存在多份提交时，需要显式指定其中一份。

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
├── main.py                    # CLI 入口（analyze / pdf / run / gui）
├── core/
│   ├── ingestion.py           # 输入适配器、PDF 解析、元数据补全
│   ├── auto_report.py         # PDF -> 规范化数据 -> 报告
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
├── setup_windows_env.bat
└── .env.example
```

运行期与用户数据目录（`data/`、`state/`、`logs/`、`output/`、`cache/`、
`raw_data/`、`temple/`）按需创建，均已被 git 忽略。

## 测试

```bash
python -m pytest -q
```

测试覆盖输入适配器、标识符提取、去重、元数据处理、智能截断，以及使用模拟编排器的
PDF → 报告端到端流程；不会发起任何 API 调用。

## 安全

- 凭据仅从 `.env` 读取，源码中不含硬编码密钥。
- `.env`、用户数据与生成的报告均已被 git 忽略。
- 发布前建议自查：`git grep -nE "(sk-|AIza)[A-Za-z0-9_-]{16,}"`。

## 许可证

[MIT](LICENSE)
