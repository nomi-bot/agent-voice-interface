"""Offline decision model only. Object identity stands for a live server socket.
The local principal and consent are synthetic inputs, not authentication code.
"""
import shutil
import tempfile
import unittest
from pathlib import Path

from avi.core.durable_auth import AccessDenied
from avi.core.durable_store import InvalidCursor, Observation, Retention, SQLiteRunStore
from avi.core.lifecycle import AgentRunState


class Broker:
    """Serialized transitions. Bindings stand in for a committed enrollment table."""

    def __init__(self, store, bindings, clock, *, installation, current_scope):
        # SIMULATED verified external inputs. None means proof is unavailable.
        self.installation, self.current_scope = installation, current_scope
        self.store, self.bindings, self.clock = store, bindings, clock
        self.pending, self.live = {}, {}

    def request(self, socket):
        reference = object()
        self.pending[reference] = socket, self.clock() + 60
        return reference

    def approve(self, principal, reference, run, *, confirmed=False):
        binding = self.bindings.get(run)
        if not confirmed or not principal or not binding or binding[0] != principal:
            raise AccessDenied()
        socket, deadline = self.pending.pop(reference, (None, 0))
        if not socket or self.clock() >= deadline or socket in self.live:
            raise AccessDenied()
        self.check(run, binding)
        self._drop_live(run)
        self.live[socket] = run, binding, self.clock() + 120

    def revoke(self, run):
        self.pending.clear()  # No run is selected until approval.
        self._drop_live(run)

    def _drop_live(self, run):
        self.live = {s: v for s, v in self.live.items() if v[0] != run}

    def check(self, run, binding):
        _, owner, scope, installation = binding
        if not self.installation or self.installation != installation:
            raise AccessDenied()
        if not self.current_scope or self.current_scope != scope:
            raise AccessDenied()
        if self.bindings.get(run) != binding or self.store.intent(owner, run).backend_scope != scope:
            raise AccessDenied()

    def read(self, socket, run, op="attach", cursor=0):
        selected, binding, deadline = self.live.get(socket, (None, None, 0))
        if selected != run or self.clock() >= deadline or op not in ("attach", "result"):
            raise AccessDenied()
        self.check(run, binding)
        owner = binding[1]
        if op == "result":
            return self.store.result(owner, run)
        return self.store.replay(owner, run, after_cursor=cursor, include_result=True)


