"""非官方教师主页：材料收集、AI 内容校验与 HTML 渲染测试（不联网）。"""
import json
from pathlib import Path

from langchain_core.runnables import RunnableLambda

from core.homepage import (
    HOMEPAGE_CONTENT_FILENAME,
    HOMEPAGE_SUFFIX,
    SCHEMA_VERSION,
    _collect_papers,
    _paper_table,
    _report_markdown_to_html,
    _validate_content,
    build_homepage,
    collect_materials,
    generate_homepage_content,
    render_homepage,
)


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _seed_workspace(root: Path, teacher: str = "李老师") -> Path:
    data_root = root / "data" / teacher
    _write_json(
        data_root / "metadata_items.json",
        {
            "p1.md": {
                "title": "Topological Edge States in Quantum Wells",
                "authors": ["Alice", "Bob", "Carol", "Dave"],
                "doi": "10.1234/p1",
                "publish_date": "2025-01",
                "venue": "Nature",
                "is_core_journal": True,
            },
            "p2.md": {
                "title": "Paper Two",
                "authors": ["Alice"],
                "doi": "",
                "publish_date": "2023-06",
                "venue": "PRL",
                "is_core_journal": False,
            },
        },
    )
    (data_root / "teacher_requirements.md").write_text(
        "研究方向：拓扑物态与量子输运。\n招收有好奇心的本科生。", encoding="utf-8"
    )
    _write_json(
        data_root / "publication_catalog.json",
        {
            "teacher": teacher,
            "author": {
                "title": "Li Professor",
                "institutions": ["Peking University"],
                "works_count": 2,
                "citation_count": 42,
            },
            "stats": {"total": 2},
            "papers": [
                {
                    "title": "Paper Two",
                    "doi": "",
                    "year": 2023,
                    "venue": "PRL",
                    "citation_count": 12,
                    "representative": True,
                    "sources": ["openalex"],
                },
                {
                    "title": "External Paper",
                    "doi": "10.9999/ext",
                    "year": 2024,
                    "venue": "Science",
                    "citation_count": 30,
                    "representative": False,
                    "sources": ["openalex"],
                },
            ],
        },
    )
    _write_json(
        data_root / "submission_snapshot.json",
        {
            "teacher": teacher,
            "institute": "北京大学物理学院",
            "profile": "课题组聚焦拓扑物态与量子输运，关注二维材料中的新奇量子相。<script>alert(1)</script>",
            "requirements": "招收有好奇心的本科生。",
        },
    )
    _write_json(
        data_root / "bohrium_profile.json",
        {
            "scholar_id": "TEST123",
            "name_en": "Li Professor",
            "institution_zh": "北京大学",
            "paper_count": 2,
            "citation_count": 42,
            "h_index": 5,
            "research_directions": ["Topological states", "Quantum transport"],
            "education": ["2005-2009 Peking University"],
            "work_experience": ["2018-Present Peking University"],
        },
    )

    # 这些内容只属于官方报告流程；主页生成不得读取。
    log_root = root / "log"
    for name in ("contribution", "field_problems", "undergrad_projects"):
        _write_json(
            log_root / f"{teacher}_{name}_output.json",
            {
                "contribution_summary": "REPORT_ONLY_NARRATIVE_SHOULD_NOT_APPEAR",
                "research_directions": ["REPORT_ONLY_DIRECTION_SHOULD_NOT_APPEAR"],
                "summary": "REPORT_ONLY_SUMMARY_SHOULD_NOT_APPEAR",
            },
        )
    output = root / "output"
    output.mkdir(parents=True, exist_ok=True)
    (output / f"{teacher}_final_report.md").write_text(
        "# 官方报告\n\nREPORT_ONLY_TEXT_SHOULD_NOT_APPEAR\n", encoding="utf-8"
    )
    return data_root


