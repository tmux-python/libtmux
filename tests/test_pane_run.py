"""Tests for running a command in a pane's shell with Pane.run."""

from __future__ import annotations

import shlex
import shutil
import sys
import time
import typing as t

import pytest

from libtmux import exc, pane as pane_module
from libtmux.pane import CommandResult, _run_line, _run_parse
from libtmux.test.retry import retry_until

if t.TYPE_CHECKING:
    import pathlib

    from libtmux.pane import Pane
    from libtmux.server import Server
    from libtmux.session import Session

#: Startup files are skipped so a contributor's prompt and aliases stay out.
SHELLS = {
    "sh": "sh",
    "bash": "bash --norc --noprofile",
    "zsh": "zsh -f",
}


def _shell_params() -> list[t.Any]:
    return [
        pytest.param(
            command,
            id=name,
            marks=pytest.mark.skipif(
                shutil.which(name) is None,
                reason=f"{name} is not installed",
            ),
        )
        for name, command in SHELLS.items()
    ]


def _shell_pane(session: Session, command: str = "sh") -> Pane:
    """Open a window that runs *command* and return its pane."""
    pane = session.new_window(window_shell=command).active_pane
    assert pane is not None
    return pane


def _foreground(pane: Pane) -> str:
    """Return the name tmux reports for the pane's foreground program."""
    return pane.cmd("display-message", "-p", "#{pane_current_command}").stdout[0]


def _screen(pane: Pane) -> str:
    """Return the pane's history and screen, wrapped rows joined."""
    return "\n".join(pane.capture_pane(start="-", join_wrapped=True))


@pytest.fixture(params=_shell_params())
def shell_pane(request: pytest.FixtureRequest, session: Session) -> Pane:
    """Return a pane running each shell Pane.run is qualified on."""
    return _shell_pane(session, request.param)


def test_run_returns_the_exit_status_and_the_output(shell_pane: Pane) -> None:
    """The result holds what the command printed and how it exited."""
    command = "printf 'one\\ntwo\\n'; sh -c 'exit 7'"

    assert shell_pane.run(command, timeout=10) == CommandResult(
        command=command,
        exit_status=7,
        output="one\ntwo",
        output_complete=True,
    )
    assert shell_pane.run("echo ok", timeout=10) == CommandResult(
        command="echo ok",
        exit_status=0,
        output="ok",
        output_complete=True,
    )


def test_run_observes_commands_that_finish_at_once(shell_pane: Pane) -> None:
    """Each call reads its own markers, however fast the commands end."""
    assert shell_pane.run("true", timeout=10) == CommandResult(
        command="true",
        exit_status=0,
        output="",
        output_complete=True,
    )

    assert shell_pane.run("", timeout=10).exit_status == 0

    results = [shell_pane.run(f"echo {n}; (exit {n})", timeout=10) for n in range(8)]

    assert [(result.exit_status, result.output) for result in results] == [
        (n, str(n)) for n in range(8)
    ]


def test_run_reads_only_its_own_markers(shell_pane: Pane) -> None:
    """An earlier result still on the screen is not taken for the next one."""
    assert shell_pane.run("echo first", timeout=10).output == "first"
    shell_pane.send_keys("sleep 1")

    assert shell_pane.run("echo second", timeout=10).output == "second"


def test_run_keeps_shell_state_and_leaves_other_sessions(
    server: Server,
    shell_pane: Pane,
) -> None:
    """The command runs in the pane's own shell, and nothing else is touched."""
    bystander = server.new_session(session_name="bystander")
    shell_pid = shell_pane.cmd("display-message", "-p", "#{pane_pid}").stdout[0]

    assert shell_pane.run("cd /; export LIBTMUX_RUN=kept", timeout=10).exit_status == 0
    result = shell_pane.run('pwd; echo "$LIBTMUX_RUN"', timeout=10)

    assert result.output == "/\nkept"
    assert shell_pane.cmd("display-message", "-p", "#{pane_pid}").stdout[0] == shell_pid
    assert bystander in server.sessions


def test_run_timeout_interrupts_the_command(shell_pane: Pane) -> None:
    """A timeout reports what was printed, and the pane takes the next command."""
    assert shell_pane.run("echo ready", timeout=10).output == "ready"

    with pytest.raises(exc.PaneRunTimeout) as caught:
        shell_pane.run("echo before; sleep 60", timeout=1)

    assert caught.value.started
    assert caught.value.output == "before"
    assert caught.value.timeout == 1
    assert caught.value.command == "echo before; sleep 60"
    assert shell_pane.run("echo after", timeout=10) == CommandResult(
        command="echo after",
        exit_status=0,
        output="after",
        output_complete=True,
    )


