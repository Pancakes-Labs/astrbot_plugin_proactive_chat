"""提示词模板的纯数据工具。

模板统一存放在 session_defaults.prompt_settings.templates 下，每条模板就是一条
「主动消息正文」候选：说什么由模板决定，怎么输出由 prompt_settings.output_format
决定，两者互不干扰。

scope 一律按「适用范围」解释，多个 scope 会叠加而不是互相排斥：

- scope 为空     -> 私聊、群聊都生效（与专用模板同池共存）
- scope="group"  -> 仅群聊生效（迁移期保留的旧群聊自定义模板）
- scope="friend" -> 仅私聊生效

输出格式只保留两个预设：插件默认 / 用户自定义。它是单值设置而不是模板列表，
因为格式偏好必须稳定：把风格丢进权重抽签会让同一会话的格式随机漂移，而
「只输出一条」和「带旁白多段」是互斥的长期偏好，不该每轮重掷。

模板采样固定按权重加权随机：每套模板只负责一种开口动机。
"""

from __future__ import annotations

import hashlib
import math
import random
from typing import Any

from .config_keys import (
    ACTIVE_WEIGHT_PROFILE_KEY,
    AVOID_REPEAT_TEMPLATE_KEY,
    AVOID_REPEAT_WINDOW_KEY,
    OUTPUT_FORMAT_CUSTOM_KEY,
    OUTPUT_FORMAT_KEY,
    PROMPT_SETTINGS_KEY,
    WEIGHT_PROFILES_KEY,
)

# 配置键与默认值集中定义，避免各层重复硬编码。
TEMPLATES_KEY = "templates"
DEFAULT_TEMPLATE_WEIGHT = 100
WEIGHT_PROFILE_KEY_FIELD = "__template_key"
WEIGHT_PROFILE_TEMPLATE_KEY = "weight_profile"
PROFILE_WEIGHTS_KEY = "weights"
PROFILE_ID_KEY = "id"
PROFILE_NAME_KEY = "name"
PROFILE_DESCRIPTION_KEY = "description"
# 抽签去重：默认关闭，窗口默认回避最近 1 条（即连续两条不同）。
DEFAULT_AVOID_REPEAT = False
DEFAULT_AVOID_WINDOW = 1
MAX_AVOID_WINDOW = 10
# 迁移器生成的模板使用固定 id，用于与用户自建模板区分。
MIGRATED_TEMPLATE_ID = "legacy"

# AstrBot 的 template_list 控件要求每个条目用 __template_key 指向模板定义：
# 缺少该字段时管理面板会显示「未指定模板 / 找不到对应模板」，保存也会被校验拒绝。
# 本插件只提供一种模板类型，因此键名固定。
TEMPLATE_KEY_FIELD = "__template_key"
DEFAULT_TEMPLATE_KEY = "prompt_template"

# 输出格式的两个预设。default 使用插件内置风格约束，custom 使用用户正文。
OUTPUT_FORMAT_DEFAULT = "default"
OUTPUT_FORMAT_CUSTOM = "custom"

# scope 取值
SCOPE_ANY = ""
SCOPE_FRIEND = "friend"
SCOPE_GROUP = "group"

_SCOPE_ALIASES: dict[str, str] = {
    "": SCOPE_ANY,
    "all": SCOPE_ANY,
    "any": SCOPE_ANY,
    "通用": SCOPE_ANY,
    "全部": SCOPE_ANY,
    "friend": SCOPE_FRIEND,
    "private": SCOPE_FRIEND,
    "私聊": SCOPE_FRIEND,
    "group": SCOPE_GROUP,
    "群聊": SCOPE_GROUP,
}

# 旧版 role 值的语义归类，仅供迁移器识别历史配置使用。
# 运行期不再有 role 概念：模板一律是主动消息正文。
LEGACY_CONTEXT_ROLES: frozenset[str] = frozenset(
    {"上下文注入", "平台流水", "流水", "context", "history", "platform_history"}
)
LEGACY_STYLE_ROLES: frozenset[str] = frozenset(
    {"输出风格", "风格", "格式要求", "style", "output_style"}
)


