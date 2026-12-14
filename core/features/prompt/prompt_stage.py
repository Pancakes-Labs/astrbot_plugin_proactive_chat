"""PROMPT 阶段默认功能：拼装本轮提示词与运行时附加内容。

提示词按固定顺序组装：

    [系统任务] -> [会话场景] -> [你在参考什么] -> [用户模板]
        -> [输出风格] -> [安全约束]

可编辑性分层：
- 系统任务与场景说明：代码内置，不可配置（确立身份与当前处境）。
- 用户模板：配置可编辑（决定「说什么」），按权重从候选池里挑一条。
- 输出风格：output_format 选「自定义」时用用户正文替换内置风格约束；
  选「插件默认」时使用内置文案。安全约束永远追加在最后，不受影响。

占位符在这里统一走能力感知消解：不可用的占位符按规格降级，
不会让模型看到 {{platform_history_lines}} 这类字面量。
"""

from __future__ import annotations

import random
import time
from datetime import datetime
from typing import Any

from astrbot.api import logger

from ....utils.time_utils import format_current_time, format_relative_age
from ...adapters.astrbot_tool import TOOL_LOOP_SUPPORTED
from ...domain.context_block import BlockKind
from ...domain.domain_enums import HookPoint, StageResult
from ...domain.prompt_block import PromptBlock
from ...domain.prompt_contract import (
    ROLE_SCENE,
    ROLE_TASK,
    build_instruction_text,
    build_prompt_layers,
)
from ...domain.prompt_placeholders import (
    PLACEHOLDER_CONVERSATION_TYPE,
    PLACEHOLDER_CURRENT_TIME,
    PLACEHOLDER_LAST_BAND_LABEL,
    PLACEHOLDER_PLATFORM_HISTORY_LAST_TIME,
    PLACEHOLDER_SILENCE_DURATION,
    PLACEHOLDER_UNANSWERED_COUNT,
    build_capabilities,
    conversation_type_label,
    resolve_placeholders,
)
from ...domain.prompt_templates import (
    OUTPUT_FORMAT_CUSTOM,
    get_output_format,
    resolve_active_template,
    session_type_of,
)
from ...domain.schedule_band import (
    STRATEGY_BAND,
    band_label,
    resolve_strategy,
)
from ...domain.tool_policy import ToolPolicy
from ...pipeline.stage_protocol import BaseStage


