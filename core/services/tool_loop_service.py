"""链式工具调用服务。

负责一次工具循环的用例编排：解析策略、装配工具集、解析模型候选、
执行循环并把产出收敛成 LlmOutcome。框架类型全部封在适配层内，
本服务只使用领域对象与适配层稳定接口。
"""

from __future__ import annotations

import asyncio
from typing import Any

from astrbot.api import logger

from ..adapters.astrbot_tool import (
    TOOL_LOOP_SUPPORTED,
    AgentRunResult,
    build_tool_set,
    finalize_tool_set,
    resolve_media_roots,
    resolve_overflow_dir,
    run_tool_loop,
)
from ..domain.llm_failure import FailureKind
from ..domain.llm_outcome import LlmOutcome
from ..domain.model_scene import ModelScene
from ..domain.schedule_band import (
    normalize_band,
    parse_band_tag,
    parse_band_tag_attempted,
    strip_band_from_chain,
)
from ..domain.tool_collection import EmitCollector
from ..domain.tool_markup_cleaner import clean_chain_components, clean_llm_text
from ..domain.tool_policy import MODE_OFF, ToolPolicy
from .model_router import ModelPolicy

# 硬超时在整轮预算之上再留的宽限，用于兜住适配层内部优雅中止本身卡住的情况。
BUDGET_HARD_TIMEOUT_GRACE_SECONDS = 60.0

# 空产出原地重试上限。调了工具却没 emit 通常是模型漏掉交付步骤，
# 重来一次远比整轮作废、等下一个调度周期便宜。
MAX_EMPTY_RETRIES = 1

# 模型路由不可用时的兜底失败策略（只用到请求超时一项）。
_DEFAULT_MODEL_POLICY = ModelPolicy()

# 哨兵：本轮内容被响应钩子抑制。调用方据此直接结束。
SUPPRESSED = object()


def _provider_id(provider: Any) -> str:
    """读取 Provider 的配置 id，读不到时返回空串。"""
    config = getattr(provider, "provider_config", None)
    if isinstance(config, dict):
        return str(config.get("id") or "")
    return ""


