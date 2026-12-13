"""LLM 生成结果数据模型。

统一承载文本、消息链、工具调用轨迹等，供 DELIVER/RECORD 阶段使用。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class ToolCallRecord:
    """单次工具调用记录（为链式工具调用预留）。"""

    name: str = ""
    arguments: Any = None
    result: Any = None


@dataclass
class LlmOutcome:
    """一次 LLM 调用的产出。"""

    text: str = ""
    # 原始响应对象（LLMResponse），供后置钩子改写与存档校验使用。
    response: Any = None
    # 消息链组件（文本 + 媒体的完整载体）。
    chain: list = field(default_factory=list)
    # 媒体摘要与计数，由 DELIVER 阶段按投递计划回填，
    # 供 RECORD 阶段在无文本轮次写入对话历史。
    media_summary: str = ""
    media_counts: dict[str, int] = field(default_factory=dict)
    # 本轮实际使用的用户提示词（钩子处理后的最终形态）。
    final_user_prompt: str = ""
    # 工具调用轨迹（由链式工具调用产出，未开启时为空）。
    tool_calls: list[ToolCallRecord] = field(default_factory=list)
    # 本轮模型自报的下次调度档位，空串表示没有可用档位，排期时回退到随机策略。
    next_band: str = ""
    # 档位来源：text_tag（正文标签解析）/ tool_call（工具调用）/ empty。
    # 仅用于日志与排障，不参与排期决策。
    band_source: str = ""
    # 模型是否尝试输出过调度标签（含格式不合法或被打断的残片）。
    # 用于统计协议遵循率：未遵守时显式告警。
    band_attempted: bool = False
    # 是否由链式工具调用产出。下游据此关闭 DSML 载荷还原：
    # 工具产出的正文已经是干净文本，再还原会与真实发送内容重复。
    from_tool_loop: bool = False
    # 工具循环实际执行轮数；单轮生成时为 0。
    tool_rounds: int = 0
    # 本轮实际调用成功的 Provider 标识（由调用链回填，非二次查询）。
    provider_id: str = ""
    # 本轮实际使用的模型名；走 Provider 默认模型时为空。
    model: str = ""
    # 成功候选在回退链中的下标；0 表示首个候选即成功。
    fallback_index: int = 0
    # 本次调用途中被放弃的候选与失败原因，供遥测与排障使用。
    failures: list[dict] = field(default_factory=list)

    @property
    def has_content(self) -> bool:
        return bool(self.text) or bool(self.chain)