class Cases(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "runs.sqlite3"
        self.now = 100
        self.installation, self.scope = "install-A", "scope"
        self.bindings = {}
        self.restart()
        self.run_id, self.sibling = [self.reserve(k) for k in ("a", "b")]
        self.binding = ("account-A", "paired-A", "scope", "install-A")
        self.bindings[self.run_id] = self.binding
        self.bindings[self.sibling] = self.binding
        self.socket = object()

    def reserve(self, key):
        return self.store.reserve("paired-A", key, "task", {}, allow_new=True,
                                  backend_scope="scope").run_id

    def restart(self):
        self.store = SQLiteRunStore(self.path, clock=lambda: self.now,
                                    retention=Retention(history_limit=6))
        self.b = Broker(self.store, self.bindings, lambda: self.now,
                        installation=self.installation, current_scope=self.scope)

    def authorize(self, socket):
        ref = self.b.request(socket)
        self.b.approve("account-A", ref, self.run_id, confirmed=True)
        return ref

    def test_unbound_wrong_account_no_consent_and_stolen_reference(self):
        ref = self.b.request(self.socket)
        for who, run, yes in [(None, self.run_id, True), ("other", self.run_id, True),
                              ("account-A", self.reserve("old"), True),
                              ("account-A", self.run_id, False)]:
            self.assertRaises(AccessDenied, self.b.approve, who, ref, run, confirmed=yes)
        self.b.approve("account-A", ref, self.run_id, confirmed=True)
        for other in (object(), ref, "paired-B"):
            self.assertRaises(AccessDenied, self.b.read, other, self.run_id)
        for run in ("guess", self.sibling):
            self.assertRaises(AccessDenied, self.b.read, self.socket, run)
        for op in ("discover", "submit", "cancel", "trusted_text"):
            self.assertRaises(AccessDenied, self.b.read, self.socket, self.run_id, op)

    def test_binding_must_match_persisted_owner_and_scope(self):
        for owner, scope in (("paired-B", "scope"), ("paired-A", "wrong")):
            self.bindings[self.run_id] = ("account-A", owner, scope, "install-A")
            self.assertRaises(AccessDenied, self.authorize, object())
        self.assertEqual(self.store.intent("paired-A", self.run_id).owner, "paired-A")

    def test_explicit_revoke_invalidates_unbound_requests(self):
        refs = [self.b.request(object()) for _ in range(2)]
        self.authorize(self.socket)
        self.b.approve("account-A", refs.pop(), self.run_id, confirmed=True)
        self.assertRaises(AccessDenied, self.b.read, self.socket, self.run_id)
        self.b.revoke(self.run_id)
        self.assertRaises(AccessDenied, self.b.approve, "account-A", refs.pop(),
                          self.run_id, confirmed=True)
        self.authorize(object())

    def test_copied_state_requires_independent_continuity_and_current_scope(self):
        copied = self.path.with_name("copy.sqlite3")
        shutil.copyfile(self.path, copied)
        self.path = copied
        self.bindings = self.bindings.copy()
        for installation, scope in (("other", "scope"), ("install-A", "other"),
                                    (None, "scope"), ("install-A", None)):
            with self.subTest(installation=installation, scope=scope):
                self.installation, self.scope = installation, scope
                self.restart()
                self.assertRaises(AccessDenied, self.authorize, object())

    def test_once_rotation_expiry_revoke_and_retire(self):
        ref = self.authorize(self.socket)
        self.assertRaises(AccessDenied, self.b.approve, "account-A", ref, self.run_id, confirmed=True)
        newer = object()
        self.authorize(newer)
        self.assertRaises(AccessDenied, self.b.read, self.socket, self.run_id)
        stale = self.b.request(object())
        self.now += 120
        self.assertRaises(AccessDenied, self.b.approve, "account-A", stale, self.run_id, confirmed=True)
        self.assertRaises(AccessDenied, self.b.read, newer, self.run_id)
        self.authorize(object())
        self.b.revoke(self.run_id)
        self.assertFalse(self.b.live)
        fresh = object()
        self.authorize(fresh)
        del self.bindings[self.run_id]
        self.assertRaises(AccessDenied, self.b.read, fresh, self.run_id)
        self.assertRaises(AccessDenied, self.authorize, object())

    def test_restart_during_execution_and_interrupted_replay(self):
        r = self.run_id
        self.assertTrue(self.store.claim_dispatch(r, backend_scope="scope"))
        self.store.record_observation(r, Observation("h", AgentRunState.RUNNING, progress="one"))
        self.authorize(self.socket)
        first = self.b.read(self.socket, r).events[:2]
        pending = self.b.request(object())
        self.restart()
        self.assertRaises(AccessDenied, self.b.approve, "account-A", pending, r, confirmed=True)
        self.assertRaises(AccessDenied, self.b.read, self.socket, r)
        self.store.record_observation(r, Observation("h", AgentRunState.COMPLETED, result="done"))
        new = object()
        self.authorize(new)
        tail = self.b.read(new, r, cursor=first[-1].cursor)
        self.assertEqual([e.cursor for e in first + tail.events], list(range(1, tail.resume_cursor + 1)))
        self.assertEqual(tail.events[-1].payload["result"], "done")
        self.restart()
        again = object()
        self.authorize(again)
        self.assertEqual(self.b.read(again, r, cursor=first[-1].cursor), tail)
        self.assertFalse(self.b.read(again, r, cursor=tail.resume_cursor).events)
        self.assertRaises(InvalidCursor, self.b.read, again, r, cursor=999)
        self.assertEqual(self.b.read(again, r, "result").result, "done")

    def test_pruned_history_and_retention(self):
        r = self.run_id
        self.store.claim_dispatch(r, backend_scope="scope")
        for i in range(8):
            self.store.record_observation(r, Observation("h", AgentRunState.RUNNING, progress=str(i)))
        self.store.record_observation(r, Observation("h", AgentRunState.COMPLETED, result="done"))
        self.authorize(self.socket)
        self.assertEqual(self.b.read(self.socket, r).snapshot.result, "done")
        self.now += 3600
        self.store.prune()
        self.authorize(fresh := object())
        result = self.b.read(fresh, r, "result")
        self.assertFalse(result.retained)
        self.assertIsNone(result.result)
        self.now += 86400
        self.store.prune()
        self.assertRaises(AccessDenied, self.authorize, object())


if __name__ == "__main__":
    unittest.main()
