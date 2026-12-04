"""统一的提示词配置加载器。

所有提示词集中在 ``config/prompts.yaml``。调用方通过点分路径读取：

- :func:`get_value`：返回原始文本（用于嵌入其他提示词的规则 / 数据块）；
- :func:`get_prompt`：返回已转义、可直接交给 LangChain
  ``ChatPromptTemplate`` 的单条模板；
- :func:`get_messages`：返回 ``(role, content)`` 列表，用于多消息提示词。

模板中的 ``{name}`` 是占位符，由调用方传入同名参数替换。替换完成后，
剩余的 ``{`` / ``}`` 会被转义为 ``{{`` / ``}}``，因此 YAML 里的 JSON
示例可以直接使用普通花括号，无需手工转义。

可通过环境变量 ``CHECK_MENTOR_PROMPTS_FILE`` 指向自定义提示词文件。
"""
from __future__ import annotations

import os
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable

import yaml

DEFAULT_PROMPTS_PATH = Path(__file__).resolve().parent.parent / "config" / "prompts.yaml"
PROMPTS_ENV = "CHECK_MENTOR_PROMPTS_FILE"

_PLACEHOLDER_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


class PromptConfigError(RuntimeError):
    """提示词配置缺失、格式错误或占位符未提供。"""


def prompts_path() -> Path:
    override = os.getenv(PROMPTS_ENV, "").strip()
    return Path(override).expanduser().resolve() if override else DEFAULT_PROMPTS_PATH


@lru_cache(maxsize=8)
def _load_cached(path_str: str, mtime: float) -> dict[str, Any]:
    path = Path(path_str)
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise PromptConfigError(f"无法读取提示词配置: {path}") from exc
    try:
        data = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise PromptConfigError(f"提示词配置 YAML 解析失败: {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise PromptConfigError(f"提示词配置顶层必须是对象: {path}")
    return data


def _load() -> dict[str, Any]:
    path = prompts_path()
    try:
        mtime = path.stat().st_mtime
    except OSError as exc:
        raise PromptConfigError(
            f"未找到提示词配置: {path}（可通过 {PROMPTS_ENV} 指定）"
        ) from exc
    return _load_cached(str(path), mtime)


def reload_prompts() -> None:
    """清空缓存；修改配置文件后无需重启即可重新加载。"""
    _load_cached.cache_clear()


def _lookup(key: str) -> Any:
    """按点分路径查找；同时兼容 YAML 中本身就是 ``a.b.c`` 的字面键。"""
    parts = [part for part in str(key or "").split(".") if part]
    node: Any = _load()
    index = 0
    while index < len(parts):
        if not isinstance(node, dict):
            raise PromptConfigError(f"提示词配置中不存在: {key}")
        # 优先匹配最长的字面键（配置里的消息组名本身可能含点）。
        matched = False
        for end in range(len(parts), index, -1):
            candidate = ".".join(parts[index:end])
            if candidate in node:
                node = node[candidate]
                index = end
                matched = True
                break
        if matched:
            continue
        raise PromptConfigError(f"提示词配置中不存在: {key}")
    return node


def _as_text(node: Any, key: str) -> str:
    if isinstance(node, str):
        return node
    if isinstance(node, dict) and isinstance(node.get("template"), str):
        return node["template"]
    raise PromptConfigError(f"提示词 {key} 不是文本模板")


def _render(template: str, key: str, values: dict[str, Any]) -> str:
    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in values:
            raise PromptConfigError(
                f"提示词 {key} 缺少占位符参数: {{{name}}}"
            )
        return str(values[name])

    return _PLACEHOLDER_RE.sub(replace, template)


def _escape_braces(text: str) -> str:
    """把普通花括号转义为 LangChain f-string 模板可接受的形式。"""
    return text.replace("{", "{{").replace("}", "}}")


def get_value(key: str, **values: Any) -> str:
    """读取模板并替换占位符，但不转义花括号（用于规则 / 数据块）。"""
    return _render(_as_text(_lookup(key), key), key, values)


def get_prompt(key: str, **values: Any) -> str:
    """读取并渲染单条提示词，返回可直接交给 ChatPromptTemplate 的文本。"""
    return _escape_braces(get_value(key, **values))


def get_messages(key: str, **values: Any) -> list[tuple[str, str]]:
    """读取 ``system`` / ``user`` / ``template`` 提示词，返回消息列表。"""
    node = _lookup(key)
    if isinstance(node, str) or (
        isinstance(node, dict) and isinstance(node.get("template"), str)
    ):
        return [("human", get_prompt(key, **values))]
    if not isinstance(node, dict):
        raise PromptConfigError(f"提示词 {key} 必须是文本或消息组")

    messages: list[tuple[str, str]] = []
    for role in ("system", "user", "human", "assistant", "template"):
        content = node.get(role)
        if content is None:
            continue
        if not isinstance(content, str):
            raise PromptConfigError(f"提示词 {key}.{role} 必须是文本")
        rendered = _escape_braces(_render(content, f"{key}.{role}", values))
        messages.append(("human" if role == "template" else role, rendered))
    if not messages:
        raise PromptConfigError(f"提示词组 {key} 没有 system/user/template 内容")
    return messages


def placeholder_names(key: str) -> set[str]:
    """返回某个提示词（组）中出现的占位符名称，用于配置校验。"""
    node = _lookup(key)

    def from_text(text: str) -> set[str]:
        return set(_PLACEHOLDER_RE.findall(text))

    if isinstance(node, str):
        return from_text(node)
    if not isinstance(node, dict):
        return set()
    names: set[str] = set()
    for value in node.values():
        if isinstance(value, str):
            names.update(from_text(value))
    return names


def list_prompt_keys(prefix: str = "") -> list[str]:
    """列出配置中的全部点分路径（含 templates / messages 子项）。"""
    keys: list[str] = []

    def walk(node: Any, parts: list[str]) -> None:
        if isinstance(node, str):
            keys.append(".".join(parts))
            return
        if isinstance(node, dict):
            for name, child in node.items():
                walk(child, parts + [str(name)])

    walk(_load(), [])
    result = sorted(keys)
    if prefix:
        result = [key for key in result if key.startswith(prefix)]
    return result


def iter_message_groups() -> Iterable[tuple[str, dict[str, str]]]:
    """遍历 ``messages:`` 下的消息组，供测试 / 校验使用。"""
    node = _load().get("messages")
    if not isinstance(node, dict):
        return []
    groups: list[tuple[str, dict[str, str]]] = []

    def walk(child: Any, parts: list[str]) -> None:
        if isinstance(child, dict) and any(
            isinstance(child.get(role), str)
            for role in ("system", "user", "human", "assistant", "template")
        ):
            groups.append(("messages." + ".".join(parts), child))
            return
        if isinstance(child, dict):
            for name, value in child.items():
                walk(value, parts + [str(name)])

    walk(node, [])
    return groups
