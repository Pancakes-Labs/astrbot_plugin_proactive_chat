"""调度器与计时器服务。

由旧 core/task_scheduler.py 等价搬迁而来，调度、计时器与持久化逻辑保持不变。
"""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Callable
from datetime import datetime
from typing import Any

from astrbot.api import logger

from ...utils.time_utils import defer_out_of_quiet_hours, is_quiet_time
from ..domain.config_keys import (
    ENABLED_KEY,
    GROUP_SILENCE_SETTINGS_KEY,
    SESSION_DEFAULTS_KEY,
    SESSION_LIST_KEY,
    STARTUP_CHECK_SETTINGS_KEY,
)
from ..domain.domain_enums import TriggerSource
from ..domain.group_independent import (
    INDEPENDENT_INTERVAL_KEY,
    INDEPENDENT_NEXT_TIME_KEY,
    INDEPENDENT_RANGE_KEY,
    is_group_independent_enabled,
    resolve_independent_interval_minutes,
)
from ..domain.run_report import RunReport
from ..domain.schedule_band import (
    BAND_SILENCE,
    DECISION_FALLBACK_BUFFER_SECONDS,
    STRATEGY_BAND,
    band_interval_seconds,
    is_random_band,
    resolve_decision_delay_seconds,
    resolve_strategy,
)
from ..domain.session_key import is_friend_type, is_group_type
from ..domain.unanswered_counter import (
    REASON_MISSING_WITH_HISTORY,
    UNANSWERED_COUNT_KEY,
    UNTRUSTED_MARK_KEY,
    is_unanswered_limit_enabled,
    mark_untrusted,
    reaches_max_unanswered,
    resolve_unanswered_state,
)

# 静默态取值
MUTE_MODE_INDEFINITE = "indefinite"
MUTE_MODE_UNTIL = "until"


