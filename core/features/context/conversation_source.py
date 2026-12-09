"""CONTEXT 阶段：按来源注册表装配上下文。

执行顺序：
1. ConversationResolver 串行定位/创建对话（唯一的写操作）；
2. ContextSourceRegistry 并行加载各来源（全只读）；
3. 预算总量兜底；
4. 按来源写入 ctx.contexts。

模式只影响有哪些来源参与和对话历史是否参与注入，
主干不再出现按 source_mode 展开的 if/else 分支。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from astrbot.api import logger

from ...domain.context_block import BlockKind, ContextBlock
from ...domain.context_source import mode_label, normalize_mode
from ...domain.domain_enums import HookPoint, StageResult
from ...pipeline.stage_protocol import BaseStage


class ContextStage(BaseStage):
    """上下文准备阶段。"""

    name = "context_stage"
    hook = HookPoint.CONTEXT
    priority = 10

    def __init__(self, orchestrator: Any) -> None:
        self.orchestrator = orchestrator

    async def handle(self, ctx) -> StageResult:
        plugin = self.orchestrator.plugin
        context_service = plugin.context_service

        # ---- 1. 定位对话（串行，唯一写操作） ----
        target = await context_service.conversation_resolver.resolve(ctx.session_id)
        if target is None:
            ctx.abort("context_prepare_failed")
            return StageResult.RESCHEDULE

        effective_session_id = target.session_id
        session_config = (
            plugin.config_service.get_session_config(effective_session_id) or {}
        )
        context_settings = context_service.get_context_settings(effective_session_id)

        # ---- 2~3. 并行加载各来源 + 预算兜底 ----
        blocks, sources_meta, include_history, trimmed = (
            await context_service.load_context_blocks(
                session_id=effective_session_id,
                conversation=target.conversation,
                conversation_id=target.conversation_id,
                unanswered_count=int(ctx.unanswered_count or 0),
                session_config=session_config,
                context_settings=context_settings,
            )
        )
        if trimmed:
            sources_meta["_total"] = {
                **sources_meta.get("_total", {}),
                "trimmed": True,
            }

        # ---- 4. 人格缺失判定 ----
        persona_block = _find(blocks, BlockKind.SYSTEM_PROMPT)
        persona = persona_block.metadata.get("persona") if persona_block else None
        if persona_block is not None and persona_block.metadata.get("fatal"):
            logger.error("[主动消息] 呜喵？！关键错误喵：无法加载任何人格设定，放弃喵。")
            ctx.abort("context_prepare_failed")
            return StageResult.RESCHEDULE

        # ---- 5. 模式策略 + 人格预设对话前置 ----
        ctx.contexts.include_history = include_history
        _prepend_begin_dialogs(blocks, persona)
        self._log_fallback(context_settings, sources_meta, blocks)

        # ---- 6. 装配进 ctx ----
        self._replace_blocks(ctx, context_service, blocks, sources_meta)
        _expose_platform_meta(ctx, sources_meta)

        if persona is not None and getattr(persona, "disabled", False):
            logger.info(
                f"[主动消息] {plugin.session_service.get_session_log_str(effective_session_id)} 已禁用插件人格注入喵。"
            )

        # 会话标识最终确定后再次规范化，确保事件构造、last_message_times 与
        # session_data 读取键全局一致（与旧实现完全相同）。
        request_session_id = plugin.session_service.normalize_session_id(
            effective_session_id
        )
        ctx.conversation_id = target.conversation_id
        ctx.conversation = target.conversation
        ctx.persona = persona
        ctx.session_id = request_session_id
        ctx.session = plugin.session_service.build_session_key(request_session_id)
        ctx.event = plugin.sender_service.build_proactive_event(request_session_id)

        # 记录任务开始状态快照，用于检测 LLM 生成窗口内是否出现用户新消息。
        ctx.start_state = {
            "last_message_time": plugin.last_message_times.get(request_session_id, 0),
            "unanswered_count": ctx.unanswered_count,
            "timestamp": time.time(),
        }

        _log_summary(effective_session_id, context_settings, sources_meta, blocks)
        _track_prepared(plugin, ctx, session_config, target)
        logger.debug("[主动消息] 上下文准备完成喵。")
        return StageResult.CONTINUE

    # ------------------------------------------------------------------
    def _replace_blocks(
        self,
        ctx,
        context_service: Any,
        blocks: list[ContextBlock],
        sources_meta: dict[str, dict[str, Any]],
    ) -> None:
        """清掉本阶段各来源上一次的产物，再写入本次结果。

        只移除注册表内各来源写的块，保留其他 CONTEXT 阶段（更高优先级）
        写入的块，避免误删它们的结果。
        """
        for source_name in context_service.source_registry.names():
            ctx.contexts.remove_by_source(source_name)
        ctx.contexts.sources_meta = dict(sources_meta)
        for block in blocks:
            ctx.add_context(block)

    def _log_fallback(
        self,
        context_settings: dict[str, Any],
        sources_meta: dict[str, dict[str, Any]],
        blocks: list[ContextBlock],
    ) -> None:
        """平台流水不可用时，输出与旧实现逐字一致的回退告警。"""
        platform_meta = sources_meta.get("platform_history")
        if not platform_meta:
            return
        if int(platform_meta.get("injected_count", 0) or 0) > 0:
            return

        mode = normalize_mode(
            context_settings.get("source_mode", "auto"),
            context_settings.get("_session_type", ""),
        )
        if mode not in ("platform_message_history", "hybrid"):
            return

        conversation_count = _pure_history_count(blocks)
        if mode == "platform_message_history":
            logger.warning(
                f"[主动消息] 平台流水模式下没有读取到平台流水，已回退为对话历史，共 {conversation_count} 条喵。"
            )
        else:
            logger.warning(
                f"[主动消息] 混合模式下没有读取到平台流水，因此仅使用对话历史，共 {conversation_count} 条喵。"
            )


# ----------------------------------------------------------------------
# 纯函数辅助
# ----------------------------------------------------------------------
def _find(blocks: list[ContextBlock], kind: BlockKind) -> ContextBlock | None:
    """按类型取首个块（按来源顺序）。"""
    matched = [block for block in blocks if block.kind is kind]
    matched.sort(key=lambda b: (b.metadata.get("order", 0), b.source))
    return matched[0] if matched else None


def _pure_history_count(blocks: list[ContextBlock]) -> int:
    """纯对话历史条数（不含人格预设对话）。"""
    block = _find(blocks, BlockKind.STABLE_HISTORY)
    if block is None:
        return 0
    count = block.metadata.get("count")
    if isinstance(count, int):
        return count
    return len(block.content) if isinstance(block.content, list) else 0


def _prepend_begin_dialogs(blocks: list[ContextBlock], persona: Any) -> None:
    """把人格卡自带的示例对话前置进历史块。

    旧实现是在组装结果上直接前置；这里改在历史块内前置，
    并保留 metadata.count 为纯历史条数，日志与遥测才不会被预设对话污染。
    """
    if persona is None:
        return
    begin_dialogs = getattr(persona, "begin_dialogs", None)
    if not begin_dialogs:
        return

    for index, block in enumerate(blocks):
        if block.kind is not BlockKind.STABLE_HISTORY:
            continue
        current = block.content if isinstance(block.content, list) else []
        blocks[index] = ContextBlock(
            kind=block.kind,
            content=list(begin_dialogs) + list(current),
            source=block.source,
            metadata={**block.metadata, "begin_dialogs": len(begin_dialogs)},
        )
        return


def _expose_platform_meta(
    ctx, sources_meta: dict[str, dict[str, Any]]
) -> None:
    """把流水元信息挂到 ctx 上，供 PROMPT 阶段读取条数与最后发言时间。"""
    platform_meta = sources_meta.get("platform_history") or {}
    ctx.platform_history_injected_count = int(
        platform_meta.get("injected_count", 0) or 0
    )
    ctx.platform_history_last_time = str(platform_meta.get("last_time") or "")


def _log_summary(
    session_id: str,
    context_settings: dict[str, Any],
    sources_meta: dict[str, dict[str, Any]],
    blocks: list[ContextBlock],
) -> None:
    """输出与旧实现逐字一致的汇总日志，保证排障体验不退化。"""
    conversation_count = _pure_history_count(blocks)
    platform_meta = sources_meta.get("platform_history") or {}
    mode = normalize_mode(
        context_settings.get("source_mode", "auto"),
        context_settings.get("_session_type", ""),
    )
    logger.info(
        f"[主动消息] 上下文注入来源：{mode_label(mode)}，读取到对话历史 {conversation_count} 条，"
        f"平台流水原始记录 {platform_meta.get('records_count', 0)} 条，注入上下文 {platform_meta.get('injected_count', 0)} 条，"
        f"平台流水上下文长度 {platform_meta.get('chars', 0)} 字喵。"
    )


def _track_prepared(
    plugin,
    ctx,
    session_config: dict[str, Any],
    target: Any,
) -> None:
    """上报上下文准备结果，字段口径与旧实现一致。"""
    if not (plugin.telemetry and plugin.telemetry.enabled):
        return

    persona = ctx.persona
    begin_count = getattr(persona, "begin_dialog_count", 0) if persona else 0
    try:
        begin_count = int(begin_count or 0)
    except Exception:
        begin_count = 0

    pure_count = _pure_history_count(list(ctx.contexts.merged(BlockKind.STABLE_HISTORY)))

    plugin._track_task(
        asyncio.create_task(
            plugin.telemetry.track_feature(
                "llm_context_prepared",
                {
                    "history_count": len(ctx.history),
                    "conversation_history_count": pure_count,
                    "begin_dialog_count": begin_count,
                    "context_source_mode": (
                        session_config.get("context_settings", {}) or {}
                    ).get("source_mode", ""),
                    "has_persona": bool(ctx.system_prompt),
                    "persona_source": (
                        getattr(persona, "source", "") if persona else ""
                    ),
                    "has_platform_context": bool(ctx.platform_context),
                    "is_new_conversation": bool(target.created),
                },
            )
        )
    )


class ConversationSourceFeature:
    """CONTEXT 阶段功能（上下文来源注册表）。"""

    name = "conversation_source_feature"

    def __init__(self, orchestrator: Any) -> None:
        self.orchestrator = orchestrator

    def register(self, registry) -> None:
        registry.add_stage(
            hook=HookPoint.CONTEXT,
            stage=ContextStage(self.orchestrator),
            priority=10,
        )


__all__ = ["ContextStage", "ConversationSourceFeature"]
