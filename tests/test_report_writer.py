"""最终报告写作层测试（不联网、不调用真实模型）。"""
import json
import re
from pathlib import Path

from langchain_core.runnables import RunnableLambda

from core.final_analysis import FinalAnalyzer
from core.report_writer import (
    build_fallback_report,
    build_report_payload,
    citation_ids,
    clean_report_output,
    extract_teacher_message,
    finalize_report_with_teacher_text,
    include_uncited_references,
    render_reference_appendix,
    renumber_citations,
    strip_meta_discourse,
    strip_teacher_message_section,
    teacher_display_name,
    writer_payload,
)


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _seed(tmp_path: Path) -> tuple[Path, list[dict]]:
    teacher = "李老师"
    data_root = tmp_path / "data" / teacher
    data_root.mkdir(parents=True)
    (data_root / "teacher_requirements.md").write_text(
        "研究方向：拓扑物态与量子输运。\n招收有好奇心的本科生。",
        encoding="utf-8",
    )
    _write_json(
        data_root / "submission_snapshot.json",
        {"teacher": teacher, "institute": "北京大学物理学院", "profile": "课题组介绍"},
    )
    papers = [
        {
            "title": "Quantum transport in topological insulators",
            "metadata": {
                "title": "Quantum transport in topological insulators",
                "doi": "10.1234/p1",
                "venue": "Nature Physics",
                "publish_date": "2025-01",
                "is_core_journal": True,
            },
        },
        {
            "title": "Topological edge states",
            "metadata": {
                "title": "Topological edge states",
                "doi": "10.1234/p2",
                "venue": "PRL",
                "publish_date": "2024-01",
                "is_core_journal": True,
            },
        },
    ]
    _write_json(
        data_root / "publication_catalog.json",
        {
            "teacher": teacher,
            "stats": {
                "total": 4,
                "representative": 2,
                "external": 2,
                "year_min": 2020,
                "year_max": 2025,
            },
            "papers": [
                {
                    "title": "Quantum transport in topological insulators",
                    "doi": "10.1234/p1",
                    "year": 2025,
                    "venue": "Nature Physics",
                    "representative": True,
                    "citation_count": 12,
                },
                {
                    "title": "Topological edge states",
                    "doi": "10.1234/p2",
                    "year": 2024,
                    "venue": "PRL",
                    "representative": True,
                    "citation_count": 8,
                },
                {
                    "title": "External related work",
                    "doi": "10.1234/ext",
                    "year": 2023,
                    "venue": "Science",
                    "representative": False,
                    "citation_count": 30,
                },
            ],
        },
    )
    return data_root, papers


def _results():
    contribution = {
        "analyzed_papers": [
            {
                "title": "Quantum transport in topological insulators",
                "doi": "10.1234/p1",
                "research_area": "Topological transport",
                "core_contribution": "Measures edge transport.",
            },
            {
                "title": "Topological edge states",
                "doi": "10.1234/p2",
                "research_area": "Topological states",
                "core_contribution": "Images edge states.",
            },
        ]
    }
    field = {
        "hot_topics": [
            {
                "topic_name": "Topological transport",
                "challenge": "Separate bulk and edge contributions.",
                "related_papers": ["Quantum transport in topological insulators"],
            }
        ],
        "rated_papers": [
            {
                "title": "Quantum transport in topological insulators",
                "doi": "10.1234/p1",
                "identified_problem": "Bulk-edge separation",
                "weighted_score": 0.9,
                "justification": "Useful field guide.",
            }
        ],
    }
    undergrad = {
        "project_ideas": [
            {
                "title": "Topological edge states",
                "doi": "10.1234/p2",
                "idea": "Reproduce the edge-state simulation.",
            }
        ],
        "rated_papers": [
            {
                "title": "Topological edge states",
                "doi": "10.1234/p2",
                "project_idea": "Reproduce the edge-state simulation.",
                "justification": "Feasible.",
                "score": 0.8,
            }
        ],
    }
    return contribution, field, undergrad


