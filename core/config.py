"""
配置管理模块
从 .env 文件加载环境变量
"""
import os
from pathlib import Path
from dotenv import load_dotenv

# 加载 .env 文件
load_dotenv()

# 项目信息
PROJECT_NAME = "学术开盒 - Check-Mentor"
PROJECT_VERSION = "1.0"

# 测试模式配置
TEST_MODE_PAPER_LIMIT = 5

# API 配置
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
OPENAI_API_BASE = os.getenv("OPENAI_API_BASE", "https://api.openai.com/v1")

# LLM 配置
LLM_PROVIDER = os.getenv("LLM_PROVIDER", "openai")
LLM_MODEL = os.getenv("LLM_MODEL", "gpt-4.1-mini")
# 前置总结模型（论文级分析 / 聚类 / 评分）
LLM_MODEL_FRONT = os.getenv("LLM_MODEL_FRONT", "") or LLM_MODEL
# 最终文章模型（综合总结 / 报告正文 / 翻译）
LLM_MODEL_FINAL = os.getenv("LLM_MODEL_FINAL", "") or LLM_MODEL
LLM_TEMPERATURE = float(os.getenv("LLM_TEMPERATURE", "0.3"))
# 单次 LLM 请求超时；避免网关卡住时整条流水线无限等待。
LLM_TIMEOUT = float(os.getenv("LLM_TIMEOUT", "90"))

# 副手 LLM (Fallback) 配置
LLM_FALLBACK_MODEL = os.getenv("LLM_FALLBACK_MODEL", "")
DASHSCOPE_API_KEY = os.getenv("DASHSCOPE_API_KEY")

# 报告风格：官方版默认不展示自动检索的不确定信息，仅使用教师要求 + 论文证据
REPORT_OFFICIAL = os.getenv("REPORT_OFFICIAL", "1").lower() not in ("0", "false", "no", "off")

# 公开网络信息检索（OpenAlex；可选 Tavily 通用搜索）
CHECK_MENTOR_OFFLINE = os.getenv("CHECK_MENTOR_OFFLINE", "").lower() in ("1", "true", "yes", "on")
WEB_RESEARCH_ENABLED = (
    os.getenv("WEB_RESEARCH", "1").lower() not in ("0", "false", "no", "off")
    and not CHECK_MENTOR_OFFLINE
)
WEB_RESEARCH_MAX_PAPERS = int(os.getenv("WEB_RESEARCH_MAX_PAPERS", "8"))
WEB_RESEARCH_MAX_QUERIES = int(os.getenv("WEB_RESEARCH_MAX_QUERIES", "6"))
WEB_RESEARCH_TIMEOUT = float(os.getenv("WEB_RESEARCH_TIMEOUT", "12"))
TAVILY_API_KEY = os.getenv("TAVILY_API_KEY", "")
# OpenAlex 建议提供联系邮箱 / API Key 以获得更稳定的配额（可选）
OPENALEX_MAILTO = os.getenv("OPENALEX_MAILTO", "")
OPENALEX_API_KEY = os.getenv("OPENALEX_API_KEY", "")

# 教师完整公开发表记录（OpenAlex / Crossref / Semantic Scholar / ORCID）。
# 与“公开网络信息章节”相互独立：即使官方报告不展示网络章节，也会在生成
# 画像时汇总完整发表列表，作为总结 AI 的次要信息，并写入 Dashboard 统计。
PUBLICATION_CATALOG_ENABLED = (
    os.getenv("PUBLICATION_CATALOG", "1").lower() not in ("0", "false", "no", "off")
    and not CHECK_MENTOR_OFFLINE
)
PUBLICATION_CATALOG_MAX_WORKS = int(os.getenv("PUBLICATION_CATALOG_MAX_WORKS", "400"))
# 送入总结提示词的最大论文条数（控制上下文长度）
PUBLICATION_CATALOG_PROMPT_LIMIT = int(os.getenv("PUBLICATION_CATALOG_PROMPT_LIMIT", "120"))
PUBLICATION_CATALOG_TIMEOUT = float(os.getenv("PUBLICATION_CATALOG_TIMEOUT", "20"))
# 可选：Semantic Scholar API Key（未配置时共享配额，容易 429）
SEMANTIC_SCHOLAR_API_KEY = os.getenv("SEMANTIC_SCHOLAR_API_KEY", "")

# 教师提交论文不足时，从公开发表记录中自动下载最新论文补足分析样本。
# 审核页会把补充论文单独标记，便于维护人员核对作者身份与相关性。
SUPPLEMENT_ENABLED = (
    os.getenv("SUPPLEMENT_PAPERS", "1").lower() not in ("0", "false", "no", "off")
    and not CHECK_MENTOR_OFFLINE
)
MIN_ANALYSIS_PAPERS = max(0, int(os.getenv("MIN_ANALYSIS_PAPERS", "20")))
# 下载失败时最多尝试多少条公开记录（含无法获取全文的条目）
SUPPLEMENT_MAX_ATTEMPTS = max(
    MIN_ANALYSIS_PAPERS,
    int(os.getenv("SUPPLEMENT_MAX_ATTEMPTS", str(MIN_ANALYSIS_PAPERS * 2))),
)

# 玻尔（Bohrium）公开学者档案。
# 官方 OpenAPI 使用 BOHR_ACCESS_KEY；未配置 Key 时，可为每位教师提供
# data/<teacher>/bohrium_scholar.json（scholar_id）后使用站点公开接口。
BOHRIUM_ENABLED = (
    os.getenv("BOHRIUM", "1").lower() not in ("0", "false", "no", "off")
    and not CHECK_MENTOR_OFFLINE
)
BOHRIUM_ACCESS_KEY = (
    os.getenv("BOHR_ACCESS_KEY", "") or os.getenv("BOHRIUM_ACCESS_KEY", "")
).strip()
BOHRIUM_TIMEOUT = float(os.getenv("BOHRIUM_TIMEOUT", "15"))
BOHRIUM_MAX_PAPERS = int(os.getenv("BOHRIUM_MAX_PAPERS", "200"))
BOHRIUM_CACHE_TTL = int(os.getenv("BOHRIUM_CACHE_TTL", str(7 * 24 * 3600)))
BOHRIUM_WEB_API_BASE = os.getenv(
    "BOHRIUM_WEB_API_BASE", "https://dicp.bohrium.com/bohrapi/v1"
).rstrip("/")

# Gemini 配置（备用）
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.0-flash-exp")
GEMINI_API_BASE = os.getenv("GEMINI_API_BASE", "")

# 路径配置
# 将基础目录设置为项目的根目录 (core的上级目录)
BASE_DIR = Path(__file__).parent.parent
DATA_DIR = BASE_DIR / "data"
OUTPUT_DIR = BASE_DIR / "output"
CACHE_DIR = BASE_DIR / "cache"

# 创建必要的目录
OUTPUT_DIR.mkdir(exist_ok=True, parents=True)
CACHE_DIR.mkdir(exist_ok=True, parents=True)


def validate_config():
    """验证配置是否完整"""
    required_vars = {
        "OPENAI_API_KEY": OPENAI_API_KEY,
    }
    
    missing_vars = [var for var, value in required_vars.items() if not value]
    
    if missing_vars:
        raise ValueError(
            f"Missing required environment variables: {', '.join(missing_vars)}\n"
            f"Please check your .env file."
        )
    
    print(" Configuration validated successfully")
