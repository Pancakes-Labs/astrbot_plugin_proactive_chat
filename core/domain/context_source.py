"""上下文来源协议与模式预设。

让每个来源实现 ContextSource 协议并注册到来源表，由注册表按模式预设并行加载。

设计要点：
1. source_mode 保留为用户可见的单选配置，但降级为来源集合的别名，
   真正决定加载什么的是 MODE_PRESETS。
2. 来源产出 ContextBlock，kind 决定注入位置与是否落库。
3. order 只用于同 kind 内的稳定排序，不参与跨 kind 顺序。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from .context_block import BlockKind

# 来源名常量：MODE_PRESETS 与注册表自检共用，避免字符串散落。
SOURCE_CONVERSATION = "conversation"
SOURCE_PERSONA = "persona"
SOURCE_PLATFORM_HISTORY = "platform_history"
SOURCE_RUNTIME_FACT = "runtime_fact"

# 模式 -> 来源名集合。
# 用户配置仍是单选（不破坏既有取值与迁移），这里只做别名解析。
MODE_PRESETS: dict[str, tuple[str, ...]] = {
    "conversation_history": (
        SOURCE_CONVERSATION,
        SOURCE_PERSONA,
        SOURCE_RUNTIME_FACT,
    ),
    "platform_message_history": (
        SOURCE_CONVERSATION,
        SOURCE_PLATFORM_HISTORY,
        SOURCE_PERSONA,
        SOURCE_RUNTIME_FACT,
    ),
    "hybrid": (
        SOURCE_CONVERSATION,
        SOURCE_PLATFORM_HISTORY,
        SOURCE_PERSONA,
        SOURCE_RUNTIME_FACT,
    ),
}

# 会话类型到默认模式的映射：auto 解析结果必须与旧版完全一致。
DEFAULT_MODE_BY_SESSION_TYPE: dict[str, str] = {
    "group": "platform_message_history",
    "friend": "conversation_history",
}
FALLBACK_MODE = "conversation_history"


def resolve_mode_set(source_mode: str, session_type: str = "") -> tuple[str, ...]:
    """把 source_mode 解析为来源名集合。

    auto 或未知取值按会话类型回退：群聊用平台流水、私聊用对话历史，
    与旧版默认行为一致。
    """
    mode = str(source_mode or "").strip()
    if mode not in MODE_PRESETS:
        mode = DEFAULT_MODE_BY_SESSION_TYPE.get(session_type, FALLBACK_MODE)
    return MODE_PRESETS.get(mode, MODE_PRESETS[FALLBACK_MODE])


def normalize_mode(source_mode: str, session_type: str = "") -> str:
    """把 source_mode 归一化为一个合法模式值（用于日志与配置回写）。"""
    mode = str(source_mode or "").strip()
    if mode in MODE_PRESETS:
        return mode
    return DEFAULT_MODE_BY_SESSION_TYPE.get(session_type, FALLBACK_MODE)


def mode_label(source_mode: str) -> str:
    """模式的中文标签，日志与面板复用。"""
    return {
        "conversation_history": "对话历史",
        "platform_message_history": "平台流水",
        "hybrid": "混合模式",
    }.get(source_mode, source_mode)


def resolve_history_policy(
    source_mode: str,
    has_platform: bool,
    session_type: str = "",
) -> tuple[bool, str]:
    """决定对话历史是否参与注入，返回 (是否保留, 回退提示类型)。

    这是唯一保留的模式级策略：平台流水模式下若流水可用则不注入对话历史
    （避免同一份语境被注入两遍），其余情况一律保留。回退提示类型只用于
    在调用方打出与旧版逐字一致的告警。
    """
    mode = normalize_mode(source_mode, session_type)
    if mode == "platform_message_history":
        if has_platform:
            return False, ""
        return True, "platform_empty"
    if mode == "hybrid":
        if has_platform:
            return True, ""
        return True, "platform_empty_hybrid"
    return True, ""


@dataclass
class ContextLoadRequest:
    """一次 CONTEXT 阶段加载的入参（全程只读）。

    只携带已解析完成的会话信息，不包含任何写操作：
    定位/创建对话由 ConversationResolver 在加载之前串行完成。
    """

    session_id: str
    conversation_id: str = ""
    conversation: Any = None
    context_settings: dict[str, Any] = field(default_factory=dict)
    unanswered_count: int = 0
    session_config: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class ContextSource(Protocol):
    """上下文来源协议。

    load 必须是只读且可重入的：注册表会并行调用多个来源。
    """

    name: str
    kinds: tuple[BlockKind, ...]
    order: int
    # 必需来源失败时注册表会上抛，阶段层据此放弃本轮而不是带空上下文继续。
    required: bool

    async def load(self, request: ContextLoadRequest) -> list:
        """加载本来源的上下文块，返回 ContextBlock 列表。"""
        ...


__all__ = [
    "ContextLoadRequest",
    "ContextSource",
    "DEFAULT_MODE_BY_SESSION_TYPE",
    "FALLBACK_MODE",
    "MODE_PRESETS",
    "SOURCE_CONVERSATION",
    "SOURCE_PERSONA",
    "SOURCE_PLATFORM_HISTORY",
    "SOURCE_RUNTIME_FACT",
    "mode_label",
    "normalize_mode",
    "resolve_history_policy",
    "resolve_mode_set",
]