def test_build_report_payload_merges_analyses_and_dedupes(tmp_path):
    data_root, papers = _seed(tmp_path)
    contribution, field, undergrad = _results()
    catalog = json.loads(
        (data_root / "publication_catalog.json").read_text(encoding="utf-8")
    )

    payload = build_report_payload(
        teacher="李老师",
        main_papers=papers,
        output_language="Chinese",
        data_root=data_root,
        contribution=contribution,
        field=field,
        undergrad=undergrad,
        publication_catalog=catalog,
        teacher_requirements="研究方向：拓扑物态与量子输运。",
    )

    assert payload["teacher"] == "李老师"
    assert payload["statistics"]["total_publications"] == 4
    assert len(payload["papers"]) == 3
    first = payload["papers"][0]
    assert first["title"] == "Quantum transport in topological insulators"
    assert first["research_area"] == "Topological transport"
    assert first["identified_problem"] == "Bulk-edge separation"
    assert first["field_scores"]["weighted_score"] == 0.9
    second = payload["papers"][1]
    # 本研项目推荐已彻底移除，不再进入报告材料。
    assert "project_idea" not in second
    assert "undergrad_justification" not in second
    assert "undergrad_scores" not in second
    # 代表工作去重且包含修复后的真实标题，并分配引用编号
    titles = [item["title"] for item in payload["representative_works"]]
    assert titles.count("Quantum transport in topological insulators") == 1
    assert len(titles) == len(set(titles))
    assert payload["reference_count"] == len(payload["representative_works"])
    # 提交论文不足 10 篇时用公开记录补齐。
    assert "External related work" in titles
    assert [item["reference_id"] for item in payload["representative_works"]] == [
        1,
        2,
        3,
    ]
    # 写作输入不含标题/DOI，但保留引用编号供模型标注 [^n]
    writer_input = writer_payload(payload)
    assert writer_input["teacher"] == "李老师"
    assert writer_input["teacher_display"] == "李老师"
    assert all(
        "title" not in item and "doi" not in item
        for item in writer_input["papers"]
    )
    assert {
        item["reference_id"]
        for item in writer_input["papers"]
        if "reference_id" in item
    } == {1, 2, 3}


def test_reference_appendix_is_one_deduped_list(tmp_path):
    data_root, papers = _seed(tmp_path)
    contribution, field, undergrad = _results()
    catalog = json.loads(
        (data_root / "publication_catalog.json").read_text(encoding="utf-8")
    )
    payload = build_report_payload(
        teacher="李老师",
        main_papers=papers,
        output_language="Chinese",
        data_root=data_root,
        contribution=contribution,
        field=field,
        undergrad=undergrad,
        publication_catalog=catalog,
    )

    text = render_reference_appendix(payload["representative_works"], "Chinese")

    assert text.count("## 参考文献") == 1
    assert text.count("Quantum transport in topological insulators") == 1
    assert "[^1]: **Quantum transport in topological insulators**" in text
    assert "[^2]: **Topological edge states**" in text
    assert "10.1234/p1" in text
    # 提交论文不足 10 篇时，公开记录补充进参考文献表。
    assert "External related work" in text
    # 只保留正文实际引用的编号，让上标与参考表一一对应
    referenced_only = render_reference_appendix(
        payload["representative_works"], "Chinese", only_ids={2}
    )
    assert "[^2]" in referenced_only
    assert "[^1]" not in referenced_only
    assert citation_ids("正文[^1][^2]。") == {1, 2}


def test_field_evidence_is_merged_into_reference_footnotes(tmp_path):
    data_root, papers = _seed(tmp_path)
    contribution, field, undergrad = _results()
    catalog = json.loads(
        (data_root / "publication_catalog.json").read_text(encoding="utf-8")
    )
    field_evidence = [
        {
            "title": "External field review",
            "summary": "A review of the field.",
            "url": "https://example.org/field-review",
            "venue": "Reviews",
            "year": 2024,
        }
    ]
    payload = build_report_payload(
        teacher="李老师",
        main_papers=papers,
        output_language="Chinese",
        data_root=data_root,
        contribution=contribution,
        field=field,
        undergrad=undergrad,
        publication_catalog=catalog,
        field_evidence=field_evidence,
    )

    assert payload["field_evidence"][0]["reference_id"] == 4
    assert payload["total_reference_count"] == 4
    writer_input = writer_payload(payload)
    assert writer_input["field_evidence"][0]["reference_id"] == 4

    text, works = renumber_citations(
        "领域讨论见外部综述[^4]。",
        list(payload["representative_works"]) + list(payload["field_evidence"]),
    )
    refs = render_reference_appendix(works, "Chinese")

    assert text == "领域讨论见外部综述[^1]。"
    assert works[0]["title"] == "External field review"
    assert "[^1]: **External field review**" in refs
    assert "[链接](https://example.org/field-review)" in refs
    assert "领域调研参考" not in refs
    assert "AI 检索" not in refs