def legacy_role_kind(role: Any) -> str:
    """把旧 role 归为 main / context / style 三类，供迁移分流。"""
    text = _as_text(role)
    if not text:
        return "main"
    lowered = text.lower()
    if text in LEGACY_CONTEXT_ROLES or lowered in LEGACY_CONTEXT_ROLES:
        return "context"
    if text in LEGACY_STYLE_ROLES or lowered in LEGACY_STYLE_ROLES:
        return "style"
    # 无法识别时按主提示词处理：宁可多留一条正文，也不要丢掉用户内容。
    return "main"


def normalize_scope(scope: Any) -> str:
    """归一化 scope；未知值按通用处理（不限制会话类型）。"""
    text = _as_text(scope)
    return _SCOPE_ALIASES.get(text, _SCOPE_ALIASES.get(text.lower(), SCOPE_ANY))


def scope_matches(template: dict[str, Any], session_type: str) -> bool:
    """判断模板是否适用于给定会话类型。"""
    scope = normalize_scope(template.get("scope"))
    if scope == SCOPE_ANY:
        return True
    return scope == session_type


def normalize_template(raw: Any) -> dict[str, Any] | None:
    """把单个模板归一化为 {id, name, text, enabled, weight, scope}。

    另外保留 __template_key：AstrBot 管理面板靠它匹配模板定义，
    条目缺失该字段时会显示「未指定模板」并拒绝整份配置保存。

    只有完全无法解释的输入才返回 None。正文为空的条目会被保留
    （宽容原则：归一化结果会被写回配置，丢弃等于永久删除用户数据），
    空正文条目在选取阶段由 pick_template 跳过。
    """
    if isinstance(raw, str):
        return {
            "id": "",
            "name": "",
            "text": raw,
            "enabled": True,
            "weight": DEFAULT_TEMPLATE_WEIGHT,
            "scope": SCOPE_ANY,
            TEMPLATE_KEY_FIELD: DEFAULT_TEMPLATE_KEY,
        }

    if not isinstance(raw, dict):
        return None

    text = raw.get("text")
    if not isinstance(text, str):
        text = "" if text is None else str(text)

    template: dict[str, Any] = {
        "id": _as_text(raw.get("id")),
        # name 是给用户看的用途标签，例如“延续话题”“开辟新话题”。
        "name": _as_text(raw.get("name")),
        "text": text,
        "enabled": _as_bool(raw.get("enabled", True)),
        "weight": _as_weight(raw.get("weight", DEFAULT_TEMPLATE_WEIGHT)),
        "scope": normalize_scope(raw.get("scope")),
    }

    # 列表项不参与配置完整性裁剪，可以安全携带扩展字段。
    # 唯一例外是已废除的 role：它曾用来区分注入槽位，现在模板只表达主动消息正文，
    # 继续携带只会让配置里留着一个永远不生效的键，因此显式跳过。
    for key, value in raw.items():
        if key not in template and key != "role":
            template[key] = value
    # 旧配置没有该字段，统一补上才能被 AstrBot 管理面板识别。
    template.setdefault(TEMPLATE_KEY_FIELD, DEFAULT_TEMPLATE_KEY)
    return template


def normalize_templates(value: Any) -> list[dict[str, Any]]:
    """归一化整个模板列表，保持原顺序并丢弃非法项。"""
    if not isinstance(value, list):
        return []

    result: list[dict[str, Any]] = []
    for item in value:
        template = normalize_template(item)
        if template is not None:
            result.append(template)
    return result


def _prompt_settings(section: Any) -> dict[str, Any]:
    """取出 prompt_settings 段；缺失时退回 section 自身以兼容旧覆写形态。"""
    if not isinstance(section, dict):
        return {}
    settings = section.get(PROMPT_SETTINGS_KEY)
    if isinstance(settings, dict):
        return settings
    return section


def get_templates(section: Any) -> list[dict[str, Any]]:
    """从配置段读取模板列表（统一入口，兼容旧位置）。"""
    if not isinstance(section, dict):
        return []

    settings = section.get(PROMPT_SETTINGS_KEY)
    if isinstance(settings, dict):
        templates = settings.get(TEMPLATES_KEY)
        if isinstance(templates, list):
            return normalize_templates(templates)

    # 兼容会话覆写里直接写 templates 的形态。
    templates = section.get(TEMPLATES_KEY)
    if isinstance(templates, list):
        return normalize_templates(templates)

    return []


