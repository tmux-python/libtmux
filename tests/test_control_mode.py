"""Tests for ControlMode context manager."""

from __future__ import annotations

import io
import locale
import os
import pathlib
import queue
import select
import subprocess
import threading
import time
import typing as t

import pytest

from libtmux import exc
from libtmux._internal import support
from libtmux._internal.control_mode import ControlMode, _require_release
from libtmux.formats import FORMAT_SEPARATOR

if t.TYPE_CHECKING:
    from collections.abc import Iterator

    from libtmux._internal.types import StrPath
    from libtmux.server import Server
    from libtmux.session import Session


def test_ineligible_control_refuses_before_startup(
    server: Server, session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refusal stays exercised on old and unqualified development daemons."""
    version = server._get_version()
    if support.is_at_least(version, "3.7"):
        pytest.skip("requires an ineligible control release")
    original = subprocess.Popen
    starts: list[list[str]] = []

    def tracked(
        argv: list[str],
        *,
        stdin: int | None = None,
        stdout: int | None = None,
        stderr: int | None = None,
        text: bool = True,
        encoding: str = "utf-8",
        errors: str = "strict",
    ) -> subprocess.Popen[str]:
        if "-C" in argv and "run-shell" not in argv:
            starts.append(argv)
        return original(
            argv,
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            text=text,
            encoding=encoding,
            errors=errors,
        )

    monkeypatch.setattr(subprocess, "Popen", tracked)
    with (
        pytest.raises(exc.VersionTooLow, match="ControlMode requires"),
        ControlMode(server, session),
    ):
        pytest.fail("ineligible control client registered")
    assert starts == []
    assert session.session_id in [item.session_id for item in server.sessions]


def test_unavailable_socket_link_refuses_before_control(
    server: Server, session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed pin leaves no control client or temporary socket directory."""
    version = server._get_version()
    if not support.is_at_least(version, "3.7"):
        pytest.skip("requires an eligible control release")
    socket = pathlib.Path(
        server.cmd("display-message", "-p", "#{socket_path}").stdout[0]
    )
    before = set(socket.parent.glob(".lt-*"))
    original = subprocess.Popen
    starts: list[list[str]] = []

    def tracked(
        argv: list[str],
        *,
        stdin: int | None = None,
        stdout: int | None = None,
        stderr: int | None = None,
        text: bool = True,
        encoding: str = "utf-8",
        errors: str = "strict",
    ) -> subprocess.Popen[str]:
        if "-C" in argv and "run-shell" not in argv:
            starts.append(argv)
        return original(
            argv,
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            text=text,
            encoding=encoding,
            errors=errors,
        )

    def unavailable(
        source: StrPath,
        target: StrPath,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
        follow_symlinks: bool = True,
    ) -> t.NoReturn:
        msg = "socket hard links are unavailable"
        raise OSError(msg)

    monkeypatch.setattr(subprocess, "Popen", tracked)
    monkeypatch.setattr(os, "link", unavailable)
    with (
        pytest.raises(exc.LibTmuxException, match=r"cannot retain.*socket"),
        ControlMode(server, session),
    ):
        pytest.fail("control started without an endpoint pin")
    assert starts == []
    assert set(socket.parent.glob(".lt-*")) == before


def _read_lines(
    stream: t.IO[str],
    *,
    limit: int,
    timeout: float,
) -> Iterator[str]:
    """Yield up to *limit* lines from *stream*, giving up after *timeout*.

    A reader thread owns the stream and the caller polls a queue, so the wait
    is bounded without anything having to ask the file descriptor whether a
    line is available.

    That question has no useful answer here. ``ControlMode`` builds its
    subprocess with ``text=True``, so ``stream`` is a ``TextIOWrapper`` over a
    ``BufferedReader``: ``select`` would report readiness on the raw
    descriptor while ``readline`` serves from the userspace buffer above it.
    tmux writes a whole ``%begin``/``%end`` block in one burst, so the first
    ``readline`` routinely drains every remaining line off the descriptor --
    leaving ``select`` with nothing to report and the answer already in hand.
    """
    lines: queue.Queue[str | BaseException | None] = queue.Queue()

    def pump() -> None:
        try:
            for line in stream:
                lines.put(line)
        # Forward any reader failure across the thread boundary — https://docs.astral.sh/ruff/rules/blind-except/
        except BaseException as e:  # noqa: BLE001
            # Carry it across the thread boundary. Collapsing it into the
            # ``None`` sentinel would report the reader as having reached EOF,
            # naming the wrong cause for a decode error this test exists to
            # catch.
            lines.put(e)
        finally:
            lines.put(None)

    reader = threading.Thread(target=pump, daemon=True)
    reader.start()

    deadline = time.monotonic() + timeout
    for _ in range(limit):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            pytest.fail("timed out waiting for control-mode output")
        try:
            line = lines.get(timeout=remaining)
        except queue.Empty:
            pytest.fail("timed out waiting for control-mode output")
        if isinstance(line, BaseException):
            raise line
        if line is None:
            pytest.fail("control-mode stream closed before the expected output")
        yield line


@pytest.mark.parametrize(
    "version",
    ["3.7", "3.7a", "3.7d", "3.8", "3.8-rc", "3.8-rc2", "next-3.8", "next-3.9"],
)
def test_control_admits_what_ranks_at_or_above_3_7(version: str) -> None:
    """Candidates and development builds above 3.7 final qualify for control."""
    _require_release(version)


@pytest.mark.parametrize(
    "version",
    ["3.6b", "3.7-rc", "3.7-rc3", "next-3.7", "3.3a", "3.7a-dev", "master", ""],
)
def test_control_refuses_what_ranks_below_3_7(version: str) -> None:
    """A build below 3.7 final does not inherit the 3.7 initialization fix."""
    with pytest.raises(exc.VersionTooLow, match=r"3\.7"):
        _require_release(version)


def test_control_client_is_named_from_its_pid(
    control_mode: t.Callable[[], ControlMode], server: Server
) -> None:
    """The name is derived locally, and it is the name tmux gave the client."""
    with control_mode() as ctl:
        assert ctl.client_name == f"client-{ctl._proc.pid}"
        names = set(server.cmd("list-clients", "-F", "#{client_name}").stdout)
        assert ctl.client_name in names


def test_control_mode_creates_client(
    control_mode: t.Callable[[], ControlMode],
    server: Server,
) -> None:
    """ControlMode creates a client visible in list-clients."""
    with control_mode() as ctl:
        clients = server.list_clients()
        assert len(clients) > 0
        assert ctl.client_name != ""


def test_control_identity_probe_fires_no_user_hooks(
    control_mode: t.Callable[[], ControlMode],
    server: Server,
) -> None:
    """Pinning a control endpoint never runs the user's display-message hooks."""
    from libtmux.test.retry import retry_until

    server.cmd("set-hook", "-g", "after-display-message", "set -ag @probe-after x")
    server.cmd("set-hook", "-g", "command-error", "set -ag @probe-error y")
    # Acquisition must not run any query a user could hook, such as the old
    # list-clients name lookup.
    for hook in (
        "after-list-clients",
        "after-list-panes",
        "after-list-sessions",
        "after-refresh-client",
    ):
        server.cmd("set-hook", "-g", hook, "set -ag @probe-extra z")
    with control_mode():
        pass

    # Hooks run in order, so one control firing afterwards proves the pinning
    # left none: each sentinel holds exactly one letter.
    server.cmd("display-message", "-p", "control")
    assert server.cmd("kill-session", "-t", "=missing").returncode != 0

    def settled() -> bool:
        return server.cmd("show-option", "-gqv", "@probe-after").stdout == [
            "x"
        ] and server.cmd("show-option", "-gqv", "@probe-error").stdout == ["y"]

    assert retry_until(settled, seconds=5, raises=False)
    assert server.cmd("show-option", "-gqv", "@probe-after").stdout == ["x"]
    assert server.cmd("show-option", "-gqv", "@probe-error").stdout == ["y"]
    assert server.cmd("show-option", "-gqv", "@probe-extra").stdout == []


def test_control_identity_reports_an_unusual_socket_path(
    control_mode: t.Callable[[], ControlMode],
) -> None:
    """Quotes, separators and commas in a socket path survive the probe."""
    import shutil
    import tempfile

    from libtmux import Server
    from libtmux._internal.control_mode import _identity

    binary, _ = control_mode().server._version_endpoint()
    folder = tempfile.mkdtemp(prefix="lt-")
    path = pathlib.Path(folder) / "q'\"; {a} #~$x,\\b"
    path.mkdir()
    socket = path / "s"
    server = Server(tmux_bin=binary, socket_path=str(socket), config_file="/dev/null")
    try:
        server.new_session("identity", window_command="exec sleep 123")
        report = _identity(binary, ["-S", str(socket)])
        assert report.split(",", 3)[3] == str(socket)
    finally:
        server.cmd("kill-server")
        shutil.rmtree(folder, ignore_errors=True)


def test_control_mode_cleanup(
    control_mode: t.Callable[[], ControlMode],
    server: Server,
) -> None:
    """Client is removed after ControlMode context exits."""
    with control_mode():
        assert len(server.list_clients()) > 0

    # After context exit, client should be gone
    clients = server.list_clients()
    assert len(clients) == 0


def test_control_mode_client_name(
    control_mode: t.Callable[[], ControlMode],
) -> None:
    """ControlMode.client_name contains the tmux client identifier."""
    with control_mode() as ctl:
        assert "client-" in ctl.client_name


def test_control_mode_client_name_matches_spawned_client(
    control_mode: t.Callable[[], ControlMode],
    server: Server,
) -> None:
    """ControlMode records the client name for its own subprocess."""
    with control_mode() as first, control_mode() as second:
        clients = {
            tuple(line.split("\t", 1))
            for line in server.cmd(
                "list-clients",
                "-F",
                "#{client_pid}\t#{client_name}",
            ).stdout
        }

        assert first.client_name != second.client_name
        assert (str(first._proc.pid), first.client_name) in clients
        assert (str(second._proc.pid), second.client_name) in clients


def test_control_mode_stdout_preserves_non_ascii_output(
    control_mode: t.Callable[[], ControlMode],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Control output stays UTF-8 when the client inherits a C locale."""
    old_lc_ctype = locale.setlocale(locale.LC_CTYPE)
    try:
        locale.setlocale(locale.LC_CTYPE, "C")
        for key in ("LC_ALL", "LC_CTYPE", "LANG"):
            monkeypatch.setenv(key, "C")
        with control_mode() as ctl:
            assert isinstance(ctl.stdout, io.TextIOWrapper)
            assert ctl.stdout.encoding == "utf-8"
            os.write(
                ctl._write_fd,
                f"display-message -p '{FORMAT_SEPARATOR}'\n".encode(),
            )
            # Read bytes to avoid waiting on an fd after TextIOWrapper prefetched.
            output = bytearray()
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                ready, _, _ = select.select(
                    [ctl.stdout.fileno()], [], [], max(0, deadline - time.monotonic())
                )
                if not ready:
                    break
                chunk = os.read(ctl.stdout.fileno(), 65536)
                if not chunk:
                    break
                output.extend(chunk)
                if FORMAT_SEPARATOR.encode() in output:
                    break
            assert FORMAT_SEPARATOR in output.decode("utf-8"), repr(bytes(output))
    finally:
        locale.setlocale(locale.LC_CTYPE, old_lc_ctype)


def test_control_uses_a_short_private_socket_alias(
    control_mode: t.Callable[[], ControlMode],
) -> None:
    """A valid long native endpoint can still acquire a pinned control client."""
    import tempfile

    from libtmux import Server

    qualified = control_mode()
    binary, _ = qualified.server._version_endpoint()
    with tempfile.TemporaryDirectory(prefix="long-control-") as folder:
        root = pathlib.Path(folder)
        parent = root / ("p" * (96 - len(os.fsencode(root)) - 3))
        parent.mkdir(mode=0o700)
        socket = parent / "s"
        server = Server(
            tmux_bin=binary, socket_path=str(socket), config_file="/dev/null"
        )
        try:
            session = server.new_session(
                "long-control", window_command="exec sleep 123"
            )
            assert server.sessions
            context = ControlMode(server, session)
            with context:
                argv = context._proc.args
                assert isinstance(argv, list)
                raw_alias = argv[argv.index("-S") + 1]
                assert isinstance(raw_alias, str)
                alias = pathlib.Path(raw_alias)
                assert len(os.fsencode(alias)) < len(os.fsencode(socket))
                assert alias.stat().st_ino == socket.stat().st_ino
                assert alias.stat().st_dev == socket.stat().st_dev
                assert alias.parent.stat().st_mode & 0o777 == 0o700
                assert context.client_name
            assert context._proc.poll() is not None
            assert not alias.exists() and not alias.parent.exists()
            assert not server.list_clients()
        finally:
            server.kill()


def test_control_carrier_retries_a_cross_device_link(
    control_mode: t.Callable[[], ControlMode], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cross-device temporary root falls back to an owned peer alias."""
    import errno

    context = control_mode()
    original_link = os.link
    attempted: list[pathlib.Path] = []

    def link(
        source: StrPath,
        target: StrPath,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
        follow_symlinks: bool = True,
    ) -> None:
        attempted.append(pathlib.Path(target))
        if len(attempted) == 1:
            raise OSError(errno.EXDEV, "cross-device link")
        original_link(
            source,
            target,
            src_dir_fd=src_dir_fd,
            dst_dir_fd=dst_dir_fd,
            follow_symlinks=follow_symlinks,
        )

    monkeypatch.setattr(os, "link", link)
    with context:
        assert len(attempted) == 2
        alias = attempted[-1]
        assert alias.is_socket()
        assert context.client_name
    assert all(not item.exists() and not item.parent.exists() for item in attempted)
    assert context._proc.poll() is not None