def test_uncited_field_evidence_stays_in_footnote_table(tmp_path):
    data_root, papers = _seed(tmp_path)
    contribution, field, undergrad = _results()
    catalog = json.loads(
        (data_root / "publication_catalog.json").read_text(encoding="utf-8")
    )
    payload = build_report_payload(
        teacher="李老师",
        main_papers=papers,
        output_language="Chinese",
        data_root=data_root,
        contribution=contribution,
        field=field,
        undergrad=undergrad,
        publication_catalog=catalog,
        field_evidence=[
            {
                "title": "Uncited field review",
                "summary": "A review of the field.",
                "url": "https://example.org/uncited",
                "venue": "Reviews",
                "year": 2024,
            }
        ],
    )
    text, cited = renumber_citations(
        "正文只引用教师论文[^1]。",
        list(payload["representative_works"]) + list(payload["field_evidence"]),
    )
    all_works = include_uncited_references(
        cited, payload["field_evidence"]
    )
    refs = render_reference_appendix(all_works, "Chinese")

    assert text == "正文只引用教师论文[^1]。"
    assert "[^2]: **Uncited field review**" in refs
    assert "[链接](https://example.org/uncited)" in refs


def test_strip_meta_discourse_removes_source_limitations():
    text = (
        "朱守华教授讨论了W玻色子质量的测量差异。[^1]"
        "由于所提供的早期记录只列出发表年份与期刊，"
        "具体研究问题不能仅凭期刊或年份加以推断。"
        "这些条目呈现了不同时期的论文发表情况。"
    )

    cleaned = strip_meta_discourse(text)

    assert "朱守华教授讨论了W玻色子质量的测量差异。[^1]" in cleaned
    assert "所提供" not in cleaned
    assert "这些条目" not in cleaned


def test_renumber_citations_follows_first_appearance(tmp_path):
    data_root, papers = _seed(tmp_path)
    contribution, field, undergrad = _results()
    catalog = json.loads(
        (data_root / "publication_catalog.json").read_text(encoding="utf-8")
    )
    payload = build_report_payload(
        teacher="李老师",
        main_papers=papers,
        output_language="Chinese",
        data_root=data_root,
        contribution=contribution,
        field=field,
        undergrad=undergrad,
        publication_catalog=catalog,
    )

    text, works = renumber_citations(
        "第一段[^2]，第二段[^1]和再次引用[^2]。",
        payload["representative_works"],
    )

    assert text == "第一段[^1]，第二段[^2]和再次引用[^1]。"
    assert [item["reference_id"] for item in works] == [1, 2]
    assert works[0]["title"] == "Topological edge states"
    assert works[1]["title"] == "Quantum transport in topological insulators"


def test_fallback_report_is_compliant_without_model(tmp_path):
    data_root, papers = _seed(tmp_path)
    contribution, field, undergrad = _results()
    catalog = json.loads(
        (data_root / "publication_catalog.json").read_text(encoding="utf-8")
    )
    payload = build_report_payload(
        teacher="李老师",
        main_papers=papers,
        output_language="Chinese",
        data_root=data_root,
        contribution=contribution,
        field=field,
        undergrad=undergrad,
        publication_catalog=catalog,
    )

    text = build_fallback_report(payload, "Chinese")

    assert text.startswith("# 导师学术画像报告")
    body = text.split("\n\n", 1)[1]
    assert body.startswith("## 一、核心研究贡献")
    assert "李老师的研究工作主要围绕" in text
    assert "李老师" in text
    assert "该教师" not in text
    assert "Quantum transport in topological insulators" not in text
    assert "[^1]" in text
    assert "## 二、领域前沿与热点问题" in text
    assert "Topological transport" in text
    assert "## 三、教授寄语" in text
    assert "招收有好奇心的本科生" in text
    assert "后续问题" not in text
    assert "项目建议" not in text


def test_extract_teacher_message_prefers_explicit_section_verbatim():
    text = (
        "个人简介：研究拓扑物态。\n\n"
        "## 导师寄语（对应网站栏目）\n\n"
        "同学们好，欢迎加入课题组。\n\n"
        "### 我们做什么\n\n"
        "研究量子输运。\n\n"
        "## 研究方向\n\n"
        "拓扑物态。"
    )

    message = extract_teacher_message(text)

    assert message.startswith("同学们好，欢迎加入课题组。")
    assert "### 我们做什么" in message
    assert "研究量子输运。" in message
    assert "拓扑物态。" not in message