def enabled_templates(templates: Any) -> list[dict[str, Any]]:
    """返回全部启用中的模板（保持配置顺序）。"""
    return [item for item in normalize_templates(templates) if item["enabled"]]


def pick_template_index(
    pool: Any,
    *,
    rng: random.Random | None = None,
) -> int:
    """在候选池内按权重抽一个下标；没有可用条目时返回 -1。"""
    items = pool if isinstance(pool, list) else []
    usable = [
        index
        for index, item in enumerate(items)
        if isinstance(item, dict)
        and item.get("enabled", True) is not False
        and str(item.get("text") or "").strip()
    ]
    if not usable:
        return -1
    if len(usable) == 1:
        return usable[0]

    picker = rng or random
    weights = [float(items[index].get("weight") or 0) for index in usable]
    total = sum(weights)
    if total <= 0:
        # 权重异常时退化为均匀随机，保证永远能选出模板。
        return usable[picker.randrange(len(usable))]

    threshold = picker.random() * total
    accumulated = 0.0
    for index, weight in zip(usable, weights):
        accumulated += weight
        if threshold < accumulated:
            return index
    return usable[-1]


def pick_template(
    templates: Any,
    *,
    weighted: bool = False,
    rng: random.Random | None = None,
) -> dict[str, Any] | None:
    """从给定的启用模板里选出一条。

    weighted=False 时固定取第一条，结果确定、便于排查；
    weighted=True 时按 weight 加权随机，权重越大被选中概率越高。

    加权分支复用 pick_template_index，保证抽签算法全项目只有一份。
    """
    # 空正文条目不可用于生成，必须在选取阶段排除。
    candidates = [item for item in enabled_templates(templates) if item["text"].strip()]
    if not candidates:
        return None
    if not weighted or len(candidates) == 1:
        return candidates[0]

    index = pick_template_index(candidates, rng=rng)
    return candidates[index] if index >= 0 else None


def _is_usable_template(item: dict[str, Any]) -> bool:
    """判断模板能否当作主动消息正文使用。

    旧版本的流水模板正文里含 {{platform_history_lines}}，它是一段「包裹聊天
    记录」的外壳，不是开场白。迁移后残留的这类模板如果被当成正文注入，
    模型会收到一份嵌套的记录格式说明，直接导致说话方式崩坏。
    因此运行时再加一道兜底：含流水载荷占位符的模板一律不参与正文选取。
    """
    text = str(item.get("text") or "")
    if not text.strip():
        return False
    return "{{platform_history_lines}}" not in text


def build_candidate_pool(
    section: Any,
    *,
    session_type: str = "",
) -> list[dict[str, Any]]:
    """构建本轮可抽取的候选池（已按 scope 过滤并排除不可用条目）。

    scope 表达的是「适用范围」，不是「池归属」：通用模板同时服务私聊与群聊，
    会与本类型的专用模板一起进入同一个池，按各自权重共同归一化。
    因此 private/group 池的实际构成 = 本类型专用模板 + 全部通用模板。
    """
    if not isinstance(section, dict):
        return []

    return [
        item
        for item in enabled_templates(get_templates(section))
        if scope_matches(item, session_type) and _is_usable_template(item)
    ]


def normalize_weight_profiles(value: Any) -> list[dict[str, Any]]:
    """归一化频率配置组列表，只保留结构合法的条目；重复 id 仅保留首次出现的配置组。"""
    if not isinstance(value, list):
        return []
    result: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for raw in value:
        if not isinstance(raw, dict):
            continue
        profile_id = _as_text(raw.get(PROFILE_ID_KEY))
        name = _as_text(raw.get(PROFILE_NAME_KEY))
        if not profile_id and not name:
            continue
        resolved_id = profile_id or name
        if resolved_id in seen_ids:
            continue
        seen_ids.add(resolved_id)
        weights_raw = raw.get(PROFILE_WEIGHTS_KEY)
        weights: dict[str, int] = {}
        if isinstance(weights_raw, dict):
            for key, weight in weights_raw.items():
                template_id = _as_text(key)
                if not template_id:
                    continue
                if isinstance(weight, bool) or not isinstance(weight, (int, float)):
                    continue
                if not math.isfinite(weight):
                    continue
                weights[template_id] = max(int(weight), 0)
        profile: dict[str, Any] = {
            PROFILE_ID_KEY: resolved_id,
            PROFILE_NAME_KEY: name or profile_id,
            PROFILE_DESCRIPTION_KEY: _as_text(
                raw.get(PROFILE_DESCRIPTION_KEY) or raw.get("desc")
            ),
            PROFILE_WEIGHTS_KEY: weights,
            WEIGHT_PROFILE_KEY_FIELD: WEIGHT_PROFILE_TEMPLATE_KEY,
        }
        for key, extra in raw.items():
            if key not in profile:
                profile[key] = extra
        result.append(profile)
    return result


