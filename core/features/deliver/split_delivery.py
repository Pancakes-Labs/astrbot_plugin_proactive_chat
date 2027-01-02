"""DELIVER 阶段默认功能：发送主动消息（含装饰/分段/TTS）。"""

from __future__ import annotations

import time
from typing import Any

from astrbot.api import logger

from ...domain.config_keys import RICH_MEDIA_SETTINGS_KEY, SESSION_DEFAULTS_KEY
from ...domain.delivery_report import DeliveryReport
from ...domain.domain_enums import HookPoint, StageResult
from ...pipeline.stage_protocol import BaseStage


class DeliverStage(BaseStage):
    """消息投递阶段。"""

    name = "deliver_stage"
    hook = HookPoint.DELIVER
    priority = 10

    def __init__(self, orchestrator: Any) -> None:
        self.orchestrator = orchestrator

    async def handle(self, ctx) -> StageResult:
        """投递主动消息；发送失败时不存档、不计数，直接重调度。"""
        try:
            return await self._run_delivery(ctx)
        finally:
            self._sync_report(ctx)
            ctx.report.deliver_finished_mono = time.monotonic()

    @staticmethod
    def _sync_report(ctx) -> None:
        report = getattr(ctx, "delivery", None)
        if report is None:
            return
        rep = ctx.report
        rep.sent = bool(report.sent)
        rep.segment_count = int(report.segment_count or 0)
        rep.text_segment_count = int(report.text_segment_count or 0)
        rep.segmented = bool(report.segmented)
        rep.voice_sent = bool(report.voice_sent)
        rep.tts_skipped = bool(report.tts_skipped)
        rep.media_sent = dict(report.media_sent or {})
        rep.media_degraded = int(report.media_degraded or 0)
        rep.dropped_count = len(report.dropped_components or [])
        if rep.dropped_count:
            parts = []
            for item in report.dropped_components[:5]:
                comp = str(item.get("component") or "未知组件")
                reason = str(item.get("reason") or "策略限制")
                parts.append(f"{comp}({reason})")
            suffix = " 等" if rep.dropped_count > 5 else ""
            rep.dropped_summary = "、".join(parts) + suffix
        rep.delivered_text = str(report.delivered_text or "")
        rep.plan_blocked_reason = str(report.metadata.get("plan_blocked_reason") or "")
        rep.tts_requested = bool(report.metadata.get("tts_requested", False))
        rep.via_core_fallback = bool(
            getattr(ctx.event, "proactive_core_fallback", False)
        )

    async def _run_delivery(self, ctx) -> StageResult:
        plugin = self.orchestrator.plugin
        session_id = ctx.session_id
        outcome = ctx.outcome
        ctx.report.deliver_started_mono = time.monotonic()
        ctx.report.delivery_reached = True
        if outcome is None or not outcome.has_content:
            ctx.report.outcome_code = "missing_outcome"
            logger.warning("[主动消息] 投递阶段缺少生成结果，放弃本次主动消息喵。")
            ctx.abort("missing_outcome")
            return StageResult.RESCHEDULE

        report = DeliveryReport()
        ctx.delivery = report
        sent_ok = (
            await plugin.sender_service.send_proactive_message(
                session_id,
                outcome.text,
                event=ctx.event,
                initial_chain=outcome.chain,
                report=report,
                outcome=outcome,
                silent=True,
            )
            is True
        )
        self._sync_report(ctx)
        rep = ctx.report
        if not sent_ok:
            rep.outcome_code = "send_failed"
            logger.warning(
                f"[主动消息] {plugin.session_service.get_session_log_str(session_id)} 的本次主动消息未能送达，已跳过存档与计数并重新调度喵。"
            )
            ctx.abort("send_failed")
            return StageResult.RESCHEDULE
        # 返回成功但没有实际送出任何内容（例如装饰钩子清空了消息链）：
        # 既不存档也不计数，保持旧实现的「静默跳过」语义。
        if not report.sent:
            rep.outcome_code = rep.plan_blocked_reason or "empty_delivery"
            logger.debug(
                f"[主动消息] {plugin.session_service.get_session_log_str(session_id)} 的本次主动消息未实际送出内容，跳过存档与计数喵。"
            )
            return StageResult.STOP
        rep.outcome_code = "sent"
        return StageResult.CONTINUE


class SplitDeliveryFeature:
    """DELIVER 阶段功能（默认发送行为）。"""

    name = "split_delivery_feature"
    CONFIG_SECTION = SESSION_DEFAULTS_KEY
    RICH_MEDIA_PATH = f"{SESSION_DEFAULTS_KEY}.{RICH_MEDIA_SETTINGS_KEY}"

    def __init__(self, orchestrator: Any) -> None:
        self.orchestrator = orchestrator

    def register(self, registry) -> None:
        registry.add_stage(
            hook=HookPoint.DELIVER, stage=DeliverStage(self.orchestrator), priority=10
        )

    def config_schema(self) -> dict[str, Any] | None:
        """富媒体分组字段已由静态 schema 声明，避免两处漂移。"""
        return None

    def default_config(self) -> dict[str, Any]:
        """为旧配置补齐富媒体默认值，缺项时按乐观放行处理。"""
        return {
            self.RICH_MEDIA_PATH: {
                "enabled": True,
                "media_grouping": "follow_text",
                "max_media_per_batch": 4,
                "degrade_on_failure": True,
                "strip_interactive_components": True,
                "unknown_component_policy": "drop",
                "restrict_local_media": True,
                "media_timeout_seconds": 30,
                "media_interval_seconds": 1,
                "send_timeout_seconds": 120,
                "tts_order": "voice_first",
            }
        }