def test_extract_teacher_message_falls_back_to_last_student_block():
    text = (
        "我的课题组研究量子材料。\n\n"
        "欢迎本科生加入课题组。希望你保持好奇心，乐于动手实验。"
    )

    message = extract_teacher_message(text)

    assert message == "欢迎本科生加入课题组。希望你保持好奇心，乐于动手实验。"


def test_extract_teacher_message_ignores_biography_with_generic_words():
    bio = (
        "肖立新，日本东京大学博士毕业，现为北京大学物理学院二级教授、博士生导师。"
        "长期从事光电功能材料研究，主持多项国家自然科学基金，申请专利十余项。"
        "2020 年加入北京大学物理学院。"
    )

    assert extract_teacher_message(bio) == ""


def test_strip_teacher_message_section_removes_model_rewrite():
    report = (
        "# 报告\n\n"
        "## 一、核心研究贡献\n\n正文。\n\n"
        "## 二、领域前沿与热点问题\n\n正文。\n\n"
        "## 三、教授寄语\n\n模型改写后的寄语。\n"
    )

    cleaned = strip_teacher_message_section(report)

    assert "教授寄语" not in cleaned
    assert "模型改写后的寄语" not in cleaned
    assert "核心研究贡献" in cleaned


def test_finalize_report_uses_verbatim_message_and_appends_original():
    report = (
        "# 报告\n\n"
        "## 一、核心研究贡献\n\n正文。\n\n"
        "## 二、领域前沿与热点问题\n\n正文。\n\n"
        "## 三、教授寄语\n\n模型改写后的寄语。\n\n"
        "## 参考文献\n\n[^1]: 文献。\n"
    )
    original = "## 导师寄语\n\n同学们好，这是老师提交的原文寄语。"
    payload = {
        "teacher_requirements": original,
        "profile": "",
        "original_submission": original,
    }

    finalized = finalize_report_with_teacher_text(report, payload, "Chinese")

    assert finalized.count("## 三、教授寄语") == 1
    assert "模型改写后的寄语" not in finalized
    assert "同学们好，这是老师提交的原文寄语。" in finalized
    assert "## 附录：教师提交原文" in finalized
    assert finalized.index("## 三、教授寄语") < finalized.index("## 参考文献")
    assert finalized.index("## 参考文献") < finalized.index("## 附录：教师提交原文")
    assert finalized.rstrip().endswith("同学们好，这是老师提交的原文寄语。")


def test_finalize_report_appendix_strips_internal_notes():
    report = "# 报告\n\n## 一、核心研究贡献\n\n正文。\n"
    original = (
        "## 导师寄语\n\n同学们好，欢迎加入课题组。\n\n"
        "## 导师备注\n\n我是帮老师提交材料的学生，邮箱 student@example.com。"
    )
    payload = {
        "teacher_requirements": original,
        "profile": "",
        "original_submission": original,
    }

    finalized = finalize_report_with_teacher_text(report, payload, "Chinese")

    assert "## 附录：教师提交原文" in finalized
    assert "同学们好，欢迎加入课题组。" in finalized
    assert "导师备注" not in finalized
    assert "student@example.com" not in finalized


def test_finalize_report_skips_placeholder_appendix():
    report = "# 报告\n\n## 一、核心研究贡献\n\n正文。\n"
    payload = {
        "teacher_requirements": "## 导师备注\n\n初次建立",
        "profile": "",
        "original_submission": "## 导师备注\n\n初次建立",
    }

    finalized = finalize_report_with_teacher_text(report, payload, "Chinese")

    assert "## 附录：教师提交原文" not in finalized
    assert "## 三、教授寄语" not in finalized


def test_teacher_display_name_adds_honorific():
    assert teacher_display_name("乔宏", "Chinese") == "乔宏教授"
    assert teacher_display_name("李老师", "Chinese") == "李老师"
    assert teacher_display_name("乔宏", "English") == "Professor 乔宏"
    assert teacher_display_name("", "Chinese") == "研究者"


