"""调度档位决策服务。

在私聊启用 band 策略时，会话安静一段可配置时间后调用决策模型
（decisions 场景）分析最近聊天记录，给出下一次主动消息的间隔档位。
决策是异步的：排期时会先登记一个兜底任务，决策结果回来后覆盖它，
保证无论决策是否成功，下一次主动消息都不会丢失。
"""

from __future__ import annotations

import asyncio
import time
import traceback
from datetime import datetime
from typing import Any

from astrbot.api import logger

from ...utils.time_utils import (
    defer_out_of_quiet_hours,
    format_current_time,
    format_relative_age,
    is_quiet_time,
)
from ..adapters.astrbot_conversation import try_load_conversation_history
from ..domain.band_decision_prompt import (
    build_decision_system_prompt,
    build_decision_user_prompt,
)
from ..domain.config_keys import ENABLED_KEY
from ..domain.content_text import reduce_segment_text
from ..domain.domain_enums import TriggerSource
from ..domain.history_marker import BARE_MARKER, MARKER_PREFIX
from ..domain.model_scene import ModelScene
from ..domain.schedule_band import (
    BAND_SILENCE,
    MIN_BAND_INTERVAL_SECONDS,
    STRATEGY_BAND,
    band_label,
    is_time_band,
    parse_decision_band,
    resolve_bands,
    resolve_decision_delay_seconds,
    resolve_decision_history_limit,
    resolve_strategy,
)
from ..domain.session_key import is_friend_type

# 单条历史文本截断长度。
DECISION_HISTORY_LINE_MAX_CHARS = 300
# 系统事件记录在决策上下文里的展示标签：不能标成「对方」，否则会被误读成用户发言。
DECISION_EVENT_LABEL = "【系统事件】"


def _is_system_event(text: str) -> bool:
    """判断历史文本是否为插件写入的主动消息系统事件记录。"""
    stripped = str(text or "").strip()
    return stripped.startswith(MARKER_PREFIX) or stripped == BARE_MARKER


