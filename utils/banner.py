"""主动消息插件的启动横幅、启动汇总大屏与停止汇总大屏。

设计约定：
- 版权起始年份固定 2025，结束年份取当前年；
- 面板统一 60 列窄框线，基于 unicodedata.east_asian_width 计算显示宽度，
  中英与 emoji 混排时右框线严格对齐；
- 所有字段均读取真实运行态（调度器 jobs、计时器句柄、任务 done 状态、
  uvicorn started 与实际绑定端口、持久化计数等），不做无条件已就绪；
- 仅当终端支持 ANSI 颜色（stdout 为 TTY 且非 NO_COLOR）时横幅着 bold_cyan。
"""

from __future__ import annotations

import os
import shutil
import sys
import unicodedata
from datetime import datetime
from typing import Any

from astrbot.api import logger

from .version_utils import get_plugin_version

# ---------------------------------------------------------------------------
# Pancakes-Labs ASCII art（等宽字符，bold_cyan 配色）
# ---------------------------------------------------------------------------
_ASCII_ART_PANCAKES = r"""██████╗  █████╗ ███╗   ██╗ ██████╗ █████╗ ██╗  ██╗███████╗███████╗
██╔══██╗██╔══██╗████╗  ██║██╔════╝██╔══██╗██║ ██╔╝██╔════╝██╔════╝
██████╔╝███████║██╔██╗ ██║██║     ███████║█████╔╝ █████╗  ███████╗█████╗
██╔═══╝ ██╔══██║██║╚██╗██║██║     ██╔══██║██╔═██╗ ██╔══╝  ╚════██║╚════╝
██║     ██║  ██║██║ ╚████║╚██████╗██║  ██║██║  ██╗███████╗███████║
╚═╝     ╚═╝  ╚═╝╚═╝  ╚═══╝ ╚═════╝╚═╝  ╚═╝╚═╝  ╚═╝╚══════╝╚══════╝"""

_ASCII_ART_LABS = r"""██╗      █████╗ ██████╗ ███████╗
██║     ██╔══██╗██╔══██╗██╔════╝
██║     ███████║██████╔╝███████╗
██║     ██╔══██║██╔══██╗╚════██║
███████╗██║  ██║██████╔╝███████║
╚══════╝╚═╝  ╚═╝╚═════╝ ╚══════╝"""

_ANSI_BOLD_CYAN = "\x1b[1;36m"
_ANSI_RESET = "\x1b[0m"

_PANEL_TOP = "┌"
_PANEL_TOP_RIGHT = "┐"
_PANEL_BOTTOM = "└"
_PANEL_BOTTOM_RIGHT = "┘"
_PANEL_HORIZONTAL = "─"
_PANEL_VERTICAL = "│"
_PANEL_TITLE_LEFT = "┤"
_PANEL_TITLE_RIGHT = "├"


def _supports_color() -> bool:
    if os.environ.get("NO_COLOR"):
        return False
    try:
        stream = getattr(sys, "stdout", None)
        return bool(stream is not None and stream.isatty())
    except Exception:
        return False


def _paint_bold_cyan(text: str) -> str:
    if not _supports_color():
        return text
    return f"{_ANSI_BOLD_CYAN}{text}{_ANSI_RESET}"


def _terminal_width() -> int:
    try:
        size = shutil.get_terminal_size(fallback=(80, 24))
        return int(size.columns)
    except Exception:
        return 80


def _display_width(text: str) -> int:
    """估算终端显示宽度：全角/宽字符 2 列，零宽字符 0 列，FE0F 后按 2 列。"""
    width = 0
    for i, ch in enumerate(text):
        code = ord(ch)
        if code == 0x200D or 0xFE00 <= code <= 0xFE0F:
            continue
        base = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
        if base == 1 and i + 1 < len(text) and ord(text[i + 1]) == 0xFE0F:
            base = 2
        width += base
    return width


def _pad(text: str, width: int) -> str:
    return text + " " * max(0, width - _display_width(text))