def test_clean_report_output_adds_honorific_to_every_mention():
    text = (
        "# 量子声学研究\n\n"
        "乔宏研究量子声学。乔宏参与的实验测量了声子态，"
        "乔宏教授还讨论了器件设计。\n"
    )

    cleaned = clean_report_output(
        text, teacher="乔宏", language="Chinese", reference_count=0
    )

    assert "乔宏研究" not in cleaned
    assert "乔宏参与" not in cleaned
    assert "乔宏教授研究量子声学" in cleaned
    assert "乔宏教授参与的实验" in cleaned
    assert cleaned.count("乔宏教授") == 3
    assert "乔宏教授教授" not in cleaned


def test_clean_report_output_adds_honorific_in_english():
    text = (
        "# Quantum acoustics\n\n"
        "Qiao Hong studies quantum acoustics. Qiao Hong also works on devices. "
        "Professor Qiao Hong leads the group.\n"
    )

    cleaned = clean_report_output(
        text, teacher="Qiao Hong", language="English", reference_count=0
    )

    assert cleaned.count("Professor Qiao Hong") == 3
    assert "Professor Qiao Hong studies" in cleaned
    assert "Professor Qiao Hong also works" in cleaned
    assert "Professor Professor" not in cleaned
    assert not re.search(r"(?<!Professor )Qiao Hong", cleaned)


def test_clean_report_output_does_not_rewrite_ascii_name_substrings():
    text = (
        "# Lithium transport\n\n"
        "An analysis of lithium transport qualifies as a solid-state study. "
        "Li works on the underlying mechanism.\n"
    )

    cleaned = clean_report_output(
        text, teacher="Li", language="English", reference_count=0
    )

    assert "lithium" in cleaned
    assert "qualifies" in cleaned
    assert "Professor Li works" in cleaned
    assert "Professor Lith" not in cleaned


def test_clean_report_output_strips_fences_and_introduces_teacher():
    text = """```markdown
这里是一些说明。

# 学术画像报告

正文。
```"""
    cleaned = clean_report_output(
        text, teacher="李老师", language="Chinese", requirements="研究方向：拓扑物态。"
    )

    assert cleaned.startswith("# 学术画像报告")
    assert cleaned.split("\n\n", 1)[1].startswith("李老师")
    assert "这里是一些说明" not in cleaned


def test_write_report_uses_fake_model_and_returns_markdown(tmp_path):
    data_root, papers = _seed(tmp_path)
    contribution, field, undergrad = _results()
    catalog = json.loads(
        (data_root / "publication_catalog.json").read_text(encoding="utf-8")
    )
    payload = build_report_payload(
        teacher="李老师",
        main_papers=papers,
        output_language="Chinese",
        data_root=data_root,
        contribution=contribution,
        field=field,
        undergrad=undergrad,
        publication_catalog=catalog,
    )
    analyzer = FinalAnalyzer(
        "李老师",
        llm=RunnableLambda(
            lambda _inputs: "# 导师学术研究概况\n\n"
            "这位导师的研究围绕拓扑物态与量子输运展开[^1]。"
            "相关工作关注体态与边缘态的区分，并通过输运测量检验拓扑保护下的导电行为。"
            "另一条线索研究边缘态的空间分布与稳定性[^2]。"
            "这些结果将材料结构、能带拓扑与输运性质联系起来，为后续样品设计和测量提供依据。\n\n"
            "## 研究方向\n\n拓扑物态与量子输运是核心问题，相关工作关注边缘态。"
            "在实验上，需要区分体态贡献、边缘态贡献与接触效应；在理论上，需要把能带计算与输运模型对应起来。"
            "对本科生而言，可以从简化模型和已有数据入手，先复现关键图景，再逐步进入样品制备与低温测量。"
            "这一路径既包含明确的计算任务，也包含对已有结果的检验。\n\n"
            "## 输运测量与样品设计\n\n"
            "在测量上，相关工作把霍尔电阻和纵向电阻放在同一温度与磁场条件下比较，"
            "并用不同几何形状的器件区分体态贡献与边缘态贡献。样品设计方面，"
            "研究通过控制薄膜厚度和接触电极位置，减少接触电阻对输运信号的干扰。"
            "数据分析则比较不同温度和载流子密度下的曲线，提取边缘态导电的特征。"
            "这些步骤把材料结构、能带拓扑与输运性质逐项对应起来，"
            "使实验结果可以在同一套框架下复核。理论方面，相关工作用能带模型"
            "计算边缘态的数量和色散，并把预测与测量到的电阻变化对照。"
            "当模型与数据出现偏差时，研究进一步检查无序、温度和电极接触的影响，"
            "从而把输运特征归因到具体的材料参数。这套分析流程也说明，"
            "拓扑保护的判断需要同时依赖材料结构、能带计算和低温输运测量。"
        ),
        output_language="Chinese",
    )

    result = analyzer.write_report(payload)

    assert result.startswith("# 导师学术研究概况")
    body = result.split("\n\n", 1)[1]
    assert body.startswith("李老师的研究围绕拓扑物态")
    assert "李老师" in result
    assert "该教师" not in result
    assert "Quantum transport in topological insulators" not in result
    assert "Topological edge states" not in result
    assert "[^1]" in result and "[^2]" in result
    assert "## 参考文献" not in result
    assert "教授" not in result


