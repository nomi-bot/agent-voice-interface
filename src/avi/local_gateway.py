"""Single-owner, single-process loopback gateway with durable Hermes runs."""
import argparse
import asyncio
from contextlib import asynccontextmanager, contextmanager
import logging
import os
from pathlib import Path
import stat
import tempfile

from avi.agents.hermes import HermesAgentAdapter
from avi.agents.hermes_durable import HermesDurableBackend
from avi.core.durable_auth import LoopbackCredentials, RunPermission
from avi.core.durable_runs import DurableRunService
from avi.core.durable_runtime import DurableRuntime
from avi.core.durable_store import SQLiteRunStore
from avi.core.legacy_cutover import LegacyCutover
from avi.core.voice_delegation import valid_read_only_query
from avi.core.voice_tool_journal import VoiceToolJournal


@contextmanager
def _exclusive_state(directory: Path):
    import fcntl

    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("State directory must be private (0700) and owned by this user")
    with (directory / "gateway.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("State directory already has an active gateway") from None
        yield


def _write_grant(path: Path, token: str):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as tmp:
        try:
            tmp.write(token + "\n")
            tmp.flush()
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


async def _maintain(runtime: DurableRuntime):
    while True:
        await asyncio.sleep(1)
        try:
            await runtime.runs.recover(startup=False)
            await runtime.runs.maintain()
            await asyncio.to_thread(runtime.journal.prune)
        except Exception:
            # Retain reads and recovery, but stop new admissions after a storage fault.
            await runtime.cutover.rollback()
            logging.getLogger(__name__).error("Durable maintenance failed; admissions closed")


async def _collect_progress(store, scope, read_progress):
    """Rotate through active receipts independently of poll, expiry and audio workers."""
    after_run = ""
    slots = 4

    async def collect(target):
        batch = await read_progress(target.handle, target.after)
        await asyncio.to_thread(store.record_stream_batch, target, batch)

    while True:
        try:
            targets = await asyncio.to_thread(store.stream_targets, scope, after_run, slots)
            async with asyncio.TaskGroup() as group:
                for target in targets:
                    group.create_task(collect(target))
            after_run = targets[-1].run_id if len(targets) == slots else ""
        except Exception:
            logging.getLogger(__name__).warning("Progress collection unavailable; status polling remains active")
            await asyncio.sleep(2)
        await asyncio.sleep(0.25 if after_run else 0.5)


@asynccontextmanager
async def open_runtime(directory, *, backend, owner, scope, queries, read_only, grant_seconds,
                       read_progress=None):
    try:
        with _exclusive_state(directory):
            grant_file = directory / "client.grant"
            grant_file.unlink(missing_ok=True)
            if any(not valid_read_only_query(query) for query in queries):
                raise ValueError("Approved queries must fit the read-only task schema")
            grants = LoopbackCredentials()
            store = SQLiteRunStore(directory / "runs.sqlite3")
            cutover = LegacyCutover(store)
            runs = DurableRunService(store, grants, backend, backend_scope=scope,
                                     admissions_open=True, legacy_cutover=cutover)
            runtime = DurableRuntime(grants, runs, VoiceToolJournal(directory / "voice.sqlite3"),
                                     cutover, frozenset(queries))
            await asyncio.to_thread(runtime.journal.expire_abandoned_sessions)
            await asyncio.to_thread(runtime.journal.prune)
            cutover.begin()
            await runs.recover()
            await runs.maintain()
            if not read_only:
                await cutover.enable_durable()
            permissions = set(RunPermission)
            if read_only:
                permissions.difference_update({RunPermission.SUBMIT, RunPermission.CANCEL})
            token = grants.issue(owner, permissions, lifetime=grant_seconds)
            _write_grant(grant_file, token)
            workers = [asyncio.create_task(_maintain(runtime))]
            if read_progress is not None:
                workers.append(asyncio.create_task(_collect_progress(store, scope, read_progress)))
            try:
                yield runtime
            finally:
                grants.revoke(token)
                grant_file.unlink(missing_ok=True)
                for worker in workers:
                    worker.cancel()
                await asyncio.gather(*workers, return_exceptions=True)
                await cutover.rollback()
                await runs.settle_submissions()
    finally:
        await backend.close()


def main():
    import uvicorn
    from avi.agents.hermes_http import HermesHttpTransport
    from avi.main import app
    from avi.pairing import Pairing

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--hermes-origin", required=True)
    parser.add_argument("--backend-scope", required=True, help="Stable origin/profile/credential-epoch label")
    parser.add_argument("--owner", required=True)
    parser.add_argument("--allow-query", action="append", default=[], help="Exact read-only query approved for dispatch")
    parser.add_argument("--read-only", action="store_true", help="Retrieve existing runs with new submissions disabled")
    parser.add_argument("--grant-seconds", type=int, default=900)
    parser.add_argument("--trusted-text-profile", type=Path,
                        help="Enable paired text delegation against this tool-free Hermes config.yaml")
    args = parser.parse_args()
    if args.trusted_text_profile:
        if args.read_only or args.allow_query:
            parser.error("Use trusted text with its own state directory and no other submission mode")
        if not 1 <= args.grant_seconds <= 43200:
            parser.error("Trusted text requires a lifetime of 1 to 43200 seconds")
    if not args.read_only and not args.allow_query and not args.trusted_text_profile:
        parser.error("Supply an approved query or use --read-only")
    if not os.environ.get("HERMES_API_KEY"):
        parser.error("Set HERMES_API_KEY in the server environment")
    default_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(application):
        transport = HermesHttpTransport(args.hermes_origin, os.environ["HERMES_API_KEY"],
                                        text_profile=args.trusted_text_profile)
        if args.trusted_text_profile:
            try:
                await transport.check_text_profile()
            except BaseException:
                await transport.close()
                raise
        backend = HermesDurableBackend(HermesAgentAdapter(transport))
        async with default_lifespan(application), open_runtime(
            args.state_dir, backend=backend, owner=args.owner, scope=args.backend_scope,
            queries=args.allow_query, read_only=args.read_only, grant_seconds=args.grant_seconds,
            read_progress=transport.read_progress,
        ) as runtime:
            if args.trusted_text_profile:
                application.state.pairing = Pairing(args.state_dir, runtime.credentials, args.grant_seconds)
            application.state.durable_runtime = runtime
            try:
                yield
            finally:
                if args.trusted_text_profile:
                    del application.state.pairing
                del application.state.durable_runtime

    app.router.lifespan_context = lifespan
    try:
        uvicorn.run(app, host="127.0.0.1", port=8000, proxy_headers=False, access_log=False,
                    ws_max_size=16384, ws_max_queue=16)
    finally:
        app.router.lifespan_context = default_lifespan


if __name__ == "__main__":
    main()
