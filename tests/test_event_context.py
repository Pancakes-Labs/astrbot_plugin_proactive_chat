"""只使用本地合成事件；不接入模型、平台或调度服务。"""

import asyncio
from contextvars import ContextVar
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from astrbot.core.platform import astr_message_event as host_events
from astrbot.core.platform.astr_message_event import current_message_event
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.platform_metadata import PlatformMetadata
from astrbot.core.utils.active_event_registry import active_event_registry

from ..core.adapters.astrbot_event import ProactiveMessageEvent, proactive_event_context
from ..core.domain.domain_enums import HookPoint, StageResult
from ..core.domain.session_key import SessionKey
from ..core.features.context.conversation_source import ContextStage
from ..core.features.deliver.split_delivery import DeliverStage
from ..core.pipeline.flow_orchestrator import FlowOrchestrator
from ..core.pipeline.hook_registry import HookRegistry
from ..core.pipeline.pipeline_runner import PipelineRunner
from ..core.services import sender_service
from ..core.services.scheduler_service import SchedulerService


class EventContextTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.inherited = object()
        token = current_message_event.set(self.inherited)
        self.addCleanup(current_message_event.reset, token)
        self.prepared = []
        self.observed = []

    def make_flow(self, target, observe):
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
                session_id=session_id,
                conversation_id="test",
                conversation=None,
                created=False,
            )

        plugin = SimpleNamespace(
            session_service=SimpleNamespace(
                normalize_session_id=str,
                build_session_key=SessionKey.parse,
                get_session_log_str=lambda *_: "test",
            ),
            config_service=SimpleNamespace(
                get_session_config=lambda _: {"enabled": True}
            ),
            context_service=SimpleNamespace(
                conversation_resolver=SimpleNamespace(resolve=resolve),
                get_context_settings=lambda _: {},
                load_context_blocks=AsyncMock(return_value=([], {}, False, False)),
                source_registry=SimpleNamespace(names=lambda: []),
            ),
            session_data={},
            last_message_times={},
            telemetry=None,
        )
        plugin.sender_service = sender_service.SenderService(plugin)
        flow = FlowOrchestrator(plugin)
        hooks = HookRegistry()
        hooks.register(ContextStage(flow))
        hooks.register(SimpleNamespace(hook=HookPoint.DELIBERATE, run=observe))
        hooks.register(DeliverStage(flow))
        flow._runner = PipelineRunner(hooks)
        return flow, session, event

    async def run_turn(self, target, *, cancel=False, missing=False):
        async def observe(ctx):
            await asyncio.sleep(0)
            self.observed.append((ctx.event, current_message_event.get()))
            if cancel:
                raise asyncio.CancelledError
            return StageResult.STOP

        flow, session, event = self.make_flow(target, observe)
        flow.plugin.sender_service.build_proactive_event = Mock(
            return_value=None if missing else event
        )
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

    async def test_delivery_event_lifetime(self):
        for created_at, failure in [
            ("context", None),
            ("delivery", None),
            ("delivery", ValueError),
            ("delivery", asyncio.CancelledError),
            ("never", None),
        ]:
            with self.subTest(created_at=created_at, failure=failure):
                await self.check_delivery(created_at, failure)

    async def check_delivery(self, created_at, failure):
        async def generate(ctx):
            ctx.outcome = SimpleNamespace(has_content=True, text="test", chain=[])
            return StageResult.CONTINUE

        flow, session, event = self.make_flow("delivery", generate)
        sender = flow.plugin.sender_service
        builds = {"context": [event], "delivery": [None, event], "never": [None, None]}
        sender.build_proactive_event = Mock(side_effect=builds[created_at])
        aborted = AsyncMock()
        flow._runner.set_abort_handler(aborted)
        seen = []

        def record(stage, explicit):
            seen.append(
                (
                    stage,
                    explicit,
                    current_message_event.get(),
                    event in active_event_registry._events.get(session, ()),
                )
            )

        async def dispatch(explicit, hook):
            record(hook, explicit)
            return False

        async def send(_chain):
            record("send", event)
            if failure:
                raise failure()
            return True

        async def direct(*args):
            record("direct", None)
            return True

        event.send = send
        sender.send_chain_direct = direct
        with patch.object(sender_service, "dispatch_event_hook", dispatch):
            if failure is asyncio.CancelledError:
                with self.assertRaises(asyncio.CancelledError):
                    await flow.run(session)
            else:
                await flow.run(session)
        self.assertIs(current_message_event.get(), self.inherited)
        self.assertNotIn(session, active_event_registry._events)
        self.assertEqual(
            sender.build_proactive_event.call_count, len(builds[created_at])
        )
        aborted.assert_not_awaited()
        if created_at == "never":
            self.assertEqual(seen, [("direct", None, None, False)])
            event.cleanup_temporary_local_files.assert_not_called()
            return
        expected = [sender_service.EventType.OnDecoratingResultEvent, "send"]
        if failure is ValueError:
            # 事件发送失败后仍在同一个作用域内执行平台直发兜底。
            expected.append("direct")
        if failure is not asyncio.CancelledError:
            expected.append(sender_service.EventType.OnAfterMessageSentEvent)
        self.assertEqual([row[0] for row in seen], expected)
        for stage, explicit, implicit, active in seen:
            if stage != "direct":
                self.assertIs(explicit, event)
            self.assertIs(implicit, event)
            self.assertTrue(active)
        event.cleanup_temporary_local_files.assert_called_once_with()

    async def test_detached_tasks_do_not_keep_completed_event(self):
        # 走真实的两条流水补写路径和 CONTEXT 遥测入口。让子任务等到父作用域
        # 结束后再读隐式事件，检查创建任务时复制的上下文，而不是父任务的值。
        release = asyncio.Event()
        marker = ContextVar("marker", default=None)
        marker.set("keep")
        tasks = []
        seen = []

        async def background(kind):
            await release.wait()
            seen.append((kind, current_message_event.get(), marker.get()))

        async def persist(session_id, chain, via_core_api=False):
            await background("core" if via_core_api else "platform")

        async def observe(ctx):
            sender._schedule_history_persist(ctx.session_id, None)
            await sender.send_chain_via_core_api(ctx.session_id, None)
            self.observed.append(current_message_event.get())
            return StageResult.STOP

        flow, session, event = self.make_flow("history", observe)
        plugin = flow.plugin
        plugin.context = SimpleNamespace(send_message=AsyncMock(return_value=True))
        plugin.telemetry = SimpleNamespace(
            enabled=True, track_feature=lambda *_: background("telemetry")
        )
        plugin._track_task = plugin._track_detached_task = tasks.append
        sender = plugin.sender_service
        sender.build_proactive_event = Mock(return_value=event)
        sender.persist_proactive_message_to_platform_history = persist
        await flow.run(session)
        release.set()
        await asyncio.gather(*tasks)
        event.cleanup_temporary_local_files.assert_called_once_with()
        self.assertIs(current_message_event.get(), self.inherited)
        self.assertEqual(self.observed, [event])
        self.assertCountEqual(
            seen, [(kind, None, "keep") for kind in ("core", "platform", "telemetry")]
        )

    async def test_legacy_host_event_cleanup(self):
        # 旧版没有 event_context；同时覆盖保留了 ContextVar 的兼容宿主。
        for has_current in (False, True):
            with (
                self.subTest(has_current=has_current),
                patch.object(host_events, "event_context"),
                patch.object(
                    host_events, "current_message_event", current_message_event
                ),
            ):
                del host_events.event_context
                if not has_current:
                    del host_events.current_message_event
                _, session, event = self.make_flow("legacy", None)
                with self.assertRaises(asyncio.CancelledError):
                    with proactive_event_context(event):
                        if has_current:
                            self.assertIs(current_message_event.get(), event)
                        self.assertIn(
                            event, active_event_registry._events.get(session, ())
                        )
                        raise asyncio.CancelledError
                self.assertNotIn(session, active_event_registry._events)
                self.assertIs(current_message_event.get(), self.inherited)
                event.cleanup_temporary_local_files.assert_called_once_with()

    async def test_timer_registered_inside_turn_does_not_keep_event(self):
        flow, session, event = self.make_flow("timer", None)
        plugin = flow.plugin
        plugin.group_timers = {}
        plugin.silence_baselines = {}
        plugin.config_service.get_session_config = lambda _: {
            "enabled": True,
            "group_silence_settings": {"idle_minutes": 0},
        }
        service = SchedulerService(plugin)
        observed = asyncio.get_running_loop().create_future()

        async def callback(*args, **kwargs):
            observed.set_result(current_message_event.get())

        service.handle_group_silence_callback = callback
        tasks = []
        plugin._track_task = tasks.append
        with proactive_event_context(event):
            await service.reset_group_silence_timer(session)
            self.assertIs(current_message_event.get(), event)
        self.assertIsNone(await asyncio.wait_for(observed, timeout=2))
        await asyncio.gather(*tasks)
        self.assertIs(current_message_event.get(), self.inherited)

    async def test_legacy_cleanup_error_still_unregisters_and_resets(self):
        _, session, event = self.make_flow("error", None)
        event.cleanup_temporary_local_files.side_effect = RuntimeError("cleanup")
        with patch.object(host_events, "event_context"):
            del host_events.event_context
            with self.assertRaisesRegex(RuntimeError, "cleanup"):
                with proactive_event_context(event):
                    self.assertIs(current_message_event.get(), event)
        self.assertNotIn(session, active_event_registry._events)
        self.assertIs(current_message_event.get(), self.inherited)
        event.cleanup_temporary_local_files.assert_called_once_with()
