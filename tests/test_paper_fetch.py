"""DOI / arXiv 论文 PDF 获取与 PDF -> Markdown 流程测试（不联网）。"""
import json
import zipfile

from core import ingestion, paper_fetch


def test_offline_disables_fetching(tmp_path, monkeypatch):
    def _boom(*args, **kwargs):  # pragma: no cover - 不应被调用
        raise AssertionError("offline 模式不应发起下载")

    monkeypatch.delenv("CHECK_MENTOR_OFFLINE", raising=False)
    monkeypatch.setattr(paper_fetch, "_download_pdf", _boom)

    assert paper_fetch.fetch_enabled(offline=True) is False
    assert paper_fetch.fetch_paper_pdf(
        doi="10.1234/demo", dest_dir=tmp_path, offline=True
    ) is None


def test_fetches_open_access_pdf_and_reuses_cache(tmp_path, monkeypatch):
    monkeypatch.delenv("CHECK_MENTOR_OFFLINE", raising=False)
    calls = []

    def fake_unpaywall(doi, *, timeout):
        return "https://example.org/open-access.pdf"

    def fake_download(url, dest, **kwargs):
        calls.append(url)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"%PDF-1.4\n" + b"x" * 2048)
        return True

    monkeypatch.setattr(paper_fetch, "_unpaywall_pdf_url", fake_unpaywall)
    monkeypatch.setattr(paper_fetch, "_download_pdf", fake_download)

    path = paper_fetch.fetch_paper_pdf(
        doi="10.1234/demo", dest_dir=tmp_path / "fetched"
    )

    assert path is not None and path.exists()
    assert calls == ["https://example.org/open-access.pdf"]

    # 第二次调用直接复用缓存，不再发起下载
    again = paper_fetch.fetch_paper_pdf(
        doi="10.1234/demo", dest_dir=tmp_path / "fetched"
    )
    assert again == path
    assert len(calls) == 1


def test_arxiv_is_preferred_when_id_is_available(tmp_path, monkeypatch):
    monkeypatch.delenv("CHECK_MENTOR_OFFLINE", raising=False)
    calls = []

    def fake_download(url, dest, **kwargs):
        calls.append(url)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"%PDF-1.4\n" + b"y" * 2048)
        return True

    monkeypatch.setattr(paper_fetch, "_download_pdf", fake_download)
    path = paper_fetch.fetch_paper_pdf(
        doi="10.1234/demo",
        arxiv_id="2610.22307",
        dest_dir=tmp_path / "fetched",
    )

    assert path is not None
    assert calls == ["https://arxiv.org/pdf/2610.22307"]


def test_abstract_from_openalex_inverted_index(monkeypatch):
    monkeypatch.delenv("CHECK_MENTOR_OFFLINE", raising=False)
    monkeypatch.setattr(
        paper_fetch,
        "_json_get",
        lambda url, timeout: {
            "abstract_inverted_index": {
                "Hello": [0],
                "quantum": [1],
                "world": [2],
            }
        },
    )
    abstract = paper_fetch.fetch_paper_abstract(doi="10.1234/demo")
    assert abstract == "Hello quantum world"


def test_pipeline_uses_public_abstract_when_pdf_is_unavailable(tmp_path, monkeypatch):
    archive = tmp_path / "submission-ABS-001.zip"
    submission = {
        "receiptId": "ABS-001",
        "teacher": {"name": "吴老师"},
        "publications": [
            {
                "title": "Abstract Only Paper",
                "doi": "10.1234/abstract-only",
                "importance": "Teacher note.",
            }
        ],
        "sections": [{"id": "s1", "format": "md", "content": "课题组研究拓扑物态。"}],
    }
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("ABS-001/submission.json", json.dumps(submission, ensure_ascii=False))

    monkeypatch.setattr(ingestion, "fetch_paper_pdf", lambda **kwargs: None)
    monkeypatch.setattr(
        ingestion, "fetch_paper_abstract", lambda **kwargs: "Original public abstract."
    )

    pipeline = ingestion.IngestionPipeline(
        "吴老师", workspace_root=tmp_path, use_mineru="never"
    )
    manifest = pipeline.run(archive)

    assert manifest["counts"]["main"] == 1
    md_file = next((tmp_path / "data" / "吴老师" / "main").glob("*.md"))
    text = md_file.read_text(encoding="utf-8")
    assert "Original public abstract." in text
    assert "Teacher note." in text


def test_pipeline_downloads_doi_pdf_then_converts_to_markdown(tmp_path, monkeypatch):
    """提交包只有 DOI 时：下载 PDF -> 转 Markdown -> 用原文生成数据。"""
    archive = tmp_path / "submission-DOI-001.zip"
    submission = {
        "schemaVersion": 1,
        "receiptId": "DOI-001",
        "teacher": {"name": "周老师", "institute": "物理学院"},
        "publications": [
            {
                "title": "Downloaded Original Paper",
                "url": "https://doi.org/10.1234/downloaded",
                "importance": "Teacher note about this paper.",
            }
        ],
        "sections": [
            {"id": "s1", "format": "md", "content": "课题组研究量子物态。"}
        ],
    }
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("DOI-001/submission.json", json.dumps(submission, ensure_ascii=False))

    downloaded = tmp_path / "cache" / "downloaded.pdf"
    downloaded.parent.mkdir(parents=True)
    downloaded.write_bytes(b"%PDF-1.4 fake")

    fetch_calls = []

    def fake_fetch(**kwargs):
        fetch_calls.append(kwargs)
        return downloaded

    monkeypatch.setattr(ingestion, "fetch_paper_pdf", fake_fetch)
    monkeypatch.setattr(
        ingestion,
        "_markdown_with_pymupdf4llm",
        lambda path: "# Downloaded Original Paper\n\n"
        + "This is the original paper body with methods and results. " * 30,
    )

    pipeline = ingestion.IngestionPipeline(
        "周老师", workspace_root=tmp_path, use_mineru="never"
    )
    manifest = pipeline.run(archive)

    assert manifest["counts"]["main"] == 1
    assert fetch_calls and fetch_calls[0]["doi"] == "10.1234/downloaded"
    md_files = list((tmp_path / "data" / "周老师" / "main").glob("*.md"))
    assert len(md_files) == 1
    text = md_files[0].read_text(encoding="utf-8")
    assert "original paper body" in text
    assert "Teacher note about this paper." in text
