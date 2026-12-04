"""公开发表记录（Publication Catalog）测试：全部使用假 HTTP，不联网。"""
import json
from pathlib import Path

from langchain_core.runnables import RunnableLambda

from core.publication_catalog import (
    CATALOG_FILENAME,
    build_publication_catalog,
    format_catalog_for_prompt,
)
from core.dashboard import build_dashboard
from core.workflows.workflow_contribution import ContributionWorkflow


def _work(doi, title, authors, year=2024, citations=10, venue="Nature"):
    return {
        "id": f"https://openalex.org/W{abs(hash(doi)) % 100000}",
        "doi": f"https://doi.org/{doi}",
        "title": title,
        "publication_year": year,
        "cited_by_count": citations,
        "primary_location": {"source": {"display_name": venue}},
        "type": "article",
        "authorships": [
            {
                "author": {
                    "id": author_id,
                    "display_name": name,
                },
                "institutions": [{"display_name": institution}],
            }
            for name, author_id, institution in authors
        ],
    }


def _author():
    return {
        "id": "https://openalex.org/A2",
        "display_name": "Ji Chen",
        "orcid": "https://orcid.org/0000-0003-1603-1963",
        "works_count": 3,
        "cited_by_count": 99,
        "last_known_institutions": [{"display_name": "Peking University"}],
        "topics": [{"display_name": "Quantum Monte Carlo"}],
    }


class _FakeApi:
    def __init__(self):
        self.calls = []

    def __call__(self, method, url, params=None, payload=None, headers=None):
        params = params or {}
        self.calls.append((method, url, params, headers))
        if url.endswith("/authors/A2"):
            return _author()
        if url.endswith("/authors"):
            if "orcid:" in str(params.get("filter", "")):
                return {"results": [_author()]}
            return {"results": []}
        if url.startswith("https://pub.orcid.org") and url.endswith("/works"):
            return {
                "group": [
                    {
                        "work-summary": [
                            {
                                "title": {"title": {"value": "ORCID-only Paper"}},
                                "external-ids": {
                                    "external-id": [
                                        {
                                            "external-id-type": "doi",
                                            "external-id-value": "10.1000/orcid",
                                        }
                                    ]
                                },
                                "publication-date": {"year": {"value": "2022"}},
                                "journal-title": {"value": "PRL"},
                                "type": "journal-article",
                            }
                        ]
                    }
                ]
            }
        if url.startswith("https://api.crossref.org/works/"):
            return {
                "message": {
                    "author": [
                        {"given": "Alice", "family": "Smith"},
                        {
                            "given": "Ji",
                            "family": "Chen",
                            "ORCID": "https://orcid.org/0000-0003-1603-1963",
                        },
                    ]
                }
            }
        if url.startswith("https://api.crossref.org/works"):
            return {
                "message": {
                    "items": [
                        {
                            "DOI": "10.1000/b",
                            "title": ["Submitted Paper B"],
                            "issued": {"date-parts": [[2023]]},
                            "container-title": ["PRL"],
                            "author": [
                                {"given": "Ji", "family": "Chen"},
                                {"given": "Alice", "family": "Smith"},
                            ],
                            "is-referenced-by-count": 5,
                            "URL": "https://doi.org/10.1000/b",
                            "type": "journal-article",
                        },
                        {
                            "DOI": "10.1000/d",
                            "title": ["Crossref Extra Paper"],
                            "issued": {"date-parts": [[2020]]},
                            "container-title": ["Science"],
                            "author": [{"given": "Ji", "family": "Chen"}],
                            "is-referenced-by-count": 40,
                            "URL": "https://doi.org/10.1000/d",
                            "type": "journal-article",
                        },
                    ]
                }
            }
        if url.endswith("/works"):
            if "filter" in params and str(params["filter"]).startswith("doi:"):
                doi = str(params["filter"]).split("doi:", 1)[1]
                title = {
                    "10.1000/a": "Submitted Paper A",
                    "10.1000/b": "Submitted Paper B",
                }.get(doi, "Matched Paper")
                return {
                    "results": [
                        _work(
                            doi,
                            title,
                            [
                                ("Alice Smith", "https://openalex.org/A1", "Peking University"),
                                ("Ji Chen", "https://openalex.org/A2", "Peking University"),
                            ],
                        )
                    ]
                }
            if "filter" in params and str(params["filter"]).startswith("author.id:"):
                return {
                    "results": [
                        _work(
                            "10.1000/a",
                            "Submitted Paper A",
                            [
                                ("Alice Smith", "https://openalex.org/A1", "Peking University"),
                                ("Ji Chen", "https://openalex.org/A2", "Peking University"),
                            ],
                            2024,
                            30,
                        ),
                        _work(
                            "10.1000/c",
                            "Earlier Public Paper",
                            [
                                ("Alice Smith", "https://openalex.org/A1", "Peking University"),
                                ("Ji Chen", "https://openalex.org/A2", "Peking University"),
                            ],
                            2019,
                            80,
                            "Physical Review B",
                        ),
                    ],
                    "meta": {"next_cursor": None},
                }
            if params.get("search"):
                return {"results": []}
            return {"results": []}
        if "semanticscholar.org" in url and "/paper/DOI:" in url:
            return {
                "authors": [
                    {"authorId": "s2-author", "name": "Ji Chen"},
                    {"authorId": "s2-other", "name": "Alice Smith"},
                ]
            }
        if "semanticscholar.org" in url and "/papers" in url:
            return {
                "data": [
                    {
                        "paperId": "s2-paper",
                        "title": "Semantic Scholar Extra Paper",
                        "year": 2021,
                        "venue": "PRX",
                        "externalIds": {"DOI": "10.1000/e"},
                        "citationCount": 60,
                        "authors": [{"name": "Ji Chen"}],
                    }
                ]
            }
        return None