def test_collect_materials_ignores_report_outputs(tmp_path):
    teacher = "李老师"
    _seed_workspace(tmp_path, teacher)

    materials = collect_materials(teacher, tmp_path, include_web=False)

    assert materials["teacher"] == teacher
    assert materials["affiliation"] == "北京大学物理学院"
    assert materials["profile"].startswith("课题组聚焦拓扑物态")
    assert len(materials["papers"]) == 3
    assert any(paper["representative"] for paper in materials["papers"])
    serialized = json.dumps(materials, ensure_ascii=False)
    assert "REPORT_ONLY" not in serialized


def test_collect_materials_recovers_full_email_and_drops_masked(tmp_path):
    teacher = "李老师"
    data_root = _seed_workspace(tmp_path, teacher)
    (data_root / "main").mkdir(exist_ok=True)
    (data_root / "main" / "paper.md").write_text(
        "Corresponding author: li.professor@pku.edu.cn\n", encoding="utf-8"
    )

    materials = collect_materials(teacher, tmp_path, include_web=False)
    assert materials["email"] == "li.professor@pku.edu.cn"

    # 只有打码邮箱时不展示。
    (data_root / "main" / "paper.md").unlink()
    profile = json.loads((data_root / "bohrium_profile.json").read_text(encoding="utf-8"))
    profile["email"] = "li***@pku.edu.cn"
    (data_root / "bohrium_profile.json").write_text(
        json.dumps(profile, ensure_ascii=False), encoding="utf-8"
    )
    materials = collect_materials(teacher, tmp_path, include_web=False)
    assert materials["email"] == ""


def test_collect_materials_uses_department_directory(tmp_path):
    teacher = "李老师"
    _seed_workspace(tmp_path, teacher)
    (tmp_path / "mnote.txt").write_text(
        f"{teacher}\t理论物理研究所\n", encoding="utf-8"
    )

    materials = collect_materials(teacher, tmp_path, include_web=False)
    payload = {
        "content": {
            "headline": "主页",
            "tagline": "副标题",
            "affiliation": "旧单位",
            "intro": "介绍。",
            "research_areas": [],
            "selected_works": [],
            "web_highlights": [],
            "student_message": "",
        },
        "stats": materials["stats"],
        "web": {"enabled": False, "evidence": [], "stats": {}},
    }
    text = render_homepage(teacher, materials, payload)

    assert materials["department"] == "理论物理研究所"
    assert materials["affiliation"] == "理论物理研究所"
    assert "理论物理研究所" in text
    assert "旧单位" not in text


def test_collect_materials_prefers_and_normalizes_submitted_institute(tmp_path):
    teacher = "李老师"
    data_root = _seed_workspace(tmp_path, teacher)
    _write_json(
        data_root / "submission_snapshot.json",
        {"teacher": teacher, "institute": "光学所"},
    )
    (tmp_path / "mnote.txt").write_text(
        f"{teacher}\t理论物理研究所\n", encoding="utf-8"
    )

    materials = collect_materials(teacher, tmp_path, include_web=False)

    # 教师本人填写的“光学所”应优先于管理员表中的旧单位，并规范为全称。
    assert materials["department"] == "现代光学研究所"
    assert materials["affiliation"] == "现代光学研究所"


def test_collect_materials_keeps_publication_stats_when_web_runs(
    tmp_path, monkeypatch
):
    teacher = "李老师"
    _seed_workspace(tmp_path, teacher)

    class FakeResearcher:
        def __init__(self, *args, **kwargs):
            pass

        def collect(self, selected, query_llm=None):
            return {
                "stats": {"evidence": 1, "queries": 3},
                "evidence": [],
                "author": None,
                "queries": [],
            }

    monkeypatch.setattr("core.web_research.WebResearcher", FakeResearcher)

    materials = collect_materials(
        teacher, tmp_path, include_web=True, query_llm=object()
    )

    stats = materials["stats"]
    assert stats["total"] == 3
    assert stats["year_min"] == 2023
    assert stats["year_max"] == 2025
    assert stats["citation_sum"] == 42
    assert stats["h_index"] == 5
    # 网络检索统计应留在 web.stats，而不是覆盖论文统计。
    assert materials["web"]["stats"]["evidence"] == 0


