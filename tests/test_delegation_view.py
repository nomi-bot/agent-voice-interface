"""Offline tests for the bounded paired-workspace evidence summary."""

import unittest

from avi.core.delegation_view import DelegationViews


class Provider:
    def __init__(self, events=(), truncated=False):
        self.events = list(events)
        self.truncated = truncated

    def delegation_evidence(self):
        return {"events": self.events, "truncated": self.truncated}


class DelegationViewTests(unittest.TestCase):
    def test_interrupted_and_overlapping_sends_do_not_claim_early_audio(self):
        events = [
            {"event": "send_started", "reply": "completed", "send": 1},
            {"event": "send_started", "reply": "completed", "send": 2},
            {"event": "send_returned", "send": 1},
            {"event": "model_audio"},
            {"event": "send_failed", "send": 2},
        ]
        provider = Provider(events)
        views = DelegationViews()
        views.attach("grant", provider)
        self.assertEqual(views.read("grant"), "none")
        provider.events[-1] = {"event": "send_returned", "send": 2}
        provider.events.append({"event": "suppressed_audio"})
        self.assertEqual(views.read("grant"), "sent")
        provider.events.append({"event": "model_audio"})
        self.assertEqual(views.read("grant"), "audio")
        provider.truncated = True
        self.assertEqual(views.read("grant"), "unavailable")

    def test_last_voice_session_wins_and_old_disconnect_cannot_overwrite(self):
        views = DelegationViews(limit=2)
        old = Provider([{"event": "send_started", "reply": "completed", "send": 1},
                        {"event": "send_returned", "send": 1}])
        new = Provider()
        views.attach("one", old)
        views.attach("one", new)
        views.detach("one", old)
        self.assertEqual(views.read("one"), "none")
        views.attach("two", old)
        views.detach("two", old)
        self.assertEqual(views.read("two"), "sent")
        views.attach("three", old)
        self.assertEqual(views.read("one"), "none")
        views.attach("two", object())
        self.assertEqual(views.read("two"), "unavailable")
        self.assertEqual(len(views._entries), 2)
