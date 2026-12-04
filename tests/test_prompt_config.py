"""集中式提示词配置的加载、占位符替换与 LangChain 转义测试。"""
import pytest
from langchain_core.prompts import ChatPromptTemplate

from core import prompt_config as pc


def _dummy_values(key: str) -> dict[str, str]:
    return {name: f"VALUE_{name}" for name in pc.placeholder_names(key)}


def test_prompt_config_loads_expected_sections():
    keys = pc.list_prompt_keys()
    assert "rules.english_output" in keys
    assert "rules.official_report_style" in keys
    assert "templates.final.translate_report" in keys
    assert "templates.homepage.schema_hint" in keys

    groups = {key for key, _ in pc.iter_message_groups()}
    assert "messages.homepage.generation" in groups
    assert "messages.workflows.contribution.paper_analysis" in groups
    assert "messages.workflows.field.paper_analysis" in groups
    assert "messages.final.dashboard_translation" in groups


@pytest.mark.parametrize(
    "key",
    [
        key for key in pc.list_prompt_keys()
        if key.startswith(("rules.", "templates."))
    ],
)
def test_single_templates_render_for_langchain(key):
    values = _dummy_values(key)
    rendered = pc.get_prompt(key, **values)
    prompt = ChatPromptTemplate.from_template(rendered)
    messages = prompt.format_messages()

    assert messages
    assert rendered.strip()


@pytest.mark.parametrize(
    "key",
    [key for key, _ in pc.iter_message_groups()],
)
def test_message_groups_render_for_langchain(key):
    values = _dummy_values(key)
    messages = pc.get_messages(key, **values)
    prompt = ChatPromptTemplate.from_messages(messages)
    formatted = prompt.format_messages()

    assert formatted
    assert all(message.content.strip() for message in formatted)


def test_json_examples_survive_langchain_escaping():
    schema = pc.get_value("templates.homepage.schema_hint")
    messages = pc.get_messages(
        "messages.homepage.generation",
        language="Chinese",
        teacher_display="测试教授",
        max_selected_works=10,
        max_web_highlights=6,
        schema_hint=schema,
        materials='{"teacher": "Test"}',
    )
    formatted = ChatPromptTemplate.from_messages(messages).format_messages()
    system = formatted[0].content

    assert '"headline"' in system
    assert '"research_areas"' in system
    assert "{{" not in system
    assert "VALUE_" not in system


def test_missing_placeholder_raises_clear_error():
    with pytest.raises(pc.PromptConfigError) as exc:
        pc.get_prompt("templates.final.translate_report")

    assert "缺少占位符参数" in str(exc.value)


def test_custom_prompt_file_via_env(tmp_path, monkeypatch):
    custom = tmp_path / "prompts.yaml"
    custom.write_text(
        "rules:\n  demo: |-\n    Custom prompt for {name}.\n",
        encoding="utf-8",
    )
    monkeypatch.setenv(pc.PROMPTS_ENV, str(custom))
    pc.reload_prompts()
    try:
        assert pc.get_value("rules.demo", name="Alice") == "Custom prompt for Alice."
    finally:
        monkeypatch.delenv(pc.PROMPTS_ENV, raising=False)
        pc.reload_prompts()