class ToolLoopService:
    """链式工具调用的用例编排。"""

    def __init__(self, plugin: Any) -> None:
        self.plugin = plugin

    # ------------------------------------------------------------------
    # 准入
    # ------------------------------------------------------------------
    def policy_for(self, session_config: Any) -> ToolPolicy:
        """读取本会话的工具策略。"""
        return ToolPolicy.from_session_config(session_config)

    def can_run(self, policy: ToolPolicy) -> tuple[bool, str]:
        """判断本轮是否具备执行工具循环的条件。"""
        if not TOOL_LOOP_SUPPORTED:
            return False, "framework_unsupported"
        if not policy.enabled:
            return False, "disabled"
        if policy.mode == MODE_OFF:
            return False, "mode_off"
        return True, "ok"

    # ------------------------------------------------------------------
    # 主流程
    # ------------------------------------------------------------------
    async def generate(
        self,
        *,
        session_id: str,
        session_config: dict,
        history_messages: list,
        system_prompt: str,
        final_user_prompt: str,
        extra_parts: list,
        event: Any = None,
        conversation: Any = None,
        trace: dict | None = None,
    ) -> LlmOutcome | None:
        """执行一次工具循环，成功时返回已收敛的 LlmOutcome。

        返回 None 表示本轮不具备执行条件或产出不可用；调用方据此
        回退到单轮生成，保持旧行为可用。
        """
        policy = self.policy_for(session_config)
        allowed, reason = self.can_run(policy)
        if not allowed:
            logger.debug(f"[主动消息] 工具循环未启用（{reason}），走单轮生成喵。")
            return None

        collector = EmitCollector()
        try:
            base_tools, tool_names = build_tool_set(self.plugin, policy, session_id)
            tool_set = finalize_tool_set(
                base_tools,
                collector,
                session_id,
                policy,
                allowed_roots=resolve_media_roots(self.plugin, event),
            )
        except Exception as e:  # noqa: BLE001 - 装配失败必须回退而非中止整轮
            logger.error(
                f"[主动消息] 工具集装配失败喵，回退单轮生成: {type(e).__name__}: {e}"
            )
            return None

        if base_tools is None and not policy.exposes_send_tool:
            logger.info("[主动消息] 无可用工具且未挂载代理发送工具，走单轮生成喵。")
            return None

        # 清洗历史
        history_messages = self.plugin.context_service.sanitize_history_content(
            history_messages or []
        )
        logger.info(
            f"[主动消息] 本轮工具循环启用喵：模式={policy.mode}，"
            f"工具={tool_names or '(无)'}，代理发送="
            f"{'是' if policy.exposes_send_tool else '否'}，"
            f"步数上限={policy.max_steps}。"
        )

        (
            primary,
            primary_candidate,
            fallbacks,
            failures,
        ) = await self._resolve_providers(session_id, session_config)
        if primary is None:
            logger.warning("[主动消息] 工具循环未找到可用模型，回退单轮生成喵。")
            self._fill_trace(trace, None, 0, failures, error="provider_missing")
            return None

        # 单次请求超时与同 provider 重试次数取自模型失败策略。
        model_policy = self._model_policy(session_config)

        attempt = 0
        while True:
            try:
                (
                    result,
                    timed_out,
                    planned_error,
                ) = await self._run_once(
                    plugin=self.plugin,
                    primary=primary,
                    fallbacks=fallbacks,
                    policy=policy,
                    collector=collector,
                    event=event,
                    session_id=session_id,
                    final_user_prompt=final_user_prompt,
                    history_messages=history_messages,
                    system_prompt=system_prompt,
                    extra_parts=extra_parts,
                    tool_set=tool_set,
                    primary_candidate=primary_candidate,
                    conversation=conversation,
                    request_timeout_seconds=model_policy.request_timeout_seconds,
                )
            except Exception as e:  # noqa: BLE001 - 计划外异常同样按已收集内容收敛
                logger.error(
                    f"[主动消息] 工具循环计划外失败喵: {type(e).__name__}: {e}"
                )
                self._fill_trace(
                    trace,
                    primary,
                    0,
                    failures,
                    candidate=primary_candidate,
                    error=f"{type(e).__name__}",
                )
                self._report(
                    policy,
                    collector,
                    success=collector.has_content,
                    failures=failures,
                )
                return self._finalize(
                    policy,
                    collector,
                    None,
                    failures,
                    primary_candidate,
                    timed_out=False,
                    expose_send_tool=policy.exposes_send_tool,
                )

            # 被 request_stop 中止的轮次：不投递合成提示；只收敛真正已收集的组件。
            if result is not None and result.aborted:
                logger.warning(
                    "[主动消息] 工具循环被中止，丢弃合成提示并按已收集内容收敛喵。"
                )
                outcome = self._finalize(
                    policy,
                    collector,
                    None,
                    failures,
                    primary_candidate,
                    timed_out=timed_out,
                    expose_send_tool=policy.exposes_send_tool,
                )
                if outcome is None:
                    self._fill_trace(
                        trace,
                        primary,
                        0,
                        failures,
                        candidate=primary_candidate,
                        error="aborted_without_output",
                    )
                    return None
                result = None
                break

            # 计划内错误（钩子终止 / 装配失败 / 预算耗尽）：只收敛已收集内容，
            # 不再重试整轮。注意空串表示“无错误”，必须显式判定非空。
            if planned_error:
                self._fill_trace(
                    trace,
                    primary,
                    0,
                    failures,
                    candidate=primary_candidate,
                    error=planned_error,
                )
                self._report(
                    policy,
                    collector,
                    success=collector.has_content,
                    failures=failures,
                )
                if planned_error == "event_stopped":
                    # 响应钩子已明确要求抑制本轮内容：既不投递也不回退生成。
                    logger.info("[主动消息] 本轮内容被钩子抑制，放弃投递喵。")
                    return SUPPRESSED
                return self._finalize(
                    policy,
                    collector,
                    None,
                    failures,
                    primary_candidate,
                    timed_out=timed_out,
                    expose_send_tool=policy.exposes_send_tool,
                )

            outcome = self._finalize(
                policy,
                collector,
                result,
                failures,
                primary_candidate,
                timed_out=timed_out,
                expose_send_tool=policy.exposes_send_tool,
            )
            if outcome is not None:
                break

            # 空产出：既没 emit 也没有可用正文。原地重试一次再回落单轮生成。
            # 预算耗尽或硬超时的轮次不再重试。
            if timed_out or (result is not None and result.budget_exceeded):
                logger.warning(
                    "[主动消息] 工具循环因预算耗尽空产出，跳过重试直接回退喵。"
                )
                self._fill_trace(
                    trace,
                    primary,
                    0,
                    failures,
                    candidate=primary_candidate,
                    error="budget_exhausted",
                )
                return None

            if attempt >= MAX_EMPTY_RETRIES:
                logger.warning(
                    "[主动消息] 工具循环重试后仍无任何可投递产出喵，回退单轮生成。"
                )
                self._fill_trace(
                    trace,
                    primary,
                    0,
                    failures,
                    candidate=primary_candidate,
                    error="empty_output",
                )
                return None

            attempt += 1
            logger.warning(
                f"[主动消息] 工具循环未产生可投递内容，第 {attempt} 次原地重试喵。"
            )
            # 重试前清空上一轮的轨迹与轮数，避免重复计入遥测与归档。
            collector.reset_rounds()
            collector.tool_calls.clear()
            collector.components.clear()
            collector.emit_count = 0

        logger.info(
            f"[主动消息] 工具循环结束喵：轮内工具调用 {len(collector.tool_calls)} 次，"
            f"代理发送 {collector.emit_count} 次，收集组件 {len(collector.components)} 个。"
        )
        # Runner 内部回退会替换实际 Provider，必须按它回报，否则存档记成失败的模型。
        effective_provider = (result.effective_provider if result else None) or primary
        fallback_index = self._fallback_index(effective_provider, primary, fallbacks)
        # 归档里记录真正发给模型的提示词，而不是阶段层的原始提示词。
        if outcome is not None:
            outcome.final_user_prompt = (
                getattr(result, "actual_prompt", "") if result else ""
            ) or final_user_prompt
        self._fill_trace(
            trace,
            effective_provider,
            fallback_index,
            failures,
            candidate=primary_candidate,
            error=result.error_text if result else "",
        )
        self._report(
            policy,
            collector,
            success=collector.has_content or bool(outcome.text),
            failures=failures,
            fallback_index=fallback_index,
        )
        return outcome

    def _model_policy(self, session_config: dict) -> Any:
        """读取场景的模型失败策略；取不到时回落到默认值。"""
        try:
            router = getattr(self.plugin.llm_service, "model_router", None)
            if router is None:
                return _DEFAULT_MODEL_POLICY
            return router.get_policy(session_config)
        except Exception:  # noqa: BLE001 - 策略读取失败不应阻断整轮
            return _DEFAULT_MODEL_POLICY

    async def _run_once(
        self,
        *,
        plugin: Any,
        primary: Any,
        fallbacks: list,
        policy: ToolPolicy,
        collector: EmitCollector,
        event: Any,
        session_id: str,
        final_user_prompt: str,
        history_messages: list,
        system_prompt: str,
        extra_parts: list,
        tool_set: Any,
        primary_candidate: Any,
        conversation: Any,
        request_timeout_seconds: float | None = None,
    ) -> tuple[AgentRunResult | None, bool, str]:
        """执行一次循环，返回 (结果, 是否超时, 计划内错误标记)。"""
        hard_timeout = policy.total_budget_seconds + BUDGET_HARD_TIMEOUT_GRACE_SECONDS
        try:
            result = await asyncio.wait_for(
                run_tool_loop(
                    plugin=plugin,
                    provider=primary,
                    event=event,
                    session_id=session_id,
                    prompt=final_user_prompt,
                    contexts=history_messages,
                    system_prompt=system_prompt,
                    extra_parts=extra_parts,
                    tool_set=tool_set,
                    collector=collector,
                    policy=policy,
                    fallback_providers=fallbacks,
                    model=primary_candidate.model or None,
                    conversation=conversation,
                    overflow_dir=resolve_overflow_dir(),
                    # 预算交由适配层在每次 yield 后检查并优雅中止，
                    # 这里只保留一个兜底硬超时，防止内部收尾本身卡死。
                    total_budget_seconds=policy.total_budget_seconds,
                    request_timeout_seconds=request_timeout_seconds,
                ),
                timeout=hard_timeout,
            )
        except asyncio.TimeoutError:
            logger.warning(
                f"[主动消息] 工具循环超过 {hard_timeout:.0f} 秒硬超时，"
                "按已收集内容收敛喵。"
            )
            return None, True, ""

        if result.event_stopped:
            logger.info("[主动消息] 工具循环被 LLM 事件钩子终止，本轮放弃投递喵。")
            return None, False, "event_stopped"
        if (
            result.error_text
            and not result.is_error_response
            and not collector.has_content
        ):
            # 装配阶段的框架错误（如 event_unavailable）直接交上层归因。
            return None, False, result.error_text
        return result, bool(result.budget_exceeded), ""

    # ------------------------------------------------------------------
    # 遥测
    # ------------------------------------------------------------------
    def _report(
        self,
        policy: ToolPolicy,
        collector: EmitCollector,
        *,
        success: bool,
        failures: list[dict],
        fallback_index: int = 0,
    ) -> None:
        """上报一次工具循环结果。

        只上报结构性指标，不上报工具名与正文：两者都可能含业务含义。
        """
        plugin = self.plugin
        if not (plugin.telemetry and plugin.telemetry.enabled):
            return
        plugin._track_task(
            asyncio.create_task(
                plugin.telemetry.track_feature(
                    "llm_tool_loop_result",
                    {
                        "success": success,
                        "mode": policy.mode,
                        "max_steps": policy.max_steps,
                        "rounds": collector.rounds,
                        "tool_call_count": len(collector.tool_calls),
                        "emit_count": collector.emit_count,
                        "component_count": len(collector.components),
                        "rejected_sessions": collector.rejected_sessions,
                        "failed_before": len(failures),
                        "fallback_index": fallback_index,
                    },
                )
            )
        )

    @staticmethod
    def _fallback_index(effective: Any, primary: Any, fallbacks: list) -> int:
        """按实际生效 Provider 推算它在回退链中的下标。"""
        if effective is None or effective is primary:
            return 0
        for provider, candidate in fallbacks or []:
            if provider is effective:
                return max(int(getattr(candidate, "index", 0) or 0), 0)
            # 部分实现会重新实例化同 id 的 Provider，按 id 兜底比对。
            if _provider_id(provider) and _provider_id(provider) == _provider_id(
                effective
            ):
                return max(int(getattr(candidate, "index", 0) or 0), 0)
        return 0

    # ------------------------------------------------------------------
    # 模型候选
    # ------------------------------------------------------------------
    async def _resolve_providers(
        self, session_id: str, session_config: dict
    ) -> tuple[Any | None, Any | None, list, list[dict]]:
        """解析主 Provider、主候选与回退 Provider 列表。

        回退交给 Runner 内部处理，避免外层循环与轮内重试相互叠加。
        返回主候选是为了让调用方拿到候选上声明的 model 覆盖值。
        """
        router = getattr(self.plugin.llm_service, "model_router", None)
        if router is None:
            return None, None, [], []

        failures: list[dict] = []
        loaded: list[tuple[Any, Any]] = []
        for candidate in router.resolve_chain(
            ModelScene.PROACTIVE, session_config, session_id=session_id
        ):
            provider = await router.load_provider(candidate, session_id=session_id)
            if provider is None:
                failures.append(
                    {
                        "index": candidate.index,
                        "source": candidate.source,
                        "kind": FailureKind.PROVIDER_MISSING,
                    }
                )
                continue
            loaded.append((provider, candidate))

        if not loaded:
            return None, None, [], failures

        primary, primary_candidate = loaded[0]
        # 回退链保留候选本体
        # 同一 Provider 换模型的回退也不能丢，按 (provider_id, model) 去重。
        fallbacks: list = []
        seen_keys: set[tuple[str, str]] = {
            (_provider_id(primary), str(getattr(primary_candidate, "model", "") or ""))
        }
        for provider, candidate in loaded[1:]:
            key = (_provider_id(provider), str(getattr(candidate, "model", "") or ""))
            if key in seen_keys:
                continue
            seen_keys.add(key)
            fallbacks.append((provider, candidate))
        return primary, primary_candidate, fallbacks, failures

    # ------------------------------------------------------------------
    # 结果收敛
    # ------------------------------------------------------------------
    def _finalize(
        self,
        policy: ToolPolicy,
        collector: EmitCollector,
        result: AgentRunResult | None,
        failures: list[dict],
        candidate: Any,
        *,
        timed_out: bool,
        expose_send_tool: bool = True,
    ) -> LlmOutcome | None:
        """把循环产出收敛为 LlmOutcome。

        代理发送工具收集到内容时以收集结果为准：模型在工具之外输出的
        文本只是过程说明，不应再重复投递一遍。错误轮次的文本是框架给出的
        错误说明（如 "All chat models failed: ..."），绝不能当作正文投递。
        """
        # 错误响应没有任何可投递语义，连正文都不能用。
        text = (
            ""
            if (result is not None and result.is_error_response)
            else (result.completion_text if result else "")
        )

        band = ""
        band_source = ""
        band_attempted = parse_band_tag_attempted(text)
        if collector.has_content:
            # 收集到的组件要在进入投递链前清洗一次。
            chain = clean_chain_components(
                list(collector.components), extract_payload=True
            )
            body_text = ""
            # 调度标签可能落在组件文本里，必须在判定「是否为空」之前剥离：
            # 一个只含标签的组件剥离后会变空，不剥就会被当成有效内容发出去。
            if not band_attempted:
                band_attempted = any(
                    parse_band_tag_attempted(str(getattr(comp, "text", "") or ""))
                    for comp in chain
                )
            chain, band = strip_band_from_chain(chain)
            if band:
                band_source = "text_tag"
            # 交付走代理工具时，模型仍可能把标签写在 completion_text 末尾。
            # 正文不参与投递，但标签必须采纳，否则工具模式永远拿不到档位。
            if not band:
                _, text_band = parse_band_tag(text)
                if text_band:
                    band = text_band
                    band_source = "text_tag"
            if not chain:
                logger.warning("[主动消息] 收集到的组件清洗后为空喵。")
                return None
        elif text and expose_send_tool:
            # 未挂载代理发送工具时，不能当作投递内容。
            cleaned = clean_llm_text(text, extract_payload=True)
            cleaned, band = parse_band_tag(cleaned)
            if band:
                band_source = "text_tag"
            if not cleaned:
                logger.warning("[主动消息] 工具循环正文清洗后为空喵。")
                return None
            chain = []
            body_text = cleaned
        else:
            # 既无收集内容也无可用正文：整轮空产出，交由上层重试或重调度。
            logger.warning(
                "[主动消息] 工具循环无任何可投递产出喵"
                + ("（已超预算）" if timed_out else "")
                + "。"
            )
            return None

        # 文本通道没取到档位时才回落到工具调用轨迹。
        # 当前未挂载名为 schedule_next 的工具，这条路径仅作为未来兼容点保留。
        if not band:
            band = self._band_from_tool_calls(collector)
            if band:
                band_source = "tool_call"
        return LlmOutcome(
            text=body_text,
            chain=chain,
            response=result.final_response if result else None,
            final_user_prompt="",
            tool_calls=list(collector.tool_calls) if policy.archive_tool_trace else [],
            from_tool_loop=True,
            tool_rounds=collector.rounds,
            model=str(getattr(candidate, "model", "") or "") if candidate else "",
            fallback_index=max(int(getattr(candidate, "index", 0) or 0), 0),
            failures=list(failures),
            next_band=band,
            band_source=band_source,
            band_attempted=band_attempted,
        )

    @staticmethod
    def _band_from_tool_calls(collector: Any) -> str:
        """从工具调用轨迹里读取模型选定的档位。

        工具调用的参数形态随 Provider 而异（dict / JSON 字符串），
        逐个探测，取第一个能解析出合法档位的值。
        """
        import json

        for record in getattr(collector, "tool_calls", None) or []:
            if str(getattr(record, "name", "") or "") != "schedule_next":
                continue
            args = getattr(record, "arguments", None)
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except (TypeError, ValueError):
                    continue
            if not isinstance(args, dict):
                continue
            band = normalize_band(args.get("band") or args.get("next_band"))
            if band:
                return band
        return ""

    @staticmethod
    def _fill_trace(
        trace: dict | None,
        provider: Any,
        fallback_index: int,
        failures: list[dict],
        *,
        candidate: Any = None,
        error: str = "",
    ) -> None:
        """把本轮调用结论写回调用方持有的 trace。"""
        if trace is None:
            return
        trace["scene"] = ModelScene.PROACTIVE
        trace["failures"] = list(failures)
        trace["fallback_index"] = fallback_index
        if provider is not None:
            trace["provider_id"] = _provider_id(provider)
            trace["provider_type"] = type(provider).__name__
        trace["model"] = str(getattr(candidate, "model", "") or "") if candidate else ""
        if error:
            trace["error"] = error


__all__ = ["SUPPRESSED", "ToolLoopService"]