class SchedulerService:
    """定时任务、自动触发与沉默计时服务。"""

    def __init__(self, plugin: Any) -> None:
        self.plugin = plugin
        # 计时器代次表：旧回调据此判断自己是否已被替换。
        self._timer_generations: dict[str, int] = {}
        # Web 端 finish/reset 会同时操作计时器与任务，按会话串行更安全。
        self._timer_locks: dict[str, asyncio.Lock] = {}
        # 独立计时器看门狗：周期性补齐因异常或竞态缺失的计时器，保证启用即常活。
        self._independent_watchdog_task: asyncio.Task | None = None
        self._independent_watchdog_interval: float = 30.0

    # ------------------------------------------------------------------
    # 内部辅助：Web 控制台状态广播
    # ------------------------------------------------------------------
    async def _notify_web_console(self, reason: str) -> None:
        """通知 Web 控制台刷新计时器卡片。

        计时器到期后若不广播，前端只能靠慢轮询发现，卡片会长期残留过期状态。
        广播异常一律吞掉，不能影响调度主流程。
        """
        web = getattr(self.plugin, "web_admin_server", None)
        if not web:
            return
        try:
            await web._broadcast_update(reason)
        except Exception as e:
            logger.debug(f"[主动消息] 广播 {reason} 状态失败喵: {e}")

    # ------------------------------------------------------------------
    # 自动触发
    # ------------------------------------------------------------------
    # 计时器代次：每次重建都递增，旧回调只认自己那一代，避免已被替换的
    # 回调在新的计时器上生效（重置后提前触发或误删卡片）。
    def _next_timer_generation(self, key: str) -> int:
        current = self._timer_generations.get(key, 0) + 1
        self._timer_generations[key] = current
        return current

    def _current_timer_generation(self, key: str) -> int:
        return self._timer_generations.get(key, 0)

    @staticmethod
    def _section_dict(section: Any, key: str) -> dict[str, Any]:
        """读取配置分组并保证返回 dict。

        管理端接口允许把分组保存成 null，直接链式 .get() 会抛
        AttributeError 并中断整轮排期，因此统一在这里做空值归一。
        """
        if not isinstance(section, dict):
            return {}
        value = section.get(key)
        return value if isinstance(value, dict) else {}

    async def setup_auto_trigger(self, session_id: str, silent: bool = False) -> bool:
        """为指定会话设置自动主动消息触发器，返回是否真正建立计时器。"""
        plugin = self.plugin
        session_id = plugin.session_service.normalize_session_id(session_id)
        session_config = plugin.config_service.get_session_config(session_id)
        if not session_config:
            return False

        auto_trigger_settings = self._section_dict(
            session_config, STARTUP_CHECK_SETTINGS_KEY
        )
        if not auto_trigger_settings.get("enabled", False):
            logger.debug(
                f"[主动消息] {plugin.session_service.get_session_log_str(session_id, session_config)} 未启用启动后检测喵。"
            )
            return False
        auto_trigger_minutes = auto_trigger_settings.get("after_silence_minutes", 5)

        if auto_trigger_minutes <= 0:
            logger.debug(
                f"[主动消息] {plugin.session_service.get_session_log_str(session_id, session_config)} 的自动触发时间设置为0，禁用自动触发喵。"
            )
            return False

        if session_id in plugin.auto_trigger_timers:
            try:
                plugin.auto_trigger_timers[session_id].cancel()
                logger.debug(
                    f"[主动消息] 已取消 {plugin.session_service.get_session_log_str(session_id, session_config)} 现有的自动触发计时器喵。"
                )
            except Exception as e:
                logger.warning(f"[主动消息] 取消自动触发计时器时出错喵: {e}")
            finally:
                del plugin.auto_trigger_timers[session_id]

        generation = self._next_timer_generation(f"auto:{session_id}")

        def _auto_trigger_callback(captured_session_id=session_id, token=generation):
            # 已被重建的计时器回调直接作废，否则会作用到新的计时器上。
            if self._current_timer_generation(f"auto:{captured_session_id}") != token:
                return
            plugin._track_task(
                asyncio.create_task(
                    self.handle_auto_trigger_callback(
                        captured_session_id, auto_trigger_minutes, token
                    )
                )
            )

        try:
            loop = asyncio.get_running_loop()
            delay_seconds = auto_trigger_minutes * 60
            plugin.auto_trigger_timers[session_id] = loop.call_later(
                delay_seconds, _auto_trigger_callback
            )
            if not silent:
                logger.info(
                    f"[主动消息] 已为 {plugin.session_service.get_session_log_str(session_id, session_config)} 设置自动主动消息触发器喵，"
                    f"将在 {auto_trigger_minutes} 分钟后检查是否需要自动触发喵。"
                )
            return True
        except Exception as e:
            logger.error(f"[主动消息] 设置自动触发计时器失败喵: {e}")
            return False

    def iter_related_auto_trigger_keys(self, session_id: str) -> list[str]:
        """列出与目标会话相关的自动触发计时器键（含同目标历史键）。"""
        plugin = self.plugin
        normalized_session_id = plugin.session_service.normalize_session_id(session_id)
        parsed = plugin.session_service.parse_session_id(normalized_session_id)
        target_scope = None
        if parsed:
            _, msg_type, target_id = parsed
            target_scope = (is_friend_type(msg_type), target_id)

        matched: list[str] = []
        for timer_key in list(plugin.auto_trigger_timers.keys()):
            if timer_key == normalized_session_id:
                matched.append(timer_key)
                continue
            if target_scope is None:
                continue
            key_parsed = plugin.session_service.parse_session_id(str(timer_key))
            if not key_parsed:
                continue
            _, key_type, key_target = key_parsed
            if (
                is_friend_type(key_type) == target_scope[0]
                and key_target == target_scope[1]
            ):
                matched.append(timer_key)
        return matched

    async def cancel_auto_trigger(
        self, session_id: str, *, silent: bool = False
    ) -> bool:
        """取消指定会话的自动主动消息触发器（含同目标历史键）。"""
        plugin = self.plugin
        cancelled = False
        log = logger.debug if silent else logger.info
        for timer_key in self.iter_related_auto_trigger_keys(session_id):
            try:
                plugin.auto_trigger_timers[timer_key].cancel()
                cancelled = True
                log(
                    f"[主动消息] 已取消 {plugin.session_service.get_session_log_str(timer_key)} 的自动触发计时器喵。"
                )
            except Exception as e:
                logger.warning(f"[主动消息] 取消自动触发计时器时出错喵: {e}")
            finally:
                plugin.auto_trigger_timers.pop(timer_key, None)
        return cancelled

    async def cancel_all_related_auto_triggers(self, session_id: str) -> bool:
        """取消指定会话及其同目标历史键的自动触发器。"""
        return await self.cancel_auto_trigger(session_id)

    # ------------------------------------------------------------------
    # 持久化任务校验与清理
    # ------------------------------------------------------------------
    def is_persisted_task_still_valid(
        self,
        session_id: str,
        session_info: dict | None,
        current_time: float | None = None,
    ) -> bool:
        """判断持久化任务是否仍然有效且可恢复。"""
        if not isinstance(session_info, dict):
            return False

        session_config = self.plugin.config_service.get_session_config(session_id)
        if not session_config or not session_config.get(ENABLED_KEY, False):
            return False

        check_time = current_time if current_time is not None else time.time()
        next_trigger = session_info.get("next_trigger_time")
        if not isinstance(next_trigger, (int, float)):
            return False

        return check_time < (next_trigger + 60)

    # ------------------------------------------------------------------
    # 静默态（模型主动取消主动消息）
    # ------------------------------------------------------------------
    @staticmethod
    def is_muted(session_info: dict | None, current_time: float | None = None) -> bool:
        """判断会话当前是否处于静默态。

        两种静默语义：
        - indefinite：模型判定不再主动开口，只能由用户下次发言解除；
        - until：临时静默，到期后自动失效。
        """
        if not isinstance(session_info, dict):
            return False
        mode = str(session_info.get("mute_mode") or "")
        if mode == MUTE_MODE_INDEFINITE:
            return True
        if mode != MUTE_MODE_UNTIL:
            return False
        mute_until = session_info.get("mute_until")
        if not isinstance(mute_until, (int, float)):
            return False
        check_time = current_time if current_time is not None else time.time()
        return check_time < float(mute_until)

    @staticmethod
    def apply_mute(
        session_info: dict,
        *,
        mode: str,
        until: float | None = None,
        reason: str = "",
    ) -> None:
        """写入静默态字段。

        只操作内存：调用方通常已持有 data_lock，由它决定何时落盘。
        """
        if not isinstance(session_info, dict):
            return
        session_info["mute_mode"] = str(mode or "")
        session_info["mute_reason"] = str(reason or "")
        if until is not None:
            session_info["mute_until"] = float(until)
        else:
            session_info.pop("mute_until", None)

    @staticmethod
    def clear_mute(session_info: dict | None) -> bool:
        """清除静默态，返回是否确有变更。

        用户发言即代表重新建立了联系，任何静默都必须立即解除，
        否则被静默的会话会在用户已经回来之后仍拒绝排期。
        """
        if not isinstance(session_info, dict):
            return False
        changed = False
        for key in ("mute_mode", "mute_until", "mute_reason"):
            if key in session_info:
                del session_info[key]
                changed = True
        # 静默档位是静默态的一部分：解除静默后不能再残留。
        if str(session_info.get("last_schedule_band") or "") == BAND_SILENCE:
            session_info.pop("last_schedule_band", None)
            changed = True
        return changed

    def clear_session_schedule_state(
        self,
        session_id: str,
        *,
        keep_unanswered_count: bool = True,
        keep_last_message_time: bool = True,
        keep_self_id: bool = True,
        keep_mute: bool = False,
    ) -> bool:
        """清理会话上的调度持久化字段，避免残留幽灵任务状态。"""
        session_info = self.plugin.session_data.get(session_id)
        if not isinstance(session_info, dict):
            return False

        protected_keys = set()
        if keep_unanswered_count:
            protected_keys.add("unanswered_count")
        if keep_last_message_time:
            protected_keys.add("last_message_time")
        if keep_self_id:
            protected_keys.add("self_id")
        if keep_mute:
            # 故障恢复不应撤销已生效的静默，只清排期字段。
            protected_keys.update(("mute_mode", "mute_until", "mute_reason"))

        schedule_keys = {
            "next_trigger_time",
            "last_scheduled_at",
            "last_schedule_min_interval_seconds",
            "last_schedule_max_interval_seconds",
            "last_schedule_random_interval_seconds",
            # 预选模板属于本轮排期的产物：会话被禁用或任务过期后若不清，
            # 下次启用会带着一条用户早已忘记的模板进入新一轮。
            "prompt_preset",
            # 静默与等待评估都是排期态：会话被禁用后若残留，
            # 重新启用时会继续被一条早已失效的静默挡住。
            "mute_mode",
            "mute_until",
            "mute_reason",
            "last_schedule_band",
            # 决策结果与失败计数同样是排期态，切换随机模式后应一并清理。
            "band_decision_at",
            "band_decision_ok",
            "band_decision_failures",
            "previous_schedule_band",
        }

        changed = False
        for key in schedule_keys:
            if key in protected_keys:
                continue
            if key in session_info:
                del session_info[key]
                changed = True

        return changed

    # ------------------------------------------------------------------
    # 调度时间计算（全项目唯一来源）
    # ------------------------------------------------------------------
    def compute_next_trigger(
        self,
        schedule_conf: dict,
        band: str | None = None,
        *,
        silent: bool = False,
    ) -> tuple[datetime, float, int, int, int, float]:
        """计算下一次主动消息的触发时间。

        默认按最小/最大间隔分钟数随机取样（旧行为）。传入具体时间档位时
        改用该档位的配置区间取样，因此智能调度与随机调度共用同一处时间语义。

        档位取值有三种情况，都必须落到同一处实现：
        - 具体时间档位：按档位区间取样；
        - random：模型显式交回控制权，按全局 min/max 取样（与旧行为一致）；
        - 空串/非法值（含 silence）：同样按全局 min/max 取样，属于兜底。

        Returns:
            (run_date, scheduled_at, min_interval, max_interval,
             random_interval, next_trigger_time)
        """
        plugin = self.plugin
        min_interval = int(schedule_conf.get("min_delay_minutes", 30)) * 60
        max_interval = max(
            min_interval,
            int(schedule_conf.get("max_delay_minutes", 600)) * 60,
        )
        # 智能调度下兜底排期不能早于决策窗口：给模型调用留出余量。
        # 模型明确返回 random 时不再抬高，保证按用户配置的区间取样。
        band_text = str(band or "")
        if resolve_strategy(schedule_conf) == STRATEGY_BAND and not is_random_band(
            band_text
        ):
            decision_seconds = resolve_decision_delay_seconds(schedule_conf)
            fallback_min = decision_seconds + DECISION_FALLBACK_BUFFER_SECONDS
            min_interval = max(min_interval, fallback_min)
            max_interval = max(max_interval, min_interval)

        band_interval = band_interval_seconds(str(band or ""), schedule_conf)
        if band_interval > 0:
            random_interval = band_interval
            # band 模式下的区间上下界只用于日志展示，取实际取样值即可，
            # 避免面板显示一个与该档位无关的全局区间。
            min_interval = max_interval = band_interval
        else:
            if is_random_band(band):
                log = logger.debug if silent else logger.info
                log("[主动消息] 模型指定 random 档位，本次间隔按全局随机区间取样喵。")
            random_interval = random.randint(min_interval, max_interval)

        scheduled_at = time.time()
        next_trigger_time = scheduled_at + random_interval
        run_date = datetime.fromtimestamp(next_trigger_time, tz=plugin.timezone)
        return (
            run_date,
            scheduled_at,
            min_interval,
            max_interval,
            random_interval,
            next_trigger_time,
        )

    def purge_related_jobs(
        self, session_id: str, *, exclude_id: str | None = None
    ) -> None:
        """清理同一目标但不同 UMO 的调度任务，防止幽灵任务。

        exclude_id 给出时保留该任务。
        """
        plugin = self.plugin
        parsed = plugin.session_service.parse_session_id(session_id)
        if not parsed:
            return

        _, msg_type, target_id = parsed
        is_friend = is_friend_type(msg_type)

        for job in plugin.scheduler.get_jobs():
            job_id = str(job.id)
            if exclude_id is not None and job_id == exclude_id:
                continue
            job_parsed = plugin.session_service.parse_session_id(job_id)
            if not job_parsed:
                continue
            _, job_type, job_target = job_parsed
            if is_friend_type(job_type) == is_friend and job_target == target_id:
                try:
                    plugin.scheduler.remove_job(job.id)
                except Exception:
                    pass

    def add_chat_job(
        self,
        run_session_id: str,
        run_date: datetime,
        *,
        scheduled_at: float | None = None,
        resample_preset: bool = True,
        trigger: TriggerSource = TriggerSource.SCHEDULE,
        profile: str | None = None,
        silent: bool = False,
        trigger_detail: str = "",
    ) -> None:
        """规范化 session_id，清理同目标历史任务，预选模板并注册定时 job。

        resample_preset=False 用于决策覆盖排期等同一轮次只改时间的场景：
        此时沿用已有预选，避免为同一轮重复抽取一次模板。
        trigger 会随 job 一起传给 check_and_chat，供 PROMPT 阶段区分触发来源；
        profile 非空时优先作为本轮预选的频率配置组。
        """
        plugin = self.plugin
        normalized = plugin.session_service.normalize_session_id(run_session_id)

        if scheduled_at is None:
            session_info = plugin.session_data.get(normalized, {})
            if isinstance(session_info, dict):
                scheduled_at = session_info.get("last_scheduled_at")
        if resample_preset:
            try:
                preset_service = plugin.prompt_preset_service
                if profile:
                    preset_service.pick_for_session(
                        normalized,
                        scheduled_at=scheduled_at,
                        profile=profile,
                    )
                else:
                    preset_service.pick_for_session(
                        normalized, scheduled_at=scheduled_at
                    )
            except TypeError:
                # 兼容旧版预选服务没有 profile 参数的情况。
                try:
                    plugin.prompt_preset_service.pick_for_session(
                        normalized, scheduled_at=scheduled_at
                    )
                except Exception as e:  # noqa: BLE001
                    logger.warning(
                        f"[主动消息] 预选提示词模板失败，生成时将现场抽取喵: {e}"
                    )
            except Exception as e:  # noqa: BLE001 - 预选失败不应阻断排期
                logger.warning(
                    f"[主动消息] 预选提示词模板失败，生成时将现场抽取喵: {e}"
                )

        plugin.scheduler.add_job(
            plugin.check_and_chat,
            "date",
            run_date=run_date,
            args=[normalized, trigger, trigger_detail],
            id=normalized,
            replace_existing=True,
            misfire_grace_time=60,
        )
        # 新任务注册成功后再清理同目标旧任务：注册失败时旧任务仍在。
        self.purge_related_jobs(normalized, exclude_id=normalized)

    def has_related_persisted_task(self, session_id: str) -> bool:
        """判断同一目标是否存在仍可恢复的持久化任务（避免重复触发）。"""
        plugin = self.plugin
        parsed = plugin.session_service.parse_session_id(session_id)
        if not parsed:
            return False

        _, msg_type, target_id = parsed
        is_friend = is_friend_type(msg_type)
        current_time = time.time()

        for existing_id, session_info in list(plugin.session_data.items()):
            existing_parsed = plugin.session_service.parse_session_id(existing_id)
            if not existing_parsed:
                continue
            _, existing_type, existing_target = existing_parsed
            if (
                is_friend_type(existing_type) == is_friend
                and existing_target == target_id
                and self.is_persisted_task_still_valid(
                    existing_id, session_info, current_time=current_time
                )
            ):
                return True

        return False

    def resolve_session_id_for_config(
        self, session_id: str, session_config: dict
    ) -> str:
        """将配置中的会话标识解析为完整 UMO。

        配置只接受完整 UMO；解析失败时返回空串，由调用方按无效配置跳过。
        """
        if self.plugin.session_service.parse_session_id(session_id):
            return session_id
        logger.warning(
            f"[主动消息] 会话 {session_id} 不是完整 UMO，已跳过。"
            "请改用完整会话 UMO（例如 default:FriendMessage:123456789）。"
        )
        return ""

    # ------------------------------------------------------------------
    # 启动初始化
    # ------------------------------------------------------------------
    async def setup_auto_triggers_for_enabled_sessions(
        self, silent: bool = False
    ) -> None:
        """为所有启用了自动触发功能的会话设置自动主动消息触发器。

        分别遍历私聊与群聊配置的 session_list，逐项尝试创建触发器并统计结果。
        silent=True 时汇总 INFO 降级为 DEBUG，供启动汇总大屏替代流水日志。
        """
        plugin = self.plugin
        log = logger.debug if silent else logger.info
        log("[主动消息] 开始检查并设置自动主动消息触发器喵...")

        # 各类跳过原因分别计数，用于汇总日志。
        auto_trigger_count = 0
        skipped_existing = 0
        skipped_invalid = 0
        skipped_disabled = 0
        skipped_max_unanswered = 0
        skipped_untrusted = 0

        # 合并后只有一个会话分组，私聊与群聊统一遍历。
        defaults = plugin.config.get(SESSION_DEFAULTS_KEY, {})
        if defaults.get(ENABLED_KEY, False):
            for session_id in defaults.get(SESSION_LIST_KEY, []) or []:
                result = await self.setup_auto_trigger_for_session_config(
                    defaults, session_id, silent=silent
                )
                if result == "created":
                    auto_trigger_count += 1
                elif result == "existing":
                    skipped_existing += 1
                elif result == "invalid":
                    skipped_invalid += 1
                elif result == "disabled":
                    skipped_disabled += 1
                elif result == "max_unanswered":
                    skipped_max_unanswered += 1
                elif result == "untrusted_count":
                    skipped_untrusted += 1

        # POST /api/config 允许把分组写成 null；直接链式 .get() 会抛异常，
        # 让全局开关命令后续的排期整体中断，这里统一归一化为空字典。
        startup_check = self._section_dict(defaults, STARTUP_CHECK_SETTINGS_KEY)
        has_auto_trigger_config = bool(startup_check.get("enabled", False))

        if auto_trigger_count == 0:
            if has_auto_trigger_config:
                reasons = []
                if skipped_existing:
                    reasons.append(f"{skipped_existing} 个会话已有持久化任务")
                if skipped_invalid:
                    reasons.append(f"{skipped_invalid} 个会话无效或未配置")
                if skipped_disabled:
                    reasons.append(f"{skipped_disabled} 个会话未启用自动触发")
                if skipped_max_unanswered:
                    reasons.append(
                        f"{skipped_max_unanswered} 个会话已达到未回复次数上限"
                    )
                if skipped_untrusted:
                    reasons.append(
                        f"{skipped_untrusted} 个会话未回复计数不可信，保守跳过"
                    )
                reason_str = "，".join(reasons) if reasons else "未发现可设置的会话"
                log(
                    f"[主动消息] 检测到自动主动消息配置，但没有需要设置的触发器喵（{reason_str}）。"
                )
            else:
                log("[主动消息] 没有会话启用自动主动消息功能喵。")
        else:
            log(
                f"[主动消息] 已为 {auto_trigger_count} 个会话设置自动主动消息触发器喵。"
                f"（跳过：已有任务 {skipped_existing}，无效 {skipped_invalid}，未启用 {skipped_disabled}，"
                f"已达未回复上限 {skipped_max_unanswered}，计数不可信 {skipped_untrusted}）"
            )

    async def setup_auto_trigger_for_session_config(
        self, settings: dict, session_id: str, silent: bool = False
    ) -> str:
        """为指定会话配置设置自动触发器。

        返回结果标记：invalid(配置无效) / disabled(未启用) /
        existing(已有持久化任务) / max_unanswered(已达上限) / created(已创建)。
        """
        plugin = self.plugin
        log = logger.debug if silent else logger.info
        session_config = plugin.config_service.get_session_config(session_id)
        if not session_config or not session_config.get(ENABLED_KEY, False):
            return "invalid"

        resolved_session_id = self.resolve_session_id_for_config(
            session_id, session_config
        )
        if not resolved_session_id:
            return "invalid"

        auto_trigger_settings = self._section_dict(
            session_config, STARTUP_CHECK_SETTINGS_KEY
        )
        if not auto_trigger_settings.get("enabled", False):
            logger.debug(
                f"[主动消息] {plugin.session_service.get_session_log_str(resolved_session_id)} 未启用启动后检测喵。"
            )
            return "disabled"

        if self.has_related_persisted_task(resolved_session_id):
            log(
                f"[主动消息] {plugin.session_service.get_session_log_str(resolved_session_id)} 已存在持久化的主动消息任务喵，"
                f"跳过自动触发器设置以避免冲突喵。"
            )
            return "existing"

        schedule_conf = session_config.get("schedule_settings", {})
        max_unanswered = schedule_conf.get("max_unanswered_times", 3)
        state = resolve_unanswered_state(plugin.session_data.get(resolved_session_id))
        # 计数缺失但存在历史调度痕迹时无法证明未达上限，保守跳过，
        # 避免数据丢失后立刻为已达上限的会话重新排期。
        if state.reason == REASON_MISSING_WITH_HISTORY and is_unanswered_limit_enabled(
            max_unanswered
        ):
            logger.warning(
                f"[主动消息] {plugin.session_service.get_session_log_str(resolved_session_id, session_config)} 的未回复计数缺失，"
                "但存在历史调度痕迹，跳过初始化自动触发器设置以避免误排期喵。"
            )
            return "untrusted_count"
        if reaches_max_unanswered(state, max_unanswered):
            log(
                f"[主动消息] {plugin.session_service.get_session_log_str(resolved_session_id, session_config)} 的未回复次数 ({state.count}) "
                f"已达到上限 ({max_unanswered})，跳过初始化自动触发器设置喵。"
            )
            return "max_unanswered"

        logger.debug(
            f"[主动消息] 正在为 {plugin.session_service.get_session_log_str(resolved_session_id)} 设置自动触发器喵。"
        )
        auto_trigger_minutes = auto_trigger_settings.get("after_silence_minutes", 5)
        if auto_trigger_minutes <= 0:
            # 零分钟按现有规则禁用启动检测，不能对外报告已创建。
            logger.debug(
                f"[主动消息] {plugin.session_service.get_session_log_str(resolved_session_id)} 的自动触发时间设置为0，禁用自动触发喵。"
            )
            return "disabled"
        created = await self.setup_auto_trigger(resolved_session_id, silent=True)
        if not created:
            return "disabled"
        log(
            f"[主动消息] 已为 {plugin.session_service.get_session_log_str(resolved_session_id)} 设置启动检测计时器喵，"
            f"将在 {auto_trigger_minutes} 分钟静默后安排一次主动消息喵。"
        )
        return "created"

    async def init_jobs_from_data(self, silent: bool = False) -> dict[str, int]:
        """从已加载的 session_data 中恢复定时任务。

        恢复前先清理无效数据与残留调度状态；已过期或无效的持久化任务
        会被清除而非恢复，避免产生幽灵任务。返回恢复与清理的真实计数。
        """
        plugin = self.plugin
        log = logger.debug if silent else logger.info
        restored_count = 0
        cleaned_runtime_state = 0
        current_time = time.time()

        log(
            f"[主动消息] 开始从数据恢复定时任务喵，当前时间: {datetime.fromtimestamp(current_time)}"
        )

        cleaned_count = self.plugin.storage_service.cleanup_invalid_session_data()
        if cleaned_count > 0:
            log(f"[主动消息] 清理了 {cleaned_count} 个无效的会话数据条目喵。")
            async with plugin.data_lock:
                await plugin.storage_service.save_data()

        logger.debug(f"[主动消息] 会话数据条目数: {len(plugin.session_data)}")

        # 逐会话判断是否具备恢复条件。
        for session_id, session_info in list(plugin.session_data.items()):
            session_config = plugin.config_service.get_session_config(session_id)
            # 配置缺失或已禁用：清理残留调度状态后跳过。
            if not session_config or not session_config.get(ENABLED_KEY, False):
                if self.clear_session_schedule_state(session_id):
                    cleaned_runtime_state += 1
                    log(
                        f"[主动消息] {plugin.session_service.get_session_log_str(session_id, session_config)} 的配置无效或已禁用，已清理残留调度状态喵。"
                    )
                continue

            next_trigger = session_info.get("next_trigger_time")
            if not next_trigger:
                logger.debug(
                    f"[主动消息] {plugin.session_service.get_session_log_str(session_id, session_config)} 没有next_trigger_time，跳过喵"
                )
                continue

            if not self.is_persisted_task_still_valid(
                session_id, session_info, current_time=current_time
            ):
                log(
                    f"[主动消息] {plugin.session_service.get_session_log_str(session_id, session_config)} 的持久化任务已过期或无效，清理后跳过恢复喵。"
                )
                if self.clear_session_schedule_state(session_id):
                    cleaned_runtime_state += 1
                    logger.debug(
                        f"[主动消息] 已清理 {plugin.session_service.get_session_log_str(session_id, session_config)} 的过期持久化状态喵。"
                    )
                continue

            try:
                run_date = datetime.fromtimestamp(next_trigger, tz=plugin.timezone)
                normalized_session_id = plugin.session_service.normalize_session_id(
                    session_id
                )
                existing_job = plugin.scheduler.get_job(normalized_session_id)
                if existing_job:
                    logger.debug(
                        f"[主动消息] {plugin.session_service.get_session_log_str(normalized_session_id, session_config)} 的任务已存在，跳过恢复喵。"
                    )
                    continue

                self.add_chat_job(normalized_session_id, run_date)
                # 恢复任务同样需要档位决策：决策定时器只在内存，重启后已丢失。
                self._request_band_decision(normalized_session_id)
                log(
                    f"[主动消息] 已成功从文件恢复任务喵: {plugin.session_service.get_session_log_str(session_id, session_config)}, 执行时间: {run_date} 喵"
                )
                restored_count += 1
            except Exception as e:
                logger.error(
                    f"[主动消息] 添加 {plugin.session_service.get_session_log_str(session_id, session_config)} 的恢复任务到调度器时失败喵: {e}"
                )
                if self.clear_session_schedule_state(session_id):
                    cleaned_runtime_state += 1
                    logger.warning(
                        f"[主动消息] {plugin.session_service.get_session_log_str(session_id, session_config)} 的恢复任务创建失败，已清理残留持久化状态喵。"
                    )

        if cleaned_runtime_state > 0:
            async with plugin.data_lock:
                await plugin.storage_service.save_data()

        log(f"[主动消息] 任务恢复检查完成，共恢复 {restored_count} 个定时任务喵。")
        if cleaned_runtime_state > 0:
            log(
                f"[主动消息] 启动恢复阶段额外清理了 {cleaned_runtime_state} 个残留调度状态喵。"
            )
        if restored_count == 0:
            log("[主动消息] 没有需要恢复的定时任务喵。")
        return {
            "restored": restored_count,
            "cleaned_invalid": cleaned_count,
            "cleaned_runtime": cleaned_runtime_state,
        }

    async def schedule_next_chat_and_save(
        self,
        session_id: str,
        reset_counter: bool = False,
        cancel_check: Callable[[], bool] | None = None,
        *,
        trigger: TriggerSource = TriggerSource.SCHEDULE,
        silent: bool = False,
        trigger_detail: str = "",
    ) -> bool:
        """安排下一次主动聊天并立即将状态持久化到文件。

        全过程在 data_lock 内完成：迁移会话键 -> 重置计数(可选) ->
        计算触发时间 -> 注册任务 -> 写入调度字段 -> 落盘。
        """
        plugin = self.plugin
        log = logger.debug if silent else logger.info
        if getattr(plugin, "_terminating", False):
            return False

        normalized_session_id = plugin.session_service.normalize_session_id(session_id)
        session_config = plugin.config_service.get_session_config(normalized_session_id)
        if not session_config:
            return False

        schedule_conf = session_config.get("schedule_settings", {})

        async with plugin.data_lock:
            # 静默期内不得排期：否则 RESCHEDULE/自动触发会不断造出注定被
            # MuteStage 拦下的任务，形成静默期的空转重试。
            if self.is_muted(plugin.session_data.get(normalized_session_id)):
                log(
                    f"[主动消息] {plugin.session_service.get_session_log_str(normalized_session_id, session_config)} 处于静默态，跳过排期喵。"
                )
                return False

            # 取消意图与任务登记必须原子：cancel_job 同样在锁内写入标记。
            if cancel_check is not None and cancel_check():
                log(
                    f"[主动消息] {plugin.session_service.get_session_log_str(normalized_session_id, session_config)} 的主动消息已被取消，跳过排期喵。"
                )
                return False

            # 若传入的是非规范键，先把其数据迁移到规范键下。
            if (
                normalized_session_id != session_id
                and session_id in plugin.session_data
            ):
                existing_payload = plugin.session_data.get(session_id, {})
                plugin.session_data.setdefault(normalized_session_id, {}).update(
                    existing_payload
                )
                del plugin.session_data[session_id]

            if normalized_session_id != session_id:
                try:
                    plugin.scheduler.remove_job(session_id)
                except Exception:
                    pass

            reset_payload = plugin.session_data.setdefault(normalized_session_id, {})
            if reset_counter:
                reset_payload["unanswered_count"] = 0
                # 计数被显式重置为 0，此前的「不可信」推断随之失效。
                reset_payload.pop(UNTRUSTED_MARK_KEY, None)

            # 上一轮档位已被本轮排期消费：先留档供决策模型参考，再清掉展示值。
            previous_band = str(reset_payload.get("last_schedule_band") or "")
            if previous_band and previous_band != BAND_SILENCE:
                reset_payload["previous_schedule_band"] = previous_band
            reset_payload.pop("last_schedule_band", None)

            (
                run_date,
                scheduled_at,
                min_interval,
                max_interval,
                random_interval,
                next_trigger_time,
            ) = self.compute_next_trigger(schedule_conf, silent=silent)

            # 先写会话数据再注册任务：预选需要读取本轮 scheduled_at 作为轮次标识。
            session_payload = plugin.session_data.setdefault(normalized_session_id, {})
            session_payload["next_trigger_time"] = next_trigger_time
            session_payload["last_scheduled_at"] = scheduled_at

            self.add_chat_job(
                normalized_session_id,
                run_date,
                scheduled_at=scheduled_at,
                trigger=trigger,
                silent=silent,
                trigger_detail=trigger_detail,
            )
            session_payload["last_schedule_min_interval_seconds"] = min_interval
            session_payload["last_schedule_max_interval_seconds"] = max_interval
            session_payload["last_schedule_random_interval_seconds"] = random_interval
            log(
                f"[主动消息] 已为 {plugin.session_service.get_session_log_str(normalized_session_id, session_config)} 安排下一次主动消息喵，时间：{run_date.strftime('%Y-%m-%d %H:%M:%S')} 喵。"
            )

            await plugin.storage_service.save_data()

        # 智能调度：兜底排期登记完成后再请求决策模型覆盖档位。
        self._request_band_decision(normalized_session_id)
        return True

    def _request_band_decision(self, session_id: str) -> None:
        """请求一次延迟的调度档位决策；决策服务缺失或异常时静默跳过。"""
        service = getattr(self.plugin, "band_decision_service", None)
        if service is None:
            return
        try:
            service.request_decision(session_id)
        except Exception as e:  # noqa: BLE001 - 决策调度失败不影响兜底排期
            logger.warning(f"[主动消息] 请求调度档位决策失败喵: {e}")

    # ------------------------------------------------------------------
    # 群聊沉默计时
    # ------------------------------------------------------------------
    async def reset_group_silence_timer(
        self, session_id: str, *, fresh_start: bool = False
    ) -> None:
        """重置指定群聊的沉默倒计时。

        先取消旧计时器（含原始键与规范键），再按配置的静默分钟数重新计时。
        fresh_start=True 表示由「重新计时」主动重建：此时沉默起点改为当前时刻，
        写进 silence_baselines，而不是覆盖用户的真实发言时间。
        """
        plugin = self.plugin
        normalized_session_id = plugin.session_service.normalize_session_id(session_id)
        session_config = plugin.config_service.get_session_config(normalized_session_id)
        if not session_config or not session_config.get(ENABLED_KEY, False):
            return

        for timer_key in [session_id, normalized_session_id]:
            if timer_key in plugin.group_timers:
                try:
                    plugin.group_timers[timer_key].cancel()
                except Exception as e:
                    logger.warning(
                        f"[主动消息] 取消 {plugin.session_service.get_session_log_str(timer_key, session_config)} 的旧计时器时出错喵: {e}"
                    )
                finally:
                    del plugin.group_timers[timer_key]

        if fresh_start:
            # 独立起点：卡片与日志都从这里读，不动 last_message_times。
            plugin.silence_baselines[normalized_session_id] = time.time()
        else:
            # 真实的用户发言：起点随消息时间走，清掉人为起点以免继续生效。
            plugin.silence_baselines.pop(normalized_session_id, None)

        idle_minutes = (session_config.get(GROUP_SILENCE_SETTINGS_KEY, {}) or {}).get(
            "idle_minutes", 10
        )
        generation = self._next_timer_generation(f"silence:{normalized_session_id}")

        def _schedule_callback(
            captured_session_id=normalized_session_id, token=generation
        ):
            # 重置会重建计时器并递增代次，旧回调据此自动失效。
            if (
                self._current_timer_generation(f"silence:{captured_session_id}")
                != token
            ):
                return
            plugin._track_task(
                asyncio.create_task(
                    self.handle_group_silence_callback(
                        captured_session_id, idle_minutes, timer_generation=token
                    )
                )
            )

        try:
            loop = asyncio.get_running_loop()
            plugin.group_timers[normalized_session_id] = loop.call_later(
                idle_minutes * 60, _schedule_callback
            )
        except Exception as e:
            logger.error(f"[主动消息] 设置沉默倒计时失败喵: {e}")

    # ------------------------------------------------------------------
    # 群聊独立主动消息计时器（不受群聊活跃影响）
    # ------------------------------------------------------------------
    def _independent_running(self) -> set[str]:
        """返回（必要时惰性创建）独立周期运行中的会话集合。"""
        running = getattr(self.plugin, "independent_running_sessions", None)
        if not isinstance(running, set):
            running = set()
            self.plugin.independent_running_sessions = running
        return running

    def is_session_trigger_in_progress(self, session_id: str) -> bool:
        """判断该会话是否有手动普通触发或独立主动消息正在生成投递。"""
        normalized = self.plugin.session_service.normalize_session_id(session_id)
        return (
            normalized in self.plugin.manual_trigger_sessions
            or normalized in self._independent_running()
        )

    def _cancel_group_independent_timer(self, session_id: str) -> None:
        """取消并移除指定群聊的独立计时器，同时使旧回调失效。"""
        plugin = self.plugin
        timer = plugin.group_independent_timers.pop(session_id, None)
        self._next_timer_generation(f"independent:{session_id}")
        if timer is None:
            return
        try:
            timer.cancel()
        except Exception as e:
            logger.warning(f"[主动消息] 取消群聊独立计时器时出错喵: {e}")

    async def cancel_group_independent_timer(self, session_id: str) -> bool:
        """对外取消指定群聊的独立计时器，返回是否确有计时器被移除。"""
        normalized = self.plugin.session_service.normalize_session_id(session_id)
        existed = normalized in self.plugin.group_independent_timers
        self._cancel_group_independent_timer(normalized)
        payload = self.plugin.session_data.get(normalized)
        changed = False
        if isinstance(payload, dict):
            changed = any(
                key in payload
                for key in (
                    INDEPENDENT_NEXT_TIME_KEY,
                    INDEPENDENT_INTERVAL_KEY,
                    INDEPENDENT_RANGE_KEY,
                )
            )
            payload.pop(INDEPENDENT_NEXT_TIME_KEY, None)
            payload.pop(INDEPENDENT_INTERVAL_KEY, None)
            payload.pop(INDEPENDENT_RANGE_KEY, None)
        if changed:
            try:
                async with self.plugin.data_lock:
                    await self.plugin.storage_service.save_data()
            except Exception as e:  # noqa: BLE001 - 取消本身已成功，落盘失败只记日志
                logger.debug(f"[主动消息] 保存独立计时器取消状态失败喵: {e}")
        return existed

    @staticmethod
    def compute_independent_interval_seconds(session_config: dict) -> int:
        """按配置区间随机取一个独立计时器的倒计时秒数。"""
        low, high = resolve_independent_interval_minutes(session_config)
        return random.randint(low * 60, high * 60)

    async def reset_group_independent_timer(
        self,
        session_id: str,
        *,
        delay_seconds: int | None = None,
        silent: bool = False,
    ) -> bool:
        """重置群聊独立主动消息的倒计时；不满足条件时只取消旧计时器。

        delay_seconds 用于免打扰顺延或启动恢复：指定时按该值重新计时，
        不给时按配置区间随机取样。
        """
        plugin = self.plugin
        normalized = plugin.session_service.normalize_session_id(session_id)
        self._cancel_group_independent_timer(normalized)
        if getattr(plugin, "_terminating", False):
            return False
        session_config = plugin.config_service.get_session_config(normalized)
        if not session_config or not session_config.get(ENABLED_KEY, False):
            return False
        parsed = plugin.session_service.parse_session_id(normalized)
        if not parsed or not is_group_type(parsed[1]):
            return False
        if not is_group_independent_enabled(session_config):
            return False

        interval = (
            max(int(delay_seconds), 1)
            if delay_seconds is not None
            else self.compute_independent_interval_seconds(session_config)
        )
        generation = self._next_timer_generation(f"independent:{normalized}")

        def _independent_callback(captured=normalized, token=generation):
            if self._current_timer_generation(f"independent:{captured}") != token:
                return
            plugin._track_task(
                asyncio.create_task(
                    self.handle_group_independent_callback(
                        captured, timer_generation=token
                    )
                )
            )

        try:
            loop = asyncio.get_running_loop()
            plugin.group_independent_timers[normalized] = loop.call_later(
                interval, _independent_callback
            )
        except RuntimeError:
            return False
        except Exception as e:
            logger.error(f"[主动消息] 设置群聊独立计时器失败喵: {e}")
            return False

        session_config_now = session_config
        range_text = self._independent_range_text(session_config_now)
        async with plugin.data_lock:
            payload = plugin.session_data.setdefault(normalized, {})
            if isinstance(payload, dict):
                payload[INDEPENDENT_NEXT_TIME_KEY] = time.time() + interval
                payload[INDEPENDENT_INTERVAL_KEY] = int(interval)
                payload[INDEPENDENT_RANGE_KEY] = range_text
            # 立即落盘目标时刻：避免进程非正常退出后重启重新随机一个 12~36h 的倒计时。
            try:
                await plugin.storage_service.save_data()
            except Exception as e:  # noqa: BLE001 - 落盘失败不影响内存计时器运行
                logger.debug(f"[主动消息] 保存独立计时器目标时刻失败喵: {e}")
        log = logger.debug if silent else logger.info
        log(
            f"[主动消息] 已为 {plugin.session_service.get_session_log_str(normalized, session_config)} "
            f"设置群聊独立计时器，将在约 {max(interval // 60, 1)} 分钟后触发喵。"
        )
        return True

    def _independent_interval_bounds(
        self, session_config: dict[str, Any]
    ) -> tuple[int, int]:
        """读取生效配置中的独立间隔区间（分钟）。"""
        return resolve_independent_interval_minutes(session_config)

    def _independent_range_text(self, session_config: dict[str, Any]) -> str:
        """格式化配置区间文本，用于判断区间是否被修改。"""
        low, high = self._independent_interval_bounds(session_config)
        return f"{low}:{high}"

    @staticmethod
    def _is_independent_handle_alive(timer: Any) -> bool:
        """判断事件循环定时句柄是否仍有效（未被取消且未处于异常状态）。"""
        if timer is None:
            return False
        try:
            if bool(getattr(timer, "cancelled", lambda: False)()):
                return False
        except Exception:  # noqa: BLE001
            pass
        return True

    async def sync_group_independent_timer(
        self, session_id: str, *, silent: bool = False
    ) -> str:
        """按单会话当前生效配置同步独立计时器，返回 created/rebuilt/cancelled/unchanged/disabled。

        启用且尚无存活计时器时创建（正在执行周期的除外，由周期收尾重排）；
        已有计时器但随机区间配置改变时按新区间重排；关闭功能时取消计时器并清除持久化字段。
        """
        plugin = self.plugin
        normalized = plugin.session_service.normalize_session_id(session_id)
        parsed = plugin.session_service.parse_session_id(normalized)
        session_config = plugin.config_service.get_session_config(normalized)
        enabled = bool(
            parsed
            and is_group_type(parsed[1])
            and session_config
            and session_config.get(ENABLED_KEY, False)
            and is_group_independent_enabled(session_config)
        )
        async with self._session_timer_lock(normalized):
            if not enabled:
                existed = normalized in plugin.group_independent_timers
                await self.cancel_group_independent_timer(normalized)
                return "cancelled" if existed else "unchanged"
            if normalized in self._independent_running():
                return "unchanged"
            bounds_text = self._independent_range_text(session_config or {})
            existing_timer = plugin.group_independent_timers.get(normalized)
            if self._is_independent_handle_alive(existing_timer):
                payload = plugin.session_data.get(normalized) or {}
                stored_range = str(payload.get(INDEPENDENT_RANGE_KEY) or "")
                if stored_range:
                    if stored_range == bounds_text:
                        return "unchanged"
                else:
                    # 无区间记录的既有计时器：只要上次间隔仍落在新区间内就不打断倒计时。
                    last_interval = int(payload.get(INDEPENDENT_INTERVAL_KEY) or 0)
                    low, high = self._independent_interval_bounds(session_config or {})
                    if last_interval and low * 60 <= last_interval <= high * 60:
                        return "unchanged"
                created = await self.reset_group_independent_timer(
                    normalized, silent=silent
                )
                return "rebuilt" if created else "disabled"
            # 句柄不存在（周期刚结束断链、异常漏排或意外被取消）：立即补齐，优先沿用未到期的持久化目标时刻。
            if existing_timer is not None:
                plugin.group_independent_timers.pop(normalized, None)
            payload = plugin.session_data.get(normalized) or {}
            deadline = payload.get(INDEPENDENT_NEXT_TIME_KEY)
            delay = None
            stored_range = str(payload.get(INDEPENDENT_RANGE_KEY) or "")
            current_range = self._independent_range_text(session_config or {})
            if (
                isinstance(deadline, (int, float))
                and not isinstance(deadline, bool)
                and (not stored_range or stored_range == current_range)
            ):
                # 仅当保存时的区间与当前配置一致（或未记录区间）时沿用目标时刻；
                # 区间已被调小时按新区间重新抽样，避免旧的长倒计时残留。
                now_ts = time.time()
                _, high_min = self._independent_interval_bounds(session_config or {})
                grace_seconds = max(high_min * 60, 3600)
                if deadline > now_ts - grace_seconds:
                    delay = max(int(deadline - now_ts), 1)
            created = await self.reset_group_independent_timer(
                normalized, delay_seconds=delay, silent=silent
            )
            return "created" if created else "disabled"

    async def setup_group_independent_timers(self, silent: bool = False) -> None:
        """恢复并按当前生效配置对齐全局已知会话的独立计时器，清理失效计时器。"""
        plugin = self.plugin
        defaults = plugin.config.get(SESSION_DEFAULTS_KEY, {})
        if not isinstance(defaults, dict):
            defaults = {}
        # 候选集合合并会话列表、会话覆写、持久化数据、运行中集合与现存计时器。
        raw_candidates = list(defaults.get(SESSION_LIST_KEY, []) or [])
        override_mgr = getattr(plugin, "session_override_manager", None)
        list_overrides = getattr(override_mgr, "list_sessions", None)
        if callable(list_overrides):
            try:
                raw_candidates.extend(list_overrides())
            except Exception:  # noqa: BLE001
                pass
        raw_candidates.extend(plugin.session_data.keys())
        raw_candidates.extend(plugin.group_independent_timers.keys())
        raw_candidates.extend(self._independent_running())
        seen: set[str] = set()
        armed = 0
        cleaned = 0
        for raw_session in raw_candidates:
            if not isinstance(raw_session, str) or not raw_session:
                continue
            normalized = plugin.session_service.normalize_session_id(raw_session)
            if normalized in seen:
                continue
            seen.add(normalized)
            action = await self.sync_group_independent_timer(normalized, silent=silent)
            if action in {"created", "rebuilt"}:
                armed += 1
            elif action == "cancelled":
                cleaned += 1
        if armed or cleaned:
            log = logger.debug if silent else logger.info
            log(
                f"[主动消息] 群聊独立主动消息计时器同步完成：新建/重排 {armed} 个，清理 {cleaned} 个喵。"
            )
            await self._notify_web_console("group_independent_synced")

    def start_group_independent_watchdog(self, interval_seconds: float = 30.0) -> None:
        """启动独立计时器看门狗：周期性补齐缺失计时器并清理已禁用计时器。"""
        self._independent_watchdog_interval = float(interval_seconds)
        task = self._independent_watchdog_task
        if task is not None and not task.done():
            return

        async def _watch_loop() -> None:
            interval = max(float(interval_seconds), 5.0)
            logger.debug(
                f"[主动消息] 群聊独立主动消息看门狗已启动（每 {int(interval)} 秒巡检一次）喵。"
            )
            while not getattr(self.plugin, "_terminating", False):
                try:
                    await asyncio.sleep(interval)
                    if getattr(self.plugin, "_terminating", False):
                        break
                    await self.setup_group_independent_timers()
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001 - 单次巡检失败不影响后续守护
                    logger.warning(f"[主动消息] 独立计时器看门狗巡检异常喵: {e}")

        try:
            self._independent_watchdog_task = asyncio.create_task(
                _watch_loop(), name="proactive_group_independent_watchdog"
            )
            self.plugin._track_task(self._independent_watchdog_task)
        except RuntimeError:
            self._independent_watchdog_task = None

    def stop_group_independent_watchdog(self) -> None:
        """停止独立计时器看门狗任务。"""
        task = self._independent_watchdog_task
        self._independent_watchdog_task = None
        if task is not None and not task.done():
            task.cancel()

    def _emit_independent_report(self, source: Any) -> None:
        """独立链路统一打印出口：在计数与计时器落定后调用。"""
        if source is None:
            return
        try:
            orchestrator = getattr(self.plugin, "orchestrator", None)
            if hasattr(source, "report") and orchestrator is not None:
                orchestrator.emit_run_report(source)
                return
            if getattr(source, "printed", False):
                return
            source.printed = True
            source.finished_mono = time.monotonic()
            from ..pipeline.run_report_panel import print_run_report

            print_run_report(self.plugin, source, session_id=source.session_id)
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[主动消息] 打印独立主动消息报表失败喵: {e}")

    def _new_independent_pre_report(
        self,
        session_id: str,
        trigger_detail: str,
        started_mono: float,
        outcome_code: str,
        *,
        detail_text: str = "",
    ) -> RunReport:
        """为未进入流水线的独立前置拦截构造轻量报表数据。"""
        rep = RunReport(
            session_id=session_id,
            trigger=TriggerSource.GROUP_INDEPENDENT,
            trigger_detail=trigger_detail,
            started_mono=started_mono,
            finished_mono=time.monotonic(),
            pre_blocked=True,
            stage_exit="pre_blocked",
            outcome_code=outcome_code,
            detail_text=detail_text,
        )
        try:
            raw = self.plugin.session_data.get(session_id, {}).get("unanswered_count")
            rep.unanswered_before = int(raw) if raw is not None else 0
            rep.unanswered_after = rep.unanswered_before
        except Exception:
            pass
        return rep

    async def handle_group_independent_callback(
        self, session_id: str, timer_generation: int = 0
    ) -> None:
        """群聊独立计时器自然到点回调。"""
        plugin = self.plugin
        session_id = plugin.session_service.normalize_session_id(session_id)
        running = self._independent_running()
        async with plugin.data_lock:
            if timer_generation and (
                self._current_timer_generation(f"independent:{session_id}")
                != timer_generation
            ):
                return
            if session_id not in plugin.group_independent_timers:
                return
            if session_id in running or session_id in plugin.manual_trigger_sessions:
                # 已有普通手动/独立周期在跑：本轮回调放弃发送，重排下一轮独立倒计时。
                plugin.group_independent_timers.pop(session_id, None)
                defer_reschedule = True
            else:
                plugin.group_independent_timers.pop(session_id, None)
                running.add(session_id)
                defer_reschedule = False

        if defer_reschedule:
            await self.reset_group_independent_timer(session_id)
            return

        generation = timer_generation or self._current_timer_generation(
            f"independent:{session_id}"
        )
        started_mono = time.monotonic()
        try:
            result = await self._run_group_independent_cycle(
                session_id, trigger_detail="独立计时器自然到点"
            )
        except Exception as e:
            logger.error(f"[主动消息] 群聊独立计时器回调执行异常喵: {e}")
            rep = self._new_independent_pre_report(
                session_id,
                "独立计时器自然到点",
                started_mono,
                "",
            )
            rep.stage_exit = "exception"
            rep.pre_blocked = False
            rep.abort_reason = f"{type(e).__name__}: {e}"
            result = {
                "status": "failed",
                "reason": str(e),
                "report_source": rep,
            }
        finally:
            running.discard(session_id)

        # 期间若用户重新抽取或手动触发过，代次已变，尊重用户的新计时安排不覆盖。
        try:
            if (
                generation
                and self._current_timer_generation(f"independent:{session_id}")
                != generation
            ):
                pass
            elif result.get("status") == "deferred":
                await self.reset_group_independent_timer(
                    session_id,
                    delay_seconds=int(result.get("delay_seconds") or 0) or None,
                    silent=True,
                )
                await self._notify_web_console("group_independent_deferred")
            else:
                # 无论成功发送还是被静默/未回复上限拦截，自然到点后都重排下一轮独立倒计时。
                await self.reset_group_independent_timer(session_id, silent=True)
                await self._notify_web_console("group_independent_finished")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[主动消息] 重排群聊独立计时器失败喵: {e}")
        finally:
            self._emit_independent_report(result.get("report_source"))

    async def trigger_group_independent_now(self, session_id: str) -> dict[str, Any]:
        """手动立即触发一次独立主动消息（走独立模板组与成功重置语义），随后重排倒计时。"""
        plugin = self.plugin
        session_id = plugin.session_service.normalize_session_id(session_id)
        running = self._independent_running()
        delay_override: int | None = None
        acquired = False
        generation = self._current_timer_generation(f"independent:{session_id}")
        result: dict[str, Any] = {"status": "failed", "reason": "unknown"}
        started_mono = time.monotonic()
        try:
            async with self._session_timer_lock(session_id):
                # 占用检查与登记放在无任何 await 的同一同步步中完成，杜绝与普通手动指令的 TOCTOU 窗口。
                if self.is_session_trigger_in_progress(session_id):
                    return {
                        "ok": False,
                        "reason": "in_progress",
                        "message": "该会话正在执行主动消息，请稍候",
                    }
                self._cancel_group_independent_timer(session_id)
                generation = self._current_timer_generation(f"independent:{session_id}")
                running.add(session_id)
                acquired = True
            # 持久化字段的清理放到占用登记之后，期间普通手动指令已会被 running 拦截。
            async with plugin.data_lock:
                payload = plugin.session_data.get(session_id)
                if isinstance(payload, dict):
                    payload.pop(INDEPENDENT_NEXT_TIME_KEY, None)
                    payload.pop(INDEPENDENT_INTERVAL_KEY, None)
            result = await self._run_group_independent_cycle(
                session_id, trigger_detail="手动触发独立链路"
            )
        except Exception as e:  # noqa: BLE001 - 保证计时器重排与占用释放
            logger.error(f"[主动消息] 手动触发群聊独立主动消息异常喵: {e}")
            rep = self._new_independent_pre_report(
                session_id,
                "手动触发独立链路",
                started_mono,
                "",
            )
            rep.stage_exit = "exception"
            rep.pre_blocked = False
            rep.abort_reason = f"{type(e).__name__}: {e}"
            result = {"status": "failed", "reason": str(e), "report_source": rep}
        finally:
            if acquired:
                running.discard(session_id)
                if (
                    self._current_timer_generation(f"independent:{session_id}")
                    == generation
                    and session_id not in plugin.group_independent_timers
                ):
                    try:
                        if result.get("status") == "deferred":
                            delay_override = (
                                int(result.get("delay_seconds") or 0) or None
                            )
                        await self.reset_group_independent_timer(
                            session_id,
                            delay_seconds=delay_override,
                            silent=True,
                        )
                    except Exception as e:  # noqa: BLE001
                        logger.warning(
                            f"[主动消息] 手动独立触发后重排倒计时失败喵: {e}"
                        )
                await self._notify_web_console("group_independent_finished")
            self._emit_independent_report(result.get("report_source"))

        status = str(result.get("status") or "")
        if status == "sent":
            return {
                "ok": True,
                "status": status,
                "message": "已发送本轮独立主动消息，并重新安排下一轮倒计时",
            }
        if status in {"muted", "max_unanswered", "untrusted_count", "deferred"}:
            message_map = {
                "muted": "会话当前处于静默态",
                "max_unanswered": "未回复次数已达上限",
                "untrusted_count": "未回复次数不可信，请人工确认后再触发",
                "deferred": "当前处于免打扰时段，已顺延到免打扰结束后执行",
            }
            return {"ok": False, "reason": status, "message": message_map[status]}

        reason_text = str(result.get("reason") or "") or "生成或投递未完成"
        reason_labels = {
            "quiet_hours": "当前处于免打扰时段",
            "session_disabled": "该会话主动消息已被关闭",
            "session_config_missing": "会话配置不存在",
        }
        friendly_reason = reason_labels.get(reason_text, reason_text)
        return {
            "ok": False,
            "status": status or "failed",
            "reason": reason_text,
            "message": f"本轮独立主动消息未能发出（{friendly_reason}），已重排下一轮倒计时",
        }

    async def reschedule_group_independent_timer(
        self, session_id: str
    ) -> dict[str, Any]:
        """重新随机抽取独立计时器的下一轮倒计时（不发送消息、不改动未回复计数）。"""
        session_id = self.plugin.session_service.normalize_session_id(session_id)
        async with self._session_timer_lock(session_id):
            if self.is_session_trigger_in_progress(session_id):
                return {"ok": False, "reason": "in_progress"}
            created = await self.reset_group_independent_timer(session_id)
        if not created:
            return {"ok": False, "reason": "disabled"}
        await self._notify_web_console("group_independent_rescheduled")
        return {"ok": True, "message": "已重新抽取并安排下一轮独立主动消息倒计时"}

    async def _run_group_independent_cycle(
        self, session_id: str, *, trigger_detail: str = "群聊独立计时器"
    ) -> dict[str, Any]:
        """执行一次独立主动消息生命周期：条件检查 -> 触发 -> 成功后重置计数与基础沉默计时。"""
        import time as _time

        started_mono = _time.monotonic()
        plugin = self.plugin
        if getattr(plugin, "_terminating", False):
            return {
                "status": "aborted",
                "reason": "plugin_terminating",
                "report_source": self._new_independent_pre_report(
                    session_id, trigger_detail, started_mono, "plugin_terminating"
                ),
            }

        current_config = plugin.config_service.get_session_config(session_id)
        if (
            not current_config
            or not current_config.get(ENABLED_KEY, False)
            or not is_group_independent_enabled(current_config)
        ):
            return {
                "status": "disabled",
                "reason": "disabled",
                "report_source": self._new_independent_pre_report(
                    session_id, trigger_detail, started_mono, "disabled"
                ),
            }

        muted = False
        blocked_reason = ""
        in_quiet_hours = False
        async with plugin.data_lock:
            session_payload = plugin.session_data.setdefault(session_id, {})
            muted = self.is_muted(session_payload)
            schedule_conf = current_config.get("schedule_settings", {}) or {}
            max_unanswered = schedule_conf.get("max_unanswered_times", 3)
            state = resolve_unanswered_state(session_payload)
            if (
                state.reason == REASON_MISSING_WITH_HISTORY
                and is_unanswered_limit_enabled(max_unanswered)
            ):
                blocked_reason = "untrusted_count"
            elif reaches_max_unanswered(state, max_unanswered):
                blocked_reason = "max_unanswered"
            in_quiet_hours = bool(
                schedule_conf.get("quiet_hours_enabled", True)
                and is_quiet_time(
                    str(schedule_conf.get("quiet_hours", "1-7")), plugin.timezone
                )
            )
            # 注意：这里保留上一次的 INDEPENDENT_NEXT_TIME_KEY / INTERVAL 字段，
            # 周期执行期间若广播状态或意外中断，卡片与看门狗仍有据可依；新计时器建立后会覆盖。

        session_log = plugin.session_service.get_session_log_str(
            session_id, current_config
        )
        if muted:
            logger.debug(
                f"[主动消息] {session_log} 的独立主动消息未触发：会话处于静默态喵。"
            )
            return {
                "status": "muted",
                "report_source": self._new_independent_pre_report(
                    session_id,
                    trigger_detail,
                    started_mono,
                    "muted",
                    detail_text=str(
                        (plugin.session_data.get(session_id) or {}).get("mute_mode")
                        or ""
                    ),
                ),
            }
        if blocked_reason:
            logger.debug(
                f"[主动消息] {session_log} 的独立主动消息未触发：未回复上限条件未满足（{blocked_reason}）喵。"
            )
            code = (
                "untrusted_count"
                if blocked_reason == "untrusted_count"
                else "max_unanswered"
            )
            detail = ""
            if code == "max_unanswered":
                detail = str(
                    (current_config.get("schedule_settings") or {}).get(
                        "max_unanswered_times", 3
                    )
                )
            return {
                "status": blocked_reason,
                "report_source": self._new_independent_pre_report(
                    session_id,
                    trigger_detail,
                    started_mono,
                    code,
                    detail_text=detail,
                ),
            }
        if in_quiet_hours:
            schedule_conf = current_config.get("schedule_settings", {}) or {}
            deferred_time = defer_out_of_quiet_hours(
                str(schedule_conf.get("quiet_hours", "1-7")),
                time.time(),
                plugin.timezone,
                delay_range=(60, 300),
            )
            delay = max(int(deferred_time - time.time()), 60)
            logger.debug(
                f"[主动消息] {session_log} 的独立主动消息命中免打扰时段，已顺延约 {max(delay // 60, 1)} 分钟喵。"
            )
            return {
                "status": "deferred",
                "delay_seconds": delay,
                "report_source": self._new_independent_pre_report(
                    session_id, trigger_detail, started_mono, "deferred"
                ),
            }

        pending_job_snapshot = self._snapshot_pending_job_for_independent(session_id)
        await self._cancel_pending_job_for_independent(session_id)
        logger.debug(f"[主动消息] {session_log} 开始触发独立主动消息喵。")
        ctx = await plugin.check_and_chat(session_id, TriggerSource.GROUP_INDEPENDENT)
        if ctx is not None:
            ctx.report.trigger_detail = trigger_detail
            ctx.report.started_mono = ctx.report.started_mono or started_mono
        delivered = bool(
            ctx
            and getattr(ctx, "delivery", None)
            and getattr(ctx.delivery, "sent", False)
        )

        if delivered:
            async with plugin.data_lock:
                session_payload = plugin.session_data.setdefault(session_id, {})
                # finalize 可能已把未回复计数 +1，独立轮送达后统一归零。
                session_payload[UNANSWERED_COUNT_KEY] = 0
                session_payload.pop(UNTRUSTED_MARK_KEY, None)
                try:
                    await plugin.storage_service.save_data()
                except Exception as e:  # noqa: BLE001 - 落盘失败不阻止内存计数已清零
                    logger.warning(f"[主动消息] 保存独立送达计数重置失败喵: {e}")
            await self.reset_group_silence_timer(session_id, fresh_start=True)
            logger.debug(
                f"[主动消息] {session_log} 的独立主动消息已成功送达，已统一重置未回复计数与基础沉默计时喵。"
            )
            if ctx is not None:
                ctx.report.group_silence_reset = True
            return {"status": "sent", "report_source": ctx}

        reason_text = getattr(ctx, "abort_reason", "") or "unknown"
        restored = await self._restore_pending_job_after_independent(
            session_id, pending_job_snapshot
        )
        if ctx is not None:
            ctx.report.independent_restored_job = bool(restored)
        logger.debug(
            f"[主动消息] {session_log} 的本轮独立主动消息未送达或被拦截（原因: {reason_text}），"
            "保留当前未回复计数与原普通排期喵。"
        )
        return {
            "status": "failed",
            "reason": reason_text,
            "report_source": ctx,
        }

    def _snapshot_pending_job_for_independent(
        self, session_id: str
    ) -> dict[str, Any] | None:
        """记录独立触发前已存在的普通 APScheduler 任务，供失败时恢复。"""
        scheduler = getattr(self.plugin, "scheduler", None)
        if scheduler is None:
            return None
        try:
            job = scheduler.get_job(session_id)
        except Exception:  # noqa: BLE001
            return None
        if job is None or not getattr(job, "next_run_time", None):
            return None
        payload = self.plugin.session_data.get(session_id)
        schedule_fields = {}
        if isinstance(payload, dict):
            for key in (
                "next_trigger_time",
                "last_scheduled_at",
                "last_schedule_min_interval_seconds",
                "last_schedule_max_interval_seconds",
                "last_schedule_random_interval_seconds",
                "prompt_preset",
            ):
                if key in payload:
                    schedule_fields[key] = payload[key]
        job_args = list(getattr(job, "args", None) or [])
        trigger = (
            job_args[1]
            if len(job_args) > 1 and isinstance(job_args[1], TriggerSource)
            else TriggerSource.SCHEDULE
        )
        trigger_detail = (
            job_args[2] if len(job_args) > 2 and isinstance(job_args[2], str) else ""
        )
        return {
            "run_date": job.next_run_time,
            "fields": schedule_fields,
            "trigger": trigger,
            "trigger_detail": trigger_detail,
        }

    async def _restore_pending_job_after_independent(
        self, session_id: str, snapshot: dict[str, Any] | None
    ) -> bool:
        """独立轮未送达且当前无新普通任务时恢复被取消的普通排期。"""
        if not snapshot:
            return False
        plugin = self.plugin
        scheduler = getattr(plugin, "scheduler", None)
        if scheduler is None:
            return False
        try:
            if scheduler.get_job(session_id) is not None:
                return False
            run_date = snapshot["run_date"]
            if run_date.timestamp() <= time.time():
                return False
            session_config = plugin.config_service.get_session_config(session_id) or {}
            # 生成期间若管理员关闭了会话或删除了配置，不得恢复已被撤销的普通任务。
            if not session_config or not session_config.get(ENABLED_KEY, False):
                return False
            if self.is_muted(plugin.session_data.get(session_id)):
                return False
            self.add_chat_job(
                session_id,
                run_date,
                resample_preset=False,
                trigger=snapshot.get("trigger", TriggerSource.SCHEDULE),
                trigger_detail=str(snapshot.get("trigger_detail") or ""),
            )
            fields = snapshot.get("fields") or {}
            if fields:
                async with plugin.data_lock:
                    payload = plugin.session_data.setdefault(session_id, {})
                    for key, value in fields.items():
                        payload[key] = value
                    try:
                        await plugin.storage_service.save_data()
                    except Exception:  # noqa: BLE001
                        pass
            logger.debug(
                f"[主动消息] 已恢复 {plugin.session_service.get_session_log_str(session_id, session_config)} 被独立触发暂缓的普通任务喵。"
            )
            return True
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[主动消息] 恢复普通排期任务失败喵: {e}")
            return False

    async def _cancel_pending_job_for_independent(self, session_id: str) -> None:
        """取消该会话尚未触发的 APScheduler 延迟任务并清理排期残留，不触碰未回复计数。"""
        plugin = self.plugin
        try:
            scheduler = getattr(plugin, "scheduler", None)
            if scheduler is not None and scheduler.get_job(session_id) is not None:
                scheduler.remove_job(session_id)
                logger.debug(
                    f"[主动消息] 独立主动消息触发，已取消 {plugin.session_service.get_session_log_str(session_id)} 原有的待执行延迟任务喵。"
                )
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[主动消息] 取消已有延迟任务时出错喵: {e}")
        async with plugin.data_lock:
            if self.clear_session_schedule_state(session_id, keep_mute=True):
                await plugin.storage_service.save_data()
        await self._notify_web_console("jobs_updated")

    # ------------------------------------------------------------------
    # Web 管理端：在线结束 / 重置计时器
    # ------------------------------------------------------------------
    def _session_timer_lock(self, session_id: str) -> asyncio.Lock:
        """取该会话的计时器操作锁，保证 finish/reset 不交错执行。"""
        lock = self._timer_locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._timer_locks[session_id] = lock
        return lock

    async def finish_timer(
        self, session_id: str, timer_kind: str = ""
    ) -> dict[str, Any]:
        """结束计时器但不发送消息。

        与真实到点回调的区别：不做触发条件校验，直接把计时器摘除，再按正常
        流程登记下一次主动消息任务，使卡片消失、任务出现在任务管理页。
        """
        plugin = self.plugin
        normalized_session_id = plugin.session_service.normalize_session_id(session_id)
        # timer_kind 未指定时只兜底普通前置计时器（群沉默/启动静默），绝不连带结束独立计时器。
        ordinary_timer_kinds = ("group_silence", "auto_trigger")
        if timer_kind in ordinary_timer_kinds:
            kinds = [timer_kind]
        elif timer_kind == "group_independent":
            kinds = ["group_independent"]
        else:
            kinds = list(ordinary_timer_kinds)

        async with self._session_timer_lock(normalized_session_id):
            # 先确认确有目标计时器可结束，避免“没东西可结束”却排了新任务。
            has_group_timer = any(
                key in plugin.group_timers
                for key in (session_id, normalized_session_id)
            )
            has_auto_timer = bool(
                self.iter_related_auto_trigger_keys(normalized_session_id)
            )
            has_independent_timer = (
                normalized_session_id in plugin.group_independent_timers
            )
            finished = (
                ("group_silence" in kinds and has_group_timer)
                or ("auto_trigger" in kinds and has_auto_timer)
                or ("group_independent" in kinds and has_independent_timer)
            )
            if not finished:
                return {"ok": False, "reason": "not_running"}

            # 显式结束独立计时器：只重排下一轮独立倒计时，不登记普通任务也不终止独立链路。
            if kinds == ["group_independent"]:
                created = await self.reset_group_independent_timer(
                    normalized_session_id
                )
                if not created:
                    return {"ok": False, "reason": "not_running"}
                await self._notify_web_console("group_independent_rescheduled")
                return {"ok": True, "scheduled": False, "independent": True}

            session_config = plugin.config_service.get_session_config(
                normalized_session_id
            )
            can_reschedule = bool(
                session_config and session_config.get(ENABLED_KEY, False)
            )

            # 结束计时器是人工操作：静默态一并解除。
            mute_snapshot: dict[str, Any] = {}
            schedule_snapshot: dict[str, Any] = {}
            schedule_snapshot_keys = (
                "next_trigger_time",
                "last_scheduled_at",
                "last_schedule_min_interval_seconds",
                "last_schedule_max_interval_seconds",
                "last_schedule_random_interval_seconds",
                "prompt_preset",
            )
            # 记下排期前是否已有任务，失败回滚时只移除本次新增的任务。
            try:
                had_job_before = bool(plugin.scheduler.get_job(normalized_session_id))
            except Exception:  # noqa: BLE001
                had_job_before = False

            async def _rollback_failed_schedule() -> None:
                # 排期失败时回滚：撤销新增任务并恢复静默与原排期字段。
                if not had_job_before:
                    try:
                        plugin.scheduler.remove_job(normalized_session_id)
                    except Exception as remove_e:  # noqa: BLE001
                        logger.warning(f"[主动消息] 回滚新增调度任务失败喵: {remove_e}")
                async with plugin.data_lock:
                    payload = plugin.session_data.get(normalized_session_id)
                    if not isinstance(payload, dict):
                        return
                    if mute_snapshot:
                        payload.update(mute_snapshot)
                    # 原来没有的排期键删掉，原来有的还原，避免残留失败排期痕迹。
                    for key in schedule_snapshot_keys:
                        if key in schedule_snapshot:
                            payload[key] = schedule_snapshot[key]
                        else:
                            payload.pop(key, None)
                    try:
                        await plugin.storage_service.save_data()
                    except Exception as save_e:  # noqa: BLE001
                        logger.warning(f"[主动消息] 回滚排期状态落盘失败喵: {save_e}")

            if can_reschedule:
                async with plugin.data_lock:
                    payload = plugin.session_data.get(normalized_session_id)
                    if isinstance(payload, dict):
                        mute_snapshot = {
                            key: payload.get(key)
                            for key in (
                                "mute_mode",
                                "mute_until",
                                "mute_reason",
                                "last_schedule_band",
                            )
                            if key in payload
                        }
                        schedule_snapshot = {
                            key: payload.get(key)
                            for key in schedule_snapshot_keys
                            if key in payload
                        }
                    if self.clear_mute(payload):
                        logger.info(
                            f"[主动消息] Web 端结束计时器时已解除 {plugin.session_service.get_session_log_str(normalized_session_id, session_config)} 的静默态喵。"
                        )
                        try:
                            await plugin.storage_service.save_data()
                        except Exception as e:  # noqa: BLE001 - 需恢复静默并保留原计时器
                            logger.error(
                                f"[主动消息] 结束计时器时保存静默解除状态失败，已恢复静默并保留原计时器喵: {e}"
                            )
                            # 持锁内直接复原内存快照，再尽力持久化。
                            if isinstance(payload, dict) and mute_snapshot:
                                payload.update(mute_snapshot)
                                try:
                                    await plugin.storage_service.save_data()
                                except Exception as save_e:  # noqa: BLE001
                                    logger.warning(
                                        f"[主动消息] 恢复静默状态落盘失败喵: {save_e}"
                                    )
                            return {"ok": False, "reason": "reschedule_failed"}

            # 先登记替代任务再摘除计时器：排期失败时原计时器仍可继续工作，
            # 不会出现“旧计时器已消失、新任务也不存在”的空窗。
            if can_reschedule:
                scheduled = False
                try:
                    scheduled = await self.schedule_next_chat_and_save(
                        normalized_session_id, reset_counter=False
                    )
                except Exception as e:  # noqa: BLE001 - 需保留原计时器
                    logger.error(
                        f"[主动消息] 结束计时器时登记后续任务失败，保留原计时器喵: {e}"
                    )
                if not scheduled:
                    # 返回 False（如插件正在终止）同样意味着没有替代任务：
                    # 必须回滚静默与排期状态并保留原计时器，不能继续摘除计时器。
                    await _rollback_failed_schedule()
                    return {"ok": False, "reason": "reschedule_failed"}

            # 普通前置计时器（群沉默 / 启动静默）同族互斥：排好 APScheduler 延迟任务后清掉同族兄弟，
            # 但绝不触碰独立计时器——独立计时器有自己独立的生命周期。
            if any(kind in kinds for kind in ordinary_timer_kinds):
                for timer_key in (session_id, normalized_session_id):
                    timer = plugin.group_timers.pop(timer_key, None)
                    if timer is None:
                        continue
                    self._next_timer_generation(f"silence:{timer_key}")
                    try:
                        timer.cancel()
                    except Exception as e:
                        logger.warning(f"[主动消息] 取消沉默计时器时出错喵: {e}")

                if has_auto_timer:
                    await self.cancel_auto_trigger(normalized_session_id)
                    self._next_timer_generation(f"auto:{normalized_session_id}")

            if "group_independent" in kinds and has_independent_timer:
                self._cancel_group_independent_timer(normalized_session_id)
                async with plugin.data_lock:
                    payload = plugin.session_data.get(normalized_session_id)
                    if isinstance(payload, dict):
                        payload.pop(INDEPENDENT_NEXT_TIME_KEY, None)
                        payload.pop(INDEPENDENT_INTERVAL_KEY, None)
                        await plugin.storage_service.save_data()

            if can_reschedule:
                logger.info(
                    f"[主动消息] Web 管理端已结束 {plugin.session_service.get_session_log_str(normalized_session_id, session_config)} 的计时器并转入调度任务喵。"
                )

        await self._notify_web_console("timer_finished")
        return {"ok": True, "scheduled": can_reschedule}

    async def reset_timer(
        self, session_id: str, timer_kind: str = ""
    ) -> dict[str, Any]:
        """按当前配置重新开始计时（不发送消息、不改动未回复计数）。

        两类计时器的“起点”语义完全不同，必须分开处理：
        群沉默以“用户最后发言时间”为起点，自动触发以“一直无消息”为前提。
        自动触发不能复用 last_message_times，那是用户真实发言时间，
        清零会让后续判定误以为用户从未说过话。
        """
        plugin = self.plugin
        normalized_session_id = plugin.session_service.normalize_session_id(session_id)
        session_config = plugin.config_service.get_session_config(normalized_session_id)
        if not session_config or not session_config.get(ENABLED_KEY, False):
            return {"ok": False, "reason": "disabled"}

        timer_kinds = {"group_silence", "auto_trigger", "group_independent"}
        ordinary_timer_kinds = ["group_silence", "auto_trigger"]
        kinds = (
            [timer_kind] if timer_kind in timer_kinds else list(ordinary_timer_kinds)
        )

        async with self._session_timer_lock(normalized_session_id):
            reset_done = False
            # 未显式指定类型时，只重置真实存在的那一类，凭空造计时器会多出卡片。
            auto_result = ""
            independent_result = ""

            if "group_silence" in kinds:
                has_group_timer = (
                    normalized_session_id in plugin.group_timers
                    or session_id in plugin.group_timers
                )
                idle_minutes = int(
                    (session_config.get(GROUP_SILENCE_SETTINGS_KEY, {}) or {}).get(
                        "idle_minutes", 0
                    )
                    or 0
                )
                # 未指定类型（用户点“重新计时”）时要求确有计时器；
                # 显式指定 group_silence 时允许按配置重建。
                should_reset_group = (
                    timer_kind == "group_silence" and idle_minutes > 0
                ) or has_group_timer
                if should_reset_group:
                    # 不能改写 last_message_times：那是用户的真实发言时间，
                    # 抬高它会让自动触发判定认为“刚有新消息”而跳过，
                    # 也会让 REVIEW 阶段把本次生成误判成新消息而丢弃结果。
                    # 重新计时的起点单独记录，卡片优先读取这个值。
                    await self.reset_group_silence_timer(
                        normalized_session_id, fresh_start=True
                    )
                    reset_done = True

            if "auto_trigger" in kinds:
                auto_settings = self._section_dict(
                    session_config, STARTUP_CHECK_SETTINGS_KEY
                )
                had_auto_timer = bool(
                    self.iter_related_auto_trigger_keys(normalized_session_id)
                )
                if had_auto_timer or auto_settings.get("enabled", False):
                    # 先确认能否重建，再取消旧计时器：与 finish_timer 同序。
                    # 否则 existing / max_unanswered 时旧计时器已丢、卡片也消失，
                    # 接口却只返回一个 400。
                    if not auto_settings.get("enabled", False):
                        auto_result = "disabled"
                    elif self.has_related_persisted_task(normalized_session_id):
                        auto_result = "existing"
                    else:
                        schedule_conf = session_config.get("schedule_settings", {})
                        max_unanswered = schedule_conf.get("max_unanswered_times", 3)
                        state = resolve_unanswered_state(
                            plugin.session_data.get(normalized_session_id)
                        )
                        if state.reason == REASON_MISSING_WITH_HISTORY and (
                            is_unanswered_limit_enabled(max_unanswered)
                        ):
                            auto_result = "untrusted_count"
                        elif reaches_max_unanswered(state, max_unanswered):
                            auto_result = "max_unanswered"
                        else:
                            await self.cancel_auto_trigger(normalized_session_id)
                            # 只清除自动触发自身的基准，用户发言时间保持原样。
                            self._clear_auto_trigger_baseline(normalized_session_id)
                            auto_result = (
                                await self.setup_auto_trigger_for_session_config(
                                    auto_settings, normalized_session_id
                                )
                            )
                            if auto_result == "created":
                                reset_done = True

            if "group_independent" in kinds:
                enabled_independent = is_group_independent_enabled(session_config)
                had_independent_timer = (
                    normalized_session_id in plugin.group_independent_timers
                )
                if had_independent_timer or (
                    timer_kind == "group_independent" and enabled_independent
                ):
                    if not enabled_independent:
                        independent_result = "disabled"
                    else:
                        created = await self.reset_group_independent_timer(
                            normalized_session_id
                        )
                        if created:
                            reset_done = True
                        else:
                            independent_result = "disabled"

            if not reset_done:
                if auto_result == "max_unanswered":
                    return {"ok": False, "reason": "max_unanswered"}
                if auto_result == "untrusted_count":
                    return {"ok": False, "reason": "untrusted_count"}
                if auto_result == "existing":
                    return {"ok": False, "reason": "already_scheduled"}
                if independent_result == "disabled" or auto_result == "disabled":
                    return {"ok": False, "reason": "disabled"}
                return {"ok": False, "reason": "no_timer_config"}

            # 确认替代计时器建立成功后再解除静默，避免失败却把静默悄悄清掉。
            async with plugin.data_lock:
                payload = plugin.session_data.get(normalized_session_id)
                if self.clear_mute(payload):
                    logger.info(
                        f"[主动消息] Web 端重新计时时已解除 {plugin.session_service.get_session_log_str(normalized_session_id, session_config)} 的静默态喵。"
                    )
                    await plugin.storage_service.save_data()

            logger.info(
                f"[主动消息] Web 管理端已重置 {plugin.session_service.get_session_log_str(normalized_session_id, session_config)} 的计时器喵。"
            )

        await self._notify_web_console("timer_reset")
        return {"ok": True}

    def _clear_auto_trigger_baseline(self, session_id: str) -> None:
        """重置自动触发基准，但不触碰用户的真实发言时间。

        自动触发判定用「上次发言时间是否早于本轮计时起点」来表达，
        因此只需记录一个计时起点，不能把 last_message_times 清零。
        """
        plugin = self.plugin
        plugin.auto_trigger_baselines[session_id] = time.time()

    async def handle_auto_trigger_callback(
        self,
        session_id: str,
        auto_trigger_minutes: int | float,
        timer_generation: int = 0,
    ) -> None:
        """在异步上下文中处理自动触发回调。

        仅当插件启动后该会话一直无消息、且已达到配置静默时长时才真正触发；
        无论结果如何，最后都会清理相关计时器引用。

        timer_generation 用于识别旧回调。
        """
        plugin = self.plugin
        if getattr(plugin, "_terminating", False):
            return

        session_id = plugin.session_service.normalize_session_id(session_id)
        try:
            async with plugin.data_lock:
                # 持锁后必须重新比对代次。
                if timer_generation and (
                    self._current_timer_generation(f"auto:{session_id}")
                    != timer_generation
                ):
                    logger.debug(
                        f"[主动消息] {plugin.session_service.get_session_log_str(session_id)} 的自动触发已被重置取代，跳过喵。"
                    )
                    return

                if session_id not in plugin.auto_trigger_timers:
                    logger.debug(
                        f"[主动消息] {plugin.session_service.get_session_log_str(session_id)} 的自动触发已被取消，跳过喵。"
                    )
                    return

                current_config = plugin.config_service.get_session_config(session_id)
                if not current_config or not current_config.get(ENABLED_KEY, False):
                    logger.debug(
                        f"[主动消息] {plugin.session_service.get_session_log_str(session_id, current_config)} 的配置已禁用，取消自动触发喵。"
                    )
                    return

                last_message_time = plugin.last_message_times.get(session_id, 0)
                baseline = plugin.auto_trigger_baselines.get(session_id, 0)
                current_time = time.time()
                # 重置过计时器的会话以重置时刻为起点；否则仍以启动时刻为起点。
                origin = baseline or plugin.plugin_start_time

                if last_message_time >= origin or current_time - origin < (
                    auto_trigger_minutes * 60
                ):
                    return

                # 计数缺失但存在历史调度痕迹时无法证明未达上限，保守跳过。
                # 上限为 0 表示不限制，此时必须放行，与初始化 / Reset / GATE 保持一致。
                session_info = plugin.session_data.get(session_id)
                state = resolve_unanswered_state(session_info)
                limit_enabled = is_unanswered_limit_enabled(
                    (current_config.get("schedule_settings", {}) or {}).get(
                        "max_unanswered_times", 3
                    )
                )
                if state.reason == REASON_MISSING_WITH_HISTORY and limit_enabled:
                    # 立即落盘显式标记：后续排期会补写 next_trigger_time 让痕迹失效，
                    # 只有持久标记才能继续拦住该会话。
                    if mark_untrusted(session_info):
                        await plugin.storage_service.save_data()
                    logger.warning(
                        f"[主动消息] {plugin.session_service.get_session_log_str(session_id, current_config)} 的未回复计数缺失，"
                        "但存在历史调度痕迹，跳过本次自动触发以避免误排期喵。"
                    )
                    return

                # 已有持久化任务时不再重复登记，避免覆盖已排好的发送时间。
                if self.has_related_persisted_task(session_id):
                    logger.debug(
                        f"[主动消息] {plugin.session_service.get_session_log_str(session_id)} 已有持久化任务，跳过自动触发登记喵。"
                    )
                    return

                schedule_conf = current_config.get("schedule_settings", {})
                (
                    run_date,
                    scheduled_at,
                    min_interval,
                    max_interval,
                    random_interval,
                    _next_trigger_time,
                ) = self.compute_next_trigger(schedule_conf)

                session_payload = plugin.session_data.setdefault(session_id, {})
                # 这里只为确定是全新会话的记录初始化计数。
                if not session_payload:
                    session_payload[UNANSWERED_COUNT_KEY] = 0
                elif resolve_unanswered_state(session_payload).reason == (
                    REASON_MISSING_WITH_HISTORY
                ):
                    mark_untrusted(session_payload)
                session_payload["last_scheduled_at"] = scheduled_at
                session_payload["last_schedule_min_interval_seconds"] = min_interval
                session_payload["last_schedule_max_interval_seconds"] = max_interval
                session_payload["last_schedule_random_interval_seconds"] = (
                    random_interval
                )

                self.add_chat_job(
                    session_id,
                    run_date,
                    scheduled_at=scheduled_at,
                    trigger=TriggerSource.AUTO_TRIGGER,
                    trigger_detail=f"静默满 {auto_trigger_minutes} 分钟且无用户消息",
                )
                # 自动触发同样是私聊排期入口：登记兜底任务后再请求档位决策。
                self._request_band_decision(session_id)

                logger.debug(
                    f"[主动消息] {plugin.session_service.get_session_log_str(session_id, current_config)} 满足条件，自动触发任务已创建喵！执行时间 (非持久化): {run_date.strftime('%Y-%m-%d %H:%M:%S')} 喵"
                )
        except Exception as e:
            logger.error(f"[主动消息] 自动触发任务创建失败喵: {e}")
        finally:
            # 只清理属于本次回调的计时器：若期间已被重建，代次会变化，
            # 此时直接 pop 会把新计时器的引用删掉，导致重新计时失效。
            if timer_generation and (
                self._current_timer_generation(f"auto:{session_id}") != timer_generation
            ):
                logger.debug(
                    f"[主动消息] {plugin.session_service.get_session_log_str(session_id)} 的自动触发已被重建，跳过计时器清理喵。"
                )
            else:
                for timer_key in self.iter_related_auto_trigger_keys(session_id):
                    plugin.auto_trigger_timers.pop(timer_key, None)
            # 计时器已从内存移除，卡片必须同步消失，否则会残留过期状态。
            await self._notify_web_console("auto_trigger_finished")

    async def handle_group_silence_callback(
        self, session_id: str, idle_minutes: int | float, timer_generation: int = 0
    ) -> None:
        """在异步上下文中处理群聊沉默回调。

        本回调只负责“计划”主动消息；是否因未回复上限而暂停由 GATE 阶段统一判定。
        timer_generation 用于识别“旧回调”。
        """
        plugin = self.plugin
        if getattr(plugin, "_terminating", False):
            return

        session_id = plugin.session_service.normalize_session_id(session_id)
        try:
            async with plugin.data_lock:
                # 必须在持锁后重新比对代次：等锁期间可能已经重新计时。
                if timer_generation and (
                    self._current_timer_generation(f"silence:{session_id}")
                    != timer_generation
                ):
                    logger.debug(
                        f"[主动消息] {plugin.session_service.get_session_log_str(session_id)} 的沉默回调已被重置取代，跳过喵。"
                    )
                    return

                if session_id not in plugin.group_timers:
                    return

                del plugin.group_timers[session_id]
                # 计时器已结束，人为起点随之失效，避免下次重建时沿用旧起点。
                plugin.silence_baselines.pop(session_id, None)

                if session_id not in plugin.session_data:
                    logger.debug(
                        f"[主动消息] {plugin.session_service.get_session_log_str(session_id)} 的会话数据不存在，创建初始会话数据喵。"
                    )
                    plugin.session_data[session_id] = {"unanswered_count": 0}

                current_config = plugin.config_service.get_session_config(session_id)
                if not current_config or not current_config.get(ENABLED_KEY, False):
                    logger.debug(
                        f"[主动消息] {plugin.session_service.get_session_log_str(session_id, current_config)} 的配置已禁用或不存在，跳过主动消息创建喵。"
                    )
                    return

                current_unanswered = plugin.session_data.get(session_id, {}).get(
                    "unanswered_count", 0
                )

            # 与旧实现保持一致：群聊沉默回调只负责“计划”主动消息，
            # 是否因未回复上限而暂停由 GATE 阶段统一判定。
            plugin._track_task(
                asyncio.create_task(
                    plugin.scheduler_service.schedule_next_chat_and_save(
                        session_id,
                        reset_counter=False,
                        trigger=TriggerSource.GROUP_IDLE,
                        silent=True,
                        trigger_detail=f"群聊沉默 {idle_minutes} 分钟",
                    )
                )
            )
            logger.debug(
                f"[主动消息] {plugin.session_service.get_session_log_str(session_id, current_config)} 已沉默 {idle_minutes} 分钟，开始计划主动消息喵。(当前未回复次数: {current_unanswered})"
            )
            # 群沉默计时器已从 group_timers 移除，需立即通知前端清掉这张卡片。
            await self._notify_web_console("group_silence_finished")
        except Exception as e:
            logger.error(f"[主动消息] 沉默倒计时回调函数执行失败喵: {e}")

    def cleanup_expired_session_states(self, current_time: float) -> None:
        """清理过期的会话状态，防止内存泄漏。

        超过 5 分钟未活跃的群聊临时状态会被移除。
        """
        plugin = self.plugin
        expired_sessions: list[str] = []
        timeout_seconds = 300

        for session_id, state in plugin.session_temp_state.items():
            last_user_time = state.get("last_user_time", 0)
            if current_time - last_user_time > timeout_seconds:
                expired_sessions.append(session_id)

        for session_id in expired_sessions:
            del plugin.session_temp_state[session_id]