def _center(text: str, width: int) -> str:
    pad_total = max(0, width - _display_width(text))
    left = pad_total // 2
    right = pad_total - left
    return " " * left + text + " " * right


def _ellipsize(text: str, max_width: int) -> str:
    """按显示宽度做中段省略，保留头尾避免撑破右框线。"""
    if max_width < 6:
        max_width = 6
    if _display_width(text) <= max_width:
        return text
    ellipsis = "…"
    keep = max_width - _display_width(ellipsis)
    head_w = (keep * 2) // 3
    tail_w = keep - head_w
    head: list[str] = []
    acc = 0
    for ch in text:
        w = _display_width(ch)
        if acc + w > head_w:
            break
        acc += w
        head.append(ch)
    tail: list[str] = []
    acc = 0
    for ch in reversed(text):
        w = _display_width(ch)
        if acc + w > tail_w:
            break
        acc += w
        tail.append(ch)
    return "".join(head) + ellipsis + "".join(reversed(tail))


# ---------------------------------------------------------------------------
# 横幅
# ---------------------------------------------------------------------------
def build_banner_lines() -> list[str]:
    """生成带边框的横幅文本行（未着色）。"""
    width = _terminal_width()
    pancakes_lines = _ASCII_ART_PANCAKES.splitlines()
    labs_lines = _ASCII_ART_LABS.splitlines()

    max_pancakes_width = max(len(line) for line in pancakes_lines)
    max_labs_width = max(len(line) for line in labs_lines)
    single_line_width = max_pancakes_width + 1 + max_labs_width

    if width >= single_line_width:
        art_lines: list[str] = []
        for p, lab in zip(pancakes_lines, labs_lines):
            art_lines.append(f"{p.ljust(max_pancakes_width)} {lab}")
    else:
        art_lines = list(pancakes_lines) + list(labs_lines)

    art_width = max(_display_width(line) for line in art_lines)
    inner_width = art_width + 4

    version = (get_plugin_version() or "").strip()
    current_year = datetime.now().year
    copyright_years = f"2025-{current_year}" if current_year > 2025 else "2025"

    caption_lines = [
        f"Proactive Chat Plugin  ·  {version}",
        "主动消息插件 · 💖 让你的 Bot 拥有主动关怀的灵魂",
        f"Copyright © {copyright_years}",
        "DBJD-CR & 🥞Pancakes-Labs. All Rights Reserved.",
    ]

    lines: list[str] = []
    lines.append(_PANEL_TOP + _PANEL_HORIZONTAL * inner_width + _PANEL_TOP_RIGHT)
    for art in art_lines:
        lines.append(
            f"{_PANEL_VERTICAL}  {_pad(art, inner_width - 4)}  {_PANEL_VERTICAL}"
        )
    lines.append(
        _PANEL_TITLE_RIGHT + _PANEL_HORIZONTAL * inner_width + _PANEL_TITLE_LEFT
    )
    for cap in caption_lines[:2]:
        lines.append(
            f"{_PANEL_VERTICAL} {_center(cap, inner_width - 2)} {_PANEL_VERTICAL}"
        )
    lines.append(
        _PANEL_TITLE_RIGHT + _PANEL_HORIZONTAL * inner_width + _PANEL_TITLE_LEFT
    )
    for cap in caption_lines[2:]:
        lines.append(
            f"{_PANEL_VERTICAL} {_center(cap, inner_width - 2)} {_PANEL_VERTICAL}"
        )
    lines.append(_PANEL_BOTTOM + _PANEL_HORIZONTAL * inner_width + _PANEL_BOTTOM_RIGHT)
    return lines


