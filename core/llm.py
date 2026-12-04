"""
集中创建各模块使用的 LLM 实例。

两级模型分工：
- ``create_front_llm``：前置总结（单篇论文分析、语义聚类、评分）
- ``create_final_llm``：最终成文（综合总结、报告正文、翻译）

两者都走 OpenAI 兼容接口（默认 ofox 网关），可通过 ``LLM_MODEL_FRONT`` /
``LLM_MODEL_FINAL`` 独立配置。Gemini 仍作为可选的综合优先模型，未配置或
调用失败时自动回退到 ``create_final_llm``。
"""
from langchain_community.chat_models import ChatTongyi
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_openai import ChatOpenAI

from . import config


def _create_openai_compatible(model: str) -> ChatOpenAI:
    """创建 OpenAI 兼容接口的 LLM 实例（ofox / DashScope / OpenAI 等）。"""
    return ChatOpenAI(
        model=model,
        openai_api_key=config.OPENAI_API_KEY,
        base_url=config.OPENAI_API_BASE,
        temperature=config.LLM_TEMPERATURE,
        timeout=config.LLM_TIMEOUT,
        max_retries=1,
    )


def create_front_llm() -> ChatOpenAI:
    """前置总结模型：论文级分析、语义聚类、评分。"""
    return _create_openai_compatible(config.LLM_MODEL_FRONT)


def create_final_llm() -> ChatOpenAI:
    """最终文章模型：综合总结、报告正文、翻译。"""
    return _create_openai_compatible(config.LLM_MODEL_FINAL)


def create_main_llm() -> ChatOpenAI:
    """向后兼容：旧代码默认使用最终文章模型。"""
    return create_final_llm()


def create_fallback_llm():
    """失败重试模型。

    优先使用 OpenAI 兼容接口上的 ``LLM_FALLBACK_MODEL``（默认与前置模型相同）；
    若未配置则回退 DashScope（需要 ``DASHSCOPE_API_KEY``）。
    """
    if config.LLM_FALLBACK_MODEL:
        try:
            llm = _create_openai_compatible(config.LLM_FALLBACK_MODEL)
            print(f"  -> Fallback LLM initialized: {config.LLM_FALLBACK_MODEL}")
            return llm
        except Exception as e:
            print(f"  ⚠️ Could not initialize fallback LLM ({config.LLM_FALLBACK_MODEL}): {e}")

    if not config.DASHSCOPE_API_KEY:
        print("  -> INFO: Fallback LLM not configured. The program will run with the main LLM only.")
        return None
    try:
        llm = ChatTongyi(
            model="qwen-plus",
            dashscope_api_key=config.DASHSCOPE_API_KEY,
            temperature=config.LLM_TEMPERATURE,
        )
        print("  -> Fallback LLM (DashScope) initialized successfully.")
        return llm
    except Exception as e:
        print(f"  ⚠️ Could not initialize Fallback LLM. Reason: {e}")
        return None


def create_gemini_llm(timeout: int = 30):
    """创建 Gemini LLM（支持自定义网关）；未配置或初始化失败时返回 None。"""
    if not config.GEMINI_API_KEY:
        print("  -> INFO: Gemini LLM not configured.")
        return None
    try:
        # 自定义网关往往要求 Google 原生 JSON 格式，因此使用 ChatGoogleGenerativeAI。
        if config.GEMINI_API_BASE:
            print("  -> Initializing Gemini via Custom Gateway")
            llm = ChatGoogleGenerativeAI(
                model=config.GEMINI_MODEL,
                google_api_key=config.GEMINI_API_KEY,
                temperature=config.LLM_TEMPERATURE,
                transport="rest",
                client_options={"api_endpoint": config.GEMINI_API_BASE},
                timeout=timeout,
            )
        else:
            llm = ChatGoogleGenerativeAI(
                model=config.GEMINI_MODEL,
                google_api_key=config.GEMINI_API_KEY,
                temperature=config.LLM_TEMPERATURE,
                transport="rest",
                timeout=timeout,
            )
        print("  -> Gemini LLM initialized successfully.")
        return llm
    except Exception as e:
        print(f"  ⚠️ Could not initialize Gemini LLM. Reason: {e}")
        return None


def create_department_llm():
    """部门画像分析用 LLM：优先 Gemini，未配置时使用最终文章模型。"""
    gemini = create_gemini_llm(timeout=60)
    if gemini:
        print(f"  -> 🧠 Using Gemini ({config.GEMINI_MODEL}) for Department Analysis.")
        return gemini

    print(f"  -> 🔄 Using final LLM ({config.LLM_MODEL_FINAL}) for Department Analysis.")
    return create_final_llm()
