from collections import deque
from dataclasses import asdict
from typing import Literal

from avi.agents.base import AgentAdapter
from avi.core.events import AgentNotification, TurnArbitrationPolicy, TurnState
from avi.providers.base import VoiceProvider


def _format_notification(notification: AgentNotification) -> str:
    summary = f": {notification.summary}" if notification.summary else ""
    return f"Agent run {notification.run_id} is {notification.status}{summary}"


class VoiceOrchestrator:
    """Control-plane coordinator. Agent submission never awaits task completion."""

    def __init__(
        self,
        agent: AgentAdapter,
        *,
        provider: VoiceProvider | None = None,
        arbitration: TurnArbitrationPolicy = "wait_for_turn_complete",
        max_pending_notifications: int = 16,
    ):
        if type(max_pending_notifications) is not int or max_pending_notifications <= 0:
            raise ValueError("max_pending_notifications must be a positive integer")
        self.agent = agent
        self.provider = provider
        self.arbitration = arbitration
        self.turn_state: TurnState = "idle"
        self._pending_notifications: deque[AgentNotification] = deque(
            maxlen=max_pending_notifications
        )
        self.dropped_notifications = 0

    @staticmethod
    def message_type(message: dict) -> str:
        if not isinstance(message, dict):
            raise ValueError("Expected a JSON object")
        kind = message.get("type")
        if not isinstance(kind, str):
            raise ValueError("type must be a string")
        return kind

    async def handle(self, message: dict) -> dict:
        kind = self.message_type(message)
        if kind == "ping":
            return {"type": "pong"}
        if kind == "submit":
            request = message.get("request")
            if not isinstance(request, str):
                raise ValueError("request must be a string")
            return {"type": "run", **asdict(await self.agent.submit(request))}
        if kind in {"status", "cancel_task"}:
            run_id = message.get("run_id")
            if not isinstance(run_id, str):
                raise ValueError("run_id must be a string")
            supported = (
                self.agent.capabilities.status
                if kind == "status"
                else self.agent.capabilities.cancellation
            )
            if not supported:
                return {"type": "unsupported", "operation": kind}
            operation = self.agent.status if kind == "status" else self.agent.cancel
            return {"type": "run", **asdict(await operation(run_id))}
        if kind == "stop_playback":
            return {"type": "stop_playback"}
        if kind == "cancel_response":
            if self.provider is not None and self.provider.capabilities.response_cancellation:
                await self.provider.cancel_response()
                return {"type": "response_cancelled"}
            return {"type": "unsupported", "operation": kind}
        raise ValueError("Unknown message type")

    def _can_inject(self) -> bool:
        return (
            self.arbitration != "client_only"
            and self.provider is not None
            and self.provider.capabilities.context_injection
        )

    async def notify_agent_event(
        self, notification: AgentNotification
    ) -> Literal["injected", "deferred", "client_only"]:
        """Route an async AgentRun update according to capability and turn state."""
        if not self._can_inject():
            return "client_only"
        assert self.provider is not None
        if self.turn_state == "idle" or self.arbitration == "interrupt":
            await self.provider.inject_context(
                _format_notification(notification),
                interrupt=(self.arbitration == "interrupt" and self.turn_state != "idle"),
            )
            return "injected"
        if len(self._pending_notifications) == self._pending_notifications.maxlen:
            self.dropped_notifications += 1
        self._pending_notifications.append(notification)
        return "deferred"

    async def on_turn_state(self, state: TurnState) -> list[AgentNotification]:
        """Update active turn state and flush deferred notifications when idle."""
        self.turn_state = state
        if state != "idle" or not self._pending_notifications or not self._can_inject():
            return []
        assert self.provider is not None
        flushed: list[AgentNotification] = []
        while self._pending_notifications:
            notification = self._pending_notifications.popleft()
            await self.provider.inject_context(_format_notification(notification), interrupt=False)
            flushed.append(notification)
        return flushed
