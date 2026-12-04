"""公开论文补充与审核标记测试（不联网、不调用模型）。"""
import json
from pathlib import Path

import pytest

from core.ingestion import (
    IngestionPipeline,
    IngestedPaper,
    PaperMetadataInfo,
    SourcePaper,
)
from core.review import build_review, load_submission
from core.supplement import (
    apply_supplement_marks,
    load_supplement_manifest,
    supplement_main_papers,
    usable_main_paper_count,
)


@pytest.fixture(autouse=True)
def _allow_supplement(monkeypatch):
    monkeypatch.setenv("CHECK_MENTOR_OFFLINE", "0")
    monkeypatch.setattr("core.supplement.config.SUPPLEMENT_ENABLED", True)


class FakePipeline:
    """只模拟入库结果，不访问网络或 PDF 解析。"""

    def __init__(self, data_root: Path):
        self.data_root = data_root
        self.seen_sources = []

    def ingest_supplement_sources(self, sources, *, limit=20):
        self.seen_sources.extend(sources)
        added = []
        for index, source in enumerate(sources[:limit], 1):
            hint = source.metadata_hint
            stem = f"supp_{index}"
            md_file = self.data_root / "main" / f"{stem}.md"
            md_file.parent.mkdir(parents=True, exist_ok=True)
            md_file.write_text(f"# {hint['title']}\n\nAbstract.", encoding="utf-8")
            metadata = {
                "title": hint["title"],
                "doi": hint.get("doi") or "",
                "authors": hint.get("authors") or ["李老师"],
                "publish_date": hint.get("publish_date") or "",
                "venue": hint.get("venue") or "",
                "is_core_journal": True,
                "role": "main",
                "supplemented": True,
                "supplement_source": hint.get("supplement_source") or "openalex",
                "supplement_status": "abstract",
                "supplement_note": hint.get("supplement_note") or "",
            }
            added.append(
                {
                    "stem": stem,
                    "role": "main",
                    "title": hint["title"],
                    "doi": hint.get("doi") or "",
                    "publish_date": hint.get("publish_date") or "",
                    "venue": hint.get("venue") or "",
                    "authors": hint.get("authors") or ["李老师"],
                    "converter": "inline",
                    "content_hash": f"hash{index}",
                    "source": "public abstract",
                    "md_path": str(md_file),
                    "supplemented": True,
                    "supplement_source": hint.get("supplement_source") or "openalex",
                    "supplement_status": "abstract",
                    "supplement_note": hint.get("supplement_note") or "",
                    "supplement_added_at": "2026-01-01T00:00:00+00:00",
                    "metadata": metadata,
                }
            )
        return added


def _catalog() -> dict:
    return {
        "teacher": "李老师",
        "author_confidence": "high",
        "stats": {"author_matched": True},
        "papers": [
            {
                "title": "Existing Paper",
                "doi": "10.1000/existing",
                "year": 2025,
                "venue": "PRL",
                "authors": ["李老师"],
                "sources": ["submission"],
            },
            {
                "title": "Newest Public Paper",
                "doi": "10.1000/newest",
                "year": 2026,
                "venue": "Nature",
                "authors": ["李老师"],
                "sources": ["bohrium"],
            },
            {
                "title": "Second Newest Public Paper",
                "doi": "10.1000/second",
                "year": 2025,
                "venue": "Science",
                "authors": ["李老师"],
                "sources": ["openalex"],
            },
            {
                "title": "Older Public Paper",
                "doi": "10.1000/older",
                "year": 2020,
                "venue": "PRD",
                "authors": ["李老师"],
                "sources": ["openalex"],
            },
        ],
    }


def _main_papers() -> list[dict]:
    return [
        {
            "id": "existing-id",
            "title": "Existing Paper",
            "authors": ["李老师"],
            "md_filename": "data/李老师/main/existing.md",
            "metadata": {
                "title": "Existing Paper",
                "doi": "10.1000/existing",
                "publish_date": "2025",
            },
        }
    ]


