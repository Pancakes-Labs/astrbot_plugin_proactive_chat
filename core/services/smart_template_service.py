"""智能提示词模板抽取服务。

在生成前（GATE 与上下文加载完成之后）调用 decisions 场景模型挑选本轮模板。
只消费真实可用的候选池；任何超时、异常或解析失败都返回 None，由调用方回退到
按权重随机抽取，保证本轮一定能拿到模板。
"""

from __future__ import annotations

import asyncio
import re
from datetime import datetime
from typing import Any

from astrbot.api import logger

from ...utils.time_utils import format_current_time
from ..domain.context_block import BlockKind
from ..domain.history_marker import BARE_MARKER, MARKER_PREFIX
from ..domain.model_scene import ModelScene
from ..domain.prompt_templates import (
    filter_avoided_pool,
    resolve_candidate_pool,
    session_type_of,
)
from ..domain.smart_template_prompt import (
    HISTORY_LINE_MAX_CHARS,
    HISTORY_MAX_LINES,
    RECENT_TEMPLATE_LIMIT,
    build_smart_system_prompt,
    build_smart_user_prompt,
    format_candidates,
    get_smart_template_settings,
    parse_template_index,
)
from .prompt_preset_service import LAST_TEMPLATE_KEY

# 落库 user 消息里由 AstrBot 或插件追加的环境标签/引用块：只保留正文。
_SYSTEM_REMINDER_RE = re.compile(
    r"<\s*system[_-]?reminder\s*>.*?<\s*/\s*system[_-]?reminder\s*>",
    re.IGNORECASE | re.DOTALL,
)
_QUOTED_BLOCK_RE = re.compile(
    r"<\s*Quoted Message\s*>.*?<\s*/\s*Quoted Message\s*>",
    re.IGNORECASE | re.DOTALL,
)
# LLMPerception 等插件加在句首的「[发送时间: 2026-12-20 02:19:48 | ...]」头。
_SEND_TIME_PREFIX_RE = re.compile(
    r"^\s*\[\s*发送时间\s*[:：]\s*(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2})(?::\d{2})?[^\]]*\]\s*"
)
# 平台流水里的编号消息行，例如「1. 14:32 XXX: 示例消息」或跨天「12-20 14:32」。
_PLATFORM_MSG_LINE_RE = re.compile(r"^\s*(\d+)\.\s+(\S.*)$")


