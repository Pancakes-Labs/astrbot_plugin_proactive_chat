"""智能提示词模板抽取的领域纯函数：配置读取、候选去重与提示词拼装。"""

from __future__ import annotations

import re
from typing import Any

from .config_keys import (
    PROMPT_SETTINGS_KEY,
    SMART_TEMPLATE_CONTEXT_MODE_KEY,
    SMART_TEMPLATE_SELECTION_KEY,
    SMART_TEMPLATE_TIMEOUT_KEY,
)

CONTEXT_MODE_ALL = "all"
CONTEXT_MODE_NAME = "name"

DEFAULT_SMART_TEMPLATE_ENABLED = False
DEFAULT_SMART_TEMPLATE_CONTEXT_MODE = CONTEXT_MODE_ALL
DEFAULT_SMART_TEMPLATE_TIMEOUT = 30
MIN_SMART_TEMPLATE_TIMEOUT = 15
MAX_SMART_TEMPLATE_TIMEOUT = 600

# 模板里重复出现的两段段头：全文注入时统一在开头说明一次，不逐条重复。
_KNOWN_HEADERS = frozenset({"[这次我想]", "[最终指令]"})
# 传给决策模型的历史行数与单行长度上限，控制轻量模型的上下文开销。
HISTORY_MAX_LINES = 12
HISTORY_LINE_MAX_CHARS = 200
RECENT_TEMPLATE_LIMIT = 5


def get_smart_template_settings(section: Any) -> tuple[bool, str, int]:
    """读取智能模板抽取配置，返回 (是否启用, 注入方式, 超时秒数)。"""
    settings: dict[str, Any] = {}
    if isinstance(section, dict):
        nested = section.get(PROMPT_SETTINGS_KEY)
        settings = nested if isinstance(nested, dict) else section

    enabled = settings.get(SMART_TEMPLATE_SELECTION_KEY, DEFAULT_SMART_TEMPLATE_ENABLED)
    if isinstance(enabled, str):
        enabled_flag = enabled.strip().lower() not in {"", "0", "false", "no", "off"}
    else:
        enabled_flag = bool(enabled)

    raw_mode = (
        str(
            settings.get(
                SMART_TEMPLATE_CONTEXT_MODE_KEY, DEFAULT_SMART_TEMPLATE_CONTEXT_MODE
            )
            or ""
        )
        .strip()
        .lower()
    )
    mode = (
        raw_mode
        if raw_mode in {CONTEXT_MODE_ALL, CONTEXT_MODE_NAME}
        else DEFAULT_SMART_TEMPLATE_CONTEXT_MODE
    )

    raw_timeout = settings.get(
        SMART_TEMPLATE_TIMEOUT_KEY, DEFAULT_SMART_TEMPLATE_TIMEOUT
    )
    if isinstance(raw_timeout, bool):
        timeout = DEFAULT_SMART_TEMPLATE_TIMEOUT
    else:
        try:
            timeout = int(raw_timeout)
        except (TypeError, ValueError):
            timeout = DEFAULT_SMART_TEMPLATE_TIMEOUT
    timeout = max(MIN_SMART_TEMPLATE_TIMEOUT, min(MAX_SMART_TEMPLATE_TIMEOUT, timeout))
    return enabled_flag, mode, timeout


def _body_lines(text: str) -> list[str]:
    """拆出模板正文行，剔除段头标记与空行。"""
    return [
        line.strip()
        for line in str(text or "").splitlines()
        if line.strip() and line.strip() not in _KNOWN_HEADERS
    ]


def format_candidates(pool: list[dict[str, Any]], mode: str) -> str:
    """格式化候选列表，序号从 1 开始；all 模式下对公共内容去重。"""
    items = [item for item in pool if isinstance(item, dict)]
    if not items:
        return ""
    if mode != CONTEXT_MODE_ALL:
        lines = []
        for index, item in enumerate(items, 1):
            name = str(item.get("name") or item.get("id") or "未命名模板").strip()
            lines.append(f"{index}. {name}")
        return "\n".join(lines)

    bodies = [_body_lines(str(item.get("text") or "")) for item in items]
    common: set[str] = set(bodies[0]) if len(bodies) > 1 else set()
    for body in bodies[1:]:
        common &= set(body)
    # 只提取非空公共句，避免极短重合误抽；保留首次出现顺序方便阅读。
    common_ordered: list[str] = []
    for body in bodies:
        for line in body:
            if line in common and line not in common_ordered:
                common_ordered.append(line)

    blocks: list[str] = []
    if common_ordered:
        blocks.append(
            "[所有候选共同遵循的要点]\n"
            + "\n".join(f"- {line}" for line in common_ordered)
        )
    for index, (item, body) in enumerate(zip(items, bodies), 1):
        name = str(item.get("name") or item.get("id") or "未命名模板").strip()
        diff_lines = [line for line in body if line not in common]
        detail = "\n".join(diff_lines).strip() or name
        blocks.append(f"{index}. {name}\n{detail}")
    return "\n\n".join(blocks)


