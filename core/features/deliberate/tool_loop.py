"""DELIBERATE 阶段：链式工具调用。

优先级高于单轮生成，成功时独占本轮产出；任何不满足条件或产出不可用
的情况都静默放行，由单轮生成兜底，因此旧行为始终可用。
"""

from __future__ import annotations

from typing import Any

from astrbot.api import logger

from ...domain.domain_enums import HookPoint, StageResult
from ...domain.media_policy import text_of
from ...pipeline.stage_protocol import BaseStage
from ...services.tool_loop_service import SUPPRESSED


class ToolLoopStage(BaseStage):
    """链式工具调用阶段。"""

    name = "tool_loop_stage"
    hook = HookPoint.DELIBERATE
    # 必须小于单轮生成，才能在其之前拿到本轮产出。
    priority = 5

    def __init__(self, orchestrator: Any) -> None:
        self.orchestrator = orchestrator

    async def handle(self, ctx) -> StageResult:
        """执行工具循环；未产出时放行给单轮生成。"""
        plugin = self.orchestrator.plugin
        service = getattr(plugin, "tool_loop_service", None)
        if service is None:
            return StageResult.CONTINUE

        session_config = plugin.config_service.get_session_config(ctx.session_id) or {}
        if not service.policy_for(session_config).enabled:
            return StageResult.CONTINUE

        final_user_prompt = ctx.prompts.merge_text()
        if not final_user_prompt.strip():
            logger.debug("[主动消息] 提示词为空，跳过工具循环喵。")
            return StageResult.CONTINUE

        trace: dict = {}
        ctx.report.llm_attempts += 1
        outcome = await service.generate(
            session_id=ctx.session_id,
            session_config=session_config,
            history_messages=ctx.history,
            system_prompt=ctx.system_prompt,
            final_user_prompt=final_user_prompt,
            extra_parts=ctx.prompts.extra_parts,
            event=ctx.event,
            conversation=ctx.conversation,
            trace=trace,
        )
        if outcome is SUPPRESSED:
            ctx.report.outcome_code = "suppressed_by_hook"
            logger.debug("[主动消息] 本轮内容被钩子抑制，结束本次主动消息喵。")
            ctx.abort("suppressed_by_hook")
            return StageResult.STOP

        if outcome is None:
            ctx.report.gen_mode = "tool_loop_fallback"
            ctx.report.detail_text = str(trace.get("error") or "")
            logger.debug("[主动消息] 工具循环未产出，交由单轮生成兜底喵。")
            return StageResult.CONTINUE

        # final_user_prompt 已由服务层按 Runner 实际收到的提示词回填，
        # 这里只在缺失时才用阶段层的原始值兜底，避免归档与实际不符。
        if not outcome.final_user_prompt:
            outcome.final_user_prompt = final_user_prompt
        outcome.provider_id = str(trace.get("provider_id") or "")
        ctx.outcome = outcome
        rep = ctx.report
        rep.gen_mode = "tool_loop"
        rep.provider_id = str(outcome.provider_id or trace.get("provider_id") or "")
        rep.model_name = str(outcome.model or trace.get("model") or "")
        rep.fallback_index = int(
            outcome.fallback_index or trace.get("fallback_index") or 0
        )
        rep.failures_count = len(outcome.failures or trace.get("failures") or [])
        rep.tool_calls_count = int(
            trace.get("tool_call_count", len(outcome.tool_calls)) or 0
        )
        rep.tool_rounds = int(getattr(outcome, "tool_rounds", 0) or 0)
        rep.tool_names = list(
            trace.get("tool_names")
            or [
                str(getattr(record, "name", "") or "-")
                for record in list(outcome.tool_calls or [])
            ]
        )
        rep.generated_chars = len(outcome.text) or sum(
            len(text_of(comp)) for comp in (outcome.chain or [])
        )
        rep.chain_components = len(outcome.chain)
        logger.debug(
            f"[主动消息] 链式工具调用已产出喵：工具调用 {len(outcome.tool_calls)} 条，"
            f"正文 {len(outcome.text)} 字，组件 {len(outcome.chain)} 个。"
        )
        return StageResult.CONTINUE


class ToolLoopFeature:
    """DELIBERATE 阶段功能（链式工具调用）。"""

    name = "tool_loop_feature"

    def __init__(self, orchestrator: Any) -> None:
        self.orchestrator = orchestrator

    def register(self, registry) -> None:
        registry.add_stage(
            hook=HookPoint.DELIBERATE,
            stage=ToolLoopStage(self.orchestrator),
            priority=5,
        )


__all__ = ["ToolLoopFeature", "ToolLoopStage"]