def test_validate_content_drops_student_message_without_teacher_source(tmp_path):
    teacher = "李老师"
    _seed_workspace(tmp_path, teacher)
    materials = collect_materials(teacher, tmp_path, include_web=False)
    materials["requirements"] = "研究方向：拓扑物态与量子输运。"
    materials["profile"] = "课题组研究低维量子材料。"

    content = _validate_content(
        {
            "headline": "主页",
            "tagline": "副标题",
            "intro": "介绍。",
            "core_contributions": "贡献。",
            "research_areas": [],
            "field_frontiers": [],
            "selected_works": [],
            "web_highlights": [],
            "student_message": "欢迎加入课题组。",
        },
        materials,
        "Chinese",
    )

    assert content["student_message"] == ""


def test_validate_content_uses_verbatim_teacher_message(tmp_path):
    teacher = "李老师"
    _seed_workspace(tmp_path, teacher)
    materials = collect_materials(teacher, tmp_path, include_web=False)
    materials["requirements"] = (
        "研究方向：拓扑物态。\n\n"
        "## 导师寄语\n\n"
        "同学们好，这是老师提交的原文寄语。"
    )
    materials["profile"] = ""

    content = _validate_content(
        {
            "headline": "主页",
            "tagline": "副标题",
            "intro": "介绍。",
            "core_contributions": "贡献。",
            "research_areas": [],
            "field_frontiers": [],
            "selected_works": [],
            "web_highlights": [],
            "student_message": "模型改写后的寄语。",
        },
        materials,
        "Chinese",
    )

    assert content["student_message"] == "同学们好，这是老师提交的原文寄语。"


def test_render_homepage_uses_materials_stats_over_stale_payload(tmp_path):
    teacher = "李老师"
    _seed_workspace(tmp_path, teacher)
    materials = collect_materials(teacher, tmp_path, include_web=False)
    payload = {
        "content": {
            "headline": "主页",
            "tagline": "副标题",
            "intro": "介绍。",
            "research_areas": [],
            "selected_works": [],
            "web_highlights": [],
            "student_message": "",
        },
        # 模拟旧缓存：stats 被网络检索统计覆盖。
        "stats": {"evidence": 1},
        "web": {"enabled": False, "evidence": [], "stats": {}},
    }

    text = render_homepage(teacher, materials, payload)

    assert "2023–2025" in text
    assert ">42<" in text
    assert ">5<" in text


def test_cached_homepage_stats_are_repaired(tmp_path):
    teacher = "李老师"
    data_root = _seed_workspace(tmp_path, teacher)
    materials = collect_materials(teacher, tmp_path, include_web=False)
    _write_json(
        data_root / HOMEPAGE_CONTENT_FILENAME,
        {
            "schema_version": SCHEMA_VERSION,
            "teacher": teacher,
            "language": "Chinese",
            "material_hash": materials["material_hash"],
            "content": {"headline": "旧缓存"},
            # 旧版本把网络检索统计写进了 stats。
            "stats": {"evidence": 1, "queries": 3},
            "web": {"enabled": False, "evidence": [], "stats": {}},
        },
    )

    payload, _ = generate_homepage_content(
        teacher,
        tmp_path,
        refresh=False,
        include_web=False,
        use_llm=False,
    )

    assert payload["content"]["headline"] == "旧缓存"
    assert payload["stats"]["year_min"] == 2023
    assert payload["stats"]["year_max"] == 2025
    assert payload["stats"]["citation_sum"] == 42
    assert payload["stats"]["h_index"] == 5


def test_collect_papers_recovers_placeholder_year_from_venue():
    papers = _collect_papers(
        {},
        {
            "papers": [
                {
                    "title": "Conference paper",
                    "year": 1970,
                    "venue": "APS March Meeting Abstracts 2021, B31. 002, 2021",
                }
            ]
        },
    )

    assert papers[0]["year"] == 2021


