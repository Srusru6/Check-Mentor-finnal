"""Bohrium 公开学者档案测试：全部使用假 HTTP，不联网。"""
import json

from core.bohrium import (
    PROFILE_FILENAME,
    SCHOLAR_CONFIG_FILENAME,
    build_bohrium_profile,
    format_bohrium_for_prompt,
    merge_bohrium_into_catalog,
)
from core.dashboard import build_dashboard


def _web_profile():
    return {
        "scholarId": "Q1",
        "nameEn": "Hong Qiao",
        "nameZh": "乔宏",
        "paperNums": 22,
        "citationNums": 135,
        "hIndex": 5,
        "scholarOrgNameEn": "University of Chicago",
        "scholarOrgNameZh": "芝加哥大学",
        "researchDirection": ["Quantum Acoustics", "Superconducting Qubits"],
        "educationBackground": [],
        "workExperience": ["University of Chicago"],
        "isHighCited": False,
        "email": "hong****@uchicago.edu",
        "RawEmail": "hong@uchicago.edu",
    }


def _paper_item(title, doi, year="2025-01-01"):
    return {
        "enName": title,
        "zhName": "",
        "doi": doi,
        "publishTime": year,
        "publicationEnName": "Nature Physics",
        "citationNums": 7,
        "paperUrl": f"https://doi.org/{doi}",
        "authors": ["H. Qiao", "A. N. Cleland"],
    }


class _FakeBohrium:
    def __init__(self):
        self.calls = []

    def __call__(self, method, url, params=None, payload=None, headers=None):
        self.calls.append((method, url, params, payload, headers))
        payload = payload or {}
        if url.endswith("/paper/scholar/info"):
            return {"code": 0, "data": _web_profile()}
        if url.endswith("/paper/scholar/paper"):
            return {
                "code": 0,
                "data": {
                    "page": 1,
                    "pageSize": 100,
                    "total": 2,
                    "items": [
                        _paper_item("Quantum Acoustics Paper", "10.1000/q1"),
                        _paper_item("Superconducting Qubit Paper", "10.1000/q2"),
                    ],
                },
            }
        if url.endswith("/v2/paper-server/scholar/search"):
            return {
                "code": 0,
                "data": {
                    "items": [
                        {
                            "scholarId": "Q1",
                            "nameEn": "Hong Qiao",
                            "nameZh": "乔宏",
                            "paperNums": 22,
                            "citationNums": 135,
                            "hIndex": 5,
                            "scholarOrgNameEn": "University of Chicago",
                        }
                    ]
                },
            }
        if url.endswith("/v2/paper-server/scholar/info"):
            return {"code": 0, "data": _web_profile()}
        return None


def test_build_bohrium_profile_from_override(tmp_path):
    data_root = tmp_path / "data" / "乔宏"
    data_root.mkdir(parents=True)
    (data_root / SCHOLAR_CONFIG_FILENAME).write_text(
        json.dumps({"scholar_id": "Q1", "name": "Hong Qiao"}, ensure_ascii=False),
        encoding="utf-8",
    )

    profile = build_bohrium_profile(
        "乔宏",
        data_root,
        enabled=True,
        api_key="",
        cache_dir=tmp_path / "cache",
        request_json=_FakeBohrium(),
    )

    assert profile["scholar_id"] == "Q1"
    assert profile["name_en"] == "Hong Qiao"
    assert profile["name_zh"] == "乔宏"
    assert profile["institution_en"] == "University of Chicago"
    assert profile["paper_count"] == 22
    assert profile["stats"]["papers_fetched"] == 2
    assert len(profile["papers"]) == 2
    assert profile["papers"][0]["doi"] == "10.1000/q1"
    assert profile["papers"][0]["sources"] == ["bohrium"]
    # 只保留掩码邮箱
    assert profile["email"] == "hong****@uchicago.edu"
    assert "RawEmail" not in profile

    saved = json.loads((data_root / PROFILE_FILENAME).read_text(encoding="utf-8"))
    assert saved["scholar_id"] == "Q1"
    assert saved["papers"][0]["title"] == "Quantum Acoustics Paper"


def test_build_bohrium_profile_uses_official_search(tmp_path):
    data_root = tmp_path / "data" / "Hong Qiao"
    data_root.mkdir(parents=True)
    (data_root / "submission_snapshot.json").write_text(
        json.dumps({"institute": "University of Chicago"}), encoding="utf-8"
    )

    profile = build_bohrium_profile(
        "Hong Qiao",
        data_root,
        enabled=True,
        api_key="test-key",
        cache_dir=tmp_path / "cache",
        request_json=_FakeBohrium(),
    )

    assert profile["scholar_id"] == "Q1"
    assert profile["stats"]["source"] == "official"
    assert profile["stats"]["author_confidence"] == "medium"


