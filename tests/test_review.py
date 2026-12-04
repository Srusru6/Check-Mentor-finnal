"""提交快照与审核对比逻辑测试；不调用模型。"""
import json
from pathlib import Path

from core.ingestion import extract_submission_snapshot
from core.review import (
    _matched_keywords,
    _requirement_check,
    build_review,
    normalize_doi,
    normalize_text,
)


def _write_submission(root: Path) -> None:
    (root / "submission.json").write_text(
        json.dumps(
            {
                "teacher": {"name": "陈老师", "institute": "物理系"},
                "sections": [
                    {"title": "研究方向", "content": "研究拓扑量子物态与量子输运。"}
                ],
                "requirements": "希望本科生参与低温输运实验。",
                "publications": [
                    {
                        "title": "Quantum Transport in Topological Devices",
                        "doi": "10.1234/transport",
                        "importance": "本组核心工作",
                        "venue": "Nature Physics",
                        "publish_date": "2025",
                    },
                    {
                        "title": "A Paper Never Mentioned",
                        "doi": "10.1234/missing",
                        "notes": "补充论文",
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def _seed_workspace(root: Path, teacher: str = "陈老师") -> None:
    data_root = root / "data" / teacher
    data_root.mkdir(parents=True, exist_ok=True)
    _write_submission(data_root)
    snapshot = extract_submission_snapshot(data_root)
    (data_root / "submission_snapshot.json").write_text(
        json.dumps(snapshot, ensure_ascii=False), encoding="utf-8"
    )
    (data_root / "teacher_requirements.md").write_text(
        str(snapshot["requirements"]), encoding="utf-8"
    )
    output = root / "output"
    output.mkdir(parents=True, exist_ok=True)
    (output / f"{teacher}_final_report.md").write_text(
        "# 陈老师学术画像报告\n\n"
        "## 研究方向\n\n聚焦拓扑量子物态，介绍量子输运相关工作。\n\n"
        "## 本科生项目\n\n欢迎参与低温输运实验。\n\n"
        "## 参考文献\n\n"
        "- [Quantum Transport in Topological Devices](https://doi.org/10.1234/transport)\n\n"
        "其他引用：[External](https://doi.org/10.9999/external)\n",
        encoding="utf-8",
    )


def test_snapshot_captures_profile_requirements_and_importance(tmp_path):
    _write_submission(tmp_path)
    snapshot = extract_submission_snapshot(tmp_path)

    assert snapshot["teacher"] == "陈老师"
    assert snapshot["institute"] == "物理系"
    assert "拓扑量子物态" in snapshot["profile"]
    assert "本科生参与低温输运" in snapshot["requirements"]
    assert len(snapshot["publications"]) == 2
    assert snapshot["publications"][0]["importance"] == "本组核心工作"
    assert "submission.json" in snapshot["files"]
    # 快照不应包含 ZIP 临时目录等绝对路径
    assert all(not Path(item).is_absolute() for item in snapshot["files"])


def test_build_review_reports_coverage_and_extras(tmp_path):
    _seed_workspace(tmp_path)
    review = build_review("陈老师", tmp_path)

    assert review["submission"]["available"] is True
    assert review["report"]["exists"] is True
    stats = review["stats"]
    assert stats["submitted_publications"] == 2
    assert stats["covered_publications"] == 1
    assert stats["requirement_lines"] >= 1
    assert stats["requirement_coverage"] is not None

    covered = [pub for pub in review["checks"]["publications"] if pub["covered"]]
    missing = review["checks"]["missing_publications"]
    assert covered[0]["match"] == "DOI"
    assert len(missing) == 1
    assert missing[0]["doi"] == "10.1234/missing"

    # 要求条目应包含教师原始文本
    texts = " ".join(item["text"] for item in review["checks"]["requirements"])
    assert "低温输运" in texts

    extras = review["checks"]["extra_dois"]
    assert any(item["doi"] == "10.9999/external" for item in extras)


def test_review_separates_teacher_content_from_submission_template(tmp_path):
    teacher = "王老师"
    data_root = tmp_path / "data" / teacher
    data_root.mkdir(parents=True)
    document = (
        "# 王教授「学术码头」导师学术画像——提交材料\n\n"
        "> **使用说明**：本文档供提交时直接复制使用。\n\n"
        "### 个人简介（供「简介」栏填写）\n\n"
        "王老师研究量子材料与拓扑物态。\n\n"
        "### 研究方向简介（供「研究方向」栏填写）\n\n"
        "课题组聚焦拓扑量子物态与量子输运。\n\n"
        "## 二、代表性论文（1 篇）\n\n"
        "| # | 标题 |\n| --- | --- |\n| 1 | Paper Title Must Not Appear |\n\n"
        "## 三、导师寄语\n\n"
        "欢迎对拓扑物态感兴趣的同学加入课题组！\n"
    )
    (data_root / "submission_snapshot.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "captured_at": "2026-12-04T00:00:00+00:00",
                "source": "submission.zip",
                "teacher": teacher,
                "institute": "物理学院",
                "requirements": document,
                "profile": document,
                "publications": [],
                "files": [],
                "notes": "",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    review = build_review(teacher, tmp_path)
    submission = review["submission"]

    assert "王老师研究量子材料" in submission["profile"]
    assert "聚焦拓扑量子物态" in submission["profile"]
    assert "使用说明" not in submission["profile"]
    assert "Paper Title Must Not Appear" not in submission["profile"]
    assert "欢迎对拓扑物态感兴趣" in submission["teacher_message"]
    assert "聚焦拓扑量子物态" in submission["requirements_text"]
    assert "使用说明" not in submission["requirements"]
    assert "Paper Title Must Not Appear" not in submission["requirements"]


def test_build_review_falls_back_to_metadata_without_snapshot(tmp_path):
    data_root = tmp_path / "data" / "历史老师"
    data_root.mkdir(parents=True)
    (data_root / "metadata_items.json").write_text(
        json.dumps(
            {
                "p1.md": {
                    "title": "Historic Paper",
                    "doi": "10.5555/historic",
                    "venue": "PRL",
                    "publish_date": "2024",
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (data_root / "teacher_requirements.md").write_text(
        "研究方向为量子磁性。", encoding="utf-8"
    )
    output = tmp_path / "output"
    output.mkdir()
    (output / "历史老师_final_report.md").write_text(
        "# 报告\n\n## 方向\n\n量子磁性。\n", encoding="utf-8"
    )

    review = build_review("历史老师", tmp_path)
    assert review["submission"]["available"] is False
    assert review["submission"]["origin"] == "workspace"
    assert review["stats"]["submitted_publications"] == 1
    assert review["submission"]["publications"][0]["title"] == "Historic Paper"
    assert "历史运行" in review["submission"]["source"]


def test_build_review_handles_missing_report(tmp_path):
    data_root = tmp_path / "data" / "无报告老师"
    data_root.mkdir(parents=True)
    (data_root / "teacher_requirements.md").write_text(
        "研究二维材料。", encoding="utf-8"
    )
    review = build_review("无报告老师", tmp_path)
    assert review["report"]["exists"] is False
    assert review["can_regenerate"] is True
    assert review["stats"]["publication_coverage"] is None
    assert review["checks"]["extra_dois"] == []


def test_normalize_doi_variants():
    assert normalize_doi("https://doi.org/10.1234/ABC.") == "10.1234/abc"
    assert normalize_doi("doi: 10.1234/x") == "10.1234/x"


# ---------------------------------------------------------------------------
# “命中关键词”应展示按原文顺序合并后的可读短语
# ---------------------------------------------------------------------------


def test_matched_keywords_merge_cjk_fragments_in_source_order():
    text = "挖掘标准模型的涵义，探索未来基础物理研究方向"
    report_norm = normalize_text(
        "报告提到挖掘标准模型的涵义，以及未来基础物理研究方向。"
    )
    terms = _matched_keywords(text, report_norm)
    assert terms == ["挖掘标准模型的涵义", "未来基础物理研究方向"]
    # 不应再出现 4 字滑窗碎片
    assert "准模型的" not in terms
    assert "型的涵义" not in terms
    assert "掘标准模" not in terms


def test_matched_keywords_ignore_urls_and_keep_unicode_words():
    report_norm = normalize_text("研究 moiré WSe₂ 超导")
    terms = _matched_keywords(
        "参考 https://example.com 的 moiré WSe₂ 超导", report_norm
    )
    assert "https" not in terms
    assert "moiré" in terms
    assert "WSe₂" in terms


def test_requirement_check_returns_readable_keywords():
    text = "挖掘标准模型的涵义"
    result = _requirement_check(text, normalize_text(text))
    assert result["covered"] is True
    assert result["matched_terms"] == [text]
