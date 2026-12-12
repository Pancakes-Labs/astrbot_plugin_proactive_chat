"""上下文来源清单。

新增来源只需在 build_default_context_sources 里追加一行：
来源实现放在本目录，注册表与流水线主干都不需要改动。

清单工厂放在 features 层，是为了让 services 层能够惰性导入它，
又不至于在模块加载期形成 services -> features 的循环依赖。
"""

from __future__ import annotations

from typing import Any

from .conversation_history import ConversationSource
from .persona_source import PersonaSource
from .platform_history_source import PlatformHistorySource
from .runtime_fact_source import RuntimeFactSource


def build_default_context_sources(context_service: Any) -> list:
    """构建默认上下文来源清单（按注册顺序排列，最终顺序以 order 为准）。"""
    return [
        ConversationSource(),
        PlatformHistorySource(context_service),
        PersonaSource(context_service),
        RuntimeFactSource(context_service),
    ]


__all__ = ["build_default_context_sources"]