class SmartTemplateService:
    """用决策模型从候选模板池中挑选本轮模板。"""

    def __init__(self, plugin: Any) -> None:
        self.plugin = plugin

    async def pick_template(
        self,
        ctx: Any,
        session_config: dict[str, Any],
        *,
        profile: str | None = None,
        avoid: list[str] | None = None,
    ) -> dict[str, Any] | None:
        """返回模型选中的模板；未启用、无需抽取或失败时返回 None。"""
        enabled, mode, timeout = get_smart_template_settings(session_config)
        if not enabled:
            return None

        session_type = session_type_of(session_config)
        pool = resolve_candidate_pool(
            session_config, session_type=session_type, profile=profile
        )
        if avoid:
            pool = filter_avoided_pool(pool, avoid)
        if not pool:
            return None
        # 只有唯一候选时直接用它，省一次必然无效的 LLM 调用。
        if len(pool) == 1:
            return pool[0]

        recent_names = self._recent_template_names(ctx.session_id)
        history_text = self._build_history_text(ctx)
        facts = getattr(ctx, "runtime_facts", {}) or {}
        unanswered_count = int(
            facts.get("unanswered_count", getattr(ctx, "unanswered_count", 0)) or 0
        )

        user_prompt = build_smart_user_prompt(
            current_time=format_current_time(self.plugin.timezone),
            unanswered_count=unanswered_count,
            recent_templates=recent_names,
            history_text=history_text,
            candidates_text=format_candidates(pool, mode),
        )
        system_prompt = build_smart_system_prompt(mode)

        trace: dict = {}
        try:
            response = await asyncio.wait_for(
                self.plugin.llm_service.generate_llm_response(
                    ctx.session_id,
                    session_config,
                    [],
                    system_prompt,
                    unanswered_count,
                    prepared_prompt=user_prompt,
                    extra_parts=[],
                    scene=ModelScene.DECISIONS,
                    trace=trace,
                    quiet=True,
                ),
                timeout=timeout,
            )
        except asyncio.TimeoutError:
            logger.warning(
                f"[主动消息] 智能模板抽取超过 {timeout} 秒未返回，回退为按权重随机抽取喵。"
            )
            return None
        except Exception as e:  # noqa: BLE001 - 智能抽取失败绝不阻断主动消息
            logger.warning(
                f"[主动消息] 智能模板抽取调用失败，回退为按权重随机抽取喵: {e}"
            )
            return None

        # llm_service.generate_llm_response 返回 (response, req, final_prompt, error)
        # 或二元素兜底元组，这里只取首元素，兼容两种长度。
        response_obj = (
            response[0] if isinstance(response, tuple) and response else response
        )
        raw_text = self.plugin.llm_service.extract_response_text(response_obj)
        index = parse_template_index(raw_text, len(pool))
        if index is None:
            logger.warning(
                f"[主动消息] 智能模板抽取结果无法解析（{raw_text[:30]!r}），"
                "回退为按权重随机抽取喵。"
            )
            return None

        picked = pool[index - 1]
        logger.debug(
            f"[主动消息] 智能模板抽取命中：{picked.get('name') or '(未命名)'}"
            f"（候选 {index}/{len(pool)}）喵。"
        )
        self._print_pick_card(ctx, picked, pool, index, trace)
        return picked

    def _print_pick_card(
        self,
        ctx: Any,
        picked: dict[str, Any],
        pool: list[Any],
        index: int,
        trace: dict[str, Any],
    ) -> None:
        """输出紧凑的智能抽选结果卡片。"""
        try:
            if getattr(self.plugin, "_terminating", False):
                return
            from ..pipeline.run_report_panel import print_mini_card

            session_id = getattr(ctx, "session_id", "")
            session_label = self.plugin.session_service.get_session_log_str(
                session_id,
                self.plugin.config_service.get_session_config(session_id),
            )
            name = str(picked.get("name") or "(未命名)")
            weight = picked.get("weight")
            model = str(trace.get("model") or "") or "默认模型"
            provider_id = str(trace.get("provider_id") or "")
            model_text = f"{model}（{provider_id}）" if provider_id else model
            fallback_index = int(trace.get("fallback_index") or 0)
            if fallback_index > 0:
                model_text += f" · 回退 {fallback_index} 次"
            elapsed = float(trace.get("elapsed_seconds") or 0.0)
            weight_text = f"（权重 {weight}）" if weight is not None else ""
            print_mini_card(
                "模板智能抽选",
                [
                    ("📋 会话", session_label),
                    ("🎯 选中模板", f"{name}{weight_text}"),
                    ("🧠 决策模型", model_text),
                    (
                        "📊 抽选范围",
                        f"{len(pool)} 个候选 · 命中第 {index} 号 · {elapsed:.2f}s",
                    ),
                ],
                session_id=session_id,
                plugin=self.plugin,
            )
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[主动消息] 打印模板智能抽选卡片失败喵: {e}")

    def _recent_template_names(self, session_id: str) -> list[str]:
        """读取最近实际发出的模板名称，供决策模型判重。"""
        payload = self.plugin.session_data.get(session_id) or {}
        records = payload.get(LAST_TEMPLATE_KEY) if isinstance(payload, dict) else None
        if not isinstance(records, list):
            return []
        names: list[str] = []
        for item in records:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            if name and name not in names:
                names.append(name)
            if len(names) >= RECENT_TEMPLATE_LIMIT:
                break
        return names

    def _build_history_text(self, ctx: Any) -> str:
        """优先用本轮平台流水消息行；缺失时退回到清洗后的对话历史。"""
        contexts = getattr(ctx, "contexts", None)
        temp_blocks = (
            contexts.merged(BlockKind.TEMP_REFERENCE) if contexts is not None else []
        )
        platform_lines = self._extract_platform_message_lines(temp_blocks)
        if platform_lines:
            return "\n".join(
                line[:HISTORY_LINE_MAX_CHARS] + "…"
                if len(line) > HISTORY_LINE_MAX_CHARS
                else line
                for line in platform_lines[-HISTORY_MAX_LINES:]
            )

        lines: list[str] = []
        history = getattr(ctx, "history", []) or []
        for record in history:
            if not isinstance(record, dict):
                continue
            role = str(record.get("role") or "").strip().lower()
            if role not in {"user", "assistant"}:
                continue
            text, short_time = self._clean_history_record(record.get("content"))
            if not text or text.startswith(MARKER_PREFIX) or text == BARE_MARKER:
                continue
            if len(text) > HISTORY_LINE_MAX_CHARS:
                text = text[:HISTORY_LINE_MAX_CHARS] + "…"
            speaker = "对方" if role == "user" else "我"
            label = f"{speaker}({short_time})" if short_time else speaker
            lines.append(f"{label}: {text}")
        return "\n".join(lines[-HISTORY_MAX_LINES:])

    @staticmethod
    def _extract_platform_message_lines(blocks: list[Any]) -> list[str]:
        """从平台流水参考块里只挑出编号消息行，丢弃外壳说明与结束标记。

        多行消息（如 GitHub Issue 正文）的非编号续行并回上一条消息末尾，
        避免按行截尾时把同一条消息切断或把「[真实平台聊天流水结束]」带进去。
        """
        messages: list[str] = []
        for block in blocks:
            content = getattr(block, "content", None)
            if not isinstance(content, str) or not content.strip():
                continue
            for raw_line in content.splitlines():
                line = " ".join(raw_line.split())
                if not line:
                    continue
                match = _PLATFORM_MSG_LINE_RE.match(line)
                if match:
                    messages.append(line)
                elif messages and not line.startswith(("[", "<")):
                    # 仅接正文续行；跳过流水说明列表（- xxx）与段落标题。
                    if not line.startswith("-"):
                        messages[-1] += f" {line}"
        return messages

    @staticmethod
    def _clean_history_record(content: Any) -> tuple[str, str]:
        """清洗单条历史记录：剥离 reminder/引用/发送时间外壳，返回 (正文, 简短日期)。"""
        chunks: list[str] = []
        if isinstance(content, list):
            raw_segments = content
        else:
            raw_segments = [content]

        for seg in raw_segments:
            seg_text = ""
            if isinstance(seg, dict):
                seg_text = str(seg.get("text") or seg.get("content") or "")
            elif isinstance(seg, str):
                seg_text = seg
            elif seg is not None and not isinstance(seg, (int, float)):
                seg_text = str(getattr(seg, "text", "") or "")
            if not seg_text:
                continue
            # 纯 <system_reminder> 的独立段整块丢弃。
            if _SYSTEM_REMINDER_RE.fullmatch(seg_text.strip()):
                continue
            cleaned = _SYSTEM_REMINDER_RE.sub("", seg_text)
            cleaned = _QUOTED_BLOCK_RE.sub(" [引用了一条消息] ", cleaned)
            if cleaned.strip():
                chunks.append(cleaned)

        text = " ".join(" ".join(" ".join(chunks).split()).split())
        short_time = ""
        match = _SEND_TIME_PREFIX_RE.match(text)
        if match:
            try:
                dt = datetime.strptime(
                    f"{match.group(1)} {match.group(2)}", "%Y-%m-%d %H:%M"
                )
                short_time = dt.strftime("%m-%d %H:%M")
            except ValueError:
                short_time = ""
            text = text[match.end() :].strip()
        return text, short_time


__all__ = ["SmartTemplateService"]
