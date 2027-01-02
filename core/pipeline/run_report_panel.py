"""单次主动消息执行报表渲染。

复用 utils.banner 的 60 列框线与对齐原语；渲染时实时读取 APScheduler job、
计时器存活句柄与持久化目标时刻，保证并发与旁路改动下的数据真实性。
"""

from __future__ import annotations

import re
from typing import Any

from astrbot.api import logger

from ...utils.banner import (
    _PANEL_HORIZONTAL,
    _PANEL_TOP,
    _PANEL_TOP_RIGHT,
    _center,
    _display_width,
    _ellipsize,
    _pad,
    _PanelBuilder,
)
from ...utils.version_utils import get_plugin_version
from ..domain.delivery_plan import format_media_summary
from ..domain.domain_enums import TriggerSource
from ..domain.group_independent import (
    INDEPENDENT_NEXT_TIME_KEY,
    is_group_independent_enabled,
)

_STAGE_LABELS = {
    "mute_stage": "静默闸门",
    "gating_stage": "准入检查",
    "context_stage": "上下文准备",
    "prompt_stage": "提示词拼装",
    "tool_loop_stage": "工具循环",
    "deliberate_stage": "模型生成",
    "review_stage": "发送前复核",
    "deliver_stage": "消息投递",
    "record_stage": "历史存档",
}

_TRIGGER_LABELS = {
    "schedule": "持久化定时任务",
    "group_idle": "群聊沉默倒计时",
    "auto_trigger": "启动自动检测触发",
    "group_independent": "群聊独立计时器",
    "manual": "手动触发",
}

_REASON_LABELS = {
    "muted": "会话处于模型静默态",
    "quiet_hours": "当前处于免打扰时段",
    "session_disabled": "会话主动消息已被关闭",
    "session_config_missing": "未命中有效会话配置",
    "max_unanswered": "未回复次数已达上限",
    "untrusted_unanswered_count": "未回复计数缺失（保守暂停）",
    "untrusted_count": "未回复计数缺失（保守跳过）",
    "disabled": "会话或独立主动消息未启用",
    "deferred": "命中免打扰时段，顺延执行",
    "in_progress": "该会话已有触发任务正在执行",
    "plugin_terminating": "插件正在停止/重载",
    "terminating": "插件终止，已丢弃生成结果",
    "suppressed_by_hook": "响应钩子要求抑制本轮内容",
    "decorated_chain_empty": "装饰钩子清空消息链，本轮静默跳过",
    "stopped_by_hook": "装饰钩子终止了事件传播",
    "empty_delivery": "投递计划无可送出内容",
    "no_sendable_component": "组件全部被策略剥离，无可投递内容",
    "new_message_during_generation": "生成期间用户发来新消息，避免插话打扰",
    "pre_hook": "LLM 前置钩子终止了请求",
    "post_hook": "LLM 后置钩子终止了响应",
    "llm_failed": "LLM 全部候选调用失败",
    "empty_response": "LLM 重试后仍返回空内容",
    "missing_outcome": "投递阶段缺少有效生成结果",
    "context_prepare_failed": "上下文或人格准备失败",
    "send_failed": "投递执行未送达任何平台",
    "unknown": "未收到流水线结果（可能已终止）",
}


# 清除 ANSI CSI/OSC 序列与 C0/C1 控制字符，防止模型输出或会话名操纵终端显示。
_CONTROL_RE = re.compile(
    r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-?]*[ -/]*[@-~]|\x1b[@-_]|[\x00-\x1f\x7f-\x9f]"
)


def _safe_text(text: Any) -> str:
    return _CONTROL_RE.sub("", str(text or ""))


def _one_line(text: Any) -> str:
    return " ".join(_safe_text(text).split())


def _kv_rows(panel: _PanelBuilder, rows: list[tuple[str, str]]) -> None:
    if not rows:
        return
    key_width = 14
    value_width = max(8, panel.inner - 1 - key_width - 2)
    for key, value in rows:
        panel.row(
            f"{_pad(_one_line(key), key_width)}  {_ellipsize(_one_line(value), value_width)}"
        )


