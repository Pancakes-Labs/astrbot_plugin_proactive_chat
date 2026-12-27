"""群聊独立主动消息的配置解析。

独立计时器不受群聊活跃影响，按自己的随机间隔倒计时，到点直接进入主动消息
流水线，成功送达后重置未回复计数与基础沉默计时。本模块只负责把配置段解析
成可用的数值区间，不触碰任何运行时状态。
"""

from __future__ import annotations

import math
from typing import Any

from .config_keys import GROUP_INDEPENDENT_SETTINGS_KEY, TEMPLATE_PROFILE_KEY

# 默认倒计时区间：12 ~ 36 小时，明显长于其他计时器。
DEFAULT_MIN_MINUTES = 720
DEFAULT_MAX_MINUTES = 2160
# 默认频率配置组：在现有群聊模板上调整权重，降低偏冷场探测模板的权重。
DEFAULT_TEMPLATE_PROFILE = "group_independent"

# 存放在 session_data 下的运行时键。
INDEPENDENT_NEXT_TIME_KEY = "group_independent_next_time"
INDEPENDENT_INTERVAL_KEY = "group_independent_interval_seconds"
INDEPENDENT_RANGE_KEY = "group_independent_range"


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_minutes(value: Any, default: int) -> int:
    """把配置值归一化为正整数分钟；非法值回落到默认值。"""
    if isinstance(value, bool):
        return default
    if not isinstance(value, (int, float)):
        try:
            value = int(str(value).strip())
        except (TypeError, ValueError):
            return default
    if isinstance(value, float) and not math.isfinite(value):
        return default
    minutes = int(value)
    return minutes if minutes > 0 else default


def get_group_independent_settings(section: Any) -> dict[str, Any]:
    """读取群聊独立主动消息配置段；缺失时返回空字典。"""
    if not isinstance(section, dict):
        return {}
    return _as_dict(section.get(GROUP_INDEPENDENT_SETTINGS_KEY))


def is_group_independent_enabled(section: Any) -> bool:
    """判断该会话是否启用群聊独立主动消息。"""
    settings = get_group_independent_settings(section)
    return bool(settings.get("enabled", False))


def resolve_independent_interval_minutes(section: Any) -> tuple[int, int]:
    """返回独立计时器随机倒计时的 (最小分钟, 最大分钟)。"""
    settings = get_group_independent_settings(section)
    low = _as_minutes(settings.get("min_interval_minutes"), DEFAULT_MIN_MINUTES)
    high = _as_minutes(settings.get("max_interval_minutes"), DEFAULT_MAX_MINUTES)
    if high < low:
        high = low
    return low, high


def resolve_template_profile(section: Any) -> str:
    """读取独立主动消息使用的频率配置组 id；未配置时回落默认配置组。"""
    settings = get_group_independent_settings(section)
    profile = str(settings.get(TEMPLATE_PROFILE_KEY) or "").strip()
    return profile or DEFAULT_TEMPLATE_PROFILE


__all__ = [
    "DEFAULT_MAX_MINUTES",
    "DEFAULT_MIN_MINUTES",
    "DEFAULT_TEMPLATE_PROFILE",
    "INDEPENDENT_INTERVAL_KEY",
    "INDEPENDENT_NEXT_TIME_KEY",
    "INDEPENDENT_RANGE_KEY",
    "get_group_independent_settings",
    "is_group_independent_enabled",
    "resolve_independent_interval_minutes",
    "resolve_template_profile",
]