def get_weight_profiles(section: Any) -> list[dict[str, Any]]:
    """从配置段读取频率配置组列表（统一入口）。"""
    if not isinstance(section, dict):
        return []
    settings = section.get(PROMPT_SETTINGS_KEY)
    if isinstance(settings, dict):
        return normalize_weight_profiles(settings.get(WEIGHT_PROFILES_KEY))
    return normalize_weight_profiles(section.get(WEIGHT_PROFILES_KEY))


def get_profile_weights(section: Any, profile_id: Any) -> dict[str, int]:
    """读取指定频率配置组的权重表；配置组不存在时返回空字典。"""
    target = _as_text(profile_id)
    if not target:
        return {}
    for profile in get_weight_profiles(section):
        if profile.get(PROFILE_ID_KEY) == target:
            weights = profile.get(PROFILE_WEIGHTS_KEY)
            return dict(weights) if isinstance(weights, dict) else {}
    return {}


def apply_weight_profile(
    pool: list[dict[str, Any]], weights: dict[str, int]
) -> list[dict[str, Any]]:
    """按频率配置组调整候选池权重，权重为 0 的模板直接从池中移除。

    未被配置组提及的模板保持原有权重，方便只压制少数模板而不必列出全部。
    """
    if not pool or not weights:
        return pool
    result: list[dict[str, Any]] = []
    for item in pool:
        template_id = str(item.get("id") or "")
        if template_id not in weights:
            result.append(item)
            continue
        weight = max(int(weights[template_id] or 0), 0)
        if weight <= 0:
            continue
        adjusted = dict(item)
        adjusted["weight"] = weight
        result.append(adjusted)
    return result


def resolve_active_profile_id(section: Any) -> str:
    """解析当前应使用的频率配置组 id。

    常规主动消息读 prompt_settings.active_weight_profile；
    群聊独立主动消息由调用方显式传入 template_profile，不走这里。
    """
    if not isinstance(section, dict):
        return ""
    settings = section.get(PROMPT_SETTINGS_KEY)
    if not isinstance(settings, dict):
        settings = section
    return _as_text(settings.get(ACTIVE_WEIGHT_PROFILE_KEY))


def resolve_effective_profile_id(section: Any, profile: Any = None) -> str:
    """解析本轮实际生效的配置组 id：显式 profile 优先，否则取活动配置组。"""
    return _as_text(profile) or resolve_active_profile_id(section)


def resolve_candidate_pool(
    section: Any,
    *,
    session_type: str = "",
    profile: Any = None,
) -> list[dict[str, Any]]:
    """构建应用频率配置组后的真实候选池。

    profile 显式给出时优先用它，否则读取 prompt_settings.active_weight_profile。
    若配置组把全部可用候选权重都压为 0，则回退到未套配置组的原池，保证本轮有模板可选。
    """
    pool = build_candidate_pool(section, session_type=session_type)
    profile_id = resolve_effective_profile_id(section, profile)
    if not profile_id:
        return pool
    weights = get_profile_weights(section, profile_id)
    if not weights:
        return pool
    return apply_weight_profile(pool, weights) or pool


def template_digest(template: Any) -> str:
    """模板正文摘要，用于在 id 缺失或重复时唯一定位条目。

    与 fingerprint 的分工：fingerprint 表达"是不是同一套策略"（id 优先），
    digest 只认正文，因此两条同 id 不同正文的模板仍可区分。
    """
    if not isinstance(template, dict):
        return ""
    text = str(template.get("text") or "").strip()
    if not text:
        return ""
    name = str(template.get("name") or "").strip()
    return hashlib.sha1(f"{name}\x00{text}".encode()).hexdigest()[:16]