def _submission_papers():
    return [
        {
            "id": "p1",
            "title": "Submitted Paper A",
            "metadata": {
                "title": "Submitted Paper A",
                "doi": "10.1000/a",
                "publish_date": "2024",
                "venue": "Nature",
                "authors": ["Alice Smith", "Ji Chen"],
            },
        },
        {
            "id": "p2",
            "title": "Submitted Paper B",
            "metadata": {
                "title": "Submitted Paper B",
                "doi": "10.1000/b",
                "publish_date": "2023",
                "venue": "PRL",
                "authors": ["Ji Chen", "Alice Smith"],
            },
        },
    ]


def test_catalog_merges_public_sources_and_marks_representatives(tmp_path):
    catalog = build_publication_catalog(
        "Ji Chen",
        _submission_papers(),
        data_root=tmp_path / "data" / "Ji Chen",
        cache_dir=tmp_path / "cache",
        request_json=_FakeApi(),
        enabled=True,
    )

    assert catalog["stats"]["total"] == 6
    assert catalog["stats"]["representative"] == 2
    assert catalog["stats"]["external"] == 4
    assert catalog["stats"]["sources"]["submission"] == 2
    assert catalog["stats"]["sources"]["openalex"] >= 2
    assert catalog["stats"]["sources"]["crossref"] >= 1
    assert catalog["stats"]["sources"]["semantic_scholar"] == 1
    assert catalog["stats"]["sources"]["orcid"] == 1

    by_doi = {paper["doi"]: paper for paper in catalog["papers"]}
    assert by_doi["10.1000/a"]["representative"] is True
    assert by_doi["10.1000/a"]["citation_count"] == 30
    assert by_doi["10.1000/c"]["representative"] is False
    assert "openalex" in by_doi["10.1000/c"]["sources"]
    assert by_doi["10.1000/e"]["citation_count"] == 60

    saved = json.loads(
        (tmp_path / "data" / "Ji Chen" / CATALOG_FILENAME).read_text(
            encoding="utf-8"
        )
    )
    assert saved["stats"]["total"] == 6


