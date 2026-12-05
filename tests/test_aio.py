"""Tests for libtmux.aio and deterministic ReplayEngine tapes."""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import subprocess
import sys
import typing as t
import uuid

import pytest

from libtmux import exc
from libtmux.aio import (
    AsyncCommandResult,
    AsyncServer,
    AsyncSubprocessEngine,
    adispatch,
    adispatch_batch,
)
from libtmux.engine import AsyncTmuxEngine, SubprocessEngine, TmuxRequest, TmuxResult
from libtmux.server import Server
from libtmux.test import Exchange, RecordingEngine, ReplayEngine

if t.TYPE_CHECKING:
    from collections.abc import Sequence

    from libtmux.session import Session


def test_import_libtmux_does_not_load_aio() -> None:
    """Synchronous import libtmux leaves libtmux.aio and asyncio unloaded."""
    code = (
        "import sys, libtmux; "
        "assert 'libtmux.aio' not in sys.modules; "
        "assert 'asyncio' not in sys.modules"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_async_subprocess_engine_and_server_live(session: Session) -> None:
    """AsyncSubprocessEngine and AsyncServer drive a live server cleanly."""
    engine = AsyncSubprocessEngine.for_server(session.server)
    assert isinstance(engine, AsyncTmuxEngine)

    async def exercise() -> tuple[
        AsyncCommandResult, list[AsyncCommandResult], bool, int
    ]:
        srv = AsyncServer(engine=engine)
        single = await srv.cmd("display-message", "-p", "async-ok")
        batch = await srv.cmd_batch(
            [
                ("display-message", "-p", "one"),
                ("display-message", "-p", "two"),
            ]
        )
        alive = await srv.is_alive()
        rows = await srv.list_sessions()
        return single, batch, alive, len(rows)

    single, batch, alive, row_count = asyncio.run(exercise())
    assert single.stdout == ["async-ok"]
    assert single.ok
    assert [r.stdout for r in batch] == [["one"], ["two"]]
    assert alive
    assert row_count >= 1


def test_adispatch_batch_delegates_to_engine_execute_batch() -> None:
    """adispatch_batch invokes execute_batch once when supported by the engine."""

    class CountingAsync:
        endpoint = None

        def __init__(self) -> None:
            self.batches: list[int] = []

        async def execute(self, request: TmuxRequest) -> TmuxResult:
            return TmuxResult(argv=("tmux", *request.commands[0]), stdout=b"x\n")

        async def execute_batch(
            self,
            requests: Sequence[TmuxRequest],
        ) -> list[TmuxResult]:
            self.batches.append(len(requests))
            return [await self.execute(req) for req in requests]

    counting = CountingAsync()
    results = asyncio.run(
        adispatch_batch(
            counting,
            [
                ("display-message", "-p", "a"),
                ("has-session", "-t", "missing"),
            ],
        )
    )
    assert counting.batches == [2]
    assert len(results) == 2


def test_async_subprocess_cancellation_and_timeout_reap_child(
    session: Session,
    hanging_tmux: tuple[str, pathlib.Path],
) -> None:
    """Timeout and task cancellation kill/reap the spawned tmux client."""
    engine = AsyncSubprocessEngine.for_server(session.server)
    channel = f"aio-{uuid.uuid4().hex[:8]}"

    async def check_timeout() -> None:
        with pytest.raises(exc.TmuxCommandTimeout) as exc_info:
            await adispatch(engine, "wait-for", channel, timeout=0.15)
        assert isinstance(exc_info.value, TimeoutError)
        assert exc_info.value.timeout == 0.15

    asyncio.run(check_timeout())

    async def check_cancel() -> None:
        task = asyncio.create_task(adispatch(engine, "wait-for", f"{channel}-c"))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(check_cancel())

    binary, pids_dir = hanging_tmux

    async def check_wedged_server_timeout() -> None:
        wedged = AsyncServer(tmux_bin=binary, timeout=0.15)
        assert await wedged.is_alive() is False
        with pytest.raises(exc.TmuxCommandTimeout):
            await wedged.raise_if_dead()
        with pytest.raises(exc.TmuxCommandTimeout):
            await wedged.list_sessions()

    asyncio.run(check_wedged_server_timeout())
    pid_files = list(pids_dir.glob("*.pid"))
    assert len(pid_files) == 3
    for pid_file in pid_files:
        with pytest.raises(ProcessLookupError):
            os.kill(int(pid_file.read_text(encoding="utf-8")), 0)


def test_async_server_validates_conflicting_engine_constraints(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AsyncServer validates engine conflicts, from_env(), and SocketPathTooLong."""
    pinned = AsyncSubprocessEngine.of(server_args=("-L", "other"))
    with pytest.raises(exc.EngineConfigurationMismatch):
        AsyncServer(socket_name="expected", engine=pinned)

    assert AsyncServer.from_env({"TMUX": "/tmp/tmux-1000/work,99,0"}).socket_path == (
        "/tmp/tmux-1000/work"
    )
    with pytest.raises(exc.NotInsideTmux):
        AsyncServer.from_env({})
    with pytest.raises(exc.SocketPathTooLong):
        AsyncServer(socket_path="/tmp/" + "d" * 130 + "/sock")

    deep = tmp_path / ("d" * 120)
    deep.mkdir()
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setenv("TMUX_TMPDIR", str(deep))
    with pytest.raises(exc.SocketPathTooLong):
        asyncio.run(AsyncServer(socket_name="unbindable").raise_if_dead())


def test_recording_and_replay_engine_offline_round_trip(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """RecordingEngine tapes serialize and replay offline, failing closed on misses."""
    recorder = RecordingEngine(SubprocessEngine.for_server(session.server))
    live = Server(engine=recorder)
    _ = live.sessions
    _ = live.cmd("display-message", "-p", "replayed")

    payload = json.loads(json.dumps(recorder.to_dict()))
    monkeypatch.setenv("PATH", "")

    replay = ReplayEngine.from_dict(payload)
    offline = Server(socket_name="offline_replay", engine=replay)
    assert len(offline.sessions) >= 1
    assert offline.cmd("display-message", "-p", "replayed").stdout == ["replayed"]

    with pytest.raises(exc.UnscriptedCommand, match="unscripted command"):
        offline.cmd("display-message", "-p", "never-recorded")


def test_replay_engine_exhausts_stateful_sequences() -> None:
    """Varying answers for the same command raise UnscriptedCommand once exhausted."""
    cmd_key = (("list-sessions", "-F", "#S"),)
    tape = [
        Exchange(cmd_key, TmuxResult(argv=("tmux",), stdout=b"before\n")),
        Exchange(cmd_key, TmuxResult(argv=("tmux",), stdout=b"after\n")),
    ]
    replay = ReplayEngine(tape, tmux_version="3.8")
    srv = Server(socket_name="seq", engine=replay)

    assert srv.cmd("list-sessions", "-F", "#S").stdout == ["before"]
    assert srv.cmd("list-sessions", "-F", "#S").stdout == ["after"]
    with pytest.raises(exc.UnscriptedCommand, match="answered 2 times"):
        srv.cmd("list-sessions", "-F", "#S")


def test_async_result_matches_classic_decoded_lines() -> None:
    """Both adapters keep the same decoded lines and original output bytes."""
    from libtmux.common import tmux_cmd
    from libtmux.test import FakeEngine

    stdout, stderr = b"one\r\ntwo\rthree\n\n", b"\xff\r\n\rproblem\r"
    raw = TmuxResult(argv=("tmux", "display-message"), stdout=stdout, stderr=stderr)
    classic = tmux_cmd(
        "display-message", engine=FakeEngine(stdout=stdout, stderr=stderr)
    )
    result = AsyncCommandResult.from_raw(raw)
    assert result.stdout == classic.stdout == ["one", "two", "three"]
    assert result.stderr == classic.stderr == [r"\xff", "problem"]
    assert (result.raw_stdout, result.raw_stderr) == (stdout, stderr)


def test_async_grouped_has_session_matches_classic_stdout(session: Session) -> None:
    """A later has-session failure uses the classic decoded stdout projection."""
    server = session.server
    args = (
        "set-option",
        "-g",
        "@async-projection",
        "ready",
        ";",
        "has-session",
        "-t",
        "=async-projection-missing",
    )
    classic = server.cmd(*args)
    async_server = AsyncServer(engine=AsyncSubprocessEngine.for_server(server))
    result = asyncio.run(async_server.cmd(*args))

    assert result.returncode == classic.returncode == 1
    assert result.raw_stdout == classic.raw_stdout == b""
    assert result.raw_stderr == classic.raw_stderr != b""
    assert result.stderr == classic.stderr
    assert result.stdout == classic.stdout == classic.stderr[:1]


def test_async_batch_keeps_explicit_request_timeout() -> None:
    """Per-request timeout choices survive a server default."""

    class EchoTimeout:
        endpoint = None

        async def execute(self, request: TmuxRequest) -> TmuxResult:
            return TmuxResult(
                argv=("tmux",), stdout=str(request.timeout).encode("ascii")
            )

    srv = AsyncServer(engine=EchoTimeout(), timeout=2)
    results = asyncio.run(
        srv.cmd_batch(
            [
                ("list-sessions",),
                TmuxRequest.from_args("list-sessions", timeout=3.5),
                TmuxRequest.from_args("list-sessions", timeout=None),
            ]
        )
    )
    assert [result.stdout for result in results] == [["2.0"], ["3.5"], ["None"]]


def test_async_batch_inherits_timeout_for_command_vectors(session: Session) -> None:
    """A blocked first command times out before the next command dispatches."""
    srv = AsyncServer(
        engine=AsyncSubprocessEngine.for_server(session.server), timeout=0.05
    )

    async def exercise() -> None:
        with pytest.raises(exc.TmuxCommandTimeout):
            await asyncio.wait_for(
                srv.cmd_batch(
                    [
                        ("wait-for", "never-signalled"),
                        ("set-option", "-g", "@after_batch_timeout", "unexpected"),
                    ]
                ),
                timeout=0.8,
            )

    asyncio.run(exercise())
    assert (
        session.server.cmd("show-option", "-gqv", "@after_batch_timeout").stdout == []
    )


def test_async_list_sessions_regroups_multiline_fields(
    session: Session, tmp_path: pathlib.Path
) -> None:
    """One session's multiline path leaves both native session records readable."""
    server = session.server
    workdir = tmp_path / "week\nnotes"
    workdir.mkdir()
    created = server.cmd("new-session", "-d", "-s", "worker", "-c", str(workdir))
    assert created.returncode == 0, created.stderr
    srv = AsyncServer(engine=AsyncSubprocessEngine.for_server(server))
    rows = asyncio.run(srv.list_sessions())
    paths = {row["session_name"]: row["session_path"] for row in rows}
    assert paths["worker"] == str(workdir)
    assert session.session_name in paths


def test_async_server_preserves_native_command_argv(session: Session) -> None:
    """The async subprocess sends the same native command vector as the classic API."""
    from libtmux.engine import DaemonGuard

    srv = AsyncServer(engine=AsyncSubprocessEngine.for_server(session.server))
    args = ("display-message", "-p", "first;", "display-message", "-p", "second")
    caps = session.server.capabilities()
    guard = DaemonGuard(pid=caps.pid, start_time=caps.start_time)
    native = session.server.cmd(*args)
    for result in (
        asyncio.run(srv.cmd(*args)),
        asyncio.run(srv.cmd(*args, daemon_guard=guard)),
    ):
        assert tuple(result.cmd[-len(args) :]) == args
        assert result.stdout == native.stdout == ["first", "second"]


def test_json_tape_preserves_bytes_and_explicit_inputs(tmp_path: pathlib.Path) -> None:
    """Replay a JSON recording only for the same explicit inputs."""
    import dataclasses

    from libtmux.test import FakeEngine

    recorder = RecordingEngine(FakeEngine(stdout=b"\xff\r\n", stderr=b"\x80"))
    request = TmuxRequest.from_args(
        "load-buffer", "-", stdin=b"one", client_args=("-L", "first")
    )
    recorder.execute(request)
    encoded = json.dumps(recorder.to_dict())
    replay = ReplayEngine.from_dict(json.loads(encoded))
    for changed in (
        dataclasses.replace(request, stdin=b"two"),
        dataclasses.replace(request, client_args=("-L", "second")),
        dataclasses.replace(request, cwd=tmp_path),
        dataclasses.replace(request, env={"WORKER": "other"}),
        dataclasses.replace(request, inherit_env=False),
    ):
        with pytest.raises(exc.UnscriptedCommand):
            replay.execute(changed)
    result = replay.execute(request)
    assert (result.stdout, result.stderr) == (b"\xff\r\n", b"\x80")


def test_json_tape_preserves_non_utf8_output() -> None:
    """Non-text outputs survive the public JSON export and import."""
    from libtmux.test import FakeEngine

    recorder = RecordingEngine(FakeEngine(stdout=b"\xff\n", stderr=b"\x80\r"))
    request = TmuxRequest.from_args("display-message", "-p", "record")
    recorded = recorder.execute(request)
    replay = ReplayEngine.from_dict(json.loads(json.dumps(recorder.to_dict())))
    result = replay.execute(request)
    assert (result.stdout, result.stderr) == (recorded.stdout, recorded.stderr)


def test_recording_failure_leaves_completed_exchanges_replayable() -> None:
    """An exception has no result and cannot displace a later successful exchange."""
    from libtmux.test import FakeEngine

    inner = FakeEngine(stdout=b"ok")
    inner.enqueue(error=OSError("disconnected"))
    recorder = RecordingEngine(inner)
    lost = TmuxRequest.from_args("display-message", "-p", "lost")
    ready = TmuxRequest.from_args("display-message", "-p", "ready")
    with pytest.raises(OSError, match="disconnected"):
        recorder.execute(lost)
    recorder.execute(ready)
    replay = ReplayEngine.from_dict(json.loads(json.dumps(recorder.to_dict())))
    assert replay.execute(ready).stdout == b"ok"
    with pytest.raises(exc.UnscriptedCommand):
        replay.execute(lost)


def test_recording_tape_pairs_concurrent_replies() -> None:
    """Completing a second request first cannot exchange the recorded answers."""
    import concurrent.futures
    import threading

    from libtmux.test import FakeEngine

    entered = threading.Event()
    release = threading.Event()

    def answer(request: TmuxRequest) -> TmuxResult:
        word = request.command_args[-1]
        if word == "first":
            entered.set()
            assert release.wait(1)
        return TmuxResult(argv=request.command_args, stdout=word.encode())

    first = TmuxRequest.from_args("display-message", "-p", "first")
    second = TmuxRequest.from_args("display-message", "-p", "second")
    recorder = RecordingEngine(FakeEngine(responder=answer))
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(recorder.execute, first)
        try:
            assert entered.wait(1)
            assert recorder.execute(second).stdout == b"second"
        finally:
            release.set()
        assert pending.result().stdout == b"first"

    replay = ReplayEngine(recorder.tape)
    assert replay.execute(first).stdout == b"first"
    assert replay.execute(second).stdout == b"second"


def test_async_server_cmd_batch_rejects_oversized_socket_path() -> None:
    """AsyncServer.cmd_batch validates -S socket path length before dispatch."""
    async_srv = AsyncServer(socket_name="batch-sock-check")
    oversized = "/" + ("s" * 200)
    with pytest.raises(exc.SocketPathTooLong):
        asyncio.run(async_srv.cmd_batch([["-S", oversized, "list-sessions"]]))


def test_async_server_wait_for_cancel_reaps_client_and_withdraws_waiter(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling AsyncServer.wait_for kills/reaps the child and spares siblings."""
    from libtmux import common

    spawned_pids: list[int] = []
    real_exec = asyncio.create_subprocess_exec

    class _AsyncExecOptions(t.TypedDict, total=False):
        stdin: int | None
        stdout: int | None
        stderr: int | None
        env: t.Mapping[str, str] | None
        cwd: pathlib.Path | None

    async def tracking_exec(
        program: str | os.PathLike[str],
        *args: str | os.PathLike[str],
        **kwargs: t.Unpack[_AsyncExecOptions],
    ) -> asyncio.subprocess.Process:
        proc = await real_exec(program, *args, **kwargs)
        if [str(a) for a in args[-2:]] == ["wait-for", channel]:
            spawned_pids.append(proc.pid)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", tracking_exec)
    async_srv = AsyncServer(
        engine=AsyncSubprocessEngine.for_server(session.server),
        timeout=0.3,
    )
    has_38 = common.has_gte_version("3.8")
    channel = f"aio-wait-{uuid.uuid4().hex[:8]}"

    async def exercise() -> None:
        # Rendezvous and lock/unlock round-trip, even with AsyncServer.timeout set.
        await async_srv.wait_for(f"{channel}-sig", set_flag=True)
        await async_srv.wait_for(f"{channel}-sig", timeout=0.5)

        await async_srv.wait_for(f"{channel}-lock", lock=True)
        await async_srv.wait_for(f"{channel}-lock", unlock=True)

        spawned_pids.clear()
        cancelled_task = asyncio.create_task(async_srv.wait_for(channel))
        sibling_task = asyncio.create_task(async_srv.wait_for(channel))
        try:
            for _ in range(100):
                if len(spawned_pids) >= 2 and (
                    not has_38 or len(await async_srv.list_waiters(channel)) == 2
                ):
                    break
                await asyncio.sleep(0.02)
            assert len(spawned_pids) == 2
            cancelled_pid, sibling_pid = spawned_pids

            cancelled_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await cancelled_task

            with pytest.raises(ProcessLookupError):
                os.kill(cancelled_pid, 0)
            assert not sibling_task.done()

            if has_38:
                for _ in range(50):
                    remaining = await async_srv.list_waiters(channel)
                    if remaining == [f"client-{sibling_pid}"]:
                        break
                    await asyncio.sleep(0.02)
                assert await async_srv.list_waiters(channel) == [
                    f"client-{sibling_pid}"
                ]
                await async_srv.wake_waiter(channel, f"client-{sibling_pid}")
            else:
                await async_srv.wait_for(channel, set_flag=True)

            await asyncio.wait_for(sibling_task, timeout=2.0)
        finally:
            for pending in (cancelled_task, sibling_task):
                if not pending.done():
                    pending.cancel()
                    with pytest.raises((asyncio.CancelledError, BaseException)):
                        await pending

    asyncio.run(exercise())


def test_async_server_wait_for_validation_and_version_gate() -> None:
    """AsyncServer.wait_for enforces version gates and flag validation offline."""

    class OldAsyncEngine:
        endpoint = None

        def tmux_version(self) -> str | None:
            return "3.7"

        async def execute(self, request: TmuxRequest) -> TmuxResult:
            msg = f"unexpected execution: {request}"
            raise AssertionError(msg)

    srv = AsyncServer(engine=OldAsyncEngine())

    async def check() -> None:
        with pytest.raises(exc.VersionTooLow, match=r"requires tmux 3\.8"):
            await srv.list_waiters("chan")
        with pytest.raises(exc.VersionTooLow, match=r"requires tmux 3\.8"):
            await srv.wake_waiter("chan", "client-1")
        with pytest.raises(ValueError, match="non-empty client name"):
            await srv.wake_waiter("chan", "")
        with pytest.raises(ValueError, match="cannot be combined"):
            await srv.wait_for("chan", wake_waiter="client-1", lock=True)
        with pytest.raises(ValueError, match="cannot be combined"):
            await srv.wait_for("chan", list_waiters=True, lock=True)
        with pytest.raises(ValueError, match="ordinary signal wait"):
            await srv.wait_for("chan", wake_waiter="client-1", timeout=0.2)

    asyncio.run(check())
