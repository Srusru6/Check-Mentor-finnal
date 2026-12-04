"""
Workflow 1: 分析教授的核心贡献

该工作流的目标是回答第一个核心问题：
"老师对哪些方向感兴趣，他对此有哪些贡献？"

它通过以下步骤实现：
1. 接收教授的代表作列表（main_papers）作为输入。
2. 对每一篇代表作进行内容总结，提取其核心研究方向和贡献。
3. 将所有论文的分析结果进行综合，形成一个关于教授整体研究方向和贡献的结构化报告。
"""
import json
import time
import re
from typing import List, Dict, Any
from tqdm import tqdm

from langchain_core.prompts import ChatPromptTemplate
from langchain_core.output_parsers import JsonOutputParser
from langchain_core.exceptions import OutputParserException

from .base import (
    BaseWorkflow,
    CLUSTER_THRESHOLD,
    ENGLISH_OUTPUT_RULES,
    MAX_PAPER_CHARS,
    format_metadata_context,
    inject_link_metadata,
    paper_age_years,
)
from .cache_manager import CacheManager
from ..prompt_config import get_messages, get_prompt
from ..text_utils import smart_truncate


class ContributionWorkflow(BaseWorkflow):
    """
    分析教授核心贡献的工作流。
    """

    def _analyze_single_paper(self, paper_content: str, metadata: Dict[str, Any] = None) -> Dict[str, Any]:
        """
        使用 LLM 分析单篇论文的内容，提取研究领域和核心贡献。
        
        Args:
            paper_content: 论文内容
            metadata: 论文元数据（可选），包含发布时间、作者等信息
        """
        # 构建元数据上下文信息
        metadata_context = ""
        if metadata:
            metadata_context = format_metadata_context(metadata, max_authors=5, include_doi=True)

            # 强调新论文的重要性
            recency_note = ""
            if metadata.get("publish_date"):
                age = paper_age_years(metadata)
                if age is not None:
                    if age <= 2:
                        recency_note = "\n\n**NOTE**: This is a very recent paper (published within the last 2 years). Recent papers often represent the cutting-edge of the field and should be given special attention when identifying current research directions."
                    elif age <= 5:
                        recency_note = "\n\n**NOTE**: This is a relatively recent paper. Consider how it reflects current trends in the field."

            metadata_context += recency_note
        
        prompt = ChatPromptTemplate.from_messages(
            get_messages(
                "messages.workflows.contribution.paper_analysis",
                english_output_rules=ENGLISH_OUTPUT_RULES,
                paper_content=smart_truncate(paper_content, MAX_PAPER_CHARS),
                metadata_context=metadata_context,
            )
        )

        analysis_result = self._invoke_json_with_fallback(prompt, {})
        # 在进度条模式下，单个请求的延迟可以适当缩短或移除，
        # 因为总体速率由循环控制
        # time.sleep(1) 
        
        return analysis_result

    def _cluster_papers_by_llm(self, papers: List[Dict[str, Any]]) -> Dict[str, List[str]]:
        """
        使用LLM对论文进行语义聚类。
        """
        print("    -> High-quality paper count exceeds threshold. Performing LLM-based semantic clustering...")

        system_prompt = get_prompt(
            "messages.workflows.contribution.clustering.system",
            english_output_rules=ENGLISH_OUTPUT_RULES,
        )

        return self._cluster_by_llm(
            papers,
            system_prompt=system_prompt,
            info_keys=["research_area", "core_contribution"],
            fallback_label="All Papers",
        )

    @staticmethod
    def _analysis_key(analysis: Dict[str, Any]) -> str:
        return str(
            analysis.get("paper_id")
            or analysis.get("title")
            or id(analysis)
        )

    def _format_secondary_context(
        self,
        all_analyses: List[Dict[str, Any]],
        detailed_analyses: List[Dict[str, Any]],
        publication_catalog: Dict[str, Any] | None,
        bohrium_profile: Dict[str, Any] | None = None,
    ) -> str:
        """把未进入详细综合的论文与公开记录压成次要信息。

        次要信息只用于拓宽画像（长期轨迹、发表平台、影响力），不能替代
        教师提交论文的全文分析。
        """
        blocks: list[str] = []
        detailed_keys = {self._analysis_key(item) for item in detailed_analyses}
        extras = [
            item for item in all_analyses
            if self._analysis_key(item) not in detailed_keys
        ]
        if extras:
            lines = [
                "**ADDITIONAL TEACHER-SUBMITTED WORKS (secondary; brief analyses):**"
            ]
            for analysis in extras:
                title = str(analysis.get("title") or "Untitled").strip()
                area = str(analysis.get("research_area") or "N/A").strip()
                contribution = str(
                    analysis.get("core_contribution") or "N/A"
                ).strip()
                contribution = smart_truncate(contribution, 260)
                lines.append(
                    f"- {title} — Research Area: {area}; "
                    f"Core Contribution: {contribution}"
                )
            blocks.append("\n".join(lines))

        try:
            from ..publication_catalog import (
                catalog_representative_papers,
                format_catalog_for_prompt,
                format_papers_for_prompt,
                publication_title_key,
            )

            analyzed_keys = {
                publication_title_key(item.get("title"))
                for item in all_analyses
                if publication_title_key(item.get("title"))
            }
            unanalyzed = [
                paper
                for paper in catalog_representative_papers(publication_catalog)
                if publication_title_key(paper.get("title")) not in analyzed_keys
            ]
            if unanalyzed:
                list_text = format_papers_for_prompt(
                    unanalyzed,
                    "**TEACHER-SUBMITTED REPRESENTATIVE WORKS WITHOUT FULL-TEXT "
                    "ANALYSIS (secondary; important representative works, but only "
                    "title/venue metadata is available):**",
                    limit=60,
                    max_chars=4000,
                )
                if list_text:
                    blocks.append(list_text)

            catalog_text = format_catalog_for_prompt(publication_catalog)
        except Exception:
            catalog_text = ""
        if catalog_text:
            blocks.append(
                "**PUBLIC PUBLICATION RECORD (secondary; external sources):**\n"
                + catalog_text
            )

        try:
            from ..bohrium import format_bohrium_for_prompt

            bohrium_text = format_bohrium_for_prompt(bohrium_profile)
        except Exception:
            bohrium_text = ""
        if bohrium_text:
            blocks.append(bohrium_text)
        return "\n\n".join(blocks)

    def _synthesize_results(
        self,
        all_analyses: List[Dict[str, Any]],
        publication_catalog: Dict[str, Any] | None = None,
        bohrium_profile: Dict[str, Any] | None = None,
    ) -> Dict[str, Any]:
        """
        将所有论文的分析结果综合成一个总的、对本科生友好的报告。

        现在会考虑论文的时效性权重：更新的论文在综合时会被给予更多关注。
        如果论文过多，会进行聚类和代表性采样；未被选入详细综合的论文会以
        精简条目作为次要信息一并送入总结模型，保证全部论文都参与画像生成。
        """
        # 过滤掉分析失败的论文
        valid_analyses = [analysis for analysis in all_analyses if "error" not in analysis]
        if not valid_analyses:
            return {
                "research_directions": ["No valid analysis results to synthesize."],
                "contribution_summary": "Could not generate a summary due to lack of valid data."
            }

        # 按优先级得分排序（时效性 + 来源权重）
        # 高得分（更新 + 核心来源）的论文会被放在前面
        def get_priority_score(analysis):
            score = analysis.get('recency_score', 0.5)
            # 核心来源（primary）给予额外加权，确保它们排在前面
            if analysis.get('source_type') == 'primary':
                score += 0.3 
            return score
        
        all_sorted = sorted(valid_analyses, key=get_priority_score, reverse=True)

        # 如果论文过多，进行聚类和代表性采样
        detailed_analyses = all_sorted
        if len(all_sorted) > CLUSTER_THRESHOLD:
            print(f"    -> Found {len(all_sorted)} papers. Performing clustering and representative sampling...")

            # 1. LLM语义聚类
            clusters = self._cluster_papers_by_llm(all_sorted)

            # 2. 代表性提取：从每个主题中选择优先级最高的论文（按 paper_id 去重）
            final_papers_for_synthesis = self._select_representatives(
                all_sorted, clusters, get_priority_score
            )
            print(f"    -> Clustered into {len(clusters)} themes. Selected {len(final_papers_for_synthesis)} representative papers for synthesis.")
            detailed_analyses = final_papers_for_synthesis
        else:
            print(f"    -> Number of papers ({len(all_sorted)}) is manageable. Using all for synthesis.")

        # 构建分析文本，包含时效性和来源信息
        analysis_parts = []
        for i, analysis in enumerate(detailed_analyses):
            paper_text = f"Paper {i+1}:\n- Research Area: {analysis.get('research_area', 'N/A')}\n- Core Contribution: {analysis.get('core_contribution', 'N/A')}"

            # 来源标记：教师提交清单中的论文都是重要代表作
            if analysis.get('representative', True):
                paper_text += (
                    "\n- **Status: IMPORTANT REPRESENTATIVE WORK** "
                    "(teacher-submitted; High Priority - This is a key paper)"
                )
            elif analysis.get('source_type') == 'primary':
                paper_text += (
                    "\n- **Status: CORE REPRESENTATIVE WORK** "
                    "(High Priority - This is a key paper)"
                )

            # 如果有时效性信息，添加权重提示
            recency_score = analysis.get('recency_score')
            if recency_score is not None and recency_score != 0.5:  # 0.5是默认值
                if recency_score > 0.8:
                    paper_text += f"\n- **Recency Weight: HIGH** (published recently, represents cutting-edge work)"
                elif recency_score > 0.6:
                    paper_text += f"\n- **Recency Weight: MEDIUM-HIGH** (relatively recent work)"
                elif recency_score < 0.3:
                    paper_text += f"\n- **Recency Weight: LOW** (older foundational work)"

            analysis_parts.append(paper_text)

        analysis_text = "\n\n".join(analysis_parts)
        secondary_text = self._format_secondary_context(
            all_sorted,
            detailed_analyses,
            publication_catalog,
            bohrium_profile=bohrium_profile,
        )

        prompt = ChatPromptTemplate.from_messages(
            get_messages(
                "messages.workflows.contribution.synthesis",
                requirements_block=self.requirements_block(),
                analysis_text=analysis_text,
                secondary_text=secondary_text,
            )
        )

        # 分离LLM调用和解析
        parser = JsonOutputParser()

        # 尝试使用 Gemini (如果配置了)；失败或未配置时回退主 LLM
        try:
            raw_output_obj = self._synthesize_with_gemini_first(prompt, {})
        except Exception as e:
            print(f"    🔴 Critical Error: Main LLM synthesis also failed: {e}")
            return {
                "research_directions": ["Synthesis failed."],
                "contribution_summary": f"Both Gemini and Main LLM failed to synthesize results. Error: {e}"
            }

        try:
            # 步骤1: 获取原始输出 (raw_output_obj 已经获取到了)
            raw_output = raw_output_obj.content if hasattr(raw_output_obj, 'content') else str(raw_output_obj)

            # 步骤2: 清理并提取纯净的JSON字符串
            match = re.search(r"```json\s*([\s\S]*?)\s*```", raw_output)
            if match:
                cleaned_output = match.group(1)
            else:
                cleaned_output = raw_output

            # 步骤3: 尝试解析清理后的输出
            synthesis_result = parser.parse(cleaned_output)
            
            # 步骤4: 验证解析后的结构
            if not isinstance(synthesis_result, dict) or "contribution_summary" not in synthesis_result:
                print(f"    ⚠️ Synthesis output is not in the expected format: {synthesis_result}")
                return {
                    "research_directions": ["Synthesis failed: Unexpected output format."],
                    "contribution_summary": f"LLM returned an unexpected data structure. Raw output: {json.dumps(synthesis_result, indent=2, ensure_ascii=False)}"
                }
            return synthesis_result
            
        except OutputParserException as e:
            print(f"    🔴 Critical Error: Failed to parse LLM output during synthesis. Reason: {e}")
            return {
                "research_directions": ["Synthesis failed: OutputParserException."],
                "contribution_summary": f"The language model's response was not valid JSON and could not be parsed. Raw output snippet: {e.llm_output[:200]}..."
            }
        except Exception as e:
            print(f"    🔴 Critical Error: An unexpected error occurred during synthesis: {e}")
            return {
                "research_directions": ["Synthesis failed: Unexpected Exception."],
                "contribution_summary": f"An unexpected error occurred. Reason: {str(e)}"
            }

    def run(
        self,
        professor_name: str,
        main_papers: List[Dict[str, Any]],
        publication_catalog: Dict[str, Any] | None = None,
        bohrium_profile: Dict[str, Any] | None = None,
    ) -> Dict[str, Any]:
        """
        执行分析教授核心贡献的完整流程。

        Args:
            publication_catalog: 教师公开发表记录（可选）。其中未提交全文的
                论文会作为次要信息加入总结提示词，并用于 Dashboard 统计。
            bohrium_profile: Bohrium 公开学者档案（可选），作为研究方向与
                发表平台的次要信息。
        """
        self.cache = CacheManager(professor_name, "contribution_analysis")
        print(f"  -> Running ContributionWorkflow on {len(main_papers)} main papers.")

        if not main_papers:
            print("  -> No main papers provided. Skipping workflow.")
            return {
                "summary": "No representative papers were provided; the core contributions cannot be analyzed.",
                "research_areas": [],
                "key_contributions": []
            }

        # 步骤1: 对每篇论文进行单独分析
        all_single_analyses = []
        
        # 使用tqdm创建进度条
        for paper in tqdm(main_papers, desc="  -> Analyzing contributions"):
            paper_id = paper['id']
            # 检查缓存，并要求所有关键字段都存在
            cached_result = self.cache.get(
                paper_id, 
                required_keys=["paper_id", "title", "research_area", "core_contribution"]
            )

            if cached_result:
                single_analysis = cached_result
                # 确保缓存的结果也包含时效性得分（如果论文有这个字段）
                if 'recency_score' not in single_analysis and 'recency_score' in paper:
                    single_analysis['recency_score'] = paper['recency_score']
                
                # 即使是缓存结果，也尝试注入最新的元数据(DOI/URL)
                paper_metadata = paper.get('metadata')
                if paper_metadata:
                    inject_link_metadata(single_analysis, paper_metadata, overwrite=False)
            else:
                content = self._load_paper_content(paper['md_filename'])
                if not content:
                    continue
                
                # 提取元数据
                paper_metadata = paper.get('metadata')
                
                analysis_result = self._analyze_single_paper(content, paper_metadata)
                
                # 检查LLM调用是否出错
                if analysis_result.get("error"):
                    tqdm.write(f"    ⚠️ Skipped paper '{paper['title']}' due to LLM failure.")
                    continue

                # 构建完整的分析对象，包含时效性得分
                single_analysis = {
                    **analysis_result,
                    'paper_id': paper_id,
                    'title': paper['title'],
                    'source_type': paper.get('source_type', 'primary')
                }
                
                # 注入 DOI 和 INSPIRE URL（如果元数据存在）
                inject_link_metadata(single_analysis, paper_metadata)
                
                # 如果论文有时效性得分，也包含进去
                if 'recency_score' in paper:
                    single_analysis['recency_score'] = paper['recency_score']

                # 缓存完整的对象
                self.cache.set(paper_id, single_analysis)
                time.sleep(1) # 在成功调用后保留延迟，避免API超速

            # 教师提交清单中的论文都是重要代表作（旧缓存也补齐该标记）
            single_analysis['representative'] = bool(
                paper.get('representative', True)
            )
            all_single_analyses.append(single_analysis)

        # 检查是否有任何论文被成功分析
        if not all_single_analyses:
            print("  -> No papers were successfully analyzed. Skipping synthesis.")
            return {
                "summary": "None of the papers could be analyzed successfully; no summary can be generated.",
                "research_areas": [],
                "key_contributions": []
            }

        # 步骤2: 综合所有分析结果（公开记录作为次要信息）
        print("\n    -> Synthesizing all results...")
        final_summary = self._synthesize_results(
            all_single_analyses,
            publication_catalog=publication_catalog,
            bohrium_profile=bohrium_profile,
        )

        # 步骤3: 格式化最终输出
        return {
            "research_directions": final_summary.get("research_directions", []),
            "contribution_summary": final_summary.get(
                "contribution_summary",
                "No contribution summary could be generated.",
            ),
            "analyzed_papers": all_single_analyses,  # Return full objects to include metadata like DOI/URL
            "key_contributions": [
                {
                    "paper_id": analysis['paper_id'],
                    "title": analysis['title'],
                    "contribution": analysis.get('core_contribution', 'N/A')
                }
                for analysis in all_single_analyses
            ]
        }
