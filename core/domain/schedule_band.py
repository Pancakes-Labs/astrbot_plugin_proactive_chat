"""主动消息调度档位（band）。

档位由独立的决策模型根据会话历史给出，插件据此决定下一次主动消息的间隔。
档位用枚举而不是具体分钟数：让模型做分类任务可靠，做回归任务不可靠。
具体秒数由本模块在档位区间内随机取样，保留打散性，避免每次卡在边界。

五个时间档位之外另有两个特殊项：
- silence：不再主动开口，由决策结果写入静默态并停止排期；
- random：不限定区间，显式把间隔交回「最短～最长」的全局随机（旧行为）。
两者都不参与区间取样，也不在强度顺序里。

本模块只做纯数据与纯函数，不依赖插件、不读写文件，便于单测。
"""

from __future__ import annotations

import math
import random
import re
from typing import Any

# 档位标识
BAND_URGENT = "urgent"
BAND_SHORT = "short"
BAND_MID = "mid"
BAND_LONG = "long"
BAND_REST = "rest"
BAND_RANDOM = "random"
BAND_SILENCE = "silence"

# 时间档位的强度顺序（由短到长）。
# random 与 silence 不在此列：它们没有强弱可言，也不参与区间取样。
BAND_ORDER: tuple[str, ...] = (
    BAND_URGENT,
    BAND_SHORT,
    BAND_MID,
    BAND_LONG,
    BAND_REST,
)

# 全部合法档位。
ALL_BANDS: tuple[str, ...] = BAND_ORDER + (BAND_RANDOM, BAND_SILENCE)

# 默认区间（分钟）。配置缺失或非法时以这里为准。
DEFAULT_BANDS: dict[str, tuple[int, int]] = {
    BAND_URGENT: (0, 5),
    BAND_SHORT: (5, 15),
    BAND_MID: (15, 60),
    BAND_LONG: (60, 180),
    BAND_REST: (180, 720),
}

# 实际排期允许的秒数下限：urgent 档的下界是 0，若直接取样可能十几秒后
# 就再次触发，形成紧密循环。传一句话过去再等都显得突兀，统一兜到一分钟。
MIN_BAND_INTERVAL_SECONDS = 60

# 默认档位：首轮没有历史档位可参考时使用。
DEFAULT_BAND = BAND_MID

# 档位的中文说明，供卡片展示与决策提示词参考。
BAND_LABELS: dict[str, str] = {
    BAND_URGENT: "极短间隔（几分钟内）",
    BAND_SHORT: "较短间隔（十来分钟）",
    BAND_MID: "中等间隔（半小时到一小时）",
    BAND_LONG: "较长间隔（一两小时）",
    BAND_REST: "很长间隔（几小时以上）",
    BAND_RANDOM: "随机间隔（交给插件取样）",
    BAND_SILENCE: "不再主动开口",
}

# 策略取值
STRATEGY_RANDOM = "random"
STRATEGY_BAND = "band"
STRATEGY_KEY = "strategy"
# 档位区间在 schedule_settings 下的键名。
BANDS_KEY = "bands"

# 决策模型调用延迟配置（秒）：聊天安静这么久后分析会话并给出档位。
DECISION_DELAY_KEY = "decision_delay_seconds"
DEFAULT_DECISION_DELAY_SECONDS = 60
MIN_DECISION_DELAY_SECONDS = 30
MAX_DECISION_DELAY_SECONDS = 900

# 决策上下文注入的历史条数上限，可配置。
DECISION_HISTORY_LIMIT_KEY = "decision_history_limit"
DEFAULT_DECISION_HISTORY_LIMIT = 40
MIN_DECISION_HISTORY_LIMIT = 5
MAX_DECISION_HISTORY_LIMIT = 200

# 兜底排期在决策窗口之后的额外余量（秒）：给决策模型调用留出完成时间。
DECISION_FALLBACK_BUFFER_SECONDS = 60

