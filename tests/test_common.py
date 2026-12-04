"""Tests for utility functions in libtmux."""

from __future__ import annotations

import dataclasses
import locale
import logging
import os
import pathlib
import pickle
import re
import shlex
import shutil
import signal
import subprocess
import sys
import textwrap
import types
import typing as t

import pytest

import libtmux
import libtmux.common
from libtmux import exc
from libtmux._compat import _UNSET, LooseVersion, _UnsetType
from libtmux.common import (
    TMUX_MAX_VERSION,
    TMUX_MIN_VERSION,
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
    processes: set[subprocess.Popen[bytes]] = set()
    communicate = subprocess.Popen[bytes].communicate

    def record_communicate(
        process: subprocess.Popen[bytes],
        input: bytes | None = None,  # noqa: A002
        timeout: float | None = None,
    ) -> tuple[bytes, bytes]:
        processes.add(process)
        return communicate(process, input=input, timeout=timeout)

    server.new_session(session_name="survives-deadline")
    with (
        monkeypatch.context() as patch,
        caplog.at_level(logging.ERROR, logger="libtmux.common"),
        pytest.raises(exc.TmuxCommandTimeout, match="tmux command timed out") as caught,
    ):
        patch.setattr(subprocess.Popen, "communicate", record_communicate)
        tmux_cmd(f"-L{server.socket_name}", "wait-for", "never-signalled", timeout=0.03)
    assert isinstance(caught.value, exc.TmuxTransportError)
    assert isinstance(caught.value, exc.LibTmuxException)
    assert isinstance(caught.value, TimeoutError)
    assert caught.value.timeout == 0.03
    assert caught.value.argv[-2:] == ("wait-for", "never-signalled")
    assert caught.value.cmd[-2:] == ["wait-for", "never-signalled"]
    assert not caplog.records
    assert len(processes) == 1
    (process,) = processes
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
    processes: list[subprocess.Popen[bytes]] = []

    def interrupted_communicate(
        process: subprocess.Popen[bytes],
        input: bytes | None = None,  # noqa: A002
        timeout: float | None = None,
    ) -> t.NoReturn:
        processes.append(process)
        assert process.poll() is None
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(subprocess.Popen, "communicate", interrupted_communicate)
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

    from libtmux.engine import DaemonGuard

    forwarded_timeouts: list[float | _UnsetType | None] = []

    class DelegatingServer(libtmux.Server):
        def cmd(
            self,
            cmd: str,
            *args: CmdArg,
            target: str | int | None = None,
            timeout: float | _UnsetType | None = _UNSET,
            client_args: t.Sequence[str] = (),
            stdin: bytes | None = None,
            env: t.Mapping[str, str] | None = None,
            inherit_env: bool = True,
            cwd: str | os.PathLike[str] | None = None,
            daemon_guard: DaemonGuard | None = None,
        ) -> tmux_cmd:
            forwarded_timeouts.append(timeout)
            return super().cmd(
                cmd,
                *args,
                target=target,
                timeout=timeout,
                client_args=client_args,
                stdin=stdin,
                env=env,
                inherit_env=inherit_env,
                cwd=cwd,
                daemon_guard=daemon_guard,
            )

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
    from libtmux.engine import SubprocessEngine

    server = session.server
    monkeypatch.setattr(
        server,
        "_engine",
        SubprocessEngine.for_server(server),
        raising=False,
    )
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


@pytest.mark.parametrize("through_server", [False, True])
@pytest.mark.parametrize(
    ("command", "stdout", "stderr", "stdout_lines", "stderr_lines"),
    [
        (
            "display-message",
            b"first\r\n\r\nnext\rlast\xff\vkept\r\n\r\n",
            b"\r\nerror\r\n\rnext\xfe\vkept\r\n\r\n",
            ["first", "", "next", "last\\xff\vkept"],
            ["error", "next\\xfe\vkept"],
        ),
        (
            "has-session",
            b"",
            b"\rmissing\r\nlater\r",
            ["missing"],
            ["missing", "later"],
        ),
    ],
)
def test_tmux_cmd_preserves_bytes_and_legacy_lines(
    tmp_path: pathlib.Path,
    through_server: bool,
    command: str,
    stdout: bytes,
    stderr: bytes,
    stdout_lines: list[str],
    stderr_lines: list[str],
) -> None:
    """A real child writes bytes the text view normalizes or discards."""
    script = (
        f"import os; os.write(1, {stdout!r}); os.write(2, {stderr!r}); "
        "raise SystemExit(7)"
    )
    client = tmp_path / "tmux"
    client.write_text(f"#!/bin/sh\nexec {shlex.join([sys.executable, '-c', script])}\n")
    client.chmod(0o700)

    if through_server:
        result = libtmux.Server(socket_name="raw-streams-fixture", tmux_bin=client).cmd(
            command,
        )
    else:
        result = tmux_cmd(command, tmux_bin=str(client))

    assert result.raw_stdout == stdout
    assert result.raw_stderr == stderr
    assert result.returncode == 7
    assert result.stdout == stdout_lines
    assert result.stderr == stderr_lines


def test_raw_streams_require_both_byte_attributes() -> None:
    """Custom command results supply both exact streams or no pair."""
    from libtmux.common import _raw_streams

    assert _raw_streams(types.SimpleNamespace(stdout=[], stderr=[])) is None
    assert _raw_streams(types.SimpleNamespace(raw_stdout=b"")) is None
    assert _raw_streams(types.SimpleNamespace(raw_stdout="", raw_stderr=b"")) is None
    assert _raw_streams(types.SimpleNamespace(raw_stdout=b"", raw_stderr="")) is None
    assert _raw_streams(types.SimpleNamespace(raw_stdout=b"", raw_stderr=b"")) == (
        b"",
        b"",
    )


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


@pytest.mark.skipif(
    sys.platform != "linux" or not has_gte_version("3.7"),
    reason="requires an ASCII filesystem codec and persistent tmux control mode",
)
def test_typed_text_and_paths_over_control_mode(
    session: Session, tmp_path: pathlib.Path
) -> None:
    """Keep typed UTF-8 queries on control mode and preserve byte paths on fallback."""
    script = textwrap.dedent(
        r"""
        import os
        import pathlib
        import shlex
        import sys
        from libtmux import Server
        from libtmux.engine import ControlModeEngine
        from libtmux.test import RecordingEngine

        assert sys.getfilesystemencoding() == "ascii"
        socket_path, session_id, root = sys.argv[1:]
        native = Server(socket_path=socket_path)
        cwd = os.fsencode(root) + b"/raw-\xff"
        os.mkdir(cwd)
        receipt = pathlib.Path(root) / "cwd"
        command = (
            f"pwd -P > {shlex.quote(str(receipt))}; "
            f"tmux -S {shlex.quote(socket_path)} wait-for -S control-cwd; exec cat"
        )

        with ControlModeEngine.for_server(native) as engine:
            recording = RecordingEngine(engine)
            server = Server(socket_path=socket_path, engine=recording)
            session = server.sessions.get(session_id=session_id)
            window = session.new_window(
                "caf\xe9", window_shell=command, start_directory=os.fsdecode(cwd)
            )
            assert window.window_name == "caf\xe9"
            assert [window.window_id] == [
                match.window_id for match in session.search_windows(
                    filter="#{==:#{window_name},caf\xe9}"
                )
            ]
            clients = native.cmd("list-clients", "-F", "#{client_control_mode}")
            assert clients.stdout == ["1"]
            displayed = server.display_message(
                "", format_string="caf\xe9", get_text=True
            )
            assert displayed == ["caf\xe9"]
            assert recording.results[-1]._process is None
            native.wait_for("control-cwd", timeout=1)
            assert receipt.read_bytes() == cwd + b"\n"
        """
    )
    endpoint = session.server.cmd("display-message", "-p", "#{socket_path}")
    assert endpoint.returncode == 0, endpoint.stderr
    (socket_path,) = endpoint.stdout
    assert session.session_id is not None
    outcome = subprocess.run(
        [
            sys.executable,
            "-X",
            "utf8=0",
            "-c",
            script,
            socket_path,
            session.session_id,
            str(tmp_path),
        ],
        capture_output=True,
        env={**os.environ, "LC_ALL": "C", "PYTHONCOERCECLOCALE": "0"},
        check=False,
        timeout=2,
    )
    assert outcome.returncode == 0, outcome.stderr.decode("utf-8", "backslashreplace")


@pytest.mark.parametrize("codec", ["utf-8", "ascii"])
def test_structured_commands_in_c_locale(tmp_path: pathlib.Path, codec: str) -> None:
    """Read Unicode and acknowledge creation under a real C-locale client."""
    binary = shutil.which("tmux")
    assert binary is not None
    # The socket name contains a byte that cannot be passed as UTF-8 text.
    socket = os.fsencode(tmp_path) + b"/s\xff"
    env = dict(os.environ, LC_ALL="C", PYTHONCOERCECLOCALE="0")
    env["PYTHONUTF8"] = "1" if codec == "utf-8" else "0"
    env.pop("TMUX", None)
    env.pop("TMUX_PANE", None)
    env.pop("LIBTMUX_TMUX_FORMAT_SEPARATOR", None)

    native = [binary, "-f/dev/null", b"-S" + socket]
    script = textwrap.dedent(
        r"""
        import os
        import pathlib
        import shlex
        import subprocess
        import sys
        from libtmux import Format, Server
        from libtmux._internal.control_mode import ControlMode

        wanted_codec, path, binary = sys.argv[1:]
        if wanted_codec == "ascii" and sys.platform == "darwin":
            sys.exit(77)  # macOS mandates a UTF-8 filesystem codec.
        assert sys.getfilesystemencoding() == wanted_codec, sys.getfilesystemencoding()
        assert os.environ.get("LC_ALL") == "C"
        assert "TMUX" not in os.environ
        socket = bytes.fromhex(path)
        server = Server(socket_path=os.fsdecode(socket), tmux_bin=binary)
        name = "caf\xe9-\u754c"

        def native(*args, utf8=True):
            return subprocess.run(
                [binary, *("-u",) * utf8, b"-S" + socket, *args],
                check=True, capture_output=True,
                encoding="utf-8", errors="surrogateescape",
            ).stdout.splitlines()

        display = ("display-message", "-p", "-t", "=seed:", "#{window_name}")
        assert native(*display, utf8=False) == ["caf_-__"]
        assert native(*display) == [name]
        assert server.cmd(display[0], *display[1:]).stdout == ["caf_-__"]
        if wanted_codec == "ascii":
            try:
                server.cmd("display-message", "-p", name)
            except UnicodeEncodeError:
                pass
            else:
                raise AssertionError("a raw command bypassed Python's filesystem codec")
        assert server.has_session("seed")
        assert [session.session_name for session in server.sessions] == ["seed"]
        assert [window.window_name for window in server.windows] == [name]
        assert len(server.panes) == 1

        directory = socket.rsplit(b"/", 1)[0] + b"/dir\xff"
        os.mkdir(directory)
        path = pathlib.Path(os.fsdecode(directory))
        expected_cwd = os.path.realpath(directory) + b"\n"

        def cwd_probe(channel):
            receipt = path.parent / channel
            command = (
                f"pwd -P > {shlex.quote(str(receipt))} && "
                f"{shlex.quote(binary)} wait-for -S {channel}; exec /bin/sh"
            )
            return receipt, command

        session_receipt, session_command = cwd_probe("session-cwd")
        created = server.new_session(
            name, window_name=name, window_command=session_command,
            start_directory=path,
        )
        server.wait_for("session-cwd", timeout=1)
        assert session_receipt.read_bytes() == expected_cwd
        assert created.session_name == name
        assert created.window_name == name
        assert server.has_session(name)
        session_target = b"=" + name.encode("utf-8") + b":"
        assert [created.session_id] == native(
            "display-message", "-p", "-t", session_target, "#{session_id}",
        )
        expression = f"#{{==:#{{session_name}},{name}}}"
        for condition in (expression, Format(expression)):
            matches = server.search_sessions(filter=condition)
            assert [match.session_id for match in matches] == [created.session_id]

        client_query = ("list-clients", "-F", "#{client_name}\t#{session_id}")
        with ControlMode(server, created) as control:
            expected = f"{control.client_name}\t{created.session_id}"
            assert native(*client_query) == [expected]
            assert native(*client_query, utf8=False) == [expected.replace("\t", "_")]

        window_name = f"added-{name}"
        window_receipt, window_command = cwd_probe("window-cwd")
        window = created.new_window(
            window_name=window_name, window_shell=window_command, start_directory=path,
        )
        server.wait_for("window-cwd", timeout=1)
        assert window_receipt.read_bytes() == expected_cwd
        assert window.window_name == window_name
        window_target = session_target + window_name.encode("utf-8")
        assert [window.window_id] == native(
            "display-message", "-p", "-t", window_target, "#{window_id}",
        )
        before = native("list-panes", "-t", window_target, "-F#{pane_id}")
        pane = window.active_pane.split(shell="/bin/sh", attach=False)
        after = native("list-panes", "-t", window_target, "-F#{pane_id}")
        assert set(after) - set(before) == {pane.pane_id}

        replacement = server.new_session(
            name, kill_session=True, window_command="/bin/sh",
        )
        assert replacement.session_id != created.session_id
        assert [replacement.session_id] == native(
            "display-message", "-p", "-t", session_target, "#{session_id}",
        )
        """,
    )
    try:
        subprocess.run(
            [
                *native,
                "new-session",
                "-ds",
                "seed",
                "-n",
                "café-界".encode(),
                "/bin/sh",
            ],
            capture_output=True,
            check=True,
            env=env,
        )
        result = subprocess.run(
            [sys.executable, "-c", script, codec, socket.hex(), binary],
            capture_output=True,
            encoding="utf-8",
            check=False,
            env=env,
        )
        if result.returncode == 77:
            pytest.skip("macOS always uses a UTF-8 filesystem codec")
        assert result.returncode == 0, result.stderr
    finally:
        subprocess.run(
            [*native, "kill-server"], capture_output=True, check=False, env=env
        )


@pytest.mark.skipif(
    sys.platform == "darwin", reason="macOS always uses a UTF-8 filesystem codec"
)
@pytest.mark.parametrize(
    "operation",
    [
        "rename-session",
        "rename-window",
        "title",
        "session-cwd",
        "window-cwd",
        "split-cwd",
        "set-env",
        "get-env",
        "create-env",
    ],
)
def test_typed_text_works_in_an_ascii_python(
    tmp_path: pathlib.Path, operation: str
) -> None:
    """Run a typed command in a process whose filesystem codec is really ASCII."""
    binary = shutil.which("tmux")
    assert binary is not None
    env = dict(os.environ, LC_ALL="C", PYTHONCOERCECLOCALE="0", PYTHONUTF8="0")
    env.pop("TMUX", None)
    env.pop("TMUX_PANE", None)
    script = textwrap.dedent(
        r"""
        import os
        import pathlib
        import shlex
        import subprocess
        import sys
        from libtmux import Format, Server

        operation, socket, binary = sys.argv[1:]
        assert sys.getfilesystemencoding() == "ascii", sys.getfilesystemencoding()
        assert os.environ.get("LC_ALL") == "C"
        assert "TMUX" not in os.environ
        server = Server(socket_path=socket, tmux_bin=binary, config_file=os.devnull)
        text = "caf\xe9-\u754c;"
        key = "LIBTMUX_QA_TEXT"

        try:
            session = server.new_session("seed", window_command="/bin/sh")
            window = session.active_window
            if operation == "rename-session":
                session.rename_session(text)
                assert session.session_name == text
                assert server.has_session(text)
            elif operation == "rename-window":
                window.rename_window(text)
                assert window.window_name == text
            elif operation == "title":
                pane = window.active_pane
                pane.set_title(Format(text))
                assert pane.pane_title == text
            elif operation == "set-env":
                session.set_environment(key, text)
                result = subprocess.run(
                    [binary, "-u", "-S" + socket, "show-environment",
                     "-t", session.session_id, key],
                    check=True, capture_output=True,
                )
                assert result.stdout == (key + "=" + text + "\n").encode()
            elif operation == "get-env":
                value = text + "end"
                subprocess.run(
                    [binary, "-S" + socket, "set-environment",
                     "-t", session.session_id, key, value.encode()],
                    check=True, capture_output=True,
                )
                assert session.getenv(key) == value, session.getenv(key)
                assert session.show_environment()[key] == value
            elif operation == "create-env":
                created = server.new_session("with-env", environment={key: text})
                assert created.getenv(key) == text
            else:
                root = pathlib.Path(socket).parent
                directory = str(root / text)
                directory_bytes = directory.encode()
                os.mkdir(directory_bytes)
                receipt = root / "cwd"
                command = (
                    f"pwd -P > {shlex.quote(str(receipt))} && "
                    f"{shlex.quote(binary)} wait-for -S cwd; exec /bin/sh"
                )
                start = Format(directory)
                if operation == "session-cwd":
                    server.new_session(
                        "with-cwd", start_directory=start, window_command=command,
                    )
                elif operation == "window-cwd":
                    session.new_window(start_directory=start, window_shell=command)
                else:
                    window.active_pane.split(
                        start_directory=start, shell=command, attach=False,
                    )
                server.wait_for("cwd", timeout=1)
                assert receipt.read_bytes() == os.path.realpath(directory_bytes) + b"\n"
        finally:
            server.cmd("kill-server")
        """,
    )
    result = subprocess.run(
        [sys.executable, "-c", script, operation, str(tmp_path / "sock"), binary],
        capture_output=True,
        encoding="utf-8",
        check=False,
        env=env,
    )
    assert result.returncode == 0, result.stderr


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