def test_run_never_reads_a_marker_from_the_typed_line() -> None:
    """Wrapped at any width, the echo of the typed line matches no marker."""
    token = "0123456789abcdef"
    line = _run_line("echo done; exit 0", token)

    for width in range(1, len(line) + 1):
        rows = [line[index : index + width] for index in range(0, len(line), width)]
        started, status, _ = _run_parse(rows, token)
        assert (started, status) == (False, None), width


def test_run_does_not_mistake_an_echoed_line_for_a_result(session: Session) -> None:
    """A program that echoes the typed line back neither starts nor ends a run."""
    pane = _shell_pane(session, "trap '' INT; cat")
    assert retry_until(lambda: _foreground(pane) == "cat", raises=False)

    with pytest.raises(exc.PaneRunTimeout) as caught:
        pane.run("true", timeout=1)

    assert _screen(pane).count("libtmux-run-") == 4
    assert not caught.value.started
    assert caught.value.output == ""


def test_run_reports_a_syntax_error_as_a_status(shell_pane: Pane) -> None:
    """A command the shell cannot parse still ends the typed line."""
    result = shell_pane.run("if then", timeout=10)

    assert result.exit_status != 0
    assert "then" in result.output
    assert shell_pane.run("echo ok", timeout=10).output == "ok"


def test_run_runs_a_command_that_starts_with_a_dash(shell_pane: Pane) -> None:
    """The shell looks the command up; ``eval`` does not read it as an option."""
    result = shell_pane.run("-n hello", timeout=10)

    assert result.exit_status == 127
    assert "-n" in result.output


def test_run_keeps_the_command_from_the_line_editor(shell_pane: Pane) -> None:
    """Tabs, newlines, ``!`` and bytes outside ASCII reach the shell as data."""
    command = "printf '%s\\n'\t'wow!' \"it's\" 'é ✓' 'back\\slash' # one\necho two"

    result = shell_pane.run(command, timeout=10)

    assert result.command == command
    assert (result.exit_status, result.output) == (
        0,
        "wow!\nit's\né ✓\nback\\slash\ntwo",
    )


def test_run_joins_wrapped_rows_and_keeps_an_unterminated_line(
    shell_pane: Pane,
) -> None:
    """A long line is one line, and one without a newline is still output."""
    result = shell_pane.run("printf '%0200d' 7", timeout=10)

    assert (result.exit_status, result.output) == (0, "0" * 199 + "7")


def test_run_says_when_the_output_left_the_history(session: Session) -> None:
    """Output that outgrew the history is returned as what is left of it."""
    session.set_option("history-limit", 50)
    pane = _shell_pane(session)

    result = pane.run("seq 1 500", timeout=10)

    assert result.exit_status == 0
    assert not result.output_complete
    assert result.output.endswith("\n499\n500")
    assert not result.output.startswith("1\n")


