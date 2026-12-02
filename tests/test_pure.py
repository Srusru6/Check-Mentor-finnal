"""纯函数单元测试：不依赖网络、LLM 或真实数据文件。"""
from datetime import datetime

from core.metadata_manager import PaperMetadata
from core.workflow_orchestrator import prepare_workflow_inputs
from core.workflows.base import (
    format_metadata_context,
    inject_link_metadata,
    paper_age_years,
)
from md2doi.module import extract_dois_from_markdown


def _papers(prefix: str, n: int):
    return [{"id": f"{prefix}{i}", "title": f"{prefix}{i}"} for i in range(n)]


class TestPrepareWorkflowInputs:
    def test_normal_mode_passes_all_lists(self):
        main, ref1, cited = _papers("m", 3), _papers("r", 2), _papers("c", 4)
        result = prepare_workflow_inputs(False, 5, main, ref1, cited)

        assert result["wf1_main"] == main
        assert result["wf2_main"] == main
        assert result["wf2_ref1"] == ref1
        assert result["wf2_cited"] == cited
        assert result["wf3_main"] == main
        assert result["wf3_cited"] == cited

    def test_test_mode_truncates_and_drops_ref1(self):
        main, ref1, cited = _papers("m", 5), _papers("r", 2), _papers("c", 4)
        result = prepare_workflow_inputs(True, 2, main, ref1, cited)

        assert result["wf1_main"] == main  # 代表作不截断
        assert result["wf2_main"] == main[:2]
        assert result["wf2_ref1"] == []
        assert result["wf2_cited"] == cited[:2]
        assert result["wf3_main"] == []
        assert result["wf3_cited"] == cited[:2]


class TestMetadataContext:
    def test_empty_metadata_keeps_header(self):
        assert format_metadata_context({}) == "\n\n**Paper Metadata:**"

    def test_authors_truncated_and_doi_optional(self):
        metadata = {
            "publish_date": "2024-03-01",
            "authors": ["A", "B", "C", "D"],
            "doi": "10.1000/x",
        }
        without_doi = format_metadata_context(metadata, max_authors=2)
        assert without_doi == (
            "\n\n**Paper Metadata:**"
            "\n- Publication Date: 2024-03-01"
            "\n- Authors: A, B (and 2 more)"
        )

        with_doi = format_metadata_context(metadata, max_authors=4, include_doi=True)
        assert with_doi.endswith("\n- DOI: 10.1000/x")


class TestInjectLinkMetadata:
    def test_overwrite_true_replaces_existing_values(self):
        target = {"doi": "old", "is_core_journal": True}
        metadata = {"doi": "new", "inspire_url": "https://i/1", "is_core_journal": False}
        inject_link_metadata(target, metadata)
        assert target == {"doi": "new", "inspire_url": "https://i/1", "is_core_journal": False}

    def test_overwrite_false_keeps_existing_links_but_updates_core_flag(self):
        target = {"doi": "old"}
        metadata = {"doi": "new", "is_core_journal": True}
        inject_link_metadata(target, metadata, overwrite=False)
        assert target["doi"] == "old"
        assert target["is_core_journal"] is True

    def test_no_metadata_sets_core_flag(self):
        overwrite_target = {}
        inject_link_metadata(overwrite_target, None)
        assert overwrite_target == {"is_core_journal": False}

        keep_target = {}
        inject_link_metadata(keep_target, None, overwrite=False)
        assert keep_target == {"is_core_journal": False}


class TestPaperAgeYears:
    def test_uses_first_four_chars_of_publish_date(self):
        metadata = {"publish_date": str(datetime.now().year - 3) + "-07-01"}
        assert paper_age_years(metadata) == 3

    def test_invalid_or_missing_date_returns_none(self):
        assert paper_age_years({}) is None
        assert paper_age_years({"publish_date": "unknown"}) is None


class TestPaperMetadata:
    def test_to_dict_builds_backward_compatible_publish_date(self):
        full = PaperMetadata(doi="10.1/x", publish_year=2020, publish_month=5).to_dict()
        assert full["published"] == {"year": 2020, "month": 5}
        assert full["publish_date"] == "2020-05"

        year_only = PaperMetadata(publish_year=2020).to_dict()
        assert year_only["published"] == {"year": 2020}
        assert year_only["publish_date"] == "2020"

    def test_from_dict_supports_published_and_legacy_date(self):
        published = PaperMetadata.from_dict({"published": {"year": 2021, "month": 9}})
        assert (published.publish_year, published.publish_month) == (2021, 9)

        legacy = PaperMetadata.from_dict({"publish_date": "2018-11-30"})
        assert (legacy.publish_year, legacy.publish_month) == (2018, 11)

    def test_from_dict_accepts_year_and_year_month(self):
        year_only = PaperMetadata.from_dict({"publish_date": "2020"})
        assert (year_only.publish_year, year_only.publish_month) == (2020, None)

        year_month = PaperMetadata.from_dict({"publish_date": "2024-03"})
        assert (year_month.publish_year, year_month.publish_month) == (2024, 3)


class TestExtractDoisFromMarkdown:
    def test_extracts_and_deduplicates_dois_case_insensitively(self):
        text = "See 10.1103/PhysRevLett.123.456 and 10.1103/physrevlett.123.456."
        entries = extract_dois_from_markdown(text)
        assert entries == [{"doi": "10.1103/PhysRevLett.123.456"}]

    def test_converts_arxiv_ids_to_doi(self):
        text = "New: arXiv:2307.14895v2; old: quant-ph/9604005."
        entries = extract_dois_from_markdown(text)
        assert {"doi": "10.48550/arXiv.2307.14895", "arxiv_id": "2307.14895"} in entries
        assert {"doi": "10.48550/arXiv.quant-ph/9604005", "arxiv_id": "quant-ph/9604005"} in entries

    def test_ignores_implausible_new_style_numbers(self):
        entries = extract_dois_from_markdown("Version 99.99 should be ignored.")
        assert all("10.48550/arXiv.99.99" not in e["doi"] for e in entries)