def test_clean_report_output_removes_material_meta_commentary():
    text = (
        "# 拓扑物态研究\n\n"
        "李老师研究了拓扑边缘态输运。[^1]"
        "由于所提供的早期记录只列出发表年份与期刊，"
        "具体结论不能仅凭年份推断。\n"
    )

    cleaned = clean_report_output(
        text, teacher="李老师", language="Chinese", reference_count=1
    )

    assert "李老师研究了拓扑边缘态输运" in cleaned
    assert "所提供" not in cleaned
    assert "不能仅凭" not in cleaned


def test_clean_report_output_removes_teacher_opening_and_unfinished_sections():
    text = (
        "# 拓扑物态研究\n\n"
        "该教师的研究主要围绕拓扑物态展开。[^1]\n\n"
        "## 已完成的工作\n\n"
        "相关工作测量了边缘态输运，并比较了不同温度下的结果。[^1]\n\n"
        "## 尚待回答的问题\n\n"
        "后续仍需提高测量精度，并研究更多材料。\n\n"
        "## 未来工作\n\n"
        "计划开展新的实验。\n"
    )

    cleaned = clean_report_output(
        text, teacher="李老师", language="Chinese", reference_count=1
    )

    assert cleaned.startswith("# 拓扑物态研究")
    body = cleaned.split("\n\n", 1)[1]
    assert body.startswith("李老师的研究主要围绕")
    assert "该教师" not in cleaned
    assert "尚待" not in cleaned
    assert "未来工作" not in cleaned
    assert "计划开展新的实验" not in cleaned
    assert "[^1]" in cleaned


def test_clean_report_output_keeps_field_frontiers_open_questions():
    text = (
        "# 拓扑物态研究\n\n"
        "## 一、核心研究贡献\n\n"
        "完成的输运测量给出清晰结果。[^1]\n\n"
        "## 二、领域前沿与热点问题\n\n"
        "该领域仍需进一步验证不同体系中的一致性，未来方向包括更高精度测量。\n\n"
        "## 三、教授寄语\n\n"
        "欢迎对拓扑物态感兴趣的同学加入课题组。\n"
    )

    cleaned = clean_report_output(
        text, teacher="李老师", language="Chinese", reference_count=1
    )

    assert "仍需进一步验证" in cleaned
    assert "未来方向" in cleaned
    assert "## 三、教授寄语" in cleaned
    assert "欢迎对拓扑物态感兴趣" in cleaned


def test_clean_report_output_removes_empty_teacher_message_section():
    text = (
        "# 拓扑物态研究\n\n"
        "## 一、核心研究贡献\n\n"
        "完成的输运测量给出清晰结果。[^1]\n\n"
        "## 三、教授寄语\n\n"
        "暂无\n"
    )

    cleaned = clean_report_output(
        text, teacher="李老师", language="Chinese", reference_count=1
    )

    assert "教授寄语" not in cleaned
    assert "暂无" not in cleaned


def test_clean_report_output_drops_unfinished_sentences():
    text = (
        "# 拓扑物态研究\n\n"
        "完成的输运测量给出清晰结果。[^1] 后续工作仍需提高测量精度。[^2] "
        "另一项工作比较了不同温度下的曲线。[^1]\n"
    )

    cleaned = clean_report_output(
        text, teacher="李老师", language="Chinese", reference_count=2
    )

    assert "后续工作" not in cleaned
    assert "仍需" not in cleaned
    assert "完成的输运测量给出清晰结果。[^1]" in cleaned
    assert "另一项工作比较了不同温度下的曲线。[^1]" in cleaned
    assert "[^2]" not in cleaned
