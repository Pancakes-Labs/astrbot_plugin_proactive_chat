"""上下文来源：运行时事实。

产出 RUNTIME_FACT 块，内容是一份纯数据字典（不落库）。

这里刻意只给事实、不做渲染：是否渲染、如何渲染、以及模板里已有占位符
就不重复注入的去重规则，全部由 PROMPT 阶段统一决定。
"""

from __future__ import annotations

import time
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
            "silence_seconds": self._silence_seconds(plugin, request.session_id),
            "last_band": self._last_band(plugin, request.session_id),
        }
        return [
            ContextBlock(
                kind=BlockKind.RUNTIME_FACT,
                content=facts,
                source=self.name,
            )
        ]

    @staticmethod
    def _silence_seconds(plugin: Any, session_id: str) -> float:
        """距上次用户发言的秒数；没有记录时返回 -1 表示未知。"""
        last_time = 0.0
        try:
            last_time = float(plugin.last_message_times.get(session_id, 0) or 0)
        except (TypeError, ValueError):
            last_time = 0.0
        if last_time <= 0:
            payload = plugin.session_data.get(session_id)
            if isinstance(payload, dict):
                try:
                    last_time = float(payload.get("last_message_time", 0) or 0)
                except (TypeError, ValueError):
                    last_time = 0.0
        if last_time <= 0:
            return -1.0
        # 时钟回拨或未来时间一律按 0 处理，避免出现负时长。
        return max(time.time() - last_time, 0.0)

    @staticmethod
    def _last_band(plugin: Any, session_id: str) -> str:
        """上一轮模型自报的调度档位；没有记录时返回空串。"""
        payload = plugin.session_data.get(session_id)
        if not isinstance(payload, dict):
            return ""
        value = payload.get("last_schedule_band")
        return str(value or "")


__all__ = ["RuntimeFactSource"]
