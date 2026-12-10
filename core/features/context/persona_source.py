"""上下文来源：人格系统提示词。

产出 SYSTEM_PROMPT 块。人格解析本身是只读的，因此可以和历史读取并行。

解析失败与显式禁用必须区分：
- 显式禁用：产出空内容但不算失败，本轮继续使用空系统提示词。
- 解析不到任何提示词：标记 fatal，由调用方放弃本轮（与原行为一致）。
"""

from __future__ import annotations

from typing import Any

from ...domain.context_block import BlockKind, ContextBlock
from ...domain.context_source import SOURCE_PERSONA, ContextLoadRequest


class PersonaSource:
    """解析本轮生效的人格。"""

    name = SOURCE_PERSONA
    kinds = (BlockKind.SYSTEM_PROMPT,)
    order = 30
    # 人格解析异常必须中止本轮，不能被空块冒充成人格为空。
    required = True

    def __init__(self, context_service: Any) -> None:
        self.context_service = context_service

    async def load(self, request: ContextLoadRequest) -> list[ContextBlock]:
        persona = await self.context_service.resolve_persona(
            request.session_id, request.conversation
        )
        metadata = {
            "persona": persona,
            "disabled": bool(persona.disabled),
            "fatal": not persona.disabled and not persona.system_prompt,
        }
        return [
            ContextBlock(
                kind=BlockKind.SYSTEM_PROMPT,
                content=persona.system_prompt or "",
                source=self.name,
                metadata=metadata,
            )
        ]


__all__ = ["PersonaSource"]