class PromptStage(BaseStage):
    """提示词拼装阶段。"""

    name = "prompt_stage"
    hook = HookPoint.PROMPT
    priority = 10

    def __init__(self, orchestrator: Any) -> None:
        self.orchestrator = orchestrator

    async def handle(self, ctx) -> StageResult:
        """产出 ctx.prompts（契约 + 场景 + 用户模板 + 运行时附加块）。"""
        plugin = self.orchestrator.plugin
        session_config = plugin.config_service.get_session_config(ctx.session_id) or {}
        session_type = session_type_of(session_config)
        context_settings = session_config.get("context_settings") or {}
        source_mode = str(context_settings.get("source_mode") or "")
        platform_history_count = self._platform_history_count(ctx)
        # 按上下文阶段实际启用的来源推导能力与场景说明。
        source_names = self._source_names(ctx)

        # 运行时事实由 CONTEXT 阶段的 RUNTIME_FACT 来源产出；
        # 缺失时才回落到 ctx 上的同名字段，两条路径取值同源。
        facts = getattr(ctx, "runtime_facts", {}) or {}
        if facts.get("session_type"):
            session_type = str(facts["session_type"])
        unanswered_count = int(facts.get("unanswered_count", ctx.unanswered_count) or 0)

        # 智能调度策略下模型要自报下次档位，需要相对时间与历史档位作为依据。
        # 群聊的排期由沉默计时器驱动，档位结果不会被消费，协议只在私聊启用。
        schedule_conf = session_config.get("schedule_settings") or {}
        schedule_protocol = (
            resolve_strategy(schedule_conf) == STRATEGY_BAND
            and session_type == "friend"
        )
        last_band = str(facts.get("last_band") or "")

        capabilities = build_capabilities(
            session_type=session_type,
            source_mode=source_mode,
            platform_history_count=platform_history_count,
            conversation_history_count=self._conversation_history_count(ctx),
            source_names=source_names,
            last_band_available=bool(last_band),
        )
        values = {
            PLACEHOLDER_CURRENT_TIME: format_current_time(plugin.timezone),
            PLACEHOLDER_UNANSWERED_COUNT: str(unanswered_count),
            PLACEHOLDER_CONVERSATION_TYPE: conversation_type_label(session_type),
        }
        # 这两个占位符的取值与调度策略无关：只要模板里出现就必须给值。
        silence_seconds = facts.get("silence_seconds", -1)
        if isinstance(silence_seconds, (int, float)) and silence_seconds >= 0:
            # 先把上次发言时刻还原成 datetime 再交给它做差值展示。
            values[PLACEHOLDER_SILENCE_DURATION] = format_relative_age(
                datetime.fromtimestamp(
                    time.time() - float(silence_seconds), plugin.timezone
                ),
                plugin.timezone,
            )
        else:
            values[PLACEHOLDER_SILENCE_DURATION] = "未知"
        if last_band:
            values[PLACEHOLDER_LAST_BAND_LABEL] = band_label(last_band)
        # 流水正文由 CONTEXT 阶段单独注入，这里必须给出流水时间占位符的取值：
        # 能力判定为「可用但无值」时解析器会保留字面量，模型会直接读到标记。
        if platform_history_count > 0:
            values[PLACEHOLDER_PLATFORM_HISTORY_LAST_TIME] = (
                self._platform_history_last_time(ctx) or "未知"
            )

        # ---- 用户层：主动消息正文 + 输出格式预设 ----
        # 优先消费排期阶段抽好的预选，命中失败时才现场重抽。
        main_template, from_preset = self._resolve_template(
            ctx, session_config, session_type
        )
        if main_template:
            logger.info(
                f"[主动消息] 本轮实际使用提示词模板："
                f"{main_template.get('name') or '(未命名)'}"
                f"（权重为 {main_template.get('weight')}，"
                f"来源为{'预选' if from_preset else '现场抽取'}）喵。"
            )
            ctx.trace.append(
                f"prompt_template:{main_template.get('id') or '-'}:"
                f"{'preset' if from_preset else 'resample'}"
            )
        else:
            logger.warning(
                "[主动消息] 没有可用的提示词模板，本轮将只使用内置场景层与约束层喵。"
            )
        # 只有模式为「自定义」时才采用用户正文，否则切回插件默认后
        # 残留的自定义内容会继续生效，违反该字段的配置契约。
        format_mode, custom_style = get_output_format(session_config)
        if format_mode != OUTPUT_FORMAT_CUSTOM:
            custom_style = ""

        # 工具条款与运行时一致：只有工具循环确实会挂载代理发送工具时才插入契约。
        tool_enabled = ToolPolicy.from_session_config(session_config).contract_enabled(
            TOOL_LOOP_SUPPORTED
        )

        ctx.prompts.remove_by_source(self.name)
        ctx.prompts.remove_extras_by_source(self.name)

        # ---- 前置契约 ----
        head_layers, tail_layers = build_prompt_layers(
            session_type,
            source_mode,
            custom_style=custom_style,
            tool_enabled=tool_enabled,
            source_names=source_names,
            schedule_protocol=schedule_protocol,
        )
        self._append_layers(ctx, head_layers)

        # 场景层夹在前置契约之后：它在 tail 的最前面。
        scene_layers = [
            item for item in tail_layers if item.get("source", "").endswith(":scene")
        ]
        self._append_layers(ctx, scene_layers)

        # ---- 输出风格（用户模板之前）----
        # 先把规矩立住，模板才不烧心。
        style_layers = [
            item for item in tail_layers if item.get("source", "").endswith(":style")
        ]
        self._append_layers(ctx, style_layers)

        # ---- 工具使用（用户模板之前）----
        # 紧邻模板，让"必须用工具交付"这条规则贴近生成点。
        tool_layers = [
            item for item in tail_layers if item.get("source", "").endswith(":tool")
        ]
        self._append_layers(ctx, tool_layers)

        # ---- 用户模板（[最终指令]）----
        raw_template_text = self._append_template(
            ctx, main_template, values, capabilities
        )

        # ---- 调度协议（用户模板之后、安全约束之前）----
        # 约束的是交卷格式，必须紧跟模板，否则模型会把它读成场景说明的一部分。
        schedule_layers = [
            item for item in tail_layers if item.get("source", "").endswith(":schedule")
        ]
        self._append_layers(ctx, schedule_layers)

        # ---- 安全约束（永远最后）----
        safety_layers = [
            item for item in tail_layers if item.get("source", "").endswith(":safety")
        ]
        self._append_layers(ctx, safety_layers)

        # 动态块去重必须依据「未渲染的原始模板」：渲染后的文本里占位符
        # 已被替换成实际值，再拿去检查会永远判定为“未包含”，造成重复注入。
        extra_parts = plugin.llm_service.build_extra_content_parts(
            platform_context=ctx.platform_context,
            prompt_template=raw_template_text,
            unanswered_count=unanswered_count,
            session_config=session_config,
            temp_references=self._temp_references(ctx),
        )
        for part in extra_parts:
            ctx.prompts.add_extra(part, source=self.name)

        return StageResult.CONTINUE

    def _resolve_template(
        self,
        ctx,
        session_config: dict[str, Any],
        session_type: str,
    ) -> tuple[dict[str, Any], bool]:
        """取本轮使用的用户模板，返回 (模板, 是否来自预选)。

        预选只提供 id，正文与占位符仍由本阶段处理，因此提前预选不影响
        时间、未回复次数这类生成时刻取值。
        """
        preset_service = getattr(
            self.orchestrator.plugin, "prompt_preset_service", None
        )
        if preset_service is not None:
            try:
                template, from_preset = preset_service.consume_for_generation(
                    ctx.session_id
                )
            except Exception as e:  # noqa: BLE001 - 预选异常不应中断生成
                logger.warning(f"[主动消息] 读取提示词预选失败，改为现场抽取喵: {e}")
                template, from_preset = None, False
            if template is not None:
                return template, from_preset

        # 没有预选（手动触发、预选缺失或服务不可用）：现场按权重抽一次。
        # 回避参数与排期路径保持一致。
        rng = random.Random()
        avoid = self._avoid_fingerprints(ctx.session_id, session_config, preset_service)
        template = (
            resolve_active_template(
                session_config,
                session_type=session_type,
                rng=rng,
                avoid=avoid,
            )
            or {}
        )
        return template, False

    @staticmethod
    def _avoid_fingerprints(
        session_id: str,
        session_config: dict[str, Any],
        preset_service: Any,
    ) -> list[str]:
        """取本轮需要回避的模板指纹；服务缺失或配置关闭时返回空列表。"""
        if preset_service is None:
            return []
        try:
            return preset_service.avoid_for_session(session_id, session_config)
        except Exception as e:  # noqa: BLE001 - 回避失败不应中断生成
            logger.warning(f"[主动消息] 读取提示词回避记录失败，本轮不回避喵: {e}")
            return []

    def _append_template(
        self,
        ctx,
        template: dict[str, Any],
        values: dict[str, str],
        capabilities: dict[str, bool],
    ) -> str:
        """渲染并追加一条用户模板；返回原始模板正文（供动态块去重）。"""
        raw_text = str(template.get("text") or "")
        if not raw_text.strip():
            return ""
        rendered = resolve_placeholders(
            raw_text, values=values, capabilities=capabilities
        )
        if not rendered:
            return raw_text
        # 统一套上 [最终指令] 标题，避免裸文本被读成上一段场景说明的延续。
        rendered = build_instruction_text(rendered)
        ctx.prompts.add(
            PromptBlock(
                text=rendered,
                # 用户模板就是主动消息本体，展示层用「主动消息」而非场景说明。
                role=ROLE_TASK,
                source=self.name,
                metadata={
                    "template_id": template.get("id", ""),
                    "template_name": template.get("name", ""),
                    # 原始模板留档：运行时附加块仍需按未替换文本判断占位符。
                    "raw_text": raw_text,
                    # 记录这条模板实际消费了哪些占位符，供动态块去重。
                    "consumed_placeholders": [key for key in values if key in raw_text],
                    "layer": "user",
                },
            )
        )
        return raw_text

    def _append_layers(self, ctx, layers: list[dict[str, Any]]) -> None:
        """追加契约/场景层；内容为内置常量，不做占位符渲染。"""
        for layer in layers:
            text = str(layer.get("text") or "")
            if not text.strip():
                continue
            ctx.prompts.add(
                PromptBlock(
                    text=text,
                    role=str(layer.get("role") or ROLE_SCENE),
                    source=str(layer.get("source") or "prompt_contract"),
                    metadata=dict(layer.get("metadata") or {}),
                )
            )

    @staticmethod
    def _source_names(ctx) -> list[str]:
        """上下文阶段实际启用的来源名，供场景说明与能力判定使用。"""
        return list(getattr(getattr(ctx, "contexts", None), "sources_meta", {}) or {})

    @staticmethod
    def _temp_references(ctx) -> list[str]:
        """本次装配出的全部临时参考文本，按来源顺序排列。

        必须走 contexts.merged 而不是单个 platform_context：
        多个临时来源时后者只反映拼接结果，无法区分来源边界。
        """
        contexts = getattr(ctx, "contexts", None)
        if contexts is None:
            return []
        return [
            block.content
            for block in contexts.merged(BlockKind.TEMP_REFERENCE)
            if isinstance(block.content, str) and block.content.strip()
        ]

    @staticmethod
    def _conversation_history_count(ctx) -> int:
        """真实对话历史条数：扣除人格预设对话占用的条数。"""
        total = len(getattr(ctx, "history", []) or [])
        persona = getattr(ctx, "persona", None)
        begin_count = getattr(persona, "begin_dialog_count", 0) if persona else 0
        try:
            begin_count = int(begin_count or 0)
        except Exception:
            begin_count = 0
        return max(total - begin_count, 0)

    @staticmethod
    def _platform_history_count(ctx) -> int:
        """平台流水实际可用条数：由 CONTEXT 阶段写入的实际注入条数为准。"""
        value = getattr(ctx, "platform_history_injected_count", None)
        if isinstance(value, int):
            return value
        # 兼容：部分链路只提供拼好的文本，此时按是否非空粗略判定。
        return 1 if str(getattr(ctx, "platform_context", "") or "").strip() else 0

    @staticmethod
    def _platform_history_last_time(ctx) -> str:
        """读平台流水最后一条的时间标签；CONTEXT 阶段未提供时返回空串。"""
        for attr in (
            "platform_history_last_time",
            "platform_history_last_time_label",
        ):
            value = getattr(ctx, attr, None)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return ""


class PromptFeature:
    """PROMPT 阶段功能（分层提示词拼装）。"""

    name = "prompt_feature"

    def __init__(self, orchestrator: Any) -> None:
        self.orchestrator = orchestrator

    def register(self, registry) -> None:
        registry.add_stage(
            hook=HookPoint.PROMPT, stage=PromptStage(self.orchestrator), priority=10
        )
