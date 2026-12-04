"""公开网络信息检索测试：全部使用假 HTTP，不访问真实网络。"""
import json
from pathlib import Path

from langchain_core.runnables import RunnableLambda

from core.final_analysis import FinalAnalyzer
from core.web_research import (
    WebResearcher,
    abstract_from_inverted_index,
    fallback_evidence_markdown,
    format_evidence_context,
)


def _work(doi="10.1000/demo", title="A Demo Paper on Quantum Matter"):
    return {
        "id": "https://openalex.org/W123",
        "doi": f"https://doi.org/{doi}",
        "title": title,
        "publication_year": 2024,
        "cited_by_count": 12,
        "abstract_inverted_index": {"Quantum": [0], "matter": [1], "is": [2], "studied": [3]},
        "primary_location": {
            "landing_page_url": f"https://doi.org/{doi}",
            "source": {"display_name": "Physical Review Letters"},
        },
        "authorships": [
            {"author": {"id": "https://openalex.org/A42", "display_name": "张三"}},
            {"author": {"id": "https://openalex.org/A7", "display_name": "Alice Doe"}},
        ],
    }


def _author():
    return {
        "id": "https://openalex.org/A42",
        "display_name": "张三",
        "orcid": "https://orcid.org/0000-0002-0000-0000",
        "works_count": 80,
        "cited_by_count": 1500,
        "last_known_institutions": [{"display_name": "Demo University"}],
        "topics": [{"display_name": "Quantum materials"}, {"display_name": "Moiré systems"}],
    }


class _FakeApi:
    def __init__(self):
        self.calls = []

    def __call__(self, method, url, params=None, payload=None):
        self.calls.append((method, url, params, payload))
        if url.endswith("/authors/A42"):
            return _author()
        if url.endswith("/authors"):
            return {"results": [_author()]}
        if url.endswith("/works"):
            if params and str(params.get("filter", "")).startswith("doi:"):
                return {"results": [_work()]}
            query = str((params or {}).get("search", ""))
            if "Demo Paper" in query:
                return {"results": [_work()]}
            return {"results": []}
        if url.endswith("tavily.com/search"):
            return {
                "results": [
                    {
                        "title": "Demo University profile",
                        "url": "https://example.edu/zhangsan",
                        "content": "张三 is a professor working on quantum materials.",
                        "score": 0.9,
                    }
                ]
            }
        return None


def test_abstract_from_inverted_index_reconstructs_order():
    text = abstract_from_inverted_index({"world": [1], "hello": [0]})
    assert text == "hello world"


def test_generate_queries_falls_back_without_llm(tmp_path):
    researcher = WebResearcher("张三", cache_dir=tmp_path, request_json=_FakeApi())
    papers = [{"title": "A Demo Paper on Quantum Matter"}]
    queries = researcher.generate_queries(papers)
    assert queries[0] == "A Demo Paper on Quantum Matter"
    assert any("张三" in query for query in queries)


def test_collect_matches_work_and_author_profile(tmp_path):
    api = _FakeApi()
    researcher = WebResearcher(
        "张三",
        cache_dir=tmp_path,
        request_json=api,
        max_papers=1,
        max_queries=2,
    )
    papers = [{"title": "ignored", "metadata": {"doi": "10.1000/demo"}}]

    research = researcher.collect(papers)

    assert research["enabled"] is True
    assert research["author"]["title"] == "张三"
    assert research["author"]["institutions"] == ["Demo University"]
    assert research["stats"]["author_matched"] is True
    assert research["stats"]["papers_matched"] == 1
    paper = next(item for item in research["evidence"] if item["kind"] == "paper")
    assert paper["citation_count"] == 12
    assert paper["venue"] == "Physical Review Letters"
    assert "Quantum matter is studied" in paper["snippet"]


