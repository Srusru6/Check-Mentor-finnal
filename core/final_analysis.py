import json
import re
from typing import Dict, Any, List
from . import config
from .prompt_config import get_messages, get_prompt, get_value
from .report_writer import (
    citation_count,
    clean_report_output,
    teacher_display_name,
    writer_payload,
)
from .web_research import fallback_evidence_markdown, format_evidence_context
from langchain_core.prompts import ChatPromptTemplate


def _is_english_language(language: str | None) -> bool:
    """工作流本身已用英文输出；目标语言为英文时可跳过翻译。"""
    return str(language or "").strip().lower().startswith(("english", "en"))


def _result_text(result: Any) -> str:
    """统一提取 LangChain 消息或普通字符串的文本内容。"""
    content = getattr(result, "content", result)
    return content if isinstance(content, str) else str(content)


def _parse_json_object(raw: Any) -> dict[str, Any] | None:
    """从模型输出中解析 JSON 对象（容忍代码围栏与前后说明文字）。"""
    text = _result_text(raw)
    if not isinstance(text, str):
        return None
    text = text.strip()
    fenced = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", text)
    if fenced:
        text = fenced.group(1).strip()
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        start, end = text.find("{"), text.rfind("}")
        if start == -1 or end <= start:
            return None
        try:
            data = json.loads(text[start : end + 1])
        except (json.JSONDecodeError, TypeError):
            return None
    return data if isinstance(data, dict) else None