def test_report_markdown_is_rendered_safely_with_footnotes():
    rendered = _report_markdown_to_html(
        "# 报告标题\n\n"
        "乔宏教授研究量子声学[^1]。<script>alert(1)</script>\n\n"
        "## 参考文献\n\n"
        "[^1]: **Paper title** (Science, 2024). "
        "[DOI](https://doi.org/10.1234/example)\n\n"
        "- [Public item](https://example.org/item)\n"
    )

    assert "<h3>报告标题</h3>" in rendered
    assert "<h4>参考文献</h4>" in rendered
    assert '<sup class="fn"><a href="#fn-1">1</a></sup>' in rendered
    assert '<li id="fn-1">' in rendered
    assert "<strong>Paper title</strong>" in rendered
    assert (
        '<a href="https://doi.org/10.1234/example" target="_blank" '
        'rel="noopener noreferrer">DOI</a>'
    ) in rendered
    assert '<a href="https://example.org/item"' in rendered
    assert "<li><a href=" in rendered
    # 教师提交内容中的 HTML 必须被转义
    assert "<script" not in rendered
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in rendered


def test_paper_table_renders_all_papers_by_default():
    papers = [
        {
            "title": f"Topological quantum transport in device {index}",
            "year": 2020,
            "venue": "Venue",
        }
        for index in range(70)
    ]

    text = _paper_table(papers)

    assert "Topological quantum transport in device 0" in text
    assert "Topological quantum transport in device 69" in text
    assert text.count("<tr>") == 71  # 70 行论文 + 1 行表头


def test_build_homepage_fallback_is_unofficial_and_self_contained(tmp_path):
    teacher = "李老师"
    _seed_workspace(tmp_path, teacher)

    path = build_homepage(
        teacher,
        workspace_root=tmp_path,
        refresh=True,
        include_web=False,
        use_llm=False,
    )

    assert path == tmp_path / "output" / f"{teacher}{HOMEPAGE_SUFFIX}"
    assert path.is_file()
    text = path.read_text(encoding="utf-8")

    assert teacher in text
    assert "非官方" in text
    assert "未经教师本人确认" in text
    assert "拓扑物态与量子输运" in text
    assert "Paper Two" in text
    assert "Topological Edge States in Quantum Wells" in text
    assert "核心研究贡献" in text
    assert "领域前沿与热点问题" in text
    assert "教授寄语" in text
    # 用户/论文内容必须转义
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in text
    # 自包含：不加载外部脚本 / 样式
    assert "<script" not in text
    assert "<link" not in text
    assert "https://cdn" not in text
    # 官方报告以独立区块嵌入主页；AI 叙述本身不读取报告内容
    assert 'id="report"' in text
    assert "REPORT_ONLY_TEXT_SHOULD_NOT_APPEAR" in text
    # 生成内容缓存
    assert (tmp_path / "data" / teacher / HOMEPAGE_CONTENT_FILENAME).is_file()


