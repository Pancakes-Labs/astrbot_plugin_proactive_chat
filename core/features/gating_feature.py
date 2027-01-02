"""GATE 阶段默认功能：启用/免打扰/未回复上限校验。"""

from __future__ import annotations

import asyncio
from typing import Any

from astrbot.api import logger

from ..domain.domain_enums import HookPoint, StageResult
from ..domain.unanswered_counter import (
    REASON_MISSING_WITH_HISTORY,
    is_unanswered_limit_enabled,
    mark_untrusted,
    reaches_max_unanswered,
    resolve_unanswered_state,
)
from ..pipeline.stage_protocol import BaseStage


class GatingStage(BaseStage):
    """准入校验阶段。"""

    name = "gating_stage"
    hook = HookPoint.GATE
    priority = 10

    def __init__(self, orchestrator: Any) -> None:
        self.orchestrator = orchestrator

    async def handle(self, ctx) -> StageResult:
        """执行准入校验：免打扰 / 会话禁用 / 未回复上限。

        不满足条件时按原因记录日志并中止流水线（RESCHEDULE 或 STOP）。
        """
        plugin = self.orchestrator.plugin
        session_id = ctx.session_id

        is_allowed, block_reason = await self.orchestrator.is_chat_allowed(session_id)
        if not is_allowed:
            # 免打扰、会话禁用、配置缺失等应重新调度；其余原因统一提示。
            ctx.report.outcome_code = block_reason
            if block_reason == "quiet_hours":
                logger.debug("[主动消息] 当前为免打扰时段，跳过并重新调度喵。")
            elif block_reason == "session_disabled":
                logger.debug(
                    f"[主动消息] {plugin.session_service.get_session_log_str(session_id)} 已被禁用，跳过并重新调度喵。"
                )
            elif block_reason == "session_config_missing":
                logger.debug(
                    f"[主动消息] {plugin.session_service.get_session_log_str(session_id)} 未命中有效会话配置，跳过并重新调度喵。"
                )
            else:
                logger.debug(
                    f"[主动消息] {plugin.session_service.get_session_log_str(session_id)} 当前不满足触发条件（原因: {block_reason}），跳过并重新调度喵。"
                )
            ctx.abort(block_reason)
            return StageResult.RESCHEDULE

        session_config = plugin.config_service.get_session_config(session_id)
        if not session_config:
            # 配置缺失：终止本次流程，不再重调度。
            ctx.report.outcome_code = "session_config_missing"
            ctx.abort("session_config_missing")
            return StageResult.STOP

        schedule_conf = session_config.get("schedule_settings", {})
        # 在锁内读取未回复计数并与上限比较。
        async with plugin.data_lock:
            session_info = plugin.session_data.get(session_id)
            state = resolve_unanswered_state(session_info)
            unanswered_count = state.count
            max_unanswered = schedule_conf.get("max_unanswered_times", 3)
            # 计数不可信且上限启用：无法证明未达上限，保守暂停并提示人工确认。
            # 同时在锁内落盘显式标记，避免本会话被重新排期后痕迹消失、判定失效。
            if (
                state.reason == REASON_MISSING_WITH_HISTORY
                and is_unanswered_limit_enabled(max_unanswered)
            ):
                # 本轮不会生成，预选随之作废。与计数标记合并成一次落盘，
                # 否则重启后旧预选会从磁盘复活，再次挂到已停发的会话上。
                changed = self._discard_preset(plugin, session_id)
                if mark_untrusted(session_info) or changed:
                    await plugin.storage_service.save_data()
                logger.warning(
                    f"[主动消息] {plugin.session_service.get_session_log_str(session_id, session_config)} 的未回复计数缺失，"
                    "但存在历史调度痕迹，本次主动消息暂停，请人工确认是否已达上限喵。"
                )
                ctx.report.outcome_code = "untrusted_unanswered_count"
                ctx.abort("untrusted_unanswered_count")
                return StageResult.STOP
            if reaches_max_unanswered(state, max_unanswered):
                logger.debug(
                    f"[主动消息] {plugin.session_service.get_session_log_str(session_id, session_config)} 的未回复次数 ({unanswered_count}) 已达到上限 ({max_unanswered})，暂停主动消息喵。"
                )
                if self._discard_preset(plugin, session_id):
                    await plugin.storage_service.save_data()
                ctx.report.outcome_code = "max_unanswered"
                ctx.report.detail_text = str(max_unanswered)
                ctx.abort("max_unanswered")
                return StageResult.STOP

        ctx.unanswered_count = unanswered_count
        ctx.report.unanswered_before = unanswered_count

        logger.debug(
            f"[主动消息] 开始生成第 {unanswered_count + 1} 次主动消息喵，当前未回复次数: {unanswered_count} 次喵。"
        )
        # 遥测启用时上报“主动任务已开始”。
        if plugin.telemetry and plugin.telemetry.enabled:
            plugin._track_task(
                asyncio.create_task(
                    plugin.telemetry.track_feature(
                        "proactive_task_started",
                        {
                            "session_type": session_config.get(
                                "_session_type", "unknown"
                            ),
                            "unanswered_count": unanswered_count,
                        },
                    )
                )
            )
        return StageResult.CONTINUE

    @staticmethod
    def _discard_preset(plugin: Any, session_id: str) -> bool:
        """本轮确定不会生成时清掉预选，返回是否确有清理动作。

        只操作内存：调用方已持有 data_lock，由它决定何时落盘。
        """
        preset_service = getattr(plugin, "prompt_preset_service", None)
        if preset_service is None:
            return False
        try:
            return bool(preset_service.clear(session_id))
        except Exception as e:  # noqa: BLE001 - 清理失败不影响准入判定
            logger.debug(f"[主动消息] 清理提示词预选失败喵: {e}")
            return False


class GatingFeature:
    """GATE 阶段功能。"""

    name = "gating_feature"

    def __init__(self, orchestrator: Any) -> None:
        self.orchestrator = orchestrator

    def register(self, registry) -> None:
        registry.add_stage(
            hook=HookPoint.GATE, stage=GatingStage(self.orchestrator), priority=10
        )