def template_fingerprint(template: Any) -> str:
    """模板的稳定标识，用于判断"是不是同一条模板"。

    优先用 id：用户改了正文但保留 id 时仍算同一条，符合"同一套策略"的直觉。
    """
    if not isinstance(template, dict):
        return ""
    template_id = str(template.get("id") or "").strip()
    if template_id:
        return f"id:{template_id}"
    digest = template_digest(template)
    return f"h:{digest}" if digest else ""


def get_avoid_repeat(section: Any) -> tuple[bool, int]:
    """读取抽签回避设置，返回 (是否启用, 窗口大小)。

    窗口非法值一律回落到 1。
    """
    settings = _prompt_settings(section)
    enabled = _as_bool(settings.get(AVOID_REPEAT_TEMPLATE_KEY, DEFAULT_AVOID_REPEAT))
    raw_window = settings.get(AVOID_REPEAT_WINDOW_KEY, DEFAULT_AVOID_WINDOW)
    if isinstance(raw_window, bool) or not isinstance(raw_window, (int, float)):
        window = DEFAULT_AVOID_WINDOW
    elif not math.isfinite(raw_window):
        window = DEFAULT_AVOID_WINDOW
    else:
        window = int(raw_window)
    if window < 1:
        window = DEFAULT_AVOID_WINDOW
    return enabled, min(window, MAX_AVOID_WINDOW)


def filter_avoided_pool(
    pool: list[dict[str, Any]],
    avoid: Any,
) -> list[dict[str, Any]]:
    """从候选池里剔除需要回避的模板，保证至少留下一条。

    avoid 是"近期用过的指纹"列表，新的在前。从完整窗口开始逐级放宽：
    先剔除最近 N 条，结果为空就只剔除最近 1 条，仍为空则放弃回避。
    """
    if not pool:
        return []
    fingerprints = [item for item in avoid or [] if item]
    if not fingerprints:
        return pool

    for keep in range(len(fingerprints), 0, -1):
        blocked = set(fingerprints[:keep])
        remaining = [item for item in pool if template_fingerprint(item) not in blocked]
        if remaining:
            return remaining
    # 池里只有一条且它就在回避窗口内：回避会让本轮无模板，只能放行。
    return pool


def resolve_active_template(
    section: Any,
    *,
    session_type: str = "",
    profile: Any = None,
    weighted: bool = True,
    rng: random.Random | None = None,
    avoid: Any = None,
) -> dict[str, Any] | None:
    """解析当前生效的主动消息模板（含 id / name / weight）。

    weighted 默认为 True：多模板机制本身要求按权重抽样，
    只有显式传 False（如一次性预览或测试）才会固定取第一条。

    profile 显式给出时套用该频率配置组的权重。
    avoid 为需要回避的模板指纹列表（新的在前）。调用方负责按配置决定是否
    传入；预览与预演不传，避免结果随会话历史漂移。
    """
    pool = resolve_candidate_pool(
        section,
        session_type=session_type,
        profile=profile,
    )
    if not pool:
        return None
    if avoid:
        pool = filter_avoided_pool(pool, avoid)
    return pick_template(pool, weighted=weighted, rng=rng)


def resolve_active_prompt(
    section: Any,
    *,
    session_type: str = "",
    profile: Any = None,
    weighted: bool = False,
    rng: random.Random | None = None,
    avoid: Any = None,
) -> str:
    """解析当前生效的提示词正文；无可用提示词时返回空串。"""
    template = resolve_active_template(
        section,
        session_type=session_type,
        profile=profile,
        weighted=weighted,
        rng=rng,
        avoid=avoid,
    )
    return str(template["text"]) if template else ""


