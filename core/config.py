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

# 副手 LLM (Fallback) 配置
LLM_FALLBACK_MODEL = os.getenv("LLM_FALLBACK_MODEL", "")
DASHSCOPE_API_KEY = os.getenv("DASHSCOPE_API_KEY")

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
