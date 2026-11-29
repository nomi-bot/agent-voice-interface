"""Run and score prerecorded Gemini speech against isolated, pinned Hermes gateways."""
import argparse
import asyncio
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import platform
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import wave

import probe_hermes_avip as bridge
import probe_hermes_runs as upstream
import probe_spoken_delegation as speech


FULL_SIZE = 20
FILES = {
    "positive": ("query.txt", "command.wav"),
    "denial": ("denied-query.txt", "denied-command.wav"),
    "upstream_failure": ("failure-query.txt", "failure-command.wav"),
}
VERDICTS = ("correct", "incorrect", "indeterminate")


def read(path):
    return json.loads(path.read_text())


def save(path, data):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
        json.dump(data, stream, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(stream.name, path)


def fixtures(folder):
    manifest = read(folder / "manifest.json")
    samples = {}
    for name in ["followup.wav", *(entry[1] for entry in FILES.values())]:
        file = folder / name
        if sha256(file.read_bytes()).hexdigest() != manifest["audio"][name]["sha256"]:
            raise ValueError("fixture_audio_digest_mismatch")
        samples[name] = speech.speech(file)
    queries = {}
    for group, (filename, _) in FILES.items():
        query = (folder / filename).read_text().rstrip("\r\n")
        if not speech.valid_read_only_query(query) or manifest["queries"][filename] != query:
            raise ValueError("fixture_query_mismatch")
        queries[group] = query
    expected = manifest["expected_answer"]
    if len(set(queries.values())) != len(FILES) or not isinstance(expected, str) or not expected.strip():
        raise ValueError("invalid_fixture_answers")
    return samples, queries, expected


def cases(size, group):
    if not 1 <= size <= FULL_SIZE:
        raise ValueError("positive_count_out_of_range")
    result = {}
    if group != "negative":
        result.update({f"positive-{i:02d}": "positive" for i in range(1, size + 1)})
    if group != "positive":
        result.update({"deny-01": "denial", "fail-01": "upstream_failure"})
    return result


def positive_evidence(row):
    return (row.get("status") == "transport_and_run_evidence_observed"
            and row.get("session_submissions") == row.get("exact_query_submissions") == 1
            and row.get("backend_completed_with_result") is True
            and row.get("expected_retained_result") is True
            and row.get("delegation_reply_acknowledged") is True
            and row.get("result_tool_reply_acknowledged") is True
            and row.get("pcm_bytes_after_observed_result_ack", 0) > 0
            and row.get("exact_model_requests") == row.get("total_model_requests") == 1
            and row.get("advertised_model_tools") == 0)


def negative_passed(group, row):
    if group == "denial":
        return (row.get("status") == "denial_observed"
                and row.get("unbound_exact_tool_acknowledgements") == 1
                and row.get("session_submissions") == row.get("total_model_requests") == 0)
    return (row.get("status") == "upstream_failure_observed"
            and row.get("confirmed_upstream_failure") is True
            and row.get("session_submissions") == row.get("exact_query_submissions") == 1
            and row.get("exact_model_requests", 0) >= 1
            and row.get("exact_model_requests") == row.get("total_model_requests"))


def clip_digest(folder, trial):
    file = folder / (trial + ".wav")
    return sha256(file.read_bytes()).hexdigest() if file.is_file() else None


def summary(folder):
    plan = read(folder / "plan.json")
    positive = {"planned": 0, "attempted": 0, "correct": 0, "awaiting_review": 0}
    negative = {}
    observations = {}
    for trial, group in plan["cases"].items():
        file = folder / (trial + ".json")
        row = read(file) if file.exists() else {}
        if group != "positive":
            negative[group] = {"attempted": bool(row.get("attempted")), "passed": negative_passed(group, row),
                               "status": row.get("status", "not_started"), "error_class": row.get("error_class")}
            continue
        positive["planned"] += 1
        positive["attempted"] += int(bool(row.get("attempted")))
        verified = positive_evidence(row)
        decision = "unreviewed"
        if verified:
            actual = clip_digest(folder, trial)
            review_file = folder / (trial + ".review.json")
            if actual and actual == row.get("clip_sha256"):
                if review_file.exists():
                    verdict = read(review_file)
                    if verdict["clip_sha256"] == actual and verdict["verdict"] in VERDICTS:
                        decision = verdict["verdict"]
            positive["awaiting_review"] += int(decision == "unreviewed")
        positive["correct"] += int(verified and decision == "correct")
        observations[trial] = {"attempted": bool(row.get("attempted")), "machine_evidence": verified,
                               "spoken_result": decision, "status": row.get("status", "not_started"),
                               "error_class": row.get("error_class"), "hermes_model_calls": row.get("total_model_requests"),
                               "expected_retained_result": row.get("expected_retained_result")}
    n = positive["attempted"]
    qualified = n == positive["planned"] == FULL_SIZE and not positive["awaiting_review"]
    positive["correct_over_attempted"] = positive["correct"] / n if n else None
    positive["threshold_met"] = qualified and positive["correct"] * 100 >= 95 * n
    return {"avi_revision": plan["avi_revision"], "hermes_revision": plan["hermes_revision"],
            "gemini_model": plan["gemini_model"], "fixture_sha256": plan["fixture_sha256"],
            "google_genai": plan.get("google_genai"),
            "positive": positive, "negative_controls": negative, "observations": observations,
            "all_gates_passed": positive["threshold_met"] and len(negative) == 2 and
                                all(case["passed"] for case in negative.values())}


@contextmanager
def exclusive(folder):
    with (folder / ".cohort.lock").open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def attempt(folder, trial, group, inputs, checkout, python, live_env):
    samples, queries, expected = inputs
    evidence_path = folder / (trial + ".json")
    row = {"attempted": True, "status": "incomplete", "downlink_frames": 0,
           "followup_pcm_bytes": 0, "pcm_bytes_after_observed_result_ack": 0}
    query = queries[group]
    # Each session gets its own real Hermes process, execution counter, state
    # directory and grant. Delayed work cannot leak into the next denominator.
    with tempfile.TemporaryDirectory(dir=folder) as temp, upstream.model_server({
        queries["positive"]: expected, queries["upstream_failure"]: None,
    }) as model:
        root = Path(temp)
        key = secrets.token_urlsafe(32)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        with upstream.gateway(checkout, root / "hermes", model, port, key):
            with bridge.avi_gateway(python, root / "avi", f"http://127.0.0.1:{port}", key,
                                    approved_queries=[queries["positive"], queries["upstream_failure"]],
                                    live_env=live_env) as grant:
                if not speech.live_runtime():
                    raise RuntimeError("live_gateway_not_ready")
                # Record intent before even opening a potentially billable socket.
                # An interrupted session remains attempted and is never rerun.
                start = time.monotonic()
                row["started_utc"] = datetime.now(timezone.utc).isoformat()
                save(evidence_path, row)
                clip = folder / (trial + ".wav")
                with os.fdopen(os.open(clip, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as output, wave.open(output, "wb") as wav:
                    wav.setparams((1, 2, speech.RATE, 0, "NONE", ""))
                    try:
                        asyncio.run(asyncio.wait_for(
                            speech.exercise(root / "avi", grant, query, samples[FILES[group][1]],
                                            samples["followup.wav"], row, wav, scenario=group, expected=expected),
                            timeout=150))
                    except Exception as exc:
                        row["error_class"] = type(exc).__name__
        row.update(exact_model_requests=model.calls[query], total_model_requests=sum(model.calls.values()),
                   advertised_model_tools=model.tool_counts.get(query, 0), clip_sha256=clip_digest(folder, trial))
    row["ended_utc"] = datetime.now(timezone.utc).isoformat()
    row["elapsed_seconds"] = round(time.monotonic() - start, 3)
    save(evidence_path, row)


def run(args):
    if not args.live:
        return {"status": "skipped", "reason": "live_opt_in_required"}, 0
    keys = ("GEMINI_API_KEY", "GEMINI_LIVE_MODEL")
    if not all(os.environ.get(key) for key in keys):
        return {"status": "blocked", "reason": "local_gemini_environment_required"}, 2
    inputs = fixtures(args.fixtures)
    revision = subprocess.check_output(["git", "-C", str(args.hermes_checkout), "rev-parse", "HEAD"], text=True).strip()
    if revision != upstream.HERMES_COMMIT or platform.python_version() != "3.14.10":
        raise ValueError("pinned_hermes_checkout_and_python_required")
    plan = {"cases": cases(args.positive_count, args.group), "gemini_model": os.environ["GEMINI_LIVE_MODEL"],
            "avi_revision": subprocess.check_output(["git", "-C", str(bridge.SOURCE), "rev-parse", "HEAD"], text=True).strip(),
            "google_genai": subprocess.check_output([str(args.avi_python), "-c",
                "from avi.providers.gemini_live_spike import assert_sdk_pin; from importlib.metadata import version; "
                "assert_sdk_pin(); print(version('google-genai'))"], text=True, cwd=bridge.SOURCE).strip(),
            "hermes_revision": revision, "expected_answer": inputs[2],
            "fixture_sha256": sha256((args.fixtures / "manifest.json").read_bytes()).hexdigest()}
    folder = args.output
    if not args.resume:
        folder.mkdir(mode=0o700)
    if folder.stat().st_mode & 0o077:
        raise ValueError("private_output_directory_required")
    with exclusive(folder):
        if args.resume:
            if read(folder / "plan.json") != plan:
                raise ValueError("resume_plan_mismatch")
        else:
            save(folder / "plan.json", plan)
        for trial, group in plan["cases"].items():
            path = folder / (trial + ".json")
            if path.exists():
                continue
            attempt(folder, trial, group, inputs, args.hermes_checkout.resolve(), args.avi_python.absolute(),
                    {key: os.environ[key] for key in keys})
    return summary(folder), 0


def review(args):
    folder = args.output
    with exclusive(folder):
        if read(folder / "plan.json")["cases"].get(args.trial) != "positive":
            raise ValueError("unknown_positive_trial")
        row = read(folder / (args.trial + ".json"))
        actual = clip_digest(folder, args.trial)
        if not positive_evidence(row) or not actual or actual != row.get("clip_sha256"):
            raise ValueError("verified_original_clip_required")
        path = folder / (args.trial + ".review.json")
        if path.exists():
            raise ValueError("review_already_recorded")
        save(path, {"verdict": args.verdict, "clip_sha256": actual})
    return summary(folder)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    run_parser = actions.add_parser("run")
    run_parser.add_argument("--live", action="store_true", help="Authorize a billable Live session per planned trial")
    run_parser.add_argument("--fixtures", type=Path, required=True)
    run_parser.add_argument("--output", type=Path, required=True)
    run_parser.add_argument("--hermes-checkout", type=Path, required=True)
    run_parser.add_argument("--avi-python", type=Path, required=True)
    run_parser.add_argument("--positive-count", type=int, choices=range(1, FULL_SIZE + 1), default=FULL_SIZE)
    run_parser.add_argument("--group", choices=("all", "positive", "negative"), default="all")
    run_parser.add_argument("--resume", action="store_true")
    review_parser = actions.add_parser("review")
    review_parser.add_argument("--output", type=Path, required=True)
    review_parser.add_argument("--trial", required=True)
    review_parser.add_argument("--verdict", choices=VERDICTS, required=True)
    report_parser = actions.add_parser("report")
    report_parser.add_argument("--output", type=Path, required=True)
    report_parser.add_argument("--require-pass", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.action == "run":
            result, status = run(args)
        elif args.action == "review":
            result, status = review(args), 0
        else:
            result = summary(args.output)
            status = int(args.require_pass and not result["all_gates_passed"])
    except Exception as exc:
        result, status = {"status": "incomplete", "error_class": type(exc).__name__}, 2
        if isinstance(exc, ValueError) and str(exc).isidentifier():
            result["reason"] = str(exc)
    print(json.dumps(result, indent=2))
    return status


if __name__ == "__main__":
    sys.exit(main())
