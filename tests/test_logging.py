"""Tests for libtmux logging contracts."""

from __future__ import annotations

import errno
import logging
import os
import pathlib
import shlex
import sys
import typing as t
from collections.abc import Callable

import pytest

if t.TYPE_CHECKING:
    from libtmux._internal.control_mode import ControlMode
    from libtmux.server import Server
    from libtmux.session import Session


def _capture_info(
    caplog: pytest.LogCaptureFixture,
    logger_name: str,
    message: str,
    action: Callable[[], object],
) -> tuple[t.Any, t.Any]:
    """Run one action and return its single matching lifecycle record."""
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger=logger_name):
        result = action()

    records = [
        record
        for record in caplog.records
        if record.name == logger_name
        and record.levelno == logging.INFO
        and record.getMessage() == message
    ]
    assert len(records) == 1
    return result, t.cast(t.Any, records[0])


def test_tmux_cmd_debug_logging_schema(
    session: Session,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Command records expose the command and bounded output snapshots."""
    server = session.server
    marker = "caller-payload"

    with caplog.at_level(logging.DEBUG, logger="libtmux.common"):
        proc = server.cmd("list-sessions", "-F", marker)

    assert marker in proc.stdout
    records = [
        record
        for record in caplog.records
        if record.getMessage().startswith("tmux command")
    ]
    assert [record.getMessage() for record in records] == [
        "tmux command dispatched",
        "tmux command completed",
    ]
    for record in records:
        rec = t.cast(t.Any, record)
        assert rec.tmux_subcommand == "list-sessions"
        assert rec.tmux_socket == server.socket_name
        assert rec.tmux_cmd.endswith(f"list-sessions -F {marker}")

    dispatched = t.cast(t.Any, records[0])
    assert not hasattr(dispatched, "tmux_stdout")
    assert not hasattr(dispatched, "tmux_stderr")
    completed = t.cast(t.Any, records[-1])
    assert isinstance(completed.tmux_exit_code, int)
    assert completed.tmux_stdout == proc.stdout
    assert completed.tmux_stderr == proc.stderr
    assert completed.tmux_stdout_len == len(proc.stdout)
    assert completed.tmux_stderr_len == 0


def test_fetch_objs_emits_one_command_record_pair(
    session: Session,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A query emits one dispatch/completion pair without duplicate records."""
    from libtmux.neo import fetch_objs

    with caplog.at_level(logging.DEBUG, logger="libtmux"):
        fetch_objs(server=session.server, list_cmd="list-sessions")

    records = [
        record
        for record in caplog.records
        if getattr(record, "tmux_subcommand", None) == "list-sessions"
    ]
    assert [(record.name, record.getMessage()) for record in records] == [
        ("libtmux.common", "tmux command dispatched"),
        ("libtmux.common", "tmux command completed"),
    ]


def test_tmux_cmd_debug_logging_bounds_large_output(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Completion records retain 100 lines and report the full stream lengths."""
    from libtmux.common import tmux_cmd

    stdout_lines = [f"stdout-{index}-π-\x1b[31m" for index in range(150)]
    stderr_lines = [f"stderr-{index}-π-\x1b[31m" for index in range(150)]
    script = (
        "import sys\n"
        "for index in range(150):\n"
        " print(f'stdout-{index}-π-\\x1b[31m')\n"
        " print(f'stderr-{index}-π-\\x1b[31m', file=sys.stderr)\n"
    )

    with caplog.at_level(logging.DEBUG, logger="libtmux.common"):
        proc = tmux_cmd("-c", script, tmux_bin=sys.executable)

    completed = t.cast(
        t.Any,
        next(
            record
            for record in caplog.records
            if record.getMessage() == "tmux command completed"
        ),
    )
    assert proc.stdout == stdout_lines
    assert proc.stderr == stderr_lines
    assert completed.tmux_stdout == stdout_lines[:100]
    assert completed.tmux_stderr == stderr_lines[:100]
    assert completed.tmux_stdout_len == 150
    assert completed.tmux_stderr_len == 150


def test_control_mode_debug_logging_keeps_command_context(
    control_mode: Callable[[], ControlMode],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Control mode exposes the spawned command and structured target fields."""
    with (
        caplog.at_level(logging.DEBUG, logger="libtmux._internal.control_mode"),
        control_mode() as client,
    ):
        target = str(client.session.session_id)

    record = t.cast(
        t.Any,
        next(
            record
            for record in caplog.records
            if record.getMessage() == "control mode client started"
        ),
    )
    assert record.tmux_subcommand == "attach-session"
    assert record.tmux_target == target
    assert "-C attach-session -t" in record.tmux_cmd
    assert shlex.split(record.tmux_cmd)[-1] == target


def test_control_mode_escapes_control_characters_in_target(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Control mode routes tmux_target through object_extra scalar escaping."""
    from libtmux._internal.control_mode import ControlMode

    class _DummyServer:
        tmux_bin = "/bin/false"

        def _socket_args(self) -> list[str]:
            return ["-L", "sock"]

    class _DummySession:
        session_id = "$1\nERROR forged"

    def _stop_launch(*args: object, **kwargs: object) -> t.NoReturn:
        msg = "launch intercepted"
        raise RuntimeError(msg)

    monkeypatch.setattr("libtmux._internal.control_mode.subprocess.Popen", _stop_launch)
    ctl = ControlMode(
        server=t.cast("Server", _DummyServer()),
        session=t.cast("Session", _DummySession()),
    )
    with (
        caplog.at_level(logging.DEBUG, logger="libtmux._internal.control_mode"),
        pytest.raises(RuntimeError, match="launch intercepted"),
    ):
        ctl.__enter__()

    assert ctl._log_extra["tmux_subcommand"] == "attach-session"
    assert ctl._log_extra["tmux_target"] == "'$1\\nERROR forged'"
    assert "\n" not in ctl._log_extra["tmux_target"]


def test_lifecycle_info_logging(
    server: Server,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Lifecycle call sites emit the shared string-valued context schema."""
    from libtmux._internal.log_context import object_extra
    from libtmux.test.random import namer

    session_name = f"log_session_{next(namer)}"
    renamed_session = f"log_session_{next(namer)}"
    window_name = f"log_window_{next(namer)}"
    renamed_window = f"log_window_{next(namer)}"

    session, session_created = _capture_info(
        caplog,
        "libtmux.server",
        "session created",
        lambda: server.new_session(session_name=session_name),
    )
    session_creating = t.cast(
        t.Any,
        next(
            record
            for record in caplog.records
            if record.levelno == logging.DEBUG
            and record.getMessage() == "creating session"
        ),
    )
    _, session_renamed = _capture_info(
        caplog,
        "libtmux.session",
        "session renamed",
        lambda: session.rename_session(renamed_session),
    )
    window, window_created = _capture_info(
        caplog,
        "libtmux.session",
        "window created",
        lambda: session.new_window(window_name=window_name),
    )
    _, window_renamed = _capture_info(
        caplog,
        "libtmux.window",
        "window renamed",
        lambda: window.rename_window(renamed_window),
    )
    pane = window.active_pane
    assert pane is not None
    split_pane, pane_created = _capture_info(
        caplog,
        "libtmux.pane",
        "pane created",
        pane.split,
    )
    _, pane_killed = _capture_info(
        caplog,
        "libtmux.pane",
        "pane killed",
        split_pane.kill,
    )
    _, window_killed = _capture_info(
        caplog,
        "libtmux.session",
        "window killed",
        lambda: session.kill_window(window.window_id),
    )
    doomed_name = f"log_session_{next(namer)}"
    doomed, _ = _capture_info(
        caplog,
        "libtmux.server",
        "session created",
        lambda: server.new_session(session_name=doomed_name),
    )
    _, session_killed = _capture_info(
        caplog,
        "libtmux.server",
        "session killed",
        lambda: server.kill_session(doomed_name),
    )
    replacement, existing_session_killed = _capture_info(
        caplog,
        "libtmux.server",
        "existing session killed",
        lambda: server.new_session(session_name=renamed_session, kill_session=True),
    )
    assert replacement.session_name == renamed_session

    records = [
        session_created,
        session_renamed,
        window_created,
        window_renamed,
        pane_created,
        pane_killed,
        window_killed,
        session_killed,
        existing_session_killed,
    ]
    assert [
        (record.name, record.getMessage(), record.tmux_subcommand) for record in records
    ] == [
        ("libtmux.server", "session created", "new-session"),
        ("libtmux.session", "session renamed", "rename-session"),
        ("libtmux.session", "window created", "new-window"),
        ("libtmux.window", "window renamed", "rename-window"),
        ("libtmux.pane", "pane created", "split-window"),
        ("libtmux.pane", "pane killed", "kill-pane"),
        ("libtmux.session", "window killed", "kill-window"),
        ("libtmux.server", "session killed", "kill-session"),
        ("libtmux.server", "existing session killed", "kill-session"),
    ]
    for record in records:
        assert record.tmux_socket == server.socket_name
        for key in (
            "tmux_subcommand",
            "tmux_socket",
            "tmux_session",
            "tmux_window",
            "tmux_pane",
            "tmux_target",
        ):
            value = getattr(record, key, None)
            assert value is None or isinstance(value, str)

    assert session_created.tmux_session == session_name
    assert (
        session_creating.name,
        session_creating.tmux_subcommand,
        session_creating.tmux_socket,
        session_creating.tmux_session,
    ) == ("libtmux.server", "new-session", server.socket_name, session_name)
    assert session_renamed.tmux_session == renamed_session
    assert window_created.tmux_window == window_name
    assert window_renamed.tmux_window == renamed_window
    assert pane_created.tmux_pane == split_pane.pane_id
    assert pane_killed.tmux_pane == split_pane.pane_id
    assert window_killed.tmux_target == window.window_id
    assert session_killed.tmux_target == doomed.session_name
    assert existing_session_killed.tmux_session == renamed_session
    assert (
        object_extra("kill-session", target="safe\u2028ERROR forged")["tmux_target"]
        == "'safe\\u2028ERROR forged'"
    )


def test_direct_kill_lifecycle_logging(
    server: Server,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Direct kill branches identify the affected or preserved object."""
    from libtmux.test.random import namer

    workspace = server.new_session(session_name=f"log_workspace_{next(namer)}")
    window = workspace.new_window(window_name=f"log_window_{next(namer)}")
    workspace.new_window(window_name=f"log_other_{next(namer)}")
    _, windows_killed = _capture_info(
        caplog,
        "libtmux.window",
        "other windows killed",
        lambda: window.kill(all_except=True),
    )
    window.resize(height=100, width=100)
    pane = window.split()
    window.split()
    _, panes_killed = _capture_info(
        caplog,
        "libtmux.pane",
        "other panes killed",
        lambda: pane.kill(all_except=True),
    )
    workspace.new_window(window_name=f"log_spare_{next(namer)}")
    _, window_killed = _capture_info(
        caplog,
        "libtmux.window",
        "window killed",
        window.kill,
    )

    survivor = server.new_session(session_name=f"log_survivor_{next(namer)}")
    server.new_session(session_name=f"log_other_{next(namer)}")
    _, sessions_killed = _capture_info(
        caplog,
        "libtmux.session",
        "other sessions killed",
        lambda: survivor.kill(all_except=True),
    )
    server.new_session(session_name=f"log_spare_{next(namer)}")
    _, session_killed = _capture_info(
        caplog,
        "libtmux.session",
        "session killed",
        survivor.kill,
    )

    for record in (windows_killed, window_killed):
        assert (
            record.tmux_subcommand,
            record.tmux_window,
            record.tmux_target,
        ) == ("kill-window", window.window_name, window.window_id)
    assert (
        panes_killed.tmux_subcommand,
        panes_killed.tmux_pane,
        panes_killed.tmux_target,
    ) == ("kill-pane", pane.pane_id, pane.pane_id)
    for record in (sessions_killed, session_killed):
        assert (
            record.tmux_subcommand,
            record.tmux_session,
            record.tmux_target,
        ) == ("kill-session", survivor.session_name, survivor.session_id)


def test_server_kill_info_logging(caplog: pytest.LogCaptureFixture) -> None:
    """Killing a server emits its lifecycle record."""
    from libtmux.server import Server
    from libtmux.test.random import namer

    with Server(socket_name=f"libtmux_log_{next(namer)}") as server:
        server.new_session(session_name=f"log_session_{next(namer)}")
        _, record = _capture_info(
            caplog,
            "libtmux.server",
            "server killed",
            server.kill,
        )

    assert record.tmux_subcommand == "kill-server"
    assert record.tmux_socket == server.socket_name


@pytest.mark.parametrize("name", ["worker;", "$0"])
def test_replacement_reports_removal_before_creation_failure(
    server: Server, caplog: pytest.LogCaptureFixture, name: str
) -> None:
    """A failed new-session leaves the old session removed."""
    from libtmux import exc

    server.new_session("keep")
    server.new_session(name)
    caplog.clear()
    with (
        caplog.at_level(logging.INFO, logger="libtmux.server"),
        pytest.raises(exc.LibTmuxException) as caught,
    ):
        server.new_session(name, kill_session=True, x=-1)
    assert caught.value.subcommand == "new-session"
    assert [s.session_name for s in server.sessions] == ["keep"]
    assert [
        record.getMessage()
        for record in caplog.records
        if record.name == "libtmux.server" and record.levelno == logging.INFO
    ] == ["existing session killed"]


def test_server_new_session_propagates_without_logging(
    server: Server,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A propagated tmux failure remains exception data, not a log record."""
    from libtmux import exc

    monkeypatch.setattr(server, "has_session", lambda session_name: True)

    with (
        caplog.at_level(logging.ERROR, logger="libtmux.common"),
        pytest.raises(exc.LibTmuxException, match="kill-session"),
    ):
        server.new_session(session_name="no_such_session", kill_session=True)

    assert [
        record for record in caplog.records if record.levelno == logging.ERROR
    ] == []


def test_environment_failure_propagates_without_logging(
    server: Server,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A translated environment failure remains exception data only."""
    dead = server.new_session(session_name="logging_dead_environment")
    dead.kill()

    with (
        caplog.at_level(logging.ERROR, logger="libtmux.common"),
        pytest.raises(ValueError),
    ):
        dead.set_environment("KEY", "value")

    assert [
        record for record in caplog.records if record.levelno == logging.ERROR
    ] == []


_UNUSABLE_TMUX_CASES = [
    pytest.param("configured-missing", errno.ENOENT, id="configured-missing"),
    pytest.param("default-missing", None, id="default-missing"),
    pytest.param("not-executable", errno.EACCES, id="not-executable"),
    pytest.param("invalid-format", errno.ENOEXEC, id="invalid-format"),
]


def _prepare_unusable_tmux_binary(
    binary_case: str,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[str | None, pathlib.Path]:
    """Build one unusable executable case and return its configured path."""
    tmux_path = tmp_path / "tmux"
    if binary_case == "default-missing":
        monkeypatch.setenv("PATH", "")
        return None, tmux_path
    if binary_case in {"not-executable", "invalid-format"}:
        tmux_path.write_text("not an executable format\n")
        tmux_path.chmod(0o644 if binary_case == "not-executable" else 0o755)
    return str(tmux_path), tmux_path


@pytest.mark.parametrize("loud_api", ["tmux-cmd", "raise-if-dead"])
@pytest.mark.parametrize(("binary_case", "expected_errno"), _UNUSABLE_TMUX_CASES)
def test_loud_apis_preserve_unusable_tmux_diagnostics_without_logging(
    loud_api: str,
    binary_case: str,
    expected_errno: int | None,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Loud APIs preserve available launch facts in one domain exception."""
    from libtmux import exc
    from libtmux.common import tmux_cmd
    from libtmux.server import Server

    tmux_bin, tmux_path = _prepare_unusable_tmux_binary(
        binary_case, tmp_path, monkeypatch
    )

    def run_tmux_cmd() -> object:
        return tmux_cmd("list-sessions", tmux_bin=tmux_bin)

    action = (
        run_tmux_cmd
        if loud_api == "tmux-cmd"
        else Server(tmux_bin=tmux_bin).raise_if_dead
    )

    with (
        caplog.at_level(logging.ERROR, logger="libtmux.common"),
        pytest.raises(exc.TmuxCommandNotFound) as exc_info,
    ):
        action()

    assert [
        record for record in caplog.records if record.levelno == logging.ERROR
    ] == []
    if expected_errno is None:
        assert str(exc_info.value) == "tmux executable not found on PATH"
        assert exc_info.value.__cause__ is None
    else:
        cause = exc_info.value.__cause__
        assert isinstance(cause, OSError)
        assert cause.errno == expected_errno
        assert str(exc_info.value) == str(cause)
        assert str(tmux_path) in str(exc_info.value)


@pytest.mark.parametrize(
    ("accessor", "list_cmd"),
    [
        ("sessions", "list-sessions"),
        ("attached_sessions", "list-sessions"),
        ("clients", "list-clients"),
    ],
)
@pytest.mark.parametrize(("binary_case", "expected_errno"), _UNUSABLE_TMUX_CASES)
def test_lenient_accessors_log_unusable_tmux_diagnostics(
    accessor: str,
    list_cmd: str,
    binary_case: str,
    expected_errno: int | None,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A swallowed launch failure keeps its diagnostic in the boundary record."""
    from libtmux.server import Server

    tmux_bin, tmux_path = _prepare_unusable_tmux_binary(
        binary_case, tmp_path, monkeypatch
    )
    server = Server(tmux_bin=tmux_bin)

    with caplog.at_level(logging.ERROR, logger="libtmux.server"):
        assert list(getattr(server, accessor)) == []

    records = [record for record in caplog.records if record.levelno == logging.ERROR]
    assert len(records) == 1
    record = t.cast(t.Any, records[0])
    assert record.tmux_subcommand == list_cmd
    assert record.tmux_stderr_len == 1
    assert len(record.tmux_stderr) == 1
    diagnostic = record.tmux_stderr[0]
    if expected_errno is None:
        assert diagnostic == "tmux executable not found on PATH"
    else:
        assert os.strerror(expected_errno) in diagnostic
        assert str(tmux_path) in diagnostic


def test_tmux_cmd_unrelated_launch_failure_stays_os_error() -> None:
    """A direct launch resource failure retains trunk's native exception."""
    from libtmux import exc
    from libtmux.common import tmux_cmd

    with pytest.raises(OSError) as exc_info:
        tmux_cmd("set-buffer", "x" * os.sysconf("SC_ARG_MAX"))

    assert not isinstance(exc_info.value, exc.TmuxCommandNotFound)
    assert exc_info.value.errno == errno.E2BIG


@pytest.mark.parametrize(
    ("accessor", "list_cmd"),
    [
        ("sessions", "list-sessions"),
        ("attached_sessions", "list-sessions"),
        ("clients", "list-clients"),
    ],
)
def test_lenient_accessors_log_unrelated_launch_failure(
    accessor: str,
    list_cmd: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Lenient list boundaries still swallow a raw launch resource error."""
    from libtmux.server import Server

    def raise_e2big(*args: object, **kwargs: object) -> None:
        raise OSError(errno.E2BIG, os.strerror(errno.E2BIG), "/configured/tmux")

    monkeypatch.setattr("libtmux.common.subprocess.Popen", raise_e2big)
    server = Server(tmux_bin="/configured/tmux")
    with caplog.at_level(logging.ERROR, logger="libtmux.server"):
        assert list(getattr(server, accessor)) == []

    records = [record for record in caplog.records if record.levelno == logging.ERROR]
    assert len(records) == 1
    record = t.cast(t.Any, records[0])
    assert record.tmux_subcommand == list_cmd
    assert record.tmux_stderr_len == 1
    assert os.strerror(errno.E2BIG) in record.tmux_stderr[0]


def test_raise_if_dead_unrelated_launch_failure_stays_os_error() -> None:
    """The loud server probe does not classify resource errors as unavailable."""
    from libtmux import exc
    from libtmux.server import Server

    server = Server(
        tmux_bin=sys.executable,
        config_file="x" * os.sysconf("SC_ARG_MAX"),
    )
    with pytest.raises(OSError) as exc_info:
        server.raise_if_dead()

    assert not isinstance(exc_info.value, exc.TmuxCommandNotFound)
    assert exc_info.value.errno == errno.E2BIG


@pytest.mark.parametrize(
    "binary_case",
    ["configured-missing", "default-missing", "not-executable", "invalid-format"],
)
def test_is_alive_unusable_binary_stays_quiet(
    binary_case: str,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A health check converts an unusable executable to a quiet false result."""
    from libtmux.server import Server

    tmux_bin: str | None = str(tmp_path / "missing-tmux")
    if binary_case == "default-missing":
        tmux_bin = None
        monkeypatch.setenv("PATH", "")
    elif binary_case in {"not-executable", "invalid-format"}:
        invalid_tmux = tmp_path / "invalid-tmux"
        invalid_tmux.write_text("not an executable format\n")
        invalid_tmux.chmod(0o644 if binary_case == "not-executable" else 0o755)
        tmux_bin = str(invalid_tmux)
    server = Server(tmux_bin=tmux_bin)

    with caplog.at_level(logging.ERROR, logger="libtmux.common"):
        assert not server.is_alive()

    assert [
        record for record in caplog.records if record.levelno == logging.ERROR
    ] == []


@pytest.mark.parametrize(
    ("option_key", "bad_values"),
    [
        ("terminal-features", tuple(range(25))),
        ("command-alias", ("split-pane", "server-info", "choose-tree")),
    ],
)
def test_options_warning_logging_schema(
    caplog: pytest.LogCaptureFixture,
    option_key: str,
    bad_values: tuple[str | int, ...],
) -> None:
    """Malformed values produce one aggregate warning without traceback data."""
    from libtmux._internal.sparse_array import SparseArray
    from libtmux.options import ExplodedUntypedOptionsDict, explode_complex

    bad_options: SparseArray[str | int | bool | None] = SparseArray()
    for index, bad_value in enumerate(bad_values):
        bad_options[index] = bad_value
    payload: ExplodedUntypedOptionsDict = {option_key: bad_options}

    with caplog.at_level(logging.WARNING, logger="libtmux.options"):
        explode_complex(payload)

    records = [
        record
        for record in caplog.records
        if getattr(record, "tmux_option_key", None) == option_key
    ]
    assert len(records) == 1
    record = records[0]
    assert getattr(record, "tmux_option_skipped", None) == len(bad_values)
    assert record.exc_info is None


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (
            ["tmux", "-Lsock", "new-session", "-eKEY=secret"],
            {
                "tmux_cmd": "tmux -Lsock new-session '-eKEY=***'",
                "tmux_subcommand": "new-session",
                "tmux_socket": "sock",
            },
        ),
        (
            ["tmux", "-S", "/tmp/s", "set-buffer", "secret"],
            {
                "tmux_cmd": "tmux -S /tmp/s set-buffer secret",
                "tmux_subcommand": "set-buffer",
                "tmux_socket": "/tmp/s",
            },
        ),
        (
            ["tmux", "-f", "secret-conf", "run-shell", "secret"],
            {
                "tmux_cmd": "tmux -f secret-conf run-shell secret",
                "tmux_subcommand": "run-shell",
            },
        ),
        (
            ["tmux", "-2L", "sock", "list-panes"],
            {
                "tmux_cmd": "tmux -2L sock list-panes",
                "tmux_subcommand": "list-panes",
                "tmux_socket": "sock",
            },
        ),
        (
            ["tmux", "-L", "safe\nforged", "future-command", "secret"],
            {
                "tmux_cmd": "tmux -L 'safe\\nforged' future-command secret",
                "tmux_subcommand": "future-command",
                "tmux_socket": "'safe\\nforged'",
            },
        ),
        (
            ["tmux", "-Z", "operand-secret"],
            {
                "tmux_cmd": "tmux -Z operand-secret",
            },
        ),
        (
            ["tmux", "--future-option=value", "list-sessions", "payload"],
            {
                "tmux_cmd": "tmux --future-option=value list-sessions payload",
            },
        ),
        (
            ["tmux", "--", "future-command", "payload"],
            {
                "tmux_cmd": "tmux -- future-command payload",
                "tmux_subcommand": "future-command",
            },
        ),
        (["tmux", "-V"], {"tmux_cmd": "tmux -V"}),
    ],
)
def test_command_extra_preserves_command_and_extracts_context(
    argv: list[str],
    expected: dict[str, str],
) -> None:
    """Command records retain argv while deriving optional structured fields."""
    from libtmux._internal.log_context import command_extra

    assert command_extra(argv) == expected


@pytest.mark.parametrize("flag", tuple("2CDdhlNquUvV"))
def test_command_extra_parses_boolean_global_flags(flag: str) -> None:
    """Known boolean flags leave the following token as the subcommand."""
    from libtmux._internal.log_context import command_extra

    result = command_extra(["tmux", f"-{flag}", "list-sessions"])

    assert result["tmux_subcommand"] == "list-sessions"


@pytest.mark.parametrize("flag", tuple("cfLST"))
@pytest.mark.parametrize("attached", [False, True])
def test_command_extra_parses_value_global_flags(
    flag: str,
    attached: bool,
) -> None:
    """Known value flags accept attached and separate values."""
    from libtmux._internal.log_context import command_extra

    option = f"-{flag}value" if attached else f"-{flag}"
    argv = ["tmux", option]
    if not attached:
        argv.append("value")
    argv.append("list-sessions")

    result = command_extra(argv)

    assert result["tmux_subcommand"] == "list-sessions"
    if flag in "LS":
        assert result["tmux_socket"] == "value"


def test_command_extra_preserves_unicode_and_escapes_controls() -> None:
    """Printable Unicode remains readable and controls cannot forge log lines."""
    from libtmux._internal.log_context import command_extra

    payload = "snowman ☃ and Ελληνικά"
    result = command_extra(
        ["tmux", "set-buffer", payload, "line\nERROR forged", "nul\0byte"]
    )

    assert payload in result["tmux_cmd"]
    assert "\n" not in result["tmux_cmd"]
    assert "\\nERROR forged" in result["tmux_cmd"]
    assert "\\x00" in result["tmux_cmd"]


def test_command_extra_preserves_large_operand() -> None:
    """Command logging does not truncate a large argv operand."""
    from libtmux._internal.log_context import command_extra

    payload = "x" * 1_000_000
    result = command_extra(["tmux", "set-buffer", payload])

    assert result["tmux_cmd"].endswith(payload)
    assert len(result["tmux_cmd"]) == len(payload) + len("tmux set-buffer ")


def test_session_fixture_setup_logs_no_errors(
    session: Session,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The bundled fixture does not inject ERROR records into test reports."""
    assert session.session_name is not None
    assert [
        record
        for record in caplog.get_records("setup")
        if record.levelno >= logging.ERROR
    ] == []


def test_lookup_path_cannot_forge_a_log_line(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A caller-provided lookup path remains one diagnostic line."""
    from libtmux._internal.query_list import keygetter

    with caplog.at_level(logging.DEBUG, logger="libtmux._internal.query_list"):
        keygetter({}, "missing\nERROR libtmux forged")

    record = caplog.records[-1]
    assert "\n" not in record.getMessage()
    assert "\\nERROR libtmux forged" in record.getMessage()


def test_parse_failure_propagates_without_logging(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A parser failure remains exception data, not a second error channel."""
    from libtmux.formats import FORMAT_SEPARATOR
    from libtmux.neo import parse_output

    row = FORMAT_SEPARATOR.join(["one", "two", "three"]) + FORMAT_SEPARATOR

    with (
        caplog.at_level(logging.ERROR, logger="libtmux.neo"),
        pytest.raises(ValueError, match="zip"),
    ):
        parse_output(row, "list-panes", "3.7")

    assert [
        record for record in caplog.records if record.levelno == logging.ERROR
    ] == []


def test_environment_round_trip_redacts_cmd_and_stdout_only_in_logs(
    session: Session,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Round-trip environment calls return secrets while masking DEBUG records."""
    from libtmux.common import tmux_cmd

    secret = "s3cr3t-round-trip-value"
    dash_secret = "s3cr3t-dash-value"
    multiline_secret = (
        "line1-s3cr3t\nline2=s3cr3t\n-line3-s3cr3t\n-----END OPENSSH PRIVATE KEY-----"
    )
    server = session.server
    socket_arg = f"-L{server.socket_name}"

    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="libtmux.common"):
        session.set_environment("DEPLOY_KEY", secret)
        session.set_environment("-dash_key", dash_secret)
        session.set_environment("MULTI_KEY", multiline_secret)
        server.set_environment("MULTI_KEY", multiline_secret)
        session_env = session.show_environment()
        server_env = server.show_environment()
        session_val = session.getenv("DEPLOY_KEY")
        assert session.session_id is not None
        dash_proc = tmux_cmd(
            socket_arg,
            "show-environment",
            "-t",
            session.session_id,
            "--",
            "-dash_key",
        )
        multi_proc = tmux_cmd(socket_arg, "show-environment", "-g", "MULTI_KEY")
        session_shell_proc = tmux_cmd(
            socket_arg,
            "show-environment",
            "-t",
            session.session_id,
            "-s",
        )
        server_shell_proc = tmux_cmd(
            socket_arg,
            "show-environment",
            "-g",
            "-s",
        )

    assert session_env["DEPLOY_KEY"] == secret
    assert session_env["-dash_key"] == dash_secret
    assert "MULTI_KEY" in session_env
    assert "MULTI_KEY" in server_env
    assert session_val == secret
    assert dash_proc.stdout == [f"-dash_key={dash_secret}"]
    assert multi_proc.stdout == [
        "MULTI_KEY=line1-s3cr3t",
        "line2=s3cr3t",
        "-line3-s3cr3t",
        "-----END OPENSSH PRIVATE KEY-----",
    ]
    assert any(secret in line for line in session_shell_proc.stdout)
    assert any("line1-s3cr3t" in line for line in session_shell_proc.stdout)
    assert any("line1-s3cr3t" in line for line in server_shell_proc.stdout)

    for record in caplog.records:
        tmux_cmd_str = getattr(record, "tmux_cmd", "")
        tmux_stdout = getattr(record, "tmux_stdout", [])
        for needle in (
            secret,
            dash_secret,
            "line1-s3cr3t",
            "line2=s3cr3t",
            "-line3-s3cr3t",
            "-----END OPENSSH PRIVATE KEY-----",
        ):
            assert needle not in tmux_cmd_str
            assert all(needle not in line for line in tmux_stdout)

    stdout_lines = [
        line for record in caplog.records for line in getattr(record, "tmux_stdout", ())
    ]
    assert "DEPLOY_KEY=***" in stdout_lines
    assert "-dash_key=***" in stdout_lines
    assert "MULTI_KEY=***" in stdout_lines
    assert 'DEPLOY_KEY="***"; export DEPLOY_KEY;' in stdout_lines
    assert 'MULTI_KEY="***"; export MULTI_KEY;' in stdout_lines


def test_non_environment_wire_payloads_stay_visible_and_errors_stay_quiet(
    session: Session,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Typed keys and buffers stay visible at DEBUG; raised errors emit no ERROR."""
    from libtmux import exc

    window = session.active_window
    pane = window.active_pane
    assert pane is not None
    server = session.server

    key_payload = "typed-wire-payload"
    buf_payload = "buffer-wire-payload"

    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="libtmux"):
        pane.send_keys(key_payload, enter=False)
        server.set_buffer(buf_payload)
        pane.reset()
        with pytest.raises(exc.LibTmuxException):
            server.kill_session("nonexistent_session_for_logging_check")

    logged_cmds = [
        getattr(record, "tmux_cmd", "")
        for record in caplog.records
        if hasattr(record, "tmux_cmd")
    ]
    assert any(key_payload in cmd for cmd in logged_cmds)
    assert any(buf_payload in cmd for cmd in logged_cmds)
    assert any(
        "send-keys" in cmd and "';'" in cmd and "clear-history" in cmd
        for cmd in logged_cmds
    )
    assert [
        record for record in caplog.records if record.levelno >= logging.ERROR
    ] == []


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        pytest.param(
            ["tmux", "-2L", "sock", "neww", "-de", "TOKEN=secret"],
            {
                "tmux_cmd": "tmux -2L sock neww -de 'TOKEN=***'",
                "tmux_subcommand": "neww",
                "tmux_socket": "sock",
            },
            id="clustered-global-2L-and-subcommand-de",
        ),
        pytest.param(
            ["tmux", "-uS", "/tmp/s", "new-window", "-deTOKEN=secret"],
            {
                "tmux_cmd": "tmux -uS /tmp/s new-window '-deTOKEN=***'",
                "tmux_subcommand": "new-window",
                "tmux_socket": "/tmp/s",
            },
            id="clustered-global-uS-and-attached-de",
        ),
        pytest.param(
            ["tmux", "-Z", "new-session", "-e", "TOKEN=secret"],
            {
                "tmux_cmd": "tmux -Z new-session -e 'TOKEN=***'",
            },
            id="unknown-global-fails-closed-without-metadata",
        ),
        pytest.param(
            ["tmux", "-Z", "optval", "setenv", "TOKEN", "secret"],
            {
                "tmux_cmd": "tmux -Z optval setenv TOKEN '***'",
            },
            id="unknown-global-with-arg-fails-closed",
        ),
        pytest.param(
            ["tmux", "--future-option=value", "splitw", "-Ee", "TOKEN=secret"],
            {
                "tmux_cmd": "tmux --future-option=value splitw -Ee 'TOKEN=***'",
            },
            id="unknown-long-global-fails-closed",
        ),
        pytest.param(
            ["tmux", "respawnp", "-ke", "TOKEN=secret"],
            {
                "tmux_cmd": "tmux respawnp -ke 'TOKEN=***'",
                "tmux_subcommand": "respawnp",
            },
            id="clustered-ke-on-respawnp",
        ),
        pytest.param(
            ["tmux", "sp", "-ht", "%1", "-e", "TOKEN=secret"],
            {
                "tmux_cmd": "tmux sp -ht %1 -e 'TOKEN=***'",
                "tmux_subcommand": "sp",
            },
            id="prefix-sp-and-clustered-ht",
        ),
        pytest.param(
            ["tmux", "popup", "-b", "rounded", "-e", "TOKEN=secret"],
            {
                "tmux_cmd": "tmux popup -b rounded -e 'TOKEN=***'",
                "tmux_subcommand": "popup",
            },
            id="popup-alias-with-b-value-flag",
        ),
        pytest.param(
            ["tmux", "new-w", "-n", "-eFAKE=1", "-e", "REAL=secret"],
            {
                "tmux_cmd": "tmux new-w -n -eFAKE=1 -e 'REAL=***'",
                "tmux_subcommand": "new-w",
            },
            id="value-flag-n-consumes-separate-eFAKE",
        ),
        pytest.param(
            ["tmux", "new-window", "-n-eFAKE=1", "-e", "REAL=secret"],
            {
                "tmux_cmd": "tmux new-window -n-eFAKE=1 -e 'REAL=***'",
                "tmux_subcommand": "new-window",
            },
            id="value-flag-n-consumes-attached-eFAKE",
        ),
        pytest.param(
            ["tmux", "new-window", "-e", "INHERIT_ONLY", "sh", "-e", "PLAIN=arg"],
            {
                "tmux_cmd": "tmux new-window -e INHERIT_ONLY sh -e PLAIN=arg",
                "tmux_subcommand": "new-window",
            },
            id="inherit-env-and-stop-at-first-positional",
        ),
        pytest.param(
            ["tmux", "set-environment", "-gt", "$0", "--", "-dash", "secret"],
            {
                "tmux_cmd": "tmux set-environment -gt '$0' -- -dash '***'",
                "tmux_subcommand": "set-environment",
            },
            id="setenv-clustered-gt-and-double-dash-negative-name",
        ),
        pytest.param(
            ["tmux", "set-environment", "-u", "SECRET"],
            {
                "tmux_cmd": "tmux set-environment -u SECRET",
                "tmux_subcommand": "set-environment",
            },
            id="setenv-unset-flag",
        ),
        pytest.param(
            ["tmux", "set-environment", "-gr", "SECRET", "extra"],
            {
                "tmux_cmd": "tmux set-environment -gr SECRET extra",
                "tmux_subcommand": "set-environment",
            },
            id="setenv-remove-flag-skips-masking",
        ),
        pytest.param(
            ["tmux", "new", "-e", "TOKEN=secret"],
            {
                "tmux_cmd": "tmux new -e 'TOKEN=***'",
                "tmux_subcommand": "new",
            },
            id="new-exact-alias-for-new-session",
        ),
        pytest.param(
            ["tmux", "new-", "-e", "TOKEN=secret"],
            {
                "tmux_cmd": "tmux new- -e TOKEN=secret",
                "tmux_subcommand": "new-",
            },
            id="ambiguous-new-dash-left-unchanged",
        ),
        pytest.param(
            ["tmux", "display-message", "-p", "new-window   -e   KEEP=spaces"],
            {
                "tmux_cmd": "tmux display-message -p 'new-window   -e   KEEP=spaces'",
                "tmux_subcommand": "display-message",
            },
            id="display-message-does-not-collide-with-display-menu",
        ),
        pytest.param(
            [
                "tmux",
                "send-keys",
                "-t",
                "%1",
                "-R",
                ";",
                "clear-history",
                "-t",
                "%1",
            ],
            {
                "tmux_cmd": "tmux send-keys -t %1 -R ';' clear-history -t %1",
                "tmux_subcommand": "send-keys",
            },
            id="pane-reset-standalone-semicolon-preserved",
        ),
        pytest.param(
            ["tmux", "new-window", "-eK=secret;", "display-message", "ok"],
            {
                "tmux_cmd": "tmux new-window '-eK=***;' display-message ok",
                "tmux_subcommand": "new-window",
            },
            id="unescaped-trailing-semicolon-splits-and-reattaches",
        ),
        pytest.param(
            ["tmux", "set-environment", "--", "KEY\\;", "secret\\;"],
            {
                "tmux_cmd": "tmux set-environment -- 'KEY\\;' '***'",
                "tmux_subcommand": "set-environment",
            },
            id="escaped-trailing-semicolon-is-data",
        ),
        pytest.param(
            [
                "tmux",
                "if-shell",
                "-F",
                "1",
                "new-window -e K=secret",
                'display-message  "keep   spaces"',
            ],
            {
                "tmux_cmd": (
                    "tmux if-shell -F 1 "
                    + shlex.quote("new-window -e 'K=***'")
                    + " "
                    + shlex.quote('display-message  "keep   spaces"')
                ),
                "tmux_subcommand": "if-shell",
            },
            id="if-shell-redacts-secret-and-preserves-untouched-whitespace",
        ),
        pytest.param(
            ["tmux", "run-shell", "-C", "setenv TOKEN secret"],
            {
                "tmux_cmd": "tmux run-shell -C " + shlex.quote("setenv TOKEN '***'"),
                "tmux_subcommand": "run-shell",
            },
            id="run-shell-with-C-redacts-carrier",
        ),
        pytest.param(
            ["tmux", "run-shell", "setenv  TOKEN  shell_not_tmux"],
            {
                "tmux_cmd": "tmux run-shell 'setenv  TOKEN  shell_not_tmux'",
                "tmux_subcommand": "run-shell",
            },
            id="run-shell-without-C-leaves-shell-command-untouched",
        ),
        pytest.param(
            [
                "tmux",
                "set-hook",
                "-g",
                "after-new-window",
                "set-environment TOKEN secret",
            ],
            {
                "tmux_cmd": (
                    "tmux set-hook -g after-new-window "
                    + shlex.quote("set-environment TOKEN '***'")
                ),
                "tmux_subcommand": "set-hook",
            },
            id="set-hook-carrier-redacts-command",
        ),
        pytest.param(
            ["tmux", "set-hook", "-g", "session-renamed", 'display-message  "a   b"'],
            {
                "tmux_cmd": (
                    "tmux set-hook -g session-renamed "
                    + shlex.quote('display-message  "a   b"')
                ),
                "tmux_subcommand": "set-hook",
            },
            id="set-hook-carrier-preserves-non-redacted-whitespace",
        ),
        pytest.param(
            ["tmux", "bind-key", "C-b", "new-window -de K=secret"],
            {
                "tmux_cmd": (
                    "tmux bind-key C-b " + shlex.quote("new-window -de 'K=***'")
                ),
                "tmux_subcommand": "bind-key",
            },
            id="bind-key-string-carrier-redacts-command",
        ),
        pytest.param(
            ["tmux", "confirm-before", "setenv K secret"],
            {
                "tmux_cmd": "tmux confirm-before " + shlex.quote("setenv K '***'"),
                "tmux_subcommand": "confirm-before",
            },
            id="confirm-before-carrier-redacts-command",
        ),
        pytest.param(
            ["tmux", "command-prompt", "splitw -e K=secret"],
            {
                "tmux_cmd": "tmux command-prompt " + shlex.quote("splitw -e 'K=***'"),
                "tmux_subcommand": "command-prompt",
            },
            id="command-prompt-carrier-redacts-command",
        ),
        pytest.param(
            [
                "tmux",
                "display-menu",
                "Env",
                "e",
                "new-window -e K=secret",
                "",
                "Say",
                "s",
                'display-message  "two   spaces"',
            ],
            {
                "tmux_cmd": (
                    "tmux display-menu Env e "
                    + shlex.quote("new-window -e 'K=***'")
                    + " '' Say s "
                    + shlex.quote('display-message  "two   spaces"')
                ),
                "tmux_subcommand": "display-menu",
            },
            id="display-menu-triples-and-separator",
        ),
        pytest.param(
            ["tmux", "if-shell", "-F", "1", 'new-window "unterminated'],
            {
                "tmux_cmd": "tmux if-shell -F 1 'new-window \"unterminated'",
                "tmux_subcommand": "if-shell",
            },
            id="malformed-carrier-quotes-do-not-crash",
        ),
        pytest.param(
            [
                "tmux",
                "bind-key",
                "C-b",
                "{",
                "new-window",
                "-e",
                "K=secret",
                ";",
                "setenv",
                "B",
                "secret2",
                "}",
            ],
            {
                "tmux_cmd": (
                    "tmux bind-key C-b '{' new-window -e 'K=***' ';' setenv B '***' '}'"
                ),
                "tmux_subcommand": "bind-key",
            },
            id="bind-key-argv-brace-block",
        ),
        pytest.param(
            ["tmux", "if-shell", "-F", "1", "{ new-window -e K=secret }"],
            {
                "tmux_cmd": (
                    "tmux if-shell -F 1 " + shlex.quote("{ new-window -e 'K=***' }")
                ),
                "tmux_subcommand": "if-shell",
            },
            id="if-shell-string-brace-block-preserves-braces",
        ),
        pytest.param(
            ["tmux", "if-shell", "-F", "1", "ls;neww -e K=secret"],
            {
                "tmux_cmd": ("tmux if-shell -F 1 " + shlex.quote("ls;neww -e 'K=***'")),
                "tmux_subcommand": "if-shell",
            },
            id="if-shell-unspaced-semicolon-chain",
        ),
        pytest.param(
            ["tmux", "bind", "C-b", "display-message ok\nsetenv K secret"],
            {
                "tmux_cmd": (
                    "tmux bind C-b " + ascii("display-message ok\nsetenv K '***'")
                ),
                "tmux_subcommand": "bind",
            },
            id="bind-key-newline-separated-carrier",
        ),
        pytest.param(
            ["tmux", "choose-tree", "-F", "#{session_name}", "ls;setenv K secret"],
            {
                "tmux_cmd": (
                    "tmux choose-tree -F '#{session_name}' "
                    + shlex.quote("ls;setenv K '***'")
                ),
                "tmux_subcommand": "choose-tree",
            },
            id="choose-tree-template-carrier-unspaced-semicolon",
        ),
        pytest.param(
            ["tmux", "display-pa", "-d", "0", "new-window -e K=secret"],
            {
                "tmux_cmd": (
                    "tmux display-pa -d 0 " + shlex.quote("new-window -e 'K=***'")
                ),
                "tmux_subcommand": "display-pa",
            },
            id="display-panes-prefix-carrier",
        ),
        pytest.param(
            ["tmux", "choose-client", "display-message  ok\nlist-clients  -F  x"],
            {
                "tmux_cmd": (
                    "tmux choose-client "
                    + ascii("display-message  ok\nlist-clients  -F  x")
                ),
                "tmux_subcommand": "choose-client",
            },
            id="carrier-newline-preserves-exact-untouched-whitespace",
        ),
    ],
)
def test_command_extra_c_grammar_redaction(
    argv: list[str],
    expected: dict[str, str],
) -> None:
    """Command redaction follows tmux's C option, alias, chain, and carrier grammar."""
    from libtmux._internal.log_context import command_extra

    assert command_extra(argv) == expected


@pytest.mark.parametrize(
    ("argv", "lines", "expected"),
    [
        pytest.param(
            ["tmux", "show-environment"],
            ["-dash=secret2", "API_TOKEN=secret", "-REMOVED", "multiline_tail"],
            ["-dash=***", "API_TOKEN=***", "-REMOVED", "***"],
            id="default-format-with-unset-dash-and-multiline",
        ),
        pytest.param(
            ["tmux", "show-environment"],
            [
                "MULTI_KEY=line1",
                "line2=s3cr3t",
                "-line3-s3cr3t",
                "-----END OPENSSH PRIVATE KEY-----",
                "-SSH_AGENT_PID",
                "-SSH_AUTH_SOCK",
                "-XAUTHORITY",
            ],
            [
                "MULTI_KEY=***",
                "***",
                "***",
                "***",
                "-SSH_AGENT_PID",
                "-SSH_AUTH_SOCK",
                "-XAUTHORITY",
            ],
            id="rb-tree-pem-dash-and-equals-continuations-bounded-by-later-vars",
        ),
        pytest.param(
            ["tmux", "show-environment"],
            [
                "z_key=header",
                "aGVsbG8==",
                "-----END OPENSSH PRIVATE KEY-----",
                "-line3-s3cr3t",
                "line2=s3cr3t",
            ],
            ["z_key=***", "***", "***", "***", "***"],
            id="rb-tree-base64-pem-and-continuations-after-tail-var",
        ),
        pytest.param(
            ["tmux", "-Z", "showenv", "-g"],
            ["GLOBAL_SECRET=value", "-UNSET_GLOBAL"],
            ["GLOBAL_SECRET=***", "-UNSET_GLOBAL"],
            id="unknown-global-and-showenv-alias",
        ),
        pytest.param(
            ["tmux", "show-e", "MULTI"],
            ["MULTI=first", "second=secret", "-third_secret"],
            ["MULTI=***", "***", "***"],
            id="single-variable-multiline-with-equals-and-leading-dash",
        ),
        pytest.param(
            ["tmux", "show-environment", "-gs"],
            [
                'SINGLE="secret"; export SINGLE;',
                "unset REMOVED;",
                'MULTI="line1\\"; export MULTI;',
                "line2_secret",
                'line3"; export MULTI;',
                'AFTER="next_secret"; export AFTER;',
            ],
            [
                'SINGLE="***"; export SINGLE;',
                "unset REMOVED;",
                'MULTI="***"; export MULTI;',
                "***",
                "***",
                'AFTER="***"; export AFTER;',
            ],
            id="shell-format-single-unset-and-escaped-multiline",
        ),
        pytest.param(
            ["tmux", "show-environment", ";", "list-sessions"],
            ["API_TOKEN=secret", "work: 1 windows"],
            ["***", "***"],
            id="chained-standalone-semicolon-masks-all-lines",
        ),
        pytest.param(
            ["tmux", "showenv;", "list-sessions"],
            ["API_TOKEN=secret", "work: 1 windows"],
            ["***", "***"],
            id="chained-attached-semicolon-masks-all-lines",
        ),
        pytest.param(
            ["tmux", "if-shell", "-F", "1", "show-environment"],
            ["API_TOKEN=secret"],
            ["***"],
            id="carrier-show-environment-masks-all-lines",
        ),
        pytest.param(
            ["tmux", "if-shell", "-F", "1", "{ show-environment }"],
            ["API_TOKEN=secret"],
            ["***"],
            id="carrier-string-brace-block-show-environment",
        ),
        pytest.param(
            ["tmux", "if-shell", "-F", "1", "{", "show-environment", "}"],
            ["API_TOKEN=secret"],
            ["***"],
            id="carrier-argv-brace-block-show-environment",
        ),
        pytest.param(
            ["tmux", "if-shell", "-F", "1", "showenv;ls"],
            ["API_TOKEN=secret", "work: 1 windows"],
            ["***", "***"],
            id="carrier-unspaced-semicolon-showenv",
        ),
        pytest.param(
            ["tmux", "choose-tree", "ls\nshow-environment"],
            ["work: 1 windows", "API_TOKEN=secret"],
            ["***", "***"],
            id="choose-tree-newline-show-environment",
        ),
        pytest.param(
            ["tmux", "display-panes", "showenv"],
            ["API_TOKEN=secret"],
            ["***"],
            id="display-panes-carrier-showenv",
        ),
        pytest.param(
            ["tmux", "list-sessions"],
            ["work: 1 windows", "other=value"],
            ["work: 1 windows", "other=value"],
            id="non-show-environment-unchanged",
        ),
    ],
)
def test_redact_stdout_c_grammar(
    argv: list[str],
    lines: list[str],
    expected: list[str],
) -> None:
    """Stdout redaction covers show-environment formats, chains, and carriers."""
    from libtmux._internal.log_context import redact_stdout

    assert redact_stdout(argv, lines) == expected