def compute_probabilities(pool: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """计算候选池内每条模板的实际抽中概率。

    返回每项 {id, name, weight, probability, index}，供管理端可视化。
    权重全为 0 或异常时按均匀分布，与实际抽样行为保持一致。
    """
    if not pool:
        return []
    weights = [float(item.get("weight") or 0) for item in pool]
    total = sum(weights)
    result: list[dict[str, Any]] = []
    for index, (item, weight) in enumerate(zip(pool, weights)):
        if total > 0:
            probability = weight / total
        else:
            # 权重全异常时 pick_template 会退化为均匀随机，这里同步。
            probability = 1.0 / len(pool)
        result.append(
            {
                "id": item.get("id", ""),
                "name": item.get("name", ""),
                "weight": int(weight),
                "probability": probability,
                "index": index,
            }
        )
    return result


def normalize_output_format(value: Any) -> str:
    """把输出格式配置归一化为 default / custom；未知值回退默认。"""
    text = _as_text(value).lower()
    return (
        OUTPUT_FORMAT_CUSTOM if text == OUTPUT_FORMAT_CUSTOM else OUTPUT_FORMAT_DEFAULT
    )


def get_output_format(section: Any) -> tuple[str, str]:
    """返回 (模式, 自定义格式正文)。

    选了「自定义」但正文为空时回退默认：否则风格约束会整段消失，
    模型可能开始输出旁白或多段候选，用户却看不出原因。
    """
    settings = _prompt_settings(section)
    mode = normalize_output_format(settings.get(OUTPUT_FORMAT_KEY))
    custom = settings.get(OUTPUT_FORMAT_CUSTOM_KEY)
    text = custom.strip() if isinstance(custom, str) else ""
    if mode == OUTPUT_FORMAT_CUSTOM and not text:
        return OUTPUT_FORMAT_DEFAULT, ""
    return mode, text


def session_type_of(section: Any) -> str:
    """从生效配置里读取会话类型（config_service 写入的 _session_type）。"""
    if not isinstance(section, dict):
        return ""
    return str(section.get("_session_type") or "")


def _as_text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() not in {"", "0", "false", "no", "off"}
    return bool(value)


def _as_weight(value: Any) -> int:
    # bool 是 int 的子类，必须先排除，避免 True 被当成权重 1。
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return DEFAULT_TEMPLATE_WEIGHT
    # JSON 允许 NaN / Infinity，int() 转换会抛异常，需先排除非有限值。
    if not math.isfinite(value):
        return DEFAULT_TEMPLATE_WEIGHT
    weight = int(value)
    return weight if weight > 0 else DEFAULT_TEMPLATE_WEIGHT


__all__ = [
    "DEFAULT_AVOID_REPEAT",
    "DEFAULT_AVOID_WINDOW",
    "DEFAULT_TEMPLATE_KEY",
    "DEFAULT_TEMPLATE_WEIGHT",
    "LEGACY_CONTEXT_ROLES",
    "LEGACY_STYLE_ROLES",
    "MAX_AVOID_WINDOW",
    "MIGRATED_TEMPLATE_ID",
    "OUTPUT_FORMAT_CUSTOM",
    "OUTPUT_FORMAT_DEFAULT",
    "PROFILE_DESCRIPTION_KEY",
    "PROFILE_ID_KEY",
    "PROFILE_NAME_KEY",
    "PROFILE_WEIGHTS_KEY",
    "PROMPT_SETTINGS_KEY",
    "SCOPE_ANY",
    "SCOPE_FRIEND",
    "SCOPE_GROUP",
    "TEMPLATES_KEY",
    "TEMPLATE_KEY_FIELD",
    "WEIGHT_PROFILE_KEY_FIELD",
    "WEIGHT_PROFILE_TEMPLATE_KEY",
    "apply_weight_profile",
    "build_candidate_pool",
    "compute_probabilities",
    "enabled_templates",
    "filter_avoided_pool",
    "get_avoid_repeat",
    "get_output_format",
    "get_profile_weights",
    "get_templates",
    "get_weight_profiles",
    "legacy_role_kind",
    "normalize_output_format",
    "normalize_scope",
    "normalize_template",
    "normalize_templates",
    "normalize_weight_profiles",
    "pick_template",
    "pick_template_index",
    "resolve_active_profile_id",
    "resolve_effective_profile_id",
    "resolve_active_prompt",
    "resolve_active_template",
    "resolve_candidate_pool",
    "scope_matches",
    "session_type_of",
    "template_digest",
    "template_fingerprint",
]