def print_banner(plugin: Any = None) -> None:
    """打印 Pancakes-Labs 启动横幅；可选同步发布到 WebUI 日志中心。"""
    lines = build_banner_lines()
    for line in lines:
        logger.info(_paint_bold_cyan(line))
    if plugin is not None:
        from ..core.console.log_center import publish_card_to_plugin

        publish_card_to_plugin(
            plugin,
            kind="banner",
            title="🥞 Pancakes-Labs · 启动横幅",
            subtitle=f"Proactive Chat Plugin · {get_plugin_version() or ''}",
            icon="🥞",
            tone="primary",
            sections=[
                {
                    "title": "横幅铭文",
                    "rows": [
                        ("插件", "Proactive Chat Plugin · 主动消息插件"),
                        ("作者", "DBJD-CR & 🥞Pancakes-Labs"),
                    ],
                }
            ],
            raw_text="\n".join(lines),
            meta={"ascii_art": True},
        )


# ---------------------------------------------------------------------------
# 面板排版通用工具
# ---------------------------------------------------------------------------
class _PanelBuilder:
    def __init__(self, width: int = 60) -> None:
        self.inner = max(10, width - 2)
        self.lines: list[str] = []
        self.kv_blocks: list[list[tuple[str, str]]] = []
        self.detail_blocks: list[tuple[str, list[tuple[str, str, str]]]] = []
        self.footer_text: str = ""

    def top(self) -> None:
        self.lines.append(
            _PANEL_TOP + _PANEL_HORIZONTAL * self.inner + _PANEL_TOP_RIGHT
        )

    def bottom(self) -> None:
        self.lines.append(
            _PANEL_BOTTOM + _PANEL_HORIZONTAL * self.inner + _PANEL_BOTTOM_RIGHT
        )

    def divider(self) -> None:
        self.lines.append(
            f"{_PANEL_TITLE_RIGHT}{_PANEL_HORIZONTAL * self.inner}{_PANEL_TITLE_LEFT}"
        )

    def row(self, text: str = "") -> None:
        self.lines.append(
            f"{_PANEL_VERTICAL} {_pad(text, self.inner - 1)}{_PANEL_VERTICAL}"
        )

    def header(self, title: str, subtitle: str = "") -> None:
        self.top()
        self.row("")
        self.row(_center(title, self.inner - 1))
        if subtitle:
            self.row(_center(subtitle, self.inner - 1))
        self.row("")
        self.divider()

    def kv_rows(self, rows: list[tuple[str, str]]) -> None:
        if not rows:
            return
        self.kv_blocks.append([(str(k), str(v)) for k, v in rows])
        key_width = max(_display_width(k) for k, _ in rows)
        value_width = max(6, self.inner - 1 - key_width - 2)
        for k, v in rows:
            short_v = _ellipsize(str(v), value_width)
            self.row(f"{_pad(k, key_width)}  {_pad(short_v, value_width)}")

    def detail_rows(
        self, title: str, rows: list[tuple[str, str, str]]
    ) -> None:
        """记录三列明细块（名称 / 状态 / 备注）并同步输出到终端面板。"""
        self.detail_blocks.append(
            (title, [(str(n), str(s), str(note)) for n, s, note in rows])
        )
        self.row(title)
        if not rows:
            return
        all_rows = [r for _, block_rows in self.detail_blocks for r in block_rows]
        name_width = max(_display_width(n) for n, _, _ in all_rows) if all_rows else 10
        status_width = max(_display_width(s) for _, s, _ in all_rows) if all_rows else 8
        note_width = max(10, self.inner - 1 - name_width - 2 - status_width - 2)
        for name, status, note in rows:
            self.row(
                f"{_pad(name, name_width)}  "
                f"{_pad(status, status_width)}  "
                f"{_pad(_ellipsize(note, note_width), note_width)}"
            )


def _state_status(ok: bool | None, done_word: str = "已就绪") -> str:
    if ok is None:
        return "⚪ 未启用"
    undone = "未" + done_word[1:]
    return f"✅ {done_word}" if ok else f"⚠️ {undone}"


def _timer_alive_count(timers: dict[str, Any]) -> int:
    count = 0
    for handle in (timers or {}).values():
        try:
            if handle is not None and not handle.cancelled():
                count += 1
        except Exception:
            count += 1
    return count


