import asyncio
import unittest

from avi.agents.mock import MockAgentAdapter
from avi.core.events import AgentNotification
from avi.core.orchestrator import VoiceOrchestrator
from avi.providers.base import VoiceCapabilities


class _StubVoiceProvider:
    def __init__(self, capabilities: VoiceCapabilities):
        self.capabilities = capabilities
        self.cancelled = 0
        self.injected: list[tuple[str, bool]] = []

    async def start(self) -> None: ...
    async def send_audio(self, pcm: bytes) -> None: ...
    def events(self): ...
    async def tool_result(self, call_id: str, result: dict) -> None: ...

    async def inject_context(self, text: str, *, interrupt: bool = False) -> None:
        self.injected.append((text, interrupt))

    async def cancel_response(self) -> None:
        self.cancelled += 1

    async def close(self) -> None: ...


class OrchestratorTests(unittest.IsolatedAsyncioTestCase):
    async def test_long_task_does_not_block_control_and_stopping_speech(self):
        agent = MockAgentAdapter(delay=60)
        control = VoiceOrchestrator(agent)
        try:
            async with asyncio.timeout(0.5):
                run = await control.handle({"type": "submit", "request": "long task"})
                self.assertEqual(await control.handle({"type": "ping"}), {"type": "pong"})
                await control.handle({"type": "stop_playback"})
                self.assertEqual((await agent.status(run["id"])).status, "running")
                self.assertEqual((await control.handle({"type": "cancel_response"}))["type"], "unsupported")
                cancelled = await control.handle({"type": "cancel_task", "run_id": run["id"]})
                self.assertEqual(cancelled["status"], "cancelled")
        finally:
            await agent.close()

    async def test_cancel_response_routes_to_capable_provider(self):
        agent = MockAgentAdapter(delay=60)
        provider = _StubVoiceProvider(VoiceCapabilities(response_cancellation=True))
        control = VoiceOrchestrator(agent, provider=provider)
        try:
            reply = await control.handle({"type": "cancel_response"})
            self.assertEqual(reply, {"type": "response_cancelled"})
            self.assertEqual(provider.cancelled, 1)
        finally:
            await agent.close()

    async def test_async_agent_notification_arbitration_and_turn_flush(self):
        agent = MockAgentAdapter(delay=60)
        provider = _StubVoiceProvider(VoiceCapabilities(context_injection=True))
        control = VoiceOrchestrator(
            agent,
            provider=provider,
            arbitration="wait_for_turn_complete",
            max_pending_notifications=2,
        )
        try:
            await control.on_turn_state("user_speaking")
            for idx in range(3):
                outcome = await control.notify_agent_event(
                    AgentNotification(f"run-{idx}", "completed", f"done {idx}")
                )
                self.assertEqual(outcome, "deferred")
            self.assertEqual(control.dropped_notifications, 1)
            self.assertEqual(provider.injected, [])

            flushed = await control.on_turn_state("idle")
            self.assertEqual([n.run_id for n in flushed], ["run-1", "run-2"])
            self.assertEqual(len(provider.injected), 2)
            self.assertFalse(provider.injected[0][1])

            outcome = await control.notify_agent_event(
                AgentNotification("run-3", "failed", "boom")
            )
            self.assertEqual(outcome, "injected")
            self.assertEqual(len(provider.injected), 3)
        finally:
            await agent.close()

    async def test_interrupt_and_client_only_arbitration_policies(self):
        agent = MockAgentAdapter(delay=60)
        capable = _StubVoiceProvider(VoiceCapabilities(context_injection=True))
        incapable = _StubVoiceProvider(VoiceCapabilities(context_injection=False))
        try:
            interrupting = VoiceOrchestrator(agent, provider=capable, arbitration="interrupt")
            await interrupting.on_turn_state("responding")
            self.assertEqual(
                await interrupting.notify_agent_event(AgentNotification("r1", "completed")),
                "injected",
            )
            self.assertTrue(capable.injected[0][1])

            fallback = VoiceOrchestrator(agent, provider=incapable, arbitration="wait_for_turn_complete")
            self.assertEqual(
                await fallback.notify_agent_event(AgentNotification("r2", "completed")),
                "client_only",
            )
            self.assertEqual(incapable.injected, [])
        finally:
            await agent.close()