# 档位别名：覆盖模型可能给出的同义写法与中文写法。
_BAND_ALIASES: dict[str, str] = {
    "urgent": BAND_URGENT,
    "now": BAND_URGENT,
    "immediate": BAND_URGENT,
    "immediately": BAND_URGENT,
    "极短": BAND_URGENT,
    "立刻": BAND_URGENT,
    "立即": BAND_URGENT,
    "马上": BAND_URGENT,
    "short": BAND_SHORT,
    "quick": BAND_SHORT,
    "soon": BAND_SHORT,
    "brief": BAND_SHORT,
    "稍后": BAND_SHORT,
    "稍等": BAND_SHORT,
    "mid": BAND_MID,
    "medium": BAND_MID,
    "middle": BAND_MID,
    "normal": BAND_MID,
    "default": BAND_MID,
    "中等": BAND_MID,
    "一会": BAND_MID,
    "一会儿": BAND_MID,
    "later": BAND_LONG,
    "较长": BAND_LONG,
    "晚点": BAND_LONG,
    "random": BAND_RANDOM,
    "随机间隔": BAND_RANDOM,
    "rest": BAND_REST,
    "sleep": BAND_REST,
    "asleep": BAND_REST,
    "极长": BAND_REST,
    "很久": BAND_REST,
    "明天": BAND_REST,
    "睡觉": BAND_REST,
    "睡眠": BAND_REST,
    "晚安": BAND_REST,
    "睡了": BAND_REST,
    "silence": BAND_SILENCE,
}

_ASCII_WORD_RE = re.compile(r"[A-Za-z]+")
# 包裹在档位词外侧的引号、Markdown 与句末标点。
_BAND_WRAPPER_RE = re.compile(r"^[\s`\"'“”‘’*]+|[\s`\"'“”‘’*。.!！?？,，;；:：]+$")
# 决策模型偶尔带上的字段名前缀：仅用于再次尝试整段精确匹配。
_PREFIX_LABEL_RE = re.compile(
    r"^(?:档位|选择|答案|band|result|choice)\s*[:：]\s*", re.IGNORECASE
)
# 否定表达：出现在档位词之前时该档位不可采信。
_NEGATION_RE = re.compile(
    r"(?<![A-Za-z])(?:not|no|never|dont|don't|avoid|except|without)"
    r"(?![A-Za-z])|不要|不是|别选|勿选|避免|除了",
    re.IGNORECASE,
)


def _strip_band_wrappers(text: str) -> str:
    """去掉档位词外侧的引号、Markdown 与句末标点。"""
    value = _BAND_WRAPPER_RE.sub("", text.strip()).strip()
    return _PREFIX_LABEL_RE.sub("", value).strip()


def normalize_band(value: Any) -> str:
    """把任意写法归一为合法档位；无法识别时返回空串。

    空串表示「没有可用档位」，调用方应回退到随机策略。
    不返回默认档位：那是「首轮无历史」的语义，不能被解析失败复用。
    """
    if value is None:
        return ""
    text = str(value).strip().lower()
    if not text:
        return ""
    if text in ALL_BANDS:
        return text
    return _BAND_ALIASES.get(text, "")


def parse_decision_band(text: Any) -> str:
    """从决策模型的输出里提取一个合法档位。

    只接受明确且唯一的档位表态：整段就是一个档位（允许引号与句末标点），
    或说明里只出现一个未被否定的档位。出现多个档位词、否定表达或无法
    唯一确定时返回空串，调用方据此保留兜底排期。
    """
    if not isinstance(text, str):
        return ""
    cleaned = _strip_band_wrappers(text)
    if not cleaned:
        return ""

    direct = normalize_band(cleaned)
    if direct:
        return direct

    found: list[tuple[int, str]] = []
    for match in _ASCII_WORD_RE.finditer(cleaned):
        band = normalize_band(match.group(0))
        if band:
            found.append((match.start(), band))
    for alias in sorted(_BAND_ALIASES, key=len, reverse=True):
        if alias.isascii():
            continue
        start = cleaned.find(alias)
        if start >= 0:
            found.append((start, _BAND_ALIASES[alias]))
    if not found:
        return ""

    found.sort(key=lambda item: item[0])
    if len({band for _pos, band in found}) != 1:
        # 提到多个档位（常见于解释或对比）无法判断最终选择。
        return ""
    pos, band = found[0]
    if _NEGATION_RE.search(cleaned[:pos]):
        return ""
    return band