def build_smart_system_prompt(mode: str) -> str:
    """生成决策模型的系统提示词。"""
    if mode == CONTEXT_MODE_ALL:
        rule = (
            "候选给出的是「名称 + 正文要点」，各候选共同遵循的要点已单独列出，"
            "不需要因为你觉得某条共同要点重要而偏向谁。"
        )
    else:
        rule = "候选只给出名称，请依据名称所表达的开口动机判断贴合度。"

    return (
        "[系统任务]\n"
        "你是主动消息插件的提示词模板抽取模型。\n"
        "请根据当前运行信息、最近聊天上下文和最近用过的模板，"
        "从候选列表中挑选一个此刻最适合用来主动开口的模板。\n\n"
        "[选择原则]\n"
        "1. 优先看当前时间、距上次开口的间隔、对话气氛与最近聊到的内容，"
        "判断此刻自然延续话题、关心对方、分享近况还是刷存在感更贴切。\n"
        "2. 尽量避开「最近已使用的模板」里列出的模板，避免连续重复同一种开口方式；"
        "只有在其他候选都明显不合适时才重复。\n"
        "3. 不要被模板篇幅长短影响；只判断动机是否契合此刻。\n"
        f"4. {rule}\n\n"
        "[输出要求]\n"
        "只输出一个候选序号（阿拉伯数字），不要输出解释、标点、括号或其它文字。\n"
        "例如选择第 3 个候选时只回复：3"
    )


def build_smart_user_prompt(
    *,
    current_time: str,
    unanswered_count: int,
    recent_templates: list[str],
    history_text: str,
    candidates_text: str,
) -> str:
    """生成决策模型的用户提示词。"""
    recent_text = "、".join(recent_templates[:RECENT_TEMPLATE_LIMIT]) or "（暂无记录）"
    return (
        "[运行信息]\n"
        f"- 当前时间：{current_time}\n"
        f"- 主动消息未回复次数：{int(unanswered_count or 0)}\n"
        f"- 最近已使用的模板（由近到远）：{recent_text}\n\n"
        "[最近聊天上下文]\n"
        f"{history_text.strip() or '（暂无可用上下文）'}\n\n"
        "[候选模板列表]\n"
        f"{candidates_text}\n\n"
        "[请只输出一个候选序号]"
    )


def parse_template_index(raw_text: Any, candidate_count: int) -> int | None:
    """从模型输出解析 1..N 的候选序号；无法识别时返回 None。"""
    if candidate_count <= 0 or raw_text is None:
        return None
    text = str(raw_text).strip()
    if text.isdigit():
        value = int(text)
        return value if 1 <= value <= candidate_count else None
    match = re.search(r"(?<!\d)(\d{1,3})(?!\d)", text)
    if not match:
        return None
    value = int(match.group(1))
    return value if 1 <= value <= candidate_count else None


__all__ = [
    "CONTEXT_MODE_ALL",
    "CONTEXT_MODE_NAME",
    "DEFAULT_SMART_TEMPLATE_CONTEXT_MODE",
    "DEFAULT_SMART_TEMPLATE_ENABLED",
    "DEFAULT_SMART_TEMPLATE_TIMEOUT",
    "HISTORY_LINE_MAX_CHARS",
    "HISTORY_MAX_LINES",
    "MAX_SMART_TEMPLATE_TIMEOUT",
    "MIN_SMART_TEMPLATE_TIMEOUT",
    "RECENT_TEMPLATE_LIMIT",
    "build_smart_system_prompt",
    "build_smart_user_prompt",
    "format_candidates",
    "get_smart_template_settings",
    "parse_template_index",
]