def test_build_bohrium_profile_without_id_skips(tmp_path):
    profile = build_bohrium_profile(
        "Unknown Teacher",
        tmp_path / "data" / "Unknown",
        enabled=True,
        api_key="",
        cache_dir=tmp_path / "cache",
        request_json=_FakeBohrium(),
    )

    assert profile["scholar_id"] == ""
    assert "no Bohrium scholar id" in profile["note"]


def test_merge_bohrium_fixes_wrong_openalex_author(tmp_path):
    profile = build_bohrium_profile(
        "乔宏",
        _prepare_override(tmp_path),
        enabled=True,
        api_key="",
        cache_dir=tmp_path / "cache",
        request_json=_FakeBohrium(),
    )
    catalog = {
        "teacher": "乔宏",
        "author": {"title": "Andrew N. Cleland"},
        "author_confidence": "medium",
        "papers": [
            {
                "title": "Teacher Submitted Paper",
                "doi": "10.1000/sub",
                "representative": True,
                "sources": ["submission"],
            },
            {
                "title": "Unrelated Cleland Paper",
                "doi": "10.1000/wrong",
                "representative": False,
                "sources": ["openalex"],
            },
            {
                "title": "Quantum Acoustics Paper",
                "doi": "10.1000/q1",
                "representative": False,
                "sources": ["openalex"],
            },
        ],
        "stats": {"total": 3, "representative": 1, "external": 2, "sources": {}},
        "note": "",
    }

    merged = merge_bohrium_into_catalog(catalog, profile)

    by_doi = {paper["doi"]: paper for paper in merged["papers"]}
    assert "10.1000/wrong" not in by_doi
    assert by_doi["10.1000/q1"]["sources"] == ["bohrium", "openalex"]
    assert by_doi["10.1000/q2"]["sources"] == ["bohrium"]
    assert by_doi["10.1000/sub"]["representative"] is True
    assert merged["author"]["title"] == "Hong Qiao"
    assert merged["author_confidence"] == "high"
    assert merged["stats"]["total"] == 3
    assert merged["stats"]["bohrium_papers"] == 2
    assert "removed 1" in merged["note"]


def test_format_bohrium_for_prompt(tmp_path):
    profile = build_bohrium_profile(
        "乔宏",
        _prepare_override(tmp_path),
        enabled=True,
        api_key="",
        cache_dir=tmp_path / "cache",
        request_json=_FakeBohrium(),
    )

    text = format_bohrium_for_prompt(profile)

    assert "BOHRIUM PUBLIC SCHOLAR PROFILE" in text
    assert "Hong Qiao" in text
    assert "Quantum Acoustics" in text
    assert "Quantum Acoustics Paper" in text
    assert "Do NOT enumerate" in text
    assert format_bohrium_for_prompt(None) == ""


def test_dashboard_includes_bohrium_profile(tmp_path):
    teacher = "乔宏"
    data_root = tmp_path / "data" / teacher
    data_root.mkdir(parents=True)
    (data_root / "metadata_items.json").write_text("{}\n", encoding="utf-8")
    (data_root / PROFILE_FILENAME).write_text(
        json.dumps(
            {
                "schema_version": 1,
                "teacher": teacher,
                "source": "Bohrium",
                "scholar_id": "Q1",
                "scholar_url": "https://www.bohrium.com/scholar/Q1/Hong_Qiao",
                "name_en": "Hong Qiao",
                "name_zh": "乔宏",
                "institution_en": "University of Chicago",
                "institution_zh": "芝加哥大学",
                "paper_count": 22,
                "citation_count": 135,
                "h_index": 5,
                "research_directions": [
                    "Quantum Acoustics",
                    "<script>alert(1)</script>",
                ],
                "education": ["B.S. Physics"],
                "work_experience": ["University of Chicago"],
                "papers": [],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    path = build_dashboard(teacher, workspace_root=tmp_path)
    text = path.read_text(encoding="utf-8")

    assert "公开学术档案 · Bohrium" in text
    assert "乔宏" in text
    assert "芝加哥大学" in text
    assert "h-index" in text
    assert "Quantum Acoustics" in text
    assert "<script>alert(1)</script>" not in text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in text


def _prepare_override(tmp_path):
    data_root = tmp_path / "data" / "乔宏"
    data_root.mkdir(parents=True, exist_ok=True)
    (data_root / SCHOLAR_CONFIG_FILENAME).write_text(
        json.dumps({"scholar_id": "Q1", "name": "Hong Qiao"}, ensure_ascii=False),
        encoding="utf-8",
    )
    return data_root