class FinalAnalyzer:
    """
    负责将所有工作流的分析结果整合成一份最终的、连贯的英文报告，
    并在流程末尾把报告主体与 Dashboard 叙述字段翻译为目标语言。
    """
    def __init__(
        self,
        professor_name: str,
        llm=None,
        gemini_llm=None,
        requirements: str = "",
        official: bool = True,
        output_language: str = "Chinese",
        fallback_llm=None,
    ):
        """
        初始化最终分析器。

        Args:
            professor_name (str): 教授姓名。
            llm: 用于翻译的语言模型实例 (OpenAI)。
            gemini_llm: 用于翻译的 Gemini 模型实例 (优先使用)。
            requirements: 教师填写的要求 / 研究方向（最高优先级）。
            official: 官方报告模式，不展示自动检索的不确定信息。
            output_language: 报告目标语言。
        """
        self.professor_name = professor_name
        self.llm = llm
        self.gemini_llm = gemini_llm
        self.fallback_llm = fallback_llm
        self.requirements = (requirements or "").strip()
        self.official = official
        self.output_language = output_language or "Chinese"

    def _requirements_block(self, limit: int = 6000) -> str:
        if not self.requirements:
            return (
                "(The teacher did not provide additional requirements; use the paper "
                "information as the factual basis and do not invent facts.)"
            )
        return self.requirements[:limit]

    def _official_editor_instructions(self) -> str:
        if not self.official:
            return ""
        return get_value("rules.official_editor_instructions")

    def _get_with_warning(self, data: Dict, key: str, default: Any, source_name: str) -> Any:
        """
        尝试从字典中获取一个键。如果键不存在，则打印警告并返回默认值。
        """
        if key not in data:
            print(f"  -> ⚠️ WARNING: Key '{key}' not found in '{source_name}' results. Using default value.")
            return default
        return data.get(key, default)

    def translate_report(self, report_content: str, target_language: str = "Chinese") -> str:
        """
        将英文报告主体翻译成指定语言。

        工作流提示词已统一为英文，因此目标语言为英文时无需再调用模型。
        """
        if _is_english_language(target_language):
            print("  -> Target language is English; report is already in English.")
            return report_content
        if not self.llm and not self.gemini_llm:
            print("  -> Translator LLM not provided. Skipping translation.")
            return report_content

        print(f"  -> Translating report to {target_language}...")

        prompt = ChatPromptTemplate.from_template(
            get_prompt(
                "templates.final.translate_report",
                language=target_language,
                requirements=self._requirements_block(),
                official_instructions=self._official_editor_instructions(),
                report=report_content,
            )
        )

        translated_content = ""

        # 优先尝试 Gemini
        if self.gemini_llm:
            try:
                print("    -> Attempting translation with Gemini...")
                chain = prompt | self.gemini_llm
                translated_result = chain.invoke({})
                print("    -> Gemini translation successful.")
                translated_content = _result_text(translated_result)
            except Exception as e:
                print(f"    ⚠️ Gemini translation failed: {e}")
                print("    -> Falling back to Main LLM (OpenAI)...")

        # 回退到主 LLM
        if not translated_content and self.llm:
            try:
                chain = prompt | self.llm
                translated_result = chain.invoke({})
                print("  -> Translation successful.")
                translated_content = _result_text(translated_result)
            except Exception as e:
                print(f"  ⚠️ Error during translation: {e}. Returning original report.")
                return report_content
        
        if not translated_content:
            return report_content

        # Post-processing to remove potential AI filler
        # Split lines and remove leading lines that don't look like report content (e.g. "Sure!", "Here is...")
        # A simple heuristic: The report should start with a header "# "
        
        lines = translated_content.strip().split('\n')
        start_index = 0
        for i, line in enumerate(lines):
            if line.strip().startswith('# '):
                start_index = i
                break
        
        if start_index > 0:
            # If we found a header later, discard previous lines
            cleaned_content = '\n'.join(lines[start_index:])
        else:
            cleaned_content = translated_content

        return cleaned_content

    def write_report(self, payload: Dict[str, Any]) -> str:
        """直接按目标语言写一份完整报告（不是翻译）。

        ``payload`` 由 ``report_writer.build_report_payload`` 生成，包含论文级
        分析、教师要求、论文元数据与去重后的代表工作。失败时返回空字符串，
        由调用方回退到旧的“拼接 + 翻译”流程。
        """
        if not self.llm and not self.gemini_llm:
            return ""
        paper_count = int(payload.get("reference_count") or 0)
        # 正文可以引用教师论文之外的领域调研文献，清理时不能把它们当作越界编号。
        reference_count = int(
            payload.get("total_reference_count") or paper_count
        )
        titles = [
            str(item.get("title") or "")
            for item in (
                list(payload.get("representative_works") or [])
                + list(payload.get("field_evidence") or [])
            )
            if isinstance(item, dict) and item.get("title")
        ]
        prompt = ChatPromptTemplate.from_messages(
            get_messages(
                "messages.final.report_writer",
                language=self.output_language,
                teacher_display=teacher_display_name(
                    self.professor_name, self.output_language
                ),
                payload=json.dumps(
                    writer_payload(payload), ensure_ascii=False, indent=2
                ),
            )
        )
        for attempt in range(2):
            for label, llm in (
                ("Gemini", self.gemini_llm),
                ("Main LLM", self.llm),
                ("Fallback LLM", self.fallback_llm),
            ):
                if llm is None:
                    continue
                try:
                    print(
                        f"  -> Writing final report directly with {label}"
                        f"{' (retry)' if attempt else ''}..."
                    )
                    result = (prompt | llm).invoke({})
                    text = clean_report_output(
                        _result_text(result),
                        teacher=self.professor_name,
                        language=self.output_language,
                        requirements=self.requirements,
                        titles=titles,
                        reference_count=reference_count,
                    )
                    if self._report_is_complete(text, paper_count):
                        return text
                    print(
                        f"    ⚠️ {label} returned an incomplete report "
                        f"({len(text)} chars, "
                        f"{citation_count(text)} citations, "
                        f"tail={text[-20:]!r}); retrying."
                    )
                except Exception as exc:
                    print(f"    ⚠️ {label} direct report writing failed: {exc}")
        return ""

    def _report_is_complete(
        self, text: str, reference_count: int = 0
    ) -> bool:
        """粗检报告是否完整：长度、结尾标点、章节结构与引用。"""
        content = str(text or "").strip()
        chinese = not str(self.output_language or "").lower().startswith(("english", "en"))
        minimum = 600 if chinese else 400
        # 论文很少的教师（如只有 1-2 篇代表作）报告天然较短，
        # 不能按常规长度判为不完整。
        if 0 < reference_count <= 2:
            minimum = min(minimum, 320 if chinese else 240)
        if len(content) < minimum:
            return False
        if "## " not in content:
            return False
        # 允许正文以引用标记结尾（如“……[^3]”），只要去掉引用后仍是完整句子。
        without_citations = re.sub(r"(?:\[\^\d+\])+\s*$", "", content).rstrip()
        if not without_citations or without_citations[-1] not in "。！？.!?）)":
            return False
        tail = without_citations[-80:].lower()
        if re.search(r"\b(and|or|the|of|for|with|by|from|to|in|on|at)\s*$", tail):
            return False
        if reference_count > 0 and citation_count(content) == 0:
            return False
        return True

    def translate_dashboard_content(
        self, results: Dict[str, Any], target_language: str = "Chinese"
    ) -> Dict[str, Any]:
        """翻译 Dashboard 使用的叙述性字段，返回与输入同构的 JSON。

        工作流中间结果统一为英文，Dashboard 的静态标签本身已是目标语言；
        这里只需翻译 AI 生成的标题与总结。目标语言为英文、未配置模型或
        翻译失败时返回空字典，Dashboard 会保留英文原文。
        """
        if _is_english_language(target_language):
            return {}
        if not self.llm and not self.gemini_llm:
            return {}

        def _text(value: Any) -> str:
            return str(value or "").strip()

        contribution = results.get("contribution_analysis") or {}
        field = results.get("field_problems_analysis") or {}

        raw_directions = contribution.get("research_directions") or []
        if isinstance(raw_directions, str):
            raw_directions = [raw_directions]
        if not isinstance(raw_directions, (list, tuple)):
            raw_directions = []
        directions = [_text(item) for item in raw_directions]
        hot_topics = [
            {
                "topic_name": _text(item.get("topic_name")),
                "challenge": _text(item.get("challenge")),
            }
            for item in (field.get("hot_topics") or [])
            if isinstance(item, dict)
        ]

        payload = {
            "research_directions": directions,
            "contribution_summary": _text(contribution.get("contribution_summary")),
            "field_summary": _text(field.get("summary")),
            "hot_topics": hot_topics,
        }
        if not any(
            (
                directions,
                payload["contribution_summary"],
                payload["field_summary"],
                hot_topics,
            )
        ):
            return {}

        prompt = ChatPromptTemplate.from_messages(
            get_messages(
                "messages.final.dashboard_translation",
                language=target_language,
                payload=json.dumps(payload, ensure_ascii=False, indent=2),
            )
        )

        for label, llm in (("Gemini", self.gemini_llm), ("Main LLM", self.llm)):
            if llm is None:
                continue
            try:
                print(f"    -> Translating dashboard content with {label}...")
                translated = _parse_json_object((prompt | llm).invoke({}))
                if translated:
                    # 只保留 Dashboard 当前使用的字段，丢弃模型额外生成的
                    # 本研项目推荐等已废弃内容。
                    allowed = {
                        "research_directions",
                        "contribution_summary",
                        "field_summary",
                        "hot_topics",
                    }
                    return {
                        key: value
                        for key, value in translated.items()
                        if key in allowed
                    }
            except Exception as exc:
                print(f"    ⚠️ {label} dashboard translation failed: {exc}")

        print("  ⚠️ Dashboard translation failed; keeping English content.")
        return {}

    def generate_web_research_section(self, research: Dict[str, Any] = None) -> str:
        """生成“公开网络信息补充”章节；证据不足时返回空字符串。

        检索结果由 OpenAlex（以及可选的 Tavily）提供。模型只负责组织，
        不允许补充证据之外的事实；模型调用失败时退回确定性列表。
        """
        if not research or not research.get("evidence"):
            return ""

        context = format_evidence_context(research)
        if not context:
            return ""

        content = ""
        if self.llm:
            prompt = ChatPromptTemplate.from_messages(
                get_messages(
                    "messages.final.web_research_synthesis",
                    evidence=context,
                )
            )
            try:
                result = (prompt | self.llm).invoke({})
                content = _result_text(result)
            except Exception as e:
                print(f"  ⚠️ Web research synthesis failed: {e}. Using fallback list.")

        if not content.strip():
            content = fallback_evidence_markdown(research)

        # 去掉模型可能自带的一级/二级标题，章节标题由本方法统一添加
        lines = content.strip().splitlines()
        while lines and lines[0].strip().startswith(("# ", "## ")):
            lines.pop(0)
        content = "\n".join(lines).strip()
        if not content:
            return ""

        intro = (
            "> This section is compiled from public academic databases and has not "
            "been manually verified; citation data may change over time.\n\n"
        )
        return "## 3. Public Web Information Supplement\n\n" + intro + content + "\n\n"

    def generate_report_body(self, results: Dict[str, Any], web_research: Dict[str, Any] = None) -> str:
        """
        生成报告的主体部分（前三章，可选第四章公开网络信息），这部分需要翻译。
        """
        # 从传入的 results 中提取各个部分
        contribution_analysis = results.get('contribution_analysis', {})
        field_problems_analysis = results.get('field_problems_analysis', {})

        # 准备报告的各个部分（英文中间稿，末尾统一翻译）
        report_title = f"# Academic Profile Report of {self.professor_name}\n\n"

        # 1. 核心贡献总结
        contribution_summary_str = "## 1. Core Research Contributions\n\n"

        # 使用新的带警告的获取器
        research_directions = self._get_with_warning(contribution_analysis, 'research_directions', [], 'contribution_analysis')
        contribution_overview = self._get_with_warning(
            contribution_analysis,
            'contribution_summary',
            'No contribution summary could be generated.',
            'contribution_analysis',
        )

        if research_directions:
            contribution_summary_str += "### Research Directions\n"
            for i, direction in enumerate(research_directions, 1):
                contribution_summary_str += f"{direction}\n\n"

        contribution_summary_str += "### Contribution Overview\n"
        contribution_summary_str += f"{contribution_overview}\n\n"



        # 2. 领域热点问题
        hot_topics_summary_str = "## 2. Field Frontiers and Hot Topics\n\n"
        field_summary = self._get_with_warning(
            field_problems_analysis,
            'summary',
            'No field hot topics summary could be generated.',
            'field_problems_analysis',
        )
        hot_topics_summary_str += f"{field_summary}\n\n"
        
        # Build lookup map for links
        rated_papers = self._get_with_warning(field_problems_analysis, 'rated_papers', [], 'field_problems_analysis')
        paper_map = {}
        if rated_papers:
            for p in rated_papers:
                if isinstance(p, dict) and p.get('title') and self._is_core_journal(p):
                    paper_map[p['title']] = p

        hot_topics = self._get_with_warning(field_problems_analysis, 'hot_topics', [], 'field_problems_analysis')
        if hot_topics:
            hot_topics_summary_str += "### Key Hot Topics\n"
            for i, topic in enumerate(hot_topics, 1):
                hot_topics_summary_str += f"**{i}. {topic.get('topic_name', 'N/A')}**\n"
                hot_topics_summary_str += f"   - **Core Challenge**: {topic.get('challenge', 'N/A')}\n"

                related_papers = topic.get('related_papers', [])
                papers_with_links = []
                for title in related_papers:
                    paper_obj = paper_map.get(title)
                    if paper_obj and self._is_core_journal(paper_obj):
                        papers_with_links.append(self._format_title_with_link(title, paper_obj))

                related_text = ', '.join(papers_with_links) if papers_with_links else 'None'
                hot_topics_summary_str += f"   - **Related Papers**: {related_text}\n\n"

        # 4. 公开网络信息补充（官方报告不展示）
        web_section = "" if self.official else self.generate_web_research_section(web_research)

        return (
            report_title
            + contribution_summary_str
            + hot_topics_summary_str
            + web_section
        )

    def _get_paper_url(self, paper: Any) -> str:
        """Extract a URL from paper metadata with inspire_url priority over DOI."""
        if not isinstance(paper, dict):
            return ""

        if paper.get('inspire_url'):
            return str(paper['inspire_url'])
        if paper.get('doi'):
            return f"https://doi.org/{paper['doi']}"
        return ""

    def _format_title_with_link(self, title: str, paper: Any) -> str:
        """Return markdown link format when URL exists, otherwise return plain title."""
        url = self._get_paper_url(paper)
        if url:
            return f"[{title}]({url})"
        return title

    def _is_core_journal(self, paper: Any) -> bool:
        """Return whether paper is marked as core journal, defaulting to False."""
        if not isinstance(paper, dict):
            return False
        return bool(paper.get('is_core_journal', False))

    def generate_report_appendix(self, results: Dict[str, Any], web_research: Dict[str, Any] = None) -> str:
        """
        生成报告的附录部分（数据来源）。

        附录在报告主体翻译完成后拼接，因此这里的标题直接使用目标语言；
        论文标题、作者、DOI/URL 保留原文。
        """
        contribution_analysis = results.get('contribution_analysis', {})
        field_problems_analysis = results.get('field_problems_analysis', {})

        include_web = bool(
            web_research
            and web_research.get("evidence")
            and not self.official
        )
        if _is_english_language(self.output_language):
            appendix_number = "4" if include_web else "3"
            appendix = f"## {appendix_number}. Data Sources\n\n"
            section_core = "### 1. Papers referenced in the core contribution analysis\n"
            section_field = "### 2. Papers referenced in the field frontier analysis\n"
            section_web = "### 3. Public web information sources\n"
            empty_label = "- None\n"
            web_source_default = "Public web"
        else:
            appendix_number = "四" if include_web else "三"
            appendix = f"## {appendix_number}、分析数据来源\n\n"
            section_core = "### 1. 核心贡献分析参考论文\n"
            section_field = "### 2. 领域前沿分析参考论文\n"
            section_web = "### 3. 公开网络信息来源\n"
            empty_label = "- 无\n"
            web_source_default = "公开网络"
        appendix += section_core
        analyzed_contrib_papers = self._get_with_warning(contribution_analysis, 'analyzed_papers', [], 'contribution_analysis')
        core_contrib_papers = [p for p in analyzed_contrib_papers if self._is_core_journal(p)]
        if core_contrib_papers:
            # Limit to 6
            for paper in core_contrib_papers[:6]:
                # Handle both string (title only) and dict (with 'title' key) formats
                if isinstance(paper, str):
                    appendix += f"- {paper}\n"
                else:
                    title = paper.get('title', 'N/A')
                    appendix += f"- {self._format_title_with_link(title, paper)}\n"
        else:
            appendix += empty_label
        appendix += "\n"

        appendix += section_field
        rated_field_papers_list = self._get_with_warning(field_problems_analysis, 'rated_papers', [], 'field_problems_analysis')
        # Filter for high-score papers (weighted_score >= 0.7)
        rated_field_papers = [
            p for p in rated_field_papers_list
            if p.get("weighted_score", 0) >= 0.7 and self._is_core_journal(p)
        ]
        
        if rated_field_papers:
            # Limit to 6
            for paper in rated_field_papers[:6]:
                # Handle both dict and string formats
                if isinstance(paper, dict):
                    title = paper.get('title', 'N/A')
                    appendix += f"- {self._format_title_with_link(title, paper)}\n"
                else:
                    appendix += f"- {paper}\n"
        else:
            appendix += empty_label
        appendix += "\n"

        if include_web:
            appendix += section_web
            seen: set[str] = set()
            for item in web_research["evidence"]:
                url = str(item.get("url") or "").strip()
                title = str(item.get("title") or "").strip() or url
                if not url or url in seen:
                    continue
                seen.add(url)
                source = item.get("source") or web_source_default
                appendix += f"- [{title}]({url}) — {source}\n"
                if len(seen) >= 12:
                    break
            appendix += "\n"

        return appendix
