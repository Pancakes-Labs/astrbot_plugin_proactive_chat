"""工具调用策略。

主动消息无人值守，默认只放开只读工具；发送动作由代理工具收集后交回
插件投递链，避免绕过分段、TTS、降级与存档。本模块只做纯策略计算，
不依赖 AstrBot，具体过滤与装配由适配层完成。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .config_keys import TOOL_SETTINGS_KEY

# 启用模式
MODE_OFF = "off"
MODE_READONLY = "readonly"
MODE_ALLOWLIST = "allowlist"
MODE_ALL = "all"

MODES: tuple[str, ...] = (MODE_OFF, MODE_READONLY, MODE_ALLOWLIST, MODE_ALL)

# 代理发送工具沿用官方名，保持模型对工具的既有认知。
PROXY_SEND_TOOL_NAME = "send_message_to_user"

# 只读安全集合：知识库检索、网络检索、文件读取与内容搜索。
READONLY_TOOLS: frozenset[str] = frozenset(
    {
        "astr_kb_search",
        "astrbot_file_read_tool",
        "astrbot_grep_tool",
        "web_search_tavily",
        "web_search_bocha",
        "web_search_brave",
        "web_search_firecrawl",
        "web_search_baidu",
        "web_search_exa",
        "tavily_extract_web_page",
        "firecrawl_extract_web_page",
        "exa_get_contents",
    }
)

# 危险工具：命令执行、文件写入、桌面控制、跨会话发送、后台任务、技能变更。
# 无人值守场景一律不放开，即便模式为 all 也需显式登记到 allowed_tools。
DANGEROUS_TOOLS: frozenset[str] = frozenset(
    {
        PROXY_SEND_TOOL_NAME,
        "get_group_message_history",
        "future_task",
        "astrbot_file_write_tool",
        "astrbot_file_edit_tool",
        "astrbot_upload_file",
        "astrbot_download_file",
        "astrbot_shell_session",
        "astrbot_execute_shell",
        "astrbot_execute_ipython",
        "astrbot_execute_python",
        "astrbot_execute_browser",
        "astrbot_execute_browser_batch",
        "astrbot_run_browser_skill",
        "astrbot_cua_screenshot",
        "astrbot_cua_mouse_click",
        "astrbot_cua_keyboard_type",
        "astrbot_create_skill_payload",
        "astrbot_create_skill_candidate",
        "astrbot_promote_skill_candidate",
        "astrbot_rollback_skill_release",
        "astrbot_sync_skill_release",
        "astrbot_annotate_execution",
    }
)

# 前缀兜底：新版可能新增同类工具，按前缀一并按危险处理。
DANGEROUS_PREFIXES: tuple[str, ...] = (
    "astrbot_execute_",
    "astrbot_shell_",
    "astrbot_cua_",
    "astrbot_upload_",
    "astrbot_download_",
    "astrbot_create_",
    "astrbot_promote_",
    "astrbot_rollback_",
    "astrbot_sync_",
    "astrbot_annotate_",
)

DEFAULT_MAX_STEPS = 8
DEFAULT_TOOL_CALL_TIMEOUT = 60
DEFAULT_TOTAL_BUDGET_SECONDS = 600.0


def is_dangerous(name: str) -> bool:
    """判断工具是否属于危险集合或其前缀。"""
    if not name:
        return False
    if name in DANGEROUS_TOOLS:
        return True
    return any(name.startswith(prefix) for prefix in DANGEROUS_PREFIXES)


def is_readonly_safe(name: str) -> bool:
    """判断工具是否属于预置的只读安全集合。"""
    return bool(name) and name in READONLY_TOOLS


@dataclass(frozen=True)
class ToolPolicy:
    """一次链式工具调用的策略取值。"""

    enabled: bool = True
    mode: str = MODE_READONLY
    allowed_tools: tuple[str, ...] = ()
    denied_tools: tuple[str, ...] = ()
    max_steps: int = DEFAULT_MAX_STEPS
    tool_call_timeout: int = DEFAULT_TOOL_CALL_TIMEOUT
    total_budget_seconds: float = DEFAULT_TOTAL_BUDGET_SECONDS
    streaming: bool = False
    expose_send_tool: bool = True
    archive_tool_trace: bool = True

    @property
    def exposes_send_tool(self) -> bool:
        """是否挂载代理发送工具。"""
        return self.enabled and self.expose_send_tool and self.mode != MODE_OFF

    @property
    def loop_enabled(self) -> bool:
        """是否具备运行工具循环的基础条件（不含框架能力判定）。"""
        return self.enabled and self.mode != MODE_OFF

    def contract_enabled(self, framework_supported: bool = True) -> bool:
        """提示词工具契约是否应启用。"""
        return (
            bool(framework_supported) and self.loop_enabled and self.exposes_send_tool
        )

    @classmethod
    def from_session_config(cls, session_config: Any) -> ToolPolicy:
        """从会话配置解析策略，非法值一律回落默认。"""
        raw: dict[str, Any] = {}
        if isinstance(session_config, dict):
            value = session_config.get(TOOL_SETTINGS_KEY)
            if isinstance(value, dict):
                raw = value

        mode = str(raw.get("mode") or MODE_READONLY).strip().lower()
        if mode not in MODES:
            mode = MODE_READONLY

        return cls(
            enabled=_as_bool(raw.get("enabled"), True),
            mode=mode,
            allowed_tools=_as_name_tuple(raw.get("allowed_tools")),
            denied_tools=_as_name_tuple(raw.get("denied_tools")),
            max_steps=_as_int(raw.get("max_steps"), DEFAULT_MAX_STEPS, 1),
            tool_call_timeout=_as_int(
                raw.get("tool_call_timeout"), DEFAULT_TOOL_CALL_TIMEOUT, 5
            ),
            total_budget_seconds=_as_float(
                raw.get("total_budget_seconds"), DEFAULT_TOTAL_BUDGET_SECONDS, 10.0
            ),
            streaming=_as_bool(raw.get("streaming"), False),
            expose_send_tool=_as_bool(raw.get("expose_send_tool"), True),
            archive_tool_trace=_as_bool(raw.get("archive_tool_trace"), True),
        )

    def select(self, available: list[str]) -> list[str]:
        """按策略从可用工具名里筛出本轮允许暴露的工具。"""
        if not self.enabled or self.mode == MODE_OFF:
            return []

        denied = set(self.denied_tools)
        selected: list[str] = []
        for name in available:
            if not name or name in denied:
                continue
            if name == PROXY_SEND_TOOL_NAME:
                # 发送工具由代理替代，原工具永不直接暴露。
                continue
            if not self._accept(name):
                continue
            selected.append(name)
        return selected

    def _accept(self, name: str) -> bool:
        """单个工具的准入判定。"""
        if is_dangerous(name):
            return False
        if self.mode == MODE_ALLOWLIST:
            return name in self.allowed_tools
        if self.mode == MODE_ALL:
            return True
        # readonly：只读安全集合与用户显式登记的额外工具，危险工具已在上方拦截。
        return is_readonly_safe(name) or name in self.allowed_tools


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "1", "yes", "y", "on"}:
            return True
        if normalized in {"false", "0", "no", "n", "off", ""}:
            return False
    return default


def _as_int(value: Any, default: int, minimum: int = 1) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(parsed, minimum)


def _as_float(value: Any, default: float, minimum: float = 1.0) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return max(parsed, minimum)


def _as_name_tuple(value: Any) -> tuple[str, ...]:
    """把配置里的名称列表归一为去空去重的元组。"""
    if isinstance(value, str):
        items = value.replace("，", ",").split(",")
    elif isinstance(value, (list, tuple, set)):
        items = list(value)
    else:
        return ()

    names: list[str] = []
    for item in items:
        name = str(item or "").strip()
        if name and name not in names:
            names.append(name)
    return tuple(names)


__all__ = [
    "DANGEROUS_PREFIXES",
    "DANGEROUS_TOOLS",
    "DEFAULT_MAX_STEPS",
    "DEFAULT_TOOL_CALL_TIMEOUT",
    "DEFAULT_TOTAL_BUDGET_SECONDS",
    "MODE_ALL",
    "MODE_ALLOWLIST",
    "MODE_OFF",
    "MODE_READONLY",
    "MODES",
    "PROXY_SEND_TOOL_NAME",
    "READONLY_TOOLS",
    "TOOL_SETTINGS_KEY",
    "ToolPolicy",
    "is_dangerous",
    "is_readonly_safe",
]
