"""最终报告 / Dashboard 翻译逻辑测试（不联网、不调用真实模型）。"""
import json

from langchain_core.runnables import RunnableLambda

from core.final_analysis import FinalAnalyzer


def _fake_llm(payload: dict) -> RunnableLambda:
    return RunnableLambda(lambda _inputs: json.dumps(payload, ensure_ascii=False))


def _sample_results() -> dict:
    return {
        "contribution_analysis": {
            "research_directions": ["Topological states: study topological insulators."],
            "contribution_summary": "A systematic contribution to topological materials.",
        },
        "field_problems_analysis": {
            "summary": "The field focuses on topological phase transitions.",
            "hot_topics": [
                {
                    "topic_name": "Topological phase transitions",
                    "challenge": "Clarify the link between topology and transport.",
                }
            ],
        },
        "undergrad_projects_analysis": {
            "summary": "Suitable numerical simulation projects for undergraduates.",
            "project_ideas": [
                {"title": "Paper Two", "idea": "Reproduce the numerical simulation."}
            ],
            "rated_papers": [
                {
                    "title": "Paper Two",
                    "score": 0.82,
                    "justification": "Moderate difficulty.",
                }
            ],
        },
    }


def test_translate_dashboard_content_parses_json_translation():
    translated = {
        "research_directions": ["拓扑物态：研究拓扑绝缘体。"],
        "contribution_summary": "在拓扑材料方向形成系统贡献。",
        "field_summary": "领域热点集中在拓扑相变。",
        "hot_topics": [
            {
                "topic_name": "拓扑相变",
                "challenge": "厘清拓扑与输运的联系。",
            }
        ],
        # 即使模型自行补了项目字段，也必须被丢弃
        "project_summary": "适合本科生的数值模拟课题。",
        "project_ideas": [{"title": "Paper Two", "idea": "复现论文中的数值模拟。"}],
        "rated_undergrad": [{"title": "Paper Two", "justification": "难度适中。"}],
    }
    analyzer = FinalAnalyzer("李老师", llm=_fake_llm(translated))

    result = analyzer.translate_dashboard_content(_sample_results(), "Chinese")

    assert result["contribution_summary"] == "在拓扑材料方向形成系统贡献。"
    assert result["hot_topics"][0]["topic_name"] == "拓扑相变"
    assert "project_ideas" not in result
    assert "project_summary" not in result
    assert "rated_undergrad" not in result


def test_translate_dashboard_content_skips_english_target():
    analyzer = FinalAnalyzer("李老师", llm=object())

    assert analyzer.translate_dashboard_content(_sample_results(), "English") == {}


def test_translate_report_skips_english_target():
    analyzer = FinalAnalyzer("李老师", llm=object())
    report = "# Academic Profile Report\n\nEnglish body.\n"

    assert analyzer.translate_report(report, "English") == report


def test_official_report_forbids_teacher_evaluation():
    analyzer = FinalAnalyzer("李老师", llm=object(), official=True)

    instructions = analyzer._official_editor_instructions()

    assert "NO EVALUATION OF THE TEACHER" in instructions
    assert "praise" in instructions
    assert "gender" in instructions
    assert "outstanding" in instructions


def test_unofficial_report_has_no_official_editor_instructions():
    analyzer = FinalAnalyzer("李老师", llm=object(), official=False)

    assert analyzer._official_editor_instructions() == ""


def test_orchestrator_persists_dashboard_translation(tmp_path):
    from core.workflow_orchestrator import WorkflowOrchestrator

    class _FakeAnalyzer:
        def translate_dashboard_content(self, results, language):
            return {"contribution_summary": "中文总结"}

    orchestrator = object.__new__(WorkflowOrchestrator)
    orchestrator.data_root = tmp_path / "data" / "demo"
    orchestrator.output_language = "Chinese"
    orchestrator.final_analyzer = _FakeAnalyzer()

    orchestrator._save_dashboard_translation({"contribution_analysis": {}})

    path = orchestrator.data_root / "dashboard_i18n.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["language"] == "Chinese"
    assert payload["content"]["contribution_summary"] == "中文总结"


def test_orchestrator_removes_stale_dashboard_translation(tmp_path):
    from core.workflow_orchestrator import WorkflowOrchestrator

    class _FakeAnalyzer:
        def translate_dashboard_content(self, results, language):
            return {}

    orchestrator = object.__new__(WorkflowOrchestrator)
    orchestrator.data_root = tmp_path / "data" / "demo"
    orchestrator.output_language = "English"
    orchestrator.final_analyzer = _FakeAnalyzer()
    (orchestrator.data_root).mkdir(parents=True)
    stale = orchestrator.data_root / "dashboard_i18n.json"
    stale.write_text("{}", encoding="utf-8")

    orchestrator._save_dashboard_translation({})

    assert not stale.exists()


def test_translate_report_uses_model_output():
    analyzer = FinalAnalyzer(
        "李老师",
        llm=RunnableLambda(lambda _inputs: "# 李老师学术画像报告\n\n英文正文。\n"),
    )

    result = analyzer.translate_report(
        "# Academic Profile Report of 李老师\n\nEnglish body.\n", "Chinese"
    )

    assert result.startswith("# 李老师学术画像报告")
    assert "英文正文" in result