def _format_duration(seconds: float) -> str:
    if seconds < 10:
        return f"{seconds:.2f} 秒"
    if seconds < 60:
        return f"{seconds:.1f} 秒"
    mins = int(seconds // 60)
    rem = seconds - mins * 60
    return f"{mins} 分 {rem:.0f} 秒"


class RunReportPanel:
    """单次主动消息执行结果报表（仅读取本轮上下文与真实运行态）。"""

    def __init__(self, plugin: Any, source: Any, session_id: str = "") -> None:
        self.plugin = plugin
        ctx = source if hasattr(source, "report") else None
        rep = ctx.report if ctx is not None else source
        self.ctx = ctx
        self.rep = rep
        self.session_id = (
            session_id
            or getattr(rep, "session_id", "")
            or getattr(ctx, "session_id", "")
        )

    def _cfg(self) -> dict[str, Any]:
        try:
            return self.plugin.config_service.get_session_config(self.session_id) or {}
        except Exception:
            return {}

    def _payload(self) -> dict[str, Any]:
        try:
            payload = self.plugin.session_data.get(self.session_id)
            return payload if isinstance(payload, dict) else {}
        except Exception:
            return {}

    def _is_group(self) -> bool:
        try:
            parsed = self.plugin.session_service.parse_session_id(self.session_id)
            return bool(parsed) and "Group" in str(parsed[1])
        except Exception:
            return False

    def _is_independent(self) -> bool:
        trig = (
            getattr(self.ctx, "trigger", None)
            if self.ctx is not None
            else self.rep.trigger
        )
        return trig is TriggerSource.GROUP_INDEPENDENT

    def _trigger_text(self) -> str:
        trig = (
            getattr(self.ctx, "trigger", None)
            if self.ctx is not None
            else self.rep.trigger
        )
        label = _TRIGGER_LABELS.get(str(getattr(trig, "value", trig or "")), "主动触发")
        detail = str(self.rep.trigger_detail or "").strip()
        return f"{label}（{detail}）" if detail else label

    def _outcome_code(self) -> str:
        ctx_abort = (
            getattr(self.ctx, "abort_reason", "") if self.ctx is not None else ""
        )
        return str(self.rep.outcome_code or self.rep.abort_reason or ctx_abort or "")

    def _has_error(self) -> bool:
        code = self._outcome_code()
        return self.rep.stage_exit == "exception" or code in {
            "llm_failed",
            "empty_response",
            "missing_outcome",
            "context_prepare_failed",
            "pre_hook",
            "post_hook",
        }

    def _classify(self) -> str:
        code = self._outcome_code()
        if self.rep.sent:
            return "sent"
        if self._has_error():
            return "error"
        if self.ctx is not None and getattr(self.ctx, "outcome", None) is not None:
            if self.rep.delivery_reached and code == "send_failed":
                return "send_failed"
            return "blocked_after_gen"
        if self.rep.delivery_reached and code == "send_failed":
            return "send_failed"
        return "skipped"

    def _elapsed_text(self) -> str:
        import time

        started = float(self.rep.started_mono or 0.0)
        finished = float(self.rep.finished_mono or 0.0) or time.monotonic()
        total = max(0.0, finished - started) if started else 0.0
        base = _format_duration(total)
        ds = float(self.rep.deliver_started_mono or 0.0)
        df = float(self.rep.deliver_finished_mono or 0.0)
        if self.rep.delivery_reached and ds > started > 0 and df >= ds:
            return f"{base}（生成 {ds - started:.2f}s · 投递 {df - ds:.2f}s）"
        if self.rep.last_stage:
            stop_label = _STAGE_LABELS.get(self.rep.last_stage, self.rep.last_stage)
            return f"{base} · 止步于{stop_label}"
        return base

    def _reason_text(self) -> str:
        code = str(self._outcome_code() or "")
        label = _REASON_LABELS.get(code, "")
        if code == "max_unanswered" and self.rep.detail_text:
            before = self.rep.unanswered_before
            head = (
                f"（{before} / {self.rep.detail_text} 次）"
                if before is not None
                else f"（上限 {self.rep.detail_text}）"
            )
            label = f"{label}{head}"
        if code == "muted":
            mode = self.rep.detail_text
            mode_text = (
                "无限期静默"
                if mode == "indefinite"
                else (f"限时静默 {mode}" if mode else "")
            )
            if mode_text:
                label = f"{label}（{mode_text}）"
        if not label:
            if self.rep.stage_exit == "exception":
                label = str(self.rep.abort_reason or "流水线执行异常")
            else:
                label = code or "主动放弃本轮"
        return str(label)

    def _model_text(self) -> str:
        rep = self.rep
        name = rep.model_name or "Provider 默认模型"
        parts: list[str] = []
        if rep.provider_id:
            parts.append(rep.provider_id)
        if rep.fallback_index and rep.fallback_index > 0:
            parts.append(f"回退 {rep.fallback_index} 次")
        else:
            parts.append("首选命中")
        if rep.failures_count:
            parts.append(f"此前失败 {rep.failures_count} 次")
        return f"{name}（{' · '.join(parts)}）"

    def _gen_mode_text(self) -> str:
        rep = self.rep
        if rep.gen_mode == "tool_loop":
            extra = f"{rep.tool_rounds} 轮" if rep.tool_rounds else "已产出"
            return f"工具循环 · {extra} / 调用工具 {rep.tool_calls_count} 次"
        if rep.gen_mode == "tool_loop_fallback":
            return "单轮生成（工具循环未产出已回退）"
        if rep.llm_attempts > 1:
            return f"单轮生成（共请求 {rep.llm_attempts} 次）"
        return "单轮生成"

    def _context_text(self) -> str:
        rep = self.rep
        parts = [f"{rep.context_mode_label or '默认'}"]
        if rep.history_injected:
            parts.append(f"历史 {rep.history_count} 条")
        else:
            parts.append(f"历史 {rep.history_count} 条(未注入)")
        if rep.platform_records or rep.platform_injected:
            parts.append(f"流水 {rep.platform_injected}/{rep.platform_records} 条")
        tags = []
        if rep.new_conversation:
            tags.append("新对话")
        if rep.trimmed:
            tags.append("已裁剪")
        suffix = f" · {', '.join(tags)}" if tags else ""
        return " · ".join(parts) + suffix

    def _template_text(self) -> str:
        rep = self.rep
        if not rep.template_name:
            return "未进入提示词拼装"
        if rep.template_weight is not None and rep.template_source:
            return f"{rep.template_name}（{rep.template_source} · 权重 {rep.template_weight}）"
        return rep.template_name

    def _media_text(self) -> str:
        rep = self.rep
        media_str = format_media_summary(rep.media_sent)
        parts = [f"媒体 {media_str}" if media_str else "纯文本/无媒体"]
        if rep.voice_sent:
            parts.append("语音已送达")
        elif rep.tts_requested or rep.tts_skipped:
            parts.append("语音未发")
        parts.append(f"降级 {rep.media_degraded} · 剥离 {rep.dropped_count}")
        if rep.dropped_count and rep.dropped_summary:
            parts.append(f"剥离项 {rep.dropped_summary}")
        return " · ".join(parts)

    def _archive_text(self) -> str:
        rep = self.rep
        mapping = {
            "verified": "✅ 已存档并通过回读校验",
            "unverified": "⚠️ 已提交存档，回读校验未命中",
            "failed": "⚠️ 存档失败（详情见上方 ERROR）",
            "empty": "未写入文本（纯媒体或空文本）",
            "skipped": "已跳过（未送出内容不入档）",
        }
        base = mapping.get(rep.archive_status, "未执行存档")
        if rep.archive_status == "verified" and rep.archive_mode:
            mode_label = {
                "semantic_event": "语义事件",
                "full": "完整提示词",
                "bare_marker": "短标记",
                "empty": "空内容",
            }.get(rep.archive_mode, rep.archive_mode)
            base += f"（{mode_label}）"
        return base

    def _unanswered_text(self) -> tuple[str, str]:
        before = self.rep.unanswered_before
        current: int | None = None
        try:
            raw = self._payload().get("unanswered_count")
            if raw is not None:
                current = int(raw)
        except (TypeError, ValueError):
            current = None
        if current is None:
            current = self.rep.unanswered_after
        if self._is_independent() and self.rep.sent and current == 0:
            return "🔢 未回复计数", "已重置归零（独立轮送达）"
        if before is not None and current is not None:
            delta = (
                f"{before} → {current} 次"
                if before != current
                else f"保持 {current} 次"
            )
            return "🔢 未回复计数", delta
        if current is not None:
            return "🔢 未回复计数", f"当前 {current} 次"
        return "🔢 未回复计数", "未知"

    def _next_schedule(self) -> tuple[str, str]:
        """按真实 APScheduler job / 计时器存活句柄 / 持久化目标时刻计算下一轮。"""
        import time
        from datetime import datetime

        from ..domain.config_keys import ENABLED_KEY
        from ..domain.schedule_band import STRATEGY_BAND, resolve_strategy

        tz = getattr(self.plugin, "timezone", None)

        def fmt_ts(ts: float) -> str:
            dt = datetime.fromtimestamp(ts, tz=tz) if tz else datetime.fromtimestamp(ts)
            remain = max(0, int(ts - time.time()))
            if remain >= 3600:
                left = f"{remain // 3600}h{(remain % 3600) // 60}m后"
            elif remain >= 60:
                left = f"{max(1, remain // 60)}m后"
            else:
                left = f"{max(1, remain)}s后"
            return f"{dt.strftime('%Y-%m-%d %H:%M:%S')} ({left})"

        if self._is_independent():
            ts = self._payload().get(INDEPENDENT_NEXT_TIME_KEY)
            try:
                if (
                    isinstance(ts, (int, float))
                    and not isinstance(ts, bool)
                    and ts > time.time()
                ):
                    return "📅 下一次触发", fmt_ts(float(ts))
            except Exception:
                pass
            timer = (getattr(self.plugin, "group_independent_timers", {}) or {}).get(
                self.session_id
            )
            try:
                alive = timer is not None and not timer.cancelled()
            except Exception:
                alive = timer is not None
            if alive:
                return "📅 下一次触发", "独立计时器句柄存活"
            cfg = self._cfg()
            if (
                not cfg
                or not cfg.get(ENABLED_KEY, False)
                or not is_group_independent_enabled(cfg)
            ):
                return "📅 后续调度", "未排期（独立主动消息未启用）"
            return "📅 后续调度", "⚠️ 未检测到存活独立计时器"

        rep = self.rep
        if rep.cancel_consumed:
            return "📅 后续调度", "已按用户取消标记跳过下一次排期"
        if rep.schedule_blocked_reason == "muted":
            return "📅 后续调度", "未排期（静默态不空转重试）"

        try:
            job = self.plugin.scheduler.get_job(self.session_id)
        except Exception:
            job = None
        if job is not None and getattr(job, "next_run_time", None) is not None:
            run_date = job.next_run_time
            sched_conf = (self._cfg() or {}).get("schedule_settings", {}) or {}
            band_note = ""
            if resolve_strategy(
                sched_conf
            ) == STRATEGY_BAND and not self._payload().get("last_schedule_band"):
                band_note = " · 兜底待档位决策"
            time_str = run_date.strftime("%Y-%m-%d %H:%M:%S")
            tag = "兜底待决策" if band_note else "APScheduler"
            return "📅 下一次触发", f"{time_str} ({tag})"

        if self._is_group():
            timers = getattr(self.plugin, "group_timers", {}) or {}
            handle = timers.get(self.session_id)
            try:
                alive = handle is not None and not handle.cancelled()
            except Exception:
                alive = handle is not None
            if alive:
                label = "群沉默倒计时已重置" if rep.sent else "群沉默倒计时进行中"
                return "📅 后续调度", f"{label}（群沉默计时驱动）"

        if rep.reschedule_attempted and rep.reschedule_ok is False:
            reason_map = {
                "session_config_missing": "配置缺失，未能重排",
                "session_disabled": "会话已禁用，不再重排",
            }
            note = reason_map.get(rep.schedule_blocked_reason, "排期未成功")
            return "📅 后续调度", f"⚠️ {note}"
        trig = (
            getattr(self.ctx, "trigger", None) if self.ctx is not None else rep.trigger
        )
        if trig is TriggerSource.MANUAL:
            return "📅 后续调度", "手动触发结束（未登记持久化重排）"
        return "📅 后续调度", "未检测到已登记的下一次排期"

    def _session_meta(self) -> tuple[str, str]:
        session_label = self.session_id
        session_name = self.session_id
        try:
            session_label = self.plugin.session_service.get_session_log_str(
                self.session_id, self._cfg()
            )
            session_name = self.plugin.session_service.get_session_display_name(
                self.session_id, self._cfg()
            )
        except Exception:
            pass
        return session_label, session_name

    def _view_model(self) -> dict[str, Any]:
        """单一事实视图模型：终端框线与 WebUI 卡片均由它投影生成。"""
        import time

        rep = self.rep
        kind = self._classify()
        has_error = self._has_error()
        version = getattr(self.plugin, "version", None) or get_plugin_version()
        session_label, session_name = self._session_meta()

        unanswered_label, unanswered_text = self._unanswered_text()
        next_label, next_text = self._next_schedule()

        tone_map = {
            "sent": "success",
            "skipped": "info" if rep.outcome_code == "deferred" else "muted",
            "blocked_after_gen": "warning",
            "send_failed": "error",
        }
        tone = tone_map.get(kind, "error")

        if kind == "sent":
            icon = "✅"
            subtitle = "已送达"
            if self._is_independent():
                subtitle = "已送达 · 群独立主动消息"
            elif isinstance(rep.unanswered_after, int) and rep.unanswered_after > 0:
                subtitle = f"已送达 · 第 {rep.unanswered_after} 次主动消息"
            if has_error:
                icon, subtitle, tone = "⚠️", "已送达 · 后续收尾环节出现异常", "warning"
        elif kind == "skipped":
            icon = "⏭️"
            subtitle = "本轮跳过 · 未进入生成"
            if rep.outcome_code == "deferred":
                icon, subtitle = "🌙", "本轮顺延 · 免打扰时段"
        elif kind == "blocked_after_gen":
            icon, subtitle = "🚫", "未投递 · 生成结果已丢弃"
        elif kind == "send_failed":
            icon, subtitle = "❌", "投递失败 · 未送达任何平台"
        else:
            icon, subtitle = "⚠️", "执行未完成 · 生成或准备阶段未通过"

        sections: list[dict[str, Any]] = [
            {
                "title": "🧾 触发概览",
                "rows": [
                    ("📋 会话", session_label),
                    ("🎯 触发来源", self._trigger_text()),
                    ("⏱️ 本轮耗时", self._elapsed_text()),
                ],
            }
        ]

        if kind == "skipped":
            sections.append(
                {
                    "title": "📌 拦截详情",
                    "rows": [
                        ("🚫 跳过原因", self._reason_text()),
                        (unanswered_label, unanswered_text),
                        (next_label, next_text),
                    ],
                }
            )
        else:
            ctx_rows: list[tuple[str, str]] = []
            if rep.context_loaded:
                ctx_rows.append(("📖 上下文", self._context_text()))
                ctx_rows.append(("👤 生效人格", rep.persona_text or "未指定"))
            ctx_rows.append(("📝 提示模板", self._template_text()))
            sections.append({"title": "📚 上下文与提示词", "rows": ctx_rows})

            gen_rows: list[tuple[str, str]] = []
            if rep.model_name or rep.provider_id:
                gen_rows.append(("🧠 模型", self._model_text()))
            if rep.gen_mode or rep.llm_attempts:
                gen_rows.append(("🛠️ 生成方式", self._gen_mode_text()))
            if rep.tool_names:
                gen_rows.append(("🔧 工具轨迹", " → ".join(rep.tool_names)))
            if self.ctx is not None and getattr(self.ctx, "outcome", None) is not None:
                chars = rep.generated_chars or len(
                    str(getattr(self.ctx.outcome, "text", "") or "")
                )
                chain_info = f"正文 {chars} 字"
                if rep.chain_components:
                    chain_info += f" · 链组件 {rep.chain_components} 个"
                gen_rows.append(("📄 生成内容", chain_info))
            elif rep.llm_attempts:
                gen_rows.append(
                    (
                        "🔁 模型尝试",
                        f"共尝试 {rep.llm_attempts} 次（失败/重试累计 {rep.failures_count} 次）",
                    )
                )
            sections.append({"title": "🤖 模型与生成", "rows": gen_rows})

            if kind == "blocked_after_gen":
                sections.append(
                    {
                        "title": "🚫 拦截详情",
                        "rows": [("🚫 拦截原因", self._reason_text())],
                    }
                )
            if kind in {"sent", "send_failed"}:
                delivery_rows: list[tuple[str, str]] = []
                if rep.sent:
                    seg_text = f"✅ 送达 {rep.segment_count} 批"
                    if rep.segmented or rep.text_segment_count > 1:
                        seg_text += f" · 文本分段 {max(rep.text_segment_count, 1)} 段"
                    delivery_rows.append(("📦 投递批次", seg_text))
                else:
                    delivery_rows.append(
                        ("📦 投递批次", f"未送达（已送出 {rep.segment_count} 批）")
                    )
                delivery_rows.append(("🖼️ 媒体/语音", self._media_text()))
                if rep.via_core_fallback:
                    delivery_rows.append(("🛟 兜底通道", "已由核心 API 兜底送达"))
                preview_src = rep.delivered_text or (
                    getattr(self.ctx.outcome, "text", "") if self.ctx else ""
                )
                preview = _one_line(preview_src)
                if preview:
                    delivery_rows.append(("💬 内容预览", preview))
                sections.append({"title": "📦 投递结果", "rows": delivery_rows})

            if has_error:
                err_rows = [
                    ("❗ 异常原因" if rep.sent else "❗ 失败原因", self._reason_text())
                ]
                if rep.detail_text and rep.detail_text not in err_rows[0][1]:
                    err_rows.append(("📝 补充说明", rep.detail_text))
                sections.append(
                    {
                        "title": "🚨 异常详情" if rep.sent else "🚨 失败详情",
                        "rows": err_rows,
                    }
                )

            tail_rows: list[tuple[str, str]] = []
            if rep.sent:
                tail_rows.append(("🗂️ 历史存档", self._archive_text()))
            else:
                tail_rows.append(("🗂️ 历史存档", "已跳过（未送出内容不入档）"))
            tail_rows.append((unanswered_label, unanswered_text))
            if rep.independent_restored_job:
                tail_rows.append(("🔄 普通排期", "已恢复被独立触发暂缓的原普通任务"))
            tail_rows.append((next_label, next_text))
            sections.append({"title": "", "rows": tail_rows})

        if kind == "sent":
            if has_error:
                footer = "消息已送达，但收尾环节出现异常（见上方异常详情）"
            elif rep.archive_status in {"unverified", "failed"}:
                footer = "消息已送达，但历史存档未完全确认（见上方）"
            else:
                footer = "本轮主动消息已送达，收尾与重排已落定 ✨"
        elif kind == "skipped":
            footer = "按策略正常拦截本轮，无模型调用与投递开销 ✨"
        elif kind == "blocked_after_gen":
            footer = "本轮内容已安全拦截，未发送给用户也未污染历史记录"
        elif kind == "send_failed":
            footer = "投递未能送达平台，详情见上方 WARNING/ERROR"
        else:
            footer = "本轮未能生成有效结果，详情见上方原因与日志"

        started = float(rep.started_mono or 0.0)
        finished = float(rep.finished_mono or 0.0) or time.monotonic()
        duration_total = max(0.0, finished - started) if started else 0.0
        gen_seconds = 0.0
        deliv_seconds = 0.0
        if (
            rep.delivery_reached
            and float(rep.deliver_started_mono or 0.0) > started > 0
        ):
            gen_seconds = max(0.0, float(rep.deliver_started_mono) - started)
            if float(rep.deliver_finished_mono or 0.0) >= float(
                rep.deliver_started_mono
            ):
                deliv_seconds = max(
                    0.0,
                    float(rep.deliver_finished_mono) - float(rep.deliver_started_mono),
                )
        elif started and rep.last_stage:
            last_idx = (
                list(_STAGE_LABELS).index(rep.last_stage)
                if rep.last_stage in _STAGE_LABELS
                else -1
            )
            deliv_idx = list(_STAGE_LABELS).index("deliver_stage")
            gen_seconds = (
                duration_total if (last_idx >= 0 and last_idx < deliv_idx) else 0.0
            )

        try:
            current_unanswered = self._payload().get("unanswered_count")
            if current_unanswered is not None:
                current_unanswered = int(current_unanswered)
        except (TypeError, ValueError):
            current_unanswered = rep.unanswered_after

        preview_src = rep.delivered_text or (
            getattr(self.ctx.outcome, "text", "") if self.ctx else ""
        )

        ui = {
            "gen_seconds": round(gen_seconds, 2),
            "deliver_seconds": round(deliv_seconds, 2),
            "stop_stage_label": _STAGE_LABELS.get(rep.last_stage, rep.last_stage)
            if (rep.last_stage and kind != "sent" and kind != "send_failed")
            else "",
            "reason_text": self._reason_text() if kind != "sent" or has_error else "",
            "reason_detail": rep.detail_text or "",
            "persona_text": rep.persona_text or "",
            "context_loaded": bool(rep.context_loaded),
            "context_mode": rep.context_mode_label or "默认",
            "history_count": int(rep.history_count or 0),
            "history_injected": bool(rep.history_injected),
            "platform_injected": int(rep.platform_injected or 0),
            "platform_records": int(rep.platform_records or 0),
            "context_tags": (["新对话"] if rep.new_conversation else [])
            + (["已裁剪"] if rep.trimmed else []),
            "template_name": rep.template_name or "",
            "template_source": rep.template_source or "",
            "template_weight": rep.template_weight,
            "model_name": rep.model_name or "",
            "provider_id": rep.provider_id or "",
            "fallback_index": int(rep.fallback_index or 0),
            "failures_count": int(rep.failures_count or 0),
            "llm_attempts": int(rep.llm_attempts or 0),
            "gen_mode": rep.gen_mode or "",
            "gen_mode_text": self._gen_mode_text()
            if (rep.gen_mode or rep.llm_attempts)
            else "",
            "tool_names": list(rep.tool_names or []),
            "generated_chars": int(
                rep.generated_chars
                or (
                    len(str(getattr(self.ctx.outcome, "text", "") or ""))
                    if self.ctx and getattr(self.ctx, "outcome", None)
                    else 0
                )
            ),
            "chain_components": int(rep.chain_components or 0),
            "segment_count": int(rep.segment_count or 0),
            "text_segment_count": int(rep.text_segment_count or 0),
            "segmented": bool(rep.segmented),
            "media_summary": format_media_summary(rep.media_sent),
            "voice_sent": bool(rep.voice_sent),
            "tts_requested": bool(rep.tts_requested or rep.tts_skipped),
            "media_degraded": int(rep.media_degraded or 0),
            "dropped_count": int(rep.dropped_count or 0),
            "via_core_fallback": bool(rep.via_core_fallback),
            "preview": _one_line(preview_src),
            "archive_status": rep.archive_status or "",
            "archive_text": self._archive_text() if rep.sent else "",
            "unanswered_before": rep.unanswered_before,
            "unanswered_current": current_unanswered,
            "unanswered_independent_reset": bool(
                self._is_independent() and rep.sent and current_unanswered == 0
            ),
            "next_label": next_label.lstrip("📅 "),
            "next_text": next_text,
            "independent_restored_job": bool(rep.independent_restored_job),
        }

        return {
            "title": f"✨ Proactive Chat Plugin · {version}",
            "icon": icon,
            "subtitle": subtitle,
            "tone": tone,
            "sections": sections,
            "footer": footer,
            "session_label": session_label,
            "session_name": session_name,
            "meta": {
                "outcome": kind,
                "trigger": str(
                    getattr(rep.trigger, "value", rep.trigger or "schedule")
                ),
                "outcome_code": rep.outcome_code or rep.abort_reason or "",
                "reason_text": ui["reason_text"],
                "sent": bool(rep.sent),
                "duration_seconds": round(duration_total, 2) if started else 0.0,
                "model_name": rep.model_name or "",
                "fallback_index": int(rep.fallback_index or 0),
                "failures_count": int(rep.failures_count or 0),
                "llm_attempts": int(rep.llm_attempts or 0),
                "template_name": rep.template_name or "",
                "template_source": rep.template_source or "",
                "archive_status": rep.archive_status or "",
                "ui": ui,
            },
        }

    def build(self, width: int = 60, model: dict[str, Any] | None = None) -> list[str]:
        model = model or self._view_model()
        panel = _PanelBuilder(width)
        panel.top()
        panel.row("")
        panel.row(_center(model["title"], panel.inner - 1))
        panel.row(_center(f"{model['icon']} {model['subtitle']}", panel.inner - 1))
        panel.row("")
        panel.divider()

        for idx, section in enumerate(model["sections"]):
            if idx > 0:
                panel.divider()
            if section["title"]:
                panel.row(section["title"])
            _kv_rows(panel, section["rows"])

        panel.divider()
        panel.row(f"状态：{model['footer']}")
        panel.bottom()
        return panel.lines

    def print_summary(self) -> None:
        # 前置换行让 AstrBot 日志前缀单独占上一行，框线全部从第 0 列对齐；
        # 单次 logger.info 输出整框，避免并发会话报表逐行交错。
        model = self._view_model()
        lines = self.build(model=model)
        logger.info("\n" + "\n".join(lines))
        from ..console.log_center import publish_card_to_plugin

        publish_card_to_plugin(
            self.plugin,
            kind="run_report",
            raw_text="\n".join(lines),
            session_id=self.session_id,
            **model,
        )


def print_run_report(plugin: Any, source: Any, session_id: str = "") -> None:
    RunReportPanel(plugin, source, session_id=session_id).print_summary()


def build_mini_card(
    title: str, rows: list[tuple[str, str]], width: int = 60
) -> list[str]:
    """构建紧凑的标题框线卡片（用于旁路决策等非完整流水线事件）。"""
    panel = _PanelBuilder(width)
    head = f"{_PANEL_TOP}{_PANEL_HORIZONTAL} {title} "
    dash_count = max(1, panel.inner - _display_width(head) + 1)
    panel.lines.append(f"{head}{_PANEL_HORIZONTAL * dash_count}{_PANEL_TOP_RIGHT}")
    key_width = 11
    value_width = max(8, panel.inner - 1 - key_width - 2)
    for key, value in rows:
        panel.row(
            f"{_pad(_one_line(key), key_width)} {_ellipsize(_one_line(value), value_width)}"
        )
    panel.bottom()
    return panel.lines


def print_mini_card(
    title: str,
    rows: list[tuple[str, str]],
    width: int = 60,
    session_id: str = "",
    plugin: Any = None,
) -> None:
    """打印紧凑卡片：前置换行避免日志时间前缀顶歪第一行框线。"""
    lines = build_mini_card(title, rows, width=width)
    logger.info("\n" + "\n".join(lines))
    if plugin is None:
        return
    session_label = ""
    session_name = ""
    if session_id:
        try:
            session_label = plugin.session_service.get_session_log_str(session_id)
            session_name = plugin.session_service.get_session_display_name(session_id)
        except Exception:
            pass
    from ..console.log_center import publish_card_to_plugin

    publish_card_to_plugin(
        plugin,
        kind="mini_card",
        title=title,
        subtitle=rows[1][1] if len(rows) > 1 else (rows[0][1] if rows else ""),
        icon="📌",
        tone="primary",
        sections=[{"title": "", "rows": [list(r) for r in rows]}],
        raw_text="\n".join(lines),
        session_id=session_id,
        session_label=session_label,
        session_name=session_name,
        meta={
            "summary": _one_line(rows[1][1]) if len(rows) > 1 else "",
            "fields": [{"key": str(k), "value": str(v)} for k, v in rows],
        },
    )


__all__ = [
    "RunReportPanel",
    "print_run_report",
    "build_mini_card",
    "print_mini_card",
]