def _task_running(task: Any) -> bool:
    if task is None:
        return False
    try:
        return not task.done() and not task.cancelled()
    except Exception:
        return False


def _format_file_size(path: Any) -> str:
    if not path:
        return "N/A"
    name = os.path.basename(str(path))
    try:
        size = os.path.getsize(str(path))
    except Exception:
        return name
    if size >= 1024 * 1024:
        size_text = f"{size / (1024 * 1024):.1f} MB"
    elif size >= 1024:
        size_text = f"{size / 1024:.1f} KB"
    else:
        size_text = f"{size} B"
    return f"{name} · {size_text}"


def _format_uptime(seconds: float) -> str:
    secs = max(0, int(seconds))
    if secs < 60:
        return f"{secs} 秒"
    minutes = secs // 60
    if minutes < 60:
        return f"{minutes} 分"
    hours = minutes // 60
    mins = minutes % 60
    if hours < 24:
        return f"{hours} 小时 {mins} 分" if mins else f"{hours} 小时"
    days = hours // 24
    hrs = hours % 24
    return f"{days} 天 {hrs} 小时" if hrs else f"{days} 天"


# ---------------------------------------------------------------------------
# 启动汇总大屏
# ---------------------------------------------------------------------------
class StartupSummaryPanel:
    """读取插件真实运行态生成启动汇总面板。"""

    def __init__(self, plugin: Any) -> None:
        self.plugin = plugin

    def _is_auto_trigger_enabled(self) -> bool:
        plugin = self.plugin
        try:
            defaults = plugin.config.get("session_defaults", {}) or {}
            if not defaults.get("enabled", False):
                return False
            if (defaults.get("startup_check_settings") or {}).get("enabled", False):
                return True
            for sid in defaults.get("session_list", []) or []:
                cfg = plugin.config_service.get_session_config(sid)
                if cfg and (cfg.get("startup_check_settings") or {}).get(
                    "enabled", False
                ):
                    return True
        except Exception:
            return False
        return False

    def _is_independent_enabled(self) -> bool:
        plugin = self.plugin
        try:
            from ..core.domain.group_independent import is_group_independent_enabled

            defaults = plugin.config.get("session_defaults", {}) or {}
            if not defaults.get("enabled", False):
                return False
            if is_group_independent_enabled(defaults):
                return True
            for sid in defaults.get("session_list", []) or []:
                cfg = plugin.config_service.get_session_config(sid)
                if cfg and is_group_independent_enabled(cfg):
                    return True
        except Exception:
            return False
        return False

    def build(self, width: int = 60, panel: _PanelBuilder | None = None) -> list[str]:
        plugin = self.plugin
        import time

        panel = panel or _PanelBuilder(width)
        inner = panel.inner
        version = getattr(plugin, "version", None) or get_plugin_version()
        panel.header(f"✨ Proactive Chat Plugin · {version}")

        # 概要信息（全部来自真实状态）
        start_mono = getattr(plugin, "_init_started_mono", 0.0) or 0.0
        elapsed_text = (
            f"{time.monotonic() - start_mono:.2f} 秒" if start_mono else "N/A"
        )

        session_data = getattr(plugin, "session_data", {}) or {}
        store = getattr(getattr(plugin, "storage_service", None), "_store", None)
        notice = getattr(store, "last_load_notice", "") or ""
        session_text = (
            f"{len(session_data)} 条记录 · 已从备份回退"
            if notice
            else f"{len(session_data)} 条记录 · 数据已加载"
        )

        defaults = {}
        try:
            defaults = plugin.config.get("session_defaults", {}) or {}
        except Exception:
            defaults = {}
        config_enabled = bool(defaults.get("enabled", False))
        raw_list = defaults.get("session_list")
        session_list_count = len(raw_list) if isinstance(raw_list, list) else 0
        override_mgr = getattr(plugin, "session_override_manager", None)
        try:
            override_count = len(override_mgr.list_sessions()) if override_mgr else 0
        except Exception:
            override_count = 0
        config_text = (
            f"已启用 · {session_list_count} 个会话 · {override_count} 项覆写"
            if config_enabled
            else f"未启用 · {session_list_count} 个会话 · {override_count} 项覆写"
        )

        tz = getattr(plugin, "timezone", None)
        tz_text = str(getattr(tz, "key", None) or tz or "系统默认时区")

        scheduler = getattr(plugin, "scheduler", None)
        sched_running = bool(
            scheduler is not None and getattr(scheduler, "running", False)
        )
        try:
            job_count = len(scheduler.get_jobs()) if scheduler else 0
        except Exception:
            job_count = 0

        panel.kv_rows(
            [
                ("⏳ 启动耗时", elapsed_text),
                ("📚 会话数据", session_text),
                ("⚙️ 会话配置", config_text),
                ("🕒 时区", tz_text),
                (
                    "💾 数据文件",
                    _format_file_size(getattr(plugin, "session_data_file", None)),
                ),
                (
                    "📡 调度器",
                    f"运行中 · {job_count} 个任务" if sched_running else "⚠️ 未运行",
                ),
            ]
        )
        panel.divider()

        # 明细项：(名称, 状态文本, 备注, 是否计入就绪判定)
        sched_details: list[tuple[str, str, str, bool]] = []
        stats = getattr(plugin, "_startup_stats", {}) or {}
        restored = int(stats.get("restored", 0))
        cleaned = int(stats.get("cleaned_runtime", 0)) + int(
            stats.get("cleaned_invalid", 0)
        )
        recovery_ok = (
            bool(getattr(plugin, "_startup_recovery_done", False)) and sched_running
        )
        sched_details.append(
            (
                "持久化任务恢复",
                _state_status(recovery_ok),
                f"恢复 {restored} 个 · 清理残留 {cleaned} 个",
                recovery_ok,
            )
        )

        auto_enabled = self._is_auto_trigger_enabled()
        auto_alive = _timer_alive_count(
            getattr(plugin, "auto_trigger_timers", {}) or {}
        )
        sched_details.append(
            (
                "自动触发计时器",
                _state_status(True if auto_enabled else None),
                f"存活 {auto_alive} 个" if auto_enabled else "未开启启动后检测",
                True,
            )
        )

        silence_alive = _timer_alive_count(getattr(plugin, "group_timers", {}) or {})
        sched_details.append(
            (
                "群聊沉默计时器",
                _state_status(sched_running),
                f"存活 {silence_alive} 个",
                sched_running,
            )
        )

        indep_enabled = self._is_independent_enabled()
        indep_alive = _timer_alive_count(
            getattr(plugin, "group_independent_timers", {}) or {}
        )
        sched_details.append(
            (
                "群聊独立计时器",
                _state_status(sched_running if indep_enabled else None),
                f"存活 {indep_alive} 个" if indep_enabled else "未开启独立计时",
                True,
            )
        )

        sched_svc = getattr(plugin, "scheduler_service", None)
        watchdog_task = getattr(sched_svc, "_independent_watchdog_task", None)
        watchdog_running = _task_running(watchdog_task)
        interval = int(getattr(sched_svc, "_independent_watchdog_interval", 30) or 30)
        sched_details.append(
            (
                "独立计时看门狗",
                _state_status(watchdog_running),
                f"运行中 · 每 {interval} 秒巡检"
                if watchdog_running
                else "看门狗未运行",
                watchdog_running,
            )
        )

        try:
            from ..core.adapters.astrbot_platform import iter_active_platform_instances

            platform_count = len(
                iter_active_platform_instances(
                    getattr(plugin.context, "platform_manager", None)
                )
            )
        except Exception:
            platform_count = 0
        sched_details.append(
            (
                "平台适配器",
                _state_status(platform_count > 0),
                f"{platform_count} 个实例可用" if platform_count else "当前无可用实例",
                platform_count > 0,
            )
        )

        periph_details: list[tuple[str, str, str, bool]] = []
        web = getattr(plugin, "web_admin_server", None)
        web_cfg = {}
        try:
            web_cfg = plugin.config.get("web_admin", {}) or {}
        except Exception:
            web_cfg = {}
        web_enabled_cfg = bool(web_cfg.get("enabled", False))
        web_server = getattr(web, "server", None) if web else None
        web_task = getattr(web, "server_task", None) if web else None
        if not web_enabled_cfg:
            periph_details.append(("Web 管理端", "⚪ 未启用", "配置已关闭", True))
        elif web_server is not None and getattr(web_server, "started", False):
            uv_cfg = getattr(web_server, "config", None)
            host = str(
                getattr(uv_cfg, "host", None) or web_cfg.get("host", "127.0.0.1")
            )
            port = getattr(uv_cfg, "port", None) or web_cfg.get("port", 4100)
            if ":" in host and not host.startswith("["):
                host = f"[{host}]"
            periph_details.append(
                ("Web 管理端", "✅ 已就绪", f"http://{host}:{port}", True)
            )
        elif web is not None and _task_running(web_task):
            periph_details.append(("Web 管理端", "⚠️ 未就绪", "服务仍在启动中", False))
        else:
            periph_details.append(
                ("Web 管理端", "⚠️ 未就绪", "服务未运行或启动失败", False)
            )

        nc = getattr(plugin, "notification_center", None)
        nc_enabled = bool(nc and nc.is_enabled())
        nc_task = getattr(nc, "_poll_task", None) if nc else None
        nc_running = _task_running(nc_task)
        if not nc_enabled:
            periph_details.append(("通知轮询服务", "⚪ 未启用", "配置已关闭", True))
        elif nc_running:
            nc_interval = int(nc._get_poll_interval_seconds())
            synced = bool((getattr(nc, "_cache", {}) or {}).get("last_sync_at"))
            prefix = "首轮同步完成" if synced else "已启动轮询"
            periph_details.append(
                (
                    "通知轮询服务",
                    "✅ 已就绪",
                    f"{prefix} · 每 {nc_interval} 秒",
                    True,
                )
            )
        else:
            periph_details.append(("通知轮询服务", "⚠️ 未就绪", "轮询任务未运行", False))

        # 两个明细区块共享名字列宽与状态列宽：先登记全部明细再统一排版输出
        sched_plain = [(n, s, note) for n, s, note, _ in sched_details]
        periph_plain = [(n, s, note) for n, s, note, _ in periph_details]
        all_details = sched_plain + periph_plain
        name_width = max(_display_width(n) for n, _, _ in all_details)
        status_width = max(_display_width(s) for _, s, _ in all_details)
        note_width = max(10, (inner - 1) - name_width - 2 - status_width - 2)

        def render_group(title_txt: str, rows: list[tuple[str, str, str]]) -> None:
            panel.detail_blocks.append((title_txt, rows))
            panel.row(title_txt)
            for name, status, note in rows:
                short_note = _ellipsize(note, note_width)
                panel.row(
                    f"{_pad(name, name_width)}  "
                    f"{_pad(status, status_width)}  "
                    f"{_pad(short_note, note_width)}"
                )

        render_group("调度与计时明细", sched_plain)
        panel.row("")
        render_group("外围服务明细", periph_plain)
        panel.divider()

        core_ok = all(ok for _, _, _, ok in sched_details)
        periph_ok = all(ok for _, _, _, ok in periph_details)
        if core_ok and periph_ok:
            status_text = "所有核心服务已就绪，主动消息调度运行正常 ✨"
        elif not core_ok:
            status_text = "存在未就绪组件，请查看上方状态"
        else:
            status_text = "核心调度正常，部分外围组件未就绪（见上方）"
        panel.footer_text = status_text
        panel.row(f"状态：{status_text}")
        panel.bottom()
        return panel.lines

    def print_summary(self) -> None:
        panel = _PanelBuilder()
        lines = self.build(panel=panel)
        for line in lines:
            logger.info(line)
        _publish_banner_panel(
            self.plugin,
            kind="startup",
            title="🚀 启动汇总大屏",
            subtitle="所有核心服务与外围组件启动状态一览",
            icon="🚀",
            tone="primary",
            lines=lines,
            panel=panel,
        )


