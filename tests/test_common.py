"""Tests for utility functions in libtmux."""

from __future__ import annotations

import dataclasses
import json
import locale
import logging
import os
import pathlib
import pickle
import re
import shutil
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
from libtmux._internal.support.capabilities import capability_since
from libtmux.common import (
    TMUX_MAX_VERSION,
    TMUX_MIN_VERSION,
    escape_trailing_separator,
    get_libtmux_version,
    get_version,
    has_gt_version,
    has_gte_version,
    has_lt_version,
    has_lte_version,
    has_minimum_version,
    has_version,
    session_check_name,
    tmux_cmd,
)
from libtmux.constants import WindowDirection

if t.TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from libtmux.common import CmdArg
    from libtmux.pane import Pane
    from libtmux.server import Server
    from libtmux.session import Session
    from libtmux.window import Window

version_regex = re.compile(r"([0-9]\.[0-9])|(master)")


def test_command_deadline_reaps_only_its_client(
    server: Server,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Observe the real child because raising alone does not prove it was reaped."""
    processes: list[subprocess.Popen[str]] = []
    spawn = subprocess.Popen

    def record(
        command: list[str],
        *,
        stdout: int | None = None,
        stderr: int | None = None,
        text: bool = True,
        encoding: str = "utf-8",
        errors: str = "backslashreplace",
    ) -> subprocess.Popen[str]:
        process = spawn(
            command,
            stdout=stdout,
            stderr=stderr,
            text=text,
            encoding=encoding,
            errors=errors,
        )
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
    processes: list[subprocess.Popen[str]] = []
    spawn = subprocess.Popen

    def record(
        command: list[str],
        *,
        stdout: int | None = None,
        stderr: int | None = None,
        text: bool = True,
        encoding: str = "utf-8",
        errors: str = "backslashreplace",
    ) -> subprocess.Popen[str]:
        process = spawn(
            command,
            stdout=stdout,
            stderr=stderr,
            text=text,
            encoding=encoding,
            errors=errors,
        )
        processes.append(process)

        def interrupted_communicate(
            input: str | None = None,  # noqa: A002
            timeout: float | None = None,
        ) -> tuple[str, str]:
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

    modern = DelegatingServer(socket_name=session.server.socket_name)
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


@pytest.mark.parametrize(
    "entrypoint",
    [
        "session",
        "window",
        "relative_window",
        "pane",
        "window_split",
        "floating_pane",
        "floating_window",
        "respawn_pane",
        "respawn_window",
    ],
)
def test_program_argv_reaches_client_and_program(
    entrypoint: str,
    session: Session,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Preserve argv at both boundaries across every creation/respawn facade."""
    server = session.server
    if entrypoint.startswith("floating") and not has_gte_version(
        capability_since("floating-pane")
    ):
        pytest.skip("floating panes require tmux 3.7")
    binary = shutil.which("tmux")
    assert binary is not None
    assert server.socket_name is not None
    child_env = os.environ.copy()
    child_env.pop("TMUX", None)
    child_env.pop("TMUX_PANE", None)
    prefix = [binary, "-L", server.socket_name]
    received = tmp_path / "received.json"
    program = tmp_path / "receiver.py"
    program.write_text(
        "import json,pathlib,subprocess,sys\n"
        "pathlib.Path(sys.argv[1]).write_text(json.dumps(sys.argv[2:]))\n"
        f"subprocess.run({[*prefix, 'wait-for', '-S', 'argv-ready']!r}, check=True)\n"
        "sys.stdin.readline()\n",
    )
    (tmp_path / "-python").symlink_to(sys.executable)
    arguments = [
        "a b",
        "",
        "$HOME",
        "$(printf expanded)",
        "-n",
        ";",
        "tail;",
        "\\;",
        "\\\\;",
        "mid;dle",
        "#{pane_id}",
        "one\ntwo",
        "λ雪",
    ]
    argv = ["-python", str(program), str(received), *arguments]
    environment = {"PATH": str(tmp_path) + os.pathsep + os.environ["PATH"]}
    monkeypatch.setenv("PATH", environment["PATH"])
    calls: list[list[str]] = []
    native_cmd = server.cmd

    def record(
        cmd: str,
        *args: CmdArg,
        target: str | int | None = None,
        timeout: float | _UnsetType | None = _UNSET,
    ) -> tmux_cmd:
        result = native_cmd(cmd, *args, target=target, timeout=timeout)
        calls.append(result.cmd)
        return result

    window = session.active_window
    pane = window.active_pane
    assert pane is not None
    monkeypatch.setattr(server, "cmd", record)
    if entrypoint == "session":
        created = server.new_session(
            session_name="argv", argv=argv, environment=environment
        )
        target = created.active_window.active_pane
    elif entrypoint == "window":
        target = session.new_window(argv=argv, environment=environment).active_pane
    elif entrypoint == "relative_window":
        target = window.new_window(
            argv=argv,
            environment=environment,
            direction=WindowDirection.After,
        ).active_pane
    elif entrypoint == "pane":
        target = pane.split(argv=argv, environment=environment)
    elif entrypoint == "window_split":
        target = window.split(argv=argv, environment=environment)
    elif entrypoint == "floating_pane":
        target = pane.new_pane(argv=argv, environment=environment)
    elif entrypoint == "floating_window":
        target = window.new_pane(argv=argv, environment=environment)
    elif entrypoint == "respawn_pane":
        pane.respawn(argv=argv, environment=environment, kill=True)
        target = pane
    else:
        window.respawn(argv=argv, environment=environment, kill=True)
        target = window.active_pane
    subprocess.run(
        [*prefix, "wait-for", "argv-ready"],
        env=child_env,
        capture_output=True,
        text=True,
        timeout=1,
        check=True,
    )
    assert json.loads(received.read_text()) == arguments
    assert target is not None
    target.refresh()
    assert target.pane_dead == "0"
    launches = [call for call in calls if "--" in call]
    assert len(launches) == 1
    encoded = [escape_trailing_separator(value) for value in argv]
    assert launches[0][launches[0].index("--") :] == ["--", *encoded]


@pytest.mark.parametrize("spelling", ["absolute", "path", "leading_dash"])
@pytest.mark.parametrize("entrypoint", ["window", "respawn_pane"])
def test_program_argv_lone_program_runs_without_a_shell(
    entrypoint: str,
    spelling: str,
    session: Session,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A one-element argv becomes the pane's process and gets no arguments."""
    server = session.server
    binary = shutil.which("tmux")
    assert binary is not None
    assert server.socket_name is not None
    prefix = [binary, "-L", server.socket_name]
    child_env = os.environ.copy()
    child_env.pop("TMUX", None)
    child_env.pop("TMUX_PANE", None)
    received = tmp_path / "received.json"
    # A name the default shell would split, expand and end a command at.
    name = ("-" if spelling == "leading_dash" else "") + "lone $HOME;"
    program = tmp_path / name
    program.write_text(
        f"#!{sys.executable}\n"
        "import json,os,pathlib,subprocess,sys\n"
        f"pathlib.Path({str(received)!r}).write_text("
        "json.dumps([os.getpid(), sys.argv[1:]]))\n"
        f"subprocess.run({[*prefix, 'wait-for', '-S', 'lone-ready']!r}, check=True)\n"
        "sys.stdin.readline()\n",
    )
    program.chmod(0o755)
    argv = [str(program) if spelling == "absolute" else name]
    # tmux takes a new pane's PATH from the client that asks for it.
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])

    if entrypoint == "window":
        target = session.new_window(argv=argv).active_pane
    else:
        target = session.active_window.active_pane
        assert target is not None
        target.respawn(argv=argv, kill=True)

    subprocess.run(
        [*prefix, "wait-for", "lone-ready"],
        env=child_env,
        capture_output=True,
        text=True,
        timeout=5,
        check=True,
    )
    pid, arguments = json.loads(received.read_text())
    assert arguments == []
    assert target is not None
    target.refresh()
    assert target.pane_pid == str(pid)
    assert target.pane_dead == "0"


