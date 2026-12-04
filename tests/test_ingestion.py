"""输入适配层与文本工具的纯函数测试（不依赖网络 / LLM）。"""
import json
import zipfile
from pathlib import Path

from core.ingestion import (
    IngestionPipeline,
    PdfDirectoryAdapter,
    ZipAdapter,
    _normalize_publication,
    extract_arxiv_id,
    extract_doi,
    resolve_sources,
    sanitize_stem,
)
from core.text_utils import smart_truncate


class TestIdentifiers:
    def test_extract_doi_strips_trailing_punctuation(self):
        assert extract_doi("See 10.1103/PhysRevLett.123.456.") == "10.1103/PhysRevLett.123.456"
        assert extract_doi("doi: 10.1016/j.physletb.2026.140218)") == "10.1016/j.physletb.2026.140218"

    def test_extract_arxiv_new_and_old(self):
        assert extract_arxiv_id("arXiv:2307.14895v2") == "2307.14895v2"
        assert extract_arxiv_id("arXiv:quant-ph/9604005") == "quant-ph/9604005"

    def test_sanitize_stem_matches_doi_convention(self):
        assert (
            sanitize_stem("10.1016/j.physletb.2026.140218")
            == "10_1016_j_physletb_2026_140218"
        )
        assert sanitize_stem("///", fallback="paper_1") == "paper_1"


class TestResolveSources:
    def test_single_pdf_file(self, tmp_path):
        pdf = tmp_path / "paper.pdf"
        pdf.write_bytes(b"%PDF-1.4 fake")
        sources = resolve_sources(pdf)
        assert len(sources) == 1
        assert sources[0].role == "main"
        assert sources[0].path == pdf

    def test_directory_recognizes_roles(self, tmp_path):
        main = tmp_path / "main"
        cited = tmp_path / "cited"
        main.mkdir()
        cited.mkdir()
        (main / "a.pdf").write_bytes(b"a")
        (cited / "b.pdf").write_bytes(b"b")
        sources = resolve_sources(tmp_path)
        by_name = {s.path.name: s.role for s in sources}
        assert by_name == {"a.pdf": "main", "b.pdf": "cited"}

    def test_manifest_json_with_metadata_hint(self, tmp_path):
        pdf = tmp_path / "a.pdf"
        pdf.write_bytes(b"a")
        manifest = tmp_path / "input.json"
        manifest.write_text(
            json.dumps(
                {
                    "papers": [
                        {
                            "path": "a.pdf",
                            "role": "main",
                            "metadata": {"doi": "10.1/x", "authors": ["A"]},
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        sources = resolve_sources(manifest)
        assert len(sources) == 1
        assert sources[0].role == "main"
        assert sources[0].metadata_hint["doi"] == "10.1/x"

    def test_zip_bundle(self, tmp_path):
        archive = tmp_path / "bundle.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("main/inside.pdf", b"pdf")
        papers = ZipAdapter(workspace_root=tmp_path).discover(archive)
        assert len(papers) == 1
        assert papers[0].role == "main"
        assert papers[0].path.name == "inside.pdf"

    def test_directory_adapter_ignores_empty_dir(self, tmp_path):
        assert PdfDirectoryAdapter().can_handle(tmp_path) is False


class TestIngestionSafety:
    def test_preserves_manual_markdown_unless_force(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CHECK_MENTOR_OFFLINE", "1")
        manual = tmp_path / "data" / "demo" / "main" / "Manual_Paper.md"
        manual.parent.mkdir(parents=True)
        manual.write_text("ORIGINAL", encoding="utf-8")

        source = tmp_path / "input" / "x.md"
        source.parent.mkdir()
        source.write_text(
            "# Manual Paper\n\nThis is a sufficiently long body of text for the pipeline.\n",
            encoding="utf-8",
        )

        pipeline = IngestionPipeline("demo", workspace_root=tmp_path, use_mineru="never")
        manifest = pipeline.run(source)
        assert manifest["counts"]["main"] == 1
        assert manual.read_text(encoding="utf-8") == "ORIGINAL"

        pipeline_force = IngestionPipeline(
            "demo", workspace_root=tmp_path, use_mineru="never", force=True
        )
        pipeline_force.run(source)
        assert manual.read_text(encoding="utf-8") != "ORIGINAL"


class TestSmartTruncate:
    def test_short_text_unchanged(self):
        assert smart_truncate("hello", 100) == "hello"

    def test_keeps_head_outline_and_conclusion(self):
        body = "A" * 500
        text = (
            "# Title\n"
            + body
            + "\n## Introduction\n"
            + "B" * 500
            + "\n## Method\n"
            + "C" * 500
            + "\n## Conclusion\n"
            + "D" * 300
        )
        result = smart_truncate(text, 400)
        assert len(result) <= 800  # 大纲附加内容允许少量溢出
        assert "Title" in result
        assert "Introduction" in result
        assert "Conclusion" in result
        assert "D" in result


def test_normalize_publication_keeps_nested_pdf_stored_name():
    pub = _normalize_publication(
        {
            "title": "20",
            "pdf": {
                "originalName": "20.pdf",
                "storedName": "papers/01-20.pdf",
            },
        }
    )
    assert pub["pdf"] == "papers/01-20.pdf"
