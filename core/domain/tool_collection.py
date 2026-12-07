"""链式工具调用的收集结果。

代理发送工具不直接投递，只把消息组件与工具轨迹登记到这里；
循环结束后由 DELIVER 阶段统一走插件投递链，因此本模块保持
纯数据结构，不引用 AstrBot 的任何类型。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .llm_outcome import ToolCallRecord


@dataclass
class EmitCollector:
    """收集代理发送工具产出与整轮工具轨迹。"""

    components: list[Any] = field(default_factory=list)
    """代理工具收集到的消息组件，顺序即发送顺序。"""

    tool_calls: list[ToolCallRecord] = field(default_factory=list)
    """本次循环内发生的工具调用轨迹。"""

    emit_count: int = 0
    """代理工具被成功调用的次数。"""

    rounds: int = 0
    """实际执行的循环轮数。"""

    rejected_sessions: int = 0
    """因目标会话与当前会话不一致而被拒绝的次数。"""

    def append_components(self, items: list | None) -> int:
        """追加一批组件，返回实际收录的数量。"""
        accepted = 0
        for item in items or []:
            if item is None:
                continue
            self.components.append(item)
            accepted += 1
        if accepted:
            self.emit_count += 1
        return accepted

    def begin_call(self, name: str, arguments: Any) -> ToolCallRecord:
        """登记一次工具调用，返回可回填结果的记录对象。"""
        record = ToolCallRecord(name=name, arguments=arguments)
        self.tool_calls.append(record)
        return record

    def finish_call(self, record: ToolCallRecord | None, result: Any) -> None:
        """回填工具执行结果，记录缺失时静默跳过。

        这是回填结果的首选路径：调用方持有 begin_call 的返回值，
        即使同名工具并发调用也不会错配。
        """
        if record is not None:
            record.result = result

    def attach_result(self, name: str, result: Any) -> None:
        """按工具名回填最早一条尚未见结果的记录。

        仅在调用方拿不到 begin_call 返回值时使用；正常路径应走
        finish_call，否则同名工具并发调用会错配结果。
        """
        for record in self.tool_calls:
            if record.name == name and record.result is None:
                record.result = result
                return

    def reset_rounds(self) -> None:
        """清空轮数计数，供原地重试时重新计数。"""
        self.rounds = 0

    @property
    def has_content(self) -> bool:
        """是否收集到了可投递内容。"""
        return bool(self.components)


__all__ = ["EmitCollector"]
