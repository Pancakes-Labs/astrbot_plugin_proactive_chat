"""只使用本地合成事件；不接入模型、平台或调度服务。"""

import asyncio
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock

from astrbot.core.platform.astr_message_event import current_message_event
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.platform_metadata import PlatformMetadata

from ..core.adapters.astrbot_event import ProactiveMessageEvent
from ..core.domain.domain_enums import HookPoint, StageResult
from ..core.domain.session_key import SessionKey
from ..core.features.context.conversation_source import ContextStage
from ..core.pipeline.flow_orchestrator import FlowOrchestrator
from ..core.pipeline.hook_registry import HookRegistry
from ..core.pipeline.pipeline_runner import PipelineRunner


class EventContextTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.inherited = object()
        token = current_message_event.set(self.inherited)
        self.addCleanup(current_message_event.reset, token)
        self.prepared = []
        self.observed = []

    async def run_turn(self, target, *, cancel=False, missing=False):
        session = f"test:FriendMessage:{target}"
        event = ProactiveMessageEvent(
            plugin=None,
            platform_meta=PlatformMetadata("test", "test", "test"),
            session_id=session,
            target_id=target,
            self_id="bot",
            message_type=MessageType.FRIEND_MESSAGE,
        )
        event.cleanup_temporary_local_files = Mock()

        async def resolve(session_id):
            self.prepared.append(current_message_event.get())
            return SimpleNamespace(
                session_id=session_id, conversation_id="test", conversation=None
            )

        async def observe(ctx):
            await asyncio.sleep(0)
            self.observed.append((ctx.event, current_message_event.get()))
            if cancel:
                raise asyncio.CancelledError
            return StageResult.STOP

        plugin = SimpleNamespace(
            session_service=SimpleNamespace(
                normalize_session_id=str, build_session_key=SessionKey.parse
            ),
            config_service=SimpleNamespace(get_session_config=lambda _: {}),
            context_service=SimpleNamespace(
                conversation_resolver=SimpleNamespace(resolve=resolve),
                get_context_settings=lambda _: {},
                load_context_blocks=AsyncMock(return_value=([], {}, False, False)),
                source_registry=SimpleNamespace(names=lambda: []),
            ),
            sender_service=SimpleNamespace(
                build_proactive_event=lambda _: None if missing else event
            ),
            session_data={},
            last_message_times={},
            telemetry=None,
        )
        flow = FlowOrchestrator(plugin)
        hooks = HookRegistry()
        hooks.register(ContextStage(flow))
        hooks.register(SimpleNamespace(hook=HookPoint.DELIBERATE, run=observe))
        flow._runner = PipelineRunner(hooks)
        if cancel:
            with self.assertRaises(asyncio.CancelledError):
                await flow.run(session)
        else:
            await flow.run(session)
        self.assertIs(current_message_event.get(), self.inherited)
        if missing:
            event.cleanup_temporary_local_files.assert_not_called()
        else:
            event.cleanup_temporary_local_files.assert_called_once_with()

    async def test_missing_event_does_not_expose_previous_turn(self):
        await self.run_turn("missing", missing=True)
        self.assertEqual(self.prepared, [None])
        self.assertEqual(self.observed, [(None, None)])

    async def test_concurrent_turns_and_cancellation(self):
        await asyncio.gather(
            self.run_turn("first"), self.run_turn("second", cancel=True)
        )
        self.assertEqual(self.prepared, [None, None])
        self.assertEqual(len(self.observed), 2)
        for explicit, implicit in self.observed:
            self.assertIs(implicit, explicit)
