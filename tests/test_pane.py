"""Tests for libtmux Pane object."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import pathlib
import shutil
import signal
import subprocess
import sys
import tempfile
import types
import typing as t

import pytest

from libtmux import Format, exc
from libtmux.common import has_gte_version
from libtmux.constants import PaneDirection, ResizeAdjustmentDirection
from libtmux.pane import Pane
from libtmux.test.retry import retry_until
from tests.terminal import attached_terminal, raw_pane

if t.TYPE_CHECKING:
    from libtmux._internal.support.capabilities import Daemon
    from libtmux._internal.types import StrPath
    from libtmux.common import CmdArg, tmux_cmd
    from libtmux.server import Server
    from libtmux.session import Session

logger = logging.getLogger(__name__)


def test_send_keys(session: Session, tmp_path: pathlib.Path) -> None:
    """A literal string and a named key each get one Enter by default."""
    received = tmp_path / "received"
    pane = raw_pane(session, received)
    pane.send_keys("c-c", literal=True)
    pane.send_keys("c-a", literal=False)

    retry_until(lambda: received.read_bytes().count(b"\r") >= 2)
    assert received.read_bytes() == b"c-c\r\x01\r"


def test_send_keys_raises_before_enter_on_quiet_failure(tmp_path: pathlib.Path) -> None:
    """Report the literal send's exit status before sending Enter."""
    from libtmux import Pane
    from libtmux.server import Server

    binary = tmp_path / "tmux"
    binary.write_text(
        "#!/bin/sh\n"
        'case "$*" in\n'
        '  *"send-keys "*" Enter") : > "$0.entered";;\n'
        "  *) exit 7;;\n"
        "esac\n"
    )
    binary.chmod(0o700)
    server = Server(socket_path=tmp_path / "socket", tmux_bin=binary)
    pane = Pane(server=server, pane_id="%0")

    with pytest.raises(exc.LibTmuxException, match="send-keys: exited with status 7"):
        pane.send_keys("echo readiness", literal=True)

    assert not binary.with_suffix(".entered").exists()


def test_send_keys_raises_before_enter_on_quiet_failure(tmp_path: pathlib.Path) -> None:
    """Report the literal send's exit status before sending Enter."""
    from libtmux import Pane
    from libtmux.server import Server

    binary = tmp_path / "tmux"
    binary.write_text(
        "#!/bin/sh\n"
        'case "$*" in\n'
        '  *"send-keys "*" Enter") : > "$0.entered";;\n'
        "  *) exit 7;;\n"
        "esac\n"
    )
    binary.chmod(0o700)
    server = Server(socket_path=tmp_path / "socket", tmux_bin=binary)
    pane = Pane(server=server, pane_id="%0")

    with pytest.raises(exc.LibTmuxException, match="send-keys: exited with status 7"):
        pane.send_keys("echo readiness", literal=True)

    assert not binary.with_suffix(".entered").exists()


@pytest.mark.parametrize(
    ("text", "literal"),
    [("-n hello", False), ("-n hello", True), ("--help", True)],
    ids=["flag_like", "flag_like_literal", "double_dash_literal"],
)
def test_send_keys_text_starting_with_a_dash(
    text: str,
    literal: bool,
    session: Session,
) -> None:
    """Text that starts with ``-`` is typed into the pane, not read as a flag."""
    pane = session.active_window.active_pane
    assert pane is not None

    pane.send_keys(text, literal=literal, enter=False)

    retry_until(lambda: text in "\n".join(pane.capture_pane()), 2, raises=True)


@pytest.mark.parametrize("literal", [False, True], ids=["key_lookup", "literal"])
def test_send_keys_forwards_format_flag_and_delivers_literal_input(
    session: Session,
    tmp_path: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
    literal: bool,
) -> None:
    """Check the flag on the client and the text received by the pane program."""
    received = tmp_path / "received"
    pane = raw_pane(session, received)
    text = "id=#{pane_id}"

    with caplog.at_level(logging.DEBUG, logger="libtmux.common"):
        pane.send_keys(text, literal=literal, expand_formats=True, enter=False)
    pane.send_keys(f"id={pane.pane_id}", literal=True, enter=False)
    (size,) = pane.display_message("#{pane_width}x#{pane_height}", get_text=True)
    pane.send_keys(size, literal=True, enter=False)
    pane.enter()

    assert any(
        "-F" in getattr(record, "tmux_cmd", "").split()
        for record in caplog.records
        if getattr(record, "tmux_subcommand", None) == "send-keys"
    )
    retry_until(lambda: received.read_bytes().endswith(b"\r"))
    expected = f"{text}id={pane.pane_id}{pane.pane_width}x{pane.pane_height}\r"
    assert received.read_bytes() == expected.encode()


def test_send_keys_repeat_and_lookup(session: Session, tmp_path: pathlib.Path) -> None:
    """Only an explicit key repeats. Literal input bypasses key lookup."""
    received = tmp_path / "received"
    pane = raw_pane(session, received)

    pane.send_keys("w", repeat=2, enter=False)
    pane.send_keys(repeat=2)
    pane.send_keys("C-a", enter=False)
    pane.send_keys("Enter", literal=True, enter=False)
    pane.send_keys("Enter", enter=False)

    retry_until(lambda: received.read_bytes().endswith(b"\r"))
    assert received.read_bytes() == b"ww\x01Enter\r"


def test_send_keys_copy_mode_count(session: Session, tmp_path: pathlib.Path) -> None:
    """A count with no key applies to the next copy-mode motion."""
    pane = raw_pane(session, tmp_path / "received")
    pane.copy_mode()
    pane.send_keys(copy_mode_cmd="start-of-line")
    pane.send_keys(repeat=2)
    pane.send_keys(copy_mode_cmd="cursor-right")
    assert pane.display_message("#{copy_cursor_x}", get_text=True) == ["2"]


def test_send_keys_hex_keys_sends_each_byte(session: Session) -> None:
    """Space-separated hex bytes all reach the pane.

    tmux reads one byte per argument under ``-H`` and drops an argument that
    holds more than one.
    """
    pane = session.active_window.active_pane
    assert pane is not None

    pane.send_keys("41 42 43", hex_keys=True, enter=False)

    retry_until(lambda: "ABC" in "\n".join(pane.capture_pane()), 2, raises=True)


def test_set_height(session: Session) -> None:
    """Verify Pane.set_height()."""
    window = session.new_window(window_name="test_set_height")
    window.split()
    pane1 = window.active_pane
    assert pane1 is not None
    pane1_height = pane1.pane_height

    pane1.set_height(4)
    assert pane1.pane_height != pane1_height
    assert pane1.pane_height is not None
    assert int(pane1.pane_height) == 4


def test_set_width(session: Session) -> None:
    """Verify Pane.set_width()."""
    window = session.new_window(window_name="test_set_width")
    window.split()

    window.select_layout("main-vertical")
    pane1 = window.active_pane
    assert pane1 is not None
    pane1_width = pane1.pane_width

    pane1.set_width(10)
    assert pane1.pane_width != pane1_width
    assert pane1.pane_width is not None
    assert int(pane1.pane_width) == 10

    pane1.reset()


def test_capture_pane(session: Session) -> None:
    """Verify Pane.capture_pane()."""
    env = shutil.which("env")
    assert env is not None, "Cannot find usable `env` in PATH."

    session.new_window(
        attach=True,
        window_name="capture_pane",
        window_shell=f"{env} PS1='$ ' sh",
    )
    pane = session.active_window.active_pane
    assert pane is not None
    retry_until(lambda: pane.capture_pane() == ["$"])
    pane.send_keys(
        r'printf "\n%s\n" "Hello World !"',
        literal=True,
        suppress_history=False,
    )
    retry_until(lambda: "$" in pane.capture_pane()[1:])
    pane_contents = "\n".join(pane.capture_pane())
    assert pane_contents == r'$ printf "\n%s\n" "Hello World !"{}'.format(
        "\n\nHello World !\n$",
    )


def test_capture_pane_checked_blank_screen(session: Session) -> None:
    """A pane running cat without input has no lines to return."""
    window = session.new_window(window_shell="exec cat")
    pane = window.active_pane
    assert pane is not None

    assert pane.capture_pane(check=True) == []
    assert pane.capture_pane(check=True, pending=True) == []
    assert pane.capture_pane(check=True, to_buffer="checked") is None
    assert session.server.cmd("show-buffer", "-b", "checked").returncode == 0


@pytest.mark.parametrize("check", [False, True])
def test_capture_pane_preserves_named_buffer_behavior(
    session: Session, check: bool
) -> None:
    """Buffer capture writes the same screen and keeps the None return value."""
    from libtmux.common import _raw_streams

    pane = session.active_window.split(shell="exec cat")
    direct = _raw_streams(pane.cmd("capture-pane", "-p"))
    assert direct is not None
    contents, _ = direct
    assert contents
    assert pane.capture_pane(to_buffer="reviewed", check=check) is None

    result = session.server.cmd("save-buffer", "-b", "reviewed", "-")
    assert result.returncode == 0
    saved = _raw_streams(result)
    assert saved == (contents, b"")
    assert session.server.cmd("delete-buffer", "-b", "reviewed").returncode == 0


