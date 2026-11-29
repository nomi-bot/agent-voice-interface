"""Deterministic acceptance semantics without Gemini credentials or audio devices."""
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import httpx

EVIDENCE = Path(__file__).resolve().parents[1] / "docs/roadmap/delivery/evidence"
sys.path.insert(0, str(EVIDENCE))
import spoken_cohort as cohort
sys.path.remove(str(EVIDENCE))


class CohortTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.plan = {"cases": cohort.cases(20, "all"), "expected_answer": "42", "avi_revision": "test",
                     "hermes_revision": "pin", "gemini_model": "test", "fixture_sha256": "hash"}
        cohort.save(self.folder / "plan.json", self.plan)
        self.ok = dict(
            attempted=True, status="transport_and_run_evidence_observed", session_submissions=1,
            exact_query_submissions=1, backend_completed_with_result=True, expected_retained_result=True,
            delegation_reply_acknowledged=True, result_tool_reply_acknowledged=True,
            pcm_bytes_after_observed_result_ack=640, exact_model_requests=1, total_model_requests=1,
            advertised_model_tools=0, clip_sha256=hashlib.sha256(b"clip").hexdigest(),
        )

    def positive(self, n, row, verdict=None):
        name = f"positive-{n:02d}"
        cohort.save(self.folder / (name + ".json"), row)
        (self.folder / (name + ".wav")).write_bytes(b"clip")
        if verdict:
            cohort.review(SimpleNamespace(output=self.folder, trial=name, verdict=verdict))

    def negatives(self):
        cohort.save(self.folder / "deny-01.json", dict(attempted=True, status="denial_observed",
                    unbound_exact_tool_acknowledgements=1, session_submissions=0, total_model_requests=0))
        cohort.save(self.folder / "fail-01.json", dict(attempted=True, status="upstream_failure_observed",
                    confirmed_upstream_failure=True, exact_query_submissions=1, session_submissions=1,
                    exact_model_requests=1, total_model_requests=1))

    def test_exact_95_percent_and_incomplete_cohort(self):
        for n in range(1, 20):
            self.positive(n, self.ok, "correct")
        self.negatives()
        report = cohort.summary(self.folder)
        self.assertEqual(report["positive"]["correct_over_attempted"], 1)
        self.assertFalse(report["all_gates_passed"])
        # Even a crash before recording machine evidence is an attempted failure.
        self.positive(20, {"attempted": True, "status": "incomplete"})
        report = cohort.summary(self.folder)
        self.assertEqual(report["positive"]["correct_over_attempted"], .95)
        self.assertTrue(report["all_gates_passed"])
        (self.folder / "positive-01.wav").write_bytes(b"changed")
        self.assertFalse(cohort.summary(self.folder)["all_gates_passed"])

    def test_pending_spoken_review_cannot_pass_and_negatives_do_not_inflate_rate(self):
        for n in range(1, 20):
            self.positive(n, self.ok, "correct")
        self.positive(20, self.ok)
        self.negatives()
        report = cohort.summary(self.folder)
        self.assertEqual(report["positive"]["attempted"], 20)
        self.assertEqual(report["positive"]["awaiting_review"], 1)
        self.assertFalse(report["all_gates_passed"])
        result = cohort.review(SimpleNamespace(output=self.folder, trial="positive-20", verdict="incorrect"))
        self.assertTrue(result["all_gates_passed"])
        self.assertEqual(result["positive"]["correct"], 19)
        with self.assertRaisesRegex(ValueError, "review_already"):
            cohort.review(SimpleNamespace(output=self.folder, trial="positive-20", verdict="correct"))
        (self.folder / "fail-01.json").unlink()
        self.assertFalse(cohort.summary(self.folder)["all_gates_passed"])

    def test_false_machine_evidence_and_accidental_denial_excluded(self):
        for changes in ({"expected_retained_result": False}, {"exact_model_requests": 2},
                        {"total_model_requests": 2}, {"session_submissions": 2}, {"advertised_model_tools": 1},
                        {"pcm_bytes_after_observed_result_ack": 0}, {"delegation_reply_acknowledged": False}):
            with self.subTest(changes=changes):
                self.assertFalse(cohort.positive_evidence({**self.ok, **changes}))
        self.assertFalse(cohort.negative_passed("denial", dict(status="denial_observed",
                         session_submissions=0, total_model_requests=0, unbound_exact_tool_acknowledgements=0)))
        self.assertIsNone(cohort.summary(self.folder)["positive"]["correct_over_attempted"])

    def test_loopback_model_counts_actual_controlled_attempts(self):
        with cohort.upstream.model_server({"allowed": "42", "failure": None}) as model, httpx.Client(
            base_url=f"http://127.0.0.1:{model.server_port}", trust_env=False,
        ) as client:
            for query, code in (("allowed", 200), ("failure", 400), ("unplanned", 400)):
                response = client.post("/v1/chat/completions", json={"messages": [{"role": "user", "content": query}]})
                self.assertEqual(response.status_code, code)
                if code == 200:
                    self.assertEqual(response.json()["choices"][0]["message"]["content"], "42")
            self.assertEqual(model.calls, {"allowed": 1, "failure": 1, "unplanned": 1})

    def test_resume_skips_previously_reserved_trial_after_interruption(self):
        src = self.folder / "fixtures"
        src.mkdir()
        (src / "manifest.json").write_text("{}")
        dest = self.folder / "round"
        args = SimpleNamespace(live=True, fixtures=src, output=dest, hermes_checkout=self.folder,
                               avi_python=Path(sys.executable), positive_count=2, group="positive", resume=False)
        calls = []
        def attempt(folder, trial, *unused):
            calls.append(trial)
            cohort.save(folder / (trial + ".json"), {"attempted": True, "status": "incomplete"})
            if trial == "positive-01":
                raise KeyboardInterrupt
        with patch.dict(os.environ, {"GEMINI_API_KEY": "fixture", "GEMINI_LIVE_MODEL": "test"}), \
             patch.object(cohort, "fixtures", return_value=(None, None, "42")), \
             patch.object(cohort.platform, "python_version", return_value="3.14.10"), \
             patch.object(cohort.subprocess, "check_output", return_value=cohort.upstream.HERMES_COMMIT), \
             patch.object(cohort, "attempt", side_effect=attempt):
            with self.assertRaises(KeyboardInterrupt):
                cohort.run(args)
            self.assertEqual(cohort.summary(dest)["positive"]["attempted"], 1)
            args.resume = True
            report, code = cohort.run(args)
        self.assertEqual(code, 0)
        self.assertEqual(calls, ["positive-01", "positive-02"])
        self.assertEqual(report["positive"]["attempted"], 2)
        self.assertFalse(report["all_gates_passed"])
