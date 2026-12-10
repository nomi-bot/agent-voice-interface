"""Bounded, grant-scoped summaries of local voice adapter observations."""

from collections import OrderedDict


class DelegationViews:
    def __init__(self, limit=16):
        self._limit = limit
        self._entries = OrderedDict()

    def attach(self, connection, provider):
        self._entries.pop(connection, None)
        if callable(getattr(provider, "delegation_evidence", None)):
            self._entries[connection] = (provider, None)
        else:
            self._entries[connection] = (None, "unavailable")
        while len(self._entries) > self._limit:
            self._entries.popitem(last=False)

    def detach(self, connection, provider):
        entry = self._entries.get(connection)
        if entry and entry[0] is provider:
            self._entries[connection] = (None, self._provider_state(provider))

    def read(self, connection):
        entry = self._entries.get(connection)
        if entry is None:
            return "none"
        provider, state = entry
        return self._provider_state(provider) if provider else state

    def _provider_state(self, provider):
        try:
            return self._summarize(provider.delegation_evidence())
        except Exception:
            return "unavailable"

    @staticmethod
    def _summarize(evidence):
        if not isinstance(evidence, dict) or evidence.get("truncated"):
            return "unavailable"
        events = evidence.get("events")
        if not isinstance(events, list):
            return "unavailable"
        current_send = None
        state = "none"
        for row in events:
            if not isinstance(row, dict):
                return "unavailable"
            if row.get("event") == "send_started":
                current_send = row.get("send") if row.get("reply") == "completed" else None
                state = "none"
            elif row.get("event") == "send_returned" and row.get("send") == current_send and current_send is not None:
                state = "sent"
            elif row.get("event") == "model_audio" and state == "sent":
                state = "audio"
        return state
