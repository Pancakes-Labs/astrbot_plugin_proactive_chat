"""主动消息调度档位（band）。

模型在生成正文时顺带选择一个档位，插件据此决定下一次主动消息的间隔。
档位用枚举而不是具体分钟数：让模型做分类任务可靠，做回归任务不可靠。
具体秒数由本模块在档位区间内随机取样，保留打散性，避免每次卡在边界。

五个时间档位之外另有两个特殊项：
- silence：不表达时间间隔，而是不再主动开口，由编排层写入静默态并停止排期；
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

# 给模型看的中文说明，用于 {{last_band_label}} 占位符。
# 刻意不给枚举名：枚举名会让模型在正文里复读“我用了 mid 档”这类元信息。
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

# 档位别名：覆盖模型可能给出的同义写法与中文写法。
# 只在标签里的枚举值解析失败时使用，不参与主路径判定。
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
    "中": BAND_MID,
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

# 标签名后必须是空白、/ 或 >：否则 <next-page> 这类字面文本会被误判成标签。
_NEXT_TAG_NAME = r"<\s*next(?=[\s/>])"

# 成对标签：<next band="short"></next>，模型偶尔会写成闭合形式。
_BAND_PAIRED_RE = re.compile(
    _NEXT_TAG_NAME + r"[^<>]{0,120}>[^<]{0,200}<\s*/\s*next\s*>",
    re.IGNORECASE | re.DOTALL,
)

# 单标签：<next band="short"/> 或 <next band="short">。
# 限制标签体长度，避免畸形输出让惰性匹配退化成二次扫描。
_BAND_OPEN_RE = re.compile(_NEXT_TAG_NAME + r"[^<>]{0,120}/?\s*>", re.IGNORECASE)

# 从标签体内提取 band 属性：属性名要有边界，完整取出再交给 normalize_band。
_BAND_ATTR_RE = re.compile(
    r"(?<![A-Za-z0-9_-])band\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^\s/>]+))",
    re.IGNORECASE,
)

# 被截断的开标签残片：输出在标签内部结束时不会出现闭合 >，
# 上面的正则都命中不了，只能按「最后一个 > 之后出现 <next」识别。
_TRUNCATED_START_RE = re.compile(_NEXT_TAG_NAME, re.IGNORECASE)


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


def is_time_band(band: Any) -> bool:
    """判断是否为参与区间取样的档位（random、silence 与非法值都不算）。"""
    return str(band or "") in BAND_ORDER


def is_random_band(band: Any) -> bool:
    """判断是否为显式交回全局随机的档位。

    与空串区分开：空串是没取到档位（解析失败 / 首轮无历史），
    random 是模型明确要求按旧的全局区间随机，两者在日志与排障里必须可分辨。
    """
    return str(band or "") == BAND_RANDOM


def band_label(band: Any) -> str:
    """档位的中文说明；未知档位返回空串。"""
    return BAND_LABELS.get(str(band or ""), "")


def _extract_band_from_tag(tag_text: str) -> str:
    """从一段标签文本里抠出 band 值。"""
    match = _BAND_ATTR_RE.search(tag_text or "")
    if match is None:
        return ""
    value = match.group(1) or match.group(2) or match.group(3) or ""
    return normalize_band(value)


def _find_bands(text: str) -> list[str]:
    """按出现顺序收集文本里所有调度标签的档位值（含空串占位）。

    返回列表长度与发现到的标签数量一致，空串表示该标签格式合法但值非法。
    保留占位是为了让「有标签但值非法」与「没有标签」两种情况可区分：
    前者说明模型在尝试遵守协议，后者说明它根本没理会协议。
    """
    found: list[tuple[int, str]] = []
    for match in _BAND_PAIRED_RE.finditer(text):
        found.append((match.start(), _extract_band_from_tag(match.group(0))))
    for match in _BAND_OPEN_RE.finditer(text):
        found.append((match.start(), _extract_band_from_tag(match.group(0))))
    found.sort(key=lambda item: item[0])
    return [band for _pos, band in found]


def parse_band_tag(text: Any) -> tuple[str, str]:
    """解析并剥离调度标签。

    Returns:
        (清理后的正文, 档位)。档位为空串表示没有取到可用档位，
        调用方应回退到随机策略。

    只认最后一个标签：模型偶尔会把标签重复输出，取最后一个更接近它的
    最终结论；若最后一个标签值非法则返回空串回退随机，不能沿用更早的
    已被模型替换掉的选择。
    """
    if not isinstance(text, str) or not text:
        return "", ""

    bands = _find_bands(text)
    band = bands[-1] if bands else ""

    cleaned = strip_band_tag(text)
    return cleaned, band


def strip_band_tag(text: Any) -> str:
    """移除所有调度标签，只保留正文。

    与 parse_band_tag 分开导出：投递前的兜底清洗只需要剥离，不关心档位。
    """
    if not isinstance(text, str) or not text:
        return "" if text is None else str(text)

    cleaned = _BAND_PAIRED_RE.sub("", text)
    cleaned = _BAND_OPEN_RE.sub("", cleaned)
    cleaned = _strip_truncated_tag(cleaned)
    if cleaned == text:
        # 没有标签时原样返回。
        return text
    return _collapse_lines(cleaned)


def _strip_truncated_tag(text: str) -> str:
    """剥离被截断的标签残片。

    截断残片必然位于最后一个 > 之后，只在该后缀里查找即可，
    不影响正文中正常出现的尖括号（如 “a < b”）。
    """
    if "<" not in text:
        return text
    suffix_start = text.rfind(">") + 1
    suffix = text[suffix_start:]
    match = _TRUNCATED_START_RE.search(suffix)
    if match is None:
        return text
    return text[: suffix_start + match.start()]


def _collapse_lines(text: str) -> str:
    """压缩因剥离标签产生的多余空行与行尾空白。"""
    result: list[str] = []
    pending_blank = False
    for line in text.splitlines():
        stripped = line.rstrip()
        if stripped:
            if pending_blank and result:
                result.append("")
            result.append(stripped)
            pending_blank = False
        else:
            pending_blank = True
    return "\n".join(result).strip()


def strip_band_from_chain(chain: Any) -> tuple[list, str]:
    """从消息链的文本组件里剥离调度标签。

    链式产出时正文在组件里而不是 completion_text 上，只清洗顶层文本
    会漏掉标签，最终把它一并发给用户。

    Returns:
        (清理后的组件列表, 取到的档位)。被清空的文本组件直接丢弃，
        其余类型（图片、语音等）原样保留。
    """
    from .media_policy import is_text_component

    result: list = []
    band = ""
    for comp in chain or []:
        if not is_text_component(comp):
            result.append(comp)
            continue
        text = getattr(comp, "text", None)
        if not isinstance(text, str):
            result.append(comp)
            continue

        cleaned, comp_band = parse_band_tag(text)
        if comp_band:
            band = comp_band
        elif parse_band_tag_attempted(text):
            # 该组件的最后一个标签存在但值非法：清空档位，与 parse_band_tag 规则一致。
            # 组件里没有标签时保留之前的档位，不影响跨组件累积。
            band = ""
        if not cleaned.strip():
            continue
        if cleaned == text:
            result.append(comp)
            continue
        try:
            result.append(type(comp)(text=cleaned))
        except Exception:
            try:
                comp.text = cleaned
                result.append(comp)
            except Exception:
                continue
    return result, band


def has_band_tag(text: Any) -> bool:
    """判断文本中是否出现了调度标签（含非法值的标签）。"""
    if not isinstance(text, str) or "<" not in text:
        return False
    return bool(_BAND_OPEN_RE.search(text) or _BAND_PAIRED_RE.search(text))


def parse_band_tag_attempted(text: Any) -> bool:
    """判断模型是否尝试输出了调度标签。

    与 has_band_tag 的区别：被截断或格式略有偏差的标签也算一次尝试。
    用于统计模型遵循协议的比例，连续失败时据此降级。
    """
    if not isinstance(text, str) or "<" not in text:
        return False
    if has_band_tag(text):
        return True
    return bool(_TRUNCATED_START_RE.search(text))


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
    """读取六档区间配置，缺失或非法项回落到默认值。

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
    "DEFAULT_BAND",
    "DEFAULT_BANDS",
    "MIN_BAND_INTERVAL_SECONDS",
    "STRATEGY_BAND",
    "STRATEGY_KEY",
    "STRATEGY_RANDOM",
    "band_interval_seconds",
    "band_label",
    "has_band_tag",
    "is_random_band",
    "is_time_band",
    "normalize_band",
    "parse_band_tag",
    "parse_band_tag_attempted",
    "resolve_bands",
    "resolve_strategy",
    "strip_band_from_chain",
    "strip_band_tag",
]
