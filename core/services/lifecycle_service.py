"""插件生命周期服务。

由旧 core/plugin_lifecycle.py 等价搬迁而来。
"""

from __future__ import annotations

import asyncio
import time
import traceback
import zoneinfo
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from astrbot.api import logger

from ...utils.banner import print_banner, print_startup_summary, print_stop_summary
from ..adapters.astrbot_platform import iter_active_platform_instances


class LifecycleService:
    """插件初始化与终止清理服务。"""

    # 平台适配器就绪的最长等待时间与轮询间隔（秒）。
    STARTUP_PLATFORM_WAIT_TIMEOUT = 60.0
    STARTUP_PLATFORM_POLL_INTERVAL = 1.0

    def __init__(self, plugin: Any) -> None:
        self.plugin = plugin

    async def initialize(self) -> None:
        """插件的异步初始化函数。

        流程：打印横幅与复位状态 -> 加载数据 -> 解析时区 -> 启动遥测与调度器 ->
        依赖平台的恢复流程（平台未就绪时推迟）-> 启动通知中心与 Web 端 ->
        启动汇总大屏（待外围服务与任务恢复均落定后仅打印一次）。
        """
        plugin = self.plugin
        log_center = getattr(plugin, "log_center", None)
        if log_center is not None:
            try:
                log_center.start()
            except Exception as e:
                logger.debug(f"[主动消息] 日志中心启动失败喵: {e}")
        try:
            print_banner(plugin)
        except Exception as e:
            logger.debug(f"[主动消息] 启动横幅打印失败喵: {e}")

        # 复位容器的生命周期状态与并发锁。
        plugin._terminating = False
        plugin._startup_finalized = False
        plugin._startup_lock = asyncio.Lock()
        plugin._startup_task = None
        plugin._init_started_mono = time.monotonic()
        plugin._init_services_done = False
        plugin._startup_recovery_done = False
        plugin._startup_summary_printed = False
        plugin._startup_stats = {}
        plugin._stop_summary_printed = False

        plugin.data_lock = asyncio.Lock()

        try:
            await plugin.config_service.validate_config()
        except Exception as e:
            logger.warning(
                f"[主动消息] 配置验证发现问题喵: {e}，将继续使用默认设置喵。"
            )

        # 配置装配必须在加载会话数据之前完成：后续调度会直接读取迁移后的配置。
        await plugin.config_assembly_service.assemble()

        # 加载持久化的会话数据。
        async with plugin.data_lock:
            await plugin.storage_service.load_data()
        logger.debug("[主动消息] 已成功从文件加载会话数据喵。")

        # 配置装配阶段若有个别关闭型覆写落盘失败，这里再补一次。
        await self._retry_pending_disabled_overrides("加载会话数据后")

        # 解析时区；无效配置回退为服务器系统时区（None）。
        try:
            plugin.timezone = zoneinfo.ZoneInfo(
                plugin.context.get_config().get("timezone")
            )
        except (zoneinfo.ZoneInfoNotFoundError, TypeError, KeyError, ValueError) as e:
            logger.warning(
                f"[主动消息] 时区配置无效或未配置喵 ({e})，将使用服务器系统时区作为备用喵。"
            )
            plugin.timezone = None

        # 遥测启用时安装全局异常处理器与心跳任务。
        if plugin.telemetry and plugin.telemetry.enabled:
            loop = asyncio.get_running_loop()
            plugin._original_exception_handler = loop.get_exception_handler()
            loop.set_exception_handler(plugin._handle_asyncio_exception)
            plugin._exception_handler_installed = True
            plugin._start_time = time.monotonic()
            plugin._track_task(
                asyncio.create_task(plugin._deferred_startup_telemetry())
            )
            plugin._heartbeat_task = asyncio.create_task(plugin._heartbeat_loop())
            logger.debug("[主动消息] 已启动遥测心跳任务喵。")

        plugin.scheduler = AsyncIOScheduler(timezone=plugin.timezone)
        plugin.scheduler.start()

        # 独立主动消息计时器不依赖 APScheduler 且链路自包含：数据加载完立即挂载并启动看门狗，
        # 即使平台适配器尚未就绪也不会漏掉本轮倒计时；finalize_startup 再按生效配置对齐一次。
        try:
            await plugin.scheduler_service.setup_group_independent_timers(silent=True)
            start_watchdog = getattr(
                plugin.scheduler_service, "start_group_independent_watchdog", None
            )
            if callable(start_watchdog):
                start_watchdog()
        except Exception as e:
            logger.warning(
                f"[主动消息] 早期挂载群聊独立计时器失败，交由后续重试喵: {e}"
            )

        # 平台就绪则立即恢复定时任务，否则推迟到 AstrBot 加载完成。
        if self.are_platforms_available():
            logger.debug("[主动消息] 平台适配器已就绪，立即恢复定时任务喵。")
            try:
                await self.finalize_startup()
            except Exception:
                logger.error(
                    f"[主动消息] 立即恢复定时任务失败喵，将转为延迟重试喵:\n"
                    f"{traceback.format_exc()}"
                )
                plugin._startup_task = asyncio.create_task(
                    self.wait_for_platforms_then_finalize()
                )
        else:
            logger.debug(
                "[主动消息] 平台适配器尚未加载，定时任务恢复将推迟至 AstrBot 加载完成后执行喵。"
            )
            plugin._startup_task = asyncio.create_task(
                self.wait_for_platforms_then_finalize()
            )

        try:
            if plugin.notification_center:
                await plugin.notification_center.start()
        except Exception as e:
            logger.error(f"[主动消息] 通知系统启动失败喵: {e}")
            if plugin.telemetry and plugin.telemetry.enabled:
                plugin._track_task(
                    asyncio.create_task(
                        plugin.telemetry.track_error(
                            e,
                            module="core.plugin_lifecycle.initialize.notification_center",
                        )
                    )
                )

        try:
            if plugin.web_admin_server:
                await plugin.web_admin_server.start()
        except Exception as e:
            logger.error(f"[主动消息] Web 管理端启动失败喵: {e}")
            if plugin.telemetry and plugin.telemetry.enabled:
                plugin._track_task(
                    asyncio.create_task(
                        plugin.telemetry.track_error(
                            e,
                            module="core.plugin_lifecycle.initialize.web_admin_server",
                        )
                    )
                )

        plugin._init_services_done = True
        self._maybe_print_startup_summary()

    def _maybe_print_startup_summary(self) -> None:
        """在外围服务与定时任务恢复均落定后打印一次启动汇总大屏。"""
        plugin = self.plugin
        if (
            getattr(plugin, "_startup_summary_printed", False)
            or getattr(plugin, "_terminating", False)
            or not getattr(plugin, "_init_services_done", False)
            or not (
                getattr(plugin, "_startup_finalized", False)
                or getattr(plugin, "_startup_recovery_done", False)
            )
        ):
            return
        try:
            print_startup_summary(plugin)
            plugin._startup_summary_printed = True
        except Exception as e:
            plugin._startup_summary_printed = True
            logger.debug(f"[主动消息] 启动汇总大屏打印失败喵: {e}")

    def are_platforms_available(self) -> bool:
        """判断是否已有可用的 IM 平台适配器实例。"""
        try:
            insts = iter_active_platform_instances(self.plugin.context.platform_manager)
        except Exception:
            return False
        return bool(insts)

    async def finalize_startup(self, *, allow_retry: bool = False) -> None:
        """在平台适配器就绪后完成依赖平台的启动流程。

        使用双重检查加锁，保证初始化的重活只执行一次；
        allow_retry 为 True 时不锁定完成标记，允许后续再次尝试。
        """
        plugin = self.plugin
        if plugin._startup_finalized or getattr(plugin, "_terminating", False):
            return
        # 兜底：若 AstrBot 加载完成钩子早于 initialize 到达，保证锁已创建。
        if getattr(plugin, "_startup_lock", None) is None:
            plugin._startup_lock = asyncio.Lock()

        async with plugin._startup_lock:
            if plugin._startup_finalized or getattr(plugin, "_terminating", False):
                return

            # 平台就绪后再重试一次，把此前落盘失败的关闭型覆写补上。
            await self._retry_pending_disabled_overrides("平台就绪后")

            if getattr(plugin, "_terminating", False):
                return

            self.restore_last_message_times()

            recovery_stats = await plugin.scheduler_service.init_jobs_from_data(
                silent=True
            )
            if isinstance(recovery_stats, dict):
                plugin._startup_stats = dict(recovery_stats)
            logger.debug("[主动消息] 调度器已初始化喵。")

            if getattr(plugin, "_terminating", False):
                return

            await plugin.scheduler_service.setup_auto_triggers_for_enabled_sessions(
                silent=True
            )
            logger.debug("[主动消息] 自动主动消息触发器初始化完成喵。")

            if getattr(plugin, "_terminating", False):
                return

            await plugin.scheduler_service.setup_group_independent_timers(silent=True)
            logger.debug("[主动消息] 群聊独立主动消息计时器初始化完成喵。")
            start_watchdog = getattr(
                plugin.scheduler_service, "start_group_independent_watchdog", None
            )
            if callable(start_watchdog):
                start_watchdog()

            if not allow_retry:
                plugin._startup_finalized = True
            plugin._startup_recovery_done = True

        self._maybe_print_startup_summary()

    async def _retry_pending_disabled_overrides(self, stage: str) -> None:
        """重试关闭型覆写，并在待处理清单发生变化后持久化配置。

        必须按「清单是否变化」判断，而不是「本次写入了几个」：
        目标此前已在内存里被标记为关闭时消费者返回 0，但仍可能移除了
        清单条目，此时若不落盘，磁盘会残留旧条目，重启后重复执行关闭。
        """
        plugin = self.plugin
        before = self._pending_snapshot()
        try:
            (
                written,
                changed,
            ) = await plugin.config_assembly_service.retry_pending_disabled_overrides()
        except Exception as e:
            logger.warning(f"[主动消息] {stage}补写关闭型覆写失败喵: {e}")
            return

        if written:
            logger.debug(f"[主动消息] {stage}补写了 {written} 个关闭型覆写喵。")
        # 清单变化（含清空但写入数为 0）都必须落盘，避免磁盘残留旧条目。
        if changed or self._pending_snapshot() != before:
            await self._persist_config()

    def _pending_snapshot(self) -> list:
        """取待处理清单的稳定快照，用于判断是否发生变化。"""
        config = self.plugin.config
        if not isinstance(config, dict):
            return []
        pending = config.get("_pending_disabled_overrides")
        return list(pending) if isinstance(pending, list) else []

    async def _persist_config(self) -> None:
        """保存插件配置；兼容同步与异步两种保存接口。"""
        config = self.plugin.config
        try:
            save_async = getattr(config, "save_config_async", None)
            if callable(save_async):
                await save_async()
                return
            save_sync = getattr(config, "save_config", None)
            if callable(save_sync):
                save_sync()
        except Exception as e:
            logger.warning(f"[主动消息] 保存配置失败喵: {e}")

    def restore_last_message_times(self) -> None:
        """从持久化数据恢复插件启动后的会话消息时间（用于自动触发判定）。"""
        plugin = self.plugin
        restored_count = 0
        for session_id, session_info in plugin.session_data.items():
            if not isinstance(session_info, dict):
                continue
            last_time = session_info.get("last_message_time")
            if not isinstance(last_time, (int, float)) or last_time <= 0:
                continue

            if last_time < plugin.plugin_start_time:
                logger.debug(
                    f"[主动消息] 忽略插件启动前的历史消息时间用于自动主动消息任务喵: "
                    f"{plugin.session_service.get_session_log_str(session_id)} -> {last_time}"
                )
                continue

            normalized_session_id = plugin.session_service.normalize_session_id(
                session_id
            )
            plugin.last_message_times[normalized_session_id] = last_time
            restored_count += 1
            logger.debug(
                f"[主动消息] 已恢复 {plugin.session_service.get_session_log_str(session_id)} "
                f"在插件启动后的消息时间喵 -> {last_time}"
            )

        if restored_count > 0:
            logger.debug(
                f"[主动消息] 已从持久化数据恢复 {restored_count} 个会话在插件启动后的消息时间喵。"
            )

    async def on_astrbot_loaded(self) -> None:
        """AstrBot 加载完成回调：平台已加载，恢复持久化定时任务。"""

        try:
            await self.finalize_startup()
        except Exception:
            logger.error(
                f"[主动消息] AstrBot 加载完成钩子处理失败喵:\n{traceback.format_exc()}"
            )

    async def wait_for_platforms_then_finalize(self) -> None:
        """兜底等待平台加载后再完成任务恢复。

        超时后按当前可用平台尽力恢复（allow_retry），避免永久卡在等待态。
        """
        plugin = self.plugin
        deadline = time.monotonic() + self.STARTUP_PLATFORM_WAIT_TIMEOUT
        try:
            while not self.are_platforms_available():
                if time.monotonic() >= deadline:
                    logger.warning(
                        "[主动消息] 等待平台适配器加载超时喵，将按当前可用平台尝试恢复定时任务喵。"
                    )
                    await self.finalize_startup(allow_retry=True)
                    return
                await asyncio.sleep(self.STARTUP_PLATFORM_POLL_INTERVAL)
            await self.finalize_startup()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.error(
                f"[主动消息] 延迟恢复定时任务失败喵:\n{traceback.format_exc()}"
            )
            # 恢复流程已终止（含异常路径），如实记录未完成并放行一次大屏，
            # 让面板把恢复项显示为未就绪而不是永远不打印启动大屏。
            if not getattr(plugin, "_terminating", False):
                plugin._startup_recovery_done = True
                self._maybe_print_startup_summary()

    async def terminate(self) -> None:
        """插件被卸载或停用时调用的清理函数。

        顺序：置终止标记 -> 取消启动任务 -> 关闭调度器 -> 取消各类计时器 ->
        上报遥测与保存数据 -> 卸载异常处理器 -> 停止 Web 端与通知中心 ->
        全部回收完成后打印停止汇总大屏。
        """
        plugin = self.plugin
        plugin._stop_started_mono = time.monotonic()
        plugin._stop_stats = {
            "had_exception_handler": bool(
                getattr(plugin, "_exception_handler_installed", False)
            ),
            "data_saved": False,
        }
        logger.debug("[主动消息] 收到插件终止指令，开始清理资源喵。")

        # 先置位终止标记，后续流程据此提前退出。
        plugin._terminating = True

        startup_task = getattr(plugin, "_startup_task", None)
        plugin._startup_task = None
        if startup_task and not startup_task.done():
            startup_task.cancel()

        # 关闭 APScheduler 并清理其注册的任务。
        if getattr(plugin, "scheduler", None) and plugin.scheduler.running:
            try:
                jobs = plugin.scheduler.get_jobs()
                plugin._stop_stats["removed_jobs"] = len(jobs)
                plugin.scheduler.remove_all_jobs()
                logger.debug(f"[主动消息] 已清理 {len(jobs)} 个调度器任务喵。")
                plugin.scheduler.shutdown(wait=False)
                logger.debug("[主动消息] 调度器已关闭喵。")
            except Exception as e:
                logger.error(f"[主动消息] 关闭调度器时出错喵: {e}")

        # 取消所有调度档位决策定时器。
        decision_service = getattr(plugin, "band_decision_service", None)
        if decision_service is not None:
            try:
                decision_service.cancel_all()
            except Exception as e:
                logger.warning(f"[主动消息] 取消调度档位决策定时器时出错喵: {e}")

        # 取消所有群聊沉默计时器。
        timer_count = len(plugin.group_timers)
        plugin._stop_stats["group_timers"] = timer_count
        for session_id, timer in list(plugin.group_timers.items()):
            try:
                timer.cancel()
            except Exception as e:
                logger.warning(f"[主动消息] 取消计时器时出错喵: {e}")
        plugin.group_timers.clear()
        logger.debug(f"[主动消息] 已取消 {timer_count} 个正在运行的群聊沉默计时器喵。")

        # 取消所有自动触发计时器。
        auto_trigger_count = len(plugin.auto_trigger_timers)
        plugin._stop_stats["auto_timers"] = auto_trigger_count
        for session_id, timer in list(plugin.auto_trigger_timers.items()):
            try:
                timer.cancel()
            except Exception as e:
                logger.warning(f"[主动消息] 取消自动触发计时器时出错喵: {e}")
        plugin.auto_trigger_timers.clear()
        logger.debug(f"[主动消息] 已取消 {auto_trigger_count} 个自动触发计时器喵。")

        # 先停止看门狗再取消所有群聊独立主动消息计时器，避免终止阶段被看门狗补建。
        watchdog_task = getattr(
            plugin.scheduler_service, "_independent_watchdog_task", None
        )
        stop_watchdog = getattr(
            plugin.scheduler_service, "stop_group_independent_watchdog", None
        )
        if callable(stop_watchdog):
            stop_watchdog()
        independent_count = len(plugin.group_independent_timers)
        plugin._stop_stats["independent_timers"] = independent_count
        for session_id, timer in list(plugin.group_independent_timers.items()):
            try:
                timer.cancel()
            except Exception as e:
                logger.warning(f"[主动消息] 取消群聊独立计时器时出错喵: {e}")
        plugin.group_independent_timers.clear()
        logger.debug(f"[主动消息] 已取消 {independent_count} 个群聊独立计时器喵。")

        # 按下述顺序收尾：等待启动任务 -> 遥测 -> 保存数据 -> 停止外部组件。
        try:
            # 同步 cancel 的看门狗与 shutdown(wait=False) 的调度器都要让出一次事件循环
            # 才能真正完成状态翻转，否则停止大屏会把它们误报为未停止/未关闭。
            if watchdog_task is not None:
                try:
                    await watchdog_task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    pass
            await asyncio.sleep(0)

            if startup_task:
                try:
                    await startup_task
                except asyncio.CancelledError:
                    pass

            if plugin._heartbeat_task:
                plugin._heartbeat_task.cancel()
                try:
                    await plugin._heartbeat_task
                except asyncio.CancelledError:
                    pass
                plugin._heartbeat_task = None

            if plugin.telemetry and plugin.telemetry.enabled and plugin._start_time > 0:
                runtime_seconds = time.monotonic() - plugin._start_time
                try:
                    await plugin.telemetry.track_shutdown(
                        exit_code=0, runtime_seconds=runtime_seconds
                    )
                except Exception as e:
                    logger.debug(f"[主动消息] shutdown 遥测上报失败喵: {e}")
                await plugin._cleanup_telemetry_tasks()

            if plugin._exception_handler_installed:
                loop = asyncio.get_running_loop()
                loop.set_exception_handler(plugin._original_exception_handler)
                plugin._original_exception_handler = None
                plugin._exception_handler_installed = False

            if plugin.data_lock:
                try:
                    async with plugin.data_lock:
                        await plugin.storage_service.save_data()
                    plugin._stop_stats["data_saved"] = True
                    logger.debug("[主动消息] 会话数据已保存喵。")
                except Exception as e:
                    logger.error(f"[主动消息] 保存数据时出错喵: {e}")

            if plugin.web_admin_server:
                try:
                    await plugin.web_admin_server.stop()
                except Exception as e:
                    logger.warning(f"[主动消息] 停止 Web 管理端时出错喵: {e}")

            if plugin.notification_center:
                try:
                    await plugin.notification_center.stop()
                except Exception as e:
                    logger.warning(f"[主动消息] 停止通知系统时出错喵: {e}")
        except Exception as e:
            logger.error(f"[主动消息] 生命周期终止阶段发生异常喵: {e}")
            if plugin.telemetry and plugin.telemetry.enabled:
                try:
                    await plugin.telemetry.track_error(
                        e, module="core.plugin_lifecycle.terminate"
                    )
                except Exception:
                    pass
        finally:
            if plugin.telemetry:
                try:
                    await plugin.telemetry.close()
                except Exception as e:
                    logger.debug(f"[主动消息] 遥测会话关闭失败喵: {e}")

            if not getattr(plugin, "_stop_summary_printed", False):
                plugin._stop_summary_printed = True
                try:
                    print_stop_summary(plugin)
                except Exception as e:
                    logger.debug(f"[主动消息] 停止汇总大屏打印失败喵: {e}")

            log_center = getattr(plugin, "log_center", None)
            if log_center is not None:
                try:
                    log_center.close()
                except Exception as e:
                    logger.debug(f"[主动消息] 日志中心关闭失败喵: {e}")
