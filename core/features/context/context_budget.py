"""上下文总量预算兜底。

只做一件事：当可裁剪的正文总量超过上限时，从最不重要的开始裁。
裁剪优先级固定为 RUNTIME_FACT < TEMP_REFERENCE，历史与人格永不裁剪。

预算只统计可裁剪块（运行时事实与临时参考），历史与人格即使很长也不占用
这份额度；否则一份长人格就能把平台流水挤掉，等于用不可裁内容去惩罚可裁内容。
保护内容自身超限时只告警，不裁剪。

各来源内部的精细裁剪（例如平台流水的逐行丢弃 + 硬截断 + 截断提示）
仍保留在来源自身，本模块只负责跨来源的总量兜底，不重写那套语义。
"""

from __future__ import annotations

from astrbot.api import logger

from ...domain.content_text import reduce_segment_text
from ...domain.context_block import BlockKind, ContextBlock

# 允许裁剪的类型，按先后顺序。
# 预算只裁剪临时材料，裁不动时宁可超预算并告警。
TRIM_ORDER: tuple[BlockKind, ...] = (
    BlockKind.RUNTIME_FACT,
    BlockKind.TEMP_REFERENCE,
)

# 部分截断时追加的省略标记，长度必须计入保留额度，否则结果会超预算。
ELLIPSIS = "..."


def _message_text_length(item: object) -> int:
    """统计单条历史消息实际参与模型输入的文本长度。"""
    if isinstance(item, dict):
        content = item.get("content", "")
    else:
        content = getattr(item, "content", item)
    return len(reduce_segment_text(content))


def _block_length(block: ContextBlock, *, include_history: bool = True) -> int:
    """估算块实际注入内容的文本长度；非文本内容按 0 计。

    STABLE_HISTORY 只统计消息正文，不能用 str(dict) 把结构开销算进去；
    平台流水可用导致对话历史不注入时，仅保留人格预设对话部分。
    """
    content = block.content
    if block.kind is BlockKind.STABLE_HISTORY:
        if not isinstance(content, list):
            return 0
        items = content
        if not include_history:
            try:
                begin_count = int(block.metadata.get("begin_dialogs", 0) or 0)
            except Exception:
                begin_count = 0
            items = content[: max(begin_count, 0)]
        return sum(_message_text_length(item) for item in items)
    if isinstance(content, str):
        return len(content)
    if isinstance(content, list):
        return sum(_message_text_length(item) for item in content)
    return 0


def apply_budget(
    blocks: list[ContextBlock],
    max_chars: int,
    *,
    include_history: bool = True,
) -> tuple[list[ContextBlock], bool]:
    """按可裁剪内容的总量上限裁剪上下文块，返回 (结果块列表, 是否发生裁剪)。

    只对文本类内容做硬截断，不改变块的 kind 与 source。
    include_history 表示对话历史是否实际参与本轮注入（与 ctx.history 口径一致）。
    """
    limit = int(max_chars or 0)
    if limit <= 0 or not blocks:
        return blocks, False

    trimmable = sum(
        _block_length(b, include_history=include_history)
        for b in blocks
        if b.kind in TRIM_ORDER
    )
    protected = sum(
        _block_length(b, include_history=include_history)
        for b in blocks
        if b.kind not in TRIM_ORDER
    )

    # 保护内容超限只能告警：裁掉人格或历史比超预算更糟。
    if protected > limit:
        logger.warning(
            f"[主动消息] 人格与历史等不可裁剪内容共 {protected} 字，"
            f"已超过预算 {limit} 字；为避免破坏它们，本次不对其做任何裁剪喵。"
        )

    if trimmable <= limit:
        return blocks, False

    logger.debug(
        f"[主动消息] 可裁剪上下文总量 {trimmable} 字超过预算 {limit} 字，"
        f"开始按重要性从低到高裁剪喵。"
    )

    remaining = trimmable
    result = list(blocks)
    for kind in TRIM_ORDER:
        if remaining <= limit:
            break
        for index, block in enumerate(result):
            if remaining <= limit:
                break
            if block.kind is not kind:
                continue

            length = _block_length(block)
            overflow = remaining - limit
            if length <= 0:
                continue

            if overflow >= length:
                # 整块丢弃：换成空内容，保留块本身以便下游继续按 kind 查找。
                result[index] = ContextBlock(
                    kind=block.kind,
                    content="",
                    source=block.source,
                    metadata={**block.metadata, "trimmed": "dropped"},
                )
                remaining -= length
            else:
                keep = max(length - overflow, 0)
                # 时间序材料（如平台流水）从旧到新排列，截头会丢掉最新消息，
                # 因此由来源在 metadata 里声明 truncate_tail，预算按声明保留尾部。
                from_tail = bool(block.metadata.get("truncate_tail"))
                result[index] = ContextBlock(
                    kind=block.kind,
                    content=_truncate(block.content, keep, from_tail=from_tail),
                    source=block.source,
                    metadata={**block.metadata, "trimmed": "partial"},
                )
                remaining -= overflow

    if remaining > limit:
        logger.warning(
            f"[主动消息] 可裁剪的临时材料已全部清空，上下文仍超出预算 "
            f"{remaining - limit} 字；为避免破坏历史与人格，本次不再继续裁剪喵。"
        )

    return result, True


def _truncate(content: object, keep: int, from_tail: bool = False) -> object:
    """按保留长度截断文本内容，结果长度严格不超过 keep 字符。"""
    if isinstance(content, str):
        return _truncate_text(content, keep, from_tail=from_tail)

    if isinstance(content, list):
        # 与 str 同口径：先把元素拼成字符流再按方向取，最后还原成列表。
        items = [str(item) for item in content]
        joined = "\n".join(items)
        kept = _truncate_text(joined, keep, from_tail=from_tail)
        return [kept] if kept else []

    return content


def _truncate_text(text: str, keep: int, from_tail: bool = False) -> str:
    """截断单个字符串，返回长度不超过 keep 的结果。"""
    if keep <= 0:
        return ""
    if len(text) <= keep:
        return text
    # 连省略号都放不下时返回空串，避免产生超预算的标记。
    if keep <= len(ELLIPSIS):
        return text[-keep:] if from_tail else text[:keep]

    body_keep = keep - len(ELLIPSIS)
    if from_tail:
        return f"{ELLIPSIS}{text[-body_keep:]}"
    return f"{text[:body_keep]}{ELLIPSIS}"


__all__ = ["ELLIPSIS", "TRIM_ORDER", "apply_budget"]