def test_supplement_selects_latest_uncatalogued_papers(tmp_path):
    data_root = tmp_path / "data" / "李老师"
    data_root.mkdir(parents=True)
    (data_root / "metadata_items.json").write_text(
        json.dumps(
            {
                "existing.md": {
                    "title": "Existing Paper",
                    "doi": "10.1000/existing",
                    "publish_date": "2025",
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    pipeline = FakePipeline(data_root)

    added = supplement_main_papers(
        "李老师",
        data_root,
        _main_papers(),
        _catalog(),
        target=3,
        max_attempts=10,
        pipeline=pipeline,
    )

    assert [item["title"] for item in added] == [
        "Newest Public Paper",
        "Second Newest Public Paper",
    ]
    assert all(item["supplemented"] for item in added)
    assert [s.metadata_hint["supplement_source"] for s in pipeline.seen_sources] == [
        "bohrium",
        "openalex",
        "openalex",
    ]
    manifest = load_supplement_manifest(data_root)
    assert manifest["target"] == 3
    assert len(manifest["papers"]) == 2

    reloaded = _main_papers() + [
        {**item, "md_filename": item["md_filename"]} for item in added
    ]
    apply_supplement_marks(reloaded, data_root)
    assert reloaded[1]["supplemented"] is True
    assert reloaded[1]["supplement_source"] == "bohrium"

    submission = load_submission("李老师", tmp_path)
    assert len(submission["publications"]) == 1
    assert len(submission["supplemented_publications"]) == 2
    assert submission["supplement_target"] == 3


def test_usable_main_count_ignores_placeholder_markdown(tmp_path):
    short = tmp_path / "short.md"
    short.write_text("# 我写的公众号文章\n\nSource URL: https://example.org", encoding="utf-8")
    long = tmp_path / "long.md"
    long.write_text("# Paper\n\n" + "Research text. " * 100, encoding="utf-8")
    missing = tmp_path / "missing.md"

    papers = [
        {"md_filename": str(short)},
        {"md_filename": str(long)},
        {"md_filename": str(missing)},
    ]

    assert usable_main_paper_count(papers) == 2


def test_ensure_local_pdf_uses_abstract_without_inline_text(tmp_path, monkeypatch):
    monkeypatch.setattr("core.ingestion.fetch_paper_pdf", lambda **kwargs: None)
    monkeypatch.setattr(
        "core.ingestion.fetch_paper_abstract",
        lambda **kwargs: "A public abstract for the supplement.",
    )
    pipeline = IngestionPipeline(
        "测试老师", workspace_root=tmp_path, data_root=tmp_path / "data" / "测试老师"
    )
    source = SourcePaper(
        path=None,
        role="main",
        metadata_hint={"title": "Abstract Only", "doi": "10.1234/abstract"},
    )

    updated = pipeline._ensure_local_pdf(source)

    assert updated.inline_text
    assert "A public abstract for the supplement." in updated.inline_text


def test_ingestion_pipeline_writes_supplement_mark(tmp_path, monkeypatch):
    monkeypatch.setenv("CHECK_MENTOR_OFFLINE", "1")
    data_root = tmp_path / "data" / "测试老师"
    pipeline = IngestionPipeline(
        "测试老师", workspace_root=tmp_path, data_root=data_root
    )
    source = SourcePaper(
        path=None,
        role="main",
        inline_text=(
            "# Public Abstract Paper\n\n"
            "This is a sufficiently long public abstract used for supplement "
            "testing. It describes the research problem, method, and result."
        ),
        metadata_hint={
            "title": "Public Abstract Paper",
            "doi": "10.1234/supplement",
            "authors": ["测试老师"],
            "publish_date": "2026",
            "venue": "Nature",
            "is_core_journal": True,
            "supplement_source": "openalex",
            "supplement_note": "自动补充",
        },
    )

    added = pipeline.ingest_supplement_sources([source], limit=1)

    assert len(added) == 1
    record = added[0]
    assert record["supplemented"] is True
    assert record["supplement_status"] == "abstract"
    assert Path(record["md_path"]).is_file()
    metadata = json.loads(
        (data_root / "metadata_items.json").read_text(encoding="utf-8")
    )
    stored = metadata[Path(record["md_path"]).name]
    assert stored["supplemented"] is True
    assert stored["supplement_source"] == "openalex"
    manifest = json.loads(
        (data_root / "ingestion_manifest.json").read_text(encoding="utf-8")
    )
    assert manifest["supplemented_count"] == 1


def test_reingestion_preserves_supplement_files_and_marks(tmp_path, monkeypatch):
    monkeypatch.setenv("CHECK_MENTOR_OFFLINE", "1")
    data_root = tmp_path / "data" / "测试老师"
    pipeline = IngestionPipeline(
        "测试老师", workspace_root=tmp_path, data_root=data_root
    )
    source = SourcePaper(
        path=None,
        role="main",
        inline_text=(
            "# Supplement Paper\n\nLong enough public abstract text for the "
            "supplement ingestion test. It describes a research result."
        ),
        metadata_hint={
            "title": "Supplement Paper",
            "doi": "10.1234/keep-supplement",
            "authors": ["测试老师"],
            "publish_date": "2026",
            "supplement_source": "openalex",
        },
    )
    added = pipeline.ingest_supplement_sources([source], limit=1)
    supplement_path = Path(added[0]["md_path"])
    assert supplement_path.is_file()

    normal = IngestedPaper(
        stem="normal_paper",
        role="main",
        md_text="# Normal Paper\n\nNormal paper content.",
        metadata=PaperMetadataInfo(
            title="Normal Paper",
            authors=["测试老师"],
            doi="10.1234/normal",
            publish_date="2025",
        ),
        source="inline",
        converter="inline",
        content_hash="normal-hash",
    )
    manifest = pipeline._write_outputs([normal])

    assert supplement_path.is_file()
    assert any(item.get("supplemented") for item in manifest["papers"])
    metadata = json.loads(
        (data_root / "metadata_items.json").read_text(encoding="utf-8")
    )
    assert metadata[supplement_path.name]["supplemented"] is True
    assert "normal_paper.md" in metadata


def test_review_reports_supplemented_papers_separately(tmp_path):
    data_root = tmp_path / "data" / "李老师"
    data_root.mkdir(parents=True)
    (data_root / "metadata_items.json").write_text(
        json.dumps(
            {
                "existing.md": {
                    "title": "Existing Paper",
                    "doi": "10.1000/existing",
                    "publish_date": "2025",
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    pipeline = FakePipeline(data_root)
    supplement_main_papers(
        "李老师",
        data_root,
        _main_papers(),
        _catalog(),
        target=3,
        pipeline=pipeline,
    )
    output = tmp_path / "output"
    output.mkdir(parents=True)
    (output / "李老师_final_report.md").write_text(
        "# 报告\n\n## 研究方向\n\n拓扑物态。\n", encoding="utf-8"
    )

    review = build_review("李老师", tmp_path)

    assert review["stats"]["submitted_publications"] == 1
    assert review["stats"]["supplemented_publications"] == 2
    assert review["stats"]["supplement_target"] == 3
    supplements = review["checks"]["supplemented_publications"]
    assert len(supplements) == 2
    assert all(item["supplemented"] for item in supplements)
    assert all(
        item not in review["checks"]["missing_publications"] for item in supplements
    )
