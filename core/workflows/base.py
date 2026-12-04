"""
三个分析工作流共用的基础设施：

- 论文 Markdown 读取
- 单篇论文 JSON 分析：主模型（解析失败静默重试一次）→ 备用模型
- 元数据上下文拼装、论文年龄计算
- DOI / INSPIRE URL / 核心期刊标记注入
- 论文过多时的 LLM 语义聚类 + 代表性采样
- 综合阶段：优先 Gemini，失败回退主模型
"""
import json
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

from langchain_core.exceptions import OutputParserException
from langchain_core.output_parsers import JsonOutputParser
from langchain_core.prompts import ChatPromptTemplate

from ..prompt_config import get_prompt, get_value

# 单篇论文送入 LLM 的最大字符数
MAX_PAPER_CHARS = 12000
# 参与综合的论文数超过该值时，先聚类再按主题采样代表作
CLUSTER_THRESHOLD = 10

# 所有提示词集中在 config/prompts.yaml；这里保留常量供工作流拼装使用。
# 所有工作流提示词统一用英文，并要求中间分析结果也用英文输出；
# 最终报告与 Dashboard 会在流程末尾统一翻译为目标语言。
ENGLISH_OUTPUT_RULES = get_value("rules.english_output")

# 官方报告只陈述研究事实，不评价教师本人。该规则会随 requirements_block
# 注入三条工作流的综合提示词，最终翻译阶段还会再次执行。
OFFICIAL_REPORT_STYLE_RULES = get_value("rules.official_report_style")


def print_section_header(title: str, level: int = 1):
    """打印带样式的章节标题"""
    if level == 1:
        print(f"\n{'='*70}\n🎓 {title}\n{'='*70}")
    elif level == 2:
        print(f"\n--- {title} ---")


def paper_age_years(metadata: Dict[str, Any]) -> Optional[int]:
    """根据 publish_date 的前四位计算论文年龄（年）；无法解析时返回 None。"""
    try:
        return datetime.now().year - int(metadata['publish_date'][:4])
    except Exception:
        return None


def format_metadata_context(metadata: Dict[str, Any], max_authors: int = 5, include_doi: bool = False) -> str:
    """拼装提示词中的 "**Paper Metadata:**" 段落（发布时间、作者、可选 DOI）。"""
    context = "\n\n**Paper Metadata:**"
    if metadata.get("publish_date"):
        context += f"\n- Publication Date: {metadata['publish_date']}"
    authors = metadata.get("authors")
    if authors:
        context += f"\n- Authors: {', '.join(authors[:max_authors])}"
        if len(authors) > max_authors:
            context += f" (and {len(authors) - max_authors} more)"
    if include_doi and metadata.get("doi"):
        context += f"\n- DOI: {metadata['doi']}"
    return context


def inject_link_metadata(target: Dict[str, Any], metadata: Optional[Dict[str, Any]], overwrite: bool = True):
    """把 DOI / INSPIRE URL / is_core_journal 从论文元数据注入到分析结果中。

    overwrite=True 用于新生成的结果：元数据中的链接直接覆盖，无元数据时标记为非核心期刊。
    overwrite=False 用于缓存结果：只补齐缺失的链接，无元数据时保留已有的核心期刊标记。
    """
    if metadata:
        for key in ('doi', 'inspire_url'):
            if metadata.get(key) and (overwrite or key not in target):
                target[key] = metadata[key]
        target['is_core_journal'] = bool(metadata.get('is_core_journal', False))
    elif overwrite:
        target['is_core_journal'] = False
    else:
        target.setdefault('is_core_journal', False)


