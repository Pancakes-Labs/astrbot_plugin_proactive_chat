"""WebUI 日志中心：卡片事件流、插件日志捕获与持久化。

职责边界：
- 卡片（执行报表 / 紧凑小卡 / 启停汇总 / 横幅）由打印源头结构化直出，不做文本正则反解；
- 普通运行日志与 WARNING/ERROR 通过 logging.Handler 捕获，仅保留本插件记录；
- 卡片与告警落盘到数据目录 logs/ 下的 JSONL 文件，插件重载后自动回填（含停止大屏）。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

# ANSI CSI/OSC 序列清理，避免控制台着色污染 WebUI 文本。
_ANSI_RE = re.compile(
    r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-?]*[ -/]*[@-~]|\x1b[@-_]"
)
_PLUGIN_PREFIX = "[主动消息]"
_PLUGIN_DIR_TOKEN = "astrbot_plugin_proactive_chat"
_CARD_KIND_LABELS = {
    "run_report": "执行报表",
    "mini_card": "紧凑卡片",
    "startup": "启动汇总",
    "stop": "停止汇总",
    "banner": "启动横幅",
}


def strip_ansi(text: Any) -> str:
    return _ANSI_RE.sub("", str(text or ""))


def _serialize_log_value(value: Any) -> Any:
    try:
        json.dumps(value, ensure_ascii=False)
        return value
    except (TypeError, ValueError):
        return str(value)


class _PluginLogCaptureHandler(logging.Handler):
    """日志捕获器：trust_logger=True 挂在插件专属 logger 上，False 挂在 root 兜底。"""

    def __init__(self, center: LogCenter, trust_logger: bool = False) -> None:
        super().__init__(level=logging.INFO)
        self.center = center
        self.trust_logger = trust_logger

    def emit(self, record: logging.LogRecord) -> None:
        try:
            if self.trust_logger:
                # 同一个 record 若随后传播到 root（propagate=True 时），只处理一次。
                if getattr(record, "_proactive_log_center_seen", False):
                    return
                setattr(record, "_proactive_log_center_seen", True)
                self.center._ingest_log_record(record, trust_logger=True)
            else:
                if getattr(record, "_proactive_log_center_seen", False):
                    return
                self.center._ingest_log_record(record, trust_logger=False)
        except Exception:
            # 日志旁路绝不能反噬业务 logger。
            pass


class LogCenter:
    """日志中心内存索引、JSONL 持久化与实时广播。"""

    MAX_CARDS = 500
    MAX_LOGS = 2000
    PERSIST_KEEP_ALERTS = 500
    # 落盘截断阈值：超过该物理行数时重写为最新部分，避免无限增长。
    _TRUNCATE_CARDS_LINES = 1200
    _TRUNCATE_ALERTS_LINES = 1200

    def __init__(self, plugin: Any, data_dir: Path | str) -> None:
        self.plugin = plugin
        self.dir = Path(data_dir) / "logs"
        self.cards_file = self.dir / "cards.jsonl"
        self.alerts_file = self.dir / "alerts.jsonl"

        self._lock = threading.RLock()
        self._cards: deque[dict[str, Any]] = deque(maxlen=self.MAX_CARDS)
        # 内存日志池：保存 INFO 及以上级别（含告警），供上下文检索与可选时间轴展示。
        self._logs: deque[dict[str, Any]] = deque(maxlen=self.MAX_LOGS)
        self._alerts: deque[dict[str, Any]] = deque(maxlen=self.PERSIST_KEEP_ALERTS)

        self._seq = 0
        self._loop: asyncio.AbstractEventLoop | None = None
        self._handler = _PluginLogCaptureHandler(self, trust_logger=True)
        self._root_handler = _PluginLogCaptureHandler(self, trust_logger=False)
        self._attached_loggers: list[tuple[logging.Logger, logging.Handler]] = []
        self._card_file_handle = None
        self._alert_file_handle = None
        self._card_write_count = 0
        self._alert_write_count = 0
        self._closed = False

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def start(self) -> None:
        """加载磁盘缓存、打开追加句柄并挂载日志捕获器。"""
        self.dir.mkdir(parents=True, exist_ok=True)
        self._load_from_disk()
        self._open_append_handles()
        self._attach_logging()
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:
            self._loop = None

    def close(self) -> None:
        """卸载捕获器并关闭文件句柄（停止大屏应在 close 前完成发布）。"""
        self._detach_logging()
        with self._lock:
            self._closed = True
            for handle_name in ("_card_file_handle", "_alert_file_handle"):
                handle = getattr(self, handle_name, None)
                if handle is not None:
                    try:
                        handle.flush()
                        handle.close()
                    except Exception:
                        pass
                    setattr(self, handle_name, None)

    def _load_from_disk(self) -> None:
        max_seq = 0
        for path, target in (
            (self.cards_file, self._cards),
            (self.alerts_file, self._alerts),
        ):
            if not path.exists():
                continue
            try:
                lines = path.read_text(encoding="utf-8").splitlines()
            except Exception:
                continue
            kept: list[dict[str, Any]] = []
            for line in lines[-self.MAX_CARDS * 2 :]:
                raw = line.strip()
                if not raw:
                    continue
                try:
                    item = json.loads(raw)
                except (json.JSONDecodeError, ValueError):
                    continue
                if not isinstance(item, dict) or "seq" not in item:
                    continue
                kept.append(item)
                try:
                    max_seq = max(max_seq, int(item["seq"]))
                except (TypeError, ValueError):
                    pass
            for item in kept[-target.maxlen :]:
                target.append(item)

        self._seq = max_seq
        # 告警同时进入日志池尾部视图（上下文检索以时间戳过滤）。
        merged = sorted(self._alerts, key=lambda x: x.get("ts", 0))
        self._logs.extend(merged[-self.MAX_LOGS :])

    def _open_append_handles(self) -> None:
        self._card_file_handle = open(
            self.cards_file, "a", encoding="utf-8", buffering=1
        )
        self._alert_file_handle = open(
            self.alerts_file, "a", encoding="utf-8", buffering=1
        )

    def _attach_logging(self) -> None:
        """挂载到本插件专用 logger（propagate=False），并在 root 挂兜底捕获器。"""
        names: set[str] = {"astrbot.plugin.astrbot_plugin_proactive_chat"}

        # 从 star_map 解析当前插件实例注册的准确名字（与 astrbot.api.logger 的路由逻辑一致）。
        try:
            from astrbot.core.star.star import star_map

            for module_path, metadata in list(star_map.items()):
                if _PLUGIN_DIR_TOKEN in str(module_path).replace("\\", "/"):
                    pname = str(getattr(metadata, "name", "") or "")
                    if pname:
                        names.add(f"astrbot.plugin.{pname}")
        except Exception:
            pass

        attached_names: set[str] = set()
        for name in sorted(names):
            lg = logging.getLogger(name)
            lg.addHandler(self._handler)
            attached_names.add(name)
            self._attached_loggers.append((lg, self._handler))

        # 兜底捕获任何已存在但名字不在候选表里的本插件 logger。
        for name, lg in list(logging.Logger.manager.loggerDict.items()):
            if (
                name in attached_names
                or not name.startswith("astrbot.plugin.")
                or not isinstance(lg, logging.Logger)
            ):
                continue
            if _PLUGIN_DIR_TOKEN in name:
                lg.addHandler(self._handler)
                self._attached_loggers.append((lg, self._handler))

        # root 兜底：捕获通过非专用 logger（如 astrbot 全局 logger）输出的本插件日志，
        # 依赖 pathname 严格过滤，避免混入其它插件。
        root_logger = logging.getLogger()
        root_logger.addHandler(self._root_handler)
        self._attached_loggers.append((root_logger, self._root_handler))

    def _detach_logging(self) -> None:
        for lg, handler in self._attached_loggers:
            try:
                lg.removeHandler(handler)
            except Exception:
                pass
        self._attached_loggers.clear()

    # ------------------------------------------------------------------
    # 数据写入
    # ------------------------------------------------------------------
    def _next_seq_locked(self) -> int:
        self._seq += 1
        return self._seq

    def _append_card_locked(self, item: dict[str, Any], persist: bool = True) -> None:
        self._cards.append(item)
        if not persist or self._card_file_handle is None:
            return
        try:
            self._card_file_handle.write(
                json.dumps(item, ensure_ascii=False, default=str) + "\n"
            )
            self._card_write_count += 1
            if self._card_write_count >= self.MAX_CARDS:
                self._card_write_count = 0
                self._compact_file_locked(
                    self.cards_file,
                    self._card_file_handle,
                    list(self._cards)[-self.MAX_CARDS :],
                    "_card_file_handle",
                )
        except Exception:
            pass

    def _append_alert_locked(self, item: dict[str, Any], persist: bool = True) -> None:
        self._logs.append(item)
        self._alerts.append(item)
        if not persist or self._alert_file_handle is None:
            return
        try:
            self._alert_file_handle.write(
                json.dumps(item, ensure_ascii=False, default=str) + "\n"
            )
            self._alert_write_count += 1
            if self._alert_write_count >= self.PERSIST_KEEP_ALERTS:
                self._alert_write_count = 0
                self._compact_file_locked(
                    self.alerts_file,
                    self._alert_file_handle,
                    list(self._alerts),
                    "_alert_file_handle",
                )
        except Exception:
            pass

    def _compact_file_locked(
        self,
        path: Path,
        handle: Any,
        items: list[dict[str, Any]],
        attr_name: str,
    ) -> None:
        tmp_path = path.with_suffix(".jsonl.tmp")
        with open(tmp_path, "w", encoding="utf-8") as tmp:
            for entry in items:
                tmp.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
        try:
            handle.close()
        except Exception:
            pass
        os.replace(tmp_path, path)
        setattr(
            self,
            attr_name,
            open(path, "a", encoding="utf-8", buffering=1),
        )

    def publish_card(
        self,
        kind: str,
        title: str,
        subtitle: str = "",
        *,
        tone: str = "primary",
        icon: str = "",
        sections: list[dict[str, Any]] | None = None,
        footer: str = "",
        raw_text: str = "",
        session_id: str = "",
        session_label: str = "",
        session_name: str = "",
        meta: dict[str, Any] | None = None,
        ts: float | None = None,
    ) -> dict[str, Any] | None:
        """由打印源头发布一张结构化卡片。"""
        if self._closed:
            return None
        try:
            now = float(ts if ts is not None else time.time())
            with self._lock:
                item = {
                    "entry_type": "card",
                    "kind": kind,
                    "kind_label": _CARD_KIND_LABELS.get(kind, kind),
                    "seq": self._next_seq_locked(),
                    "ts": now,
                    "title": strip_ansi(title),
                    "subtitle": strip_ansi(subtitle),
                    "tone": tone,
                    "icon": icon,
                    "sections": _normalize_sections(sections or []),
                    "footer": strip_ansi(footer),
                    "raw_text": raw_text,
                    "session_id": session_id,
                    "session_label": strip_ansi(session_label),
                    "session_name": strip_ansi(session_name),
                    "meta": meta or {},
                }
                self._append_card_locked(item)
            self._broadcast("log_event", item)
            return item
        except Exception:
            return None

    def _ingest_log_record(
        self, record: logging.LogRecord, trust_logger: bool = False
    ) -> None:
        try:
            message = strip_ansi(record.getMessage())
        except Exception:
            message = strip_ansi(getattr(record, "msg", ""))

        pathname = str(getattr(record, "pathname", "") or "")
        norm_path = pathname.replace("\\", "/")
        logger_name = str(getattr(record, "name", "") or "")
        # trust_logger 分支只来自本插件专用 logger（天然隔离），无需再卡 pathname；
        # root 兜底分支严格按源码目录名过滤，排除其它插件。
        is_plugin_caller = trust_logger or _PLUGIN_DIR_TOKEN in norm_path
        if not is_plugin_caller:
            return
        if (
            not trust_logger
            and logger_name.startswith("astrbot.plugin.")
            and _PLUGIN_DIR_TOKEN not in logger_name
        ):
            # 来自其它插件专用 logger 的记录，即便 message 恰好带 [主动消息] 也不收。
            return
        # 跳过 60 列终端报表与横幅的逐行/整框文本：它们已由源头结构化发布卡片。
        stripped = message.lstrip("\n")
        if ("┌" in stripped and stripped.count("\n") >= 3) or "██████╗" in message:
            return

        levelno = int(getattr(record, "levelno", logging.INFO) or logging.INFO)
        level = (
            "ERROR"
            if levelno >= logging.ERROR
            else ("WARNING" if levelno >= logging.WARNING else "INFO")
        )

        traceback_text = ""
        if getattr(record, "exc_info", None):
            try:
                import traceback

                traceback_text = strip_ansi(
                    "".join(traceback.format_exception(*record.exc_info))
                )[-4000:]
            except Exception:
                traceback_text = ""

        clean_message = message.replace(_PLUGIN_PREFIX, "", 1).strip()
        now = float(getattr(record, "created", None) or time.time())
        session_id = self._extract_session_hint(clean_message)
        item: dict[str, Any] = {
            "entry_type": "log",
            "kind": "log",
            "seq": 0,
            "ts": now,
            "level": level,
            "logger": str(getattr(record, "name", "")),
            "message": clean_message,
            "traceback": traceback_text,
            "session_id": session_id,
            "meta": {
                "source_file": f"{os.path.basename(pathname)}:{getattr(record, 'lineno', 0)}",
            },
        }
        with self._lock:
            if self._closed:
                return
            item["seq"] = self._next_seq_locked()
            if level in ("WARNING", "ERROR"):
                self._append_alert_locked(item)
            else:
                self._logs.append(item)
        self._broadcast("log_event", item)

    @staticmethod
    def _extract_session_hint(message: str) -> str:
        # 日志文本中偶尔包含完整 UMO（如 xxx:GroupMessage:12345），尽力提取供关联使用。
        match = re.search(
            r"[\w.-]+:(?:GroupMessage|FriendMessage|group|friend|\w+Message):[\w:-]+",
            message,
        )
        return match.group(0) if match else ""

    # ------------------------------------------------------------------
    # 实时广播
    # ------------------------------------------------------------------
    def _broadcast(self, msg_type: str, payload: Any) -> None:
        web = getattr(self.plugin, "web_admin_server", None)
        realtime = getattr(web, "realtime", None) if web else None
        if realtime is None or not getattr(realtime, "connections", None):
            return
        message = {"type": msg_type, "data": payload}

        async def _send() -> None:
            try:
                await realtime.broadcast_ws_payload(message)
            except Exception:
                pass

        try:
            loop = self._loop or asyncio.get_running_loop()
        except RuntimeError:
            return
        try:
            if loop.is_closed():
                return
            loop.call_soon_threadsafe(lambda: loop.create_task(_send()))
        except RuntimeError:
            pass

    # ------------------------------------------------------------------
    # 查询与导出
    # ------------------------------------------------------------------
    def snapshot(
        self,
        card_limit: int = 200,
        alert_limit: int = 100,
        log_limit: int = 200,
    ) -> dict[str, Any]:
        with self._lock:
            cards = list(self._cards)[-max(1, min(card_limit, self.MAX_CARDS)) :]
            alerts = list(self._alerts)[
                -max(1, min(alert_limit, self.PERSIST_KEEP_ALERTS)) :
            ]
            logs = list(self._logs)[-max(1, min(log_limit, self.MAX_LOGS)) :]
        return {
            "cards": cards,
            "alerts": alerts,
            "logs": logs,
            "meta": {
                "total_cards": len(self._cards),
                "total_alerts": len(self._alerts),
                "plugin_started_at": float(
                    getattr(self.plugin, "plugin_start_time", 0.0) or 0.0
                ),
                "server_time": time.time(),
            },
        }

    def query_context(
        self,
        start_ts: float,
        end_ts: float,
        session_id: str = "",
        limit: int = 300,
    ) -> list[dict[str, Any]]:
        """查询指定时间窗口内的日志与卡片，用于告警上下文回溯。"""
        with self._lock:
            pool = list(self._logs)
            cards_by_window = [
                c for c in self._cards if start_ts <= float(c.get("ts", 0)) <= end_ts
            ]
        merged: dict[int, dict[str, Any]] = {}
        for item in pool:
            ts = float(item.get("ts", 0))
            if not (start_ts <= ts <= end_ts):
                continue
            if (
                session_id
                and item.get("session_id")
                and item.get("session_id") != session_id
            ):
                continue
            merged[int(item["seq"])] = item
        for item in cards_by_window:
            if (
                session_id
                and item.get("session_id")
                and item.get("session_id") != session_id
            ):
                continue
            merged[int(item["seq"])] = item
        result = sorted(
            merged.values(), key=lambda x: (x.get("ts", 0), x.get("seq", 0))
        )
        return result[-max(1, min(limit, 1000)) :]

    def clear(self) -> dict[str, int]:
        with self._lock:
            cards_count = len(self._cards)
            alerts_count = len(self._alerts)
            self._cards.clear()
            self._logs.clear()
            self._alerts.clear()
            for path, attr_name in (
                (self.cards_file, "_card_file_handle"),
                (self.alerts_file, "_alert_file_handle"),
            ):
                handle = getattr(self, attr_name, None)
                if handle is not None:
                    try:
                        handle.close()
                    except Exception:
                        pass
                try:
                    path.write_text("", encoding="utf-8")
                except Exception:
                    pass
                setattr(
                    self,
                    attr_name,
                    open(path, "a", encoding="utf-8", buffering=1)
                    if not self._closed
                    else None,
                )
        self._broadcast("log_center_cleared", {"ok": True})
        return {"removed_cards": cards_count, "removed_alerts": alerts_count}

    def export_ndjson(self, desensitize: bool = False) -> str:
        with self._lock:
            cards = list(self._cards)
            alerts = list(self._alerts)
        lines = []
        for item in sorted(
            cards + alerts, key=lambda x: (x.get("ts", 0), x.get("seq", 0))
        ):
            row = dict(item)
            if desensitize and row.get("session_id"):
                row["session_id"] = "<SESSION_MASKED>"
                label = str(row.get("session_label") or "")
                # 仅保留会话备注名，抹掉 群聊 123456 (备注) 中的数字 ID。
                match = re.search(r"\((.+)\)$", label)
                row["session_label"] = match.group(1) if match else "<已脱敏会话>"
                row["session_name"] = row.get("session_name") if match else "<已脱敏>"
            lines.append(json.dumps(row, ensure_ascii=False, default=str))
        return "\n".join(lines) + ("\n" if lines else "")


def _normalize_sections(sections: list[dict[str, Any]]) -> list[dict[str, Any]]:
    normalized = []
    for section in sections:
        if not isinstance(section, dict):
            continue
        rows = []
        for row in section.get("rows") or []:
            if isinstance(row, (list, tuple)) and len(row) >= 2:
                rows.append([strip_ansi(row[0]), strip_ansi(row[1])])
        if rows:
            normalized.append(
                {"title": strip_ansi(section.get("title") or ""), "rows": rows}
            )
    return normalized


def publish_card_to_plugin(plugin: Any, **kwargs: Any) -> None:
    """供打印模块调用的安全入口：未挂载或异常时静默跳过。"""
    center = getattr(plugin, "log_center", None)
    if center is None:
        return
    try:
        center.publish_card(**kwargs)
    except Exception:
        pass


__all__ = ["LogCenter", "publish_card_to_plugin", "strip_ansi"]
