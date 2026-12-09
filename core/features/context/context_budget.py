"""上下文总量预算兜底。

只做一件事：当所有来源产出的正文总量超过上限时，从最不重要的开始裁。
裁剪优先级固定为 RUNTIME_FACT < TEMP_REFERENCE < SYSTEM_PROMPT < STABLE_HISTORY，
即绝不裁剪历史与人格，先牺牲运行时事实和临时参考。

各来源内部的精细裁剪（例如平台流水的逐行丢弃 + 硬截断 + 截断提示）
仍保留在来源自身，本模块只负责跨来源的总量兜底，不重写那套语义。
"""

from __future__ import annotations

from astrbot.api import logger

from ...domain.context_block import BlockKind, ContextBlock

# 允许裁剪的类型，按先后顺序。
# 预算只裁剪临时材料，裁不动时宁可超预算并告警。
TRIM_ORDER: tuple[BlockKind, ...] = (
    BlockKind.RUNTIME_FACT,
    BlockKind.TEMP_REFERENCE,
)


def _block_length(block: ContextBlock) -> int:
    """估算块的正文长度；非文本内容按 0 计（不参与字符预算）。"""
    content = block.content
    if isinstance(content, str):
        return len(content)
    if isinstance(content, list):
        return sum(len(str(item)) for item in content)
    return 0


def apply_budget(blocks: list[ContextBlock], max_chars: int) -> tuple[list[ContextBlock], bool]:
    """按总量上限裁剪上下文块，返回 (结果块列表, 是否发生裁剪)。

    只对文本类内容做硬截断，不改变块的 kind 与 source，
    避免裁剪之后排序与展示出现意外差异。
    """
    limit = int(max_chars or 0)
    if limit <= 0 or not blocks:
        return blocks, False

    total = sum(_block_length(block) for block in blocks)
    if total <= limit:
        return blocks, False

    logger.info(
        f"[主动消息] 上下文总量 {total} 字超过预算 {limit} 字，开始按重要性从低到高裁剪喵。"
    )

    remaining = total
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
                result[index] = ContextBlock(
                    kind=block.kind,
                    content=_truncate(block.content, keep),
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


def _truncate(content: object, keep: int) -> object:
    """按保留长度截断文本内容。

    预算按字符计，因此 list 的裁剪必须真正截到字符数，
    不能保留整条元素——否则一条长消息就能让结果反过来超出预算。
    """
    if isinstance(content, str):
        if keep <= 0:
            return ""
        return f"{content[:keep]}..."
    if isinstance(content, list):
        out: list = []
        remaining = keep
        for item in content:
            text = str(item)
            if remaining <= 0:
                break
            if len(text) <= remaining:
                out.append(item)
                remaining -= len(text)
                continue
            # 超出剩余额度：只切该元素本身，不再整条保留。
            out.append(f"{text[:remaining]}...")
            remaining = 0
        return out
    return content


__all__ = ["TRIM_ORDER", "apply_budget"]
