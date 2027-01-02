"""AstrBot 工具子系统适配层。

本模块是插件中唯一直接接触 AstrBot Agent / Tool 类型的位置：
工具集筛选、代理发送工具、收集型执行器与 Runner 装配都在这里完成。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import Field
from pydantic.dataclasses import dataclass as pydantic_dataclass

from astrbot.api import logger
from astrbot.core.message import components as Comp
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.provider.entities import LLMResponse

# 媒体白名单依赖的路径 API 按可用性探测，缺失时只降级白名单范围。
try:  # pragma: no cover - 取决于 AstrBot 版本
    from astrbot.core.utils.astrbot_path import (
        get_astrbot_system_tmp_path,
        get_astrbot_temp_path,
    )
except ImportError:  # pragma: no cover
    get_astrbot_system_tmp_path = None  # type: ignore[assignment]
    get_astrbot_temp_path = None  # type: ignore[assignment]

try:  # pragma: no cover - 取决于 AstrBot 版本
    from astrbot.core.tools.computer_tools.util import workspace_root
except ImportError:  # pragma: no cover
    workspace_root = None  # type: ignore[assignment]

# UMO 含冒号，直接拼进路径会在 Windows 上被切成盘符片段，必须先归一化。
try:  # pragma: no cover - 取决于 AstrBot 版本
    from astrbot.core.workspace import normalize_umo_for_workspace
except ImportError:  # pragma: no cover
    normalize_umo_for_workspace = None  # type: ignore[assignment]

try:  # pragma: no cover - 取决于 AstrBot 版本
    from astrbot.core.tools.registry import (
        get_builtin_tool_config_rule,
        get_builtin_tool_name,
        iter_builtin_tool_classes,
    )
except ImportError:  # pragma: no cover
    get_builtin_tool_config_rule = None  # type: ignore[assignment]
    get_builtin_tool_name = None  # type: ignore[assignment]
    iter_builtin_tool_classes = None  # type: ignore[assignment]

from ..domain.tool_collection import EmitCollector
from ..domain.tool_policy import (
    MODE_ALL,
    MODE_ALLOWLIST,
    MODE_READONLY,
    PROXY_SEND_TOOL_NAME,
    READONLY_TOOLS,
    ToolPolicy,
    is_dangerous,
)

# 工具循环依赖的框架符号按可用性探测：任一缺失时整体降级为不可用，
# 由服务层回退单轮生成，不能让导入失败顺着 feature 装配把插件加载搞挂。
try:  # pragma: no cover - 取决于 AstrBot 版本
    from astrbot.core.agent.runners.base import AgentState
    from astrbot.core.agent.runners.tool_loop_agent_runner import (
        ToolLoopAgentRunner,
    )
    from astrbot.core.agent.tool import FunctionTool, ToolSet
    from astrbot.core.astr_agent_context import (
        AgentContextWrapper,
        AstrAgentContext,
    )
    from astrbot.core.astr_agent_tool_exec import FunctionToolExecutor
    from astrbot.core.provider.entities import ProviderRequest

    TOOL_LOOP_SUPPORTED = True
except ImportError:  # pragma: no cover
    AgentState = None  # type: ignore[assignment]
    ToolLoopAgentRunner = None  # type: ignore[assignment]
    FunctionTool = object  # type: ignore[assignment,misc]
    ToolSet = None  # type: ignore[assignment]
    AgentContextWrapper = None  # type: ignore[assignment]
    AstrAgentContext = None  # type: ignore[assignment]
    FunctionToolExecutor = None  # type: ignore[assignment]
    ProviderRequest = None  # type: ignore[assignment]
    TOOL_LOOP_SUPPORTED = False

# 框架未配置该键时的默认值，与 is_local_runtime() 保持一致。
DEFAULT_COMPUTER_USE_RUNTIME = "local"

# 超大工具结果的溢出落盘目录名，挂在框架临时目录下。
OVERFLOW_DIR_NAME = "proactive_tool_overflow"
# 框架文件读取工具名，供溢出后回读使用。
FILE_READ_TOOL_NAME = "astrbot_file_read_tool"

# 单次模型请求超时在配置值之上追加的宽限，覆盖框架内部开销。
REQUEST_TIMEOUT_GRACE_SECONDS = 15.0

# 模型回传的组件类型 -> AstrBot 消息组件构造方式。
# 仅覆盖插件投递链能安全处理的类型，其余类型直接拒绝，避免把
# 无法降级的组件塞进批次规划。
_SUPPORTED_TYPES: frozenset[str] = frozenset(
    {
        "plain",
        "text",
        "image",
        "record",
        "file",
        "video",
        "at",
        "mention_user",
    }
)


@pydantic_dataclass
class ProactiveEmitTool(FunctionTool):
    """代理发送工具：只收集，不发送。

    模型心智模型与官方 send_message_to_user 保持一致，但执行后
    不触达平台，而是把组件交给 EmitCollector，由 DELIVER 阶段
    统一走插件自己的分段 / TTS / 装饰 / 降级 / 存档链路。
    """

    name: str = PROXY_SEND_TOOL_NAME
    description: str = (
        "Send message to the user. This is the ONLY way your reply becomes "
        "visible to the user in this proactive scenario. Text you output "
        "outside this tool is NOT sent to the user. "
        "Supports message types: plain, image, record, file, video, mention_user. "
        "Submit the complete ordered message list when you are ready to speak. "
        "Each call appends its components to the pending delivery batch, so "
        "avoid submitting content you have already sent."
    )
    parameters: dict = Field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "session": {
                    "type": "string",
                    "description": (
                        "Leave empty. Cross-session sending is not allowed in "
                        "proactive scenario; any other value is rejected."
                    ),
                },
                "messages": {
                    "type": "array",
                    "description": (
                        "An ordered list of message components to send. "
                        "Each item is an object with a `type` field."
                    ),
                    "items": {
                        "type": "object",
                        "properties": {
                            "type": {
                                "type": "string",
                                "description": (
                                    "One of: plain, image, record, file, video, "
                                    "mention_user. `record` is a voice message."
                                ),
                            },
                            "text": {
                                "type": "string",
                                "description": "Text content for `plain` type.",
                            },
                            "path": {
                                "type": "string",
                                "description": (
                                    "Local file path for image/record/file/video. "
                                    "Must be inside the allowed media directories; "
                                    "paths produced by tool results are accepted."
                                ),
                            },
                            "url": {
                                "type": "string",
                                "description": "URL for image/record/file/video.",
                            },
                            "name": {
                                "type": "string",
                                "description": "Display name for `file` type.",
                            },
                            "mention_user_id": {
                                "type": "string",
                                "description": (
                                    "Target user id for `mention_user` type."
                                ),
                            },
                        },
                        "required": ["type"],
                    },
                },
            },
            "required": ["messages"],
        }
    )

    # 收集器、会话标识与路径白名单作为字段注入，避免全局状态。
    collector: Any = None
    current_session: str = ""
    allowed_roots: Any = ()

    async def call(self, context: Any, **kwargs: Any) -> str:
        """把模型给出的消息列表转成组件并收集，不执行任何发送。"""
        if self.collector is None:
            return "error: emit collector is not bound."

        # 目标会话仅允许当前会话：主动消息场景不存在跨会话投递语义。
        target = str(kwargs.get("session") or "").strip()
        if target and target != self.current_session:
            self.collector.rejected_sessions += 1
            logger.warning(
                f"[主动消息] 代理发送工具拒绝跨会话投递喵: {target} != {self.current_session}。"
            )
            return (
                "error: cross-session sending is not allowed in proactive scenario. "
                "Omit the `session` field to send to the current conversation."
            )

        messages = kwargs.get("messages")
        if not isinstance(messages, list) or not messages:
            return "error: `messages` must be a non-empty array."

        components, error = _build_components(messages, self.allowed_roots)
        if error:
            return f"error: {error}"

        accepted = self.collector.append_components(components)
        if not accepted:
            return "error: no valid message component was produced."

        logger.debug(
            f"[主动消息] 代理发送工具已收集 {accepted} 个待投递组件喵"
            f"（第 {self.collector.emit_count} 次调用）。"
        )
        return "Message queued for delivery to the user."


def _build_components(messages: list, allowed_roots: Any = ()) -> tuple[list, str]:
    """把工具参数中的消息列表转换为 AstrBot 组件。

    Returns:
        (组件列表, 错误说明)。错误非空时组件列表无意义。
    """
    roots = tuple(allowed_roots or ())
    built: list = []
    for index, item in enumerate(messages):
        if not isinstance(item, dict):
            return [], f"messages[{index}] should be an object."

        kind = str(item.get("type") or "").strip().lower()
        if not kind:
            return [], f"messages[{index}].type is required."
        if kind not in _SUPPORTED_TYPES:
            return [], f"unsupported message type '{kind}' at index {index}."

        # 本地路径必须先过白名单：工具结果可能含不可信文本，
        # 放开任意路径等于把宿主文件系统暴露给提示词注入。
        # 白名单解析失败必须是“全拒”而不是“全放”，否则降级即越权。
        path = str(item.get("path") or "").strip()
        if path and not roots:
            logger.warning(
                "[主动消息] 媒体白名单为空，已拒绝代理发送工具的本地路径喵。"
            )
            return [], (
                "local paths are disabled because no media directory could be "
                "resolved in this runtime; use `url` instead."
            )
        if path and not _is_path_allowed(path, roots):
            logger.warning(f"[主动消息] 代理发送工具拒绝白名单外的本地路径喵: {path}")
            return [], (
                f"messages[{index}].path is outside the allowed media directories. "
                "Use the exact path returned by a tool, or use `url` instead."
            )

        try:
            component = _build_one(Comp, kind, item)
        except Exception as e:  # noqa: BLE001 - 单个组件失败需回报给模型
            return [], f"failed to build messages[{index}]: {e}"

        if component is None:
            return [], f"messages[{index}] is missing required fields for '{kind}'."
        built.append(component)

    return built, ""


def _build_one(Comp: Any, kind: str, item: dict) -> Any:
    """按类型构造单个组件；参数不足时返回 None。"""
    text = str(item.get("text") or "").strip()
    path = str(item.get("path") or "").strip()
    url = str(item.get("url") or "").strip()

    if kind in ("plain", "text"):
        return Comp.Plain(text=text) if text else None

    if kind == "image":
        if path:
            return Comp.Image.fromFileSystem(path=path)
        if url:
            return Comp.Image.fromURL(url=url)
        return None

    if kind == "record":
        if path:
            return Comp.Record.fromFileSystem(path=path)
        if url:
            return Comp.Record.fromURL(url=url)
        return None

    if kind == "video":
        if path:
            return Comp.Video.fromFileSystem(path=path)
        if url:
            return Comp.Video.fromURL(url=url)
        return None

    if kind == "file":
        if not path and not url:
            return None
        # 优先用模型显式给出的显示名，缺失时才回退到路径/URL 的末段文件名。
        name = (
            str(item.get("name") or "").strip()
            or text
            or (path.rsplit("/", 1)[-1] if path else url.rsplit("/", 1)[-1])
        )
        if path:
            return Comp.File(name=name or "file", file=path)
        return Comp.File(name=name or "file", url=url)

    if kind in ("at", "mention_user"):
        # 官方工具用 mention_user_id；user_id 是早期版本的写法，保留兼容。
        target = str(item.get("mention_user_id") or item.get("user_id") or "").strip()
        return Comp.At(qq=target) if target else None

    return None


def _is_path_allowed(path: str, roots: tuple) -> bool:
    """判断本地路径是否落在任一允许根目录下。"""
    try:
        target = Path(path).expanduser().resolve(strict=False)
    except (OSError, ValueError):
        return False
    for root in roots:
        try:
            base = Path(root).expanduser().resolve(strict=False)
        except (OSError, ValueError):
            continue
        if target == base or target.is_relative_to(base):
            return True
    return False


def resolve_overflow_dir() -> str | None:
    """解析超大工具结果的落盘目录。

    不返回目录时框架会跳过落盘与截断，整个 MCP 大响应会直接进上下文。
    """
    if get_astrbot_temp_path is None:
        return None
    try:
        base = Path(get_astrbot_temp_path())
        target = base / OVERFLOW_DIR_NAME
        target.mkdir(parents=True, exist_ok=True)
        return str(target)
    except Exception as e:  # noqa: BLE001 - 目录不可写时退回不落盘
        logger.debug(f"[主动消息] 工具结果溢出目录不可用喵: {e}")
        return None


def resolve_media_roots(plugin: Any, event: Any = None) -> tuple[str, ...]:
    """解析代理发送工具允许访问的本地媒体根目录。

    覆盖框架临时目录（工具图片缓存、沙箱回传文件、TTS 产物）
    与会话工作区；框架路径不可用时按已解析结果降级。
    """
    roots: list[str] = []

    def _add(value: Any) -> None:
        text = str(value or "").strip()
        if text and text not in roots:
            roots.append(text)

    if get_astrbot_temp_path is not None:
        try:
            _add(get_astrbot_temp_path())
        except Exception:  # noqa: BLE001 - 单一路径失败不影响其余根目录
            logger.debug("[主动消息] 框架临时目录解析失败喵。")
    if get_astrbot_system_tmp_path is not None:
        try:
            _add(get_astrbot_system_tmp_path())
        except Exception:  # noqa: BLE001
            logger.debug("[主动消息] 系统临时目录解析失败喵。")

    # 工作区：优先按事件 UMO 解析，缺失时白名单不含工作区。
    umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
    if workspace_root is not None and umo:
        try:
            # 与框架 workspace_root() 保持同一套归一化，否则含冒号的 UMO
            # 会被当成路径片段，解析出与实际工作区不一致的目录。
            normalized = (
                normalize_umo_for_workspace(umo)
                if normalize_umo_for_workspace is not None
                else umo
            )
            _add(workspace_root(normalized))
        except Exception:  # noqa: BLE001
            logger.debug("[主动消息] 会话工作区解析失败喵。")

    return tuple(roots)


class AgentRunProbe:
    """记录代理轮次与兜底错误，供服务层判定空产出。"""

    def __init__(self, collector: EmitCollector) -> None:
        self._collector = collector
        self.error_text = ""
        self.final_response: LLMResponse | None = None
        # 按工具名排队尚未回填结果的记录：同名工具并发调用时按 FIFO 配对，
        # 避免结果被写到更早的一次调用上。
        self._open_records: dict[str, list] = {}
        # 当前正在执行的工具数：>0 表示模型请求已结束、正在跑工具。
        # 单次请求看门狗据此暂停，避免把工具执行时间算进模型等待。
        self.running_tools = 0

    async def on_agent_begin(self, run_context: Any) -> None:
        return None

    async def on_tool_start(
        self, run_context: Any, tool: FunctionTool, tool_args: dict | None
    ) -> None:
        self.running_tools += 1
        record = self._collector.begin_call(tool.name, tool_args)
        self._open_records.setdefault(tool.name, []).append(record)

    async def on_tool_end(
        self,
        run_context: Any,
        tool: FunctionTool,
        tool_args: dict | None,
        tool_result: Any,
    ) -> None:
        # 轨迹记录以 on_tool_start 为准，这里只回填结果。
        # 同名工具并发且完成顺序与启动顺序不一致时，优先按参数精确配对。
        self.running_tools = max(0, self.running_tools - 1)
        pending = self._open_records.get(tool.name) or []
        summary = _summarize_result(tool_result)
        if pending:
            target = None
            for record in pending:
                if record.result is None and record.arguments == tool_args:
                    target = record
                    break
            if target is None:
                target = next((r for r in pending if r.result is None), pending[0])
            pending.remove(target)
            target.result = summary
            return
        # 找不到配对记录（钩子缺失或顺序异常）：追加一条以免丢掉这次调用。
        self._collector.begin_call(tool.name, tool_args).result = summary

    async def on_agent_done(self, run_context: Any, llm_response: LLMResponse) -> None:
        self.final_response = llm_response
        if llm_response is not None and llm_response.role == "err":
            self.error_text = str(llm_response.completion_text or "")


def _summarize_result(result: Any) -> str:
    """把工具结果压成短文本，避免轨迹把整个 MCP 响应塞进内存。"""
    if result is None:
        return ""
    content = getattr(result, "content", None)
    if isinstance(content, list):
        parts = [getattr(item, "text", "") for item in content]
        text = " ".join(part for part in parts if part)
        return text[:500]
    return str(result)[:500]


def _global_config(plugin: Any, session_id: str) -> dict:
    """读取全局配置，并补齐框架默认值。

    框架 is_local_runtime() 在键缺失时按 local 处理，但门控规则的
    `_get_config_value` 对缺失键返回哨兵值，`in` 判定直接为 False。
    不补默认值会让只读类计算机工具在当前配置下静默消失。
    """
    context = getattr(plugin, "context", None)
    if context is None:
        return {}
    try:
        raw = context.get_config(umo=session_id) or {}
    except Exception:  # noqa: BLE001 - 配置读取失败按未配置处理
        logger.debug("[主动消息] 读取全局配置失败，工具配置门控按不满足处理喵。")
        return {}

    # 只复制顶层与需要补默认值的嵌套段。
    config = dict(raw)
    provider_settings = config.get("provider_settings")
    provider_settings = (
        dict(provider_settings) if isinstance(provider_settings, dict) else {}
    )
    provider_settings.setdefault("computer_use_runtime", DEFAULT_COMPUTER_USE_RUNTIME)
    config["provider_settings"] = provider_settings
    return config


def _builtin_tool_enabled(name: str, config: dict) -> bool:
    """按框架登记的门控规则判断内置工具在当前配置下是否可用。

    框架不会把内置工具放进 func_list，而是由主 Agent 按配置显式挂载。
    不给工具挂门控时视为可用；给了门控但不满足则跳过，避免暴露未配置
    的检索工具，让模型拿到必然失败的调用。
    """
    if not config or get_builtin_tool_config_rule is None:
        return False
    try:
        rule = get_builtin_tool_config_rule(name)
    except ImportError:
        # 内置工具模块的可选依赖缺失时无法判断门控，按不可用处理：
        # 少暴露一个工具只是能力缩水，暴露一个用不了的工具会浪费整轮。
        logger.debug(f"[主动消息] 内置工具 {name} 的门控依赖缺失，已跳过喵。")
        return False
    except Exception:  # noqa: BLE001 - 门控查询失败时不暴露该工具
        return False
    if rule is None:
        return True
    try:
        conditions = rule.evaluate(config)
    except Exception:  # noqa: BLE001 - 规则求值异常时不暴露该工具
        return False
    return bool(conditions) and all(bool(c.get("matched")) for c in conditions)


def _all_builtin_names() -> list[str]:
    """枚举框架注册的全部内置工具名，失败时回退只读集合。

    枚举注册表会全量导入内置工具模块，任一可选依赖缺失就可能整体失败；
    此时退回只读集合，至少保证 all 模式不至于退化成零内置工具。
    """
    if iter_builtin_tool_classes is None or get_builtin_tool_name is None:
        return sorted(READONLY_TOOLS)
    try:
        classes = iter_builtin_tool_classes()
    except Exception as e:  # noqa: BLE001 - 依赖缺失时降级
        logger.debug(f"[主动消息] 枚举内置工具失败，回退只读集合喵: {e}")
        return sorted(READONLY_TOOLS)

    names: list[str] = []
    for tool_cls in classes:
        try:
            name = get_builtin_tool_name(tool_cls) or ""
        except Exception:  # noqa: BLE001
            continue
        if name and name not in names:
            names.append(name)
    return sorted(names) or sorted(READONLY_TOOLS)


def _builtin_tool_names(policy: ToolPolicy, config: dict) -> list[str]:
    """按模式枚举当前配置下可用的内置工具名。

    readonly 只用预置只读集合；all 放宽到全部注册工具但仍拦危险工具；
    allowlist 只考虑用户显式登记的名字。写文件、执行命令类工具
    除非显式登记，否则永不进入该集合。
    """
    if policy.mode == MODE_READONLY:
        candidates = sorted(READONLY_TOOLS)
        # readonly 下显式登记的内置工具也要进入候选。
        for extra in policy.allowed_tools:
            if extra and extra not in candidates:
                candidates.append(extra)
    elif policy.mode == MODE_ALL:
        candidates = _all_builtin_names()
    elif policy.mode == MODE_ALLOWLIST:
        candidates = list(policy.allowed_tools)
    else:
        return []

    names: list[str] = []
    for name in candidates:
        if not name or name == PROXY_SEND_TOOL_NAME:
            continue
        if name in names:
            continue
        # 危险工具任何模式都不放开，与 ToolPolicy._accept 保持一致。
        if is_dangerous(name):
            continue
        if not _builtin_tool_enabled(name, config):
            continue
        names.append(name)
    return names


def available_tool_names(
    plugin: Any, session_id: str = "", policy: ToolPolicy | None = None
) -> list[str]:
    """读取本轮可作为候选的工具名，包含插件/MCP 工具与内置工具。

    内置工具不在 func_list 中，因此按策略模式补充候选：
    readonly 只补只读集合，all 才枚举全部注册工具。这样既不会把当前配置
    下不存在的检索工具暴露给模型，也能让 all 模式名副其实。
    """
    manager = getattr(getattr(plugin, "context", None), "provider_manager", None)
    llm_tools = getattr(manager, "llm_tools", None)
    if llm_tools is None:
        return []

    names: list[str] = []
    try:
        func_list = getattr(llm_tools, "func_list", None) or []
    except Exception:  # pragma: no cover - 防御性兜底
        func_list = []
    for tool in func_list:
        if getattr(tool, "active", True):
            name = getattr(tool, "name", "")
            if name and name not in names:
                names.append(name)

    effective_policy = policy or ToolPolicy()
    config = _global_config(plugin, session_id)
    for name in _builtin_tool_names(effective_policy, config):
        if name not in names:
            names.append(name)
    return names


def build_tool_set(
    plugin: Any, policy: ToolPolicy, session_id: str = ""
) -> tuple[ToolSet | None, list[str]]:
    """按策略装配本轮工具集。

    Returns:
        (工具集, 实际暴露的工具名列表)。无可暴露工具时工具集为 None。
    """
    if not TOOL_LOOP_SUPPORTED:
        # 框架符号缺失时 ToolSet 为 None，直接放行让上层回退单轮生成。
        return None, []

    manager = getattr(getattr(plugin, "context", None), "provider_manager", None)
    llm_tools = getattr(manager, "llm_tools", None)
    if llm_tools is None:
        logger.warning("[主动消息] 缺少 LLM 工具管理器，本轮不装配任何工具喵。")
        return None, []

    selected = policy.select(available_tool_names(plugin, session_id, policy))
    guarded = _guarded_tools(llm_tools)
    tool_set = ToolSet()
    resolved: list[str] = []
    for name in selected:
        # 优先取权限包装版本：非内置工具的 tool_permissions 由框架代理执行，
        # 直接拿原始工具会绕过 WebUI 里配置的 admin 级权限。
        tool = guarded.get(name) if guarded is not None else None
        if tool is None:
            if guarded is None and name not in _builtin_name_set():
                # 权限包装表不可用时，默认拒绝而不是回退原始工具。
                logger.warning(
                    f"[主动消息] 权限包装不可用，已拒绝暴露受保护工具 {name} 喵。"
                )
                continue
            try:
                # get_func 会退回内置工具，内置工具本身不带权限包装。
                tool = llm_tools.get_func(name)
            except Exception as e:  # noqa: BLE001 - 单个工具取用失败不应中断装配
                logger.warning(f"[主动消息] 获取工具 {name} 失败，已跳过喵: {e}")
                continue
        if tool is None:
            continue
        tool_set.add_tool(tool)
        resolved.append(name)

    return (tool_set if resolved else None), resolved


def _guarded_tools(llm_tools: Any) -> dict | None:
    """取框架包装过权限的工具表；不可用时返回 None。

    get_full_tool_set() 会把非内置工具包进 _PermissionGuardedTool，
    从而让每次调用都走 tool_permissions 校验；内置工具不在此表中，
    由调用方回退到 get_func()。

    返回 None 表示权限包装不可用，与没有可包装工具的空表区分开：
    调用方据此对非内置工具默认拒绝。
    """
    try:
        full_set = llm_tools.get_full_tool_set()
    except Exception as e:  # noqa: BLE001 - 权限包装不可用需要显式区分
        logger.debug(f"[主动消息] 获取权限包装工具集失败喵: {e}")
        return None
    if full_set is None:
        return None
    try:
        return {tool.name: tool for tool in full_set}
    except Exception:  # noqa: BLE001 - 工具集不可迭代
        return None


_BUILTIN_NAME_CACHE: frozenset[str] | None = None


def _builtin_name_set() -> frozenset[str]:
    """缓存内置工具名集合，供权限包装缺失时区分内置工具与插件工具。"""
    global _BUILTIN_NAME_CACHE
    if _BUILTIN_NAME_CACHE is None:
        _BUILTIN_NAME_CACHE = frozenset(_all_builtin_names()) | READONLY_TOOLS
    return _BUILTIN_NAME_CACHE


def finalize_tool_set(
    base: ToolSet | None,
    collector: EmitCollector,
    session_id: str,
    policy: ToolPolicy,
    allowed_roots: tuple = (),
) -> ToolSet | None:
    """在筛选结果上挂载代理发送工具，返回本轮实际使用的工具集。"""
    if not policy.exposes_send_tool:
        return base
    if not TOOL_LOOP_SUPPORTED:
        # 框架符号缺失时 ToolSet 为 None，直接返回基础集合让上层降级。
        return base

    tool_set = ToolSet()
    if base is not None:
        tool_set.merge(base)
    tool_set.add_tool(
        ProactiveEmitTool(
            collector=collector,
            current_session=session_id,
            allowed_roots=tuple(allowed_roots or ()),
        )
    )
    return tool_set


@dataclass
class AgentRunResult:
    """一次工具循环的执行结果。"""

    aborted: bool = False
    """是否被 request_stop 中止（超时 / 预算）。中止时 final 是合成提示，不可投递。"""

    final_response: LLMResponse | None = None
    """Runner 产出的最终响应，可能为 None（未产出或中断）。"""

    error_text: str = ""
    """错误轮次的文本，空串表示未发生错误。"""

    max_steps_reached: bool = False
    """是否因达到步数上限被强制收尾。"""

    budget_exceeded: bool = False
    """是否因超出整轮预算被请求中止。"""

    event_stopped: bool = False
    """是否被 LLM 前置 / 后置钩子主动终止。"""

    effective_provider: Any = None
    """循环结束时实际生效的 Provider（回退发生时与入参不同）。"""

    actual_prompt: str = ""
    """钩子处理后真正发给模型的用户提示词；为空时由调用方回落到原提示词。"""

    @property
    def completion_text(self) -> str:
        """最终响应的纯文本，读不到时返回空串。"""
        if self.final_response is None:
            return ""
        try:
            return str(self.final_response.completion_text or "").strip()
        except Exception:  # pragma: no cover - 未知响应实现
            return ""

    @property
    def is_error_response(self) -> bool:
        """最终响应是否为错误轮次。"""
        if self.final_response is None:
            return False
        return getattr(self.final_response, "role", "") == "err"


async def run_tool_loop(
    *,
    plugin: Any,
    provider: Any,
    event: Any,
    session_id: str,
    prompt: str,
    contexts: list,
    system_prompt: str,
    extra_parts: list,
    tool_set: ToolSet | None,
    collector: EmitCollector,
    policy: ToolPolicy,
    fallback_providers: list | None = None,
    model: str | None = None,
    conversation: Any = None,
    overflow_dir: str | None = None,
    total_budget_seconds: float | None = None,
    request_timeout_seconds: float | None = None,
) -> AgentRunResult:
    """装配并执行一次链式工具调用循环。

    这里刻意不使用 Context.tool_loop_agent()：那条 SDK 路径构造
    ProviderRequest 时不带 extra_user_content_parts，会丢掉 PROMPT 阶段
    生成的运行时上下文块。改用自装配方式，字段一个不丢。
    """
    if not TOOL_LOOP_SUPPORTED:
        return AgentRunResult(error_text="tool_loop_unsupported")

    # 此处提前放行，让上层回退单轮生成，而不是让校验异常击穿整轮。
    if event is None or plugin is None or getattr(plugin, "context", None) is None:
        logger.warning("[主动消息] 缺少伪事件或插件上下文，工具循环跳过喵。")
        return AgentRunResult(error_text="event_unavailable")

    probe = AgentRunProbe(collector)
    runner = None
    # 溢出目录与 read_tool 必须成对传入，否则框架会跳过超大结果落盘。
    read_tool = _resolve_read_tool(tool_set)
    if overflow_dir is not None and read_tool is None:
        # 只传目录不传回读工具时框架完全不截断，超大响应会直接进上下文；
        # 只传工具名又会让模型去调用一个本轮不存在的工具。两种情况都说明
        # 白名单里没有文件读取工具，这里显式告警，便于排查配置。
        logger.debug(
            "[主动消息] 本轮未暴露文件读取工具，超大工具结果不会被截断落盘喵。"
        )
    resolved_fallbacks = _resolve_fallback_providers(fallback_providers, provider)
    try:
        request = ProviderRequest(
            prompt=prompt,
            session_id=session_id,
            contexts=list(contexts or []),
            system_prompt=system_prompt or "",
            extra_user_content_parts=list(extra_parts or []),
            func_tool=tool_set,
            conversation=conversation,
            model=model,
        )

        # 先记下本轮挂载的代理发送工具实例：钩子后的复校验只认这一个。
        expected_emit_tool = _find_emit_tool(tool_set)

        # 与单轮生成对齐：请求前置钩子必须在 reset 之前派发，
        # reset 会把 request 的内容固化进 run_context，之后改就来不及了。
        stopped = await _dispatch_request_hooks(plugin, event, request, prompt)
        if stopped:
            logger.debug("[主动消息] LLM 前置钩子终止了工具循环请求喵。")
            return AgentRunResult(event_stopped=True)

        # 钩子可能往 func_tool 注入额外工具，按本轮策略复校验一次。
        request.func_tool = _revalidate_tool_set(
            request.func_tool, policy, expected_emit_tool
        )
        # 记录钩子处理后真正发给模型的提示词，供归档与排查使用。
        actual_prompt = (
            request.prompt
            if isinstance(request.prompt, str) and request.prompt.strip()
            else prompt
        )

        # 直接复用插件已有的伪事件，不动其 is_admin / role 语义：
        # 主动消息没有真实用户，工具鉴权按身份最小化处理。
        agent_context = AstrAgentContext(context=plugin.context, event=event)

        runner = ToolLoopAgentRunner()
        await runner.reset(
            provider=provider,
            request=request,
            run_context=AgentContextWrapper(
                context=agent_context,
                tool_call_timeout=policy.tool_call_timeout,
            ),
            tool_executor=FunctionToolExecutor(),
            agent_hooks=probe,
            streaming=policy.streaming,
            tool_schema_mode="full",
            fallback_providers=resolved_fallbacks,
            tool_result_overflow_dir=overflow_dir,
            read_tool=read_tool,
        )

        # 单次请求超时由看门狗在模型等待期间独立计时，工具执行期暂停；
        # 整轮预算仍由步进消费后置检查，外层另有硬超时兜底。
        budget_exceeded = await _consume_steps(
            runner,
            policy,
            collector,
            total_budget_seconds,
            request_timeout_seconds,
            probe,
        )
    except Exception as e:  # noqa: BLE001 - 装配与循环异常统一交上层归因
        logger.error(f"[主动消息] 工具循环执行失败喵: {type(e).__name__}: {e}")
        return AgentRunResult(
            final_response=probe.final_response,
            error_text=f"{type(e).__name__}: {e}",
        )

    final = runner.get_final_llm_resp() or probe.final_response
    max_steps_reached = not runner.done()
    aborted = bool(budget_exceeded) or _runner_aborted(runner)
    if aborted:
        final = None
    # 达到上限后框架会摘掉工具再跑一步强制收尾，这一步也会产出 agent_stats；
    # 它不属于“模型主动使用工具”的轮次，因此上限为配置步数。
    if max_steps_reached and collector.rounds > policy.max_steps:
        collector.rounds = policy.max_steps

    # 与单轮生成对齐：响应后置钩子同样需要派发，否则内容审查 /
    # 流式改写类插件在工具循环路径下完全失效。
    # 审查对象是真正要投递的内容（collector 收集的组件）。
    has_delivery = bool(getattr(collector, "components", None))
    review_response = _build_review_response(final, collector)
    if review_response is not None and not await _dispatch_response_hooks(
        plugin, event, review_response
    ):
        logger.debug("[主动消息] LLM 后置钩子终止了事件传播，丢弃本轮工具循环结果喵。")
        return AgentRunResult(
            final_response=final,
            max_steps_reached=max_steps_reached,
            budget_exceeded=budget_exceeded,
            event_stopped=True,
            effective_provider=getattr(runner, "provider", None),
            actual_prompt=actual_prompt,
            aborted=aborted,
        )
    # 审查插件可能改写或清空真实投递内容，必须回写，否则改写无效。
    if has_delivery and not _sync_reviewed_components(review_response, collector):
        # 钩子清空了待投递内容：视为抑制本轮投递。
        logger.debug("[主动消息] 响应钩子清空了投递内容，本轮按抑制处理喵。")
        return AgentRunResult(
            final_response=final,
            max_steps_reached=max_steps_reached,
            budget_exceeded=budget_exceeded,
            event_stopped=True,
            effective_provider=getattr(runner, "provider", None),
            actual_prompt=actual_prompt,
            aborted=aborted,
        )

    return AgentRunResult(
        final_response=final,
        error_text=probe.error_text,
        max_steps_reached=max_steps_reached,
        budget_exceeded=budget_exceeded,
        # Runner 内部发生回退时会替换 self.provider，据此拿到实际生效者。
        effective_provider=getattr(runner, "provider", None),
        actual_prompt=actual_prompt,
        aborted=aborted,
    )


async def _consume_steps(
    runner: Any,
    policy: ToolPolicy,
    collector: EmitCollector,
    total_budget_seconds: float | None,
    request_timeout_seconds: float | None = None,
    probe: AgentRunProbe | None = None,
) -> bool:
    """消费 Runner 的步进输出，返回是否因预算或单次请求超时触发中止。

    预算在每次 yield 之后检查并调用 request_stop()，让框架走
    _finalize_aborted_step 的收尾路径（补一条中断消息、正常 DONE），
    而不是由外层直接 cancel 协程。外层仍保留硬超时兜底。

    request_timeout_seconds 只约束模型等待这一段：探针记录当前是否
    正在执行工具，看门狗据此暂停，避免把工具耗时算进下一次模型请求。
    """
    budget = float(total_budget_seconds or 0)
    deadline = None
    if budget > 0:
        try:
            deadline = asyncio.get_running_loop().time() + budget
        except RuntimeError:  # pragma: no cover - 无事件循环的极端场景
            deadline = None

    per_request_timeout = float(request_timeout_seconds or 0) + (
        REQUEST_TIMEOUT_GRACE_SECONDS if request_timeout_seconds else 0
    )

    budget_exceeded = False
    watchdog = _RequestWatchdog(
        runner,
        per_request_timeout,
        probe=probe,
    )
    watchdog.start()
    emit_call_ids: set = set()
    try:
        async for response in runner.step_until_done(policy.max_steps):
            _track_emit_tool_call(response, emit_call_ids)
            # 代理发送工具只收集不发送，若放任循环继续，容易在收尾轮返回空输出或挂起请求。
            # 收到该工具结果且已有可投递内容时直接把循环标记为正常完成，不再发起下一轮模型请求。
            if (
                getattr(response, "type", "") == "tool_call_result"
                and collector.has_content
                and not runner.done()
                and _is_emit_tool_result(response, emit_call_ids)
            ):
                logger.debug(
                    "[主动消息] 代理发送工具已收集到可投递内容，结束后续模型往返喵。"
                )
                _complete_runner_after_emit(runner)

            # 只有 agent_stats 标记一次完整的模型往返。
            if getattr(response, "type", "") == "agent_stats":
                collector.rounds += 1
                # 一步的模型往返已结束，这里把计数归零，避免泄漏导致超时失效。
                if probe is not None:
                    probe.running_tools = 0
                watchdog.resume()

            if watchdog.expired:
                budget_exceeded = True

            if deadline is not None and not budget_exceeded:
                try:
                    expired = asyncio.get_running_loop().time() >= deadline
                except RuntimeError:  # pragma: no cover
                    expired = False
                if expired:
                    budget_exceeded = True
                    runner.request_stop()
                    logger.warning(
                        f"[主动消息] 工具循环已超出 {budget:.0f} 秒预算，"
                        "已请求优雅中止并按已收集内容收敛喵。"
                    )
    finally:
        await watchdog.stop()

    if watchdog.expired:
        budget_exceeded = True
        logger.warning(
            f"[主动消息] 单次模型请求已超出 {per_request_timeout:.0f} 秒，"
            "已请求中止并按已收集内容收敛喵。"
        )
    return budget_exceeded


def _response_json_items(response: Any) -> list[dict]:
    """从 AgentResponse 的事件链中取出所有 Json 组件的 data 字典。"""
    chain = getattr(getattr(response, "data", None), "chain", None)
    items = getattr(chain, "chain", None) or []
    return [
        item.data for item in items if isinstance(getattr(item, "data", None), dict)
    ]


def _track_emit_tool_call(response: Any, emit_call_ids: set) -> None:
    """记录代理发送工具产生的 tool_call ID，供后续 tool_call_result 配对。"""
    if getattr(response, "type", "") != "tool_call":
        return
    for data in _response_json_items(response):
        if data.get("name") == PROXY_SEND_TOOL_NAME and data.get("id") is not None:
            emit_call_ids.add(data["id"])


def _is_emit_tool_result(response: Any, emit_call_ids: set) -> bool:
    """判断当前 tool_call_result 是否属于代理发送工具。

    若框架事件里读不到 ID 配对，退回到 collector.has_content 兜底，
    避免未知格式导致永远不收尾。
    """
    ids = [
        data["id"]
        for data in _response_json_items(response)
        if "id" in data and "result" in data
    ]
    if ids and emit_call_ids:
        return any(call_id in emit_call_ids for call_id in ids)
    return True


def _complete_runner_after_emit(runner: Any) -> None:
    """将已完成代理发送的循环置为正常完成态，不触发 aborted 分支。

    Runner 在收到 tool_call_result 时仍挂起在 yield 处，恢复迭代后会先把
    工具调用与结果写回上下文再退出循环，因此不会留下孤立的工具调用记录。
    """
    try:
        transition = getattr(runner, "_transition_state", None)
        if AgentState is not None and callable(transition):
            transition(AgentState.DONE)
            return
        state_enum = type(getattr(runner, "_state", None))
        done_state = getattr(state_enum, "DONE", None)
        if done_state is not None and callable(transition):
            transition(done_state)
    except Exception:  # noqa: BLE001 - 状态切换失败交由步数上限机制兜底
        logger.debug("[主动消息] 标记工具循环完成态失败，交由步数机制收尾喵。")


class _RequestWatchdog:
    """单次模型请求的超时看门狗。"""

    POLL_INTERVAL_SECONDS = 0.5

    def __init__(
        self,
        runner: Any,
        timeout_seconds: float,
        probe: AgentRunProbe | None = None,
    ) -> None:
        self._runner = runner
        self._timeout = float(timeout_seconds or 0)
        self._probe = probe
        self._task: asyncio.Task | None = None
        self._resume = asyncio.Event()
        self.expired = False

    def start(self) -> None:
        if self._timeout <= 0:
            return
        try:
            self._task = asyncio.create_task(self._run())
        except RuntimeError:  # pragma: no cover - 无事件循环的极端场景
            self._task = None

    def resume(self) -> None:
        """模型往返完成：清掉过期标记，并通知看门狗重置本次等待的起点。"""
        self.expired = False
        if self._task is not None:
            self._resume.set()

    async def stop(self) -> None:
        task = self._task
        self._task = None
        if task is None:
            return
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass

    def _tools_running(self) -> bool:
        if self._probe is None:
            return False
        return int(getattr(self._probe, "running_tools", 0) or 0) > 0

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._timeout
        while True:
            try:
                await asyncio.wait_for(
                    self._resume.wait(), timeout=self.POLL_INTERVAL_SECONDS
                )
                # 收到模型往返结束信号：本次等待的起点更新为当前时刻。
                self._resume.clear()
                deadline = loop.time() + self._timeout
                continue
            except asyncio.TimeoutError:
                pass
            if self._tools_running():
                # 工具执行期：顺延截止时间，不计入模型等待。
                deadline = loop.time() + self._timeout
                continue
            if loop.time() < deadline:
                continue
            self.expired = True
            try:
                self._runner.request_stop()
            except Exception:  # noqa: BLE001 - 停止失败不应影响收尾
                pass
            return


def _runner_aborted(runner: Any) -> bool:
    """判断 Runner 是否被 request_stop 中止（框架提供 was_aborted 时）。"""
    if runner is None:
        return False
    probe = getattr(runner, "was_aborted", None)
    if not callable(probe):
        return False
    try:
        return bool(probe())
    except Exception:  # noqa: BLE001
        return False


class _ModelOverrideProvider:
    """给回退 Provider 注入候选声明的模型覆盖。

    unique_id 用于绕过框架 Runner 按 provider id 的去重。
    """

    def __init__(self, provider: Any, model: str, unique_id: str = "") -> None:
        self._provider = provider
        self._model = model
        self._unique_id = unique_id

    @property
    def provider_config(self) -> dict:
        config = dict(getattr(self._provider, "provider_config", {}) or {})
        if self._unique_id:
            config["id"] = self._unique_id
        return config

    def __getattr__(self, item: str) -> Any:
        return getattr(self._provider, item)

    def _inject(self, kwargs: dict) -> dict:
        if self._model and not kwargs.get("model"):
            kwargs["model"] = self._model
        return kwargs

    async def text_chat(self, **kwargs: Any) -> Any:
        return await self._provider.text_chat(**self._inject(kwargs))

    def text_chat_stream(self, **kwargs: Any) -> Any:
        return self._provider.text_chat_stream(**self._inject(kwargs))


def _resolve_fallback_providers(fallback_providers: Any, primary: Any = None) -> list:
    """把 (provider, candidate) 回退项转换为可交给 Runner 的 Provider 列表。

    候选声明了模型覆盖时用代理包装，否则原样传入。当回退项与主 Provider
    是同一实例但模型不同时，补一个唯一 id 以绕过框架的去重。
    """
    primary_id = ""
    if primary is not None:
        config = getattr(primary, "provider_config", None)
        if isinstance(config, dict):
            primary_id = str(config.get("id") or "")
    resolved: list = []
    for item in fallback_providers or []:
        if isinstance(item, (tuple, list)) and len(item) == 2:
            provider, candidate = item
        else:
            provider, candidate = item, None
        if provider is None:
            continue
        model = str(getattr(candidate, "model", "") or "") if candidate else ""
        if not model:
            resolved.append(provider)
            continue
        base_id = ""
        config = getattr(provider, "provider_config", None)
        if isinstance(config, dict):
            base_id = str(config.get("id") or "")
        unique_id = ""
        if base_id and base_id == primary_id:
            unique_id = f"{base_id}::{model}"
        resolved.append(_ModelOverrideProvider(provider, model, unique_id))
    return resolved


def _sync_reviewed_components(response: Any, collector: EmitCollector) -> bool:
    """把响应钩子改写后的消息链回写到收集器。

    Returns:
        回写后是否仍有可投递内容。False 表示钩子清空了内容，调用方应按
        抑制本轮处理，避免回退成原始正文或触发工具重跑。
    """
    if response is None:
        return bool(getattr(collector, "components", None))
    chain_obj = getattr(response, "result_chain", None)
    chain = getattr(chain_obj, "chain", None) if chain_obj is not None else None
    if isinstance(chain, list):
        collector.components = list(chain)
    return bool(collector.components)


def _find_emit_tool(tool_set: Any) -> Any:
    """取本插件本轮挂载的代理发送工具实例；不存在时返回 None。"""
    if tool_set is None or not TOOL_LOOP_SUPPORTED:
        return None
    try:
        names = list(tool_set.names())
    except Exception:  # noqa: BLE001
        return None
    for name in names:
        try:
            tool = tool_set.get_tool(name)
        except Exception:  # noqa: BLE001
            continue
        if isinstance(tool, ProactiveEmitTool):
            return tool
    return None


def _revalidate_tool_set(
    tool_set: Any, policy: ToolPolicy, expected_emit_tool: Any = None
) -> Any:
    """按本轮策略重新校验工具集，剔除钩子注入的不合规工具。"""
    if tool_set is None or not TOOL_LOOP_SUPPORTED:
        return tool_set
    try:
        names = list(tool_set.names())
        tools = [tool_set.get_tool(name) for name in names]
    except Exception:  # noqa: BLE001 - 无法枚举时保守放行原集合
        return tool_set

    allowed = set(policy.select(names))
    kept: list = []
    denied: list[str] = []
    for name, tool in zip(names, tools):
        if tool is None:
            continue
        if isinstance(tool, ProactiveEmitTool):
            # 只放行本轮挂载的实例；关闭代理发送或实例不匹配时拒绝。
            if policy.exposes_send_tool and tool is expected_emit_tool:
                kept.append(tool)
            else:
                denied.append(name)
            continue
        if name in allowed:
            kept.append(tool)
        else:
            denied.append(name)

    if not denied:
        return tool_set
    logger.warning(
        "[主动消息] 请求钩子注入了策略外工具，已剔除喵: " + "、".join(denied)
    )
    filtered = ToolSet()
    for tool in kept:
        filtered.add_tool(tool)
    return filtered


def _build_review_response(final: Any, collector: EmitCollector) -> Any:
    """构造供响应后置钩子审查的响应对象。"""
    chain = list(getattr(collector, "components", None) or [])
    if not chain:
        return final
    try:
        return LLMResponse(
            role="assistant",
            result_chain=MessageChain(chain=list(chain)),
        )
    except Exception:  # noqa: BLE001 - 构造失败退回原始响应
        return final


async def _dispatch_request_hooks(
    plugin: Any, event: Any, request: Any, prompt: str
) -> bool:
    """派发 LLM 请求前置钩子，返回是否被终止。"""
    service = getattr(plugin, "llm_service", None)
    dispatcher = getattr(service, "dispatch_llm_request_hooks", None)
    if dispatcher is None:
        return False
    try:
        stopped = await dispatcher(event, request)
    except Exception as e:  # noqa: BLE001 - 钩子异常不应击穿整轮
        logger.error(f"[主动消息] 工具循环前置钩子派发失败喵: {e}")
        # 钩子可能先注入工具再抛错，半注入状态必须整体丢弃。
        try:
            request.func_tool = None
        except Exception:  # pragma: no cover - 只读属性兜底
            pass
        return _safe_is_stopped(event)
    if stopped:
        return True
    # 钩子可能把 prompt 清空，此时回退到原始提示词，避免空请求。
    current = getattr(request, "prompt", None)
    if not (isinstance(current, str) and current.strip()):
        request.prompt = prompt
    return False


async def _dispatch_response_hooks(plugin: Any, event: Any, response: Any) -> bool:
    """派发 LLM 响应后置钩子，返回是否被终止。"""
    service = getattr(plugin, "llm_service", None)
    dispatcher = getattr(service, "dispatch_llm_response_hooks", None)
    if dispatcher is None:
        return True
    try:
        return not await dispatcher(event, response)
    except Exception as e:  # noqa: BLE001 - 钩子异常不应击穿整轮
        logger.error(f"[主动消息] 工具循环后置钩子派发失败喵: {e}")
        return True


def _safe_is_stopped(event: Any) -> bool:
    """读取事件停止状态，事件缺失或实现异常时视为未停止。"""
    if event is None:
        return False
    try:
        return bool(event.is_stopped())
    except Exception:  # noqa: BLE001
        return False


def _resolve_read_tool(tool_set: ToolSet | None) -> Any:
    """取本轮工具集中的文件读取工具，供框架落盘后回读。

    必须从本轮实际暴露的工具集里取：框架会把“用 xxx 工具读取”写进
    溢出提示，若该工具不在工具集里，模型照做只会得到 tool not found。
    """
    if tool_set is None:
        return None
    try:
        if FILE_READ_TOOL_NAME not in set(tool_set.names()):
            return None
        return tool_set.get_tool(FILE_READ_TOOL_NAME)
    except Exception:  # noqa: BLE001 - 读取工具不可用只影响溢出回读
        return None


__all__ = [
    "AgentRunProbe",
    "AgentRunResult",
    "ProactiveEmitTool",
    "available_tool_names",
    "build_tool_set",
    "finalize_tool_set",
    "resolve_media_roots",
    "resolve_overflow_dir",
    "run_tool_loop",
]
