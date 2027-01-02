"""单次主动消息执行报表数据模型。

纯数据容器，不依赖 AstrBot 与日志框架；生命周期严格绑定单次 ProactiveContext，
禁止挂载到插件或编排器单例上，避免并发轮次互相污染。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .domain_enums import TriggerSource


@dataclass
class RunReport:
    """一轮主动消息从触发到收尾的真实结果汇总。"""

    session_id: str = ""
    trigger: TriggerSource = TriggerSource.SCHEDULE
    # 触发来源补充标签（如 手动·Web 管理端、手动·独立链路、沉默 45 分钟等）
    trigger_detail: str = ""
    started_mono: float = 0.0
    finished_mono: float = 0.0
    deliver_started_mono: float = 0.0
    deliver_finished_mono: float = 0.0
    printed: bool = False
    # 群聊独立链路由外层周期收尾后统一打印，避免读到未归零计数或未重建的计时器
    defer_print: bool = False

    # --- 流水线出口与结局 ---
    detail_text: str = ""
    stage_exit: str = (
        ""  # continue / stop / reschedule / abort / exception / pre_blocked
    )
    last_stage: str = ""
    last_hook: str = ""
    outcome_code: str = ""
    abort_reason: str = ""
    pre_blocked: bool = False

    # --- 上下文与提示词 ---
    context_loaded: bool = False
    context_mode_label: str = ""
    history_count: int = 0
    history_injected: bool = True
    platform_records: int = 0
    platform_injected: int = 0
    new_conversation: bool = False
    trimmed: bool = False
    persona_text: str = ""
    template_name: str = ""
    template_source: str = ""
    template_weight: Any = None
    prompt_chars: int = 0

    # --- 生成 ---
    gen_mode: str = ""  # tool_loop / single / tool_loop_fallback
    model_name: str = ""
    provider_id: str = ""
    fallback_index: int = 0
    failures_count: int = 0
    tool_calls_count: int = 0
    tool_rounds: int = 0
    tool_names: list[str] = field(default_factory=list)
    generated_chars: int = 0
    chain_components: int = 0
    llm_attempts: int = 0

    # --- 投递 ---
    delivery_reached: bool = False
    sent: bool = False
    plan_blocked_reason: str = ""
    segment_count: int = 0
    text_segment_count: int = 0
    segmented: bool = False
    voice_sent: bool = False
    tts_requested: bool = False
    tts_skipped: bool = False
    media_sent: dict[str, int] = field(default_factory=dict)
    media_degraded: int = 0
    dropped_count: int = 0
    dropped_summary: str = ""
    via_core_fallback: bool = False
    delivered_text: str = ""

    # --- 收尾、计数与调度 ---
    archive_status: str = ""  # verified / unverified / failed / skipped / empty
    archive_mode: str = ""
    archive_chars: int = 0
    unanswered_before: int | None = None
    unanswered_after: int | None = None
    unanswered_reset_to_zero: bool = False
    reschedule_attempted: bool = False
    reschedule_ok: bool | None = None
    schedule_blocked_reason: str = ""
    cancel_consumed: bool = False
    group_silence_reset: bool = False
    independent_restored_job: bool = False
    next_time_text: str = ""
    next_note: str = ""
    pending_band_decision: bool = False


__all__ = ["RunReport"]
