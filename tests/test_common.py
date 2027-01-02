"""Tests for utility functions in libtmux."""

from __future__ import annotations

import dataclasses
import io
import locale
import logging
import os
import pathlib
import pickle
import re
import shlex
import signal
import subprocess
import sys
import textwrap
import typing as t

import pytest

import libtmux
import libtmux.common
from libtmux import exc
from libtmux._compat import _UNSET, LooseVersion, _UnsetType
from libtmux._internal import support
from libtmux.common import (
    get_libtmux_version,
    session_check_name,
    tmux_cmd,
)

if t.TYPE_CHECKING:
    from libtmux.common import CmdArg
    from libtmux.server import Server
    from libtmux.session import Session

version_regex = re.compile(r"([0-9]\.[0-9])|(master)")


def test_command_deadline_reaps_only_its_client(
    server: Server,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Observe the real child because raising alone does not prove it was reaped."""
    processes: list[subprocess.Popen[bytes]] = []
    spawn = subprocess.Popen

    def record(
        command: list[str],
        *,
        stdout: int | None = None,
        stderr: int | None = None,
    ) -> subprocess.Popen[bytes]:
        process = spawn(
            command,
            stdout=stdout,
            stderr=stderr,
        )
        if command[-3:-1] != ["run-shell", "-C"]:
            processes.append(process)
        return process

    server.new_session(session_name="survives-deadline")
    monkeypatch.setattr(subprocess, "Popen", record)
    with (
        caplog.at_level(logging.ERROR, logger="libtmux.common"),
        pytest.raises(exc.TmuxCommandTimeout, match="tmux command timed out") as caught,
    ):
        tmux_cmd(f"-L{server.socket_name}", "wait-for", "never-signalled", timeout=0.03)
    assert isinstance(caught.value, exc.TmuxTransportError)
    assert isinstance(caught.value, exc.LibTmuxException)
    assert isinstance(caught.value, TimeoutError)
    assert caught.value.timeout == 0.03
    assert caught.value.argv[-2:] == ("wait-for", "never-signalled")
    assert caught.value.cmd[-2:] == ["wait-for", "never-signalled"]
    assert not caplog.records
    assert len(processes) == 1
    process = processes[0]
    assert process.returncode is not None
    assert process.stdout is not None and process.stdout.closed
    assert process.stderr is not None and process.stderr.closed
    assert server.is_alive()


def test_tmux_cmd_timeout_kills_and_reaps_hanging_binary(
    hanging_tmux: tuple[str, pathlib.Path],
) -> None:
    """An expired command kills and reaps the spawned stand-in client."""
    binary, pids_dir = hanging_tmux

    with pytest.raises(exc.TmuxCommandTimeout) as excinfo:
        tmux_cmd("list-sessions", tmux_bin=binary, timeout=0.2)

    assert excinfo.value.timeout == 0.2
    assert "list-sessions" in str(excinfo.value)
    pid_files = list(pids_dir.glob("*.pid"))
    assert len(pid_files) == 1
    pid = int(pid_files[0].read_text(encoding="utf-8"))
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_tmux_cmd_keyboard_interrupt_kills_reaps_and_closes_pipes(
    server: Server,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """BaseException during communicate kills with SIGKILL, reaps, and closes pipes."""
    server.new_session(session_name="interrupt-cleanup")
    server.cmd("list-sessions")  # Interrupt the requested command after the probe.
    processes: list[subprocess.Popen[bytes]] = []
    spawn = subprocess.Popen

    def record(
        command: list[str],
        *,
        stdout: int | None = None,
        stderr: int | None = None,
    ) -> subprocess.Popen[bytes]:
        process = spawn(
            command,
            stdout=stdout,
            stderr=stderr,
        )
        processes.append(process)

        def interrupted_communicate(
            input: bytes | None = None,  # noqa: A002
            timeout: float | None = None,
        ) -> tuple[bytes, bytes]:
            assert process.poll() is None
            raise KeyboardInterrupt

        mp.setattr(process, "communicate", interrupted_communicate)
        return process

    with monkeypatch.context() as mp:
        mp.setattr(subprocess, "Popen", record)
        with pytest.raises(KeyboardInterrupt):
            server.cmd("wait-for", "interrupt-never-signalled", timeout=5.0)

    assert len(processes) == 1
    process = processes[0]
    assert process.returncode == -signal.SIGKILL
    with pytest.raises(ChildProcessError):
        os.waitpid(process.pid, os.WNOHANG)
    assert process.stdout is not None and process.stdout.closed
    assert process.stderr is not None and process.stderr.closed


def test_tmux_command_timeout_redacts_secrets_escapes_controls_and_pickles() -> None:
    """TmuxCommandTimeout masks env values, escapes control chars, and pickles."""
    err = exc.TmuxCommandTimeout(
        [
            "tmux",
            "new-window",
            "-e",
            "API_TOKEN=hunter2",
            "-eINLINE_SECRET=swordfish",
            ";",
            "set-environment",
            "-g",
            "DB_PASS",
            "topsecret",
            ";",
            "send-keys",
            "line1\nline2\r\x00\x1b[31m",
        ],
        timeout=1.25,
    )
    rendered = str(err)
    assert "hunter2" not in rendered
    assert "swordfish" not in rendered
    assert "topsecret" not in rendered
    assert "API_TOKEN=***" in rendered
    assert "INLINE_SECRET=***" in rendered
    assert "***" in rendered
    assert "\n" not in rendered
    assert "\r" not in rendered
    assert "\x00" not in rendered
    assert "\x1b" not in rendered
    assert r"\n" in rendered
    assert r"\r" in rendered
    assert r"\x00" in rendered
    assert r"\x1b" in rendered

    cmd_copy = err.cmd
    cmd_copy.append("mutated")
    assert "mutated" not in err.argv

    restored = pickle.loads(pickle.dumps(err))
    assert type(restored) is exc.TmuxCommandTimeout
    assert restored.argv == err.argv
    assert restored.cmd == list(err.argv)
    assert restored.timeout == 1.25
    assert str(restored) == rendered
    assert isinstance(restored, exc.LibTmuxException)
    assert isinstance(restored, TimeoutError)


@pytest.mark.parametrize(
    ("argv", "expected_fragment"),
    [
        (
            ["tmux", "setenv", "-gt", "mysession", "API_TOKEN", "hunter2"],
            "API_TOKEN '***'",
        ),
        (
            ["tmux", "set-e", "-ht", "$0", "--", "-dash", "hunter2"],
            "-dash '***'",
        ),
        (
            ["tmux", "newp", "-de", "API_TOKEN=hunter2"],
            "API_TOKEN=***",
        ),
        (
            ["tmux", "-2L", "sock", "neww", "-deAPI_TOKEN=hunter2"],
            "-deAPI_TOKEN=***",
        ),
        (
            ["tmux", "sp", "-dt", "%0", "-e", "API_TOKEN=hunter2"],
            "API_TOKEN=***",
        ),
        (
            [
                "tmux",
                "display-message",
                "ok",
                ";",
                "respawnp",
                "-ke",
                "API_TOKEN=hunter2",
            ],
            "API_TOKEN=***",
        ),
    ],
)
def test_tmux_command_timeout_redacts_clustered_flags_and_aliases(
    argv: list[str],
    expected_fragment: str,
) -> None:
    """Clustered short flags, subcommand aliases/prefixes, and ; chains mask secrets."""
    rendered = str(exc.TmuxCommandTimeout(argv, timeout=0.5))
    assert "hunter2" not in rendered
    assert expected_fragment in rendered


def test_compat_unset_runtime_isinstance_and_type_hints() -> None:
    """_UNSET matches _UnsetType at runtime across Python 3.11+ and 3.15+ sentinel."""
    assert isinstance(_UNSET, _UnsetType)
    hints = t.get_type_hints(libtmux.Server.cmd)
    assert isinstance(_UNSET, hints["timeout"])


@pytest.mark.parametrize("scope", ["server", "session", "window", "pane"])
def test_object_command_accepts_optional_deadline(session: Session, scope: str) -> None:
    """Each command facade preserves its result and selected endpoint."""
    window = session.active_window
    assert window is not None
    pane = window.active_pane
    assert pane is not None
    target = {
        "server": session.server,
        "session": session,
        "window": window,
        "pane": pane,
    }[scope]
    result = target.cmd("display-message", "-p", "deadline-result", timeout=0.5)
    assert result.stdout == ["deadline-result"]
    assert result.returncode == 0


@pytest.mark.parametrize("scope", ["session", "window", "pane"])
@pytest.mark.parametrize("dispatch", ["instance", "class", "subclass"])
def test_object_deadline_refuses_custom_dispatch_without_explicit_timeout(
    monkeypatch: pytest.MonkeyPatch, scope: str, dispatch: str
) -> None:
    """A custom Server.cmd without an explicit timeout param refuses explicit bounds."""
    calls: list[dict[str, object]] = []
    result = t.cast("tmux_cmd", object())

    def custom(*_args: object, **kwargs: object) -> tmux_cmd:
        calls.append(kwargs)
        return result

    server: libtmux.Server
    if dispatch == "subclass":
        RoutedServer = type("RoutedServer", (libtmux.Server,), {"cmd": custom})
        server = RoutedServer(
            socket_name="custom-deadline", tmux_bin="/not-an-executable"
        )
    else:
        server = libtmux.Server(
            socket_name="custom-deadline", tmux_bin="/not-an-executable"
        )
        monkeypatch.setattr(
            server if dispatch == "instance" else type(server), "cmd", custom
        )

    target = {
        "session": libtmux.Session(server=server, session_id="$0"),
        "window": libtmux.Window(server=server, window_id="@0"),
        "pane": libtmux.Pane(server=server, pane_id="%0"),
    }[scope]
    assert target.cmd("display-message", "-p", "unbounded") is result
    assert len(calls) == 1
    assert "timeout" not in calls[0]
    calls.clear()

    with pytest.raises(NotImplementedError, match="explicit timeout"):
        target.cmd("new-window", timeout=0.03)
    assert not calls

    with pytest.raises(NotImplementedError, match="explicit timeout"):
        target.cmd("new-window", timeout=None)
    assert not calls


@pytest.mark.parametrize("scope", ["session", "window", "pane"])
def test_legacy_and_timeout_aware_server_cmd_subclasses(
    session: Session,
    scope: str,
) -> None:
    """Legacy Server.cmd works when timeout is omitted; explicit timeout param works."""
    legacy_calls: list[tuple[str, tuple[object, ...], str | int | None]] = []
    sentinel_result = t.cast("tmux_cmd", object())

    def legacy_cmd(
        _self: libtmux.Server,
        cmd: str,
        *args: object,
        target: str | int | None = None,
    ) -> tmux_cmd:
        legacy_calls.append((cmd, args, target))
        return sentinel_result

    LegacyServer = type("LegacyServer", (libtmux.Server,), {"cmd": legacy_cmd})
    legacy = LegacyServer(socket_name="legacy-sub", tmux_bin="/not-an-executable")
    legacy_target = {
        "session": libtmux.Session(server=legacy, session_id="$0"),
        "window": libtmux.Window(server=legacy, window_id="@0"),
        "pane": libtmux.Pane(server=legacy, pane_id="%0"),
    }[scope]
    assert legacy_target.cmd("display-message", "-p", "ok") is sentinel_result
    assert len(legacy_calls) == 1
    with pytest.raises(NotImplementedError, match="explicit timeout"):
        legacy_target.cmd("display-message", "-p", "ok", timeout=0.5)
    assert len(legacy_calls) == 1

    forwarded_timeouts: list[float | _UnsetType | None] = []

    class DelegatingServer(libtmux.Server):
        def cmd(
            self,
            cmd: str,
            *args: CmdArg,
            target: str | int | None = None,
            timeout: float | _UnsetType | None = _UNSET,
        ) -> tmux_cmd:
            forwarded_timeouts.append(timeout)
            return super().cmd(cmd, *args, target=target, timeout=timeout)

    modern = DelegatingServer(
        socket_name=session.server.socket_name,
        socket_path=session.server.socket_path,
    )
    window = session.active_window
    assert window is not None
    pane = window.active_pane
    assert pane is not None
    modern_target = {
        "session": libtmux.Session(server=modern, session_id=session.session_id),
        "window": libtmux.Window(server=modern, window_id=window.window_id),
        "pane": libtmux.Pane(server=modern, pane_id=pane.pane_id),
    }[scope]
    res = modern_target.cmd("display-message", "-p", "delegated", timeout=0.5)
    assert res.stdout == ["delegated"]
    assert forwarded_timeouts == [0.5]


def test_server_cmd_allows_engine_attribute_with_timeout(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An _engine attribute does not block stock Server.cmd or super().cmd timeouts."""
    server = session.server
    monkeypatch.setattr(server, "_engine", object(), raising=False)
    res = server.cmd("display-message", "-p", "engine-ok", timeout=0.5)
    assert res.stdout == ["engine-ok"]


@pytest.mark.parametrize("bad_timeout", [True, False, "1"])
def test_non_numeric_timeout_raises_type_error_before_popen(
    monkeypatch: pytest.MonkeyPatch,
    bad_timeout: object,
) -> None:
    """Bool and string timeouts raise TypeError before spawning any subprocess."""

    def refuse_spawn(*_args: object, **_kwargs: object) -> t.NoReturn:
        msg = "invalid timeout reached subprocess.Popen"
        raise AssertionError(msg)

    monkeypatch.setattr(subprocess, "Popen", refuse_spawn)
    typed_bad = t.cast("float", bad_timeout)

    with pytest.raises(TypeError, match="float, int, or None"):
        tmux_cmd("list-sessions", timeout=typed_bad)

    with pytest.raises(TypeError, match="float, int, or None"):
        libtmux.Server(timeout=typed_bad)

    srv = libtmux.Server(socket_name="type-error-check", timeout=1.5)
    with pytest.raises(TypeError, match="float, int, or None"):
        srv.timeout = typed_bad
    assert srv.timeout == 1.5

    with pytest.raises(TypeError, match="float, int, or None"):
        srv.cmd("list-sessions", timeout=typed_bad)

    sess = libtmux.Session(server=srv, session_id="$0")
    with pytest.raises(TypeError, match="float, int, or None"):
        sess.cmd("list-windows", timeout=typed_bad)

    from libtmux.neo import fetch_obj, fetch_objs

    with pytest.raises(TypeError, match="float, int, or None"):
        fetch_objs(srv, "list-sessions", timeout=typed_bad)
    with pytest.raises(TypeError, match="float, int, or None"):
        fetch_obj(srv, "pane_id", "%0", timeout=typed_bad)


@pytest.mark.parametrize(
    "timeout",
    [0, -1, float("nan"), float("inf"), float("-inf")],
)
def test_invalid_deadline_refuses_before_effects(
    server: Server,
    monkeypatch: pytest.MonkeyPatch,
    timeout: float,
) -> None:
    """Non-positive or non-finite timeouts raise ValueError without spawning Popen."""

    def refuse_spawn(*_args: object, **_kwargs: object) -> t.NoReturn:
        msg = "invalid timeout reached subprocess.Popen"
        raise AssertionError(msg)

    monkeypatch.setattr(subprocess, "Popen", refuse_spawn)

    with pytest.raises(ValueError, match="positive finite"):
        tmux_cmd("list-sessions", timeout=timeout)

    with pytest.raises(ValueError, match="positive finite"):
        libtmux.Server(timeout=timeout)

    server.timeout = 2.0
    with pytest.raises(ValueError, match="positive finite"):
        server.timeout = timeout
    assert server.timeout == 2.0
    server.timeout = None

    with pytest.raises(ValueError, match="positive finite"):
        server.cmd("new-session", "-d", "-s", "invalid-deadline", timeout=timeout)

    from libtmux.neo import fetch_obj, fetch_objs

    with pytest.raises(ValueError, match="positive finite"):
        fetch_objs(server, "list-sessions", timeout=timeout)
    with pytest.raises(ValueError, match="positive finite"):
        fetch_obj(server, "pane_id", "%0", timeout=timeout)


def test_deadline_does_not_undo_an_accepted_mutation(server: Server) -> None:
    """An accepted mutation remains when a later command blocks its reply."""
    server.new_session(session_name="accepted-mutation")
    with pytest.raises(exc.TmuxCommandTimeout):
        server.cmd(
            "set-option",
            "-g",
            "@deadline-mutated",
            "1",
            ";",
            "wait-for",
            "never-replied",
            timeout=0.05,
        )
    assert server.cmd("show-options", "-gv", "@deadline-mutated").stdout == ["1"]


@pytest.mark.parametrize("timeout", [1e10, sys.float_info.max])
def test_large_finite_deadline_keeps_native_wait_in_range(
    server: Server,
    timeout: float,
) -> None:
    """A valid large deadline must not overflow the OS wait after spawning."""
    server.new_session(session_name="large-deadline")
    result = server.cmd("display-message", "-p", "large-result", timeout=timeout)
    assert result.stdout == ["large-result"]


def test_deadline_wait_slices_keep_one_client_and_its_output(
    server: Server,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Force one native slice expiry while the original command remains alive."""
    server.new_session(session_name="sliced-wait")
    spawn = subprocess.Popen
    calls = 0
    clients: list[subprocess.Popen[bytes]] = []

    def control(*args: str) -> None:
        child = spawn(
            ["tmux", f"-L{server.socket_name}", *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        _, error = child.communicate(timeout=0.5)
        assert child.returncode == 0, error

    def record(
        command: list[str],
        *,
        stdout: int | None = None,
        stderr: int | None = None,
    ) -> subprocess.Popen[bytes]:
        process = spawn(
            command,
            stdout=stdout,
            stderr=stderr,
        )
        if command[-3:-1] == ["run-shell", "-C"]:
            return process
        clients.append(process)
        communicate = process.communicate

        def sliced(
            input: bytes | None = None,  # noqa: A002 - mirrors subprocess.communicate's keyword.
            timeout: float | None = None,
        ) -> tuple[bytes, bytes]:
            nonlocal calls
            calls += 1
            if calls == 1:
                control("wait-for", "slice-ready")
                try:
                    return communicate(input, timeout=0)
                except subprocess.TimeoutExpired:
                    control("wait-for", "-S", "slice-release")
                    raise
            return communicate(input, timeout=timeout)

        monkeypatch.setattr(process, "communicate", sliced)
        return process

    monkeypatch.setattr(subprocess, "Popen", record)
    result = tmux_cmd(
        f"-L{server.socket_name}",
        "display-message",
        "-p",
        "early",
        ";",
        "wait-for",
        "-S",
        "slice-ready",
        ";",
        "wait-for",
        "slice-release",
        ";",
        "display-message",
        "-p",
        "late",
        timeout=0.5,
    )
    assert result.stdout == ["early", "late"]
    assert calls >= 2
    assert len(clients) == 1


def test_tmux_cmd_raises_on_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify raises if tmux command not found."""
    monkeypatch.setenv("PATH", "")
    with pytest.raises(exc.TmuxCommandNotFound):
        tmux_cmd("-V")


@pytest.mark.parametrize("through_server", [False, True])
@pytest.mark.parametrize(
    ("stdout", "stderr", "exit_code", "stdout_lines", "stderr_lines"),
    [
        (b"", b"", 0, [], []),
        (b"\n", b"\n", 0, [], []),
        (b"first\r\nlast\r", b"error\r\n\r\n", 7, ["first", "last"], ["error"]),
        (b"\xff\n", b"\xfe\n", 19, ["\\xff"], ["\\xfe"]),
    ],
)
@pytest.mark.usefixtures("supported_test_client")
def test_tmux_cmd_preserves_raw_streams(
    tmp_path: pathlib.Path,
    through_server: bool,
    stdout: bytes,
    stderr: bytes,
    exit_code: int,
    stdout_lines: list[str],
    stderr_lines: list[str],
) -> None:
    """Use a controlled client so both subprocess pipes have exact payloads."""
    from libtmux.common import _raw_streams

    script = (
        f"import os; os.write(1, {stdout!r}); os.write(2, {stderr!r}); "
        f"raise SystemExit({exit_code})"
    )
    client = tmp_path / "tmux"
    client.write_text(
        f"#!/bin/sh\nexec {shlex.join([sys.executable, '-c', script])}\n",
        encoding="utf-8",
    )
    client.chmod(0o700)
    if through_server:
        from libtmux.server import Server

        result = Server(socket_path=tmp_path / "sock", tmux_bin=client).cmd(
            "display-message"
        )
    else:
        result = tmux_cmd("display-message", tmux_bin=str(client))

    assert _raw_streams(result) == (stdout, stderr)
    assert result.returncode == exit_code
    assert result.stdout == stdout_lines
    assert result.stderr == stderr_lines
    assert result.process.returncode == exit_code
    assert isinstance(result.process.stdout, io.BufferedIOBase)
    assert isinstance(result.process.stderr, io.BufferedIOBase)


def test_tmux_cmd_unicode(session: Session) -> None:
    """Verify tmux commands with unicode."""
    session.cmd("new-window", "-n", "юникод", "-F", "Ελληνικά", target=3)


class SessionCheckName(t.NamedTuple):
    """Test fixture for test_session_check_name()."""

    test_id: str
    session_name: str | None
    raises: bool
    exc_msg_regex: str | None


SESSION_CHECK_NAME_FIXTURES: list[SessionCheckName] = [
    SessionCheckName(
        test_id="empty_string",
        session_name="",
        raises=True,
        exc_msg_regex="empty",
    ),
    SessionCheckName(
        test_id="none_value",
        session_name=None,
        raises=True,
        exc_msg_regex="empty",
    ),
    SessionCheckName(
        test_id="contains_period",
        session_name="my great session.",
        raises=True,
        exc_msg_regex="contains periods",
    ),
    SessionCheckName(
        test_id="contains_colon",
        session_name="name: great session",
        raises=True,
        exc_msg_regex="contains colons",
    ),
    SessionCheckName(
        test_id="valid_name",
        session_name="new great session",
        raises=False,
        exc_msg_regex=None,
    ),
    SessionCheckName(
        test_id="valid_with_special_chars",
        session_name="ajf8a3fa83fads,,,a",
        raises=False,
        exc_msg_regex=None,
    ),
]


@pytest.mark.parametrize(
    list(SessionCheckName._fields),
    SESSION_CHECK_NAME_FIXTURES,
    ids=[test.test_id for test in SESSION_CHECK_NAME_FIXTURES],
)
def test_session_check_name(
    test_id: str,
    session_name: str | None,
    raises: bool,
    exc_msg_regex: str | None,
) -> None:
    """Verify session_check_name()."""
    if raises:
        with pytest.raises(exc.BadSessionName) as exc_info:
            session_check_name(session_name)
        if exc_msg_regex is not None:
            assert exc_info.match(exc_msg_regex)
    else:
        session_check_name(session_name)


def test_get_libtmux_version() -> None:
    """Verify get_libtmux_version()."""
    from libtmux.__about__ import __version__

    version = get_libtmux_version()
    assert isinstance(version, LooseVersion)
    assert LooseVersion(__version__) == version


def test_tmux_cmd_pre_execution_logging(
    caplog: pytest.LogCaptureFixture,
    server: Server,
) -> None:
    """Verify tmux_cmd logs command before execution."""
    with caplog.at_level(logging.DEBUG, logger="libtmux.common"):
        server.cmd("list-sessions")
    running_records = [
        str(r.tmux_cmd)
        for r in caplog.records
        if hasattr(r, "tmux_cmd") and not hasattr(r, "tmux_exit_code")
    ]
    assert len(running_records) > 0
    assert "list-sessions" in running_records[0]


def test_libtmux_exception_subcommand_default_none() -> None:
    """Backward-compat: existing call sites (no kwarg) get subcommand=None."""
    err = exc.LibTmuxException(["no last window"])
    assert err.subcommand is None
    # str(err) reproduces only the args, preserving pre-0.57 shape.
    assert "no last window" in str(err)
    assert not str(err).startswith(":")


def test_libtmux_exception_subcommand_tags_str() -> None:
    """When ``subcommand`` is set, str(exc) prefixes ``"<subcommand>: …"``."""
    err = exc.LibTmuxException(["no last window"], subcommand="last-window")
    assert err.subcommand == "last-window"
    assert str(err).startswith("last-window:")
    assert "no last window" in str(err)


def test_raise_if_stderr_no_stderr_is_noop(session: libtmux.Session) -> None:
    """``raise_if_stderr`` returns silently when proc.stderr is empty."""
    from libtmux.common import raise_if_stderr

    proc = session.cmd("display-message", "-p", "#{version}")
    raise_if_stderr(proc, "display-message")  # must not raise


def test_raise_if_stderr_raises_with_subcommand_tag(
    session: libtmux.Session,
) -> None:
    """``raise_if_stderr`` raises ``LibTmuxException`` tagged with subcommand."""
    from libtmux.common import raise_if_stderr

    # Provoke a tmux stderr: ask list-clients with a non-existent target.
    proc = session.server.cmd("list-clients", "-t", "$nonexistent_session_id_for_test")
    assert proc.stderr  # sanity check the fixture

    with pytest.raises(exc.LibTmuxException) as excinfo:
        raise_if_stderr(proc, "list-clients")

    assert excinfo.value.subcommand == "list-clients"
    assert str(excinfo.value).startswith("list-clients:")


def test_raise_if_stderr_str_shape_exact(session: libtmux.Session) -> None:
    """Lock down ``str(exc)`` and ``exc.args[0]`` against future drift.

    The breaking-change documentation promises a flat string in
    ``str(exc)`` and a flat string in ``exc.args[0]``. If a future change
    re-introduces a list-shaped ``proc.stderr`` into ``LibTmuxException``,
    this test catches it where ``startswith`` / substring matches won't.
    """
    from libtmux.common import raise_if_stderr

    proc = session.cmd("last-window")
    assert proc.stderr == ["no last window"]

    with pytest.raises(exc.LibTmuxException) as excinfo:
        raise_if_stderr(proc, "last-window")

    assert str(excinfo.value) == "last-window: no last window"
    assert excinfo.value.args == ("no last window",)
    assert excinfo.value.subcommand == "last-window"


@pytest.mark.skipif(
    sys.flags.utf8_mode != 0,
    reason="PYTHONUTF8 mode forces UTF-8, masking the locale bug",
)
def test_tmux_cmd_format_separator_survives_non_utf8_locale(
    session: Session,
) -> None:
    """FORMAT_SEPARATOR must survive a non-UTF-8 locale round-trip through tmux_cmd.

    The decoded text view reads format output as UTF-8 even when Python runs
    under a locale with a different encoding.
    """
    from libtmux.formats import FORMAT_SEPARATOR
    from libtmux.neo import get_output_format, parse_output

    server = session.server

    tmux_version = server._get_version()
    _fields, fmt_str = get_output_format("list-sessions", tmux_version)

    old_lc_ctype = locale.setlocale(locale.LC_CTYPE)
    try:
        locale.setlocale(locale.LC_CTYPE, "C")
        proc = server.cmd("list-sessions", f"-F{fmt_str}")
    finally:
        locale.setlocale(locale.LC_CTYPE, old_lc_ctype)
    assert proc.stdout

    line = proc.stdout[0]

    assert FORMAT_SEPARATOR in line, (
        f"FORMAT_SEPARATOR U+241E not found in output; "
        f"got {line[:80]!r}... (likely decoded with wrong encoding)"
    )

    result = parse_output(line, "list-sessions", tmux_version)
    assert isinstance(result, dict)
    assert "session_id" in result


def test_import_without_stdout_encoding() -> None:
    """Importing libtmux works when ``sys.stdout`` has no ``encoding``.

    Embedders such as editors replace ``sys.stdout`` with objects that lack
    the attribute. A fresh interpreter is used because the import under test
    happens once per process.
    """
    code = textwrap.dedent(
        """
        import sys

        class Stdout:
            def write(self, text):
                return len(text)

            def flush(self):
                pass

        sys.stdout = Stdout()
        import libtmux
        """,
    )

    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr


def test_logged_command_line_masks_environment_values(
    session: Session,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Environment values are masked in command and stdout records; names stay."""
    caplog.set_level(logging.DEBUG, logger="libtmux.common")

    session.set_environment("API_TOKEN", "hunter2")
    session.new_window(environment={"OTHER_TOKEN": "swordfish"})
    env = session.show_environment()
    fetched = session.getenv("API_TOKEN")

    assert env["API_TOKEN"] == "hunter2"
    assert fetched == "hunter2"

    logged_cmds = [
        str(getattr(r, "tmux_cmd", ""))
        for r in caplog.records
        if hasattr(r, "tmux_cmd")
    ]
    logged_stdout = [
        str(line) for r in caplog.records for line in getattr(r, "tmux_stdout", ())
    ]
    assert logged_cmds
    assert logged_stdout
    assert not [
        line for line in logged_cmds if "hunter2" in line or "swordfish" in line
    ]
    assert not [
        line for line in logged_stdout if "hunter2" in line or "swordfish" in line
    ]
    assert [line for line in logged_cmds if "API_TOKEN" in line]
    assert [line for line in logged_cmds if "OTHER_TOKEN=***" in line]
    assert "API_TOKEN=***" in logged_stdout


def test_compat_sentinel_matches_the_builtin() -> None:
    """The backported ``sentinel`` behaves like Python 3.15's built-in."""
    import copy

    from libtmux._compat import sentinel

    unset = sentinel("UNSET")

    assert repr(unset) == "UNSET"
    assert repr(sentinel("UNSET", repr="<unset>")) == "<unset>"
    assert unset is not sentinel("UNSET")
    assert bool(unset) is True
    assert copy.copy(unset) is unset
    assert copy.deepcopy(unset) is unset
    if sys.version_info >= (3, 15):
        import builtins

        assert sentinel is getattr(builtins, "sentinel", None)


def test_compat_sentinel_backport() -> None:
    """The class used before Python 3.15 has the same behaviour."""
    import copy

    from libtmux._compat import _SentinelBackport

    unset = _SentinelBackport("UNSET")

    assert repr(unset) == "UNSET"
    assert repr(_SentinelBackport("UNSET", repr="<unset>")) == "<unset>"
    assert unset is not _SentinelBackport("UNSET")
    assert bool(unset) is True
    assert copy.copy(unset) is unset
    assert copy.deepcopy(unset) is unset


def test_environment_mixin_dispatches_through_cmd_protocol(
    session: Session,
) -> None:
    """``EnvironmentMixin`` forwards global flags and variable ops through ``cmd``."""
    server = session.server
    server.set_environment("CHAR_TEST_VAR", "alpha")
    assert server.getenv("CHAR_TEST_VAR") == "alpha"
    assert server.show_environment()["CHAR_TEST_VAR"] == "alpha"

    server.unset_environment("CHAR_TEST_VAR")
    assert server.getenv("CHAR_TEST_VAR") is None

    server.set_environment("CHAR_TEST_REMOVE", "beta")
    server.remove_environment("CHAR_TEST_REMOVE")
    assert server.getenv("CHAR_TEST_REMOVE") is None


def test_skip_default_fields_repr_mixin_omits_defaults() -> None:
    """``SkipDefaultFieldsReprMixin`` renders only non-default dataclass fields."""
    from libtmux._internal.dataclasses import SkipDefaultFieldsReprMixin

    @dataclasses.dataclass(repr=False)
    class Sample(SkipDefaultFieldsReprMixin):
        name: str
        count: int = 0

    assert repr(Sample("only")) == "Sample(name=only)"
    assert repr(Sample("many", count=3)) == "Sample(name=many, count=3)"


def test_minimum_tmux_is_3_3a() -> None:
    """Tmux 3.3a is accepted and tmux 3.2a is refused."""
    assert support.MINIMUM == "3.3a"
    assert support.is_at_least("3.3a", support.MINIMUM)
    assert not support.is_at_least("3.2a", support.MINIMUM)


def test_no_gate_compares_at_or_below_the_minimum() -> None:
    """No version gate in the library names a release every supported tmux has.

    A gate at or below the minimum can never take its fallback on a supported
    tmux, so it is dead code that reads as live compatibility.
    """
    minimum = LooseVersion(re.sub(r"[a-z-]", "", support.MINIMUM))
    gate = re.compile(r'has_(?:gte|gt|lte|lt)_version\(\s*"([^"]+)"')
    stale: list[str] = []
    for path in sorted(pathlib.Path(libtmux.__file__).parent.rglob("*.py")):
        stale.extend(
            f"{path.name}: {release}"
            for release in gate.findall(path.read_text(encoding="utf-8"))
            if LooseVersion(release) <= minimum
        )

    assert stale == []