def test_build_homepage_validates_ai_output_and_web_urls(tmp_path):
    teacher = "李老师"
    _seed_workspace(tmp_path, teacher)
    materials = collect_materials(teacher, tmp_path, include_web=False)
    materials["web"] = {
        "enabled": True,
        "evidence": [
            {
                "kind": "web",
                "source": "Public",
                "title": "Public item",
                "url": "https://example.org/public-item",
                "snippet": "Public summary.",
            }
        ],
        "stats": {"evidence": 1},
        "author": None,
    }

    payload = {
        "headline": "AI 生成的主页",
        "tagline": "AI 生成的副标题",
        "affiliation": "北京大学",
        "intro": "第一段介绍。\n\n第二段介绍。",
        "core_contributions": "围绕拓扑输运开展了一系列测量。",
        "research_areas": [
            {"name": "拓扑物态", "description": "研究拓扑材料。"}
        ],
        "field_frontiers": [
            {"topic": "拓扑边缘态", "description": "边缘态输运仍是活跃方向。"}
        ],
        "selected_works": [
            {"title": "Paper Two", "reason": "代表作。"},
            {"title": "Invented Paper", "reason": "不应出现。"},
        ],
        "web_highlights": [
            {
                "title": "Public item",
                "summary": "来自公开证据。",
                "url": "https://example.org/public-item",
            },
            {
                "title": "Invented item",
                "summary": "不应出现。",
                "url": "https://example.org/invented",
            },
        ],
        "student_message": "欢迎对量子物态感兴趣的同学。",
    }

    def fake_llm(_inputs):
        return json.dumps(payload, ensure_ascii=False)

    result, _ = generate_homepage_content(
        teacher,
        tmp_path,
        refresh=True,
        materials=materials,
        llm=RunnableLambda(fake_llm),
        language="Chinese",
        use_llm=True,
    )

    assert result["source"] == "llm"
    content = result["content"]
    assert content["headline"] == "AI 生成的主页"
    assert content["core_contributions"] == "围绕拓扑输运开展了一系列测量。"
    assert content["field_frontiers"] == [
        {"topic": "拓扑边缘态", "description": "边缘态输运仍是活跃方向。"}
    ]
    selected_titles = [work["title"] for work in content["selected_works"]]
    assert "Paper Two" in selected_titles
    assert any(
        title.startswith("Topological Edge States") for title in selected_titles
    )
    assert "Invented Paper" not in selected_titles
    assert [item["url"] for item in content["web_highlights"]] == [
        "https://example.org/public-item"
    ]
    assert "Invented" not in json.dumps(content, ensure_ascii=False)


def test_validate_content_strips_material_meta_commentary(tmp_path):
    teacher = "李老师"
    _seed_workspace(tmp_path, teacher)
    materials = collect_materials(teacher, tmp_path, include_web=False)

    content = _validate_content(
        {
            "headline": "研究主页",
            "tagline": "拓扑物态",
            "affiliation": "北京大学",
            "intro": (
                "李老师研究拓扑物态与量子输运。"
                "这是一份依据所提供资料整理的非官方学术介绍。"
            ),
            "core_contributions": (
                "相关工作测量了边缘态输运。"
                "仅凭所列元数据，不能进一步断言各项研究的具体结论。"
            ),
            "research_areas": [
                {
                    "name": "拓扑物态",
                    "description": "所列论文涉及边缘态输运。",
                }
            ],
            "field_frontiers": [],
            "selected_works": [
                {
                    "title": "Paper Two",
                    "reason": "所提供资料标为代表性作品；未提供发表信息。",
                }
            ],
            "web_highlights": [],
            "student_message": "",
        },
        materials,
        "Chinese",
    )

    assert "李老师研究拓扑物态与量子输运" in content["intro"]
    assert "所提供" not in content["intro"]
    assert "相关工作测量了边缘态输运" in content["core_contributions"]
    assert "所列元数据" not in content["core_contributions"]
    paper_two = next(
        work for work in content["selected_works"] if work["title"] == "Paper Two"
    )
    assert "所提供" not in paper_two["reason"]
    assert "PRL" in paper_two["reason"]


def test_homepage_content_cache_avoids_repeated_model_calls(tmp_path):
    teacher = "李老师"
    _seed_workspace(tmp_path, teacher)
    calls = {"count": 0}

    def fake_llm(_inputs):
        calls["count"] += 1
        return json.dumps(
            {
                "headline": "缓存主页",
                "tagline": "副标题",
                "affiliation": "北京大学",
                "intro": "介绍。",
                "research_areas": [],
                "selected_works": [],
                "web_highlights": [],
                "student_message": "",
            },
            ensure_ascii=False,
        )

    llm = RunnableLambda(fake_llm)
    build_homepage(
        teacher,
        workspace_root=tmp_path,
        refresh=True,
        include_web=False,
        llm=llm,
    )
    build_homepage(
        teacher,
        workspace_root=tmp_path,
        refresh=False,
        include_web=False,
        llm=llm,
    )

    assert calls["count"] == 1