class BandDecisionService:
    """调度档位决策与定时器管理。"""

    def __init__(self, plugin: Any) -> None:
        self.plugin = plugin
        # 每个会话最新一次决策的代次：旧回调据此自动作废。
        self._generations: dict[str, int] = {}
        # 会话 -> 决策定时器
        self._timers: dict[str, asyncio.TimerHandle] = {}
        # 会话 -> 正在执行的决策代次：模型调用与写回期间持有。
        self._active: dict[str, int] = {}

    # ------------------------------------------------------------------
    # 定时器管理
    # ------------------------------------------------------------------
    def _next_generation(self, session_id: str) -> int:
        current = self._generations.get(session_id, 0) + 1
        self._generations[session_id] = current
        return current

    def _cancel_timer(self, session_id: str) -> None:
        timer = self._timers.pop(session_id, None)
        if timer is None:
            return
        try:
            timer.cancel()
        except Exception:
            pass

    def cancel(self, session_id: str) -> None:
        """取消指定会话的决策定时器并使其代次失效。"""
        normalized = self.plugin.session_service.normalize_session_id(session_id)
        self._next_generation(normalized)
        self._cancel_timer(normalized)
        self._active.pop(normalized, None)

    def cancel_all(self) -> None:
        """插件终止时取消全部决策定时器并使执行中的决策失效。"""
        targets = set(self._timers) | set(self._active) | set(self._generations)
        for session_id in targets:
            self._next_generation(session_id)
            self._cancel_timer(session_id)
            self._active.pop(session_id, None)

    def is_scheduled(self, session_id: str) -> bool:
        """该会话当前是否有等待中或执行中的决策。"""
        normalized = self.plugin.session_service.normalize_session_id(session_id)
        return normalized in self._timers or normalized in self._active

    def request_decision(self, session_id: str) -> bool:
        """为会话安排一次延迟决策；不满足条件时返回 False。

        仅私聊、band 策略、已启用且未静默的会话参与；
        重复调用会重置延迟（用户连续发言只分析最后一段）。
        """
        plugin = self.plugin
        if getattr(plugin, "_terminating", False):
            return False

        normalized = plugin.session_service.normalize_session_id(session_id)
        parsed = plugin.session_service.parse_session_id(normalized)
        if not parsed or not is_friend_type(parsed[1]):
            # 群聊排期由沉默计时器驱动，不参与档位决策。
            return False

        session_config = plugin.config_service.get_session_config(normalized)
        if not session_config or not session_config.get(ENABLED_KEY, False):
            self.cancel(normalized)
            return False

        schedule_conf = session_config.get("schedule_settings") or {}
        if resolve_strategy(schedule_conf) != STRATEGY_BAND:
            self.cancel(normalized)
            return False

        session_info = plugin.session_data.get(normalized)
        if plugin.scheduler_service.is_muted(session_info):
            self.cancel(normalized)
            return False

        # 免打扰时段内不触发决策：否则凌晨会被反复决策，还可能把排期顶回夜里。
        if self._in_quiet_hours(schedule_conf):
            self.cancel(normalized)
            return False

        # 排期任务已被取消时不再发起决策，避免把已取消的排期重新登记回来。
        scheduler = getattr(plugin, "scheduler", None)
        if scheduler is not None:
            try:
                if scheduler.get_job(normalized) is None:
                    return False
            except Exception:
                pass

        delay_seconds = resolve_decision_delay_seconds(schedule_conf)
        self._cancel_timer(normalized)
        self._active.pop(normalized, None)
        generation = self._next_generation(normalized)
        # 记录决策发起时用户最后发言时间：决策期间用户再发言则作废本次结果。
        user_marker = self._last_user_message_time(normalized)

        def _callback(captured=normalized, token=generation, marker=user_marker):
            if self._generations.get(captured) != token:
                return
            self._timers.pop(captured, None)
            self._active[captured] = token
            plugin._track_task(
                asyncio.create_task(self._run_decision(captured, token, marker))
            )

        try:
            loop = asyncio.get_running_loop()
            self._timers[normalized] = loop.call_later(delay_seconds, _callback)
        except RuntimeError:
            # 非事件循环上下文（如启动期同步调用）：不建立决策定时器。
            return False

        logger.debug(
            f"[主动消息] 已为 {plugin.session_service.get_session_log_str(normalized, session_config)} "
            f"安排 {delay_seconds} 秒后的调度档位决策喵。"
        )
        return True

    # ------------------------------------------------------------------
    # 决策执行
    # ------------------------------------------------------------------
    async def _run_decision(
        self, session_id: str, generation: int, user_marker: float
    ) -> None:
        """调用决策模型并根据结果覆盖排期。"""
        plugin = self.plugin
        try:
            if getattr(plugin, "_terminating", False):
                return

            session_config = plugin.config_service.get_session_config(session_id)
            if not session_config or not session_config.get(ENABLED_KEY, False):
                return
            schedule_conf = session_config.get("schedule_settings") or {}
            if resolve_strategy(schedule_conf) != STRATEGY_BAND:
                return
            if self._in_quiet_hours(schedule_conf):
                return

            if self._generations.get(session_id) != generation:
                return
            if plugin.scheduler_service.is_muted(plugin.session_data.get(session_id)):
                return
            # 决策期间用户又发言：交给新一次决策，丢弃本次结果。
            if self._last_user_message_time(session_id) > float(user_marker or 0):
                logger.debug(
                    f"[主动消息] {plugin.session_service.get_session_log_str(session_id, session_config)} "
                    "的调度档位决策期间出现新消息，放弃本次结果喵。"
                )
                return

            meta: dict[str, Any] = {}
            try:
                decision = await self._ask_decision_model(
                    session_id, session_config, meta
                )
            except Exception as e:  # noqa: BLE001 - 决策失败不能中断排期
                logger.warning(
                    f"[主动消息] {plugin.session_service.get_session_log_str(session_id, session_config)} "
                    f"的调度档位决策调用失败，保留兜底排期喵: {e}"
                )
                logger.debug(traceback.format_exc())
                decision = ("", "")

            if getattr(plugin, "_terminating", False):
                return
            if decision is None:
                # 聊天历史读取失败：不应用模型结果，仅记录失败状态并保留兜底排期。
                band, raw_text = "", ""
                history_failed = True
            else:
                band, raw_text = decision
                history_failed = False
            await self._apply_decision(
                session_id,
                generation,
                user_marker,
                band,
                raw_text,
                failure_reason="history_failed" if history_failed else "",
                meta=meta,
            )
            self._print_decision_card(session_id, session_config, meta)
        finally:
            if self._active.get(session_id) == generation:
                self._active.pop(session_id, None)

    async def _ask_decision_model(
        self,
        session_id: str,
        session_config: dict,
        meta: dict[str, Any] | None = None,
    ) -> tuple[str, str] | None:
        """构造决策提示词并调用 decisions 场景模型。

        返回 None 表示历史读取失败，调用方应保留兜底排期。
        """
        plugin = self.plugin
        schedule_conf = session_config.get("schedule_settings") or {}
        history_limit = resolve_decision_history_limit(schedule_conf)
        history_text, history_failed = await self._load_history_text(
            session_id, history_limit
        )
        if history_failed:
            logger.warning(
                f"[主动消息] {plugin.session_service.get_session_log_str(session_id, session_config)} "
                "的调度档位决策读取聊天历史失败，保留兜底排期喵。"
            )
            return None
        session_info = plugin.session_data.get(session_id) or {}
        try:
            unanswered_count = int(session_info.get("unanswered_count", 0) or 0)
        except (TypeError, ValueError):
            unanswered_count = 0

        last_time = self._last_user_message_time(session_id)
        silence_text = (
            format_relative_age(
                datetime.fromtimestamp(last_time, plugin.timezone), plugin.timezone
            )
            if last_time > 0
            else ""
        )
        previous_band = str(session_info.get("previous_schedule_band") or "")
        user_prompt = build_decision_user_prompt(
            current_time=format_current_time(plugin.timezone),
            unanswered_count=unanswered_count,
            last_band_label=band_label(previous_band),
            silence_text=silence_text,
            history_text=history_text,
        )

        trace: dict = {}
        response, _ = await plugin.llm_service.generate_llm_response(
            session_id,
            session_config,
            [],
            build_decision_system_prompt(schedule_conf),
            unanswered_count,
            prepared_prompt=user_prompt,
            extra_parts=[],
            scene=ModelScene.DECISIONS,
            trace=trace,
            quiet=True,
        )
        if meta is not None:
            meta["trace"] = trace
            if response is not None:
                meta["raw_text"] = plugin.llm_service.extract_response_text(response)
        if response is None:
            return "", ""
        raw_text = plugin.llm_service.extract_response_text(response)
        band = parse_decision_band(raw_text)
        logger.debug(
            f"[主动消息] {plugin.session_service.get_session_log_str(session_id, session_config)} "
            f"的调度档位决策结果：{band or '无法解析'}（原始输出 {raw_text[:40]!r}）喵。"
        )
        return band, raw_text

    async def _load_history_text(self, session_id: str, limit: int) -> tuple[str, bool]:
        """只读读取最近对话历史并格式化为决策用文本。

        返回 (文本, 是否读取失败)：
        前者保留兜底排期，后者允许模型按无历史做决定。

        决策模型是旁路分析，绝不能创建新对话或改动会话状态，
        因此这里直接用 conversation_manager 读取现有对话。
        """
        plugin = self.plugin
        manager = getattr(
            getattr(plugin, "context", None), "conversation_manager", None
        )
        if manager is None:
            return "", False
        try:
            conversation_id = await manager.get_curr_conversation_id(session_id)
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[主动消息] 决策读取对话 ID 失败喵: {e}")
            return "", True
        if not conversation_id:
            return "", False

        try:
            conversation = await manager.get_conversation(session_id, conversation_id)
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[主动消息] 决策读取对话内容失败喵: {e}")
            return "", True
        if conversation is None:
            return "", False

        records, ok = await try_load_conversation_history(conversation)
        if not ok:
            logger.debug("[主动消息] 决策读取对话历史失败喵。")
            return "", True

        lines: list[str] = []
        for record in records[-max(int(limit or 0), 1) :]:
            if not isinstance(record, dict):
                continue
            role = str(record.get("role") or "").strip().lower()
            content = record.get("content", "")
            text = reduce_segment_text(content)
            text = " ".join(str(text or "").split())
            if not text:
                continue
            if len(text) > DECISION_HISTORY_LINE_MAX_CHARS:
                text = text[:DECISION_HISTORY_LINE_MAX_CHARS] + "…"
            if _is_system_event(text):
                # 主动消息存档是插件写入的系统事件：标成「对方」会让模型误以为用户说的。
                lines.append(f"{DECISION_EVENT_LABEL} {text}")
                continue
            speaker = "对方" if role == "user" else "我"
            lines.append(f"{speaker}: {text}")
        return "\n".join(lines), False

    # ------------------------------------------------------------------
    # 应用决策结果
    # ------------------------------------------------------------------
    async def _apply_decision(
        self,
        session_id: str,
        generation: int,
        user_marker: float,
        band: str,
        raw_text: str,
        *,
        failure_reason: str = "",
        meta: dict[str, Any] | None = None,
    ) -> None:
        """把决策档位写回会话状态并覆盖排期。

        failure_reason 非空表示历史读取失败等前置失败：仅记录失败状态，
        不应用模型结果，保留兜底排期。
        """
        plugin = self.plugin
        broadcast_reason = ""

        async with plugin.data_lock:
            if meta is not None:
                meta["applied"] = False
            if (
                getattr(plugin, "_terminating", False)
                or self._generations.get(session_id) != generation
            ):
                if meta is not None:
                    meta["silent_skip"] = True
                return
            session_config = plugin.config_service.get_session_config(session_id)
            if not session_config or not session_config.get(ENABLED_KEY, False):
                if meta is not None:
                    meta["silent_skip"] = True
                return
            schedule_conf = session_config.get("schedule_settings") or {}
            if resolve_strategy(schedule_conf) != STRATEGY_BAND:
                if meta is not None:
                    meta["silent_skip"] = True
                return
            session_payload = plugin.session_data.setdefault(session_id, {})
            if plugin.scheduler_service.is_muted(session_payload):
                if meta is not None:
                    meta["applied_text"] = "会话已处于静默态，未覆盖排期"
                return
            if self._last_user_message_time(session_id) > float(user_marker or 0):
                if meta is not None:
                    meta["applied_text"] = "决策期间用户有新发言，结果作废"
                return
            # 兜底任务已触发或已被移除时不再覆盖排期，避免与正在进行的运行重叠。
            scheduler = getattr(plugin, "scheduler", None)
            if scheduler is not None:
                try:
                    if scheduler.get_job(session_id) is None:
                        if meta is not None:
                            meta["applied_text"] = "兜底任务已触发或取消，未覆盖排期"
                        logger.debug(
                            f"[主动消息] {plugin.session_service.get_session_log_str(session_id, session_config)} "
                            "的兜底任务已不存在，放弃本次调度档位决策结果喵。"
                        )
                        return
                except Exception:
                    pass
            session_log = plugin.session_service.get_session_log_str(
                session_id, session_config
            )

            if not band:
                # 失败只记计数，保留原有兜底排期，不影响下一次主动消息。
                failures = (
                    int(session_payload.get("band_decision_failures", 0) or 0) + 1
                )
                session_payload["band_decision_failures"] = failures
                session_payload["band_decision_ok"] = False
                session_payload["band_decision_at"] = time.time()
                await plugin.storage_service.save_data()
                if failure_reason == "history_failed":
                    logger.warning(
                        f"[主动消息] {session_log} 的调度档位决策读取聊天历史失败"
                        f"（连续失败 {failures} 次），本档位保留兜底排期喵。"
                    )
                else:
                    logger.warning(
                        f"[主动消息] {session_log} 的调度档位决策无法解析结果"
                        f"（连续失败 {failures} 次），本档位保留兜底排期喵。"
                    )
                broadcast_reason = "band_decision_failed"
            else:
                broadcast_reason = await self._apply_band_locked(
                    session_id,
                    session_log,
                    schedule_conf,
                    session_payload,
                    band,
                    meta,
                )
            if meta is not None and not band:
                meta["applied"] = False
                meta["applied_text"] = "保留原兜底排期（模型输出无效）"

        if broadcast_reason:
            await self._notify_web_console(broadcast_reason)

    def _print_decision_card(
        self, session_id: str, session_config: dict, meta: dict[str, Any]
    ) -> None:
        """输出紧凑的调度档位决策卡片。"""
        if not meta or meta.get("silent_skip") or not meta.get("applied_text"):
            return
        try:
            if getattr(self.plugin, "_terminating", False):
                return
            from ..pipeline.run_report_panel import print_mini_card

            session_label = self.plugin.session_service.get_session_log_str(
                session_id, session_config
            )
            band = str(meta.get("band") or "")
            label = band_label(band) if band else ""
            if band and label and label != band:
                band_text = f"{band} · {label}"
            else:
                band_text = band or "无法解析"
            trace = meta.get("trace") or {}
            model = str(trace.get("model") or "") or "默认模型"
            provider_id = str(trace.get("provider_id") or "")
            model_text = f"{model}（{provider_id}）" if provider_id else model
            elapsed = float(trace.get("elapsed_seconds") or 0.0)
            applied_text = str(
                meta.get("applied_text") or meta.get("discard_reason") or "未应用"
            )
            rows = [
                ("📋 会话", session_label),
                ("🎯 决策档位", band_text),
                ("🧠 决策模型", f"{model_text} · {elapsed:.2f}s"),
                ("📅 排期结果", applied_text),
            ]
            print_mini_card(
                "调度档位决策",
                rows,
                session_id=session_id,
                plugin=self.plugin,
            )
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[主动消息] 打印档位决策卡片失败喵: {e}")

    async def _apply_band_locked(
        self,
        session_id: str,
        session_log: str,
        schedule_conf: dict,
        session_payload: dict,
        band: str,
        meta: dict[str, Any] | None = None,
    ) -> str:
        """持锁状态下应用决策档位；返回需要广播的原因，空串表示不广播。"""
        plugin = self.plugin
        decided_at = time.time()

        if band == BAND_SILENCE:
            # 静默会清空全部调度字段，决策标记要在清理后再写回。
            plugin.scheduler_service.clear_session_schedule_state(
                session_id, keep_mute=False
            )
            try:
                plugin.scheduler.remove_job(session_id)
            except Exception:
                pass
            plugin.scheduler_service.purge_related_jobs(session_id)
            plugin.scheduler_service.apply_mute(
                session_payload,
                mode="indefinite",
                reason="model_silence",
            )
            session_payload["last_schedule_band"] = BAND_SILENCE
            session_payload["band_decision_failures"] = 0
            session_payload["band_decision_ok"] = True
            session_payload["band_decision_at"] = decided_at
            if meta is not None:
                meta["applied"] = True
                meta["band"] = band
                meta["applied_text"] = "已进入无限期静默（等待用户发言唤醒）"
            logger.debug(
                f"[主动消息] {session_log} 的调度档位决策判定不再主动开口，"
                "已进入静默态，等待用户下次发言唤醒喵。"
            )
            await plugin.storage_service.save_data()
            return "band_decision"

        (
            run_date,
            scheduled_at,
            min_interval,
            max_interval,
            random_interval,
            next_trigger_time,
        ) = plugin.scheduler_service.compute_next_trigger(schedule_conf, band)

        # 决策结果可能落在免打扰时段：顺延到免打扰结束再按档位区间随机延迟，
        # 避免到点被 GATE 拦下后重新排期又触发一次决策，也保留打散性。
        deferred_time = self._defer_quiet_hours(schedule_conf, next_trigger_time, band)
        if deferred_time != next_trigger_time:
            next_trigger_time = deferred_time
            random_interval = max(int(next_trigger_time - scheduled_at), 1)
            # 展示口径跟随实际排期，避免卡片仍显示原档位取样值。
            min_interval = max_interval = random_interval
            run_date = datetime.fromtimestamp(next_trigger_time, tz=plugin.timezone)
            logger.debug(
                f"[主动消息] {session_log} 的决策排期命中免打扰时段，已顺延至："
                f"{run_date.strftime('%Y-%m-%d %H:%M:%S')} 喵。"
            )

        # 先登记任务再写状态字段：登记失败时旧兜底任务与旧状态保持一致。
        # 同一轮次只改触发时间：沿用已有提示词预选，避免重复抽一次模板。
        # 同时继承原任务触发来源与详情（如静默自动触发），避免被默认 SCHEDULE 覆盖。
        trigger = TriggerSource.SCHEDULE
        trigger_detail = ""
        try:
            job = plugin.scheduler.get_job(session_id)
            args = list(getattr(job, "args", None) or []) if job is not None else []
            if len(args) > 1 and args[1] is not None:
                trigger = (
                    args[1]
                    if isinstance(args[1], TriggerSource)
                    else TriggerSource(args[1])
                )
            if len(args) > 2 and isinstance(args[2], str):
                trigger_detail = args[2]
        except Exception:
            trigger = TriggerSource.SCHEDULE
            trigger_detail = ""
        plugin.scheduler_service.add_chat_job(
            session_id,
            run_date,
            scheduled_at=scheduled_at,
            resample_preset=False,
            trigger=trigger,
            trigger_detail=trigger_detail,
        )
        session_payload["next_trigger_time"] = next_trigger_time
        session_payload["last_scheduled_at"] = scheduled_at
        session_payload["last_schedule_min_interval_seconds"] = min_interval
        session_payload["last_schedule_max_interval_seconds"] = max_interval
        session_payload["last_schedule_random_interval_seconds"] = random_interval
        session_payload["last_schedule_band"] = band
        session_payload["band_decision_failures"] = 0
        session_payload["band_decision_ok"] = True
        session_payload["band_decision_at"] = decided_at
        # 预选按排期时刻绑定轮次。
        preset_service = getattr(plugin, "prompt_preset_service", None)
        if preset_service is not None:
            try:
                preset_service.retarget_round(session_id, scheduled_at)
            except Exception as e:  # noqa: BLE001 - 同步失败只影响预选复用
                logger.debug(f"[主动消息] 同步预选轮次标识失败喵: {e}")
        await plugin.storage_service.save_data()

        label = band_label(band)
        if meta is not None:
            meta["applied"] = True
            meta["band"] = band
            meta["applied_text"] = run_date.strftime("%Y-%m-%d %H:%M:%S")
        logger.debug(
            f"[主动消息] {session_log} 的调度档位决策完成"
            f"{'（' + label + '）' if label else ''}，已覆盖排期为："
            f"{run_date.strftime('%Y-%m-%d %H:%M:%S')} 喵。"
        )
        return "band_decision"

    # ------------------------------------------------------------------
    # 辅助
    # ------------------------------------------------------------------
    def _in_quiet_hours(self, schedule_conf: dict) -> bool:
        """当前是否处于免打扰时段；未启用时返回 False。"""
        if not schedule_conf.get("quiet_hours_enabled", True):
            return False
        return is_quiet_time(
            str(schedule_conf.get("quiet_hours", "1-7")), self.plugin.timezone
        )

    def _defer_quiet_hours(
        self, schedule_conf: dict, trigger_time: float, band: str
    ) -> float:
        """把命中免打扰时段的触发时间顺延到免打扰结束，并按档位随机延迟。"""
        if not schedule_conf.get("quiet_hours_enabled", True):
            return trigger_time
        delay_range: tuple[int, int] | None = None
        if is_time_band(band):
            low_minutes, high_minutes = resolve_bands(schedule_conf).get(band, (0, 0))
            low = max(low_minutes * 60, MIN_BAND_INTERVAL_SECONDS)
            high = max(high_minutes * 60, low)
            delay_range = (low, high)
        else:
            # random / silence 等特殊档位没有区间可采样，给一段小抖动避免整点齐发。
            delay_range = (
                MIN_BAND_INTERVAL_SECONDS,
                MIN_BAND_INTERVAL_SECONDS * 5,
            )
        return defer_out_of_quiet_hours(
            str(schedule_conf.get("quiet_hours", "1-7")),
            trigger_time,
            self.plugin.timezone,
            delay_range=delay_range,
        )

    def _last_user_message_time(self, session_id: str) -> float:
        """读取会话最近一次用户发言时间；缺失时返回 0。"""
        plugin = self.plugin
        value = 0.0
        try:
            value = float(plugin.last_message_times.get(session_id, 0) or 0)
        except (TypeError, ValueError):
            value = 0.0
        if value <= 0:
            payload = plugin.session_data.get(session_id)
            if isinstance(payload, dict):
                try:
                    value = float(payload.get("last_message_time", 0) or 0)
                except (TypeError, ValueError):
                    value = 0.0
        return value

    async def _notify_web_console(self, reason: str) -> None:
        """通知 Web 控制台刷新任务卡片。"""
        web = getattr(self.plugin, "web_admin_server", None)
        if not web:
            return
        try:
            await web._broadcast_update(reason)
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[主动消息] 广播 {reason} 状态失败喵: {e}")


__all__ = ["BandDecisionService"]