def is_time_band(band: Any) -> bool:
    """判断是否为参与区间取样的档位（random、silence 与非法值都不算）。"""
    return str(band or "") in BAND_ORDER


def is_random_band(band: Any) -> bool:
    """判断是否为显式交回全局随机的档位。

    与空串区分开：空串是没取到档位（决策失败），
    random 是决策模型明确要求按旧的全局区间随机，两者在日志与排期里必须可分辨。
    """
    return str(band or "") == BAND_RANDOM


def band_label(band: Any) -> str:
    """档位的中文说明；未知档位返回空串。"""
    return BAND_LABELS.get(str(band or ""), "")


# ----------------------------------------------------------------------
# 配置解析
# ----------------------------------------------------------------------
def resolve_strategy(schedule_conf: Any) -> str:
    """读取调度策略；未配置或值非法时按旧的随机策略处理。"""
    if not isinstance(schedule_conf, dict):
        return STRATEGY_RANDOM
    raw = str(schedule_conf.get(STRATEGY_KEY) or "").strip().lower()
    # 兼容若干同义写法，减少用户手填配置时的必然失败。
    if raw in {STRATEGY_BAND, "smart", "model", "llm", "协议", "智能"}:
        return STRATEGY_BAND
    return STRATEGY_RANDOM


def resolve_decision_delay_seconds(schedule_conf: Any) -> int:
    """读取决策模型调用延迟（秒），并限制在配置约定的上下界内。"""
    raw = None
    if isinstance(schedule_conf, dict):
        raw = schedule_conf.get(DECISION_DELAY_KEY)
    try:
        number = (
            float(raw)
            if raw is not None and raw != ""
            else float(DEFAULT_DECISION_DELAY_SECONDS)
        )
    except (TypeError, ValueError):
        number = float(DEFAULT_DECISION_DELAY_SECONDS)
    if not math.isfinite(number):
        number = float(DEFAULT_DECISION_DELAY_SECONDS)
    value = int(round(number))
    return max(MIN_DECISION_DELAY_SECONDS, min(MAX_DECISION_DELAY_SECONDS, value))


def resolve_decision_history_limit(schedule_conf: Any) -> int:
    """读取决策模型注入的历史条数上限，并限制在配置约定的上下界内。"""
    raw = None
    if isinstance(schedule_conf, dict):
        raw = schedule_conf.get(DECISION_HISTORY_LIMIT_KEY)
    try:
        number = (
            float(raw)
            if raw is not None and raw != ""
            else float(DEFAULT_DECISION_HISTORY_LIMIT)
        )
    except (TypeError, ValueError):
        number = float(DEFAULT_DECISION_HISTORY_LIMIT)
    if not math.isfinite(number):
        number = float(DEFAULT_DECISION_HISTORY_LIMIT)
    value = int(round(number))
    return max(MIN_DECISION_HISTORY_LIMIT, min(MAX_DECISION_HISTORY_LIMIT, value))


