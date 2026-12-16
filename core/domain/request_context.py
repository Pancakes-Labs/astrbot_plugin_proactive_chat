"""主动消息执行上下文（贯穿整条流水线）。

这是流水线的唯一可变载体：Stage 从它读取输入、写入产物。
所有阶段产物均以强类型模型承载，禁止再用 dict 传递（旧 ctx.extra 已废弃）。
"""

from __future__ import annotations

import time
from contextlib import ExitStack
from dataclasses import dataclass, field
from typing import Any

from .context_block import BlockKind, ContextBlock, ContextBundle
from .delivery_report import DeliveryReport
from .domain_enums import TriggerSource
from .llm_outcome import LlmOutcome
from .persona_resolution import PersonaResolution
from .prompt_block import PromptBundle
from .session_config import SessionConfig
from .session_key import SessionKey


@dataclass
class ProactiveContext:
    """一次主动消息执行的上下文。"""

    # --- 身份 ---
    session_id: str = ""
    session: SessionKey = None  # type: ignore[assignment]
    trigger: TriggerSource = TriggerSource.SCHEDULE

    # --- 配置与运行态 ---
    config: SessionConfig | None = None
    conversation_id: str = ""
    # 平台对话对象，供 LLM 请求装配使用（不属于可持久化上下文块）。
    conversation: Any = None
    unanswered_count: int = 0
    started_at: float = field(default_factory=time.time)
    # 本次生效人格的解析结论（供后续阶段复用，避免重复解析）。
    persona: PersonaResolution | None = None

    # --- 各阶段产物 ---
    contexts: ContextBundle = field(default_factory=ContextBundle)
    prompts: PromptBundle = field(default_factory=PromptBundle)
    outcome: LlmOutcome | None = None
    delivery: DeliveryReport | None = None

    # --- 事件与追踪 ---
    event: Any = None
    event_scope: ExitStack | None = field(
        default=None, init=False, repr=False, compare=False
    )
    # 任务开始时的状态快照（用于生成期间新消息检测）
    start_state: dict[str, Any] = field(default_factory=dict)
    trace: list[str] = field(default_factory=list)
    abort_reason: str = ""

    # ------------------------------------------------------------------
    def mark(self, name: str) -> None:
        """记录已执行的 Stage 名称。"""
        self.trace.append(name)

    def abort(self, reason: str) -> None:
        """标记本次执行放弃并记录原因。"""
        self.abort_reason = reason

    @property
    def aborted(self) -> bool:
        return bool(self.abort_reason)

    # ------------------------------------------------------------------
    # 上下文块读写（替代旧 ctx.extra 的 history / system_prompt / platform_context）
    # ------------------------------------------------------------------
    def add_context(self, block: ContextBlock) -> None:
        """追加一个上下文块。"""
        self.contexts.add(block)

    def context_block(self, kind: BlockKind) -> ContextBlock | None:
        """返回指定类型的首个上下文块，不存在时返回 None。

        注意：同一类型可能有多个来源产出（例如两个临时参考），
        需要全部内容时请用 merged_contexts / 下方的类型属性。
        """
        blocks = self.contexts.merged(kind)
        return blocks[0] if blocks else None

    def merged_contexts(self, kind: BlockKind) -> list[ContextBlock]:
        """返回指定类型的全部上下文块（按来源稳定排序）。"""
        return self.contexts.merged(kind)

    @property
    def history(self) -> list:
        """稳定对话历史消息列表。

        平台流水模式下若流水可用，真实历史不参与注入（避免同一语境注入两遍），
        但人格卡自带的预设对话仍必须保留：它属于人格语气染色，不是对话历史。
        预设对话在 CONTEXT 阶段被前置进本块，条数记录在 metadata.begin_dialogs。
        """
        block = self.context_block(BlockKind.STABLE_HISTORY)
        if block is None or not isinstance(block.content, list):
            return []
        if self.contexts.include_history:
            return block.content
        try:
            begin_count = int(block.metadata.get("begin_dialogs", 0) or 0)
        except Exception:
            begin_count = 0
        return block.content[:begin_count]

    @property
    def system_prompt(self) -> str:
        """系统提示词（人格设定）。"""
        block = self.context_block(BlockKind.SYSTEM_PROMPT)
        if block is not None and isinstance(block.content, str):
            return block.content
        return ""

    @property
    def platform_context(self) -> str:
        """平台流水等临时参考文本（多来源时按来源顺序拼接）。"""
        return self.contexts.joined_text(BlockKind.TEMP_REFERENCE)

    @property
    def runtime_facts(self) -> dict[str, Any]:
        """运行时事实字典（时间/未回复次数/会话类型等）。"""
        block = self.context_block(BlockKind.RUNTIME_FACT)
        if block is not None and isinstance(block.content, dict):
            return block.content
        return {}

    # ------------------------------------------------------------------
    # 生成结果便捷访问
    # ------------------------------------------------------------------
    @property
    def response_text(self) -> str:
        """LLM 生成的纯文本。"""
        return self.outcome.text if self.outcome else ""

    @property
    def response_chain(self) -> list:
        """LLM 生成的消息链组件。"""
        return self.outcome.chain if self.outcome else []