def _publish_banner_panel(
    plugin: Any,
    kind: str,
    title: str,
    subtitle: str,
    icon: str,
    tone: str,
    lines: list[str],
    panel: _PanelBuilder,
) -> None:
    """发布启停汇总大屏卡片：结构化分组供 WebUI 渲染，raw_text 供复制。"""
    from ..core.console.log_center import publish_card_to_plugin

    groups: list[dict[str, Any]] = []
    if panel.kv_blocks:
        groups.append({
            "title": "概要信息" if kind == "startup" else "停止明细",
            "type": "kv",
            "rows": [[k, v] for k, v in panel.kv_blocks[0]],
        })
    if len(panel.kv_blocks) > 1:
        groups.append({
            "title": "附加明细",
            "type": "kv",
            "rows": [[k, v] for k, v in panel.kv_blocks[1]],
        })
    for title_txt, rows in panel.detail_blocks:
        groups.append({
            "title": title_txt,
            "type": "status",
            "rows": [
                {"name": name, "status": status, "note": note}
                for name, status, note in rows
            ],
        })

    publish_card_to_plugin(
        plugin,
        kind=kind,
        title=title,
        subtitle=subtitle,
        icon=icon,
        tone=tone,
        sections=[],
        footer=panel.footer_text,
        raw_text="\n".join(lines),
        meta={"panel_mode": False, "summary_groups": groups},
    )


