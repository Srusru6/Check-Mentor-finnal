"""可视化 Dashboard 的数据收集与 HTML 生成测试（不联网）。"""
import json
from pathlib import Path
from urllib.parse import quote

from core.dashboard import build_dashboard


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _seed_workspace(root: Path, teacher: str) -> None:
    data_root = root / "data" / teacher
    _write_json(
        data_root / "metadata_items.json",
        {
            "p1.md": {
                "title": "Paper One <script>alert(1)</script>",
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
        "课题组聚焦拓扑物态与量子输运。招收有好奇心的本科生。", encoding="utf-8"
    )

    log_root = root / "log"
    _write_json(
        log_root / f"{teacher}_contribution_output.json",
        {
            "research_directions": ["拓扑物态：研究拓扑绝缘体与量子输运。"],
            "contribution_summary": "在拓扑材料方向形成系统贡献。",
            "analyzed_papers": [],
        },
    )
    _write_json(
        log_root / f"{teacher}_field_problems_output.json",
        {
            "summary": "领域热点集中在拓扑相变。",
            "hot_topics": [
                {
                    "topic_name": "拓扑相变与输运",
                    "challenge": "厘清拓扑相变与输运性质的联系。",
                    "related_papers": ["Paper One <script>alert(1)</script>"],
                }
            ],
            "rated_papers": [
                {
                    "title": "Paper One <script>alert(1)</script>",
                    "significance_score": 0.9,
                    "novelty_score": 0.8,
                    "clarity_score": 0.7,
                    "potential_score": 0.85,
                    "weighted_score": 0.86,
                    "doi": "10.1234/p1",
                }
            ],
        },
    )
    _write_json(
        log_root / f"{teacher}_undergrad_projects_output.json",
        {
            "summary": "适合本科生的数据分析和模拟课题。",
            "project_ideas": [
                {"title": "Paper Two", "idea": "复现论文中的数值模拟 <b>并分析结果</b>。"}
            ],
            "rated_papers": [
                {"title": "Paper Two", "score": 0.82, "justification": "难度适中。"}
            ],
        },
    )
    report = root / "output" / f"{teacher}_final_report.md"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text("# 报告\n", encoding="utf-8")


def test_build_dashboard_renders_all_sections(tmp_path):
    teacher = "李老师"
    _seed_workspace(tmp_path, teacher)

    path = build_dashboard(teacher, workspace_root=tmp_path)

    assert path == tmp_path / "output" / f"{teacher}_dashboard.html"
    text = path.read_text(encoding="utf-8")

    # 关键内容
    assert "李老师" in text
    assert "拓扑物态" in text
    assert "拓扑相变与输运" in text
    assert "2023" in text and "2025" in text
    assert "10.1234/p1" in text
    assert quote(f"{teacher}_final_report.md") in text
    assert "查看完整报告" in text
    # 本研项目推荐已彻底移除，即使磁盘上仍有旧日志也不展示
    assert "本科生项目建议" not in text
    assert "复现论文中的数值模拟" not in text

    # 自包含：不加载外部脚本 / CDN
    assert "<script" not in text
    assert "https://cdn" not in text
    assert "<link" not in text

    # 用户/论文内容必须转义
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in text


def test_build_dashboard_handles_missing_analysis(tmp_path):
    path = build_dashboard("空老师", workspace_root=tmp_path)

    text = path.read_text(encoding="utf-8")
    assert path.exists()
    assert "尚未生成研究方向" in text
    assert "暂无论文数据" in text
    assert "本页面为静态文件" in text


def test_dashboard_uses_translated_narrative_fields(tmp_path):
    teacher = "李老师"
    _seed_workspace(tmp_path, teacher)
    _write_json(
        tmp_path / "data" / teacher / "dashboard_i18n.json",
        {
            "language": "Chinese",
            "content": {
                "research_directions": ["拓扑物态：翻译后的方向。"],
                "contribution_summary": "翻译后的贡献总结。",
                "field_summary": "翻译后的领域总结。",
                "hot_topics": [
                    {"topic_name": "翻译后的热点", "challenge": "翻译后的挑战"}
                ],
                "project_summary": "翻译后的项目总结。",
                "project_ideas": [
                    {"title": "Paper Two", "idea": "翻译后的项目说明。"}
                ],
                "rated_undergrad": [
                    {"title": "Paper Two", "justification": "翻译后的理由。"}
                ],
            },
        },
    )

    path = build_dashboard(teacher, workspace_root=tmp_path)
    text = path.read_text(encoding="utf-8")

    assert "翻译后的方向" in text
    assert "翻译后的贡献总结" in text
    assert "翻译后的领域总结" in text
    assert "翻译后的热点" in text
    assert "翻译后的挑战" in text
    # 旧翻译文件中的项目字段不会再被渲染
    assert "翻译后的项目总结" not in text
    assert "翻译后的项目说明" not in text
    # 论文标题保持原文，不应被翻译文件覆盖
    assert "Paper Two" in text
    assert "拓扑物态：研究拓扑绝缘体与量子输运。" not in text


def test_build_dashboard_custom_output_path(tmp_path):
    _seed_workspace(tmp_path, "王老师")
    target = tmp_path / "custom" / "report.html"

    path = build_dashboard("王老师", workspace_root=tmp_path, output_path=target)

    assert path == target
    assert target.exists()