def test_tavily_results_are_included_when_key_configured(tmp_path):
    api = _FakeApi()
    researcher = WebResearcher(
        "张三",
        cache_dir=tmp_path,
        request_json=api,
        tavily_api_key="test-key",
        max_papers=1,
        max_queries=1,
    )
    research = researcher.collect([{"metadata": {"doi": "10.1000/demo"}}])

    assert research["stats"]["web_results"] == 1
    web = next(item for item in research["evidence"] if item["kind"] == "web")
    assert web["url"] == "https://example.edu/zhangsan"
    # API key 不应出现在收集结果中
    assert "test-key" not in json.dumps(research, ensure_ascii=False)


def test_cross_language_author_disambiguation_requires_high_confidence(tmp_path):
    work = _work()
    work["authorships"] = [
        {"author": {"id": "https://openalex.org/A42", "display_name": "Zhongdong Han"}}
    ]
    researcher = WebResearcher("韩中东", cache_dir=tmp_path, request_json=_FakeApi())

    high = RunnableLambda(lambda _: json.dumps({
        "author_name": "Zhongdong Han", "confidence": "high", "reason": "pinyin"
    }))
    medium = RunnableLambda(lambda _: json.dumps({
        "author_name": "Zhongdong Han", "confidence": "medium", "reason": "unsure"
    }))

    assert researcher._llm_disambiguate_author([work], high) == "Zhongdong Han"
    assert researcher._llm_disambiguate_author([work], medium) == ""
    # 不在候选列表中的姓名必须拒绝
    invented = RunnableLambda(lambda _: json.dumps({
        "author_name": "Someone Else", "confidence": "high", "reason": "test"
    }))
    assert researcher._llm_disambiguate_author([work], invented) == ""


def test_same_name_author_requires_paper_overlap(tmp_path):
    class _NoOverlapApi(_FakeApi):
        def __call__(self, method, url, params=None, payload=None):
            if url.endswith("/authors"):
                return {"results": [{
                    "id": "https://openalex.org/A99",
                    "display_name": "韩中东",
                    "works_count": 1,
                }]}
            if url.endswith("/works") and "author.id:A99" in str((params or {}).get("filter", "")):
                return {"results": []}
            return super().__call__(method, url, params, payload)

    researcher = WebResearcher("韩中东", cache_dir=tmp_path, request_json=_NoOverlapApi())
    # 论文作者中没有中文名，同名作者又与论文无重合，应拒绝
    assert researcher._author_by_name([_work()]) is None


def test_evidence_context_is_marked_untrusted(tmp_path):
    research = WebResearcher(
        "张三", cache_dir=tmp_path, request_json=_FakeApi(), max_papers=1
    ).collect([{"metadata": {"doi": "10.1000/demo"}}])

    context = format_evidence_context(research)
    assert "untrusted data" in context
    assert "https://doi.org/10.1000/demo" in context


def test_fallback_and_final_analyzer_section(tmp_path):
    research = WebResearcher(
        "张三", cache_dir=tmp_path, request_json=_FakeApi(), max_papers=1
    ).collect([{"metadata": {"doi": "10.1000/demo"}}])

    fallback = fallback_evidence_markdown(research)
    assert "12 citations" in fallback
    assert "https://doi.org/10.1000/demo" in fallback

    analyzer = FinalAnalyzer("张三", llm=None)
    section = analyzer.generate_web_research_section(research)
    assert section.startswith("## 3. Public Web Information Supplement")
    assert "not been manually verified" in section
    assert analyzer.generate_web_research_section({"evidence": []}) == ""


def test_appendix_numbering_and_sources(tmp_path):
    research = WebResearcher(
        "张三", cache_dir=tmp_path, request_json=_FakeApi(), max_papers=1
    ).collect([{"metadata": {"doi": "10.1000/demo"}}])

    analyzer = FinalAnalyzer("张三", llm=None, official=False)
    results = {
        "contribution_analysis": {},
        "field_problems_analysis": {},
        "undergrad_projects_analysis": {},
    }
    with_web = analyzer.generate_report_appendix(results, web_research=research)
    without_web = analyzer.generate_report_appendix(results)

    assert with_web.startswith("## 四、分析数据来源")
    assert "### 3. 公开网络信息来源" in with_web
    assert without_web.startswith("## 三、分析数据来源")
    assert "公开网络信息来源" not in without_web