def test_run_finds_an_end_marker_that_scrolled_out_of_the_poll(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rows printed after the command ended do not hide that it ended.

    The module's poll window and interval are patched so a background job can
    scroll the end marker out of the window between two polls. No tmux state
    reproduces that without them.
    """
    monkeypatch.setattr(pane_module, "_RUN_POLL_HISTORY", 0)
    monkeypatch.setattr(pane_module, "_RUN_POLL_START", 1.5)
    monkeypatch.setattr(pane_module, "_RUN_POLL_CAP", 1.5)
    pane = _shell_pane(session)
    assert pane.run("true", timeout=10).exit_status == 0
    pane.send_keys("(sleep 0.7; seq 1 300) &")

    began = time.monotonic()
    result = pane.run("sleep 0.2", timeout=30)

    assert result.exit_status == 0
    assert time.monotonic() - began < 15


@pytest.mark.skipif(shutil.which("fish") is None, reason="fish is not installed")
def test_run_refuses_fish(session: Session) -> None:
    """Fish cannot run the typed line, so nothing is typed into it."""
    pane = _shell_pane(session, "fish --no-config")
    assert retry_until(lambda: _foreground(pane) == "fish", raises=False)

    with pytest.raises(exc.UnsupportedShell) as caught:
        pane.run("echo hello", timeout=2)

    assert caught.value.shell == "fish"
    assert caught.value.pane_id == pane.pane_id
    assert "libtmux-run-" not in _screen(pane)


def test_run_refuses_a_shell_with_another_command_language(session: Session) -> None:
    """A foreground program named as a non-POSIX shell is refused by name."""
    program = "import os; os.execv('/bin/sh', ['tcsh', '-c', 'read line'])"
    pane = _shell_pane(session, shlex.join([sys.executable, "-c", program]))
    if not retry_until(lambda: _foreground(pane) == "tcsh", raises=False):
        pytest.skip("tmux does not report a program by its argv[0] here")

    with pytest.raises(exc.UnsupportedShell, match="is running tcsh"):
        pane.run("echo hello", timeout=2)

    assert "libtmux-run-" not in _screen(pane)


def test_run_refuses_a_pane_in_copy_mode(session: Session) -> None:
    """Copy mode would take the typed line as its own keys."""
    pane = _shell_pane(session)
    pane.cmd("copy-mode")

    with pytest.raises(exc.PaneError, match="in a mode"):
        pane.run("echo hello", timeout=2)

    pane.cmd("send-keys", "-X", "cancel")
    assert pane.run("echo hello", timeout=10).output == "hello"


def test_run_refuses_a_pane_with_input_disabled(session: Session) -> None:
    """A pane that drops its input cannot run the typed line."""
    pane = _shell_pane(session)
    pane.cmd("select-pane", "-d")

    with pytest.raises(exc.PaneError, match="input disabled"):
        pane.run("echo hello", timeout=2)


def test_run_refuses_synchronized_panes(session: Session) -> None:
    """With synchronize-panes on, the line would run in every pane."""
    pane = _shell_pane(session)
    sibling = pane.split(shell="sh")
    pane.window.set_option("synchronize-panes", "on")

    with pytest.raises(exc.PaneError, match="synchronize-panes"):
        pane.run("echo hello", timeout=2)

    assert "libtmux-run-" not in _screen(sibling)


def test_run_reports_a_pane_whose_shell_exited(session: Session) -> None:
    """A pane kept after its shell exits cannot report the command."""
    pane = _shell_pane(session)
    pane.window.set_option("remain-on-exit", "on")

    with pytest.raises(exc.PaneError, match="died"):
        pane.run("exit 3", timeout=10)
    with pytest.raises(exc.PaneError, match="is dead"):
        pane.run("echo hello", timeout=10)


def test_run_reports_a_pane_that_closed(session: Session) -> None:
    """A pane that closes with its shell is reported as gone."""
    pane = _shell_pane(session)

    with pytest.raises(exc.TmuxObjectDoesNotExist):
        pane.run("exit", timeout=10)
    with pytest.raises(exc.TmuxObjectDoesNotExist):
        pane.run("echo hello", timeout=10)


def test_run_timeout_drops_a_line_the_shell_never_read(
    session: Session,
    tmp_path: pathlib.Path,
) -> None:
    """A line typed at a busy pane is flushed, not run later."""
    ran = tmp_path / "ran"
    pane = _shell_pane(session)
    assert pane.run("true", timeout=10).exit_status == 0
    pane.send_keys("sleep 60")
    assert retry_until(lambda: _foreground(pane) == "sleep", raises=False)

    with pytest.raises(exc.PaneRunTimeout) as caught:
        pane.run(f"touch {shlex.quote(str(ran))}", timeout=1)

    assert not caught.value.started
    assert caught.value.output == ""
    assert str(caught.value).endswith("did not start within 1.0 seconds")
    assert pane.run("echo free", timeout=10).output == "free"
    assert not ran.exists()


@pytest.mark.parametrize(
    ("command", "timeout", "error"),
    [
        pytest.param("echo hello", 0, ValueError, id="zero-timeout"),
        pytest.param("echo hello", float("inf"), ValueError, id="infinite-timeout"),
        pytest.param("echo hello", "1", TypeError, id="string-timeout"),
        pytest.param("echo \0", 1, ValueError, id="nul-in-command"),
    ],
)
def test_run_rejects_bad_arguments_before_typing(
    session: Session,
    command: str,
    timeout: object,
    error: type[Exception],
) -> None:
    """An argument error leaves the pane untouched."""
    pane = _shell_pane(session)

    with pytest.raises(error):
        pane.run(command, timeout=t.cast("float", timeout))

    assert "libtmux-run-" not in _screen(pane)
