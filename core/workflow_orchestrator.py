"""
工作流编排器 (Workflow Orchestrator)

该模块是新架构的核心，负责：
1. 接收分离后的数据源（main_papers, ref1_papers, cited_papers）。
2. 初始化并调用三个独立的工作流，分别处理三个核心问题。
3. 收集每个工作流的分析结果。
4. 将整合后的结果返回给主流程，用于最终报告的生成。
"""
import os
import re
import uuid
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Dict, Any, Optional

from . import config
from .dashboard import DASHBOARD_I18N_FILENAME
from .final_analysis import FinalAnalyzer
from .llm import create_front_llm, create_final_llm, create_fallback_llm, create_gemini_llm
from .metadata_manager import MetadataManager
from .workflows.workflow_contribution import ContributionWorkflow
from .workflows.workflow_field_problems import FieldProblemsWorkflow

def prepare_workflow_inputs(test_mode: bool, limit: int,
                            main_papers: List[Dict[str, Any]],
                            ref1_papers: List[Dict[str, Any]],
                            cited_papers: List[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    """根据新规则与 test_mode，准备三条工作流的输入。

    假设 main/ref1/cited 已按元数据时序排序（新→旧）。
    """
    if test_mode:
        return {
            # Workflow 1: main（不截断）
            "wf1_main": main_papers,
            # Workflow 2: main 前N + cited 前N（无 ref1）
            "wf2_main": main_papers[:limit],
            "wf2_ref1": [],
            "wf2_cited": cited_papers[:limit],
            # Workflow 3: 仅 cited 前N
            "wf3_main": [],
            "wf3_cited": cited_papers[:limit],
        }
    else:
        return {
            "wf1_main": main_papers,
            "wf2_main": main_papers,
            "wf2_ref1": ref1_papers,
            "wf2_cited": cited_papers,
            "wf3_main": main_papers,
            "wf3_cited": cited_papers,
        }

class WorkflowOrchestrator:
    """
    负责调度和执行所有分析工作流的中心控制器。
    """
    def __init__(
        self,
        professor_name: str,
        test_mode: bool,
        data_root: Optional[str | Path] = None,
        output_language: str = "Chinese",
        teacher_requirements: Optional[str] = None,
        include_web_research: Optional[bool] = None,
    ):
        """
        初始化所有LLM实例、工作流以及配置。

        Args:
            teacher_requirements: 教师在提交包中填写的要求 / 研究方向。最高优先级，
                会注入三条工作流的所有提示词。为 ``None`` 时尝试读取
                ``data_root/teacher_requirements.md``。
            include_web_research: 是否把公开网络检索写入报告。``None`` 时使用
                ``REPORT_OFFICIAL``（官方版默认不纳入）。
        """
        self._print_section_header("学术开盒demo - 整体流程", level=1)
        print("⚙️  Initializing Workflow Orchestrator...")

        self.professor_name = professor_name
        self.test_mode = test_mode
        self.output_language = output_language or "Chinese"
        # 允许外部指定数据根目录（应直接指向包含 main/ref1/ref2 的目录），
        # 默认仍为 data/{professor_name}
        self.data_root = Path(data_root) if data_root else Path(f"data/{self.professor_name}")
        if teacher_requirements is None:
            requirements_file = self.data_root / "teacher_requirements.md"
            if requirements_file.is_file():
                teacher_requirements = requirements_file.read_text(
                    encoding="utf-8", errors="replace"
                ).strip()
        self.teacher_requirements = (teacher_requirements or "").strip()
        self.include_web_research = (
            (not config.REPORT_OFFICIAL)
            if include_web_research is None
            else bool(include_web_research)
        )
        if self.teacher_requirements:
            print(
                f"  -> 教师要求已载入（最高优先级，{len(self.teacher_requirements)} 字）"
            )
        if not self.include_web_research:
            print("  -> 官方报告模式：不展示公开网络检索章节")

        # 1. 统一初始化LLM实例：前置总结（front）+ 最终成文（final）
        front_llm = create_front_llm()
        final_llm = create_final_llm()
        fallback_llm = create_fallback_llm()
        # 公开网络信息检索复用前置模型来生成检索词
        self.front_llm = front_llm
        # Gemini 为可选综合模型；未配置（或禁用）时综合/翻译使用 final_llm
        gemini_llm = create_gemini_llm(timeout=30)
        print(f"  -> Front LLM: {config.LLM_MODEL_FRONT} | Final LLM: {config.LLM_MODEL_FINAL}")

        # 2. 将LLM实例注入到各个工作流中
        self.contribution_workflow = ContributionWorkflow(
            front_llm, fallback_llm, gemini_llm, final_llm=final_llm,
            requirements=self.teacher_requirements,
        )
        self.field_problems_workflow = FieldProblemsWorkflow(
            front_llm, fallback_llm, gemini_llm, final_llm=final_llm,
            requirements=self.teacher_requirements,
        )

        # 3. 初始化最终分析器，使用最终成文模型生成/翻译报告
        self.final_analyzer = FinalAnalyzer(
            self.professor_name,
            final_llm,
            gemini_llm,
            requirements=self.teacher_requirements,
            official=not self.include_web_research,
            output_language=self.output_language,
            fallback_llm=fallback_llm,
        )
        
        # 4. 初始化元数据管理器
        self.metadata_manager = MetadataManager()
        
        config.validate_config()
        print("✅ Orchestrator initialized successfully.")

    def _print_section_header(self, title: str, level: int = 1):
        """打印带样式的章节标题"""
        if level == 1:
            print(f"\n{'='*70}\n🎓 {title}\n{'='*70}")
        elif level == 2:
            print(f"\n--- {title} ---")

    def _load_papers_from_dir(self, dir_path: str, author: str, limit: int = 0, source_type: str = "primary") -> List[Dict[str, Any]]:
        """从指定目录加载所有论文的元数据。"""
        papers = []
        full_path = Path(dir_path)
        if not full_path.is_dir():
            # print(f"    ⚠️ Directory does not exist, skipping: {full_path}")
            return papers

        md_files = sorted(list(full_path.glob("*.md")))
        if limit > 0:
            md_files = md_files[:limit]

        for md_file in md_files:
            paper_id = str(uuid.uuid5(uuid.NAMESPACE_DNS, md_file.stem))
            papers.append({
                "id": paper_id,
                "title": md_file.stem,
                "authors": [author],
                "md_filename": str(md_file),
                "source_type": source_type,  # Add source type tag
            })
        return papers

    def _save_dashboard_translation(self, results: Dict[str, Any]) -> None:
        """翻译 Dashboard 的叙述字段并写入 ``data/<teacher>/dashboard_i18n.json``。

        工作流中间结果为英文；Dashboard 的静态标签已经是中文。这里把 AI
        生成的总结、方向、热点与项目说明统一翻译为目标语言，Dashboard
        构建时读取该文件覆盖英文内容。翻译失败时删除旧文件，避免旧译名
        与新分析结果不一致。
        """
        path = self.data_root / DASHBOARD_I18N_FILENAME
        try:
            content = self.final_analyzer.translate_dashboard_content(
                results, self.output_language
            )
        except Exception as exc:
            print(f"  ⚠️ Dashboard 内容翻译失败: {exc}")
            content = {}
        if not content:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            return
        payload = {
            "language": self.output_language,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "content": content,
        }
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            print(f"  -> Dashboard 翻译内容已保存: {path}")
        except OSError as exc:
            print(f"  ⚠️ Dashboard 翻译内容保存失败: {exc}")

    def run(self):
        """
        执行完整的分析流程，从数据加载到报告生成。
        """
        # 步骤 1: 准备和分离数据源
        self._print_section_header("任务一：准备和分离论文数据源", level=2)

        # 先把 DOI / 文件名式标题换成真实标题，并同步旧缓存中的标题，
        # 避免最终报告继续出现 “一项代表性研究” 这类空泛指代。
        try:
            from .title_repair import repair_metadata_titles

            repaired = repair_metadata_titles(self.data_root)
            if repaired.get("changed"):
                print(
                    f"  -> 已修复 {repaired['changed']} 个弱标题"
                    f"（缓存 {repaired.get('cache_fields', 0)} 处，日志 {repaired.get('log_fields', 0)} 处）"
                )
        except Exception as exc:
            print(f"  ⚠️ 标题修复失败，继续使用现有标题: {exc}")

        limit = config.TEST_MODE_PAPER_LIMIT if self.test_mode else 0
        
        # 定义主数据路径和副数据路径
        primary_data_path = self.data_root
        secondary_data_path = Path(str(self.data_root) + "+")
        
        # 1. 加载元数据
        print("\n🔍 检查并加载元数据文件...")
        
        # 加载主文件夹元数据
        metadata_file_primary = primary_data_path / "metadata_items.json"
        if metadata_file_primary.exists():
            print(f"  [Metadata Primary] {metadata_file_primary}")
            self.metadata_manager.load_metadata_file(metadata_file_primary)
        else:
            print(f"  ⚠️  未找到主元数据文件: {metadata_file_primary}")
            
        # 加载副文件夹元数据（如果存在）
        if secondary_data_path.exists():
            metadata_file_secondary = secondary_data_path / "metadata_items.json"
            if metadata_file_secondary.exists():
                print(f"  [Metadata Secondary] {metadata_file_secondary}")
                self.metadata_manager.load_metadata_file(metadata_file_secondary)
        
        # 打印元数据统计
        if len(self.metadata_manager.metadata_cache) > 0:
            self.metadata_manager.print_statistics()
        else:
            print("    ℹ️  未加载任何元数据，将使用默认配置")
            
        # 2. 加载论文数据
        def load_papers_from_root(root_path: Path, source_type: str):
            """Helper to load papers from a specific root path."""
            if not root_path.exists():
                return [], [], []
                
            p_main_path = root_path / "main"
            p_ref1_path = root_path / "ref1"
            p_cited_path = root_path / "cited"
            
            # 兼容性检查
            legacy_ref2_path = root_path / "ref2"
            if not p_cited_path.exists() and legacy_ref2_path.exists():
                if source_type == "primary": # 只在主文件夹报兼容性警告，避免重复
                    print("  ⚠️  兼容模式：未找到 'cited' 目录，检测到旧目录 'ref2'，将临时使用 'ref2'。")
                p_cited_path = legacy_ref2_path
            
            p_main = self._load_papers_from_dir(str(p_main_path), self.professor_name, source_type=source_type)
            p_ref1 = self._load_papers_from_dir(str(p_ref1_path), "Various Authors", source_type=source_type)
            p_cited = self._load_papers_from_dir(str(p_cited_path), "Various Authors", source_type=source_type)
            
            return p_main, p_ref1, p_cited

        # 加载主文件夹论文
        main_p, ref1_p, cited_p = load_papers_from_root(primary_data_path, "primary")
        
        # 加载副文件夹论文
        main_s, ref1_s, cited_s = load_papers_from_root(secondary_data_path, "secondary")
        if secondary_data_path.exists():
            print(f"  -> Detected secondary data folder: {secondary_data_path}")
            print(f"     Loaded {len(main_s)} main, {len(ref1_s)} ref1, {len(cited_s)} cited papers from secondary source.")
        
        # 合并论文列表
        main_papers = main_p + main_s
        ref1_papers = ref1_p + ref1_s
        cited_papers = cited_p + cited_s
        
        # 为论文添加元数据信息
        print("\n📝 为论文添加元数据...")
        main_papers = self.metadata_manager.get_papers_with_metadata(main_papers)
        ref1_papers = self.metadata_manager.get_papers_with_metadata(ref1_papers)
        cited_papers = self.metadata_manager.get_papers_with_metadata(cited_papers)
        # 上次运行自动补充的论文同样来自 main/，先把标记同步回来，
        # 供 Public Catalog 与审核页区分“教师提交”和“自动补充”。
        try:
            from .supplement import apply_supplement_marks

            apply_supplement_marks(main_papers, self.data_root)
        except Exception as exc:
            print(f"  ⚠️ 补充论文标记读取失败: {exc}")
        
        # 按发布时间对论文进行排序（更新的论文在前），为后续“先时序、再取前N”做准备
        if len(self.metadata_manager.metadata_cache) > 0:
            print("  ✓ 按发布时间对论文进行排序（新→旧）...")
            main_papers = self.metadata_manager.sort_papers_by_recency(main_papers, descending=True)
            ref1_papers = self.metadata_manager.sort_papers_by_recency(ref1_papers, descending=True)
            cited_papers = self.metadata_manager.sort_papers_by_recency(cited_papers, descending=True)

        print("  -> 数据源分离完成:")
        print(f"    - 教授代表作 (main): {len(main_papers)} 篇")
        print(f"    - 引用文献 (ref1): {len(ref1_papers)} 篇")
        print(f"    - 潜在项目文献 (cited): {len(cited_papers)} 篇")

        # 基于新规则，准备各工作流的输入（在已排序的列表上再做截断）
        limit = config.TEST_MODE_PAPER_LIMIT
        prepared = prepare_workflow_inputs(self.test_mode, limit, main_papers, ref1_papers, cited_papers)
        if self.test_mode:
            print(f"  -> 测试模式启用：第二工作流使用 main/cited 各前{limit}篇；第三工作流使用 cited 前{limit}篇。")
        wf1_main = prepared["wf1_main"]
        wf2_main = prepared["wf2_main"]
        wf2_ref1 = prepared["wf2_ref1"]
        wf2_cited = prepared["wf2_cited"]
        wf3_main = prepared["wf3_main"]
        wf3_cited = prepared["wf3_cited"]

        def is_core(p: Dict[str, Any]) -> bool:
            md = p.get("metadata") if isinstance(p, dict) else None
            return bool(md.get("is_core_journal", False)) if isinstance(md, dict) else False

        # Workflow-level analysis tasks (papers passed to AI in three workflows)
        workflow_tasks = wf1_main + wf2_main + wf2_ref1 + wf2_cited + wf3_main + wf3_cited
        total_analysis_tasks = len(workflow_tasks)
        core_analysis_tasks = sum(1 for p in workflow_tasks if is_core(p))

        # Unique paper-level statistics (deduplicated by paper_id)
        unique_papers = {}
        for p in workflow_tasks:
            if isinstance(p, dict) and p.get("id"):
                unique_papers[p["id"]] = p
        total_unique_papers = len(unique_papers)
        core_unique_papers = sum(1 for p in unique_papers.values() if is_core(p))

        print(
            "[ANALYSIS_STATS] "
            f"workflow_tasks_total={total_analysis_tasks}, "
            f"workflow_tasks_core={core_analysis_tasks}, "
            f"unique_papers_total={total_unique_papers}, "
            f"unique_papers_core={core_unique_papers}"
        )

        # 创建日志目录
        log_dir = "log"
        os.makedirs(log_dir, exist_ok=True)

        def log_workflow_output(workflow_name: str, data: Any):
            """将工作流的输出结果以JSON格式记录到日志文件。"""
            log_path = os.path.join(log_dir, f"{self.professor_name}_{workflow_name}_output.json")
            try:
                with open(log_path, 'w', encoding='utf-8') as f:
                    json.dump(data, f, indent=2, ensure_ascii=False)
                # print(f"    -> Logged {workflow_name} output to {log_path}")
            except Exception as e:
                print(f"    ⚠️ Failed to log {workflow_name} output. Reason: {e}")

        # 步骤 1.4: 抓取玻尔（Bohrium）公开学者档案
        # 该步骤先于 publication catalog：Bohrium 的姓名/单位用于后续
        # 修正 OpenAlex 同名作者误匹配，并把 Bohrium 论文并入公开记录。
        bohrium_profile = None
        print("\n🧪 [Bohrium] 抓取公开学者档案...")
        try:
            from .bohrium import bohrium_summary, build_bohrium_profile

            bohrium_profile = build_bohrium_profile(
                self.professor_name,
                self.data_root,
                enabled=config.BOHRIUM_ENABLED,
                api_key=config.BOHRIUM_ACCESS_KEY,
                timeout=config.BOHRIUM_TIMEOUT,
                cache_dir=config.CACHE_DIR / "bohrium",
                max_papers=config.BOHRIUM_MAX_PAPERS,
            )
            if bohrium_profile.get("scholar_id"):
                stats = bohrium_profile.get("stats") or {}
                print(
                    "  -> Bohrium: "
                    f"{bohrium_profile.get('name_en') or bohrium_profile.get('name_zh') or self.professor_name}"
                    f" | {bohrium_profile.get('paper_count')} papers"
                    f" | h-index {bohrium_profile.get('h_index')}"
                    f" | 已抓取 {stats.get('papers_fetched', 0)} 篇论文"
                )
            else:
                print(
                    "  -> 跳过: "
                    f"{bohrium_profile.get('note') or '未配置 Bohrium scholar ID'}"
                )
            log_workflow_output("bohrium", bohrium_summary(bohrium_profile) or {})
        except Exception as exc:
            print(f"  ⚠️ Bohrium 档案抓取失败，跳过: {exc}")

        # 步骤 1.5: 汇总教师公开发表记录（OpenAlex / Crossref / Semantic Scholar / ORCID）
        # 与“公开网络信息章节”相互独立：即使官方报告不展示网络章节，也会把
        # 完整发表列表作为总结 AI 的次要信息，并写入 Dashboard 统计。
        publication_catalog = None
        print("\n📚 [Publication Catalog] 汇总教师公开发表记录...")
        try:
            from .publication_catalog import build_publication_catalog

            publication_catalog = build_publication_catalog(
                self.professor_name,
                main_papers,
                data_root=self.data_root,
                cache_dir=config.CACHE_DIR / "publications",
                query_llm=self.front_llm,
                enabled=config.PUBLICATION_CATALOG_ENABLED,
                max_works=config.PUBLICATION_CATALOG_MAX_WORKS,
                timeout=config.PUBLICATION_CATALOG_TIMEOUT,
            )
            if not config.PUBLICATION_CATALOG_ENABLED:
                print("  -> 公开发表记录检索已禁用，仅使用教师提交清单。")
            log_workflow_output("publication_catalog", {
                "stats": publication_catalog.get("stats"),
                "author": publication_catalog.get("author"),
                "author_confidence": publication_catalog.get("author_confidence"),
                "errors": publication_catalog.get("errors"),
            })
        except Exception as exc:
            print(f"  ⚠️ 公开发表记录检索失败，跳过: {exc}")

        # 步骤 1.6: 并入 Bohrium 公开记录，并修正明显错误的同名作者匹配
        if (
            bohrium_profile
            and bohrium_profile.get("scholar_id")
            and publication_catalog is not None
        ):
            try:
                from .bohrium import merge_bohrium_into_catalog
                from .publication_catalog import save_publication_catalog

                publication_catalog = merge_bohrium_into_catalog(
                    publication_catalog, bohrium_profile
                )
                save_publication_catalog(publication_catalog, self.data_root)
                stats = publication_catalog.get("stats") or {}
                print(
                    "  -> 已并入 Bohrium 记录: "
                    f"总计 {stats.get('total')} 篇（重要代表作 {stats.get('representative')} 篇，"
                    f"公开来源补充 {stats.get('external')} 篇）"
                )
                log_workflow_output(
                    "publication_catalog",
                    {
                        "stats": publication_catalog.get("stats"),
                        "author": publication_catalog.get("author"),
                        "author_confidence": publication_catalog.get(
                            "author_confidence"
                        ),
                        "bohrium": publication_catalog.get("bohrium"),
                        "notes": publication_catalog.get("note"),
                        "errors": publication_catalog.get("errors"),
                    },
                )
            except Exception as exc:
                print(f"  ⚠️ Bohrium 记录合并失败，跳过: {exc}")

        # 步骤 1.65: 公开发表记录就绪后再次修复弱标题，让同一次运行中的
        # 报告、主页和参考文章尽量使用真实标题。
        try:
            from .title_repair import repair_metadata_titles

            repaired = repair_metadata_titles(self.data_root)
            if repaired.get("changed"):
                print(f"  -> 已用公开记录修复 {repaired['changed']} 个标题")
        except Exception as exc:
            print(f"  ⚠️ 标题二次修复失败，跳过: {exc}")

        # 步骤 1.7: 教师提交论文不足时，从公开发表记录补充最新论文
        supplement_added: list[dict[str, Any]] = []
        try:
            from .supplement import (
                apply_supplement_marks,
                supplement_main_papers,
                usable_main_paper_count,
            )

            apply_supplement_marks(main_papers, self.data_root)
            usable_count = usable_main_paper_count(main_papers)
            if self.test_mode:
                print("\n📎 [Supplement] 测试模式，跳过自动补充论文。")
            elif not config.SUPPLEMENT_ENABLED:
                print("\n📎 [Supplement] 自动补充已禁用。")
            elif usable_count >= config.MIN_ANALYSIS_PAPERS:
                print(
                    f"\n📎 [Supplement] 已有 {usable_count} 篇可用 main 论文，"
                    f"无需补充（目标 {config.MIN_ANALYSIS_PAPERS} 篇）。"
                )
            else:
                print(
                    f"\n📎 [Supplement] 当前 {usable_count} 篇可用 main 论文，"
                    f"尝试从公开发表记录补足到 {config.MIN_ANALYSIS_PAPERS} 篇..."
                )
                supplement_added = supplement_main_papers(
                    self.professor_name,
                    self.data_root,
                    main_papers,
                    publication_catalog,
                    target=config.MIN_ANALYSIS_PAPERS,
                    current_count=usable_count,
                )
                if supplement_added:
                    main_papers.extend(supplement_added)

                    def _paper_year(paper: Dict[str, Any]) -> int:
                        metadata = (
                            paper.get("metadata")
                            if isinstance(paper.get("metadata"), dict)
                            else {}
                        )
                        match = re.search(
                            r"(19|20)\d{2}",
                            str(metadata.get("publish_date") or ""),
                        )
                        return int(match.group(0)) if match else 0

                    main_papers.sort(key=_paper_year, reverse=True)
                    apply_supplement_marks(main_papers, self.data_root)
                    prepared = prepare_workflow_inputs(
                        self.test_mode, limit, main_papers, ref1_papers, cited_papers
                    )
                    wf1_main = prepared["wf1_main"]
                    wf2_main = prepared["wf2_main"]
                    wf2_ref1 = prepared["wf2_ref1"]
                    wf2_cited = prepared["wf2_cited"]
                    wf3_main = prepared["wf3_main"]
                    wf3_cited = prepared["wf3_cited"]
                    workflow_tasks = (
                        wf1_main
                        + wf2_main
                        + wf2_ref1
                        + wf2_cited
                        + wf3_main
                        + wf3_cited
                    )
                    unique_papers = {
                        item["id"]: item
                        for item in workflow_tasks
                        if isinstance(item, dict) and item.get("id")
                    }
                    print(
                        "[ANALYSIS_STATS] "
                        f"workflow_tasks_total={len(workflow_tasks)}, "
                        f"workflow_tasks_core={sum(1 for item in workflow_tasks if is_core(item))}, "
                        f"unique_papers_total={len(unique_papers)}, "
                        f"unique_papers_core={sum(1 for item in unique_papers.values() if is_core(item))}"
                    )
                    print(
                        f"  -> 补充后 main 论文共 {len(main_papers)} 篇"
                        f"（本次新增 {len(supplement_added)} 篇）"
                    )
        except Exception as exc:
            print(f"  ⚠️ 自动补充论文失败，继续使用现有数据: {exc}")

        # 步骤 2: 执行各个工作流
        self._print_section_header("任务二：执行分析工作流", level=2)
        all_results = {}

        # --- 工作流1: 分析教授的核心贡献 ---
        print("\n➡️ [Workflow 1/3] 分析教授的核心贡献...")
        contribution_results = self.contribution_workflow.run(
            self.professor_name,
            wf1_main,
            publication_catalog=publication_catalog,
            bohrium_profile=bohrium_profile,
        )
        log_workflow_output("contribution", contribution_results)
        all_results['contribution_analysis'] = contribution_results

        # --- 工作流2: 分析领域的热点问题 ---
        print("\n➡️ [Workflow 2/3] 分析领域的热点问题...")
        field_problems_results = self.field_problems_workflow.run(
            professor_name=self.professor_name,
            main_papers=wf2_main,
            ref1_papers=wf2_ref1,
            cited_papers=wf2_cited,
        )
        log_workflow_output("field_problems", field_problems_results)
        all_results['field_problems_analysis'] = field_problems_results


        print("\n--- 所有工作流执行完毕 ---\n")

        # 步骤 2.5: 自动检索公开网络信息（失败不影响主报告）
        web_research = None
        if config.WEB_RESEARCH_ENABLED and self.include_web_research:
            print("\n🌐 [Web Research] 检索公开学术信息...")
            try:
                from .web_research import WebResearcher

                researcher = WebResearcher(
                    self.professor_name,
                    cache_dir=config.CACHE_DIR / "web_research",
                    enabled=True,
                    tavily_api_key=config.TAVILY_API_KEY,
                    mailto=config.OPENALEX_MAILTO,
                    openalex_api_key=config.OPENALEX_API_KEY,
                    timeout=config.WEB_RESEARCH_TIMEOUT,
                    max_papers=config.WEB_RESEARCH_MAX_PAPERS,
                    max_queries=config.WEB_RESEARCH_MAX_QUERIES,
                )
                web_research = researcher.collect(main_papers, query_llm=self.front_llm)
                stats = web_research.get("stats", {})
                print(
                    "  -> 网络证据: "
                    f"{stats.get('evidence', 0)} 条 "
                    f"(论文 {stats.get('papers_matched', 0)}, "
                    f"主题 {stats.get('topic_results', 0)}, "
                    f"网页 {stats.get('web_results', 0)}, "
                    f"作者档案 {'是' if stats.get('author_matched') else '否'})"
                )
                log_workflow_output("web_research", web_research)
            except Exception as e:
                print(f"  ⚠️ 网络信息检索失败，跳过该章节: {e}")
        elif not self.include_web_research:
            print("\n🌐 [Web Research] 官方报告模式，跳过公开网络检索章节。")
        else:
            print("\n🌐 [Web Research] 已禁用（WEB_RESEARCH=0 或离线模式），跳过。")

        # 步骤 2.6: 领域前沿外部文献检索（供报告第二部分参考）
        field_evidence: list[dict[str, Any]] = []
        if config.WEB_RESEARCH_ENABLED:
            try:
                from .web_research import collect_external_field_evidence

                queries: list[str] = []
                for topic in all_results.get("field_problems_analysis", {}).get(
                    "hot_topics"
                ) or []:
                    if isinstance(topic, dict):
                        name = str(topic.get("topic_name") or "").strip()
                        if name:
                            queries.append(name)
                for paper in all_results.get("contribution_analysis", {}).get(
                    "analyzed_papers"
                ) or []:
                    if isinstance(paper, dict):
                        area = str(paper.get("research_area") or "").strip()
                        if area:
                            queries.append(area)
                catalog_author = (
                    (publication_catalog or {}).get("author")
                    if isinstance(publication_catalog, dict)
                    else {}
                ) or {}
                for item in str(catalog_author.get("snippet") or "").split(";"):
                    if item.strip():
                        queries.append(item.strip())
                teacher_papers = list(main_papers)
                for paper in (publication_catalog or {}).get("papers") or []:
                    if isinstance(paper, dict):
                        teacher_papers.append(
                            {
                                "title": paper.get("title"),
                                "metadata": {"doi": paper.get("doi")},
                            }
                        )
                aliases = [
                    self.professor_name,
                    str((bohrium_profile or {}).get("name_en") or ""),
                    str((bohrium_profile or {}).get("name_zh") or ""),
                    str(catalog_author.get("title") or ""),
                ]
                field_evidence = collect_external_field_evidence(
                    self.professor_name,
                    queries,
                    teacher_papers,
                    teacher_aliases=aliases,
                    max_items=8,
                )
                print(f"  -> 领域前沿外部文献: {len(field_evidence)} 条")
                log_workflow_output(
                    "field_frontiers",
                    {"queries": queries[:8], "evidence": field_evidence},
                )
            except Exception as exc:
                print(f"  ⚠️ 领域前沿检索失败，第二部分将仅使用已有分析: {exc}")

        # 步骤 3: 直接用目标语言写最终报告
        self._print_section_header("任务三：生成最终报告", level=2)

        translated_report = ""
        report_payload = None
        try:
            from .report_writer import (
                build_report_payload,
                include_uncited_references,
                render_reference_appendix,
                renumber_citations,
            )

            report_payload = build_report_payload(
                teacher=self.professor_name,
                main_papers=main_papers,
                output_language=self.output_language,
                data_root=self.data_root,
                contribution=all_results.get("contribution_analysis"),
                field=all_results.get("field_problems_analysis"),
                publication_catalog=publication_catalog,
                bohrium_profile=bohrium_profile,
                teacher_requirements=self.teacher_requirements,
                field_evidence=field_evidence,
            )
            direct_report = self.final_analyzer.write_report(report_payload)
            if direct_report:
                all_references = list(
                    report_payload.get("representative_works") or []
                ) + list(report_payload.get("field_evidence") or [])
                direct_report, cited_works = renumber_citations(
                    direct_report,
                    all_references,
                )
                cited_works = include_uncited_references(
                    cited_works,
                    report_payload.get("field_evidence") or [],
                )
                references = render_reference_appendix(
                    cited_works, self.output_language
                )
                translated_report = direct_report + (
                    ("\n\n" + references) if references else ""
                )
                print("  -> 最终报告已按目标语言直接写作完成（不再逐句翻译英文摘要）")
        except Exception as exc:
            print(f"  ⚠️ 目标语言直接写作失败: {exc}")

        if not translated_report and report_payload is not None:
            # 模型全部失败时，仍输出一份符合官方约束的确定性报告，
            # 不退回会包含论文标题和旧版结构的拼接流程。
            from .report_writer import (
                build_fallback_report,
                include_uncited_references,
                render_reference_appendix,
                renumber_citations,
            )

            fallback = build_fallback_report(report_payload, self.output_language)
            all_references = list(
                report_payload.get("representative_works") or []
            ) + list(report_payload.get("field_evidence") or [])
            fallback, cited_works = renumber_citations(
                fallback,
                all_references,
            )
            cited_works = include_uncited_references(
                cited_works,
                report_payload.get("field_evidence") or [],
            )
            references = render_reference_appendix(
                cited_works, self.output_language
            )
            translated_report = fallback + (
                ("\n\n" + references) if references else ""
            )
            print("  ⚠️ 模型写作不可用，已生成确定性回退报告。")

        # 教授寄语与提交原文附件由确定性代码处理，不走写作模型。
        if translated_report and report_payload is not None:
            from .report_writer import finalize_report_with_teacher_text

            translated_report = finalize_report_with_teacher_text(
                translated_report,
                report_payload,
                self.output_language,
            )

        # 步骤 5: 保存最终报告
        report_filename = config.OUTPUT_DIR / f"{self.professor_name}_final_report.md"
        with open(report_filename, 'w', encoding='utf-8') as f:
            f.write(translated_report)
        print(f"\n✅ 最终报告已保存至: {report_filename}")

        # 步骤 6: Dashboard 叙述字段翻译（供 build_dashboard 读取）
        self._save_dashboard_translation(all_results)

        self._print_section_header("学术开盒完成", level=1)

        summary = {
            "status": "success",
            "teacher": self.professor_name,
            "report": str(report_filename),
        }
        if supplement_added:
            summary["supplement"] = {
                "added": len(supplement_added),
                "target": config.MIN_ANALYSIS_PAPERS,
                "papers": [
                    {
                        "title": item.get("title"),
                        "doi": (item.get("metadata") or {}).get("doi"),
                        "status": item.get("supplement_status"),
                        "source": item.get("supplement_source"),
                    }
                    for item in supplement_added
                ],
            }
        if publication_catalog is not None:
            summary["publication_catalog"] = {
                "path": str(self.data_root / "publication_catalog.json"),
                "stats": publication_catalog.get("stats", {}),
                "author": publication_catalog.get("author"),
                "author_confidence": publication_catalog.get("author_confidence"),
            }
        if bohrium_profile is not None:
            try:
                from .bohrium import bohrium_summary

                summary["bohrium"] = bohrium_summary(bohrium_profile)
            except Exception:
                pass
        if web_research is not None:
            summary["web_research"] = {
                "enabled": web_research.get("enabled", False),
                "queries": web_research.get("queries", []),
                "stats": web_research.get("stats", {}),
            }
        return summary
