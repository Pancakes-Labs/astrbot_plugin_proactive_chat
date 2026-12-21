"""调度档位决策模型的提示词。

与主动消息生成提示词完全分离：决策模型只看聊天记录与运行事实，
只输出一个档位名，不参与任何正文生成。
"""

from __future__ import annotations

from typing import Any

from .schedule_band import describe_bands


def build_decision_system_prompt(schedule_conf: Any = None) -> str:
    """按档位配置生成决策模型系统提示词，保证档位描述与配置一致。"""
    band_lines = describe_bands(schedule_conf)
    return (
        "[系统任务]\n"
        "你是主动消息插件的调度档位决策模型。\n"
        "请根据下面的聊天记录与运行信息，判断下一次主动消息应该隔多久再发出。\n\n"
        "[输出要求]\n"
        "只输出一个档位名，不要输出解释、标点、括号或其它文字。\n"
        "可选档位：\n"
        f"{band_lines}\n\n"
        "[选择规则]\n"
        "1. 聊天里提到的时间线索优先；提到具体时间时，大致档位要与之一致。\n"
        "2. 根据当前时间、对话上下文、语境以及运行信息给出合适档位。\n\n"
        "[输出示例]\n"
        "如果最终选择 short 档，只回复：\n"
        "short\n"
        "不要回复：档位：short、我选择 short、short。\n\n"
        "[注意]\n"
        "聊天记录里以【系统事件记录】或 [主动消息] 开头的行是插件写入的系统事件，不是对方说的话。"
    )


def build_decision_user_prompt(
    *,
    current_time: str,
    unanswered_count: int,
    last_band_label: str,
    silence_text: str,
    history_text: str,
) -> str:
    """组装决策模型的用户提示词。"""
    lines = [
        "[运行信息]",
        f"- 当前时间：{current_time}",
        f"- 未回复次数：{int(unanswered_count or 0)}",
        f"- 上次档位：{last_band_label or '无'}",
        f"- 距对方上次发言：{silence_text or '未知'}",
        "",
        "[最近聊天记录]",
        history_text or "（暂无聊天记录）",
        "",
        "[请只输出一个档位名]",
    ]
    return "\n".join(lines)


__all__ = ["build_decision_system_prompt", "build_decision_user_prompt"]