@pytest.mark.parametrize("shell", ["sh", "dash", "bash"])
def test_lone_program_launcher_execs_a_leading_dash_name(
    shell: str,
    tmp_path: pathlib.Path,
) -> None:
    """Each shell a system may install as ``/bin/sh`` execs a dash-led name.

    bash reads ``exec -name`` as an option and dash does not, so the launcher
    runs under each one directly; no tmux server picks the shell.
    """
    interpreter = shutil.which(shell)
    if interpreter is None:
        pytest.skip(f"{shell} is not installed")
    program = tmp_path / "-lone"
    program.write_text("#!/bin/sh\nprintf '%s' \"$#\"\n")
    program.chmod(0o755)

    result = subprocess.run(
        [interpreter, "-c", libtmux.common._EXEC_LONE_SCRIPT, "libtmux-exec", "-lone"],
        env={**os.environ, "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"]},
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )

    assert (result.returncode, result.stdout, result.stderr) == (0, "0", "")


def test_program_argv_invalid_inputs_preserve_existing_program(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reject invalid argv before replacement, split, or respawn can mutate."""
    server = session.server
    window = session.active_window
    pane = window.active_pane
    assert pane is not None
    original_pid = pane.pane_pid
    initial = (len(server.sessions), len(session.windows), len(window.panes))
    calls: list[str] = []
    native_cmd = server.cmd

    def record(
        cmd: str,
        *args: CmdArg,
        target: str | int | None = None,
        timeout: float | _UnsetType | None = _UNSET,
    ) -> tmux_cmd:
        calls.append(cmd)
        return native_cmd(cmd, *args, target=target, timeout=timeout)

    monkeypatch.setattr(server, "cmd", record)
    argv_launchers: list[Callable[[Sequence[str]], Session | Window | Pane | None]] = [
        lambda a: server.new_session(
            session_name=session.session_name,
            kill_session=True,
            argv=a,
        ),
        lambda a: session.new_window(
            window_index=str(window.window_index),
            kill_existing=True,
            argv=a,
        ),
        lambda a: window.new_window(argv=a),
        lambda a: pane.split(argv=a),
        lambda a: window.split(argv=a),
        lambda a: pane.new_pane(argv=a),
        lambda a: window.new_pane(argv=a),
        lambda a: pane.respawn(kill=True, argv=a),
        lambda a: window.respawn(kill=True, argv=a),
    ]
    conflict_launchers: list[
        Callable[[Sequence[str], str], Session | Window | Pane | None]
    ] = [
        lambda a, s: server.new_session(
            session_name=session.session_name,
            kill_session=True,
            window_command=s,
            argv=a,
        ),
        lambda a, s: session.new_window(
            window_index=str(window.window_index),
            kill_existing=True,
            window_shell=s,
            argv=a,
        ),
        lambda a, s: window.new_window(window_shell=s, argv=a),
        lambda a, s: pane.split(shell=s, argv=a),
        lambda a, s: window.split(shell=s, argv=a),
        lambda a, s: pane.new_pane(shell=s, argv=a),
        lambda a, s: window.new_pane(shell=s, argv=a),
        lambda a, s: pane.respawn(kill=True, shell=s, argv=a),
        lambda a, s: window.respawn(kill=True, shell=s, argv=a),
    ]
    invalid_sequences: list[list[str]] = [
        [],
        [""],
        ["", "x"],
        ["cat", "\0"],
    ]
    invalid_runtime_inputs: tuple[str | bytes | list[str | int], ...] = (
        "cat -n",
        b"cat",
        ["cat", 1],
    )
    for launch in argv_launchers:
        for argv in invalid_sequences:
            with pytest.raises(ValueError, match="argv"):
                launch(argv)
        for bad_input in invalid_runtime_inputs:
            with pytest.raises(TypeError, match="argv"):
                launch(t.cast("Sequence[str]", bad_input))
    for conflict_launch in conflict_launchers:
        for shell_text in ["cat", ""]:
            with pytest.raises(ValueError, match="argv"):
                conflict_launch(["cat", "-n"], shell_text)
    empty_launchers: list[Callable[[Sequence[str]], Pane]] = [
        lambda a: pane.split(argv=a, empty=True),
        lambda a: window.split(argv=a, empty=True),
        lambda a: pane.new_pane(argv=a, empty=True),
        lambda a: window.new_pane(argv=a, empty=True),
    ]
    for empty_launch in empty_launchers:
        with pytest.raises(ValueError, match="empty"):
            empty_launch(["cat", "-n"])
    assert not set(calls) & {
        "new-session",
        "kill-session",
        "new-window",
        "split-window",
        "new-pane",
        "respawn-pane",
        "respawn-window",
    }
    pane.refresh()
    assert pane.pane_pid == original_pid
    assert initial == (len(server.sessions), len(session.windows), len(window.panes))


def test_has_version() -> None:
    """Test has_version()."""
    assert has_version(str(get_version()))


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
    clients: list[subprocess.Popen[str]] = []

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
        text: bool = True,
        encoding: str = "utf-8",
        errors: str = "backslashreplace",
    ) -> subprocess.Popen[str]:
        process = spawn(
            command,
            stdout=stdout,
            stderr=stderr,
            text=text,
            encoding=encoding,
            errors=errors,
        )
        clients.append(process)
        communicate = process.communicate

        def sliced(
            input: str | None = None,  # noqa: A002 - mirrors subprocess.communicate's keyword.
            timeout: float | None = None,
        ) -> tuple[str, str]:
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


def test_get_version_is_memoized_for_same_tmux_bin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two calls with the same tmux_bin fork tmux -V once.

    Validates the @functools.cache contract: identical-arg calls hit the
    cache after the first miss.
    """
    call_count = {"n": 0}

    class _MockProc:
        stdout: t.ClassVar[list[str]] = ["tmux 3.6a"]
        stderr: t.ClassVar[list[str]] = []

    def _mock_tmux_cmd(*args: CmdArg, tmux_bin: str | None = None) -> _MockProc:
        call_count["n"] += 1
        return _MockProc()

    monkeypatch.setattr(libtmux.common, "tmux_cmd", _mock_tmux_cmd)
    get_version.cache_clear()

    v1 = get_version()
    v2 = get_version()

    assert v1 == v2
    assert call_count["n"] == 1


def test_get_version_cache_keyed_by_tmux_bin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Different tmux_bin args cache independently; same arg revisits hit."""
    call_count = {"n": 0}
    versions = {"/path/a/tmux": "tmux 3.4", "/path/b/tmux": "tmux 3.6a"}

    class _MockProc:
        def __init__(self, line: str) -> None:
            self.stdout = [line]
            self.stderr: list[str] = []

    def _mock_tmux_cmd(
        *args: CmdArg,
        tmux_bin: str | None = None,
    ) -> _MockProc:
        call_count["n"] += 1
        assert tmux_bin is not None
        return _MockProc(versions[tmux_bin])

    monkeypatch.setattr(libtmux.common, "tmux_cmd", _mock_tmux_cmd)
    get_version.cache_clear()

    a1 = get_version(tmux_bin="/path/a/tmux")
    b1 = get_version(tmux_bin="/path/b/tmux")
    a2 = get_version(tmux_bin="/path/a/tmux")

    assert a1 != b1
    assert a1 == a2
    assert call_count["n"] == 2  # /a once, /b once, /a hits cache


def test_get_version_cache_clear_invalidates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """cache_clear() forces a fresh subprocess on the next call."""
    call_count = {"n": 0}

    class _MockProc:
        stdout: t.ClassVar[list[str]] = ["tmux 3.6a"]
        stderr: t.ClassVar[list[str]] = []

    def _mock_tmux_cmd(*args: CmdArg, tmux_bin: str | None = None) -> _MockProc:
        call_count["n"] += 1
        return _MockProc()

    monkeypatch.setattr(libtmux.common, "tmux_cmd", _mock_tmux_cmd)
    get_version.cache_clear()

    get_version()
    get_version()
    assert call_count["n"] == 1

    get_version.cache_clear()
    get_version()
    assert call_count["n"] == 2


def test_get_version_binary_swap_requires_explicit_cache_clear(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Documents the sticky-cache trap when tmux_bin=None and PATH changes.

    Simulates a user upgrading tmux mid-process: two consecutive
    ``get_version()`` calls with ``tmux_bin=None`` see different
    underlying binaries, but the cache pins the first answer. The
    escape hatch is ``get_version.cache_clear()`` — this test asserts
    the trap is real and the escape hatch works.
    """
    versions = ["tmux 3.2a", "tmux 3.6a"]
    call_count = {"n": 0}

    class _MockProc:
        def __init__(self, line: str) -> None:
            self.stdout = [line]
            self.stderr: list[str] = []

    def _mock_tmux_cmd(*args: CmdArg, tmux_bin: str | None = None) -> _MockProc:
        proc = _MockProc(versions[call_count["n"]])
        call_count["n"] += 1
        return proc

    monkeypatch.setattr(libtmux.common, "tmux_cmd", _mock_tmux_cmd)
    get_version.cache_clear()

    first = get_version()
    assert str(first) == "3.2"

    # "Binary swap" — PATH changed, but cache is sticky.
    second = get_version()
    assert str(second) == "3.2"  # Stale: still the cached 3.2a.
    assert call_count["n"] == 1  # No fresh subprocess.

    # Escape hatch.
    get_version.cache_clear()
    third = get_version()
    assert str(third) == "3.6"  # Fresh lookup.
    assert call_count["n"] == 2


def test_tmux_cmd_raises_on_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify raises if tmux command not found."""
    monkeypatch.setenv("PATH", "")
    with pytest.raises(exc.TmuxCommandNotFound):
        tmux_cmd("-V")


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


class VersionComparisonFixture(t.NamedTuple):
    """Test fixture for version comparison functions."""

    test_id: str
    version: str
    comparison_type: t.Literal["gt", "gte", "lt", "lte"]
    expected: bool


VERSION_COMPARISON_FIXTURES: list[VersionComparisonFixture] = [
    # Greater than tests
    VersionComparisonFixture(
        test_id="gt_older_version",
        version="1.6",
        comparison_type="gt",
        expected=True,
    ),
    VersionComparisonFixture(
        test_id="gt_older_version_with_letter",
        version="1.6b",
        comparison_type="gt",
        expected=True,
    ),
    VersionComparisonFixture(
        test_id="gt_newer_version",
        version="4.0",
        comparison_type="gt",
        expected=False,
    ),
    VersionComparisonFixture(
        test_id="gt_newer_version_with_letter",
        version="4.0b",
        comparison_type="gt",
        expected=False,
    ),
    # Greater than or equal tests
    VersionComparisonFixture(
        test_id="gte_older_version",
        version="1.6",
        comparison_type="gte",
        expected=True,
    ),
    VersionComparisonFixture(
        test_id="gte_older_version_with_letter",
        version="1.6b",
        comparison_type="gte",
        expected=True,
    ),
    VersionComparisonFixture(
        test_id="gte_current_version",
        version=str(get_version()),
        comparison_type="gte",
        expected=True,
    ),
    VersionComparisonFixture(
        test_id="gte_newer_version",
        version="4.0",
        comparison_type="gte",
        expected=False,
    ),
    VersionComparisonFixture(
        test_id="gte_newer_version_with_letter",
        version="4.0b",
        comparison_type="gte",
        expected=False,
    ),
    # Less than tests
    VersionComparisonFixture(
        test_id="lt_newer_version_with_letter",
        version="4.0a",
        comparison_type="lt",
        expected=True,
    ),
    VersionComparisonFixture(
        test_id="lt_newer_version",
        version="4.0",
        comparison_type="lt",
        expected=True,
    ),
    VersionComparisonFixture(
        test_id="lt_older_version",
        version="1.7",
        comparison_type="lt",
        expected=False,
    ),
    VersionComparisonFixture(
        test_id="lt_current_version",
        version=str(get_version()),
        comparison_type="lt",
        expected=False,
    ),
    # Less than or equal tests
    VersionComparisonFixture(
        test_id="lte_newer_version_with_letter",
        version="4.0a",
        comparison_type="lte",
        expected=True,
    ),
    VersionComparisonFixture(
        test_id="lte_newer_version",
        version="4.0",
        comparison_type="lte",
        expected=True,
    ),
    VersionComparisonFixture(
        test_id="lte_current_version",
        version=str(get_version()),
        comparison_type="lte",
        expected=True,
    ),
    VersionComparisonFixture(
        test_id="lte_older_version",
        version="1.7",
        comparison_type="lte",
        expected=False,
    ),
    VersionComparisonFixture(
        test_id="lte_older_version_with_letter",
        version="1.7b",
        comparison_type="lte",
        expected=False,
    ),
]


@pytest.mark.parametrize(
    list(VersionComparisonFixture._fields),
    VERSION_COMPARISON_FIXTURES,
    ids=[test.test_id for test in VERSION_COMPARISON_FIXTURES],
)
def test_version_comparison(
    test_id: str,
    version: str,
    comparison_type: t.Literal["gt", "gte", "lt", "lte"],
    expected: bool,
) -> None:
    """Test version comparison functions."""
    comparison_funcs = {
        "gt": has_gt_version,
        "gte": has_gte_version,
        "lt": has_lt_version,
        "lte": has_lte_version,
    }
    assert comparison_funcs[comparison_type](version) == expected


class VersionParsingFixture(t.NamedTuple):
    """Test fixture for version parsing and validation."""

    test_id: str
    mock_stdout: list[str] | None
    mock_stderr: list[str] | None
    mock_platform: str | None
    expected_version: str | None
    raises: bool
    exc_msg_regex: str | None


VERSION_PARSING_FIXTURES: list[VersionParsingFixture] = [
    VersionParsingFixture(
        test_id="master_version",
        mock_stdout=["tmux master"],
        mock_stderr=None,
        mock_platform=None,
        expected_version=f"{TMUX_MAX_VERSION}-master",
        raises=False,
        exc_msg_regex=None,
    ),
    VersionParsingFixture(
        test_id="next_version",
        mock_stdout=["tmux next-3.8"],
        mock_stderr=None,
        mock_platform=None,
        expected_version="3.8",
        raises=False,
        exc_msg_regex=None,
    ),
    VersionParsingFixture(
        test_id="openbsd_version",
        mock_stdout=None,
        mock_stderr=["tmux: unknown option -- V"],
        mock_platform="openbsd 5.2",
        expected_version=f"{TMUX_MAX_VERSION}-openbsd",
        raises=False,
        exc_msg_regex=None,
    ),
    VersionParsingFixture(
        test_id="too_low_version",
        mock_stdout=None,
        mock_stderr=["tmux: unknown option -- V"],
        mock_platform=None,
        expected_version=None,
        raises=True,
        exc_msg_regex="does not meet the minimum tmux version requirement",
    ),
]


@pytest.mark.parametrize(
    list(VersionParsingFixture._fields),
    VERSION_PARSING_FIXTURES,
    ids=[test.test_id for test in VERSION_PARSING_FIXTURES],
)
def test_version_parsing(
    monkeypatch: pytest.MonkeyPatch,
    test_id: str,
    mock_stdout: list[str] | None,
    mock_stderr: list[str] | None,
    mock_platform: str | None,
    expected_version: str | None,
    raises: bool,
    exc_msg_regex: str | None,
) -> None:
    """Test version parsing and validation."""

    class MockTmuxOutput:
        stdout = mock_stdout
        stderr = mock_stderr

    def mock_tmux_cmd(*args: CmdArg, tmux_bin: str | None = None) -> MockTmuxOutput:
        return MockTmuxOutput()

    monkeypatch.setattr(libtmux.common, "tmux_cmd", mock_tmux_cmd)
    if mock_platform is not None:
        monkeypatch.setattr(sys, "platform", mock_platform)

    if raises:
        with pytest.raises(exc.LibTmuxException) as exc_info:
            get_version()
        if exc_msg_regex is not None:
            exc_info.match(exc_msg_regex)
    else:
        assert get_version() == expected_version
        assert has_minimum_version()
        assert has_gte_version(TMUX_MIN_VERSION)
        assert has_gt_version(TMUX_MAX_VERSION)


class VersionValidationFixture(t.NamedTuple):
    """Test fixture for version validation tests."""

    test_id: str
    mock_min_version: str | None
    mock_version: str | None
    check_type: t.Literal["min_version", "has_version", "type_check"]
    raises: bool
    exc_msg_regex: str | None


VERSION_VALIDATION_FIXTURES: list[VersionValidationFixture] = [
    # Letter version tests
    VersionValidationFixture(
        test_id="accepts_letter_in_min_version_1_9a",
        mock_min_version="1.9a",
        mock_version=None,
        check_type="min_version",
        raises=False,
        exc_msg_regex=None,
    ),
    VersionValidationFixture(
        test_id="accepts_letter_in_min_version_1_8a",
        mock_min_version="1.8a",
        mock_version=None,
        check_type="min_version",
        raises=False,
        exc_msg_regex=None,
    ),
    VersionValidationFixture(
        test_id="accepts_version_1_8",
        mock_min_version=None,
        mock_version="1.8",
        check_type="type_check",
        raises=False,
        exc_msg_regex=None,
    ),
    VersionValidationFixture(
        test_id="accepts_version_1_8a",
        mock_min_version=None,
        mock_version="1.8a",
        check_type="type_check",
        raises=False,
        exc_msg_regex=None,
    ),
    VersionValidationFixture(
        test_id="accepts_version_1_9a",
        mock_min_version=None,
        mock_version="1.9a",
        check_type="type_check",
        raises=False,
        exc_msg_regex=None,
    ),
    # Version too low tests
    VersionValidationFixture(
        test_id="rejects_version_1_7",
        mock_min_version=None,
        mock_version="1.7",
        check_type="min_version",
        raises=True,
        exc_msg_regex=r"libtmux only supports",
    ),
    # Additional test cases for version validation
    VersionValidationFixture(
        test_id="accepts_master_version",
        mock_min_version=None,
        mock_version="master",
        check_type="type_check",
        raises=False,
        exc_msg_regex=None,
    ),
    VersionValidationFixture(
        test_id="accepts_next_version",
        mock_min_version=None,
        mock_version="next-3.4",
        check_type="type_check",
        raises=False,
        exc_msg_regex=None,
    ),
    VersionValidationFixture(
        test_id="accepts_openbsd_version",
        mock_min_version=None,
        mock_version="3.3-openbsd",
        check_type="type_check",
        raises=False,
        exc_msg_regex=None,
    ),
    VersionValidationFixture(
        test_id="accepts_dev_version",
        mock_min_version=None,
        mock_version="3.3-dev",
        check_type="type_check",
        raises=False,
        exc_msg_regex=None,
    ),
    VersionValidationFixture(
        test_id="accepts_rc_version",
        mock_min_version=None,
        mock_version="3.3-rc2",
        check_type="type_check",
        raises=False,
        exc_msg_regex=None,
    ),
]


@pytest.mark.parametrize(
    list(VersionValidationFixture._fields),
    VERSION_VALIDATION_FIXTURES,
    ids=[test.test_id for test in VERSION_VALIDATION_FIXTURES],
)
def test_version_validation(
    monkeypatch: pytest.MonkeyPatch,
    test_id: str,
    mock_min_version: str | None,
    mock_version: str | None,
    check_type: t.Literal["min_version", "has_version", "type_check"],
    raises: bool,
    exc_msg_regex: str | None,
) -> None:
    """Test version validation."""
    if mock_min_version is not None:
        monkeypatch.setattr(libtmux.common, "TMUX_MIN_VERSION", mock_min_version)

    if mock_version is not None:

        def mock_get_version(tmux_bin: str | None = None) -> LooseVersion:
            return LooseVersion(mock_version)

        monkeypatch.setattr(libtmux.common, "get_version", mock_get_version)

    if check_type == "min_version":
        if raises:
            with pytest.raises(exc.LibTmuxException) as exc_info:
                has_minimum_version()
            if exc_msg_regex is not None:
                exc_info.match(exc_msg_regex)
        else:
            assert has_minimum_version()
    elif check_type == "type_check":
        assert mock_version is not None  # For type checker
        assert isinstance(has_version(mock_version), bool)


def test_minimum_tmux_is_3_3a(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tmux 3.3a is accepted and tmux 3.2a is refused.

    ``get_version`` drops the patch letter, so 3.3a reports as 3.3 and 3.2a
    as 3.2. It is replaced here because the suite runs one tmux build and the
    comparison is the behaviour under test.
    """
    assert libtmux.common.TMUX_MIN_VERSION == "3.3a"

    monkeypatch.setattr(
        libtmux.common,
        "get_version",
        lambda tmux_bin=None: LooseVersion("3.3"),
    )
    assert has_minimum_version()

    monkeypatch.setattr(
        libtmux.common,
        "get_version",
        lambda tmux_bin=None: LooseVersion("3.2"),
    )
    with pytest.raises(exc.VersionTooLow, match=r"3\.3a and greater"):
        has_minimum_version()


def test_no_gate_compares_at_or_below_the_minimum() -> None:
    """No version gate in the library names a release every supported tmux has.

    A gate at or below the minimum can never take its fallback on a supported
    tmux, so it is dead code that reads as live compatibility.
    """
    minimum = LooseVersion(re.sub(r"[a-z-]", "", libtmux.common.TMUX_MIN_VERSION))
    gate = re.compile(r'has_(?:gte|gt|lte|lt)_version\(\s*"([^"]+)"')
    stale: list[str] = []
    for path in sorted(pathlib.Path(libtmux.__file__).parent.rglob("*.py")):
        stale.extend(
            f"{path.name}: {release}"
            for release in gate.findall(path.read_text(encoding="utf-8"))
            if LooseVersion(release) <= minimum
        )

    assert stale == []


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

    Regression test for the encoding bug introduced in commit 1a5e69a2
    (``tmux_cmd: Remove console_to_str(), use text=True``). When
    ``subprocess.Popen`` receives ``text=True`` without an explicit
    ``encoding="utf-8"``, CPython falls back to the process locale encoding. On
    a ``C`` locale the FORMAT_SEPARATOR character U+241E (UTF-8 bytes
    ``e2 90 9e``) is decoded as escaped bytes, corrupting every
    ``parse_output()`` call downstream.

    This test guards the explicit ``encoding="utf-8"`` passed to
    ``subprocess.Popen`` in ``tmux_cmd.__init__``.
    """
    from libtmux.formats import FORMAT_SEPARATOR
    from libtmux.neo import get_output_format, parse_output

    server = session.server

    tmux_version = str(get_version(tmux_bin=server.tmux_bin))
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
