"""上下文来源：平台聊天流水。

产出 TEMP_REFERENCE 块（不落库）。内部的读取与裁剪逻辑完全沿用
ContextService 的既有实现，保证注入条数、截断提示、回退语义逐字不变。

注意：多个 user_id 候选的读取保持串行。message_history_manager 的并发
安全性未做约定，为这点延迟冒险不值得。
"""

from __future__ import annotations

from typing import Any

from ...domain.context_block import BlockKind, ContextBlock
from ...domain.context_source import SOURCE_PLATFORM_HISTORY, ContextLoadRequest
from ...domain.session_key import is_group_umo


class PlatformHistorySource:
    """读取并格式化平台聊天流水。"""

    name = SOURCE_PLATFORM_HISTORY
    kinds = (BlockKind.TEMP_REFERENCE,)
    order = 40

    def __init__(self, context_service: Any) -> None:
        self.context_service = context_service

    async def load(self, request: ContextLoadRequest) -> list[ContextBlock]:
        settings = request.context_settings or {}

        (
            records,
            records_count,
        ) = await self.context_service.load_platform_message_history_records(
            session_id=request.session_id,
            limit=int(settings.get("platform_history_count", 50) or 0),
        )
        (
            content,
            injected_count,
            chars,
            last_time,
        ) = self.context_service.format_platform_history_as_context(
            records,
            include_bot_messages=bool(settings.get("include_bot_messages", True)),
            bot_identifiers=settings.get("bot_identifiers"),
            max_chars=int(settings.get("platform_history_body_max_chars", 0) or 0),
            context_settings=settings,
            unanswered_count=request.unanswered_count,
            is_group_session=_is_group(request.session_id),
        )

        metadata: dict[str, Any] = {
            "records_count": records_count,
            "injected_count": injected_count,
            "chars": chars,
            # 取实际采用记录的末条，避免占位符指向被过滤掉的消息。
            "last_time": _last_time_label(last_time),
            # 流水按时间从旧到新排列：预算部分截断必须保留尾部（最新内容）。
            "truncate_tail": True,
        }
        return [
            ContextBlock(
                kind=BlockKind.TEMP_REFERENCE,
                content=content or "",
                source=self.name,
                metadata=metadata,
            )
        ]


def _is_group(session_id: str) -> bool:
    """判断会话是否为群聊，供流水模板回退选择。"""
    return is_group_umo(session_id)


def _last_time_label(value: Any) -> str:
    """把最后一条采用记录的时间归一化为字符串，供占位符使用。"""
    if value is None:
        return ""
    return str(value or "")


__all__ = ["PlatformHistorySource"]
