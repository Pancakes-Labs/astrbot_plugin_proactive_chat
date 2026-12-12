"""上下文来源注册表（服务层）。

放在 services 而不是 features，是因为注册表要被 ContextService 持有，
而 features 会反向依赖 services；留在 features 会形成循环导入。

按 source_mode 解析出需要参与本次加载的来源集合，并行执行各来源的
load，并汇总 ContextBlock 与来源元信息。

约定：
1. 注册表本身不含任何业务分支，模式到来源的映射完全由 MODE_PRESETS 决定。
2. 各来源必须只读、可重入，注册表会并发调用。
3. 单个来源抛异常不击穿整条链路，只记录到元信息里。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from astrbot.api import logger

from ..domain.context_block import BlockKind, ContextBlock
from ..domain.context_source import (
    MODE_PRESETS,
    ContextLoadRequest,
    ContextSource,
    resolve_mode_set,
)

# 汇总来源元信息时要跳过的块字段
_META_SKIP_KEYS = frozenset({"order", "persona", "begin_dialogs", "failed"})


class ContextSourceError(Exception):
    """必需上下文来源加载失败。

    单独定义类型，让阶段层能把这种失败与其它异常区分开，
    并沿用旧实现的放弃本轮 + 重新调度语义。
    """

    def __init__(self, failures: list[str]) -> None:
        self.failures = list(failures)
        super().__init__("；".join(failures))


class ContextSourceRegistry:
    """收集并调度上下文来源。"""

    def __init__(self, sources: list[ContextSource] | None = None) -> None:
        self._sources: dict[str, ContextSource] = {}
        if sources:
            self.register_all(sources)

    # ------------------------------------------------------------------
    # 注册
    # ------------------------------------------------------------------
    def register(self, source: ContextSource) -> None:
        """注册单个来源；同名覆盖旧实现，便于功能开关式替换。"""
        name = str(getattr(source, "name", "") or "")
        if not name:
            logger.warning("[主动消息] 上下文来源缺少 name，已忽略喵。")
            return
        self._sources[name] = source

    def register_all(self, sources: list[ContextSource]) -> None:
        for source in sources:
            self.register(source)

    def get(self, name: str) -> ContextSource | None:
        return self._sources.get(name)

    def names(self) -> list[str]:
        return list(self._sources)

    # ------------------------------------------------------------------
    # 自检
    # ------------------------------------------------------------------
    def validate(self) -> list[str]:
        """启动期自检，返回问题列表（空表示通过）。

        这里只做结构校验，不执行任何来源。
        """
        problems: list[str] = []

        for name in MODE_PRESETS:
            for source_name in MODE_PRESETS[name]:
                if source_name not in self._sources:
                    problems.append(f"模式 {name} 引用了未注册的来源 {source_name}")

        # 注册了但没被任何模式引用的来源永远不会执行，属于最容易忽略的配置错误。
        used_names = {name for preset in MODE_PRESETS.values() for name in preset}

        producible: set[BlockKind] = set()
        for name, source in self._sources.items():
            kinds = tuple(getattr(source, "kinds", ()) or ())
            if not kinds:
                problems.append(f"来源 {name} 未声明 kinds")
            else:
                producible.update(kinds)
            loader = getattr(source, "load", None)
            if not callable(loader):
                problems.append(f"来源 {name} 缺少 load 方法")
            if name not in used_names:
                problems.append(
                    f"来源 {name} 未参与任何模式预设，新增后需在 MODE_PRESETS 中引用"
                )

        if self._sources and not producible & {
            BlockKind.STABLE_HISTORY,
            BlockKind.TEMP_REFERENCE,
        }:
            problems.append("没有任何来源产出可供模型参考的历史或临时材料")

        return problems

    # ------------------------------------------------------------------
    # 调度
    # ------------------------------------------------------------------
    def resolve(self, source_mode: str, session_type: str = "") -> list[ContextSource]:
        """按模式预设返回有序来源列表，未注册的条目会被跳过。"""
        resolved: list[ContextSource] = []
        for name in resolve_mode_set(source_mode, session_type):
            source = self._sources.get(name)
            if source is not None:
                resolved.append(source)
        resolved.sort(key=lambda s: getattr(s, "order", 100))
        return resolved

    async def load(
        self,
        request: ContextLoadRequest,
        source_mode: str,
        session_type: str = "",
    ) -> tuple[list[ContextBlock], dict[str, dict[str, Any]]]:
        """并行加载指定模式的全部来源。

        Returns:
            (上下文块列表, 各来源元信息)

        Raises:
            ContextSourceError: 任一需求来源加载失败。
        """
        sources = self.resolve(source_mode, session_type)
        if not sources:
            logger.warning(
                f"[主动消息] 模式下没有任何可用上下文来源，mode={source_mode} 喵。"
            )
            return [], {}

        started = time.perf_counter()
        results = await asyncio.gather(
            *(self._load_one(source, request) for source in sources)
        )

        blocks: list[ContextBlock] = []
        meta: dict[str, dict[str, Any]] = {}
        failures: list[str] = []
        for source, (source_blocks, source_meta) in zip(sources, results):
            blocks.extend(source_blocks)
            meta[source.name] = source_meta
            # 只认 failed 标志：required 表示来源是必需的，正常成功时也会带，
            # 拿它判失败会让每一轮都被误判为异常。
            if source_meta.get("failed"):
                failures.append(
                    f"{source.name}: {source_meta.get('error') or '加载失败'}"
                )

        # 必需来源失败时不能让空块冒充正常结果，否则会静默丢掉人格或历史。
        if failures:
            raise ContextSourceError(failures)

        meta["_total"] = {
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 1)
        }
        return blocks, meta

    @staticmethod
    async def _load_one(
        source: ContextSource,
        request: ContextLoadRequest,
    ) -> tuple[list[ContextBlock], dict[str, Any]]:
        """执行单个来源，异常降级为一条元信息而不是中断其它来源。"""
        started = time.perf_counter()
        order = int(getattr(source, "order", 100) or 0)
        required = bool(getattr(source, "required", False))
        try:
            raw_blocks = await source.load(request)
        except Exception as e:  # noqa: BLE001 - 单来源失败不应击穿其它来源
            logger.warning(f"[主动消息] 上下文来源 {source.name} 加载失败喵: {e}")
            failure_meta: dict[str, Any] = {
                "error": str(e),
                "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
            }
            # 必需来源失败才需要上抛；非必需来源继续降级为空块。
            if required:
                failure_meta["failed"] = True
            return [], failure_meta

        blocks = [block for block in (raw_blocks or []) if block is not None]
        # order 由注册表统一注入，来源自身无需关心排序。
        for block in blocks:
            if not block.source:
                block.source = source.name
            block.metadata.setdefault("order", order)

        # 来源自身的统计（注入条数、最后发言时间等）写在块 metadata 上，
        # 必须汇总回调用方，否则历史策略与提示词能力会一律读成 0。
        meta: dict[str, Any] = {"blocks": len(blocks)}
        for block in blocks:
            for key, value in block.metadata.items():
                if key in _META_SKIP_KEYS:
                    continue
                meta.setdefault(key, value)
        meta["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 1)
        # 成功路径绝不写 failed，避免被 load 误判为失败。
        if required:
            meta["required"] = True
        return blocks, meta


__all__ = ["ContextSourceError", "ContextSourceRegistry"]
