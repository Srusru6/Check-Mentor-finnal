"""论文弱标题修复测试（不联网）。"""
import json
from pathlib import Path

from core.title_repair import (
    extract_title_from_markdown,
    is_weak_title,
    normalize_title_text,
    repair_metadata_titles,
    repair_submission_snapshot_titles,
)


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def test_is_weak_title_detects_identifiers_and_journals():
    for value in (
        "",
        "10.1103/PhysRevLett.134.110801",
        "s41467 025 56454 0",
        "PhysRevLett.134.210601",
        "2025i_Phys. Rev. B 112, L140301-Mazhuocheng",
        "2309.08633",
        "Article",
        "Nature Communications",
        "Physical Review Letters",
        "Science Journals — AAAS",
        "Nat. Mater.-s41563-026-02750-z",
    ):
        assert is_weak_title(value), value

    assert normalize_title_text("我写的公众号文章：引力的本质") == "引力的本质"

    for value in (
        "Quantum random access memory with transmon-controlled phonon routing",
        "Stable time rondeau crystals in dissipative many-body systems",
        "拓扑物态中的量子输运",
    ):
        assert not is_weak_title(value), value


def test_extract_title_skips_front_matter_and_journal_headers():
    text = """# 2015c_PhysReports_Review

## Research group context
阿秒物理、EUV光辐照下的材料损伤动力学。

**Submitted by:** 彭良友 — 现代光学研究所

---

week ending 9 OCTOBER 2015
P H Y S I C A L R E V I E W L E T T E R S
PRL 115, 153002 (2015)

# Virtual Sequential Picture for Nonsequential Two-Photon Double Ionization of Helium

Wei-Chao Jiang, Jun-Yi Shan, Qihuang Gong, and Liang-You Peng
"""
    assert (
        extract_title_from_markdown(text)
        == "Virtual Sequential Picture for Nonsequential Two-Photon Double Ionization of Helium"
    )


def test_extract_title_handles_bold_title_after_submission_block():
    text = """# 10_1103_PhysRevX_14_041030

## Research group context
课题组介绍。

**Submitted by:** 乔宏 — 量子科技学院

---

**Modular quantum processor with an all-to-all reconfigurable router**

Xuntao Wu, Haoxiong Yan, Gustav Andersson, and Andrew N. Cleland
"""
    assert (
        extract_title_from_markdown(text)
        == "Modular quantum processor with an all-to-all reconfigurable router"
    )


def test_repair_metadata_titles_updates_metadata_cache_and_log(tmp_path, monkeypatch):
    teacher = "测试老师"
    root = tmp_path
    data_root = root / "data" / teacher
    md_dir = data_root / "main"
    md_dir.mkdir(parents=True)
    (md_dir / "paper.md").write_text(
        """# 10.1103/abc123

## Research group context
介绍。

**Submitted by:** 测试老师

---

# Real Paper Title from the Article

Authors
""",
        encoding="utf-8",
    )
    _write_json(
        data_root / "metadata_items.json",
        {
            "paper.md": {
                "title": "10.1103/abc123",
                "doi": "10.1103/abc123",
                "venue": "PRL",
                "publish_date": "2025",
            }
        },
    )
    _write_json(
        data_root / "publication_catalog.json",
        {
            "teacher": teacher,
            "papers": [
                {
                    "title": "10.1103/abc123",
                    "doi": "10.1103/abc123",
                    "year": 2025,
                    "venue": "PRL",
                }
            ],
        },
    )
    cache_dir = tmp_path / "cache"
    log_dir = tmp_path / "log"
    cache_dir.mkdir()
    log_dir.mkdir()
    _write_json(
        cache_dir / f"{teacher}_contribution_analysis_cache.json",
        {
            "p1": {
                "paper_id": "p1",
                "title": "10.1103/abc123",
                "doi": "10.1103/abc123",
                "research_area": "Test",
            }
        },
    )
    _write_json(
        log_dir / f"{teacher}_field_problems_output.json",
        {
            "summary": "x",
            "hot_topics": [
                {
                    "topic_name": "T",
                    "challenge": "C",
                    "related_papers": ["10.1103/abc123"],
                }
            ],
        },
    )
    monkeypatch.setattr("core.title_repair.config.CACHE_DIR", cache_dir)
    monkeypatch.setattr("core.title_repair.config.BASE_DIR", tmp_path)
    monkeypatch.setattr("core.title_repair.config.CHECK_MENTOR_OFFLINE", True)
    monkeypatch.chdir(tmp_path)

    result = repair_metadata_titles(data_root, use_network=False)

    assert result["changed"] == 1
    metadata = json.loads((data_root / "metadata_items.json").read_text(encoding="utf-8"))
    assert metadata["paper.md"]["title"] == "Real Paper Title from the Article"
    catalog = json.loads(
        (data_root / "publication_catalog.json").read_text(encoding="utf-8")
    )
    assert catalog["papers"][0]["title"] == "Real Paper Title from the Article"
    cache = json.loads(
        (cache_dir / f"{teacher}_contribution_analysis_cache.json").read_text(
            encoding="utf-8"
        )
    )
    assert cache["p1"]["title"] == "Real Paper Title from the Article"
    log = json.loads(
        (log_dir / f"{teacher}_field_problems_output.json").read_text(encoding="utf-8")
    )
    assert log["hot_topics"][0]["related_papers"] == [
        "Real Paper Title from the Article"
    ]


def test_repair_submission_snapshot_titles_uses_doi_metadata(tmp_path):
    data_root = tmp_path / "data" / "测试老师"
    _write_json(
        data_root / "metadata_items.json",
        {
            "10_1126_science_adg8715.md": {
                "title": "Developing a platform for linear mechanical quantum computing",
                "doi": "10.1126/science.adg8715",
            }
        },
    )
    _write_json(
        data_root / "submission_snapshot.json",
        {
            "teacher": "测试老师",
            "publications": [
                {
                    "title": "science.adg8715",
                    "doi": "10.1126/science.adg8715",
                }
            ],
        },
    )

    changed = repair_submission_snapshot_titles(data_root)

    assert changed == 1
    snapshot = json.loads(
        (data_root / "submission_snapshot.json").read_text(encoding="utf-8")
    )
    assert snapshot["publications"][0]["title"] == (
        "Developing a platform for linear mechanical quantum computing"
    )


def test_repair_submission_snapshot_titles_uses_pdf_source(tmp_path):
    data_root = tmp_path / "data" / "测试老师"
    _write_json(
        data_root / "metadata_items.json",
        {
            "10_1000_example.md": {
                "title": "Real Title from Crossref",
                "doi": "10.1000/example",
            }
        },
    )
    _write_json(
        data_root / "ingestion_manifest.json",
        {
            "papers": [
                {
                    "stem": "10_1000_example",
                    "source": "/tmp/upload/papers/01-paper85.pdf",
                }
            ]
        },
    )
    _write_json(
        data_root / "submission_snapshot.json",
        {
            "teacher": "测试老师",
            "publications": [
                {"title": "paper85", "pdf": "papers/01-paper85.pdf"}
            ],
        },
    )

    changed = repair_submission_snapshot_titles(data_root)

    assert changed == 1
    snapshot = json.loads(
        (data_root / "submission_snapshot.json").read_text(encoding="utf-8")
    )
    pub = snapshot["publications"][0]
    assert pub["title"] == "Real Title from Crossref"
    assert pub["doi"] == "10.1000/example"