def test_catalog_prompt_contains_only_secondary_works(tmp_path):
    catalog = build_publication_catalog(
        "Ji Chen",
        _submission_papers(),
        cache_dir=tmp_path / "cache",
        request_json=_FakeApi(),
        enabled=True,
        persist=False,
    )

    text = format_catalog_for_prompt(catalog)

    assert "Earlier Public Paper" in text
    assert "Crossref Extra Paper" in text
    assert "Semantic Scholar Extra Paper" in text
    assert "Submitted Paper A" not in text
    assert "PUBLIC PUBLICATION RECORD" in text
    assert "Do NOT invent" in text


def test_catalog_resolves_chinese_name_with_llm(tmp_path):
    llm = RunnableLambda(
        lambda _: json.dumps(
            {"author_name": "Ji Chen", "confidence": "high", "reason": "pinyin"}
        )
    )
    catalog = build_publication_catalog(
        "陈基",
        _submission_papers(),
        cache_dir=tmp_path / "cache",
        request_json=_FakeApi(),
        enabled=True,
        query_llm=llm,
        persist=False,
    )

    assert catalog["author_confidence"] == "high"
    assert catalog["stats"]["external"] == 4
    assert catalog["author"]["title"] == "Ji Chen"


def test_catalog_disabled_keeps_submission_only(tmp_path):
    catalog = build_publication_catalog(
        "Ji Chen",
        _submission_papers(),
        data_root=tmp_path,
        cache_dir=tmp_path / "cache",
        request_json=_FakeApi(),
        enabled=False,
    )

    assert catalog["stats"]["total"] == 2
    assert catalog["stats"]["representative"] == 2
    assert catalog["stats"]["external"] == 0
    assert catalog["note"] == "external lookup disabled"


