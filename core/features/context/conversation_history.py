"""上下文来源：AstrBot 对话历史。

产出 STABLE_HISTORY 块。这部分内容会参与模型侧的稳定前缀，
因此来源顺序与内容都必须保持稳定，不能掺入时间等易变信息。
"""

from __future__ import annotations

from ...adapters.astrbot_conversation import load_conversation_history
from ...domain.context_block import BlockKind, ContextBlock
from ...domain.context_source import SOURCE_CONVERSATION, ContextLoadRequest


class ConversationSource:
    """读取当前对话的历史消息。"""

    name = SOURCE_CONVERSATION
    kinds = (BlockKind.STABLE_HISTORY,)
    order = 10
    # 历史读取失败时不应带空上下文继续生成。
    required = True

    async def load(self, request: ContextLoadRequest) -> list[ContextBlock]:
        history = await load_conversation_history(request.conversation)
        return [
            ContextBlock(
                kind=BlockKind.STABLE_HISTORY,
                content=list(history or []),
                source=self.name,
                metadata={"count": len(history or [])},
            )
        ]


__all__ = ["ConversationSource"]