def test_capture_pane_checked_calls_the_normal_scoped_override(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Checked capture dispatches through the original socket and pane target."""
    pane = session.active_window.split(shell="exec cat")
    real_cmd = session.server.cmd
    seen: list[tuple[str, str | int | None]] = []

    def record(
        command: str, *args: StrPath | int, target: str | int | None = None
    ) -> tmux_cmd:
        seen.append((command, target))
        return real_cmd(command, *args, target=target)

    monkeypatch.setattr(session.server, "cmd", record)
    assert pane.capture_pane(check=True) == []
    assert seen == [("capture-pane", pane.pane_id)]


def test_capture_pane_checked_rejects_text_only_override(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Decoded lines alone cannot establish a successful capture."""
    pane = session.active_window.split(shell="exec cat")
    real_cmd = pane.cmd

    def text_only(command: str, *args: StrPath | int) -> tmux_cmd:
        result = real_cmd(command, *args)
        return t.cast(
            "tmux_cmd",
            types.SimpleNamespace(
                stdout=result.stdout, stderr=result.stderr, returncode=result.returncode
            ),
        )

    monkeypatch.setattr(pane, "cmd", text_only)
    assert pane.capture_pane() == []
    with pytest.raises(exc.LibTmuxException, match="raw capture output"):
        pane.capture_pane(check=True)


def test_capture_pane_checked_respects_quiet_alternate_screen(session: Session) -> None:
    """Only tmux's quiet alternate-screen case succeeds with an empty capture."""
    pane = session.active_window.split(shell="exec cat")

    assert pane.capture_pane(alternate_screen=True) == []
    with pytest.raises(exc.LibTmuxException, match="no alternate screen"):
        pane.capture_pane(alternate_screen=True, check=True)
    assert pane.capture_pane(alternate_screen=True, quiet=True, check=True) == []

    pane.kill()
    with pytest.raises(exc.TmuxObjectDoesNotExist, match="can't find pane"):
        pane.capture_pane(alternate_screen=True, quiet=True, check=True)


def test_capture_pane_checked_distinguishes_sessionless_and_stopped_server(
    server: Server,
) -> None:
    """A running server without a target and an unreachable server differ."""
    session = server.new_session(session_name="checked")
    pane = session.active_pane
    assert pane is not None
    assert server.cmd("set-option", "-s", "exit-empty", "off").returncode == 0
    session.kill()
    assert server.is_alive()
    assert not server.sessions

    assert pane.capture_pane() == []
    with pytest.raises(exc.TmuxObjectDoesNotExist, match="no current target"):
        pane.capture_pane(check=True)

    server.kill()

    assert pane.capture_pane() == []
    with pytest.raises(exc.TmuxTransportError, match="capture-pane:"):
        pane.capture_pane(check=True)


@pytest.mark.parametrize(
    ("status", "diagnostic", "message"),
    [
        (7, "", "tmux exited with status 7"),
        (0, "", "tmux wrote a blank diagnostic to stderr"),
        (0, "capture warning", "capture warning"),
        (1, "no current target", "no current target"),
    ],
)
def test_capture_pane_checked_rejects_partial_output(
    tmp_path: pathlib.Path,
    status: int,
    diagnostic: str,
    message: str,
) -> None:
    """A test client exposes failure channels tmux rarely emits together."""
    from libtmux.pane import Pane
    from libtmux.server import Server

    tmux = tmp_path / "tmux"
    tmux.write_text(
        "#!/bin/sh\n"
        "printf '%s\\n' partial-output\n"
        f"printf '%s\\n' '{diagnostic}' >&2\n"
        f"exit {status}\n",
        encoding="utf-8",
    )
    tmux.chmod(0o700)
    server = Server(socket_path=tmp_path / "unused.sock", tmux_bin=tmux)
    pane = Pane(server=server, pane_id="%0")

    assert pane.capture_pane() == ["partial-output"]
    with pytest.raises(exc.LibTmuxException, match=f"capture-pane: {message}") as error:
        pane.capture_pane(check=True)
    assert type(error.value) is exc.LibTmuxException


@pytest.mark.parametrize(
    ("stdout", "stderr"),
    [
        ("\\n", "can't find pane: %0\\n"),
        ("", "can't find pane: %0\\n\\n"),
        ("", "can't find pane: %1\\n"),
    ],
)
def test_checked_capture_requires_a_clean_absence_reply(
    tmp_path: pathlib.Path, stdout: str, stderr: str
) -> None:
    """Partial output or a different target cannot confirm this pane is gone."""
    from libtmux.pane import Pane
    from libtmux.server import Server

    tmux = tmp_path / "tmux"
    tmux.write_text(
        f"""#!/bin/sh
printf '%b' "{stdout}"
printf '%b' "{stderr}" >&2
exit 1
""",
        encoding="utf-8",
    )
    tmux.chmod(0o700)
    pane = Pane(
        server=Server(socket_path=tmp_path / "socket", tmux_bin=tmux), pane_id="%0"
    )
    with pytest.raises(exc.LibTmuxException) as error:
        pane.capture_pane(check=True)
    assert type(error.value) is exc.LibTmuxException


@pytest.mark.parametrize("pane_id", [None, "", "0", "%0:.0"])
def test_capture_pane_checked_requires_a_pane_id(
    session: Session,
    pane_id: str | None,
) -> None:
    """A missing or composite target cannot read the current pane by accident."""
    from libtmux.pane import Pane

    pane = Pane(server=session.server, pane_id=pane_id)
    with pytest.raises(ValueError, match="pane_id"):
        pane.capture_pane(check=True)


def test_capture_pane_start(session: Session) -> None:
    """Assert Pane.capture_pane() with ``start`` param."""
    env = shutil.which("env")
    assert env is not None, "Cannot find usable `env` in PATH."

    session.new_window(
        attach=True,
        window_name="capture_pane_start",
        window_shell=f"{env} PS1='$ ' sh",
    )
    pane = session.active_window.active_pane
    assert pane is not None
    retry_until(lambda: pane.capture_pane() == ["$"])
    pane.send_keys(r'printf "%s"', literal=True, suppress_history=False)
    retry_until(lambda: "$" in pane.capture_pane()[1:])
    pane_contents = "\n".join(pane.capture_pane())
    assert pane_contents == '$ printf "%s"\n$'
    pane.send_keys("clear -x", literal=True, suppress_history=False)

    def wait_until_pane_cleared() -> bool:
        pane_contents = "\n".join(pane.capture_pane())
        return "clear -x" not in pane_contents

    retry_until(wait_until_pane_cleared, 1, raises=True)

    def pane_contents_shell_prompt() -> bool:
        pane_contents = "\n".join(pane.capture_pane())
        return pane_contents == "$"

    retry_until(pane_contents_shell_prompt, 1, raises=True)

    pane_contents_history_start = pane.capture_pane(start=-2)
    assert pane_contents_history_start[0] == '$ printf "%s"'
    assert pane_contents_history_start[1] == "$ clear -x"
    assert pane_contents_history_start[-1] == "$"

    pane.send_keys("")

    def pane_contents_capture_visible_only_shows_prompt() -> bool:
        pane_contents = "\n".join(pane.capture_pane(start=1))
        return pane_contents == "$"

    assert retry_until(pane_contents_capture_visible_only_shows_prompt, 1, raises=True)


def test_capture_pane_end(session: Session) -> None:
    """Assert Pane.capture_pane() with ``end`` param."""
    env = shutil.which("env")
    assert env is not None, "Cannot find usable `env` in PATH."

    session.new_window(
        attach=True,
        window_name="capture_pane_end",
        window_shell=f"{env} PS1='$ ' sh",
    )
    pane = session.active_window.active_pane
    assert pane is not None
    retry_until(lambda: pane.capture_pane() == ["$"])
    pane.send_keys(r'printf "%s"', literal=True, suppress_history=False)
    retry_until(lambda: "$" in pane.capture_pane()[1:])
    pane_contents = "\n".join(pane.capture_pane())
    assert pane_contents == '$ printf "%s"\n$'
    pane_contents = "\n".join(pane.capture_pane(end=0))
    assert pane_contents == '$ printf "%s"'
    pane_contents = "\n".join(pane.capture_pane(end="-"))
    assert pane_contents == '$ printf "%s"\n$'


def test_pane_split_window_zoom(
    session: Session,
) -> None:
    """Verify splitting window with zoom."""
    window_without_zoom = session.new_window(window_name="split_without_zoom")
    initial_pane_without_zoom = window_without_zoom.active_pane
    assert initial_pane_without_zoom is not None
    window_with_zoom = session.new_window(window_name="split_with_zoom")
    initial_pane_with_zoom = window_with_zoom.active_pane
    assert initial_pane_with_zoom is not None
    pane_without_zoom = initial_pane_without_zoom.split(
        zoom=False,
    )
    pane_with_zoom = initial_pane_with_zoom.split(
        zoom=True,
    )

    assert pane_without_zoom.width == pane_without_zoom.window_width
    assert pane_without_zoom.height is not None
    assert pane_without_zoom.window_height is not None
    assert pane_without_zoom.height < pane_without_zoom.window_height

    assert pane_with_zoom.width == pane_with_zoom.window_width
    assert pane_with_zoom.height == pane_with_zoom.window_height


def test_resize(
    session: Session,
) -> None:
    """Verify resizing pane."""
    session.cmd("detach-client", "-s")

    window = session.active_window
    pane = window.split(attach=False)
    window.split(direction=PaneDirection.Above, attach=False)

    assert pane is not None

    window.resize(height=500, width=500)

    pane_height_adjustment = 10

    assert pane.pane_height is not None
    assert pane.pane_width is not None

    #
    # Manual resizing
    #

    # Manual: Height
    pane_height_before = int(pane.pane_height)
    pane.resize(
        height="50",
    )
    assert int(pane.pane_height) == 50

    # Manual: Width
    window.select_layout("main-horizontal")
    pane.resize(
        width="75",
    )
    assert int(pane.pane_width) == 75

    # Manual: Height percentage
    window.select_layout("main-vertical")
    pane_height_before = int(pane.pane_height)
    pane.resize(
        height="15%",
    )
    assert int(pane.pane_height) == 75

    # Manual: Width percentage
    window.select_layout("main-horizontal")
    pane.resize(
        width="15%",
    )
    assert int(pane.pane_width) == 75

    #
    # Adjustments
    #

    # Adjustment: Down
    pane_height_before = int(pane.pane_height)
    pane.resize(
        adjustment_direction=ResizeAdjustmentDirection.Down,
        adjustment=pane_height_adjustment * 2,
    )
    assert pane_height_before - (pane_height_adjustment * 2) == int(pane.pane_height)

    # Adjustment: Up
    pane_height_before = int(pane.pane_height)
    pane.resize(
        adjustment_direction=ResizeAdjustmentDirection.Up,
        adjustment=pane_height_adjustment,
    )
    assert pane_height_before + pane_height_adjustment == int(pane.pane_height)

    #
    # Zoom
    #
    pane.resize(height=50)

    # Zoom
    pane.resize(height=2)
    pane_height_before = int(pane.pane_height)
    pane.resize(
        zoom=True,
    )
    pane_height_expanded = int(pane.pane_height)
    assert pane_height_before < pane_height_expanded


def test_split_pane_size(session: Session) -> None:
    """Pane.split()."""
    window = session.new_window(window_name="split window size")
    window.resize(height=100, width=100)
    pane = window.active_pane
    assert pane is not None

    short_pane = pane.split(size=10)
    assert short_pane.pane_height == "10"

    assert short_pane.at_left
    assert short_pane.at_right
    assert not short_pane.at_top
    assert short_pane.at_bottom

    narrow_pane = pane.split(direction=PaneDirection.Right, size=10)
    assert narrow_pane.pane_width == "10"

    assert not narrow_pane.at_left
    assert narrow_pane.at_right
    assert narrow_pane.at_top
    assert not narrow_pane.at_bottom

    new_pane = pane.split(size="10%")
    assert new_pane.pane_height == "8"

    new_pane = short_pane.split(direction=PaneDirection.Right, size="10%")
    assert new_pane.pane_width == "10"

    assert not new_pane.at_left
    assert new_pane.at_right


def test_set_title(session: Session) -> None:
    """Test Pane.set_title() sets pane title."""
    window = session.active_window
    pane = window.active_pane
    assert pane is not None
    result = pane.set_title("test-title")
    assert result == pane  # returns self for chaining
    assert pane.pane_title == "test-title"
    assert pane.title == "test-title"


def test_set_title_special_characters(session: Session) -> None:
    """Test Pane.set_title() with spaces and unicode."""
    pane = session.active_window.active_pane
    assert pane is not None
    pane.set_title("my pane title")
    assert pane.pane_title == "my pane title"

    pane.set_title("my π pane")
    assert pane.pane_title == "my π pane"


def test_pane_context_manager(session: Session) -> None:
    """Test Pane context manager functionality."""
    window = session.new_window()
    initial_pane_count = len(window.panes)

    with window.split() as pane:
        assert len(window.panes) == initial_pane_count + 1
        assert pane in window.panes

    # Pane should be killed after exiting context
    window.refresh()
    assert len(window.panes) == initial_pane_count


class StartDirectoryTestFixture(t.NamedTuple):
    """Test fixture for start_directory parameter testing."""

    test_id: str
    start_directory: StrPath | None
    description: str


START_DIRECTORY_TEST_FIXTURES: list[StartDirectoryTestFixture] = [
    StartDirectoryTestFixture(
        test_id="none_value",
        start_directory=None,
        description="None should not add -c flag",
    ),
    StartDirectoryTestFixture(
        test_id="empty_string",
        start_directory="",
        description="Empty string should not add -c flag",
    ),
    StartDirectoryTestFixture(
        test_id="user_path",
        start_directory="{user_path}",
        description="User path should add -c flag",
    ),
    StartDirectoryTestFixture(
        test_id="relative_path",
        start_directory="./relative/path",
        description="Relative path should add -c flag",
    ),
]


@pytest.mark.parametrize(
    list(StartDirectoryTestFixture._fields),
    START_DIRECTORY_TEST_FIXTURES,
    ids=[test.test_id for test in START_DIRECTORY_TEST_FIXTURES],
)
def test_split_start_directory(
    test_id: str,
    start_directory: StrPath | None,
    description: str,
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    user_path: pathlib.Path,
) -> None:
    """Test Pane.split start_directory parameter handling."""
    monkeypatch.chdir(tmp_path)

    window = session.new_window(window_name=f"test_split_{test_id}")
    pane = window.active_pane
    assert pane is not None

    # Format path placeholders with actual fixture values
    actual_start_directory = start_directory
    expected_path = None

    if start_directory and str(start_directory) not in {"", "None"}:
        if f"{user_path}" in str(start_directory):
            # Replace placeholder with actual user_path
            actual_start_directory = str(start_directory).format(user_path=user_path)
            expected_path = str(user_path)
        elif str(start_directory).startswith("./"):
            # For relative paths, use tmp_path as base
            temp_dir = tmp_path / "relative" / "path"
            temp_dir.mkdir(parents=True, exist_ok=True)
            actual_start_directory = str(temp_dir)
            expected_path = str(temp_dir.resolve())

    # Should not raise an error
    new_pane = pane.split(start_directory=actual_start_directory)

    assert new_pane in window.panes
    assert len(window.panes) == 2

    # Verify working directory if we have an expected path
    if expected_path:
        new_pane.refresh()
        assert new_pane.pane_current_path is not None
        actual_path = str(pathlib.Path(new_pane.pane_current_path).resolve())
        assert actual_path == expected_path


def test_split_start_directory_pathlib(
    session: Session,
    user_path: pathlib.Path,
) -> None:
    """Test Pane.split accepts pathlib.Path for start_directory."""
    window = session.new_window(window_name="test_split_pathlib")
    pane = window.active_pane
    assert pane is not None

    # Pass pathlib.Path directly to test pathlib.Path acceptance
    new_pane = pane.split(start_directory=user_path)

    assert new_pane in window.panes
    assert len(window.panes) == 2

    # Verify working directory
    new_pane.refresh()
    assert new_pane.pane_current_path is not None
    actual_path = str(pathlib.Path(new_pane.pane_current_path).resolve())
    expected_path = str(user_path.resolve())
    assert actual_path == expected_path


def test_send_keys_sequence(session: Session, tmp_path: pathlib.Path) -> None:
    """Each key has its own argument and Enter follows the whole sequence once."""
    received = tmp_path / "received"
    pane = raw_pane(session, received)
    pane.send_keys(keys=("C-a", "C-b"))
    pane.send_keys("C-a C-b", enter=False)
    pane.send_keys(keys=["-first", "two words", ";", "end;", r"\;"], literal=True)
    pane.send_keys(keys=("41", "42"), hex_keys=True)
    pane.send_keys(keys=["x", "y"], repeat=2, enter=True)

    retry_until(lambda: received.read_bytes().endswith(b"\r"))
    assert received.read_bytes() == b"\x01\x02C-a C-b-firsttwo words;end;\\;ABxyxy\r"


def test_send_keys_checked_arguments(
    session: Session, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A checked send crosses the tmux command parser without changing the text."""
    if not has_gte_version("3.4"):
        pytest.skip("requires formatted counts")
    received = tmp_path / "received"
    pane = raw_pane(session, received)
    spool = tmp_path / r"glob-\*?[x]"
    spool.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(spool))
    keys = (
        '"\\' * 4096,
        "~",
        "$HOME",
        "\"'",
        "\n  #text",
        "#{pid}",
        "",
        "-a b;",
        r"\;",
    )
    # Python rejects NUL in argv. A command file needs the same check.
    for invalid in ("x\0y", keys[0] + "\0y"):
        with pytest.raises(ValueError, match="null"):
            pane.send_keys(invalid, repeat=Format("2"))
    pane.send_keys(keys=keys, literal=True, repeat=Format("2"), enter=True)
    retry_until(lambda: received.read_bytes().endswith(b"\r"))
    assert received.read_bytes() == "".join(keys).encode() * 2 + b"\r"
    assert not list(spool.iterdir())


def test_send_keys_preserves_filename_bytes(
    session: Session, tmp_path: pathlib.Path
) -> None:
    """A formatted repeat must accept the same filename bytes as a direct send."""
    if not has_gte_version("3.4"):
        pytest.skip("requires formatted counts")
    received = tmp_path / "received"
    pane = raw_pane(session, received)
    filename = b"a\xffb"
    text = os.fsdecode(filename)
    pane.send_keys(text, literal=True, repeat=1, enter=False)
    pane.send_keys(text, literal=True, repeat=Format("1"), enter=True)
    retry_until(lambda: received.read_bytes().endswith(b"\r"))
    assert received.read_bytes() == filename * 2 + b"\r"


def test_send_keys_search_filename_bytes(
    session: Session, tmp_path: pathlib.Path
) -> None:
    """Preserve filename bytes when a leading dash needs a parser check."""
    pane = raw_pane(session, tmp_path / "received")
    pane.copy_mode()
    filename = os.fsdecode(b"name-\xff")
    # Some tmux versions display an octal escape for undecodable bytes.
    pane.send_keys(copy_mode_cmd="search-forward-text", copy_mode_args=[filename])
    direct = pane.display_message("#{pane_search_string}", get_text=True)
    assert direct and direct[0].startswith("name-")
    pane.send_keys(copy_mode_cmd="search-forward-text", copy_mode_args=["-" + filename])
    assert pane.display_message("#{pane_search_string}", get_text=True) == [
        "-" + direct[0]
    ]


def test_send_keys_long_search(session: Session, tmp_path: pathlib.Path) -> None:
    """Escaping an 8 KiB operand must not exceed tmux's command size limit."""
    pane = raw_pane(session, tmp_path / "received")
    pane.copy_mode()
    term = "-needle " + '"\\' * 4096 + ";"
    pane.send_keys(copy_mode_cmd="search-forward-text", copy_mode_args=[term])
    assert pane.display_message("#{pane_search_string}", get_text=True) == [term]


def test_send_keys_copy_mode_search(session: Session, tmp_path: pathlib.Path) -> None:
    """Check the stored term because tmux can silently ignore a search."""
    pane = raw_pane(session, tmp_path / "received")
    pane.copy_mode()
    pane.send_keys(copy_mode_cmd="start-of-line")
    pane.send_keys(
        copy_mode_cmd="search-forward",
        copy_mode_args=["#{copy_cursor_word}"],
        expand_formats=True,
    )
    assert pane.display_message("#{pane_search_string}", get_text=True) == ["ready"]

    for command, term in (
        ("search-forward", "-two words;"),
        ("search-backward", "-other;"),
    ):
        pane.send_keys(copy_mode_cmd=command, copy_mode_args=(term,))
        assert pane.display_message("#{pane_search_string}", get_text=True) == [term]


def test_send_keys_copy_mode_operands(session: Session, tmp_path: pathlib.Path) -> None:
    """Preserve a real option and an empty argument before a buffer name."""
    pane = raw_pane(session, tmp_path / "received")
    pane.copy_mode()

    def buffers() -> list[str]:
        return session.server.cmd("list-buffers", "-F", "#{buffer_name}").stdout

    if has_gte_version("3.6"):
        pane.send_keys(copy_mode_cmd="select-line")
        pane.send_keys(copy_mode_cmd="copy-selection", copy_mode_args=["-P"])
        assert not buffers()

    pane.send_keys(copy_mode_cmd="select-line")
    pane.send_keys(copy_mode_cmd="copy-pipe", copy_mode_args=("", "my buffer;"))
    assert buffers() == ["my buffer;0"]


def test_send_keys_copy_mode_cancel(session: Session, tmp_path: pathlib.Path) -> None:
    """An empty cmd is a legacy placeholder. An operand would defeat cancel."""
    received = tmp_path / "received"
    pane = raw_pane(session, received)
    pane.copy_mode()
    with pytest.raises(ValueError, match="cancel"):
        pane.send_keys(copy_mode_cmd="cancel", copy_mode_args=[""])
    assert pane.display_message("#{pane_in_mode}", get_text=True) == ["1"]

    pane.send_keys("", copy_mode_cmd="cancel", enter=True)
    assert pane.display_message("#{pane_in_mode}", get_text=True) == ["0"]
    pane.send_keys("x", enter=False)
    retry_until(lambda: received.read_bytes().endswith(b"x"))
    assert received.read_bytes() == b"x"


def test_send_keys_rejects_conflicting_inputs(session: Session) -> None:
    """Catch ambiguous calls before starting a tmux command."""
    pane = session.active_pane
    assert pane is not None
    with pytest.raises(ValueError, match="keys"):
        pane.send_keys("cmd", keys=["C-b"])
    with pytest.raises(ValueError, match="keys"):
        pane.send_keys(copy_mode_cmd="cancel", keys=["C-b"])
    with pytest.raises(ValueError, match="keys"):
        pane.send_keys(keys=[])
    with pytest.raises(TypeError, match="keys"):
        pane.send_keys(**json.loads('{"keys": ""}'))
    with pytest.raises(ValueError, match="copy_mode_cmd"):
        pane.send_keys("cmd", copy_mode_args=["term"])


def test_send_keys_with_hook_output(
    server: Server, session: Session, tmp_path: pathlib.Path
) -> None:
    """Hook output must not hide a successful send and suppress Enter."""
    if not has_gte_version("3.4"):
        pytest.skip("requires formatted counts")
    received = tmp_path / "received"
    pane = raw_pane(session, received)
    server.set_hook("after-send-keys", "display-message -p sent", global_=True)
    assert pane.cmd("send-keys", "x").stdout == ["sent"]

    pane.send_keys("q", repeat=Format("2"), enter=True)
    retry_until(lambda: received.read_bytes().endswith(b"\r"))
    assert received.read_bytes() == b"xqq\r"


def test_send_keys_repeat_format(session: Session, tmp_path: pathlib.Path) -> None:
    """An unsupported or failed format must send neither input nor Enter."""
    received = tmp_path / "received"
    pane = raw_pane(session, received)
    session.server.cmd("set-option", "-g", "@reps", "3")
    count = Format("#{@reps}")

    with pytest.raises(TypeError, match="integer or Format"):
        pane.send_keys("q", repeat=True)

    if has_gte_version("3.4"):
        pane.send_keys("q", repeat=count)
        with pytest.raises(exc.LibTmuxException, match="repeat count"):
            pane.send_keys("x", repeat=Format("#{@unset}"))
        expected = b"qqq\r"
    else:
        with pytest.raises(exc.VersionTooLow, match=r"3\.4"):
            pane.send_keys("q", repeat=count)
        expected = b""

    pane.send_keys("w", repeat=2, enter=False)
    retry_until(lambda: received.read_bytes().endswith(b"ww"))
    assert received.read_bytes() == expected + b"ww"


@pytest.mark.parametrize("caller", ["attached", "detached", "shared-terminal"])
def test_send_keys_repeat_format_uses_callers_terminal(
    server: Server, session: Session, tmp_path: pathlib.Path, caller: str
) -> None:
    """An inherited pane tty selects the current client for repeat expansion."""
    if not has_gte_version("3.4"):
        pytest.skip("requires formatted counts")
    received = tmp_path / "received"
    pane = raw_pane(session, received)
    assert pane.pane_tty is not None
    assert pane.pane_id is not None
    first = server.new_session("first") if caller == "detached" else session
    other = server.new_session("other")
    (socket,) = server.cmd("display-message", "-p", "#{socket_path}").stdout
    code = """import sys
from libtmux import Format, Pane, Server
server = Server(socket_path=sys.argv[1], tmux_bin=sys.argv[2])
pane = Pane(server=server, pane_id=sys.argv[3])
count = Format("#{?#{==:#{client_session},other},3,2}")
pane.send_keys("q", repeat=count, enter=True)
"""
    env = dict(os.environ)
    env.pop("TMUX_PANE", None)
    env.pop("TMUX", None)
    shared = caller == "shared-terminal"
    with (
        attached_terminal(server, first, drain_output=True) as terminal,
        attached_terminal(
            server, other, drain_output=not shared, reuse=terminal if shared else None
        ),
        pathlib.Path(pane.pane_tty).open("rb") as tty,
    ):
        subprocess.run(
            [
                sys.executable,
                "-c",
                code,
                socket,
                server.tmux_bin or "tmux",
                pane.pane_id,
            ],
            stdin=tty,
            env=env,
            check=True,
            capture_output=True,
            timeout=5,
        )
        retry_until(lambda: received.read_bytes().endswith(b"\r"))
        assert received.read_bytes() == (b"qqq\r" if caller == "detached" else b"qq\r")


def test_send_keys_repeat_format_context(
    session: Session, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Quoting a long key must not change the repeat expression's context."""
    if not has_gte_version("3.4"):
        pytest.skip("requires formatted counts")
    received = tmp_path / "received"
    pane = raw_pane(session, received)
    payload = '"\\' * 4096
    repeat = Format("#{?#{current_file},3,2}")
    pane.send_keys("x", repeat=repeat, enter=False)
    pane.send_keys(payload, literal=True, repeat=repeat, enter=True)
    retry_until(lambda: received.read_bytes().endswith(b"\r"))
    expected = b"xx" + payload.encode() * 2 + b"\r"
    assert received.read_bytes() == expected

    # A stale count must fail before the first key and the separate Enter.
    stale = pane.server._get_daemon()._replace(pid="0")
    monkeypatch.setattr(pane.server, "_get_daemon", lambda: stale)
    with pytest.raises(exc.LibTmuxException, match="repeat count"):
        pane.send_keys(payload, literal=True, repeat=repeat, enter=True)
    pane.send_keys("z", enter=False)
    retry_until(lambda: received.read_bytes().endswith(b"z"))
    assert received.read_bytes() == expected + b"z"


def test_send_keys_client_destination(
    server: Server, session: Session, tmp_path: pathlib.Path
) -> None:
    """The selected client handles the key and any requested Enter."""
    received = tmp_path / "received"
    pane = raw_pane(session, received)
    server.bind_key("F12", 'set-option -gF @routed "#{client_name}"', key_table="root")
    server.bind_key("Enter", "set-option -g @entered yes", key_table="root")

    def option(name: str) -> list[str]:
        return server.cmd("show-options", "-gqv", name).stdout

    with (
        attached_terminal(server, session, drain_output=True) as (first, _),
        attached_terminal(server, session, drain_output=True) as (second, _),
    ):
        if has_gte_version("3.4"):
            pane.send_keys("F12", key_name=True, target_client=first)
            retry_until(lambda: option("@routed") == [first])
            assert not option("@entered")
            pane.send_keys(
                "F12", target_client=second.removeprefix("/dev/"), enter=True
            )
            retry_until(lambda: option("@entered") == ["yes"])
            assert option("@routed") == [second]

            pane.copy_mode()
            pane.send_keys(copy_mode_cmd="cancel", target_client=first)
            assert pane.display_message("#{pane_in_mode}", get_text=True) == ["0"]
        else:
            with pytest.raises(exc.VersionTooLow, match=r"3\.4"):
                pane.send_keys("F12", key_name=True, target_client=first, enter=True)
            assert not option("@routed")
            assert not option("@entered")

    pane.send_keys("x", enter=False)
    retry_until(lambda: received.read_bytes().endswith(b"x"))
    assert received.read_bytes() == b"x"


@pytest.mark.parametrize("named", [False, True], ids=["current", "named"])
def test_send_keys_clients_sharing_terminal(
    server: Server, session: Session, named: bool
) -> None:
    """A current client and the first client named by a tty can differ."""
    if not has_gte_version("3.4"):
        pytest.skip("requires client dispatch")
    pane = session.active_pane
    assert pane is not None
    assert pane.pane_id is not None
    other = server.new_session("other")
    server.bind_key("F12", 'set-option -gF @key "#{client_pid}"', key_table="root")
    server.bind_key("Enter", 'set-option -gF @end "#{client_pid}"', key_table="root")

    def option(name: str) -> list[str]:
        return server.cmd("show-options", "-gqv", name).stdout

    with (
        attached_terminal(server, session, drain_output=True) as terminal,
        attached_terminal(server, other, reuse=terminal),
    ):
        name = terminal[0]
        if named:
            assert server.cmd("rename-session", "-t", "other", name).returncode == 0
        target = ("-c", name) if named else ()
        server.cmd("send-keys", "-K", *target, "-t", pane.pane_id, "F12")
        retry_until(lambda: bool(option("@key")))
        expected = option("@key")
        server.cmd("set-option", "-gu", "@key")
        pane.send_keys(
            "F12", key_name=True, target_client=name if named else None, enter=True
        )
        retry_until(lambda: bool(option("@end")))
        assert option("@key") == option("@end") == expected


def test_send_keys_suspended_client_sharing_terminal(
    server: Server,
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Use the client selected by -c even when list-clients hides it."""
    if not has_gte_version("3.7"):
        pytest.skip("list-clients hides suspended clients from tmux 3.7")
    pane = session.active_pane
    assert pane is not None
    other = server.new_session("other")
    selected: list[tuple[str | None, str] | None] = []
    original = server._cmd_on_daemon

    def record_client(daemon: Daemon, cmd: str, *args: str) -> None:
        selected.append(daemon.client)
        original(daemon, cmd, *args)

    monkeypatch.setattr(server, "_cmd_on_daemon", record_client)
    with attached_terminal(server, session, drain_output=True) as terminal:
        (first,) = server.cmd("list-clients", "-F", "#{client_pid}").stdout
        with attached_terminal(server, other, reuse=terminal):
            name = terminal[0]
            try:
                other_window = other.active_window
                assert other_window.window_id is not None
                short_name = name.removeprefix("/dev/")
                assert (
                    server.cmd(
                        "rename-window", "-t", other_window.window_id, short_name
                    ).returncode
                    == 0
                )
                assert server.cmd("rename-session", "-t", "other", name).returncode == 0
                assert server.cmd("suspend-client", "-t", name).returncode == 0
                retry_until(lambda: len(server.cmd("list-clients").stdout) == 1)
                pane.send_keys("printf 'client-line\\n'")
                retry_until(lambda: "client-line" in "\n".join(pane.capture_pane()))
                pane.copy_mode()
                pane.send_keys(copy_mode_cmd="history-top")
                pane.send_keys(copy_mode_cmd="start-of-line")
                pane.send_keys(repeat=2)
                pane.send_keys(copy_mode_cmd="cursor-right", target_client=name)
                assert pane.display_message("#{copy_cursor_x}", get_text=True) == ["2"]
                pane.send_keys(
                    copy_mode_cmd="copy-line",
                    copy_mode_args=("selected-#{client_pid}-",),
                    target_client=name,
                )
                assert selected[-2:] == [(name, first), (name, first)]
                assert server.cmd("list-buffers", "-F", "#{buffer_name}").stdout == [
                    f"selected-{first}-0"
                ]
                collision = server.new_session("collision")
                assert collision.session_id is not None
                assert (
                    server.cmd(
                        "rename-session", "-t", collision.session_id, short_name
                    ).returncode
                    == 0
                )
                with pytest.raises(exc.LibTmuxException, match="conflicts"):
                    pane.send_keys("F12", target_client=name)
            finally:
                os.kill(int(first), signal.SIGCONT)


@pytest.mark.parametrize("named", [False, True], ids=["current", "named"])
def test_send_keys_client_detaches_before_enter(
    server: Server,
    session: Session,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    named: bool,
) -> None:
    """A binding can detach the intended client while a second client remains."""
    if not has_gte_version("3.4"):
        pytest.skip("requires client dispatch")
    received = tmp_path / "received"
    pane = raw_pane(session, received)
    server.bind_key(
        "F12",
        'set-option -gF @routed "#{client_name}" ; detach-client',
        key_table="root",
    )
    server.bind_key("Enter", "set-option -g @entered yes", key_table="root")

    send = pane._send_keys

    def send_and_wait(*args: str, daemon: Daemon | None = None) -> None:
        send(*args, daemon=daemon)
        if "F12" in args:
            # Detach completes asynchronously. Hold the caller until tmux
            # confirms that only the other client is available for Enter.
            retry_until(lambda: len(server.cmd("list-clients").stdout) == 1)

    monkeypatch.setattr(pane, "_send_keys", send_and_wait)
    with (
        attached_terminal(server, session, drain_output=True) as (first, _),
        attached_terminal(server, session, drain_output=True) as (second, _),
    ):
        with pytest.raises(exc.TmuxTransportError, match="dispatch to client"):
            pane.send_keys(
                "F12", key_name=True, target_client=first if named else None, enter=True
            )
        (routed,) = server.cmd("show-options", "-gqv", "@routed").stdout
        assert routed in ((first,) if named else (first, second))
        assert server.cmd("show-options", "-gqv", "@entered").stdout == []
        assert server.cmd("list-clients", "-F", "#{client_name}").stdout == [
            second if routed == first else first
        ]

    pane.send_keys("x", enter=False)
    retry_until(lambda: received.read_bytes().endswith(b"x"))
    assert received.read_bytes() == b"x"


@pytest.mark.parametrize("key", ["F12", "Enter"])
def test_send_keys_client_replaced_on_same_terminal(
    server: Server,
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
    key: str,
) -> None:
    """The tty can acquire a new owner after a successful client lookup."""
    if not has_gte_version("3.4"):
        pytest.skip("requires client dispatch")
    pane = session.active_pane
    assert pane is not None
    other = server.new_session("other")
    server.bind_key("F12", "set-option -g @initial yes", key_table="root")
    server.bind_key("Enter", "set-option -g @entered yes", key_table="root")
    dispatch = server._cmd_on_daemon

    with contextlib.ExitStack() as terminals:
        terminal = terminals.enter_context(
            attached_terminal(server, session, drain_output=True)
        )
        name, _ = terminal

        def replace_client(daemon: Daemon, cmd: str, *args: str) -> None:
            if args[-1] == key:
                server.cmd("detach-client", "-t", name)
                retry_until(lambda: not server.cmd("list-clients").stdout)
                terminals.enter_context(
                    attached_terminal(server, other, reuse=terminal)
                )
            dispatch(daemon, cmd, *args)

        monkeypatch.setattr(server, "_cmd_on_daemon", replace_client)
        with pytest.raises(exc.TmuxTransportError, match="dispatch to client"):
            pane.send_keys("F12", target_client=name, enter=True)
        assert server.cmd("show-options", "-gqv", "@initial").stdout == (
            ["yes"] if key == "Enter" else []
        )
        assert server.cmd("show-options", "-gqv", "@entered").stdout == []


def test_send_keys_rejects_conflicting_routes(session: Session) -> None:
    """Ambiguous routes fail before the version or client check."""
    pane = session.active_pane
    assert pane is not None
    with pytest.raises(ValueError, match="target_client"):
        pane.send_keys("F12", target_client="client", key_name=False)
    with pytest.raises(ValueError, match="copy-mode"):
        pane.send_keys(copy_mode_cmd="cancel", key_name=True)


def test_send_keys_requires_attached_client(
    server: Server, session: Session, tmp_path: pathlib.Path
) -> None:
    """Check for an attached client before dispatch through its key table."""
    if not has_gte_version("3.4"):
        pytest.skip("requires client dispatch")
    received = tmp_path / "received"
    pane = raw_pane(session, received)
    server.set_hook("after-list-clients", "display-message -p audit", global_=True)
    assert server.cmd("list-clients").stdout == ["audit"]
    with pytest.raises(exc.LibTmuxException, match="no attached"):
        pane.send_keys("q", key_name=True, enter=True)
    server.bind_key("F12", "send-keys bound", key_table="root")
    with attached_terminal(server, session, drain_output=True) as (client, _):
        with pytest.raises(exc.LibTmuxException, match="missing"):
            pane.send_keys("q", target_client="missing", enter=True)
        server.set_hook(
            "after-display-message", "display-message -p 'wrong\\t123'", global_=True
        )
        pane.send_keys("F12", target_client=client)
        retry_until(lambda: received.read_bytes().endswith(b"bound"))
    assert received.read_bytes() == b"bound"


class SendKeysCase(t.NamedTuple):
    """Test case for send_keys() flag variations."""

    test_id: str
    key: str
    kwargs: dict[str, t.Any]
    expected_in_capture: str | None
    not_expected_in_capture: str | None


SEND_KEYS_CASES: list[SendKeysCase] = [
    SendKeysCase(
        test_id="reset_terminal",
        key="",
        kwargs={"reset": True, "enter": False},
        expected_in_capture=None,
        not_expected_in_capture=None,
    ),
    SendKeysCase(
        test_id="repeat_count",
        key="a",
        kwargs={"repeat": 3, "literal": True, "enter": False},
        expected_in_capture="aaa",
        not_expected_in_capture=None,
    ),
    SendKeysCase(
        test_id="hex_key_A",
        key="41",
        kwargs={"hex_keys": True, "enter": False},
        expected_in_capture="A",
        not_expected_in_capture=None,
    ),
    SendKeysCase(
        test_id="expand_formats",
        key="a",
        kwargs={"expand_formats": True, "repeat": 2, "enter": False},
        expected_in_capture="aa",
        not_expected_in_capture=None,
    ),
]


@pytest.mark.parametrize(
    list(SendKeysCase._fields),
    SEND_KEYS_CASES,
    ids=[c.test_id for c in SEND_KEYS_CASES],
)
def test_send_keys_flags(
    test_id: str,
    key: str,
    kwargs: dict[str, t.Any],
    expected_in_capture: str | None,
    not_expected_in_capture: str | None,
    session: Session,
) -> None:
    """Test send_keys() with various flag combinations."""
    env = shutil.which("env")
    assert env is not None, "Cannot find usable `env` in PATH."

    window = session.new_window(
        window_name=f"sk_{test_id[:15]}",
        window_shell=f"{env} PS1='$ ' sh",
    )
    pane = window.active_pane
    assert pane is not None

    retry_until(lambda: "$" in "\n".join(pane.capture_pane()), 2, raises=True)

    pane.send_keys(key, **kwargs)

    if expected_in_capture is not None:
        retry_until(
            lambda: expected_in_capture in "\n".join(pane.capture_pane()),
            3,
            raises=True,
        )

    if not_expected_in_capture is not None:
        # Give a brief moment then verify absence
        contents = "\n".join(pane.capture_pane())
        assert not_expected_in_capture not in contents


def test_send_keys_preserves_empty_arguments(
    monkeypatch: pytest.MonkeyPatch,
    session: Session,
) -> None:
    """Distinguish a flag-only command from an explicit empty key."""
    pane = session.active_window.active_pane
    assert pane is not None

    captured: list[tuple[str, ...]] = []
    real_cmd = pane.cmd

    def fake_cmd(
        cmd_name: str,
        *args: CmdArg,
        target: str | int | None = None,
    ) -> tmux_cmd:
        captured.append((cmd_name, *(str(a) for a in args)))
        return real_cmd(cmd_name, *args, target=target)

    monkeypatch.setattr(pane, "cmd", fake_cmd)

    pane.send_keys(reset=True)
    pane.send_keys(keys=["", "-a;", "b c"])

    send_keys_calls = [c for c in captured if c[0] == "send-keys"]
    assert send_keys_calls == [
        ("send-keys", "-R"),
        ("send-keys", "--", "", r"-a\;", "b c"),
    ]


def test_send_keys_flag_only_repeat_emits_dash_N(
    monkeypatch: pytest.MonkeyPatch,
    session: Session,
) -> None:
    """``send_keys(repeat=3)`` flag-only emits ``send-keys -N 3`` only."""
    pane = session.active_window.active_pane
    assert pane is not None

    captured: list[tuple[str, ...]] = []
    real_cmd = pane.cmd

    def fake_cmd(
        cmd_name: str,
        *args: CmdArg,
        target: str | int | None = None,
    ) -> tmux_cmd:
        captured.append((cmd_name, *(str(a) for a in args)))
        return real_cmd(cmd_name, *args, target=target)

    monkeypatch.setattr(pane, "cmd", fake_cmd)

    pane.send_keys(repeat=3, reset=True)

    send_keys_calls = [c for c in captured if c[0] == "send-keys"]
    assert send_keys_calls == [("send-keys", "-R", "-N", "3")]


def test_send_keys_flag_only_requires_a_flag(session: Session) -> None:
    """``send_keys()`` with neither ``cmd`` nor a flag raises ValueError."""
    pane = session.active_window.active_pane
    assert pane is not None

    with pytest.raises(ValueError, match="requires at least one of"):
        pane.send_keys()


PANE_FORMAT_FIELDS = (
    "pane_dead",
    "pane_format",
    "pane_in_mode",
    "pane_input_off",
    "pane_last",
    "pane_marked",
    "pane_marked_set",
    "pane_mode",
    "pane_path",
    "pane_pipe",
    "pane_synchronized",
)


@pytest.mark.parametrize("field_name", PANE_FORMAT_FIELDS)
def test_pane_format_field_declared_and_hydrated(
    field_name: str,
    session: Session,
) -> None:
    """Tmux's pane-scope format tokens hydrate onto the typed ``Pane`` object.

    Verifies each registered ``pane_*`` token from tmux's ``format_table[]``
    has a corresponding typed field on the ``Obj`` dataclass and that
    ``refresh()`` populates it. Older tmux releases that don't recognize a
    token expand it to the empty string, so the field reads as ``None``.
    """
    pane = session.active_window.active_pane
    assert pane is not None

    # Field must be declared on the dataclass.
    assert field_name in pane.__dataclass_fields__

    pane.refresh()
    value = getattr(pane, field_name)
    assert value is None or isinstance(value, str)


def test_pane_synchronized_reflects_window_state(session: Session) -> None:
    """``pane.pane_synchronized`` flips when synchronize-panes toggles."""
    window = session.active_window
    window.split()
    pane = window.active_pane
    assert pane is not None

    window.set_option("synchronize-panes", "on")
    pane.refresh()
    assert pane.pane_synchronized == "1"

    window.set_option("synchronize-panes", "off")
    pane.refresh()
    assert pane.pane_synchronized == "0"


PANE_SCOPE_OVERRIDE_FIELDS = (
    "cursor_x",
    "cursor_y",
    "cursor_flag",
    "mouse_all_flag",
    "mouse_any_flag",
    "mouse_button_flag",
    "mouse_sgr_flag",
    "mouse_standard_flag",
    "scroll_region_lower",
    "scroll_region_upper",
    "alternate_saved_x",
    "alternate_saved_y",
    "history_bytes",
    "history_limit",
    "history_size",
    "insert_flag",
    "keypad_cursor_flag",
    "keypad_flag",
    "origin_flag",
    "wrap_flag",
)


@pytest.mark.parametrize("field_name", PANE_SCOPE_OVERRIDE_FIELDS)
def test_pane_scope_override_field_hydrates(
    field_name: str,
    session: Session,
) -> None:
    """Per-token scope overrides admit each token into list-panes -F.

    These tokens' callbacks all dereference ``ft->wp`` in tmux's
    ``format.c`` (verified across tmux 3.2a through master), so the value
    must hydrate to a string on every supported tmux version. A ``None``
    here indicates the scope gate excluded the token from the format
    string, which is the regression class these overrides prevent.
    """
    pane = session.active_window.active_pane
    assert pane is not None
    pane.refresh()
    value = getattr(pane, field_name)
    assert value is not None, f"{field_name} should hydrate via list-panes"
    assert isinstance(value, str)


def test_select_pane_direction(session: Session) -> None:
    """Test Pane.select() with direction flags."""
    window = session.new_window(window_name="test_select_dir")
    window.resize(height=40, width=80)
    pane_top = window.active_pane
    assert pane_top is not None
    pane_bottom = pane_top.split(direction=PaneDirection.Below)

    # Top pane should be active (it was active before split with -d default)
    pane_bottom.select()
    pane_bottom.refresh()
    assert pane_bottom.pane_active == "1"

    # Select up → should go to top pane
    pane_bottom.select(direction=ResizeAdjustmentDirection.Up)
    pane_top.refresh()
    assert pane_top.pane_active == "1"

    # Select down → should go back to bottom
    pane_top.select(direction=ResizeAdjustmentDirection.Down)
    pane_bottom.refresh()
    assert pane_bottom.pane_active == "1"


def test_select_pane_last(session: Session) -> None:
    """Test Pane.select() with last flag."""
    window = session.new_window(window_name="test_select_last")
    pane1 = window.active_pane
    assert pane1 is not None
    pane2 = pane1.split()

    # pane2 is now active (attach=True by default... wait, default is False)
    # After split, pane2 is NOT active since attach=False by default
    # Select pane2 explicitly
    pane2.select()
    pane2.refresh()
    assert pane2.pane_active == "1"

    # Now select pane1
    pane1.select()
    pane1.refresh()
    assert pane1.pane_active == "1"

    # Use -l to go back to last (pane2)
    pane1.select(last=True)
    pane2.refresh()
    assert pane2.pane_active == "1"


def test_select_pane_mark(session: Session) -> None:
    """Test Pane.select() with mark/clear_mark flags."""
    window = session.new_window(window_name="test_select_mark")
    pane = window.active_pane
    assert pane is not None

    # Mark the pane — verify no error
    pane.select(mark=True)

    # Clear the mark — verify no error
    pane.select(clear_mark=True)


def test_select_pane_disable_enable_input(session: Session) -> None:
    """Test Pane.select() with disable/enable input flags."""
    env = shutil.which("env")
    assert env is not None

    window = session.new_window(
        window_name="test_input_toggle",
        window_shell=f"{env} PS1='$ ' sh",
    )
    pane = window.active_pane
    assert pane is not None

    retry_until(lambda: "$" in "\n".join(pane.capture_pane()), 2, raises=True)

    # Disable input
    pane.select(disable_input=True)

    # Send keys — they should not appear since input is disabled
    pane.send_keys("echo disabled_test", enter=False)

    # Verify "disabled_test" does NOT appear
    contents = "\n".join(pane.capture_pane())
    assert "disabled_test" not in contents

    # Re-enable input
    pane.select(enable_input=True)

    # Now send keys — they should appear
    pane.send_keys("echo enabled_ok", enter=True)
    retry_until(
        lambda: "enabled_ok" in "\n".join(pane.capture_pane()),
        3,
        raises=True,
    )


class DisplayMessageCase(t.NamedTuple):
    """Test case for display_message() flag variations."""

    test_id: str
    cmd: str
    kwargs: dict[str, t.Any]
    expected_in_output: str | None
    min_tmux_version: str | None


DISPLAY_MESSAGE_CASES: list[DisplayMessageCase] = [
    DisplayMessageCase(
        test_id="format_string",
        cmd="",
        kwargs={"get_text": True, "format_string": "#{pane_id}"},
        expected_in_output="%",
        min_tmux_version=None,
    ),
    DisplayMessageCase(
        test_id="all_formats",
        cmd="",
        kwargs={"get_text": True, "all_formats": True},
        expected_in_output="session_name",
        min_tmux_version=None,
    ),
    DisplayMessageCase(
        test_id="verbose",
        cmd="",
        kwargs={"get_text": True, "verbose": True, "all_formats": True},
        expected_in_output="session_name",
        min_tmux_version=None,
    ),
    DisplayMessageCase(
        test_id="no_expand",
        cmd="#{pane_id}",
        # no_expand=True → -l flag: output should be the literal string, not
        # the expanded pane id (which would start with %)
        kwargs={"get_text": True, "no_expand": True},
        expected_in_output="#{pane_id}",
        min_tmux_version="3.4",
    ),
]


@pytest.mark.parametrize(
    list(DisplayMessageCase._fields),
    DISPLAY_MESSAGE_CASES,
    ids=[c.test_id for c in DISPLAY_MESSAGE_CASES],
)
def test_display_message_flags(
    test_id: str,
    cmd: str,
    kwargs: dict[str, t.Any],
    expected_in_output: str | None,
    min_tmux_version: str | None,
    session: Session,
) -> None:
    """Test display_message() with various flag combinations."""
    if min_tmux_version and not has_gte_version(min_tmux_version):
        pytest.skip(f"Requires tmux {min_tmux_version}+")

    pane = session.active_window.active_pane
    assert pane is not None

    result = pane.display_message(cmd, **kwargs)

    if expected_in_output is not None:
        assert result is not None
        output = "\n".join(result)
        assert expected_in_output in output


def test_display_message_warns_on_tmux_error(session: Session) -> None:
    """Tmux stderr on ``display-message`` surfaces as a :class:`UserWarning`."""
    pane = session.active_window.active_pane
    assert pane is not None

    with pytest.warns(UserWarning, match="only one of -F or argument"):
        pane.display_message("x", get_text=True, format_string="#{pane_id}")


def test_split_percentage(session: Session) -> None:
    """Test Pane.split() with percentage parameter."""
    from libtmux.common import has_gte_version

    # tmux 3.4 has a regression in split-window -p; fixed in 3.5.
    # Per CHANGES FROM 3.4 TO 3.5: "Fix split-window -p."
    if not has_gte_version("3.5"):
        pytest.skip("split-window -p was broken in tmux 3.4 (fixed in 3.5)")

    window = session.new_window(window_name="test_split_pct")
    window.resize(height=40, width=80)
    pane = window.active_pane
    assert pane is not None

    new_pane = pane.split(percentage=25)
    assert new_pane in window.panes
    assert len(window.panes) == 2

    # The new pane should be roughly 25% of the window height
    new_pane.refresh()
    assert new_pane.pane_height is not None
    assert int(new_pane.pane_height) <= 15  # ~25% of 40


def test_split_percentage_size_mutual_exclusion(session: Session) -> None:
    """Test that size and percentage are mutually exclusive."""
    window = session.new_window(window_name="test_split_mutex")
    pane = window.active_pane
    assert pane is not None
    with pytest.raises(ValueError, match="Cannot specify both"):
        pane.split(size=10, percentage=50)


def test_send_prefix(session: Session) -> None:
    """Test Pane.send_prefix() sends prefix key without error."""
    pane = session.active_window.active_pane
    assert pane is not None
    pane.send_prefix()


def test_copy_mode(session: Session) -> None:
    """Test Pane.copy_mode() enters copy mode."""
    pane = session.active_window.active_pane
    assert pane is not None
    pane.copy_mode()
    # Exit copy mode
    pane.send_keys("q", enter=False)


def test_copy_mode_source_pane(session: Session) -> None:
    """Test Pane.copy_mode(source_pane=...) reads another pane's history."""
    window = session.new_window(window_name="copy_src")
    src = window.active_pane
    assert src is not None
    dest = window.split()
    src.send_keys("echo SOURCE_TEXT", enter=True)

    dest.copy_mode(source_pane=str(src.pane_id))
    dest.send_keys("q", enter=False)


def test_copy_mode_page_down(session: Session) -> None:
    """Test Pane.copy_mode(page_down=True) on tmux 3.5+."""
    if not has_gte_version("3.5"):
        pytest.skip("page_down requires tmux 3.5+")

    pane = session.active_window.active_pane
    assert pane is not None
    pane.copy_mode()
    pane.copy_mode(page_down=True)
    pane.send_keys("q", enter=False)


def test_clock_mode(session: Session) -> None:
    """Test Pane.clock_mode() enters clock mode."""
    pane = session.active_window.active_pane
    assert pane is not None
    pane.clock_mode()
    # Exit clock mode
    pane.send_keys("q", enter=False)


@pytest.mark.parametrize(
    "method",
    ["choose_buffer", "choose_client", "choose_tree", "customize_mode"],
)
def test_chooser_smoke(method: str, session: Session) -> None:
    """Smoke test: chooser/customize methods invoke without error."""
    pane = session.active_window.active_pane
    assert pane is not None
    getattr(pane, method)()


def test_choose_tree_with_flags(session: Session) -> None:
    """Test Pane.choose_tree() with format, filter, sort, reverse, zoom."""
    pane = session.active_window.active_pane
    assert pane is not None
    pane.choose_tree(
        format_string="#{session_name}",
        filter_expression="#{?session_attached,1,0}",
        sort_order="name",
        reverse=True,
        zoom=True,
    )


def test_find_window(session: Session) -> None:
    """Test Pane.find_window() opens filtered tree."""
    pane = session.active_window.active_pane
    assert pane is not None
    pane.find_window("sh")


def test_display_panes(
    control_mode: t.Callable[..., t.Any],
    session: Session,
) -> None:
    """Test Pane.display_panes() shows pane numbers."""
    pane = session.active_window.active_pane
    assert pane is not None
    with control_mode():
        pane.display_panes()


class DisplayPopupKwargs(t.TypedDict, total=False):
    """Keyword arguments forwarded to :meth:`Pane.display_popup` in tests."""

    close_existing: bool | None
    target_client: str | None
    width: int | str | None
    height: int | str | None
    x: int | str | None
    y: int | str | None
    start_directory: pathlib.Path | str | None
    title: str | None
    border_lines: str | None
    style: str | None
    border_style: str | None
    environment: dict[str, str] | None
    no_border: bool | None
    close_on_any_key: bool | None
    no_keys: bool | None


class DisplayPopupCase(t.NamedTuple):
    """Test case for display_popup() flag variations."""

    test_id: str
    kwargs: DisplayPopupKwargs
    min_tmux_version: str | None


DISPLAY_POPUP_CASES: list[DisplayPopupCase] = [
    DisplayPopupCase(
        test_id="basic",
        kwargs={},
        min_tmux_version=None,
    ),
    DisplayPopupCase(
        test_id="dimensions",
        kwargs={"width": 40, "height": 10},
        min_tmux_version=None,
    ),
    DisplayPopupCase(
        test_id="position",
        kwargs={"x": "C", "y": "C"},
        min_tmux_version=None,
    ),
    DisplayPopupCase(
        test_id="start_directory",
        kwargs={"start_directory": pathlib.Path("/tmp")},
        min_tmux_version=None,
    ),
    DisplayPopupCase(
        test_id="title",
        kwargs={"title": "popup_title"},
        min_tmux_version=None,
    ),
    DisplayPopupCase(
        test_id="border_lines",
        kwargs={"border_lines": "single"},
        min_tmux_version=None,
    ),
    DisplayPopupCase(
        test_id="style",
        kwargs={"style": "bg=blue"},
        min_tmux_version=None,
    ),
    DisplayPopupCase(
        test_id="border_style",
        kwargs={"border_style": "fg=red"},
        min_tmux_version=None,
    ),
    DisplayPopupCase(
        test_id="environment",
        kwargs={"environment": {"FOO": "bar"}},
        min_tmux_version=None,
    ),
    DisplayPopupCase(
        test_id="no_border",
        kwargs={"no_border": True},
        min_tmux_version=None,
    ),
    DisplayPopupCase(
        test_id="close_on_any_key_v36",
        kwargs={"close_on_any_key": True},
        min_tmux_version="3.6",
    ),
    DisplayPopupCase(
        test_id="no_keys_v36",
        kwargs={"no_keys": True},
        min_tmux_version="3.6",
    ),
]


@pytest.fixture
def terminal_client(server: Server, session: Session) -> t.Iterator[str]:
    """Attach a terminal that consumes the popup's output."""
    with attached_terminal(server, session, drain_output=True) as (name, _):
        yield name


@pytest.mark.parametrize(
    list(DisplayPopupCase._fields),
    DISPLAY_POPUP_CASES,
    ids=[c.test_id for c in DISPLAY_POPUP_CASES],
)
def test_display_popup_flags(
    test_id: str,
    kwargs: DisplayPopupKwargs,
    min_tmux_version: str | None,
    terminal_client: str,
    session: Session,
    tmp_path: pathlib.Path,
) -> None:
    """Test Pane.display_popup() flag combinations.

    Each case adds a flag and runs ``touch <marker>`` inside the popup;
    verifying the marker file proves the popup invoked the command and
    the wrapper's flag-building branch was exercised.
    """
    if min_tmux_version and not has_gte_version(min_tmux_version):
        pytest.skip(f"Requires tmux {min_tmux_version}+")

    marker = tmp_path / f"popup_{test_id}.marker"
    pane = session.active_window.active_pane
    assert pane is not None

    pane.display_popup(
        command=f"touch {marker}",
        close_on_exit=True,
        **kwargs,
    )

    assert marker.exists()


def test_display_popup_close_on_success(
    terminal_client: str,
    session: Session,
    tmp_path: pathlib.Path,
) -> None:
    """Test Pane.display_popup() with close_on_success (-EE) alone."""
    marker = tmp_path / "popup_close_on_success.marker"
    pane = session.active_window.active_pane
    assert pane is not None

    pane.display_popup(command=f"touch {marker}", close_on_success=True)

    assert marker.exists()


def test_display_popup_mutual_exclusion(session: Session) -> None:
    """close_on_exit and close_on_success are mutually exclusive."""
    pane = session.active_window.active_pane
    assert pane is not None
    with pytest.raises(ValueError, match="mutually exclusive"):
        pane.display_popup(close_on_exit=True, close_on_success=True)


def test_display_popup_close_existing(
    control_mode: t.Callable[..., t.Any],
    session: Session,
) -> None:
    """Test Pane.display_popup(close_existing=True) returns cleanly.

    ``-C`` (close existing popup) is a no-op when there is no popup;
    the test confirms the wrapper builds the flag without erroring.
    """
    pane = session.active_window.active_pane
    assert pane is not None

    with control_mode():
        pane.display_popup(close_existing=True)


def test_display_popup_target_client(
    terminal_client: str,
    session: Session,
    tmp_path: pathlib.Path,
) -> None:
    """Run the popup command on the specified terminal client."""
    pane = session.active_window.active_pane
    assert pane is not None
    marker = tmp_path / "popup_target_client.marker"

    pane.display_popup(
        command=f"touch {marker}",
        close_on_exit=True,
        target_client=terminal_client,
    )

    assert marker.exists()


def test_paste_buffer(session: Session) -> None:
    """Test Pane.paste_buffer() pastes buffer content into pane."""
    env = shutil.which("env")
    assert env is not None

    window = session.new_window(
        window_name="test_paste",
        window_shell=f"{env} PS1='$ ' sh",
    )
    pane = window.active_pane
    assert pane is not None

    retry_until(lambda: "$" in "\n".join(pane.capture_pane()), 2, raises=True)

    # Set buffer and paste it
    session.server.set_buffer("pasted_content", buffer_name="paste_test")
    pane.paste_buffer(buffer_name="paste_test")

    # Verify content appeared in pane
    retry_until(
        lambda: "pasted_content" in "\n".join(pane.capture_pane()),
        3,
        raises=True,
    )


def test_pipe_pane(session: Session, tmp_path: pathlib.Path) -> None:
    """Test Pane.pipe() pipes output to a file."""
    env = shutil.which("env")
    assert env is not None

    window = session.new_window(
        window_name="test_pipe",
        window_shell=f"{env} PS1='$ ' sh",
    )
    pane = window.active_pane
    assert pane is not None

    retry_until(lambda: "$" in "\n".join(pane.capture_pane()), 2, raises=True)

    pipe_file = tmp_path / "pipe_output.txt"

    # Start piping
    pane.pipe(f"cat >> {pipe_file}")

    # Send some text
    pane.send_keys("echo pipe_test_ok", enter=True)
    retry_until(
        lambda: "pipe_test_ok" in "\n".join(pane.capture_pane()), 3, raises=True
    )

    # Stop piping
    pane.pipe()

    # Verify file has content
    retry_until(
        lambda: pipe_file.exists() and pipe_file.stat().st_size > 0, 3, raises=True
    )
    content = pipe_file.read_text()
    assert "pipe_test_ok" in content


def test_respawn_pane_kill(session: Session) -> None:
    """Test Pane.respawn() with kill flag on active pane."""
    window = session.new_window(window_name="test_respawn")
    pane = window.active_pane
    assert pane is not None

    # Respawn the active pane with kill
    pane.respawn(kill=True, shell="sh")

    # Pane should still exist and be alive
    pane.refresh()
    assert pane in window.panes


def test_move_pane(session: Session) -> None:
    """Test Pane.move() moves pane to another window."""
    w1 = session.new_window(window_name="move_src")
    pane = w1.active_pane
    assert pane is not None
    pane_to_move = pane.split(shell="sleep 1m")
    assert len(w1.panes) == 2

    w2 = session.new_window(window_name="move_dst")
    initial_w2_panes = len(w2.panes)

    pane_to_move.move(w2)

    w1.refresh()
    w2.refresh()
    assert len(w1.panes) == 1
    assert len(w2.panes) == initial_w2_panes + 1


def test_join_pane(session: Session) -> None:
    """Test Pane.join() roundtrip with break_pane."""
    window = session.new_window(window_name="test_join")
    pane = window.active_pane
    assert pane is not None

    # Create a second pane and break it out
    new_pane = pane.split(shell="sleep 1m")
    assert len(window.panes) == 2

    new_window = new_pane.break_pane()
    window.refresh()
    assert len(window.panes) == 1

    # Join the pane back
    new_pane.join(window)
    window.refresh()
    assert len(window.panes) == 2

    # The new window should be gone (only had one pane)
    session.refresh()
    window_ids = [w.window_id for w in session.windows]
    assert new_window.window_id not in window_ids


def test_join_pane_horizontal(session: Session) -> None:
    """Test Pane.join() with horizontal split."""
    window = session.new_window(window_name="test_join_h")
    window.resize(height=40, width=80)
    pane = window.active_pane
    assert pane is not None

    new_pane = pane.split(shell="sleep 1m")
    new_pane.break_pane()

    new_pane.join(window, vertical=False)
    window.refresh()
    assert len(window.panes) == 2


def test_break_pane_basic(session: Session) -> None:
    """Test Pane.break_pane() creates a new window."""
    window = session.new_window(window_name="test_break")
    initial_window_count = len(session.windows)
    pane = window.active_pane
    assert pane is not None

    new_pane = pane.split(shell="sleep 1m")
    assert len(window.panes) == 2

    new_window = new_pane.break_pane()
    assert new_window.created is True
    session.refresh()

    assert len(session.windows) == initial_window_count + 1
    window.refresh()
    assert len(window.panes) == 1
    assert new_window.window_id is not None


@pytest.mark.parametrize("window_name", [None, "broken"])
@pytest.mark.parametrize("swapped", [False, True], ids=["current", "stale-window"])
def test_break_pane_returns_relinked_window(
    session: Session, window_name: str | None, swapped: bool
) -> None:
    """Breaking a sole pane returns its window in the destination session."""
    source = session.new_window(window_name="source")
    pane = source.active_pane
    assert pane is not None
    expected = source
    if swapped:
        expected = session.new_window(window_name="other")
        other_pane = expected.active_pane
        assert other_pane is not None
        other_pane.swap(target=pane, detach=True)
        assert pane.window_id == source.window_id
    destination = session.server.new_session(session_name="destination")

    window = pane.break_pane(window_name=window_name)

    assert window.window_id == expected.window_id
    assert window.created is False
    assert window.session_id == destination.session_id
    assert [member.pane_id for member in window.panes] == [pane.pane_id]
    if window_name is not None:
        assert window.window_name == window_name


def test_break_pane_explicit_context_cleanup(session: Session) -> None:
    """Explicit cleanup choices cover both a new window and a moved one."""
    pane = session.active_window.split()
    with pane.break_pane(kill_on_exit=False) as created:
        assert created.created
    created.refresh()
    pane.refresh()
    with pane.break_pane(kill_on_exit=True) as moved:
        assert not moved.created
        assert moved.window_id == created.window_id
    assert all(window.window_id != created.window_id for window in session.windows)


def test_break_pane_rejects_silent_failure(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Simulate a failed command without stderr on an otherwise live pane."""
    pane = session.active_window.active_pane
    assert pane is not None
    failed: subprocess.CompletedProcess[list[str]] = subprocess.CompletedProcess(
        ["break-pane"], 1, stdout=[], stderr=[]
    )
    monkeypatch.setattr(pane.server, "cmd", lambda *_args, **_kwargs: failed)

    with pytest.raises(
        exc.LibTmuxException, match="break-pane: tmux exited with status 1"
    ):
        pane.break_pane()


def test_break_pane_with_name(session: Session) -> None:
    """Test Pane.break_pane() with window_name."""
    window = session.new_window(window_name="test_break_name")
    pane = window.active_pane
    assert pane is not None

    new_pane = pane.split(shell="sleep 1m")
    new_window = new_pane.break_pane(window_name="my_broken")
    assert new_window.window_name == "my_broken"


def test_break_pane_no_name_uses_natural_name(session: Session) -> None:
    """Pane.break_pane() without a name keeps tmux's default window name.

    The tmux 3.7 break-pane crash workaround injects a placeholder ``-n``
    when no ``window_name`` is given. On tmux 3.7a onward, where the crash is
    already fixed, that placeholder must not leak as the window name -- the
    broken window should keep tmux's own auto-name (here ``sleep``).
    """
    window = session.new_window(window_name="test_break_natural")
    pane = window.active_pane
    assert pane is not None

    new_pane = pane.split(shell="sleep 123")
    broken = new_pane.break_pane()
    assert broken.window_name == "sleep"


def test_swap_pane(session: Session) -> None:
    """Test Pane.swap() swaps two panes."""
    window = session.new_window(window_name="test_swap_pane")
    window.resize(height=40, width=80)
    pane1 = window.active_pane
    assert pane1 is not None
    pane2 = pane1.split()

    pane1_id = pane1.pane_id
    pane2_id = pane2.pane_id

    # Record initial indices
    pane1.refresh()
    pane2.refresh()
    pane1_idx = pane1.pane_index
    pane2_idx = pane2.pane_index

    # Swap
    pane1.swap(pane2)

    # Verify indices swapped
    pane1.refresh()
    pane2.refresh()
    assert pane1.pane_index == pane2_idx
    assert pane2.pane_index == pane1_idx
    assert pane1.pane_id == pane1_id
    assert pane2.pane_id == pane2_id


def test_swap_pane_move_up_down(session: Session) -> None:
    """Pane.swap(move_up=True) / (move_down=True) work without a target."""
    window = session.new_window(window_name="test_swap_move")
    window.resize(height=40, width=80)
    pane1 = window.active_pane
    assert pane1 is not None
    pane2 = pane1.split()

    pane1.refresh()
    pane2.refresh()
    pane1_idx = pane1.pane_index
    pane2_idx = pane2.pane_index

    # move_down on pane1: swap with the next pane (pane2)
    pane1.swap(move_down=True)
    pane1.refresh()
    pane2.refresh()
    assert pane1.pane_index == pane2_idx
    assert pane2.pane_index == pane1_idx

    # move_up on pane1: swap back to the original layout
    pane1.swap(move_up=True)
    pane1.refresh()
    pane2.refresh()
    assert pane1.pane_index == pane1_idx
    assert pane2.pane_index == pane2_idx


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({}, "target or move_up"),
        ({"move_up": True, "move_down": True}, "mutually exclusive"),
        ({"move_up": True, "target": "%0"}, "mutually exclusive"),
    ],
)
def test_swap_pane_invalid_args(
    session: Session,
    kwargs: dict[str, t.Any],
    match: str,
) -> None:
    """Pane.swap() rejects missing or conflicting arguments."""
    pane = session.active_window.active_pane
    assert pane is not None
    with pytest.raises(exc.LibTmuxException, match=match):
        pane.swap(**kwargs)


def test_clear_history(session: Session) -> None:
    """Test Pane.clear_history()."""
    env = shutil.which("env")
    assert env is not None

    window = session.new_window(
        window_name="test_clearhist",
        window_shell=f"{env} PS1='$ ' sh",
    )
    pane = window.active_pane
    assert pane is not None

    retry_until(lambda: "$" in "\n".join(pane.capture_pane()), 2, raises=True)

    # Send some commands to build up history
    pane.send_keys("echo line1", enter=True)
    pane.send_keys("echo line2", enter=True)
    retry_until(lambda: "line2" in "\n".join(pane.capture_pane()), 3, raises=True)

    # Clear history
    pane.clear_history()

    # The scrollback should be cleared (visible content may still show current)
    history = pane.capture_pane(start=-100)
    # After clearing, scrollback history should be much shorter
    assert len(history) <= 30  # reasonable bound after clear


def test_pane_reset_clears_history_and_sends_reset(session: Session) -> None:
    """Pane.reset() runs both ``send-keys -R`` and ``clear-history`` (#650).

    Populates scrollback, calls ``reset()``, then verifies the markers are
    gone — proving ``clear-history`` actually ran.
    """
    env = shutil.which("env")
    assert env is not None

    window = session.new_window(
        window_name="test_reset_650",
        window_shell=f"{env} PS1='$ ' sh",
    )
    pane = window.active_pane
    assert pane is not None

    retry_until(lambda: "$" in "\n".join(pane.capture_pane()), 2, raises=True)

    # Populate scrollback.
    for n in range(5):
        pane.send_keys(f"echo reset_marker_{n}", enter=True)
    retry_until(
        lambda: "reset_marker_4" in "\n".join(pane.capture_pane()),
        3,
        raises=True,
    )

    # Sanity-check that the history is non-trivial pre-reset.
    pre = pane.capture_pane(start=-100)
    assert any("reset_marker_" in line for line in pre)

    result = pane.reset()
    assert result is pane

    # After reset, scrollback should be empty — the old code left the markers
    # behind because clear-history never executed.
    post = pane.capture_pane(start=-100)
    assert not any("reset_marker_" in line for line in post)


def test_pane_reset_targets_non_active_pane(session: Session) -> None:
    """Pane.reset() clears the target pane, not tmux's cmdq default.

    Regresses the bundled-IPC fix for the race-and-misroute combination:
    the previous two-call form raced under busy pane writers, and a naïve
    one-call form (``send-keys -R ; clear-history`` with one ``-t``) would
    route ``clear-history`` to tmux's default pane because the ``;``
    separator doesn't propagate ``-t`` across subcommands. The fix passes
    ``-t`` on both subcommands, so reset() must clear the *target* pane's
    scrollback while leaving any active sibling pane untouched.
    """
    env = shutil.which("env")
    assert env is not None

    window = session.new_window(
        window_name="test_reset_targets",
        window_shell=f"{env} PS1='$ ' sh",
    )
    # `attach=False` keeps the original pane active; the newly-split pane
    # is the non-active one. Call reset() on the non-active pane so a
    # missing -t on clear-history would route to the active sibling
    # instead.
    active_sibling = window.active_pane
    assert active_sibling is not None
    target = window.split(
        shell=f"{env} PS1='$ ' sh",
        attach=False,
    )
    assert target.pane_id != active_sibling.pane_id

    window.refresh()
    assert window.active_pane is not None
    assert window.active_pane.pane_id == active_sibling.pane_id

    # Push enough output through both panes to accumulate scrollback.
    # `seq 1 200` scrolls past the default 24-row visible region.
    def _history_size(pane: Pane) -> int:
        line = pane.cmd("display-message", "-p", "#{history_size}").stdout[0]
        return int(line)

    retry_until(
        lambda: "$" in "\n".join(active_sibling.capture_pane()),
        2,
        raises=True,
    )
    active_sibling.send_keys("seq 1 200", enter=True)
    retry_until(lambda: _history_size(active_sibling) > 0, 3, raises=True)

    retry_until(lambda: "$" in "\n".join(target.capture_pane()), 2, raises=True)
    target.send_keys("seq 1 200", enter=True)
    retry_until(lambda: _history_size(target) > 0, 3, raises=True)

    target_pre = _history_size(target)
    sibling_pre = _history_size(active_sibling)
    assert target_pre > 0
    assert sibling_pre > 0

    target.reset()

    # Target pane: history cleared.
    assert _history_size(target) == 0
    # Active sibling pane: untouched. (Under a missing-target clear-history,
    # this would have been wiped because it is the active pane.)
    assert _history_size(active_sibling) == sibling_pre


def test_pane_refresh_raises_when_pane_id_is_none(session: Session) -> None:
    """``Pane.refresh()`` raises ``ValueError`` when ``pane_id`` is unset.

    Mirrors the Client.refresh ``-O``-safe contract: the previous
    ``assert isinstance(...)`` stripped under ``python -O`` and let
    ``None`` flow into ``_refresh``, surfacing as a confusing downstream
    error. The explicit raise keeps the failure mode loud regardless of
    optimization level.
    """
    from libtmux.pane import Pane

    pane = Pane(server=session.server)
    assert pane.pane_id is None

    with pytest.raises(ValueError, match="pane_id"):
        pane.refresh()


def test_pane_repr_uses_cached_identity(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reject subprocess launches to verify repr and str can run during teardown."""
    window = session.new_window()
    pane = window.active_pane
    assert pane is not None
    expected = f"Pane({pane.pane_id})"

    def unexpected_process(*args: object, **kwargs: object) -> t.NoReturn:
        pytest.fail("formatting a pane started a subprocess")

    with monkeypatch.context() as m:
        m.setattr(subprocess, "Popen", unexpected_process)
        assert repr(pane) == expected

    window.kill()

    with monkeypatch.context() as m:
        m.setattr(subprocess, "Popen", unexpected_process)
        assert str(pane) == expected
        assert repr(pane) == expected


class CaptureFlagWarnCase(t.NamedTuple):
    """Test case for capture_pane() 3.7 flag warn-and-ignore paths."""

    test_id: str
    kwargs: dict[str, t.Any]
    match: str


CAPTURE_FLAG_WARN_CASES: list[CaptureFlagWarnCase] = [
    CaptureFlagWarnCase(
        test_id="hyperlinks",
        kwargs={"hyperlinks": True},
        match="hyperlinks requires tmux 3.7",
    ),
    CaptureFlagWarnCase(
        test_id="line_numbers",
        kwargs={"line_numbers": True},
        match="line_numbers requires tmux 3.7",
    ),
    CaptureFlagWarnCase(
        test_id="line_flags",
        kwargs={"line_flags": True},
        match="line_flags requires tmux 3.7",
    ),
]


@pytest.mark.parametrize(
    list(CaptureFlagWarnCase._fields),
    CAPTURE_FLAG_WARN_CASES,
    ids=[c.test_id for c in CAPTURE_FLAG_WARN_CASES],
)
def test_capture_pane_3_7_flags(
    test_id: str,
    kwargs: dict[str, t.Any],
    match: str,
    session: Session,
) -> None:
    """Pane.capture_pane() -H/-L/-F on tmux 3.7+; warn-and-ignore below."""
    window = session.new_window(window_name="capture_37")
    pane = window.active_pane
    assert pane is not None

    if has_gte_version("3.7"):
        assert isinstance(pane.capture_pane(**kwargs), list)
    else:
        with pytest.warns(UserWarning, match=match):
            pane.capture_pane(**kwargs)


def test_split_empty(session: Session) -> None:
    """Pane.split(empty=True) creates an empty pane on tmux 3.7+."""
    window = session.new_window(window_name="split_empty")
    window.resize(height=40, width=80)
    pane = window.active_pane
    assert pane is not None

    if has_gte_version("3.7"):
        new_pane = pane.split(empty=True)
        assert new_pane in window.panes
        assert len(window.panes) == 2
    else:
        with pytest.warns(UserWarning, match="empty requires tmux 3.7"):
            pane.split(empty=True)


class SplitFlagCase(t.NamedTuple):
    """Test case for Pane.split() tmux 3.7 styling/remain flags."""

    test_id: str
    kwargs: dict[str, t.Any]


SPLIT_FLAG_CASES: list[SplitFlagCase] = [
    SplitFlagCase(test_id="style", kwargs={"style": "bg=red"}),
    SplitFlagCase(
        test_id="active_border_style", kwargs={"active_border_style": "fg=green"}
    ),
    SplitFlagCase(
        test_id="inactive_border_style", kwargs={"inactive_border_style": "fg=blue"}
    ),
    SplitFlagCase(test_id="message", kwargs={"message": "bye"}),
    SplitFlagCase(test_id="keep", kwargs={"keep": True}),
]


@pytest.mark.parametrize(
    list(SplitFlagCase._fields),
    SPLIT_FLAG_CASES,
    ids=[c.test_id for c in SPLIT_FLAG_CASES],
)
def test_split_3_7_flags(
    test_id: str,
    kwargs: dict[str, t.Any],
    session: Session,
) -> None:
    """Pane.split() tmux 3.7 styling/remain flags work on 3.7+; warn below."""
    window = session.new_window(window_name="split_37")
    window.resize(height=40, width=80)
    pane = window.active_pane
    assert pane is not None

    if has_gte_version("3.7"):
        new_pane = pane.split(**kwargs)
        assert new_pane in window.panes
    else:
        with pytest.warns(UserWarning, match=r"require tmux 3.7"):
            pane.split(**kwargs)


class _SplitEmptyValueKwargs(t.TypedDict, total=False):
    style: str
    active_border_style: str
    inactive_border_style: str
    message: str


class _SplitEmptyValueCase(t.NamedTuple):
    test_id: str
    option_kwargs: _SplitEmptyValueKwargs


_SPLIT_EMPTY_VALUE_CASES = (
    _SplitEmptyValueCase(test_id="style", option_kwargs={"style": ""}),
    _SplitEmptyValueCase(
        test_id="active_border_style", option_kwargs={"active_border_style": ""}
    ),
    _SplitEmptyValueCase(
        test_id="inactive_border_style", option_kwargs={"inactive_border_style": ""}
    ),
    _SplitEmptyValueCase(test_id="message", option_kwargs={"message": ""}),
)


@pytest.mark.parametrize(
    ("test_id", "option_kwargs"),
    _SPLIT_EMPTY_VALUE_CASES,
    ids=[case.test_id for case in _SPLIT_EMPTY_VALUE_CASES],
)
def test_split_preserves_empty_option_values(
    session: Session,
    test_id: str,
    option_kwargs: _SplitEmptyValueKwargs,
) -> None:
    """Pane.split() emits empty value flags as a separate argv entry."""
    window = session.new_window(window_name=f"split_empty_{test_id}")
    window.resize(height=40, width=120)
    pane = window.active_pane
    assert pane is not None

    if has_gte_version("3.7"):
        new_pane = pane.split(**option_kwargs)
        assert new_pane in window.panes
    else:
        with pytest.warns(UserWarning, match=r"require tmux 3.7"):
            pane.split(**option_kwargs)


def test_paste_buffer_no_vis(session: Session) -> None:
    """Pane.paste_buffer(no_vis=True) uses -S on tmux 3.7+; warn below."""
    env = shutil.which("env")
    assert env is not None

    window = session.new_window(
        window_name="paste_novis",
        window_shell=f"{env} PS1='$ ' sh",
    )
    pane = window.active_pane
    assert pane is not None
    retry_until(lambda: "$" in "\n".join(pane.capture_pane()), 2, raises=True)

    session.server.set_buffer("raw_content", buffer_name="novis_test")
    if has_gte_version("3.7"):
        pane.paste_buffer(buffer_name="novis_test", no_vis=True)
        retry_until(
            lambda: "raw_content" in "\n".join(pane.capture_pane()),
            3,
            raises=True,
        )
    else:
        with pytest.warns(UserWarning, match="no_vis requires tmux 3.7"):
            pane.paste_buffer(buffer_name="novis_test", no_vis=True)


class _NewPaneEmptyValueKwargs(t.TypedDict, total=False):
    style: str
    active_border_style: str
    inactive_border_style: str
    message: str


class _NewPaneEmptyValueCase(t.NamedTuple):
    test_id: str
    option_kwargs: _NewPaneEmptyValueKwargs


_NEW_PANE_EMPTY_VALUE_CASES = (
    _NewPaneEmptyValueCase(test_id="style", option_kwargs={"style": ""}),
    _NewPaneEmptyValueCase(
        test_id="active_border_style",
        option_kwargs={"active_border_style": ""},
    ),
    _NewPaneEmptyValueCase(
        test_id="inactive_border_style",
        option_kwargs={"inactive_border_style": ""},
    ),
    _NewPaneEmptyValueCase(test_id="message", option_kwargs={"message": ""}),
)


def test_new_pane_floating(
    session: Session,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Pane.new_pane() creates a floating pane on tmux 3.7+ (else raises)."""
    window = session.new_window(window_name="floating_pane")
    window.resize(height=50, width=200)
    pane = window.active_pane
    assert pane is not None

    if has_gte_version("3.7"):
        with caplog.at_level(logging.INFO, logger="libtmux.pane"):
            floating = pane.new_pane(width=80, height=15, x=5, y=3, shell="sleep 30")
        assert floating.pane_floating_flag == "1"
        border = 1 if has_gte_version("3.8") else 0
        assert floating.pane_width == str(80 - 2 * border)
        assert floating.pane_height == str(15 - 2 * border)
        assert floating.pane_x == str(5 + border)
        assert floating.pane_y == str(3 + border)
        records = [
            record
            for record in caplog.records
            if record.name == "libtmux.pane"
            and record.getMessage() == "floating pane created"
        ]
        assert len(records) == 1
        record = t.cast(t.Any, records[0])
        assert record.levelno == logging.INFO
        assert record.tmux_subcommand == "new-pane"
        assert record.tmux_socket == session.server.socket_name
        assert record.tmux_session == session.session_name
        assert record.tmux_window == window.window_name
        assert record.tmux_pane == floating.pane_id
    else:
        with pytest.raises(exc.LibTmuxException, match=r"new_pane .*requires tmux 3.7"):
            pane.new_pane(width=40, height=10)


def test_new_pane_keep(session: Session) -> None:
    """Pane.new_pane(keep=True) sets remain-on-exit (-k) on tmux 3.7+."""
    window = session.new_window(window_name="floating_keep")
    window.resize(height=50, width=200)
    pane = window.active_pane
    assert pane is not None

    if has_gte_version("3.7"):
        floating = pane.new_pane(width=80, height=15, keep=True, shell="sleep 30")
        assert floating.pane_floating_flag == "1"
        remain = floating.cmd("show-options", "-p", "-v", "remain-on-exit").stdout
        assert remain == ["key"]
    else:
        with pytest.raises(exc.LibTmuxException, match=r"requires tmux 3.7"):
            pane.new_pane(width=40, height=10, keep=True)


@pytest.mark.parametrize(
    ("test_id", "option_kwargs"),
    _NEW_PANE_EMPTY_VALUE_CASES,
    ids=[case.test_id for case in _NEW_PANE_EMPTY_VALUE_CASES],
)
def test_new_pane_preserves_empty_option_values(
    session: Session,
    test_id: str,
    option_kwargs: _NewPaneEmptyValueKwargs,
) -> None:
    """Pane.new_pane() preserves empty string option values."""
    window = session.new_window(window_name=f"floating_empty_{test_id}")
    pane = window.active_pane
    assert pane is not None

    if has_gte_version("3.7"):
        floating = pane.new_pane(
            width=40,
            height=10,
            shell="sleep 30",
            **option_kwargs,
        )
        assert floating.pane_floating_flag == "1"
    else:
        with pytest.raises(exc.LibTmuxException, match=r"requires tmux 3.7"):
            pane.new_pane(width=40, height=10, **option_kwargs)


def test_new_pane_error_tags_subcommand(session: Session) -> None:
    """Pane.new_pane() tags LibTmuxException with the new-pane subcommand."""
    window = session.new_window(window_name="new_pane_err")
    pane = window.active_pane
    assert pane is not None

    if has_gte_version("3.7"):
        with pytest.raises(exc.LibTmuxException) as excinfo:
            pane.new_pane(target="%99999")
        assert excinfo.value.subcommand == "new-pane"
        assert str(excinfo.value).startswith("new-pane:")
    else:
        with pytest.raises(exc.LibTmuxException, match=r"requires tmux 3.7"):
            pane.new_pane(target="%99999")


def test_display_message_text_starting_with_a_dash(session: Session) -> None:
    """Message text that starts with ``-`` is printed, not read as a flag."""
    pane = session.active_window.active_pane
    assert pane is not None

    assert pane.display_message("-p", get_text=True) == ["-p"]


def test_send_keys_hex_keys_does_not_send_enter_by_default(session: Session) -> None:
    """Hex bytes are sent alone unless ``enter`` is passed."""
    pane = session.active_window.split(shell="sh")

    pane.send_keys("41", hex_keys=True)
    pane.send_keys("B", enter=False)

    retry_until(
        lambda: any(line.rstrip().endswith("AB") for line in pane.capture_pane()),
        2,
        raises=True,
    )


def test_send_keys_hex_keys_sends_enter_when_asked(session: Session) -> None:
    """``enter=True`` still sends Enter after hex bytes."""
    pane = session.active_window.split(shell="sh")

    pane.send_keys("41", hex_keys=True, enter=True)

    retry_until(
        lambda: any("not found" in line for line in pane.capture_pane()),
        2,
        raises=True,
    )


def test_capture_pane_on_a_closed_pane_raises(session: Session) -> None:
    """Capturing a pane that no longer exists reports tmux's error."""
    pane = session.active_window.split()
    pane.kill()

    for check in (False, True):
        with pytest.raises(exc.TmuxObjectDoesNotExist, match="can't find pane"):
            pane.capture_pane(check=check)
    sibling = session.active_pane
    assert sibling is not None
    assert sibling.pane_id != pane.pane_id
    assert isinstance(sibling.capture_pane(check=True), list)


def test_send_keys_to_a_closed_pane_raises(session: Session) -> None:
    """Sending keys to a pane that no longer exists reports tmux's error."""
    pane = session.active_window.split()
    pane.kill()

    with pytest.raises(exc.TmuxObjectDoesNotExist, match="can't find pane"):
        pane.send_keys("echo unreachable")


def test_command_on_a_closed_pane_raises_object_does_not_exist(
    session: Session,
) -> None:
    """A command whose target is gone raises the not-found error with tmux's text."""
    pane = session.active_window.split()
    pane.kill()

    with pytest.raises(exc.TmuxObjectDoesNotExist) as excinfo:
        pane.kill()

    assert str(excinfo.value) == f"kill-pane: can't find pane: {pane.pane_id}"
    assert excinfo.value.subcommand == "kill-pane"


def test_command_error_other_than_a_missing_target_stays_generic(
    session: Session,
) -> None:
    """A tmux error that is not a missing target keeps the base exception type."""
    pane = session.active_window.active_pane
    assert pane is not None

    with pytest.raises(exc.LibTmuxException) as excinfo:
        pane.send_keys("", copy_mode_cmd="no-such-copy-command", enter=False)

    assert type(excinfo.value) is exc.LibTmuxException


def test_pane_context_manager_warns_on_unowned_and_respects_kill_on_exit(
    session: Session,
    recwarn: pytest.WarningsRecorder,
) -> None:
    """Unowned ``Pane`` warns on ``with``; ``kill_on_exit`` overrides cleanly."""
    win = session.new_window(window_name="pane-ctx")
    created_pane = win.split()
    assert created_pane.created is True
    assert created_pane.pane_id is not None

    preserved = Pane.from_pane_id(
        server=session.server,
        pane_id=created_pane.pane_id,
        kill_on_exit=False,
    )
    assert preserved.created is False
    recwarn.clear()
    with preserved:
        assert preserved in win.panes
    assert [w for w in recwarn if issubclass(w.category, FutureWarning)] == []
    assert created_pane in win.panes

    looked_up = win.panes.get(pane_id=created_pane.pane_id)
    assert looked_up is not None
    assert looked_up.created is False
    with pytest.warns(FutureWarning, match="kill_on_exit"), looked_up:
        assert looked_up in win.panes
    assert created_pane not in win.panes

    keep_owned = win.split(kill_on_exit=False)
    recwarn.clear()
    with keep_owned:
        assert keep_owned in win.panes
    assert [w for w in recwarn if issubclass(w.category, FutureWarning)] == []
    assert keep_owned in win.panes

    assert keep_owned.pane_id is not None
    explicit_kill = Pane.from_pane_id(
        server=session.server,
        pane_id=keep_owned.pane_id,
        kill_on_exit=True,
    )
    recwarn.clear()
    with explicit_kill:
        assert explicit_kill in win.panes
    assert [w for w in recwarn if issubclass(w.category, FutureWarning)] == []
    assert keep_owned not in win.panes

    # Exiting a nested Pane context after its enclosing window closed succeeds.
    disposable_win = session.new_window(window_name="ancestor-closed")
    with disposable_win.split() as child_pane:
        assert child_pane.created is True
        disposable_win.kill()
    assert disposable_win not in session.windows