def test_dashboard_includes_external_catalog_statistics(tmp_path):
    teacher = "Ji Chen"
    data_root = tmp_path / "data" / teacher
    data_root.mkdir(parents=True)
    (data_root / "metadata_items.json").write_text(
        json.dumps(
            {
                "a.md": {
                    "title": "Submitted Paper A",
                    "doi": "10.1000/a",
                    "publish_date": "2024",
                    "venue": "Nature",
                    "is_core_journal": True,
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (data_root / CATALOG_FILENAME).write_text(
        json.dumps(
            {
                "teacher": teacher,
                "author": {
                    "title": "Ji Chen",
                    "institutions": ["Peking University"],
                },
                "stats": {"total": 2, "representative": 1, "external": 1},
                "papers": [
                    {
                        "title": "Submitted Paper A",
                        "doi": "10.1000/a",
                        "year": 2024,
                        "venue": "Nature",
                        "representative": True,
                        "sources": ["submission", "openalex"],
                        "citation_count": 12,
                    },
                    {
                        "title": "<script>alert(9)</script> Earlier Public Paper",
                        "doi": "10.1000/c",
                        "year": 2019,
                        "venue": "PRB",
                        "representative": False,
                        "sources": ["openalex", "crossref"],
                        "citation_count": 80,
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    path = build_dashboard(teacher, workspace_root=tmp_path)
    text = path.read_text(encoding="utf-8")

    assert "全部论文清单" in text
    assert "重要代表作" in text
    assert "公开来源补充" in text
    assert "Earlier Public Paper" in text
    assert "Peking University" in text
    assert "2019" in text
    assert "展开 1 篇公开来源补充论文" in text
    assert "<script>alert(9)</script>" not in text
    assert "&lt;script&gt;alert(9)&lt;/script&gt;" in text


def test_secondary_context_includes_dropped_papers_and_public_record(tmp_path):
    workflow = ContributionWorkflow(main_llm=object())
    analyses = [
        {
            "paper_id": "p1",
            "title": "Detailed Paper",
            "research_area": "Quantum matter",
            "core_contribution": "Detailed contribution.",
        },
        {
            "paper_id": "p2",
            "title": "Dropped Paper",
            "research_area": "Neural networks",
            "core_contribution": "A brief contribution that must still appear.",
        },
    ]
    catalog = build_publication_catalog(
        "Ji Chen",
        _submission_papers(),
        cache_dir=tmp_path / "cache",
        request_json=_FakeApi(),
        enabled=True,
        persist=False,
    )

    text = workflow._format_secondary_context(
        analyses, [analyses[0]], publication_catalog=catalog
    )

    assert "Dropped Paper" in text
    assert "A brief contribution that must still appear." in text
    assert "Earlier Public Paper" in text
    assert "SECONDARY" in text.upper()
    assert "Detailed Paper" not in text


def test_catalog_filters_unverifiable_openalex_records(tmp_path):
    class _NoisyApi(_FakeApi):
        def __call__(self, method, url, params=None, payload=None, headers=None):
            data = super().__call__(method, url, params, payload, headers)
            params = params or {}
            if (
                url.endswith("/works")
                and str(params.get("filter", "")).startswith("author.id:")
                and isinstance(data, dict)
            ):
                data["results"].append(
                    _work(
                        "10.1000/unrelated",
                        "Unrelated Same-Name Paper",
                        [
                            (
                                "Ji Chen",
                                "https://openalex.org/A2",
                                "Another University",
                            )
                        ],
                        1990,
                        0,
                        "Unknown Journal",
                    )
                )
            return data

    catalog = build_publication_catalog(
        "Ji Chen",
        _submission_papers(),
        cache_dir=tmp_path / "cache",
        request_json=_NoisyApi(),
        enabled=True,
        persist=False,
    )

    assert catalog["stats"]["filtered_openalex"] == 1
    assert all(
        paper.get("doi") != "10.1000/unrelated"
        for paper in catalog["papers"]
    )
    assert "filtered 1 OpenAlex" in (catalog.get("note") or "")


def test_snapshot_publications_are_marked_representative(tmp_path):
    data_root = tmp_path / "data" / "Teacher"
    data_root.mkdir(parents=True)
    (data_root / "submission_snapshot.json").write_text(
        json.dumps(
            {
                "teacher": "Teacher",
                "publications": [
                    {"title": "Submitted Paper A", "doi": "10.1000/a", "role": "main"},
                    {
                        "title": "Listed Only Paper",
                        "url": "https://example.org/paper",
                        "role": "main",
                    },
                    {"title": "Reference Paper", "role": "ref1"},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    catalog = build_publication_catalog(
        "Teacher",
        _submission_papers(),
        data_root=data_root,
        enabled=False,
        persist=False,
    )

    titles = {paper["title"] for paper in catalog["papers"]}
    assert "Listed Only Paper" in titles
    assert "Reference Paper" not in titles
    assert all(paper["representative"] for paper in catalog["papers"])
    listed = next(
        paper for paper in catalog["papers"] if paper["title"] == "Listed Only Paper"
    )
    assert listed["doi"] == ""


def test_secondary_context_includes_unanalyzed_submitted_representatives(tmp_path):
    data_root = tmp_path / "data" / "Teacher"
    data_root.mkdir(parents=True)
    (data_root / "submission_snapshot.json").write_text(
        json.dumps(
            {
                "teacher": "Teacher",
                "publications": [
                    {"title": "Listed Only Paper", "role": "main", "venue": "PRL"}
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    catalog = build_publication_catalog(
        "Teacher", [], data_root=data_root, enabled=False, persist=False
    )
    workflow = ContributionWorkflow(main_llm=object())

    text = workflow._format_secondary_context([], [], catalog)

    assert "Listed Only Paper" in text
    assert "WITHOUT FULL-TEXT" in text