def print_startup_summary(plugin: Any) -> None:
    StartupSummaryPanel(plugin).print_summary()


# ---------------------------------------------------------------------------
# 停止汇总大屏
# ---------------------------------------------------------------------------
class StopSummaryPanel:
    """在全部清理动作完成后读取运行态生成停止汇总面板。"""

    def __init__(self, plugin: Any) -> None:
        self.plugin = plugin

    def build(self, width: int = 60, panel: _PanelBuilder | None = None) -> list[str]:
        import time

        plugin = self.plugin
        panel = panel or _PanelBuilder(width)
        version = getattr(plugin, "version", None) or get_plugin_version()
        title = f"✨ Proactive Chat Plugin · {version} — 已停止"
        panel.top()
        panel.row("")
        panel.row(_center(title, panel.inner - 1))
        panel.row("")
        panel.divider()

        stats = getattr(plugin, "_stop_stats", {}) or {}
        stop_mono = getattr(plugin, "_stop_started_mono", 0.0) or 0.0
        elapsed_text = f"{time.monotonic() - stop_mono:.2f} 秒" if stop_mono else "N/A"
        uptime_start = float(getattr(plugin, "plugin_start_time", 0.0) or 0.0)
        uptime_text = (
            _format_uptime(time.time() - uptime_start) if uptime_start else "N/A"
        )

        removed_jobs = int(stats.get("removed_jobs", 0))
        g_count = int(stats.get("group_timers", 0))
        a_count = int(stats.get("auto_timers", 0))
        i_count = int(stats.get("independent_timers", 0))
        total_timers = g_count + a_count + i_count

        scheduler = getattr(plugin, "scheduler", None)
        try:
            remaining_jobs = len(scheduler.get_jobs()) if scheduler else 0
        except Exception:
            remaining_jobs = 0
        sched_stopped = (
            scheduler is None or not getattr(scheduler, "running", False)
        ) and (remaining_jobs == 0)

        timers_empty = not (
            getattr(plugin, "group_timers", {})
            or getattr(plugin, "auto_trigger_timers", {})
            or getattr(plugin, "group_independent_timers", {})
        )
        band_svc = getattr(plugin, "band_decision_service", None)
        decision_timers_left = (
            bool(getattr(band_svc, "_timers", {}) or {}) if band_svc else False
        )
        timers_cleared = timers_empty and not decision_timers_left

        watchdog_stopped = not _task_running(
            getattr(
                getattr(plugin, "scheduler_service", None),
                "_independent_watchdog_task",
                None,
            )
        )

        nc = getattr(plugin, "notification_center", None)
        nc_cfg_enabled = bool(nc and nc.is_enabled())
        nc_stopped = not _task_running(getattr(nc, "_poll_task", None)) if nc else True

        web = getattr(plugin, "web_admin_server", None)
        web_cfg_enabled = False
        try:
            web_cfg_enabled = bool(
                (plugin.config.get("web_admin", {}) or {}).get("enabled", False)
            )
        except Exception:
            web_cfg_enabled = False
        web_task = getattr(web, "server_task", None) if web else None
        web_stopped = not _task_running(web_task)
        web_ws_cleared = (
            getattr(getattr(web, "realtime", None), "connection_count", 0) == 0
            if web
            else True
        )

        data_saved = bool(stats.get("data_saved", False))
        session_count = len(getattr(plugin, "session_data", {}) or {})
        had_handler = bool(stats.get("had_exception_handler", False))
        handler_restored = not bool(
            getattr(plugin, "_exception_handler_installed", False)
        )

        panel.row("停止明细")
        panel.kv_rows(
            [
                ("⏳ 停止耗时", elapsed_text),
                ("⏱️ 运行时长", uptime_text),
                (
                    "📦 清理规模",
                    f"移除 {removed_jobs} 个任务 · 取消 {total_timers} 个计时器",
                ),
                (
                    "⏰ 调度器状态",
                    f"{_state_status(sched_stopped, '已关闭')} · 剩余 {remaining_jobs} 个任务",
                ),
                (
                    "🧹 计时器句柄",
                    _state_status(timers_cleared, "已清空"),
                ),
                ("🐕 独立看门狗", _state_status(watchdog_stopped, "已停止")),
                (
                    "🔔 通知中心",
                    _state_status(
                        nc_stopped if nc_cfg_enabled or not nc else None, "已停止"
                    ),
                ),
                (
                    "🌐 Web 管理端",
                    _state_status(
                        web_stopped and web_ws_cleared if web_cfg_enabled else None,
                        "已停止",
                    ),
                ),
                (
                    "📄 会话数据保存",
                    f"✅ 已保存 · {session_count} 条记录" if data_saved else "⚠️ 未保存",
                ),
                (
                    "🛡️ 异常处理器",
                    _state_status(handler_restored if had_handler else None, "已还原"),
                ),
            ]
        )
        panel.divider()

        checks = [
            sched_stopped,
            timers_cleared,
            watchdog_stopped,
            data_saved,
            nc_stopped
            if (
                nc is not None
                and (nc_cfg_enabled or getattr(nc, "_poll_task", None) is not None)
            )
            else True,
            (web_stopped and web_ws_cleared)
            if (web is not None and web_cfg_enabled)
            else True,
            handler_restored if had_handler else True,
        ]
        if all(checks):
            status_text = "所有服务已安全停止，退出流程完成 ✨"
        else:
            status_text = "存在未完成回收项，请检查上方状态"
        panel.footer_text = status_text
        panel.row(f"状态：{status_text}")
        panel.bottom()
        return panel.lines

    def print_summary(self) -> None:
        panel = _PanelBuilder()
        lines = self.build(panel=panel)
        for line in lines:
            logger.info(line)
        _publish_banner_panel(
            self.plugin,
            kind="stop",
            title="🛑 停止汇总大屏",
            subtitle="资源回收与停机明细一览",
            icon="🛑",
            tone="info",
            lines=lines,
            panel=panel,
        )


def print_stop_summary(plugin: Any) -> None:
    StopSummaryPanel(plugin).print_summary()


__all__ = [
    "build_banner_lines",
    "print_banner",
    "StartupSummaryPanel",
    "print_startup_summary",
    "StopSummaryPanel",
    "print_stop_summary",
]