def _parse_minutes(value: Any) -> int | None:
    """把单个端点解析为非负分钟数；无法解析或非有限值时返回 None。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    try:
        parsed = int(number)
    except (TypeError, ValueError, OverflowError):
        return None
    return max(parsed, 0)


def _parse_range(value: Any) -> tuple[int, int] | None:
    """解析单档区间，支持 "0-5" / [0, 5] / {"min":0,"max":5} 三种写法。

    任一端点非法（含非有限值）时返回 None，交给上层回退默认区间。
    """
    if isinstance(value, str):
        parts = re.split(r"[-~～—,，、]", value.strip())
        if len(parts) < 2:
            return None
        low, high = _parse_minutes(parts[0]), _parse_minutes(parts[1])
    elif isinstance(value, (list, tuple)) and len(value) >= 2:
        low, high = _parse_minutes(value[0]), _parse_minutes(value[1])
    elif isinstance(value, dict):
        low, high = _parse_minutes(value.get("min")), _parse_minutes(value.get("max"))
    else:
        return None
    if low is None or high is None:
        return None
    return low, high


def resolve_bands(schedule_conf: Any) -> dict[str, tuple[int, int]]:
    """读取五档区间配置，缺失或非法项回落到默认值。

    同时兼容三种写法：
        "bands": {"urgent": "0-5", ...}
        "bands": {"urgent": [0, 5], ...}
        "bands": {"urgent": {"min": 0, "max": 5}, ...}
    区间上下界颠倒时按上界=下界处理，避免 randint 抛异常。
    """
    raw: dict[str, Any] = {}
    if isinstance(schedule_conf, dict):
        node = schedule_conf.get(BANDS_KEY)
        if isinstance(node, dict):
            raw = node

    result: dict[str, tuple[int, int]] = {}
    for band in BAND_ORDER:
        default_low, default_high = DEFAULT_BANDS[band]
        parsed = _parse_range(raw.get(band))
        low, high = parsed if parsed is not None else (default_low, default_high)
        if high < low:
            high = low
        result[band] = (low, high)
    return result


def describe_bands(schedule_conf: Any = None) -> str:
    """按当前档位区间配置生成给决策模型看的可选档位说明。

    档位描述必须与实际配置一致：用户改了区间后模型仍按默认文案理解，
    会选出让用户意外的间隔。
    """

    def _format_range(low: int, high: int) -> str:
        if high <= low:
            return f"约 {low} 分钟"
        if low <= 0:
            return f"{high} 分钟内"
        return f"{low}-{high} 分钟"

    bands = resolve_bands(schedule_conf)
    lines: list[str] = []
    for band in BAND_ORDER:
        low, high = bands.get(band, DEFAULT_BANDS[band])
        lines.append(f"- {band}：{_format_range(low, high)}")
    lines.append("- random：随机间隔")
    lines.append("- silence：不再主动开口")
    return "\n".join(lines)


def band_interval_seconds(
    band: str,
    schedule_conf: Any = None,
    *,
    rng: random.Random | None = None,
) -> int:
    """在档位区间内随机取一个间隔秒数。

    random、silence 与其它非法档位统一返回 0，调用方据此回退全局随机策略。
    结果不低于 MIN_BAND_INTERVAL_SECONDS，防止紧密循环。
    """
    if not is_time_band(band):
        return 0

    bands = resolve_bands(schedule_conf)
    low, high = bands.get(band, DEFAULT_BANDS[band])
    low_seconds = low * 60
    high_seconds = high * 60
    if high_seconds <= low_seconds:
        return max(low_seconds, MIN_BAND_INTERVAL_SECONDS)

    picker = rng or random
    picked = picker.randint(low_seconds, high_seconds)
    return max(picked, MIN_BAND_INTERVAL_SECONDS)


__all__ = [
    "ALL_BANDS",
    "BANDS_KEY",
    "BAND_LABELS",
    "BAND_LONG",
    "BAND_MID",
    "BAND_ORDER",
    "BAND_RANDOM",
    "BAND_REST",
    "BAND_SHORT",
    "BAND_SILENCE",
    "BAND_URGENT",
    "DECISION_DELAY_KEY",
    "DECISION_FALLBACK_BUFFER_SECONDS",
    "DECISION_HISTORY_LIMIT_KEY",
    "DEFAULT_BAND",
    "DEFAULT_BANDS",
    "DEFAULT_DECISION_DELAY_SECONDS",
    "DEFAULT_DECISION_HISTORY_LIMIT",
    "MAX_DECISION_DELAY_SECONDS",
    "MAX_DECISION_HISTORY_LIMIT",
    "MIN_BAND_INTERVAL_SECONDS",
    "MIN_DECISION_DELAY_SECONDS",
    "MIN_DECISION_HISTORY_LIMIT",
    "STRATEGY_BAND",
    "STRATEGY_KEY",
    "STRATEGY_RANDOM",
    "band_interval_seconds",
    "band_label",
    "describe_bands",
    "is_random_band",
    "is_time_band",
    "normalize_band",
    "parse_decision_band",
    "resolve_bands",
    "resolve_decision_delay_seconds",
    "resolve_decision_history_limit",
    "resolve_strategy",
]
