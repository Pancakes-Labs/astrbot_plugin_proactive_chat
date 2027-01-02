"""对话定位器。

从 CONTEXT 阶段拆出的第一步：定位会话当前对话，缺失时创建。
这是整条上下文链路里唯一的写操作，因此串行执行且先于并行加载。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from astrbot.api import logger


@dataclass
class ConversationTarget:
    """定位结果。"""

    session_id: str = ""
    conversation_id: str = ""
    conversation: Any = None
    created: bool = False


class ConversationResolver:
    """定位（必要时创建）会话对话。"""

    def __init__(self, context_service: Any) -> None:
        self.context_service = context_service
        self.plugin = context_service.plugin

    async def resolve(self, session_id: str) -> ConversationTarget | None:
        """定位对话；无法定位且创建失败时返回 None，由调用方重调度。"""
        plugin = self.plugin

        # 原始 UMO 与规范化 UMO 都作为候选，兼容历史键漂移。
        candidate_session_ids = [session_id]
        try:
            normalized_session_id = plugin.session_service.normalize_session_id(
                session_id
            )
        except Exception:
            normalized_session_id = session_id

        if normalized_session_id and normalized_session_id not in candidate_session_ids:
            candidate_session_ids.append(normalized_session_id)

        conv_id = None
        effective_session_id = session_id
        for candidate in candidate_session_ids:
            try:
                conv_id = (
                    await plugin.context.conversation_manager.get_curr_conversation_id(
                        candidate
                    )
                )
            except Exception as e:  # noqa: BLE001 - 读失败按无对话处理，走重调度
                logger.warning(f"[主动消息] 读取对话 ID 失败，按无对话处理喵: {e}")
                return None
            if conv_id:
                effective_session_id = candidate
                break

        created = False
        if not conv_id:
            logger.debug(
                f"[主动消息] {plugin.session_service.get_session_log_str(session_id)} 是新会话，尝试创建新对话喵。"
            )
            try:
                conv_id = await plugin.context.conversation_manager.new_conversation(
                    session_id
                )
                created = True
                logger.debug(f"[主动消息] 新对话创建成功喵，ID: {conv_id}")
            except Exception as e:
                logger.error(f"[主动消息] 创建新对话失败喵: {e}", exc_info=True)
                return None

        if not conv_id:
            logger.warning(
                f"[主动消息] 无法获取或创建 {plugin.session_service.get_session_log_str(session_id)} 的对话 ID，跳过本次任务喵。"
            )
            return None

        try:
            conversation = await plugin.context.conversation_manager.get_conversation(
                effective_session_id, conv_id
            )
        except Exception as e:  # noqa: BLE001 - 读失败按无对话处理，走重调度
            logger.warning(f"[主动消息] 读取对话内容失败，本轮跳过喵: {e}")
            return None
        return ConversationTarget(
            session_id=effective_session_id,
            conversation_id=conv_id,
            conversation=conversation,
            created=created,
        )


__all__ = ["ConversationResolver", "ConversationTarget"]