class BaseWorkflow:
    """分析工作流基类，持有主模型 / 备用模型 / Gemini 三个 LLM 实例。"""

    def __init__(self, main_llm, fallback_llm=None, gemini_llm=None, final_llm=None,
                 requirements: str = ""):
        """
        初始化工作流，接收外部传入的LLM实例。

        Args:
            main_llm: 前置总结模型（单篇论文分析 / 聚类 / 评分）。
            fallback_llm: 解析或调用失败时的重试模型。
            gemini_llm: 可选的综合优先模型（已配置且可用时使用）。
            final_llm: 最终文章模型（综合总结）；缺省复用 main_llm。
            requirements: 教师填写的要求 / 研究方向（最高优先级）。
        """
        print(f"  -> {type(self).__name__} initialized.")
        self.llm = main_llm
        self.final_llm = final_llm or main_llm
        self.fallback_llm = fallback_llm
        self.gemini_llm = gemini_llm
        self.teacher_requirements = (requirements or "").strip()
        self.cache = None

    def requirements_block(self, limit: int = 5000) -> str:
        """提示词中的最高优先级段落：教师要求 + 论文证据优先级说明（全英文）。"""
        if not self.teacher_requirements:
            block = get_value("rules.requirements_without")
        else:
            block = get_value(
                "rules.requirements_with",
                requirements=self.teacher_requirements[:limit],
            )
        return block + "\n\n" + ENGLISH_OUTPUT_RULES + "\n\n" + OFFICIAL_REPORT_STYLE_RULES

    def _load_paper_content(self, file_path: str) -> str:
        """加载指定路径的 Markdown 文件内容。"""
        try:
            with open(file_path, 'r', encoding='utf-8') as f:
                return f.read()
        except Exception as e:
            print(f"    ⚠️ Error loading file {file_path}: {e}")
            return ""

    def _invoke_json_with_fallback(self, prompt: ChatPromptTemplate, inputs: Dict[str, Any]) -> Dict[str, Any]:
        """
        以 JSON 输出调用主模型：解析失败时静默重试一次；
        仍失败或调用出错时改用备用模型；都失败则返回 {"error": ...}。
        """
        chain = prompt | self.llm | JsonOutputParser()
        try:
            return chain.invoke(inputs)
        except (OutputParserException, json.JSONDecodeError):
            # 第一次解析失败，静默重试一次
            try:
                return chain.invoke(inputs)
            except Exception:
                pass
        except Exception:
            pass

        if self.fallback_llm:
            try:
                fallback_chain = prompt | self.fallback_llm | JsonOutputParser()
                return fallback_chain.invoke(inputs)
            except Exception:
                pass

        return {"error": "Both main and fallback LLMs failed."}

    def _synthesize_with_gemini_first(self, prompt: ChatPromptTemplate, inputs: Dict[str, Any], parser=None) -> Any:
        """
        综合阶段调用：已配置 Gemini 时优先使用，失败或返回空结果时回退主模型。
        主模型的异常会向上抛出，由调用方给出各自的兜底结果。
        """
        def build_chain(llm):
            return (prompt | llm | parser) if parser is not None else (prompt | llm)

        result = None
        if self.gemini_llm:
            try:
                print("    -> Attempting synthesis with Gemini...")
                result = build_chain(self.gemini_llm).invoke(inputs)
            except Exception as e:
                print(f"    ⚠️ Gemini synthesis failed (Timeout or Error): {e}")
                print("    -> Falling back to Main LLM (OpenAI)...")
                result = None

        if not result:
            result = build_chain(self.final_llm).invoke(inputs)
        return result

    def _cluster_by_llm(self, papers: List[Dict[str, Any]], system_prompt: str, info_keys: List[str],
                        fallback_label: str) -> Dict[str, List[str]]:
        """
        使用LLM按 info_keys 字段的语义相似度把论文分组，返回 {主题: [论文标题]}。
        聚类失败时把所有论文归入 fallback_label 一个分组，避免中断流程。
        """
        paper_info = [
            {"title": p.get("title", "N/A"), **{key: p.get(key, "N/A") for key in info_keys}}
            for p in papers
        ]

        paper_info_json = json.dumps(paper_info, indent=2, ensure_ascii=False)
        prompt = ChatPromptTemplate.from_messages([
            ("system", system_prompt),
            (
                "user",
                get_prompt(
                    "templates.base.cluster_user",
                    paper_info_json=paper_info_json,
                ),
            ),
        ])
        chain = prompt | self.llm | JsonOutputParser()

        try:
            return chain.invoke({})
        except Exception as e:
            print(f"    ⚠️ Error during LLM clustering: {e}")
            return {fallback_label: [p["title"] for p in papers]}

    @staticmethod
    def _select_representatives(papers: List[Dict[str, Any]], clusters: Dict[str, List[str]],
                                score_fn: Callable[[Dict[str, Any]], float]) -> List[Dict[str, Any]]:
        """从每个聚类主题中选出 score_fn 最高的论文，并按 paper_id 去重（保持顺序）。"""
        representative_papers = []
        paper_map = {p["title"]: p for p in papers}

        for theme, titles in clusters.items():
            if not titles:
                continue
            theme_papers = [paper_map[title] for title in titles if title in paper_map]
            if not theme_papers:
                continue
            representative_papers.append(max(theme_papers, key=score_fn))

        # 一篇论文可能属于多个主题，用字典去重并保持顺序
        return list({p["paper_id"]: p for p in representative_papers}.values())
