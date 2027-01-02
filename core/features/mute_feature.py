"""GATE 阶段：静默态闸门。

模型可以在上一轮判定不再主动开口，此时会话进入静默态。
本阶段优先级高于默认准入校验，静默期内直接拦下本轮并重新调度到解除时刻，
避免静默刚刚生效又被既有的排期逻辑放行。
"""

from __future__ import annotations

from typing import Any

from astrbot.api import logger

from ..domain.domain_enums import HookPoint, StageResult
from ..pipeline.stage_protocol import BaseStage


class MuteStage(BaseStage):
    """静默态校验阶段。"""

    name = "mute_stage"
    hook = HookPoint.GATE
    # 必须早于默认准入校验：静默是更强的阻断理由，拦下后无需再跑上限判定。
    priority = 5

    def __init__(self, orchestrator: Any) -> None:
        self.orchestrator = orchestrator

    async def handle(self, ctx) -> StageResult:
        plugin = self.orchestrator.plugin
        session_id = ctx.session_id
        scheduler_service = plugin.scheduler_service

        async with plugin.data_lock:
            session_info = plugin.session_data.get(session_id)
            muted = scheduler_service.is_muted(session_info)

        if not muted:
            return StageResult.CONTINUE

        mode = str((session_info or {}).get("mute_mode") or "")
        ctx.report.outcome_code = "muted"
        ctx.report.detail_text = mode
        logger.debug(
            f"[主动消息] {plugin.session_service.get_session_log_str(session_id)} 当前处于静默态"
            f"（{mode}），跳过本次主动消息喵。"
        )
        ctx.abort("muted")
        # 无限静默不重新排期：只有用户下次发言能解除，排期只会造出幽灵任务。
        return StageResult.STOP


class MuteFeature:
    """GATE 阶段功能（静默态闸门）。"""

    name = "mute_feature"

    def __init__(self, orchestrator: Any) -> None:
        self.orchestrator = orchestrator

    def register(self, registry) -> None:
        registry.add_stage(
            hook=HookPoint.GATE, stage=MuteStage(self.orchestrator), priority=5
        )


__all__ = ["MuteFeature", "MuteStage"]
