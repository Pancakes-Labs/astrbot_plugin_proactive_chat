"""上下文来源：运行时事实。

产出 RUNTIME_FACT 块，内容是一份纯数据字典（不落库）。

这里刻意只给事实、不做渲染：是否渲染、如何渲染、以及模板里已有占位符
就不重复注入的去重规则，全部由 PROMPT 阶段统一决定。
"""

from __future__ import annotations

from typing import Any

from ...domain.context_block import BlockKind, ContextBlock
from ...domain.context_source import SOURCE_RUNTIME_FACT, ContextLoadRequest


class RuntimeFactSource:
    """收集每轮都会变化的运行时事实。"""

    name = SOURCE_RUNTIME_FACT
    kinds = (BlockKind.RUNTIME_FACT,)
    order = 50

    def __init__(self, context_service: Any) -> None:
        self.context_service = context_service

    async def load(self, request: ContextLoadRequest) -> list[ContextBlock]:
        plugin = self.context_service.plugin
        session_config = request.session_config or {}
        facts: dict[str, Any] = {
            "unanswered_count": int(request.unanswered_count or 0),
            "session_type": str(session_config.get("_session_type") or ""),
            "timezone": plugin.timezone,
        }
        return [
            ContextBlock(
                kind=BlockKind.RUNTIME_FACT,
                content=facts,
                source=self.name,
            )
        ]


__all__ = ["RuntimeFactSource"]
