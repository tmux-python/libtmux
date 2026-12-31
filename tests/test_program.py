"""Fresh program completion, ownership and explicit cleanup."""

from __future__ import annotations

import concurrent.futures
import dataclasses
import errno
import json
import logging
import os
import pathlib
import shlex
import shutil
import subprocess
import sys
import threading
import time
import typing as t
import uuid

import pytest

from libtmux import exc, program
from libtmux._internal.support.capabilities import capability_since
from libtmux.common import has_gte_version
from libtmux.test.retry import retry_until

if t.TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from libtmux.common import CmdArg
    from libtmux.pane import Pane
    from libtmux.session import Session


OWNED_SINCE = capability_since("program-owned")
requires_events = pytest.mark.skipif(
    not has_gte_version(OWNED_SINCE),
    reason="native program observers require tmux 3.8",
)


@pytest.mark.parametrize("failure", ["stderr", "control", "wait"])
def test_native_client_errors_hide_command_payload(
    failure: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Native failures retain argv for explicit inspection without rendering it."""
    secret = "PROGRAM_CLIENT_PAYLOAD_c09b"
    source = {
        "stderr": "import sys; sys.stderr.write('native refusal'); sys.exit(9)",
        "control": "print('%begin 1 1 0\\n%error 1 1 0', flush=True)",
        "wait": "import sys; print('READY', flush=True); sys.stdin.read()",
    }[failure]
    expected = (
        subprocess.TimeoutExpired
        if failure == "wait"
        else subprocess.CalledProcessError
    )
    with caplog.at_level(logging.DEBUG, logger="libtmux.program"):
        client = program._Client(
            (sys.executable, "-c", source, secret),
            program._Environment(os.environ),
        )
        try:
            deadline = time.monotonic() + 1
            cancel = threading.Event()
            with pytest.raises(expected) as raised:
                if failure == "wait":
                    client.until(lambda: b"READY" in client.output, deadline, cancel)
                    client.process.wait(timeout=0)
                elif failure == "control":
                    client.until(lambda: bool(client.frames()), deadline, cancel)
                else:
                    client.until(
                        lambda: (
                            client.process.poll() is not None
                            and not client.selector.get_map()
                        ),
                        deadline,
                        cancel,
                    )
            assert isinstance(
                raised.value, subprocess.CalledProcessError | subprocess.TimeoutExpired
            )
            assert raised.value.cmd[-1] == secret
            assert secret not in str(raised.value)
            assert secret not in repr(raised.value)
        finally:
            client.close()
    records = [record for record in caplog.records if record.name == "libtmux.program"]
    assert records
    assert all(secret not in str(record.__dict__) for record in records)


@requires_events
def test_program_configuration_and_literal_input(
    session: Session, tmp_path: pathlib.Path
) -> None:
    """Configure only the owned window and deliver literal input to its process."""
    parent = session.cmd("display-message", "-p", "#{window_id}|#{pane_id}").stdout
    directory = tmp_path / "work ; space"
    directory.mkdir()
    value = "value ; $HOME\nsecond line"
    text = "literal ; $HOME —"
    job = session.start_program(
        [
            sys.executable,
            "-c",
            (
                "import json,os,sys; "
                "print(json.dumps([os.getcwd(),os.environ['LIBTMUX_PROGRAM_VALUE'],"
                "list(os.get_terminal_size())]),flush=True); "
                "print(json.dumps([sys.stdin.readline(),sys.stdin.readline()]),"
                "flush=True); sys.exit(7)"
            ),
        ],
        start_directory=directory,
        environment={"LIBTMUX_PROGRAM_VALUE": value},
        width=81,
        height=17,
    )
    try:
        job.send_text(text, enter=True)
        job.send_text("second input", enter=True)
        assert job.wait(timeout=1).exit_status == 7
        screen = job.collect()
        assert json.dumps([str(directory), value, [81, 17]]) in screen.text
        assert json.dumps([text + "\n", "second input\n"]) in screen.text
        with pytest.raises(exc.LibTmuxException):
            job.send_text("after exit")
    finally:
        job.terminate()
        job.cleanup()
    assert (
        session.cmd("display-message", "-p", "#{window_id}|#{pane_id}").stdout == parent
    )


@requires_events
def test_run_program_returns_final_result_and_cleans(session: Session) -> None:
    """A completion helper uses the same owner and removes its finished pane."""
    before = session.cmd("list-panes", "-s", "-F", "#{pane_id}").stdout
    result = session.run_program(
        [sys.executable, "-c", "print('final line',end=''); raise SystemExit(7)"]
    )
    assert result.exit.exit_status == 7
    assert result.screen.text == "final line"
    assert session.cmd("list-panes", "-s", "-F", "#{pane_id}").stdout == before


@requires_events
def test_run_program_runs_a_lone_program_without_a_shell(
    session: Session, tmp_path: pathlib.Path
) -> None:
    """A one-element argv runs that file, even when a shell would split its name."""
    script = tmp_path / "lone $HOME;"
    script.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "print(len(sys.argv) - 1, end='')\n"
        "raise SystemExit(7)\n"
    )
    script.chmod(0o755)
    before = session.cmd("list-panes", "-s", "-F", "#{pane_id}").stdout

    result = session.run_program([str(script)])

    assert (result.exit.exit_status, result.exit.exit_signal) == (7, None)
    assert result.screen.text == "0"
    assert session.cmd("list-panes", "-s", "-F", "#{pane_id}").stdout == before


# Words tmux's command parser reads as syntax, grouped by the rule they meet.
PARSER_WORDS: dict[str, tuple[str, ...]] = {
    # A leading % opens a condition unless the word is all % and digits.
    "condition": ("%s", "%if", "%endif", "%hidden", "%1", "%%", "100%"),
    # Characters a shell quoter leaves bare.
    "shell-safe": ("@a", "+b", "=c", "A=1", ":d", ",e", ".f", "/g", "-h", "--"),
    # A comment, a tilde, a brace or a separator at the start of a word.
    "word-start": (
        "#c",
        "#{pane_id}",
        "~",
        "~root",
        "{",
        "}",
        "{a}",
        ";",
        "a;",
        r"\;",
    ),
    # Variables, quotes and escapes inside a word.
    "expansion": (
        "$HOME",
        "${HOME}",
        "it's",
        'say "hi"',
        r"back\slash",
        "\\",
        "two words",
        "tab\there",
        "",
    ),
    # A quoted newline drops the indentation, comment or backslash beside it.
    "newline": ("line\n  indented", "a\n#comment\nb", "a\\\nb", "\n"),
    # A raw 0xff byte reads as the end of the command.
    "byte-0xff": (os.fsdecode(b"a\xffb"),),
}


@requires_events
@pytest.mark.parametrize("words", PARSER_WORDS.values(), ids=PARSER_WORDS.keys())
def test_run_program_passes_parser_syntax_as_arguments(
    session: Session, tmp_path: pathlib.Path, words: tuple[str, ...]
) -> None:
    """Each argument reaches the program byte for byte through tmux's parser."""
    received = tmp_path / "argv"
    record = (
        "import os, sys; "
        "open(sys.argv[1], 'wb').write(b'\\0'.join(map(os.fsencode, sys.argv[2:])))"
    )

    result = session.run_program([sys.executable, "-c", record, str(received), *words])

    assert result.exit.exit_status == 0
    assert received.read_bytes().split(b"\0") == [os.fsencode(word) for word in words]


@requires_events
@pytest.mark.parametrize("words", PARSER_WORDS.values(), ids=PARSER_WORDS.keys())
def test_send_text_passes_parser_syntax_as_input(
    session: Session, tmp_path: pathlib.Path, words: tuple[str, ...]
) -> None:
    """Each text reaches the terminal byte for byte through tmux's parser."""
    received = tmp_path / "received"
    expected = os.fsencode("".join(words)) + b"\r"
    job = session.start_program(
        ["/bin/sh", "-c", 'stty raw -echo && exec cat > "$1"', "sh", str(received)]
    )
    try:
        retry_until(received.exists)
        for word in words:
            job.send_text(word)
        job.send_text("", enter=True)
        retry_until(lambda: len(received.read_bytes()) >= len(expected), raises=False)
        assert received.read_bytes() == expected
    finally:
        job.terminate()
        job.cleanup()


#: One argument of this size is more than tmux's client sends in a command.
MAX_IMSGSIZE = 16384


@requires_events
@pytest.mark.parametrize("entrypoint", ["start_program", "run_program"])
def test_oversized_argv_names_the_cause_and_leaves_no_pane(
    session: Session, entrypoint: str
) -> None:
    """Arguments tmux's client refuses raise its words and leave no pane.

    The client refuses a command whose arguments, each with its terminator,
    exceed ``MAX_IMSGSIZE`` less the command's header:

    - https://github.com/tmux/tmux/blob/3.3a/client.c#L367-L375
    - https://github.com/tmux/tmux/blob/3.3a/compat/imsg.h#L28
    - https://github.com/tmux/tmux/blob/3.8/client.c#L369-L377
    - https://github.com/tmux/tmux/blob/3.8/compat/imsg.h#L30
    """
    server = session.server
    before = [pane.pane_id for pane in server.panes]

    with pytest.raises(exc.LibTmuxException, match="command too long") as caught:
        getattr(session, entrypoint)(["/bin/sh", "-c", "exit 3", "a" * MAX_IMSGSIZE])

    failure = t.cast("program._FailureEvidence", caught.value)
    recovery = failure.owner.recovery
    assert [pane.pane_id for pane in server.panes] == before
    assert failure.cleanup_errors == ()
    assert (recovery.pane_state, recovery.cleanup_pending) == ("removed", False)


@requires_events
def test_oversized_input_names_the_cause_and_keeps_the_program(
    session: Session,
) -> None:
    """Input tmux's client refuses raises its words; the program runs on."""
    job = session.start_program(["/bin/sh", "-c", "read line; exit 5"])
    try:
        with pytest.raises(exc.LibTmuxException, match="command too long"):
            job.send_text("y" * MAX_IMSGSIZE)

        job.send_text("", enter=True)
        assert job.wait().exit_status == 5
    finally:
        job.terminate()
        job.cleanup()


@requires_events
@pytest.mark.parametrize("fault", ["client-cannot-start", "server-rejects"])
def test_launch_tmux_never_ran_leaves_no_pane(
    session: Session, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    """A pane whose launch tmux never ran is still empty, and is removed."""
    server = session.server
    before = [pane.pane_id for pane in server.panes]
    start = program._Client.__init__

    def cannot_start(
        client: program._Client,
        command: tuple[str, ...],
        env: program._Environment,
        limit: int = 16384,
    ) -> None:
        if any("respawn-pane" in word for word in command):
            raise OSError(errno.E2BIG, os.strerror(errno.E2BIG))
        start(client, command, env, limit)

    with monkeypatch.context() as patch:
        if fault == "client-cannot-start":
            patch.setattr(program._Client, "__init__", cannot_start)
        else:
            patch.setattr(program, "_command", lambda *words: "respawn-pane -Z")
        with pytest.raises(exc.LibTmuxException) as caught:
            session.start_program(["/bin/sh", "-c", "exit 3"])

    failure = t.cast("program._FailureEvidence", caught.value)
    assert [pane.pane_id for pane in server.panes] == before
    assert failure.cleanup_errors == ()
    assert failure.owner.recovery.pane_state == "removed"


@requires_events
@pytest.mark.parametrize(
    "template",
    ["hash ## #{{pane_id}}", "#(touch {marker})"],
    ids=["format", "job"],
)
def test_program_start_directory_is_literal(
    session: Session, tmp_path: pathlib.Path, template: str
) -> None:
    """A start directory is a path: no format expands and no ``#()`` job runs."""
    marker = tmp_path / "job-ran"
    directory = tmp_path / template.format(marker=marker)
    directory.mkdir(parents=True)
    received = tmp_path / "cwd"
    record = "import os, sys; open(sys.argv[1], 'w').write(os.getcwd())"

    result = session.run_program(
        [sys.executable, "-c", record, str(received)], start_directory=directory
    )

    assert result.exit.exit_status == 0
    assert (received.read_text(), marker.exists()) == (str(directory), False)


@pytest.mark.parametrize(
    "entrypoint",
    ["capabilities", pytest.param("run_program", marks=requires_events)],
)
def test_native_client_runs_tmux_under_its_linked_name(
    session: Session,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    entrypoint: str,
) -> None:
    """A ``tmux`` that links to a multi-call launcher keeps the name it needs."""
    tmux = shutil.which("tmux")
    assert tmux is not None
    launcher = tmp_path / "launcher"
    launcher.write_text(
        "#!/bin/sh\n"
        'case "${0##*/}" in\n'
        f'tmux) exec {shlex.quote(tmux)} "$@" ;;\n'
        "esac\n"
        'echo "launcher: no program named ${0##*/}" >&2\n'
        "exit 64\n"
    )
    launcher.chmod(0o755)
    shims = tmp_path / "shims"
    shims.mkdir()
    (shims / "tmux").symlink_to(launcher)
    monkeypatch.setenv("PATH", f"{shims}{os.pathsep}{os.environ['PATH']}")

    if entrypoint == "capabilities":
        version = session.cmd("display-message", "-p", "#{version}").stdout
        assert [session.server.capabilities().version] == version
    else:
        result = session.run_program(["/bin/sh", "-c", "exit 7"])
        assert result.exit.exit_status == 7


@requires_events
def test_program_that_exits_at_once_is_observed(session: Session) -> None:
    """Retention and the exit observer are in place before the program starts."""
    job = session.start_program(["/bin/sh", "-c", "exit 7"])
    try:
        assert job.wait(timeout=5).exit_status == 7
    finally:
        job.cleanup()


@requires_events
def test_run_program_cancellation_settles_owned_pane(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancellation after real launch closes the owner without cancelling cleanup."""
    before = session.cmd("list-panes", "-s", "-F", "#{pane_id}").stdout
    wait = program.Program.wait

    def cancel_after_launch(
        owner: program.Program,
        *,
        timeout: float = 5,
        cancel_event: threading.Event | None = None,
    ) -> program.ProgramExit:
        assert cancel_event is not None
        cancel_event.set()
        return wait(owner, timeout=timeout, cancel_event=cancel_event)

    monkeypatch.setattr(program.Program, "wait", cancel_after_launch)
    with pytest.raises(concurrent.futures.CancelledError) as caught:
        session.run_program([sys.executable, "-c", "import os; os.read(0,1)"])
    assert not t.cast("program._FailureEvidence", caught.value).cleanup_errors
    recovery = t.cast("program._FailureEvidence", caught.value).owner.recovery
    assert recovery.pane_state == "removed"
    assert recovery.cleanup_pending is False
    assert session.cmd("list-panes", "-s", "-F", "#{pane_id}").stdout == before


@requires_events
def test_program_recovery_before_creation(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rejected parent leaves no pane or cleanup obligation."""
    missing = dataclasses.replace(session, session_id="$999999999")
    before = session.cmd("list-panes", "-s", "-F", "#{pane_id}").stdout
    with pytest.raises(program.ProgramFailure) as caught:
        missing.start_program([sys.executable, "-c", "raise SystemExit(7)"])
    owner = caught.value.owner
    assert owner.recovery.pane_state == "not-submitted"
    assert owner.recovery.pane_id is None
    assert owner.recovery.cleanup_pending is False

    def no_native_call(
        _args: tuple[str, ...],
        _deadline: float,
        _cancel: threading.Event,
        _limit: int = 16384,
    ) -> t.NoReturn:
        msg = "Effect-free cleanup must not query a pane"
        raise AssertionError(msg)

    with monkeypatch.context() as patch:
        patch.setattr(owner, "_run", no_native_call)
        owner.cleanup()
    assert session.cmd("list-panes", "-s", "-F", "#{pane_id}").stdout == before


@requires_events
@pytest.mark.parametrize("constructor_failure", [False, True])
@pytest.mark.parametrize("operation", ["start", "capabilities"])
def test_program_recovery_retains_unclosed_client(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
    constructor_failure: bool,
    operation: str,
) -> None:
    """Even an effect-free refusal retains native pipes until cleanup succeeds."""
    import selectors

    clients: list[program._Client] = []
    selector = selectors.DefaultSelector

    def cannot_close(client: program._Client) -> t.NoReturn:
        clients.append(client)
        msg = "Native client cleanup is temporarily unavailable"
        raise OSError(msg)

    def broken_selector() -> selectors.BaseSelector:
        selected = selector()

        def fail(
            _fileobj: int | t.IO[bytes],
            _events: int,
            _data: tuple[bytearray, int] | None = None,
        ) -> t.NoReturn:
            msg = "Selector registration failed before pane creation"
            raise OSError(msg)

        monkeypatch.setattr(selected, "register", fail)
        return selected

    try:
        with monkeypatch.context() as patch:
            patch.setattr(program._Client, "close", cannot_close)
            if constructor_failure:
                patch.setattr(selectors, "DefaultSelector", broken_selector)
            with pytest.raises(program.ProgramFailure) as caught:
                if operation == "capabilities":
                    session.server.capabilities()
                else:
                    session.start_program([sys.executable, "-c", "raise SystemExit(7)"])
        owner = caught.value.owner
        assert owner.recovery.pane_state == "not-submitted"
        assert owner.recovery.cleanup_pending is True
        assert caught.value.cleanup_errors
        owner.cleanup()
        assert owner.recovery.cleanup_pending is False
        assert clients and all(client.closed for client in clients)
        assert all(client.process.poll() is not None for client in clients)
    finally:
        for client in clients:
            client.close()


@requires_events
def test_input_refuses_respawn_between_observation_and_dispatch(
    session: Session, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """An external replacement receives no input from the previous owner."""
    job = session.start_program([sys.executable, "-c", "import os; os.read(0,1)"])
    guarded = program.Program._guarded
    gate, done = "input-gate-" + uuid.uuid4().hex, "input-done-" + uuid.uuid4().hex
    report = tmp_path / "replacement-input"
    prefix = list(job._prefix)
    child = (
        "import os,pathlib,select,subprocess; "
        f"subprocess.run({[*prefix, 'wait-for', '-L', gate]!r},check=True); "
        "data=os.read(0,4096) if select.select([0],[],[],0)[0] else b''; "
        f"pathlib.Path({str(report)!r}).write_bytes(data); "
        f"subprocess.run({[*prefix, 'wait-for', '-S', done]!r},check=True)"
    )
    session.cmd("wait-for", "-L", gate)

    def replace_before_input(
        owner: program.Program,
        command: str,
        deadline: float,
        cancel: threading.Event,
        limit: int = 16384,
        *,
        completed_only: bool = False,
        live_only: bool = False,
    ) -> bytes:
        if "send-keys" in command:
            response = session.cmd(
                "respawn-pane", "-k", "-t", owner.pane_id, sys.executable, "-c", child
            )
            assert not response.stderr
        return guarded(
            owner,
            command,
            deadline,
            cancel,
            limit,
            completed_only=completed_only,
            live_only=live_only,
        )

    try:
        with monkeypatch.context() as patch:
            patch.setattr(program.Program, "_guarded", replace_before_input)
            with pytest.raises(exc.LibTmuxException):
                job.send_text("must not reach replacement", enter=True)
        session.cmd("wait-for", "-U", gate)
        job._run(("wait-for", done), time.monotonic() + 1, threading.Event())
        assert report.read_bytes() == b""
        assert job.pane_id in session.cmd("list-panes", "-s", "-F", "#{pane_id}").stdout
    finally:
        job._close_resources()
        session.cmd("kill-pane", "-t", job.pane_id)


@pytest.mark.parametrize("boundary", ["cancel", "deadline"])
def test_program_rechecks_budget_after_retired_client_cleanup(
    session: Session, monkeypatch: pytest.MonkeyPatch, boundary: str
) -> None:
    """Closing a real retained client cannot authorize a later expired dispatch."""
    owner = program._native_owner(session.server)
    retired = program._Client(
        (*owner._prefix, "wait-for", "cleanup-" + uuid.uuid4().hex),
        owner._environment,
    )
    owner._retired.append(retired)
    close = retired.close
    clock = time.monotonic
    deadline, cancel = clock() + 1, threading.Event()
    expired = False

    def finish_cleanup() -> None:
        nonlocal expired
        close()
        if boundary == "cancel":
            cancel.set()
        else:
            expired = True

    def construct_after_stop(
        _client: program._Client,
        _command: tuple[str, ...],
        _env: program._Environment,
        _limit: int = 16384,
    ) -> t.NoReturn:
        msg = "A new native client was constructed after cancellation or expiry"
        raise AssertionError(msg)

    failure = (
        concurrent.futures.CancelledError
        if boundary == "cancel"
        else subprocess.TimeoutExpired
    )
    try:
        with monkeypatch.context() as patch:
            patch.setattr(retired, "close", finish_cleanup)
            patch.setattr(time, "monotonic", lambda: clock() + (2 if expired else 0))
            patch.setattr(program._Client, "__init__", construct_after_stop)
            with pytest.raises(failure):
                owner._run(("display-message", "-p", "unexpected"), deadline, cancel)
    finally:
        close()
    assert retired.closed and retired.process.poll() is not None


def test_native_client_waits_for_exit_after_pipe_eof(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After pipe EOF, wait on the live child instead of an empty selector."""
    client = program._Client(
        (
            sys.executable,
            "-c",
            "import os; os.close(1); os.close(2); os.read(0, 1); raise SystemExit(7)",
        ),
        program._Environment({"PATH": os.defpath, "LANG": "C.UTF-8"}),
    )
    cancel = threading.Event()

    def empty_select(_timeout: float | None = None) -> t.NoReturn:
        msg = "An empty selector cannot observe process exit"
        raise AssertionError(msg)

    try:
        client.until(
            lambda: not client.selector.get_map(), time.monotonic() + 1, cancel
        )
        assert client.process.poll() is None
        with monkeypatch.context() as patch:
            patch.setattr(client.selector, "select", empty_select)
            client.pump(0)
            assert client.process.poll() is None
            assert client.process.stdin is not None
            client.process.stdin.write(b"x")
            client.process.stdin.flush()
            client.until(
                lambda: client.process.poll() is not None, time.monotonic() + 1, cancel
            )
            assert client.process.returncode == 7
    finally:
        client.close()
    assert client.closed and not client.selector.get_map()


@requires_events
def test_program_exit_and_retained_capture(session: Session) -> None:
    """Exit status and capture survive cleanup without deleting the parent."""
    arguments = ["a b", "", "$HOME", "-n", "semi;", "line\nbreak"]
    parent = session.cmd("display-message", "-p", "#{pid}|#{session_id}").stdout
    job = session.start_program(
        [
            sys.executable,
            "-c",
            "import json,sys; print(json.dumps(sys.argv[1:])); sys.exit(7)",
            *arguments,
        ]
    )
    recovery = job.recovery
    assert recovery.pane_state == "receipt-recorded"
    assert recovery.pane_id == job.pane_id
    assert recovery.cleanup_pending is True
    with pytest.raises(dataclasses.FrozenInstanceError):
        setattr(recovery, "cleanup_pending", False)  # noqa: B010
    try:
        result = job.wait(timeout=1)
        assert result.exit_status == 7
        assert result.exit_signal is None
        observation = job.collect(start=-10)
        assert json.dumps(arguments) in observation.text
        assert observation.pane_id == result.pane_id == job.pane_id
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(result, "exit_status", 0)  # noqa: B010
    finally:
        job.cleanup()
    assert recovery.pane_state == "receipt-recorded"
    assert job.recovery.pane_state == "removed"
    assert job.recovery.cleanup_pending is False
    assert session.cmd("display-message", "-p", "#{pid}|#{session_id}").stdout == parent
    assert json.dumps(arguments) in observation.text


@requires_events
def test_unrelated_exit_cannot_complete_program(session: Session) -> None:
    """A real status-9 exit cannot release the selected live status-7 program."""
    job = session.start_program(
        [sys.executable, "-c", "import os; os.read(0,1); raise SystemExit(7)"]
    )
    other = session.start_program([sys.executable, "-c", "raise SystemExit(9)"])
    try:
        assert other.wait(timeout=1).exit_status == 9
        with pytest.raises(exc.WaitTimeout) as caught:
            job.wait(timeout=0.01)
        assert t.cast("program._FailureEvidence", caught.value).last_observation is None
        assert caught.value.__cause__ is not None
        session.cmd("send-keys", "-t", job.pane_id, "x", "Enter")
        assert job.wait(timeout=1).exit_status == 7
    finally:
        job.terminate()
        job.cleanup()
        other.cleanup()


@requires_events
def test_cancel_before_launch_cleans_ready_observer(
    session: Session, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """Cancel at the native readiness boundary, before the producer can run."""
    cancel = threading.Event()
    marker = tmp_path / "started"
    before = session.server.cmd("list-panes", "-a", "-F", "#{pane_id}").stdout
    original = program._Client.until
    clients: list[program._Client] = []

    def ready_then_cancel(
        client: program._Client,
        predicate: Callable[[], bool],
        deadline: float,
        cancel_arg: threading.Event,
    ) -> None:
        original(client, predicate, deadline, cancel_arg)
        if "-C" in client.command:
            clients.append(client)
            cancel.set()

    with monkeypatch.context() as patch:
        patch.setattr(program._Client, "until", ready_then_cancel)
        with pytest.raises(concurrent.futures.CancelledError):
            session.start_program(
                [
                    sys.executable,
                    "-c",
                    "import pathlib,sys; pathlib.Path(sys.argv[1]).touch()",
                    str(marker),
                ],
                cancel_event=cancel,
            )
    assert not marker.exists()
    assert session.server.cmd("list-panes", "-a", "-F", "#{pane_id}").stdout == before
    assert clients and all(client.process.poll() is not None for client in clients)


@requires_events
def test_cleanup_failure_retains_original_and_owner(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Inject cleanup failure after real reaping to exercise paired errors safely."""
    original = OSError("registration read failed")
    cleanup = OSError("observer cleanup failed")
    close = program._Client.close
    until = program._Client.until

    def fail_ready(
        client: program._Client,
        predicate: Callable[[], bool],
        deadline: float,
        cancel_arg: threading.Event,
    ) -> None:
        until(client, predicate, deadline, cancel_arg)
        if "-C" in client.command:
            raise original

    def fail_close(client: program._Client) -> None:
        close(client)
        if "-C" in client.command:
            raise cleanup

    before = session.server.cmd("list-panes", "-a", "-F", "#{pane_id}").stdout
    with monkeypatch.context() as patch:
        patch.setattr(program._Client, "until", fail_ready)
        patch.setattr(program._Client, "close", fail_close)
        with pytest.raises(exc.LibTmuxException) as caught:
            session.start_program([sys.executable, "-c", "raise SystemExit(7)"])
    assert caught.value.__cause__ is original
    assert t.cast("program._FailureEvidence", caught.value).operation_error is original
    assert t.cast("program._FailureEvidence", caught.value).cleanup_errors == (cleanup,)
    t.cast("program._FailureEvidence", caught.value).owner.cleanup()
    assert session.server.cmd("list-panes", "-a", "-F", "#{pane_id}").stdout == before


@requires_events
def test_program_signal_and_capture_admission(session: Session) -> None:
    """Signals stay distinct from exit codes; capture bounds preserve prior evidence."""
    job = session.start_program(
        [
            sys.executable,
            "-c",
            (
                "import os,signal; print('%error 1 2 0',flush=True); "
                "os.kill(os.getpid(),signal.SIGTERM)"
            ),
        ]
    )
    try:
        result = job.wait(timeout=1)
        assert result.exit_status is None
        assert result.exit_signal in ("TERM", "15")
        observation = job.collect(start=-10)
        assert "%error 1 2 0" in observation.text
        with pytest.raises(exc.LibTmuxException, match="max_text_codepoints") as caught:
            job.collect(max_text_codepoints=1)
        assert (
            t.cast("program._FailureEvidence", caught.value).last_capture is observation
        )
        assert (
            t.cast("program._FailureEvidence", caught.value).last_observation is result
        )
        assert isinstance(caught.value.__cause__, ValueError)
    finally:
        job.cleanup()


def test_invalid_program_and_custom_routing_refuse_before_client(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Native creation must never silently bypass an unsupported dispatcher."""

    class _FakeEngine:
        pass

    def forbidden_popen(
        _args: Sequence[str],
        *,
        stdin: int | None = None,
        stdout: int | None = None,
        stderr: int | None = None,
        env: Mapping[str, str] | None = None,
    ) -> t.NoReturn:
        _ = (stdin, stdout, stderr, env)
        pytest.fail("a refused program started a native client")

    def forbidden_cmd(
        _cmd: str,
        *_args: CmdArg,
        target: str | int | None = None,
        timeout: float | None = None,
    ) -> t.NoReturn:
        _ = (target, timeout)
        pytest.fail("a refused program started a native client")

    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "Popen", forbidden_popen)
        for timeout in (-1, float("inf"), float("nan"), True, 10**1000):
            with pytest.raises(ValueError):
                session.start_program(["program", "arg"], timeout=timeout)
        for argv in ([], [""], ["", "arg"], ["program", "\0"]):
            with pytest.raises(ValueError):
                session.start_program(argv)
        with pytest.raises(TypeError):
            session.start_program(t.cast("Sequence[str]", "program"))
        for attribute in ("engine", "_engine"):
            patch.setattr(session.server, attribute, _FakeEngine(), raising=False)
            with pytest.raises(NotImplementedError):
                session.start_program(["program", "arg"])
            patch.delattr(session.server, attribute)
        patch.setattr(session, "cmd", forbidden_cmd)
        with pytest.raises(NotImplementedError):
            session.start_program(["program", "arg"])


@requires_events
def test_program_cancel_and_explicit_termination(session: Session) -> None:
    """Cancelling a wait preserves the live producer and its observer."""
    job = session.start_program([sys.executable, "-c", "import os; os.read(0,1)"])
    cancel = threading.Event()
    cancel.set()
    try:
        with pytest.raises(concurrent.futures.CancelledError):
            job.wait(timeout=1, cancel_event=cancel)
        with pytest.raises(exc.WaitTimeout):
            job.wait(timeout=0)
        with pytest.raises(exc.LibTmuxException, match="running"):
            job.cleanup()
        assert session.cmd(
            "display-message", "-p", "-t", job.pane_id, "#{pane_dead}"
        ).stdout == ["0"]
        terminated = job.terminate()
        assert terminated.pane_removed is True
        assert terminated.exit_status is None
    finally:
        job.cleanup()
    assert session.server.is_alive()


@requires_events
def test_program_rejects_replacement_lifetime(session: Session) -> None:
    """A later program in the same pane cannot supply this program's status."""
    job = session.start_program([sys.executable, "-c", "import os; os.read(0,1)"])
    session.cmd(
        "respawn-pane",
        "-k",
        "-t",
        job.pane_id,
        sys.executable,
        "-c",
        "raise SystemExit(9)",
    )
    try:
        with pytest.raises(exc.LibTmuxException, match="lifetime"):
            job.wait(timeout=1)
        with pytest.raises(exc.LibTmuxException):
            job.terminate()
        with pytest.raises(exc.LibTmuxException):
            job.cleanup()
        assert session.cmd(
            "display-message", "-p", "-t", job.pane_id, "#{pane_id}"
        ).stdout == [job.pane_id]
    finally:
        # The replacement is deliberately created by this test and removed here.
        session.cmd("kill-pane", "-t", job.pane_id)
        job.cleanup()


@requires_events
def test_lost_observer_refuses_destructive_operations(session: Session) -> None:
    """Losing observation cannot authorize killing an unproved program lifetime."""
    job = session.start_program([sys.executable, "-c", "import os; os.read(0,1)"])
    assert job._generation is not None
    job._generation.close()
    try:
        with pytest.raises(exc.LibTmuxException) as caught:
            job.wait(timeout=1)
        assert t.cast("program._FailureEvidence", caught.value).last_observation is None
        assert caught.value.__cause__ is not None
        with pytest.raises(exc.LibTmuxException):
            job.terminate()
        assert session.cmd(
            "display-message", "-p", "-t", job.pane_id, "#{pane_dead}"
        ).stdout == ["0"]
    finally:
        session.cmd("kill-pane", "-t", job.pane_id)
        job.cleanup()


@requires_events
def test_completed_cleanup_preserves_cleanup_cause(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cleanup-only failure keeps the real cause and can be retried."""
    job = session.start_program([sys.executable, "-c", "raise SystemExit(7)"])
    job.wait(timeout=1)
    failure = OSError("generation cleanup failed")
    close = program._Client.close

    def failed_close(client: program._Client) -> None:
        close(client)
        if client is job._generation:
            raise failure

    with monkeypatch.context() as patch:
        patch.setattr(program._Client, "close", failed_close)
        with pytest.raises(exc.LibTmuxException) as caught:
            job.cleanup()
    assert caught.value.__cause__ is failure
    assert t.cast("program._FailureEvidence", caught.value).cleanup_errors == (failure,)
    job.cleanup()


@requires_events
def test_setup_rejects_replaced_server(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Replace an owned test daemon between its creation receipt and setup."""
    guarded = program.Program._guarded
    replacement: list[Pane] = []

    def replace_before_setup(
        job: program.Program,
        commands: str,
        deadline: float,
        cancel: threading.Event,
        limit: int = 16384,
        *,
        completed_only: bool = False,
        live_only: bool = False,
    ) -> bytes:
        if not replacement:
            session.server.kill()
            session.server.new_session(session_name="foreign0")
            parent = session.server.new_session(session_name="foreign1")
            pane = parent.new_window(window_name="foreign").active_pane
            assert pane is not None and pane.pane_id == job.pane_id
            replacement.append(pane)
        return guarded(
            job,
            commands,
            deadline,
            cancel,
            limit,
            completed_only=completed_only,
            live_only=live_only,
        )

    with monkeypatch.context() as patch:
        patch.setattr(program.Program, "_guarded", replace_before_setup)
        with pytest.raises(exc.LibTmuxException, match="ownership") as caught:
            session.start_program([sys.executable, "-c", "raise SystemExit(7)"])
    assert t.cast("program._FailureEvidence", caught.value).cleanup_errors
    assert replacement[0].cmd(
        "display-message", "-p", "#{pane_dead}|#{window_name}"
    ).stdout == ["0|foreign"]
    assert replacement[0].cmd(
        "show-options", "-A", "-p", "-v", "remain-on-exit"
    ).stdout == ["off"]


@requires_events
def test_missing_creation_receipt_stays_uncertain(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Drop a real accepted creation's receipt; do not infer ownership by name."""
    run = program.Program._run
    before = len(session.windows)

    def lose_receipt(
        job: program.Program,
        args: tuple[str, ...],
        deadline: float,
        cancel: threading.Event,
        limit: int = 16384,
    ) -> bytes:
        output = run(job, args, deadline, cancel, limit)
        if args[0] == "if-shell" and args[5].startswith("new-window "):
            return b""
        return output

    with monkeypatch.context() as patch:
        patch.setattr(program.Program, "_run", lose_receipt)
        with pytest.raises(exc.LibTmuxException, match="unknown") as caught:
            session.start_program([sys.executable, "-c", "raise SystemExit(7)"])
    assert t.cast("program._FailureEvidence", caught.value).last_observation is None
    recovery = t.cast("program._FailureEvidence", caught.value).owner.recovery
    assert recovery.pane_state == "unverified"
    assert recovery.pane_id is None
    assert recovery.cleanup_pending is True
    assert len(session.windows) == before + 1


@requires_events
def test_standalone_program_preserves_parent(
    session: Session, tmp_path: pathlib.Path
) -> None:
    """Ignore caller configuration and attachment while preserving its parent."""
    script = pathlib.Path(__file__).parents[1] / "examples" / "owned_program.py"
    (tmp_path / ".tmux.conf").write_text(
        'set-hook -g after-new-session "kill-server"\n'
    )
    environment = {
        **os.environ,
        "HOME": str(tmp_path),
        "TMUX": "caller-attachment,1,0",
        "TMUX_PANE": "%0",
    }
    before = session.cmd(
        "display-message", "-p", "#{pid}|#{session_id}|#{pane_id}|#{pane_pid}"
    ).stdout
    for _ in range(2):
        result = subprocess.run(
            [sys.executable, str(script)],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
            env=environment,
        )
        assert result.stdout == (
            "exit status: 7\nhello from the program\n"
            "received:literal ; $HOME\n"
            "cancelled observation; program completed after retry\n"
        )
        assert (
            session.cmd(
                "display-message", "-p", "#{pid}|#{session_id}|#{pane_id}|#{pane_pid}"
            ).stdout
            == before
        )


@pytest.mark.skipif(
    has_gte_version(OWNED_SINCE), reason="exercise the older-daemon refusal"
)
@pytest.mark.parametrize("entrypoint", ["start_program", "run_program"])
def test_program_version_gate_precedes_creation(
    session: Session, entrypoint: str
) -> None:
    """Refuse unsupported jobs before changing the older daemon."""
    before = session.server.cmd("list-panes", "-a", "-F", "#{pane_id}").stdout
    with pytest.raises(exc.VersionTooLow, match=r"requires tmux 3\.8 or newer"):
        getattr(session, entrypoint)([sys.executable, "-c", "raise SystemExit(7)"])
    assert session.server.cmd("list-panes", "-a", "-F", "#{pane_id}").stdout == before


@requires_events
def test_program_accepts_connected_next_version(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Qualify the next-release spelling without requiring a development binary."""
    run = program.Program._run

    def next_version(
        job: program.Program,
        args: tuple[str, ...],
        deadline: float,
        cancel: threading.Event,
        limit: int = 16384,
    ) -> bytes:
        output = run(job, args, deadline, cancel, limit)
        if args[-1] == "#{pid}|#{start_time}|#{session_id}|#{version}":
            return output.rsplit(b"|", 1)[0] + b"|next-3.9\n"
        return output

    with monkeypatch.context() as patch:
        patch.setattr(program.Program, "_run", next_version)
        job = session.start_program([sys.executable, "-c", "raise SystemExit(7)"])
    try:
        assert job.wait(timeout=1).exit_status == 7
    finally:
        job.cleanup()


@requires_events
@pytest.mark.parametrize("interrupt", [False, True])
def test_interrupted_collection_reaps_only_its_client(
    session: Session, monkeypatch: pytest.MonkeyPatch, interrupt: bool
) -> None:
    """Expire or interrupt a real capture client after acquisition completes."""
    job = session.start_program([sys.executable, "-c", "import os; os.read(0,1)"])
    before = session.cmd(
        "display-message", "-p", "#{pid}|#{pane_id}|#{pane_pid}"
    ).stdout
    original = program._Client.until
    interrupted = KeyboardInterrupt()
    clients: list[program._Client] = []

    def native_wait(
        client: program._Client,
        predicate: t.Callable[[], bool],
        deadline: float,
        cancel: threading.Event,
    ) -> None:
        if client.command[-1] == "never-signalled-program-client":
            clients.append(client)
            if interrupt:
                raise interrupted
            deadline = time.monotonic() - 1
        original(client, predicate, deadline, cancel)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(
                job,
                "_guard",
                lambda _, **kwargs: ("wait-for", "never-signalled-program-client"),
            )
            patch.setattr(program._Client, "until", native_wait)
            with pytest.raises(
                KeyboardInterrupt if interrupt else exc.WaitTimeout
            ) as caught:
                job.collect()
        if interrupt:
            assert caught.value is interrupted
        assert clients and all(client.closed for client in clients)
        assert all(client.process.poll() is not None for client in clients)
        assert (
            session.cmd("display-message", "-p", "#{pid}|#{pane_id}|#{pane_pid}").stdout
            == before
        )
    finally:
        for client in clients:
            client.close()
        job.terminate()
        job.cleanup()


@requires_events
def test_cleanup_preserves_borrowed_pane_in_owned_window(session: Session) -> None:
    """Removing the created pane must not delete a borrowed pane joined beside it."""
    borrowed = session.new_window(window_name="borrowed").active_pane
    assert borrowed is not None and borrowed.pane_id is not None
    before = borrowed.cmd("display-message", "-p", "#{pane_id}|#{pane_pid}").stdout
    job = session.start_program([sys.executable, "-c", "raise SystemExit(7)"])
    job.wait(timeout=1)
    session.cmd("join-pane", "-s", borrowed.pane_id, "-t", job.pane_id)
    job.cleanup()
    assert (
        borrowed.cmd("display-message", "-p", "#{pane_id}|#{pane_pid}").stdout == before
    )


@requires_events
@pytest.mark.parametrize("before_ready", [False, True])
def test_startup_compensation_refuses_replacement_program(
    session: Session, monkeypatch: pytest.MonkeyPatch, before_ready: bool
) -> None:
    """Replace the program after launch but before factory readiness returns."""
    verify = program.Program._generation_alive
    owners: list[program.Program] = []
    until = program._Client.until
    original = subprocess.TimeoutExpired("launch readiness", 0)

    def replaced(
        job: program.Program,
        deadline: float,
        cancel: threading.Event,
    ) -> None:
        if not owners:
            owners.append(job)
            session.cmd(
                "respawn-pane",
                "-k",
                "-t",
                job.pane_id,
                sys.executable,
                "-c",
                "import os; os.read(0,1)",
            )
        verify(job, deadline, cancel)

    def lose_readiness(
        client: program._Client,
        predicate: Callable[[], bool],
        deadline: float,
        cancel: threading.Event,
    ) -> None:
        until(client, predicate, deadline, cancel)
        if "-C" in client.command and any(
            "respawn-pane" in arg for arg in client.command
        ):
            pane = session.windows[-1].active_pane
            assert pane is not None and pane.pane_id is not None
            session.cmd(
                "respawn-pane",
                "-k",
                "-t",
                pane.pane_id,
                sys.executable,
                "-c",
                "import os; os.read(0,1)",
            )
            raise original

    with monkeypatch.context() as patch:
        if before_ready:
            patch.setattr(program._Client, "until", lose_readiness)
        else:
            patch.setattr(program.Program, "_generation_alive", replaced)
        with pytest.raises(exc.LibTmuxException) as caught:
            session.start_program([sys.executable, "-c", "import os; os.read(0,1)"])
    failure = t.cast("program._FailureEvidence", caught.value)
    assert failure.cleanup_errors
    if before_ready:
        assert caught.value.__cause__ is original
        assert failure.owner._launched is False
        assert failure.owner._launch_submitted is True
    assert session.cmd(
        "display-message", "-p", "-t", failure.owner.pane_id, "#{pane_dead}"
    ).stdout == ["0"]


@requires_events
@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_selector_registration_failure_reaps_started_client(
    session: Session, monkeypatch: pytest.MonkeyPatch, cleanup_fails: bool
) -> None:
    """A failed transport constructor must reap the Popen it already started."""
    import selectors

    job = session.start_program([sys.executable, "-c", "import os; os.read(0,1)"])
    original = OSError("selector registration failed")
    cleanup = OSError("constructor cleanup failed")
    close = program._Client.close

    def failed_close(client: program._Client) -> None:
        close(client)
        raise cleanup

    constructor = subprocess.Popen
    selector = selectors.DefaultSelector
    processes: list[subprocess.Popen[bytes]] = []

    def recorded_process(
        args: Sequence[str],
        *,
        stdin: int | None = None,
        stdout: int | None = None,
        stderr: int | None = None,
        env: Mapping[str, str] | None = None,
    ) -> subprocess.Popen[bytes]:
        process = constructor(
            args,
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            env=env,
        )
        processes.append(process)
        return process

    def broken_selector() -> selectors.BaseSelector:
        selected = selector()

        def fail(
            _fileobj: int | t.IO[bytes],
            _events: int,
            _data: tuple[bytearray, int] | None = None,
        ) -> t.NoReturn:
            raise original

        monkeypatch.setattr(selected, "register", fail)
        return selected

    try:
        with monkeypatch.context() as patch:
            patch.setattr(subprocess, "Popen", recorded_process)
            patch.setattr(selectors, "DefaultSelector", broken_selector)
            if cleanup_fails:
                patch.setattr(program._Client, "close", failed_close)
            with pytest.raises(exc.LibTmuxException) as caught:
                job.collect()
        assert caught.value.__cause__ is original
        assert t.cast("program._FailureEvidence", caught.value).cleanup_errors == (
            (cleanup,) if cleanup_fails else ()
        )
        assert processes and all(process.poll() is not None for process in processes)
        assert all(
            pipe.closed
            for process in processes
            for pipe in (process.stdin, process.stdout, process.stderr)
            if pipe is not None
        )
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=0.5)
            for pipe in (process.stdin, process.stdout, process.stderr):
                if pipe is not None:
                    pipe.close()
        job.terminate()
        job.cleanup()


@requires_events
def test_cancel_before_submission_preserves_intervening_program(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A foreign program can take the initially empty pane before our launch."""
    cancel = threading.Event()
    until = program._Client.until

    def replace_empty_pane(
        client: program._Client,
        predicate: Callable[[], bool],
        deadline: float,
        cancel_arg: threading.Event,
    ) -> None:
        until(client, predicate, deadline, cancel_arg)
        if "-C" in client.command:
            pane = session.windows[-1].active_pane
            assert pane is not None and pane.pane_id is not None
            session.cmd(
                "respawn-pane",
                "-t",
                pane.pane_id,
                sys.executable,
                "-c",
                "import os; os.read(0,1)",
            )
            cancel.set()

    with monkeypatch.context() as patch:
        patch.setattr(program._Client, "until", replace_empty_pane)
        with pytest.raises(concurrent.futures.CancelledError) as caught:
            session.start_program(
                [sys.executable, "-c", "raise SystemExit(7)"], cancel_event=cancel
            )
    failure = t.cast("program._FailureEvidence", caught.value)
    assert failure.cleanup_errors
    assert session.cmd(
        "display-message", "-p", "-t", failure.owner.pane_id, "#{pane_dead}"
    ).stdout == ["0"]


@requires_events
def test_capture_transport_admission_keeps_exit_evidence(session: Session) -> None:
    """Bound native pipe collection before a large decoded capture can accumulate."""
    job = session.start_program(
        [sys.executable, "-c", "print('A' * 200000); raise SystemExit(7)"]
    )
    try:
        result = job.wait(timeout=1)
        with pytest.raises(
            exc.LibTmuxException, match="transport byte limit"
        ) as caught:
            job.collect(max_text_codepoints=1)
        evidence = t.cast("program._FailureEvidence", caught.value)
        assert evidence.last_observation is result
        assert evidence.last_capture is None
        assert session.server.is_alive()
    finally:
        job.cleanup()


@requires_events
def test_standalone_preserves_operation_and_cleanup_errors(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The published example must not replace a body failure with cleanup failure."""
    import runpy

    script = pathlib.Path(__file__).parents[1] / "examples" / "owned_program.py"
    main = runpy.run_path(str(script))["main"]
    original = OSError("example collection failed")
    cleanup = OSError("example termination cleanup failed")
    terminate = program.Program.terminate

    def failed_collect(
        _job: program.Program,
        *,
        start: int = -1000,
        end: int | t.Literal["-"] = "-",
        max_text_codepoints: int = 1048576,
        timeout: float = 5,
    ) -> t.NoReturn:
        _ = (start, end, max_text_codepoints, timeout)
        raise original

    def failed_terminate(
        job: program.Program,
        *,
        timeout: float = 5,
    ) -> t.NoReturn:
        terminate(job, timeout=timeout)
        raise cleanup

    with monkeypatch.context() as patch:
        patch.setattr(program.Program, "collect", failed_collect)
        patch.setattr(program.Program, "terminate", failed_terminate)
        with pytest.raises(OSError) as caught:
            main()
    assert caught.value is original
    assert getattr(caught.value, "cleanup_errors", None) == (cleanup,)
    assert session.server.is_alive()


@requires_events
@pytest.mark.parametrize("loss", ["renamed", "server-removed", "respawned"])
def test_cleanup_reaps_observers_after_ownership_loss(
    session: Session, monkeypatch: pytest.MonkeyPatch, loss: str
) -> None:
    """Terminal identity failure reaps clients and retains paired cleanup errors."""
    job = session.start_program([sys.executable, "-c", "import os; os.read(0,1)"])
    cleanup_error = OSError("ownership-loss observer cleanup failed")
    close = program._Client.close

    def fail_close(client: program._Client) -> None:
        close(client)
        if client is job._generation:
            raise cleanup_error

    try:
        if loss == "renamed":
            session.cmd("rename-window", "-t", job.pane_id, "foreign")
        elif loss == "server-removed":
            session.server.kill()
        else:
            session.cmd(
                "respawn-pane",
                "-k",
                "-t",
                job.pane_id,
                sys.executable,
                "-c",
                "import os; os.read(0,1)",
            )
        with monkeypatch.context() as patch:
            if loss == "renamed":
                patch.setattr(program._Client, "close", fail_close)
            with pytest.raises(exc.LibTmuxException) as caught:
                job.cleanup(timeout=1)
        evidence = t.cast("program._FailureEvidence", caught.value)
        assert evidence.operation_error is caught.value.__cause__
        assert evidence.cleanup_errors == (
            (cleanup_error,) if loss == "renamed" else ()
        )
        for client in (job._exit, job._generation):
            assert client is not None
            assert client.closed and client.process.poll() is not None
            assert all(
                pipe.closed
                for pipe in (
                    client.process.stdin,
                    client.process.stdout,
                    client.process.stderr,
                )
                if pipe is not None
            )
        if loss != "server-removed":
            assert session.cmd(
                "display-message", "-p", "-t", job.pane_id, "#{pane_dead}"
            ).stdout == ["0"]
            assert session.server.is_alive()
    finally:
        job._close_resources()


@requires_events
def test_capture_cleanup_failure_retains_output_and_one_buffer(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed deletion keeps output and one owned buffer for a bounded retry."""
    job = session.start_program([sys.executable, "-c", "print('kept capture')"])
    original = job._run
    cleanup_error = OSError("capture cleanup unavailable")
    before = session.server.list_buffers(format_string="#{buffer_name}")

    def refuse_delete(
        args: tuple[str, ...],
        deadline: float,
        cancel: threading.Event,
        limit: int = 16384,
    ) -> bytes:
        if any("delete-buffer -b" in arg for arg in args):
            raise cleanup_error
        return original(args, deadline, cancel, limit)

    try:
        assert job.wait(timeout=1).exit_status == 0
        with monkeypatch.context() as patch:
            patch.setattr(job, "_run", refuse_delete)
            with pytest.raises(exc.LibTmuxException) as caught:
                job.collect()
            evidence = t.cast("program._FailureEvidence", caught.value)
            assert evidence.operation_error is cleanup_error
            assert evidence.cleanup_errors == (cleanup_error,)
            assert evidence.last_capture is not None
            assert evidence.last_capture.text == "kept capture"
            pending = session.server.list_buffers(format_string="#{buffer_name}")
            assert len(pending) == len(before) + 1
            with pytest.raises(exc.LibTmuxException):
                job.collect()
            assert (
                session.server.list_buffers(format_string="#{buffer_name}") == pending
            )
    finally:
        job.cleanup()
    assert session.server.list_buffers(format_string="#{buffer_name}") == before


@requires_events
def test_capture_preserves_guard_token_text(session: Session) -> None:
    """Keep literal rendered data separate from capture-hook output."""
    tokens = (
        "LIBTMUX_PROGRAM_REFUSED",
        "LIBTMUX_PROGRAM_ADMITTED",
        "%begin 1 2 3",
        "%end 1 2 3",
        r"literal ; $HOME | 'quote' \backslash —",
    )
    session.server.set_buffer("borrowed content", buffer_name="borrowed-program-test")
    buffers = session.server.list_buffers(format_string="#{buffer_name}")
    job = session.start_program(
        [sys.executable, "-c", "import sys; print(*sys.argv[1:], sep='\\n')", *tokens]
    )
    try:
        assert job.wait(timeout=1).exit_status == 0
        hook = session.cmd(
            "set-hook",
            "-g",
            "after-capture-pane",
            "display-message -p UNRELATED_HOOK_OUTPUT",
        )
        assert not hook.stderr
        for row, token in enumerate(tokens):
            assert job.collect(start=row, end=row).lines == (token,)
        assert job.collect().lines == tokens
        assert session.server.list_buffers(format_string="#{buffer_name}") == buffers
        assert (
            session.server.show_buffer(buffer_name="borrowed-program-test")
            == "borrowed content"
        )
    finally:
        job.cleanup()
