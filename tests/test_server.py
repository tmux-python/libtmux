"""Test for libtmux Server object."""

from __future__ import annotations

import concurrent.futures
import contextlib
import dataclasses
import functools
import logging
import os
import pathlib
import shlex
import shutil
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import types
import typing as t
import warnings

import pytest

from libtmux import exc
from libtmux._compat import _UNSET, _UnsetType
from libtmux._internal.control_mode import ControlMode
from libtmux._internal.env import SOCKET_PATH_MAX_BYTES, resolve_socket_path
from libtmux._internal.support.capabilities import capability_since
from libtmux.common import escape_trailing_separator, get_client_version, tmux_cmd
from libtmux.constants import Forward, PaneDirection
from libtmux.formats import Format
from libtmux.pane import Pane
from libtmux.server import Server
from libtmux.test.retry import retry_until
from libtmux.window import Window
from tests.terminal import attached_terminal, raw_pane

if t.TYPE_CHECKING:
    from libtmux._internal.types import StrPath
    from libtmux.common import CmdArg
    from libtmux.pytest_plugin import ServerFactory
    from libtmux.session import Session

logger = logging.getLogger(__name__)


def test_has_session(server: Server, session: Session) -> None:
    """Server.has_session() returns True if session exists."""
    session_name = session.session_name
    assert session_name is not None
    assert server.has_session(session_name)
    assert not server.has_session("asdf2314324321")


def test_has_session_strict_exact_name(server: Server) -> None:
    """A prefix match alone does not establish that the requested name exists."""
    server.new_session("worker-live", window_command="/bin/cat")

    assert server.has_session("worker", exact=False)
    assert server.has_session_strict("worker") is False
    assert server.has_session_strict("worker-live") is True


@pytest.mark.parametrize("name", ["invalid\0name", "\ud800"])
def test_has_session_strict_rejects_unusable_names(server: Server, name: str) -> None:
    """A name that cannot reach tmux raises a session-name error."""
    with pytest.raises(exc.BadSessionName):
        server.has_session_strict(name)


def test_has_session_strict_sqlite_registry_retains_uncertain_and_deletes_misses(
    server: Server,
    tmp_path: pathlib.Path,
) -> None:
    """Uncertain lookups retain all 60 SQLite rows; confirmed misses remove 30."""
    live_names = [f"job-live-{index:02d}" for index in range(30)]
    gone_names = [f"job-gone-{index:02d}" for index in range(30)]
    for name in live_names:
        server.new_session(name, window_command="/bin/cat")

    db_path = tmp_path / "sessions.sqlite3"
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE sessions (name TEXT PRIMARY KEY)")
        conn.executemany(
            "INSERT INTO sessions (name) VALUES (?)",
            [(name,) for name in [*live_names, *gone_names]],
        )

    malformed = tmp_path / "malformed-tmux"
    malformed.write_text("#!/bin/sh\nprintf 'unexpected\\n'\n", encoding="utf-8")
    malformed.chmod(0o700)

    def sweep(target: Server) -> None:
        with sqlite3.connect(db_path) as conn:
            names = [
                row[0]
                for row in conn.execute("SELECT name FROM sessions ORDER BY name")
            ]
            for name in names:
                try:
                    exists = target.has_session_strict(name)
                except (exc.LibTmuxException, OSError):
                    continue
                if not exists:
                    conn.execute("DELETE FROM sessions WHERE name = ?", (name,))

    sweep(Server(socket_path=tmp_path / "missing.sock"))
    sweep(Server(socket_path=tmp_path / "malformed.sock", tmux_bin=str(malformed)))
    with sqlite3.connect(db_path) as conn:
        retained = [
            row[0] for row in conn.execute("SELECT name FROM sessions ORDER BY name")
        ]
    assert len(retained) == 60

    sweep(server)
    with sqlite3.connect(db_path) as conn:
        surviving = [
            row[0] for row in conn.execute("SELECT name FROM sessions ORDER BY name")
        ]
    assert surviving == live_names


def test_has_session_strict_uses_original_cmd_signature(
    server: Server, session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An existing command override still owns lookup dispatch."""
    real_cmd = server.cmd
    calls: list[tuple[type[str], str]] = []

    def record(command: str, *args: StrPath | int) -> tmux_cmd:
        calls.append((type(command), command))
        return real_cmd(command, *args)

    assert session.session_name is not None
    monkeypatch.setattr(server, "cmd", record)
    assert server.has_session_strict(session.session_name) is True
    assert calls == [(str, "display-message")]


def test_has_session_strict_rejects_text_only_override(
    server: Server, session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An override's normalized output cannot establish session absence."""
    real_cmd = server.cmd

    def text_only(command: str, *args: StrPath | int) -> tmux_cmd:
        result = real_cmd(command, *args)
        return t.cast(
            "tmux_cmd",
            types.SimpleNamespace(
                cmd=result.cmd,
                returncode=result.returncode,
                stdout=result.stdout,
                stderr=result.stderr,
            ),
        )

    monkeypatch.setattr(server, "cmd", text_only)
    with pytest.raises(
        exc.TmuxSessionLookupError, match="raw session lookup output"
    ) as err:
        server.has_session_strict("missing")
    assert err.value.returncode == 0
    assert err.value.stdout == ("0|end",)


def test_has_session_strict_treats_ids_as_names(
    server: Server, session: Session
) -> None:
    """A live ID matches only when a session also has that literal name."""
    session_id = session.session_id
    assert session_id is not None
    assert server.has_session(session_id)
    assert server.has_session_strict(session_id) is False

    created = server.cmd("new-session", "-d", "-s", session_id, "/bin/cat")
    assert created.returncode == 0, created.stderr
    assert server.has_session_strict(session_id) is True


def test_has_session_strict_treats_format_text_as_literal(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Match stored names with format metacharacters even in the C locale."""
    server = session.server
    name = "café##[red],%Y}#{session_name};"
    # An option supplies the name as data to new-session's format expansion.
    option = server.cmd(
        "set-option",
        "-g",
        "@literal-name",
        escape_trailing_separator(name),
    )
    assert option.returncode == 0, option.stderr
    created = server.cmd(
        "-u",
        "new-session",
        "-d",
        "-P",
        "-F",
        "#{session_name}",
        "-s",
        "#{@literal-name}",
        "/bin/cat",
    )
    assert created.stdout == [name], created.stderr

    monkeypatch.setenv("LC_ALL", "C")
    assert server.has_session_strict(name) is True
    assert server.has_session_strict(name[:-1]) is False


def test_has_session_strict_accepts_long_name_with_percent_signs(
    server: Server,
) -> None:
    """Look up a valid name whose naive quoting exceeds tmux's command limit."""
    name = "%" * 3072
    session = server.new_session(session_name=Format(name), window_command="/bin/cat")
    assert session.session_name == name

    assert server.has_session_strict(name) is True
    assert server.has_session_strict(name[:-1]) is False


def test_has_session_strict_treats_delimiters_as_literal(session: Session) -> None:
    """Look up stored names even when they contain target separators."""
    server = session.server
    name = "worker:0.1"
    created = server.cmd(
        "new-session",
        "-d",
        "-P",
        "-F",
        "#{session_name}",
        "-s",
        name,
        "/bin/cat",
    )
    if created.returncode != 0:
        assert created.stderr[0].startswith("invalid session name:")
        assert server.has_session_strict(name) is False
        return
    (stored_name,) = created.stdout

    assert server.has_session_strict(stored_name) is True
    missing_name = name if name != stored_name else "worker:0.2"
    assert server.has_session_strict(missing_name) is False


@pytest.mark.skipif(
    sys.platform != "linux", reason="requires ASCII filesystem encoding"
)
def test_has_session_strict_accepts_unicode_from_ascii_python(server: Server) -> None:
    """Encode a Unicode session name for tmux independently of Python's locale."""
    name = "café-界"
    created = server.cmd("-u", "new-session", "-d", "-s", name, "/bin/cat")
    assert created.returncode == 0, created.stderr
    assert server.socket_name is not None

    script = (
        "import os\n"
        "import sys\n"
        "from libtmux import Server\n"
        "assert sys.getfilesystemencoding() == 'ascii'\n"
        "server = Server(socket_name=sys.argv[1])\n"
        f"assert server.has_session_strict({name!a})\n"
        f"assert server.has_session_strict(os.fsdecode({name!a}.encode()))\n"
    )
    result = subprocess.run(
        [sys.executable, "-X", "utf8=0", "-c", script, server.socket_name],
        env={**os.environ, "LC_ALL": "C", "PYTHONCOERCECLOCALE": "0"},
        capture_output=True,
        check=False,
        timeout=1,
    )
    assert result.returncode == 0, result.stderr.decode("utf-8")


def test_has_session_strict_reachable_empty_server(server: Server) -> None:
    """An answering server with zero sessions can confirm absence."""
    worker = server.new_session("worker", window_command="/bin/cat")
    assert server.cmd("set-option", "-s", "exit-empty", "off").returncode == 0
    worker.kill()

    assert server.has_session_strict("worker") is False
    assert server.has_session_strict("") is False


@pytest.mark.skipif(os.geteuid() == 0, reason="root can connect to a mode-000 socket")
def test_has_session_strict_permission_denied(
    server: Server,
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A denied native lookup raises and the existing session survives."""
    assert server.socket_name is not None
    assert session.session_name is not None
    socket_path = resolve_socket_path(server.socket_name)
    mode = stat.S_IMODE(socket_path.stat().st_mode)
    monkeypatch.setenv("LC_ALL", "C")

    socket_path.chmod(0)
    try:
        with pytest.raises(
            exc.TmuxSessionLookupError, match="Permission denied"
        ) as err:
            server.has_session_strict(session.session_name)
        assert err.value.returncode == 1
        assert any("Permission denied" in line for line in err.value.stderr)
        assert f"-L{server.socket_name}" in err.value.argv
    finally:
        socket_path.chmod(mode)

    assert (
        session.session_id
        in server.cmd(
            "list-sessions",
            "-F",
            "#{session_id}",
        ).stdout
    )
    assert server.has_session_strict(session.session_name) is True


def test_has_session_strict_live_unlinked_socket(
    server: Server, session: Session
) -> None:
    """Losing the socket pathname leaves the lookup uncertain."""
    assert server.socket_name is not None
    assert session.session_name is not None
    socket_path = resolve_socket_path(server.socket_name)
    alternate = socket_path.with_name(f"{socket_path.name}.alternate")
    socket_path.rename(alternate)
    try:
        assert server.has_session(session.session_name) is False
        with pytest.raises(exc.TmuxSessionLookupError) as err:
            server.has_session_strict(session.session_name)
        assert err.value.returncode == 1
        assert err.value.stderr
        assert Server(socket_path=alternate).has_session_strict(session.session_name)
    finally:
        alternate.rename(socket_path)


@pytest.mark.parametrize(
    ("body", "exit_code", "stdout", "stderr"),
    [
        ("exit 0", 0, (), ()),
        ("printf 'yes\\n'", 0, ("yes",), ()),
        ("printf '1\\n0\\n'", 0, ("1", "0"), ()),
        (
            "printf '0\\n'; printf 'unexpected diagnostic\\n' >&2",
            0,
            ("0",),
            ("unexpected diagnostic",),
        ),
        ("printf '0\\n'; exit 1", 1, ("0",), ()),
        ("printf '0'", 0, ("0",), ()),
        ("printf '0\\n\\n'", 0, ("0",), ()),
        ("printf '0\\r'", 0, ("0",), ()),
        ("printf '0\\r\\n'", 0, ("0",), ()),
        ("printf '0\\n'; printf '\\n' >&2", 0, ("0",), ()),
        ("printf '0|\\n'", 0, ("0|",), ()),
    ],
    ids=[
        "empty",
        "unexpected",
        "multiple-results",
        "stderr",
        "nonzero",
        "missing-line-ending",
        "extra-line-ending",
        "carriage-return",
        "crlf",
        "blank-stderr",
        "cut-reply",
    ],
)
@pytest.mark.usefixtures("supported_test_client")
def test_has_session_strict_rejects_invalid_reply(
    tmp_path: pathlib.Path,
    body: str,
    exit_code: int,
    stdout: tuple[str, ...],
    stderr: tuple[str, ...],
) -> None:
    """A process fixture emits replies a successful lookup cannot produce."""
    executable = tmp_path / "tmux"
    executable.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    executable.chmod(0o700)
    server = Server(socket_path=tmp_path / "sock", tmux_bin=str(executable))

    legacy_result = server.cmd("list-sessions")
    assert legacy_result.stdout == list(stdout)
    assert legacy_result.stderr == list(stderr)

    with pytest.raises(exc.TmuxSessionLookupError) as err:
        server.has_session_strict("worker")
    assert err.value.returncode == exit_code
    assert err.value.stdout == stdout
    assert err.value.stderr == stderr


def test_has_session_strict_timeout(tmp_path: pathlib.Path) -> None:
    """A listening socket that withholds a tmux reply hits the configured deadline."""
    socket_path = tmp_path / "sock"
    with socket.socket(socket.AF_UNIX) as silent:
        silent.bind(str(socket_path))
        silent.listen()
        server = Server(socket_path=socket_path, timeout=0.05)
        with pytest.raises(exc.TmuxCommandTimeout) as err:
            server.has_session_strict("worker")

    assert err.value.timeout == 0.05


def test_socket_name(server: Server) -> None:
    """``-L`` socket_name.

    ``-L`` socket_name  file name of socket. which will be stored in
            env TMUX_TMPDIR or /tmp if unset.)

    """
    myserver = Server(socket_name="test")

    assert myserver.socket_name == "test"


def test_socket_path(server: Server) -> None:
    """``-S`` socket_path  (alternative path for server socket)."""
    myserver = Server(socket_path="test")

    assert myserver.socket_path == "test"


def test_socket_path_not_derived_from_socket_name() -> None:
    """A named socket leaves ``socket_path`` unset.

    tmux resolves a ``-L`` name against its own socket directory, so libtmux
    has no reason to guess the path. Anything that needs the real path asks
    tmux for it (``#{socket_path}``).
    """
    myserver = Server(socket_name="libtmux_test_named_socket")

    assert myserver.socket_name == "libtmux_test_named_socket"
    assert myserver.socket_path is None


def test_repr_socket_path_honors_tmux_tmpdir(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """A default ``Server()`` reprs the socket tmux resolves, not ``/tmp``.

    Regression for #723: the repr hard-coded ``/tmp/tmux-<euid>/default``, so
    under any ``$TMUX_TMPDIR`` it named a socket the object was not using.
    """
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setenv("TMUX_TMPDIR", str(tmp_path))

    myserver = Server()

    socket_path = tmp_path / f"tmux-{os.geteuid()}" / "default"
    assert repr(myserver) == f"Server(socket_path={socket_path})"


def test_repr_socket_path_resolves_a_symlinked_tmpdir(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """A symlinked ``$TMUX_TMPDIR`` reprs the path tmux reports, not the link.

    tmux resolves the socket directory before binding, so the link's own
    length is not what a socket has to fit in. Reporting the unresolved path
    would name a socket tmux never creates.
    """
    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "link"
    link.symlink_to(target)
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setenv("TMUX_TMPDIR", str(link))

    myserver = Server()

    socket_path = target.resolve() / f"tmux-{os.geteuid()}" / "default"
    assert repr(myserver) == f"Server(socket_path={socket_path})"


def test_repr_socket_name(monkeypatch: pytest.MonkeyPatch) -> None:
    """A named socket reprs its name, whatever ``$TMUX_TMPDIR`` says."""
    monkeypatch.setenv("TMUX_TMPDIR", "/nonexistent-tmux-tmpdir")

    myserver = Server(socket_name="libtmux_test_repr")

    assert repr(myserver) == "Server(socket_name=libtmux_test_repr)"


def _af_unix_path_fits(length: int) -> bool:
    """Return True if a *length*-byte path fits in a UNIX socket address.

    CPython measures ``sun_path`` itself and refuses an oversized path before
    any syscall, so this asks the live platform for its limit without creating a
    socket file. A path that fits fails for an ordinary reason instead --
    nothing is listening at it.
    """
    sock = socket.socket(socket.AF_UNIX)
    try:
        sock.connect("/" + "x" * (length - 1))
    except OSError as e:
        return "too long" not in str(e)
    finally:
        sock.close()
    return True


def test_socket_path_max_bytes_matches_platform() -> None:
    """The compiled-in limit is the one this platform actually enforces.

    ``sun_path``'s size is not exposed by the stdlib, so libtmux spells it out
    per platform. This keeps that number honest by probing.
    """
    assert _af_unix_path_fits(SOCKET_PATH_MAX_BYTES)
    assert not _af_unix_path_fits(SOCKET_PATH_MAX_BYTES + 1)


def test_socket_path_too_long_raises_at_construction() -> None:
    """An explicit ``socket_path`` is measurable the moment it is passed.

    Regression for #725: without the measurement the overrun surfaced as a
    passed-through ``File name too long`` without the byte count.

    This is the one socket libtmux hands to tmux unchanged, as ``-S<path>``,
    so its length cannot be revised by anything that happens later. A name or
    a bare server resolves against an environment tmux re-reads at exec, which
    is why those are measured at dispatch instead.
    """
    socket_path = f"/tmp/{'d' * 200}/sock"

    with pytest.raises(exc.SocketPathTooLong) as excinfo:
        Server(socket_path=socket_path)

    assert excinfo.value.length == len(socket_path)
    assert excinfo.value.limit == SOCKET_PATH_MAX_BYTES
    assert excinfo.value.over == len(socket_path) - SOCKET_PATH_MAX_BYTES
    assert excinfo.value.socket_name is None
    assert excinfo.value.env_var is None


def test_socket_path_at_limit_is_accepted() -> None:
    """A path that exactly fills the limit is usable, so it is dispatched."""
    socket_path = "/tmp/" + "d" * (SOCKET_PATH_MAX_BYTES - len("/tmp/"))
    assert len(socket_path) == SOCKET_PATH_MAX_BYTES

    myserver = Server(socket_path=socket_path)

    assert myserver.socket_path == socket_path
    assert myserver._socket_args() == [f"-S{socket_path}"]


def test_socket_name_too_long_via_tmux_tmpdir(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A short name resolving under a long ``$TMUX_TMPDIR`` overruns too.

    Regression for #725. This is the case that bites: the length is inherited
    from the environment, so the caller never saw the path that failed -- hence
    the resolved path and the name are both reported.
    """
    _unbindable_tmux_tmpdir(tmp_path, monkeypatch)
    myserver = Server(socket_name="dev")

    with pytest.raises(exc.SocketPathTooLong) as excinfo:
        myserver.cmd("list-sessions")

    assert excinfo.value.socket_name == "dev"
    assert str(excinfo.value.socket_path).endswith(f"/tmux-{os.geteuid()}/dev")


def test_socket_name_factory_too_long_via_tmux_tmpdir(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A factory-generated name resolves under ``$TMUX_TMPDIR`` like any other.

    The factory runs in ``__init__``, so its name is on the object well before
    dispatch -- the measurement still happens at dispatch, against the name the
    factory produced.
    """
    _unbindable_tmux_tmpdir(tmp_path, monkeypatch)
    myserver = Server(socket_name_factory=lambda: "factory_made")

    assert myserver.socket_name == "factory_made"
    assert not myserver.is_alive()

    with pytest.raises(exc.SocketPathTooLong) as excinfo:
        myserver.cmd("list-sessions")

    assert excinfo.value.socket_name == "factory_made"


def test_socket_path_measured_at_dispatch_not_construction(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``$TMUX_TMPDIR`` is read when tmux would read it, not before.

    The tmux binary resolves its socket directory at exec time, so a server
    built under a short ``$TMUX_TMPDIR`` and used under a long one is measured
    against the long one -- and the reverse recovers without rebuilding the
    object.
    """
    myserver = Server(socket_name="dev")
    assert myserver._socket_args() == ["-Ldev"]

    _unbindable_tmux_tmpdir(tmp_path, monkeypatch)
    with pytest.raises(exc.SocketPathTooLong):
        myserver._socket_args()

    monkeypatch.delenv("TMUX_TMPDIR")
    assert myserver._socket_args() == ["-Ldev"]


def test_long_symlinked_tmpdir_is_measured_after_resolving(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """A long ``$TMUX_TMPDIR`` symlink to a short directory is accepted.

    tmux resolves the socket directory before binding, so the link's own
    length is not what has to fit. Measuring the unresolved path would refuse
    a server tmux runs happily.
    """
    target = tmp_path / "t"
    target.mkdir()
    link = tmp_path / ("s" * 120)
    link.symlink_to(target)
    monkeypatch.setenv("TMUX_TMPDIR", str(link))

    assert len(os.fsencode(str(link))) > SOCKET_PATH_MAX_BYTES

    myserver = Server(socket_name="dev")

    assert myserver._socket_args() == ["-Ldev"]


def _unbindable_tmux_tmpdir(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> pathlib.Path:
    """Point ``$TMUX_TMPDIR`` at a real directory too deep to hold a socket.

    The directory has to exist: tmux falls back to ``/tmp`` when it cannot
    create ``$TMUX_TMPDIR/tmux-<uid>``, and would then reach a real server
    instead of failing. ``$TMUX`` is cleared because a bare tmux client
    prefers it over ``$TMUX_TMPDIR``, so a suite run from inside a pane would
    otherwise be measuring a socket nothing here chose.
    """
    tmpdir = tmp_path / ("d" * 120)
    tmpdir.mkdir()
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setenv("TMUX_TMPDIR", str(tmpdir))
    return tmpdir


def test_default_socket_too_long_via_tmux_tmpdir(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bare ``Server()`` inherits its whole path, so it is measured as well.

    The constructor still succeeds and :meth:`Server.is_alive` still answers:
    a server at an address the kernel cannot hold is not alive.
    """
    _unbindable_tmux_tmpdir(tmp_path, monkeypatch)

    myserver = Server()

    assert not myserver.is_alive()

    with pytest.raises(exc.SocketPathTooLong) as excinfo:
        myserver.cmd("list-sessions")

    assert excinfo.value.socket_name is None
    assert str(excinfo.value.socket_path).endswith("/default")
    assert excinfo.value.env_var == "TMUX_TMPDIR"


def test_unusable_tmux_tmpdir_falls_back_to_tmp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ``$TMUX_TMPDIR`` tmux cannot use is not the path that gets measured.

    tmux takes the first of ``$TMUX_TMPDIR`` and ``/tmp`` that resolves, so a
    directory that does not exist never holds the socket however long its name
    is. Measuring it anyway would refuse a server tmux reaches without
    difficulty: :meth:`Server.is_alive` would report a live daemon dead and the
    first command would raise.
    """
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setenv("TMUX_TMPDIR", f"/nonexistent-{'d' * 200}")

    assert resolve_socket_path("dev") == pathlib.Path(
        f"/tmp/tmux-{os.geteuid()}/dev",
    )

    myserver = Server(socket_name="dev")

    assert myserver._socket_args() == ["-Ldev"]


def test_from_env_inside_a_pane_ignores_tmux_tmpdir_while_bare_uses_it(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    session: Session,
) -> None:
    """``Server.from_env()`` uses ``$TMUX``; bare ``Server()`` uses ``$TMUX_TMPDIR``.

    The patched environment is scoped to the assertions rather than the test so
    the ``server`` fixture's finalizer still sees the original socket directory.
    """
    socket_path = session.server.cmd(
        "display-message",
        "-p",
        "#{socket_path}",
    ).stdout[0]
    deep = tmp_path / ("d" * 120)
    deep.mkdir()

    with monkeypatch.context() as m:
        m.setenv("TMUX_TMPDIR", str(deep))
        m.setenv("TMUX", f"{socket_path},{os.getpid()},0")

        enclosing = Server.from_env()
        assert enclosing._socket_args() == [f"-S{socket_path}"]
        assert enclosing.is_alive()

        bare = Server()
        assert not bare.is_alive()
        with pytest.raises(exc.SocketPathTooLong) as excinfo:
            bare.cmd("list-sessions")
        assert excinfo.value.env_var == "TMUX_TMPDIR"


def test_socket_args_covers_every_tmux_spawn(
    monkeypatch: pytest.MonkeyPatch,
    session: Session,
) -> None:
    """Every code path that spawns tmux builds its socket flags in one place.

    The measurement is only as total as the argv construction it rides on, so
    this pins the audit: each spawn site is exercised against a live server and
    asserted to have gone through :meth:`Server._socket_args`.
    """
    server = session.server
    calls: list[list[str]] = []
    real = Server._socket_args

    def spy(
        self: Server,
        env: t.Mapping[str, str] | None = None,
    ) -> list[str]:
        args = real(self, env)
        calls.append(args)
        return args

    monkeypatch.setattr(Server, "_socket_args", spy)

    server.cmd("list-sessions")
    assert calls, "Server.cmd did not build socket flags via _socket_args"

    calls.clear()
    server.raise_if_dead()
    assert calls, "Server.raise_if_dead did not build socket flags via _socket_args"

    calls.clear()
    assert server.sessions
    assert calls, "neo.fetch_objs did not build socket flags via _socket_args"

    calls.clear()
    with ControlMode(server=server, session=session) as ctl:
        assert ctl.client_name != ""
    assert calls, "ControlMode did not build socket flags via _socket_args"


@pytest.mark.parametrize("socket_name", [None, "named"], ids=["default", "named"])
def test_new_session_replacement_keeps_socket_root(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    socket_name: str | None,
) -> None:
    """A change to TMUX_TMPDIR during lookup cannot redirect the replacement."""
    first_root = tmp_path / "first"
    second_root = tmp_path / "second"
    first_root.mkdir()
    second_root.mkdir()
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("TMUX_PANE", raising=False)
    monkeypatch.setenv("TMUX_TMPDIR", str(first_root))
    first_path = resolve_socket_path(socket_name, {"TMUX_TMPDIR": str(first_root)})
    second_path = resolve_socket_path(socket_name, {"TMUX_TMPDIR": str(second_root)})
    first_path.parent.mkdir(mode=0o700)
    second_path.parent.mkdir(mode=0o700)
    first = Server(socket_path=first_path, config_file=os.devnull)
    second = Server(socket_path=second_path, config_file=os.devnull)
    server = Server(socket_name=socket_name, config_file=os.devnull)
    has_session = Server.has_session

    def change_root_after_lookup(
        self: Server,
        target_session: str,
        exact: bool = True,
    ) -> bool:
        found = has_session(self, target_session, exact)
        if self is server:
            monkeypatch.setenv("TMUX_TMPDIR", str(second_root))
        return found

    try:
        original = first.new_session("replace")
        other = second.new_session("replace")
        first.new_session("first-anchor")
        second.new_session("second-anchor")
        monkeypatch.setattr(Server, "has_session", change_root_after_lookup)

        replacement = server.new_session("replace", kill_session=True)

        first_now = first.sessions.get(session_name="replace")
        second_now = second.sessions.get(session_name="replace")
        assert first_now is not None and second_now is not None
        assert first_now.session_id != original.session_id
        assert first_now.session_id == replacement.session_id
        assert second_now.session_id == other.session_id
        assert os.environ["TMUX_TMPDIR"] == str(second_root)
        assert server.cmd("display-message", "-p", "#{socket_path}").stdout == [
            str(second_path),
        ]
    finally:
        first.cmd("kill-server")
        second.cmd("kill-server")


@pytest.mark.parametrize("socket_name", [None, "named"], ids=["default", "named"])
@pytest.mark.parametrize(
    "root_change",
    [
        "after-return",
        "during-create",
        "retarget-link",
        "retarget-relative-link",
    ],
)
def test_new_session_keeps_its_socket_for_follow_up_reads(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    socket_name: str | None,
    root_change: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A retained session and its children keep the daemon that allocated their IDs."""
    first_root = tmp_path / "first"
    second_root = tmp_path / "second"
    first_root.mkdir()
    second_root.mkdir()
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("TMUX_PANE", raising=False)
    alias = tmp_path / "socket-root"
    alias.symlink_to(first_root, target_is_directory=True)
    root = first_root
    if root_change == "retarget-link":
        root = alias
    elif root_change == "retarget-relative-link":
        from tests.tmux_client import client_gte

        if client_gte("3.9"):
            pytest.skip("tmux 3.9 rejects relative socket roots")
        monkeypatch.chdir(tmp_path)
        root = pathlib.Path(alias.name)
    monkeypatch.setenv("TMUX_TMPDIR", str(root))
    first_path = resolve_socket_path(socket_name, {"TMUX_TMPDIR": str(first_root)})
    second_path = resolve_socket_path(socket_name, {"TMUX_TMPDIR": str(second_root)})
    first_path.parent.mkdir(mode=0o700)
    second_path.parent.mkdir(mode=0o700)
    tmux_bin = shutil.which("tmux")
    first = Server(socket_path=first_path, config_file=os.devnull, tmux_bin=tmux_bin)
    second = Server(socket_path=second_path, config_file=os.devnull, tmux_bin=tmux_bin)

    class ObservedServer(Server):
        def __init__(self) -> None:
            self.last_command: str | None = None
            super().__init__(
                socket_name=socket_name,
                config_file=os.devnull,
                colors=256,
                tmux_bin=tmux_bin,
                timeout=0.75,
                kill_on_exit=True,
            )

        def has_session(self, target_session: str, exact: bool = True) -> bool:
            result = super().has_session(target_session, exact)
            if root_change == "during-create":
                monkeypatch.setenv("TMUX_TMPDIR", str(second_root))
            elif root_change in ("retarget-link", "retarget-relative-link"):
                alias.unlink()
                alias.symlink_to(second_root, target_is_directory=True)
            return result

    def observed_cmd(
        self: ObservedServer,
        cmd: str,
        *args: CmdArg,
        target: str | int | None = None,
        timeout: float | _UnsetType | None = _UNSET,
    ) -> tmux_cmd:
        self.last_command = cmd
        return Server.cmd(self, cmd, *args, target=target, timeout=timeout)

    monkeypatch.setattr(ObservedServer, "cmd", observed_cmd)
    origin = ObservedServer()
    command = "exec /bin/cat"
    try:
        first.new_session("first-seed", window_command=command)
        second.new_session("second-seed", window_command=command)
        bystander = second.new_session(
            "bystander",
            window_name="other",
            window_command=command,
        )
        with caplog.at_level(logging.DEBUG, logger="libtmux.common"):
            worker = origin.new_session(
                "created",
                window_name="bound",
                window_command=command,
            )

        dispatched = [
            getattr(record, "tmux_subcommand", None)
            for record in caplog.records
            if record.name == "libtmux.common"
            and record.msg == "tmux command dispatched"
            and getattr(record, "tmux_subcommand", None) is not None
        ]
        assert dispatched == ["has-session", "new-session"]
        assert worker.session_id == bystander.session_id == "$1"
        monkeypatch.setenv("TMUX_TMPDIR", str(second_root))
        query = ("display-message", "-p", "#{session_name}:#{window_name}")
        assert first.cmd(*query, target="$1").stdout == ["created:bound"]
        assert second.cmd(*query, target="$1").stdout == ["bystander:other"]
        assert origin.cmd(*query, target="$1").stdout == ["bystander:other"]
        origin.last_command = None
        assert worker.cmd(*query).stdout == ["created:bound"]
        assert origin.last_command == "display-message"
        assert origin.cmd(*query, target="$1").stdout == ["bystander:other"]

        worker.refresh()
        assert worker.session_name == "created"
        window = worker.active_window
        assert window.window_name == "bound"
        pane = window.active_pane
        assert pane is not None
        assert pane.cmd(*query).stdout == ["created:bound"]
        assert worker.server.config_file == origin.config_file
        assert worker.server.tmux_bin == origin.tmux_bin
        assert worker.server.timeout == origin.timeout
        assert worker.server.colors == origin.colors
        origin.timeout = 0.5
        assert worker.server.timeout == 0.5
        assert not worker.server.kill_on_exit
        with worker.server:
            assert worker.server.is_alive()
        assert first.is_alive() and second.is_alive()
    finally:
        first.kill()
        second.kill()


def test_new_session_failed_create_preserves_existing_sessions_and_servers(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Failed session creation leaves existing sessions and unstarted servers intact."""
    first_root = tmp_path / "first"
    second_root = tmp_path / "second"
    first_root.mkdir()
    second_root.mkdir()
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("TMUX_PANE", raising=False)
    monkeypatch.setenv("TMUX_TMPDIR", str(first_root))
    first_path = resolve_socket_path("guarded", {"TMUX_TMPDIR": str(first_root)})
    second_path = resolve_socket_path("guarded", {"TMUX_TMPDIR": str(second_root)})
    first_path.parent.mkdir(mode=0o700)
    second_path.parent.mkdir(mode=0o700)
    first = Server(socket_path=first_path, config_file=os.devnull)
    second = Server(socket_path=second_path, config_file=os.devnull)
    command = "exec /bin/cat"
    try:
        keep = first.new_session("keep", window_command=command)
        bystander = second.new_session("keep", window_command=command)
        borrowed = Server(socket_name="guarded", config_file=os.devnull)
        with pytest.raises(exc.TmuxSessionExists):
            borrowed.new_session("keep", kill_session=False, window_command=command)
        with borrowed, pytest.raises(exc.LibTmuxException, match="width"):
            borrowed.new_session("bad-width", x=-1)
        assert [s.session_id for s in first.sessions] == [keep.session_id]
        assert [s.session_id for s in second.sessions] == [bystander.session_id]

        unstarted = Server(
            socket_name="never-started",
            config_file=os.devnull,
            kill_on_exit=True,
        )
        with pytest.raises(exc.LibTmuxException, match="width"), unstarted:
            unstarted.new_session("bad-width", x=-1)
        assert not unstarted.is_alive()
    finally:
        first.kill()
        second.kill()


def test_new_session_keeps_initial_native_socket_root_fallback(
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If a missing root becomes available after lookup, keep the fallback daemon."""
    from libtmux.test.random import namer
    from tests.tmux_client import client_gte

    if client_gte("3.9"):
        pytest.skip("tmux 3.9 rejects unresolved socket roots")

    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("TMUX_TMPDIR", raising=False)
    name = f"libtmux_fallback_{next(namer)}"
    fallback = Server(socket_name=name, config_file=os.devnull)
    # Keep the native socket address short under pytest-xdist worker directories.
    root = tmp_path_factory.mktemp("sock")
    alternate_root = root / "other"
    alternate_root.mkdir()
    alternate_path = resolve_socket_path(name, {"TMUX_TMPDIR": str(alternate_root)})
    alternate_path.parent.mkdir(mode=0o700)
    alternate = Server(socket_path=alternate_path, config_file=os.devnull)
    missing_root = root / "missing"

    class ChangingServer(Server):
        def has_session(self, target_session: str, exact: bool = True) -> bool:
            found = super().has_session(target_session, exact)
            missing_root.symlink_to(alternate_root, target_is_directory=True)
            return found

    command = "exec /bin/cat"
    seed = fallback.new_session("fallback", window_command=command)
    try:
        alternate.new_session("other", window_command=command)
        bystander = alternate.new_session("bystander", window_command=command)
        monkeypatch.setenv("TMUX_TMPDIR", str(missing_root))
        origin = ChangingServer(socket_name=name, config_file=os.devnull)
        created = origin.new_session("created", window_command=command)

        assert created.session_id == bystander.session_id == "$1"
        fmt = ("display-message", "-p", "#{session_name}")
        assert seed.server.cmd(*fmt, target="$1").stdout == ["created"]
        assert alternate.cmd(*fmt, target="$1").stdout == ["bystander"]
        assert created.cmd(*fmt).stdout == ["created"]
    finally:
        seed.server.kill()
        alternate.kill()


@pytest.mark.parametrize("invalid_root", ["relative", "missing", "dotdot"])
def test_new_session_preserves_native_socket_directory_refusal(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    invalid_root: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Reject the same invalid socket root as the native client before mutation."""
    from tests.tmux_client import client_gte

    if not client_gte("3.9"):
        pytest.skip("older releases accept relative roots or use the default directory")

    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "relative").mkdir()
    if invalid_root == "relative":
        tmux_tmpdir = "relative"
    elif invalid_root == "dotdot":
        tmux_tmpdir = str(tmp_path / "relative" / "..")
    else:
        tmux_tmpdir = str(tmp_path / "missing")
    monkeypatch.setenv("TMUX_TMPDIR", tmux_tmpdir)
    origin = Server(socket_name="refused", config_file=os.devnull)
    tmux_bin = shutil.which("tmux")
    assert tmux_bin is not None
    native = subprocess.run(
        [tmux_bin, "-L", "refused", "-f", os.devnull, "list-sessions"],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert native.returncode != 0
    native_err = native.stderr.splitlines()[0]
    assert "socket directory" in native_err

    with (
        caplog.at_level(logging.DEBUG, logger="libtmux.common"),
        pytest.raises(exc.LibTmuxException) as caught,
    ):
        origin.new_session("refused")
    assert str(caught.value) == f"new-session: {native_err}"
    assert all(
        getattr(record, "tmux_subcommand", None) != "new-session"
        for record in caplog.records
    )


def test_new_session_preserves_native_slash_prefixed_socket_label(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Count every slash in the native socket path byte budget."""
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setenv("TMUX_TMPDIR", str(tmp_path))
    directory = tmp_path.resolve() / f"tmux-{os.geteuid()}"
    length = SOCKET_PATH_MAX_BYTES - len(os.fsencode(directory)) - 2
    label = "/" + ("s" * length)
    expected = f"{directory}/{label}"
    assert len(os.fsencode(expected)) == SOCKET_PATH_MAX_BYTES

    server = Server(socket_name=label, config_file=os.devnull)
    try:
        session = server.new_session("worker", window_command="exec /bin/cat")
        native = server.cmd("display-message", "-p", "#{socket_path}")
        assert native.returncode == 0 and native.stdout == [expected]
        assert session.server.socket_path == expected
        assert session.cmd("display-message", "-p", "#{session_name}").stdout == [
            "worker",
        ]
        oversized = Server(socket_name=label + "s", config_file=os.devnull)
        with pytest.raises(exc.SocketPathTooLong) as caught:
            oversized.new_session("too-long", window_command="exec /bin/cat")
        assert caught.value.length == SOCKET_PATH_MAX_BYTES + 1
    finally:
        server.kill()


def test_socket_path_too_long_raises_on_raise_if_dead(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``raise_if_dead`` is the loud primitive, so it reports the overrun.

    It builds its own argv and spawns tmux directly rather than going through
    :meth:`Server.cmd`, which is exactly how a dispatch-time check goes stale.
    An inherited path is the case that reaches it: an explicit ``socket_path``
    is refused at construction, so there is no object left to ask.
    """
    _unbindable_tmux_tmpdir(tmp_path, monkeypatch)
    myserver = Server()

    with pytest.raises(exc.SocketPathTooLong):
        myserver.raise_if_dead()


def test_config(server: Server) -> None:
    """``-f`` file for tmux(1) configuration."""
    myserver = Server(config_file="test")
    assert myserver.config_file == "test"


def test_256_colors(server: Server) -> None:
    """Assert Server respects ``colors=256``."""
    myserver = Server(colors=256)
    assert myserver.colors == 256

    proc = myserver.cmd("list-sessions")

    assert "-2" in proc.cmd
    assert "-8" not in proc.cmd


def test_88_colors(server: Server) -> None:
    """Assert Server respects ``colors=88``."""
    myserver = Server(colors=88)
    assert myserver.colors == 88

    proc = myserver.cmd("list-sessions")

    assert "-8" in proc.cmd
    assert "-2" not in proc.cmd


def test_show_environment(server: Server) -> None:
    """Server.show_environment() returns dict."""
    vars_ = server.show_environment()
    assert isinstance(vars_, dict)


def test_getenv(server: Server, session: Session) -> None:
    """Set environment then Server.show_environment(key)."""
    server.set_environment("FOO", "BAR")
    assert server.getenv("FOO") == "BAR"

    server.set_environment("FOO", "DAR")
    assert server.getenv("FOO") == "DAR"

    assert server.show_environment()["FOO"] == "DAR"


def test_show_environment_not_set(server: Server) -> None:
    """Unset environment variable returns None."""
    assert server.getenv("BAR") is None


def test_new_session(server: Server) -> None:
    """Server.new_session creates and returns valid session."""
    mysession = server.new_session("test_new_session")
    assert mysession.session_name == "test_new_session"
    assert server.has_session("test_new_session")


def _native_session_path(worker: Session, workdir: pathlib.Path) -> str:
    """Read the native field with its original line endings."""
    assert worker.session_id is not None
    server = worker.server
    assert worker.socket_path is not None
    output = subprocess.check_output(
        [
            server.tmux_bin or "tmux",
            "-u",
            "-S",
            worker.socket_path,
            "display-message",
            "-p",
            "-t",
            worker.session_id,
            "#{session_path}",
        ],
        timeout=1,
    )
    requested = os.fsencode(workdir) + b"\n"
    # tmux 3.4, 3.5 and 3.5a print CR as backslash and r.
    assert output in (requested, requested.replace(b"\r", rb"\r"))
    return os.fsdecode(output.removesuffix(b"\n"))


@pytest.mark.parametrize(
    "directory",
    ["week", "week\nnotes", "week\rnotes", "week\r\nnotes", "week␞|!p!enotes"],
    ids=["plain", "lf", "cr", "crlf", "literal-separator"],
)
def test_new_session_returns_populated_session(
    directory: str,
    server: Server,
    session: Session,
    tmp_path: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Check the native path and exact pane cwd when a creation hook prints."""
    from libtmux.formats import FORMAT_SEPARATOR

    workdir = tmp_path.resolve() / directory
    workdir.mkdir()
    if "\r" in directory:
        workdir.with_name(directory.replace("\r", r"\r")).mkdir()
    cwd_file = tmp_path / "pane-cwd"
    signal_cwd = shlex.join([server.tmux_bin or "tmux", "wait-for", "-S", "cwd-ready"])
    window_command = (
        f"pwd -P > {shlex.quote(str(cwd_file))} && {signal_cwd}; exec /bin/cat"
    )
    hook = server.cmd(
        "set-hook", "-g", "after-new-session", "display-message -p hook-output|extra"
    )
    assert hook.returncode == 0, hook.stderr
    with caplog.at_level(logging.DEBUG, logger="libtmux.common"):
        worker = server.new_session(
            "worker", start_directory=workdir, window_command=window_command
        )

    commands = [
        subcommand
        for record in caplog.records
        if record.name == "libtmux.common"
        and record.msg == "tmux command dispatched"
        and (subcommand := getattr(record, "tmux_subcommand", None)) is not None
    ]
    assert commands == ["has-session", "new-session"]
    assert any(
        "hook-output|extra" in getattr(record, "tmux_stdout", ())
        for record in caplog.records
    )
    server.wait_for("cwd-ready", timeout=1)
    assert cwd_file.read_bytes() == os.fsencode(workdir) + b"\n"
    native_path = _native_session_path(worker, workdir)
    assert worker.session_path == native_path
    assert worker.session_name == "worker"
    assert worker.window_id is not None
    assert worker.pane_id is not None
    native = server.cmd("list-sessions", "-F", "#{session_id} #{session_name}")
    assert native.stdout.count(f"{worker.session_id} worker") == 1
    assert f"{session.session_id} {session.session_name}" in native.stdout
    if FORMAT_SEPARATOR not in native_path:
        listed = server.sessions.get(session_id=worker.session_id)
        assert listed is not None
        assert listed.session_path == native_path.replace("\r\n", "\n").replace(
            "\r", "\n"
        )


def test_new_session_path_matches_listing_when_not_utf8(
    server: Server, tmp_path: pathlib.Path
) -> None:
    """A created handle and a listing show the same text for undecodable bytes."""
    directory = tmp_path.resolve() / os.fsdecode(b"caf\xe9")
    try:
        directory.mkdir()
    except OSError:
        pytest.skip("filesystem requires UTF-8 names")

    worker = server.new_session("worker", start_directory=directory)

    created_path = worker.session_path
    assert created_path is not None
    # tmux 3.4 and 3.5 print the byte as an octal escape themselves.
    assert created_path.encode("utf-8").endswith((rb"/caf\xe9", rb"/caf\351"))
    worker.refresh()
    assert worker.session_path == created_path


@pytest.mark.parametrize("replace", [False, True], ids=["same-daemon", "replaced"])
def test_truncated_session_reply_checks_daemon_and_id(
    TestServer: ServerFactory,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    replace: bool,
) -> None:
    """A successful client can print a prefix of the requested fields."""
    owner = TestServer(socket_path=tmp_path / "owner")
    other = TestServer(socket_path=tmp_path / "peer")
    peer = other.new_session("worker")
    route = tmp_path / "route"
    route.symlink_to(tmp_path / "owner")
    owner.new_session("anchor")
    other.new_session("same-id")
    # Route through a live socket while retaining an independent lookup path.
    server = Server(socket_path=route, config_file=os.devnull)
    native = server.cmd
    attempts = 0

    def partial(
        cmd: str,
        *args: CmdArg,
        target: str | int | None = None,
        timeout: float | _UnsetType | None = _UNSET,
    ) -> tmux_cmd:
        nonlocal attempts
        proc = native(cmd, *args, target=target, timeout=timeout)
        if cmd == "new-session":
            attempts += 1
            proc._raw_stdout = b"|".join(proc._raw_stdout.split(b"|")[:8]) + b"|\n"
            proc.stdout = [proc._raw_stdout.decode().rstrip()]
            if replace:
                route.unlink()
                route.symlink_to(tmp_path / "peer")
        return proc

    monkeypatch.setattr(server, "cmd", partial)
    if replace:
        with pytest.raises(exc.LibTmuxException, match="creation reply"):
            server.new_session("worker")
    else:
        result = server.new_session("worker")
        assert result.session_name == "worker"
        assert result.pid != peer.pid
        current = owner.sessions.get(session_name="worker")
        assert current is not None
        assert result.session_id == current.session_id
    assert attempts == 1
    assert owner.has_session_strict("worker")
    assert other.has_session_strict("same-id")


@pytest.mark.parametrize(
    ("mode", "replace"),
    [
        ("missing-end", False),
        ("missing-end", True),
        ("missing-end-with-hook", False),
        ("cut-before-hook", False),
        ("cut-before-hook", True),
    ],
    ids=[
        "missing-end-same",
        "missing-end-replaced",
        "missing-end-with-hook",
        "cut-before-hook-same",
        "cut-before-hook-replaced",
    ],
)
def test_new_session_recovers_missing_end_and_hook_output(
    TestServer: ServerFactory,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    replace: bool,
) -> None:
    """Missing end sentinel or hook output after a cut triggers verified recovery."""
    owner = TestServer(socket_path=tmp_path / "owner")
    other = TestServer(socket_path=tmp_path / "peer")
    peer = other.new_session("worker")
    route = tmp_path / "route"
    route.symlink_to(tmp_path / "owner")
    owner.new_session("anchor")
    other.new_session("same-id")
    server = Server(socket_path=route, config_file=os.devnull)
    native = server.cmd

    def cut_reply(
        cmd: str,
        *args: CmdArg,
        target: str | int | None = None,
        timeout: float | _UnsetType | None = _UNSET,
    ) -> tmux_cmd:
        proc = native(cmd, *args, target=target, timeout=timeout)
        if "new-session" in (cmd, *args):
            if mode == "missing-end":
                assert proc._raw_stdout.endswith(b"|end\n")
                proc._raw_stdout = proc._raw_stdout.removesuffix(b"end\n") + b"\n"
            elif mode == "missing-end-with-hook":
                assert proc._raw_stdout.endswith(b"|end\n")
                proc._raw_stdout = (
                    proc._raw_stdout.removesuffix(b"end\n") + b"\nhook|output\n"
                )
            else:
                proc._raw_stdout = (
                    b"|".join(proc._raw_stdout.split(b"|")[:8]) + b"|\nhook|output\n"
                )
            proc.stdout = proc._raw_stdout.decode(errors="replace").splitlines()
            if replace:
                route.unlink()
                route.symlink_to(tmp_path / "peer")
        return proc

    monkeypatch.setattr(server, "cmd", cut_reply)
    if replace:
        with pytest.raises(exc.LibTmuxException, match="creation reply"):
            server.new_session("worker")
    else:
        result = server.new_session("worker")
        assert result.session_name == "worker"
        assert result.pid != peer.pid
        current = owner.sessions.get(session_name="worker")
        assert current is not None
        assert result.session_id == current.session_id


@pytest.mark.parametrize("ascii_python", [False, True], ids=["utf8-py", "ascii-py"])
def test_new_session_c_locale_preserves_utf8_path(
    server: Server, tmp_path: pathlib.Path, ascii_python: bool
) -> None:
    """``new_session`` and cut-reply recovery preserve UTF-8 under ``LC_ALL=C``."""
    directory = tmp_path.resolve() / "café"
    directory.mkdir()
    path_bytes = os.fsencode(directory)
    session_name = f"c_locale_utf8_{int(ascii_python)}"
    script = (
        "import os\n"
        "from libtmux.server import Server\n"
        f"raw = {path_bytes!r}\n"
        "path = os.fsdecode(raw)\n"
        f"s = Server(socket_name={server.socket_name!r}, config_file={os.devnull!r})\n"
        "native = s.cmd\n"
        "def cut_once(cmd, *args, target=None, timeout=None):\n"
        "    if timeout is None:\n"
        "        proc = native(cmd, *args, target=target)\n"
        "    else:\n"
        "        proc = native(cmd, *args, target=target, timeout=timeout)\n"
        "    if 'new-session' in (cmd, *args):\n"
        "        proc._raw_stdout = (\n"
        "            b'|'.join(proc._raw_stdout.split(b'|')[:8]) + b'|\\nhook\\n'\n"
        "        )\n"
        "        proc.stdout = proc._raw_stdout.decode(errors='replace').splitlines()\n"
        "    return proc\n"
        f"sess = s.new_session({session_name!r}, start_directory=path)\n"
        "expected = raw.decode('utf-8')\n"
        "assert sess.session_path == expected, repr((sess.session_path, expected))\n"
        "sess.refresh()\n"
        "assert sess.session_path == expected, repr((sess.session_path, expected))\n"
        "s.cmd = cut_once\n"
        f"sess2 = s.new_session({session_name + '_rec'!r}, start_directory=path)\n"
        "assert sess2.session_path == expected, repr((sess2.session_path, expected))\n"
    )
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("LC_", "LANG")) and k not in ("TMUX", "TMUX_PANE")
    }
    env["LC_ALL"] = "C"
    if ascii_python:
        env.update({"PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0"})
    proc = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


@pytest.mark.parametrize("kind", ["window", "pane"])
@pytest.mark.parametrize("replace", [False, True], ids=["socket-directory", "replaced"])
def test_creation_checks_the_socket_before_adopting_an_id(
    TestServer: ServerFactory,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    replace: bool,
) -> None:
    """Two daemons can report the same ID between creation and lookup."""
    roots = [tmp_path / "a", tmp_path / "b"]
    paths: list[pathlib.Path] = []
    for root in roots:
        root.mkdir()
        path = resolve_socket_path("worker", {"TMUX_TMPDIR": str(root)})
        path.parent.mkdir(mode=0o700)
        paths.append(path)
    owner, other = (TestServer(socket_path=path) for path in paths)
    seed = owner.new_session("seed")
    peer = other.new_session("seed")
    monkeypatch.setenv("TMUX_TMPDIR", str(roots[0]))
    route = tmp_path / "route"
    route.symlink_to(paths[0])
    selector = Server(socket_path=route) if replace else Server(socket_name="worker")
    source = selector.sessions.get(session_name="seed")
    assert source is not None
    command = "new-window" if kind == "window" else "split-window"
    native = selector.cmd

    def change_endpoint(
        cmd: str,
        *args: CmdArg,
        target: str | int | None = None,
        timeout: float | _UnsetType | None = _UNSET,
    ) -> tmux_cmd:
        proc = native(cmd, *args, target=target, timeout=timeout)
        if cmd == command:
            if replace:
                route.unlink()
                route.symlink_to(paths[1])
            else:
                monkeypatch.setenv("TMUX_TMPDIR", str(roots[1]))
        return proc

    def create(session: Session) -> Window | Pane:
        if kind == "window":
            return session.new_window(window_name="work")
        return session.active_window.split()

    victim = create(peer)
    monkeypatch.setattr(selector, "cmd", change_endpoint)
    if replace:
        with pytest.raises(exc.LibTmuxException, match="daemon") as error:
            create(source)
        assert error.value.subcommand == command
    else:
        with create(source) as created:
            monkeypatch.setenv("TMUX_TMPDIR", str(roots[0]))
            assert created.created
            assert created.pid == seed.pid
        assert len(owner.windows) == len(owner.panes) == 1
    victim.refresh()
    assert victim.pid == peer.pid


def test_break_pane_retains_its_socket_without_a_reply(
    TestServer: ServerFactory,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Older tmux can move a sole pane without printing a window ID."""
    roots = [tmp_path / "a", tmp_path / "b"]
    servers: list[Server] = []
    for root in roots:
        root.mkdir()
        path = resolve_socket_path("worker", {"TMUX_TMPDIR": str(root)})
        path.parent.mkdir(mode=0o700)
        servers.append(TestServer(socket_path=path))
    owner, other = servers
    first = owner.new_session("seed")
    original = first.active_window
    keep = first.new_window(window_name="keep")
    peer = other.new_session("seed")
    peer_pane = peer.active_pane
    assert peer_pane is not None
    new_pane = peer.new_window().active_pane
    assert new_pane is not None
    peer_pane.swap(target=new_pane, detach=True)

    monkeypatch.setenv("TMUX_TMPDIR", str(roots[0]))
    selector = Server(socket_name="worker")
    source = selector.sessions.get(session_name="seed")
    assert source is not None
    pane = source.active_pane
    assert pane is not None and pane.window_id == original.window_id
    native = selector.cmd

    def switch_after_break(
        cmd: str,
        *args: CmdArg,
        target: str | int | None = None,
        timeout: float | _UnsetType | None = _UNSET,
    ) -> tmux_cmd:
        proc = native(cmd, *args, target=target, timeout=timeout)
        if cmd == "break-pane":
            proc.stdout = []
            monkeypatch.setenv("TMUX_TMPDIR", str(roots[1]))
        return proc

    monkeypatch.setattr(selector, "cmd", switch_after_break)
    with pane.break_pane(kill_on_exit=False) as moved:
        assert moved.window_id == original.window_id
        assert not moved.created
        assert moved.pid == original.pid
    keep.refresh()
    assert keep.window_name == "keep"


def test_new_session_rejects_a_creation_reply_with_nonzero_status(
    server: Server,
    session: Session,
    tmp_path: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The client forwards a real creation reply and then reports failure."""
    binary = shutil.which("tmux")
    assert binary is not None
    native = shlex.quote(binary)
    client = tmp_path / "tmux"
    client.write_text(
        "#!/bin/sh\n"
        'for argument in "$@"; do\n'
        '  if [ "$argument" = new-session ]; then\n'
        f'    {native} "$@" || exit "$?"\n'
        "    exit 41\n"
        "  fi\n"
        "done\n"
        f'exec {native} "$@"\n',
    )
    client.chmod(0o700)
    monkeypatch.setattr(server, "tmux_bin", str(client))
    with (
        caplog.at_level(logging.DEBUG, logger="libtmux.common"),
        pytest.raises(exc.LibTmuxException, match=r"status 41.*may have created"),
    ):
        server.new_session("status-check", window_command="exec cat")

    assert [
        subcommand
        for record in caplog.records
        if record.name == "libtmux.common"
        and record.msg == "tmux command dispatched"
        and (subcommand := getattr(record, "tmux_subcommand", None)) is not None
    ] == ["has-session", "new-session"]
    (receipt,) = [
        record
        for record in caplog.records
        if record.name == "libtmux.common"
        and record.msg == "tmux command completed"
        and getattr(record, "tmux_subcommand", None) == "new-session"
    ]
    assert getattr(receipt, "tmux_exit_code", None) == 41
    assert getattr(receipt, "tmux_stdout", None)
    assert getattr(receipt, "tmux_stderr", None) == []
    result = server.cmd("list-sessions", "-F", "#{session_id} #{session_name}")
    assert result.returncode == 0
    (survivor,) = [row for row in result.stdout if row.endswith(" status-check")]
    native_id, _ = survivor.split(" ", 1)
    assert native_id.startswith("$")
    assert f"{session.session_id} {session.session_name}" in result.stdout


def test_new_session_preserves_text_only_cmd_override(
    server: Server, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An old override still receives the ordinary command and owns dispatch."""
    real_cmd = server.cmd
    recorded: list[str] = []

    def record(
        command: str, *args: StrPath | int, target: str | int | None = None
    ) -> tmux_cmd:
        recorded.append(command)
        result = real_cmd(command, *args, target=target)
        return t.cast(
            "tmux_cmd",
            types.SimpleNamespace(
                stdout=result.stdout, stderr=result.stderr, returncode=result.returncode
            ),
        )

    workdir = tmp_path.resolve() / "week\nnotes"
    workdir.mkdir()
    monkeypatch.setattr(server, "cmd", record)
    worker = server.new_session("worker", start_directory=workdir)
    assert recorded == ["has-session", "new-session"]
    assert worker.session_path == _native_session_path(worker, workdir)


@pytest.mark.parametrize("mode", ["bare", "from_env", "explicit_path"])
def test_new_session_retains_its_socket(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    """A returned session keeps its daemon when another daemon also has $1."""
    binary = shutil.which("tmux")
    assert binary is not None
    first_root = tmp_path / "first"
    second_root = tmp_path / "second"
    first_root.mkdir()
    second_root.mkdir()
    monkeypatch.setenv("TMUX_TMPDIR", str(first_root))
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("TMUX_PANE", raising=False)
    inherited = tmp_path / "inside"
    default = first_root.resolve() / f"tmux-{os.geteuid()}" / "default"

    def native(
        socket_flag: str,
        *args: str,
        check: bool = True,
        tmpdir: pathlib.Path = first_root,
    ) -> str:
        env = {**os.environ, "TMUX_TMPDIR": str(tmpdir)}
        env.pop("TMUX", None)
        result = subprocess.run(
            [binary, "-f/dev/null", "-u", socket_flag, *args],
            capture_output=True,
            encoding="utf-8",
            check=False,
            env=env,
        )
        if check:
            assert result.returncode == 0, result.stderr
        return result.stdout.rstrip("\n")

    inside_flag, default_flag = f"-S{inherited}", "-Ldefault"
    try:
        native(default_flag, "new-session", "-ds", "outside", "/bin/sh")
        native(
            default_flag,
            "new-session",
            "-ds",
            "second-outside",
            "/bin/sh",
            tmpdir=second_root,
        )
        native(
            default_flag,
            "new-session",
            "-ds",
            "second-bystander",
            "/bin/sh",
            tmpdir=second_root,
        )
        native(inside_flag, "new-session", "-ds", "inside", "/bin/sh")
        context = native(
            inside_flag,
            "display-message",
            "-p",
            "#{socket_path},#{pid},0",
        )
        monkeypatch.setenv("TMUX", context)

        if mode == "bare":
            native(inside_flag, "new-session", "-ds", "inside-second", "/bin/sh")
            server = Server(config_file=os.devnull)
            assert [item.session_name for item in server.sessions] == ["outside"]
            created = server.new_session("created", window_command="/bin/sh")
            assert created.session_id == "$1"
            expected_socket = default
            target_flag = default_flag
            other_flag = inside_flag
            other_expected = "inside-second"
        else:
            native(default_flag, "new-session", "-ds", "outside-second", "/bin/sh")
            server = (
                Server.from_env()
                if mode == "from_env"
                else Server(socket_path=inherited, config_file=os.devnull)
            )
            assert [item.session_name for item in server.sessions] == ["inside"]
            created = server.new_session("created", window_command="/bin/sh")
            assert created.session_id == "$1"
            assert created.server is server
            expected_socket = inherited
            target_flag = inside_flag
            other_flag = default_flag
            other_expected = "outside-second"

        display = ("display-message", "-p", "-t", "$1", "#{session_name}")
        assert native(target_flag, *display) == "created"
        assert native(other_flag, *display) == other_expected
        assert created.cmd("display-message", "-p", "#{socket_path}").stdout == [
            str(expected_socket),
        ]

        monkeypatch.setenv("TMUX", f"{default},1,0")
        monkeypatch.setenv("TMUX_TMPDIR", str(second_root))
        assert created.cmd("display-message", "-p", "#{session_name}").stdout == [
            "created",
        ]
        created.refresh()
        assert created.session_name == "created"
    finally:
        native(inside_flag, "kill-server", check=False)
        native(default_flag, "kill-server", check=False)
        native(default_flag, "kill-server", check=False, tmpdir=second_root)


def test_bare_server_and_from_env_follow_their_respective_socket_rules(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Compare a bare native client, bare Server(), and Server.from_env()."""
    binary = shutil.which("tmux")
    assert binary is not None
    monkeypatch.setenv("TMUX_TMPDIR", str(tmp_path))
    monkeypatch.delenv("TMUX", raising=False)
    default_srv = Server(config_file=os.devnull)
    plain = Server(socket_path=tmp_path / "inside", config_file=os.devnull)
    comma = Server(socket_path=tmp_path / "inside,comma", config_file=os.devnull)
    try:
        default_srv.new_session("default-side", window_command="/bin/sh")
        plain.new_session("plain", window_command="/bin/sh")
        comma.new_session("comma", window_command="/bin/sh")
        context = comma.cmd("display-message", "-p", "#{socket_path},#{pid},0").stdout[
            0
        ]
        monkeypatch.setenv("TMUX", context)

        native = subprocess.run(
            [binary, "list-sessions", "-F", "#{session_name}"],
            capture_output=True,
            check=True,
            text=True,
        )
        assert native.stdout.splitlines() == ["plain"]
        assert [item.session_name for item in Server().sessions] == ["default-side"]
        assert [item.session_name for item in Server.from_env().sessions] == ["comma"]
    finally:
        default_srv.kill()
        plain.cmd("kill-server")
        comma.cmd("kill-server")


def test_new_session_with_empty_tmux_preserves_native_utf8(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty TMUX signals UTF-8 to tmux and still selects the default socket."""
    monkeypatch.setenv("TMUX_TMPDIR", str(tmp_path))
    monkeypatch.setenv("TMUX", "")
    monkeypatch.delenv("TMUX_PANE", raising=False)
    monkeypatch.setenv("LC_ALL", "C")
    server = Server(config_file=os.devnull)
    try:
        assert not server.is_alive()
        created = server.new_session("created", window_command="/bin/sh")
        assert created.session_name == "created"
        assert os.environ["TMUX"] == ""
        expected_socket = tmp_path.resolve() / f"tmux-{os.geteuid()}" / "default"
        assert created.cmd("display-message", "-p", "#{socket_path}").stdout == [
            str(expected_socket),
        ]
    finally:
        server.kill()


@pytest.mark.parametrize("reject", [False, True], ids=["success", "client-error"])
def test_new_session_preserves_caller_environment_during_dispatch(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
    reject: bool,
) -> None:
    """Pause the writer at dispatch so a reader can observe the parent's context."""
    server = session.server
    context = server.cmd("display-message", "-p", "#{socket_path},#{pid},0").stdout[0]
    assert session.pane_id is not None
    monkeypatch.setenv("TMUX", context)
    monkeypatch.setenv("TMUX_PANE", session.pane_id)
    monkeypatch.setenv("LC_ALL", "C.UTF-8")
    expected_names = [item.session_name for item in server.sessions]
    assert session.session_name in expected_names
    assert server.cmd("set-option", "-g", "update-environment", "TMUX").returncode == 0

    cmd = Server.cmd
    dispatched = threading.Event()
    release = threading.Event()

    def gate(
        self: Server,
        subcommand: str,
        *args: CmdArg,
        target: str | int | None = None,
        timeout: float | _UnsetType | None = _UNSET,
    ) -> tmux_cmd:
        """Delay one native creation without replacing the reader or writer."""
        if subcommand == "new-session":
            dispatched.set()
            assert release.wait(1)
        return cmd(self, subcommand, *args, target=target, timeout=timeout)

    monkeypatch.setattr(Server, "cmd", gate)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(
            server.new_session,
            "concurrent",
            x=-1 if reject else None,
        )
        try:
            assert dispatched.wait(1)
            seen = os.environ.get("TMUX"), os.environ.get("TMUX_PANE")
            names = [item.session_name for item in server.sessions]
        finally:
            release.set()
        if reject:
            with pytest.raises(exc.LibTmuxException, match="width"):
                pending.result(timeout=1)
        else:
            created = pending.result(timeout=1)
            assert created.session_name == "concurrent"
            assert created.cmd("show-environment", "TMUX").stdout == ["-TMUX"]

    expected = context, session.pane_id
    assert (os.environ.get("TMUX"), os.environ.get("TMUX_PANE")) == expected
    assert seen == expected
    assert names == expected_names


def test_sessions_property_hydrates_cross_scope(server: Server) -> None:
    """Server.sessions hydrates active window/pane via tmux's format_defaults cascade.

    Distinct from ``test_new_session_returns_populated_session``: that test
    exercises ``new-session -P -F`` (list-panes scope). This one exercises
    the ``list-sessions`` path used by the ``.sessions`` property, which
    must hydrate downward-cascade tokens (tmux ``format.c:format_defaults``
    walks ``s->curw`` and ``wl->window->active``).

    Pins the cascade *target*: ``session.window_id`` /
    ``session.pane_id`` must equal the session's current window's
    active pane — not any arbitrary pane in the session. A regression
    that hydrated to the wrong window or pane would still pass a
    "not None" check; this assertion catches that drift.
    """
    new_session = server.new_session(session_name="hydration_cascade_sessions")
    fetched = server.sessions.get(session_name="hydration_cascade_sessions")
    assert fetched is not None
    assert fetched.window_id == new_session.active_window.window_id
    active_pane = new_session.active_window.active_pane
    assert active_pane is not None
    assert fetched.pane_id == active_pane.pane_id
    assert fetched.pane_current_command is not None


def test_windows_property_hydrates_active_pane(
    server: Server,
    session: Session,
) -> None:
    """Server.windows hydrates each window's active pane via the cascade.

    Exercises the ``list-windows -a`` path used by the ``.windows``
    property. The cascade resolves to the window's active pane, so the
    hydrated ``pane_id`` must equal ``window.active_pane.pane_id``.
    """
    new_window = session.new_window(window_name="hydration_cascade_windows")
    fetched = server.windows.get(window_name="hydration_cascade_windows")
    assert fetched is not None
    active_pane = new_window.active_pane
    assert active_pane is not None
    assert fetched.pane_id == active_pane.pane_id
    assert fetched.pane_current_command is not None


def test_new_session_no_name(server: Server) -> None:
    """Server.new_session works with no name."""
    first_session = server.new_session()
    first_session_name = first_session.session_name
    assert first_session_name is not None
    assert server.has_session(first_session_name)

    expected_session_name = str(int(first_session_name) + 1)

    # When a new session is created, it should enumerate
    second_session = server.new_session()
    second_session_name = second_session.session_name
    assert expected_session_name == second_session_name
    assert second_session_name is not None
    assert server.has_session(second_session_name)


def test_new_session_shell(server: Server) -> None:
    """Verify ``Server.new_session`` creates valid session running w/ command."""
    cmd = "sleep 1m"
    mysession = server.new_session("test_new_session", window_command=cmd)
    window = mysession.windows[0]
    pane = window.panes[0]
    assert mysession.session_name == "test_new_session"
    assert server.has_session("test_new_session")

    pane_start_command = pane.pane_start_command
    assert pane_start_command is not None

    assert pane_start_command.replace('"', "") == cmd


def test_new_session_shell_env(server: Server) -> None:
    """Verify ``Server.new_session`` creates valid session running w/ command (#553)."""
    cmd = "sleep 1m"
    env = {"LIBTMUX_TEST_ENV": "present"}
    mysession = server.new_session(
        "test_new_session_env",
        window_command=cmd,
        environment=env,
    )
    time.sleep(0.1)
    window = mysession.windows[0]
    pane = window.panes[0]
    assert mysession.session_name == "test_new_session_env"
    assert server.has_session("test_new_session_env")
    assert mysession.getenv("LIBTMUX_TEST_ENV") == "present"

    pane_start_command = pane.pane_start_command
    assert pane_start_command is not None

    assert pane_start_command.replace('"', "") == cmd


def test_new_session_width_height(server: Server) -> None:
    """Verify ``Server.new_session`` creates valid session running w/ dimensions."""
    cmd = "/usr/bin/env PS1='$ ' sh"
    mysession = server.new_session(
        "test_new_session_width_height",
        window_command=cmd,
        x=32,
        y=32,
    )
    window = mysession.windows[0]
    pane = window.panes[0]
    assert pane.display_message("#{window_width}", get_text=True)[0] == "32"
    assert pane.display_message("#{window_height}", get_text=True)[0] == "32"


def test_new_session_environmental_variables(
    server: Server,
) -> None:
    """Server.new_session creates and returns valid session."""
    my_session = server.new_session("test_new_session", environment={"FOO": "HI"})

    assert my_session.show_environment()["FOO"] == "HI"


def test_no_server_sessions(server: Server) -> None:
    """Verify ``Server.sessions`` returns empty list without tmux server."""
    assert server.sessions == []


def test_no_server_attached_sessions(server: Server) -> None:
    """Verify ``Server.attached_sessions`` returns empty list without tmux server."""
    assert server.attached_sessions == []


def test_attached_sessions_counts_sessions_once(
    server: Server, session: Session
) -> None:
    """An attached session appears once, even when two clients share it."""
    server.new_session("detached")
    session_id = session.session_id
    assert session_id is not None
    assert server.attached_sessions == []

    with attached_terminal(server, session):
        assert [item.session_id for item in server.attached_sessions] == [session_id]
        with attached_terminal(server, session):
            assert server.cmd(
                "display-message", "-p", "-t", session_id, "#{session_attached}"
            ).stdout == ["2"]
            assert [item.session_id for item in server.attached_sessions] == [
                session_id
            ]


def test_no_server_is_alive(server: Server) -> None:
    """Verify is_alive() returns False without tmux server."""
    assert not server.is_alive()


def test_with_server_is_alive(server: Server) -> None:
    """Verify is_alive() returns True when tmux server is alive."""
    server.new_session()
    assert server.is_alive()


def test_raise_if_dead_no_server_raises(server: Server) -> None:
    """Verify ``Server.raise_if_dead`` raises if tmux server is dead."""
    with pytest.raises(subprocess.CalledProcessError):
        server.raise_if_dead()


def test_raise_if_dead_does_not_raise_if_alive(server: Server) -> None:
    """Verify new_session() does not raise if tmux server is alive."""
    server.new_session()
    server.raise_if_dead()


def test_on_init(server: Server) -> None:
    """Verify on_init callback is called during Server initialization."""
    called_with: list[Server] = []

    def on_init(server: Server) -> None:
        called_with.append(server)

    myserver = Server(socket_name="test_on_init", on_init=on_init)
    try:
        assert len(called_with) == 1
        assert called_with[0] is myserver
    finally:
        if myserver.is_alive():
            myserver.kill()


def test_socket_name_factory(server: Server) -> None:
    """Verify socket_name_factory generates socket names."""
    socket_names: list[str] = []

    def socket_name_factory() -> str:
        name = f"test_socket_{len(socket_names)}"
        socket_names.append(name)
        return name

    myserver = Server(socket_name_factory=socket_name_factory)
    try:
        assert myserver.socket_name == "test_socket_0"
        assert socket_names == ["test_socket_0"]

        # Creating another server should use factory again
        myserver2 = Server(socket_name_factory=socket_name_factory)
        try:
            assert myserver2.socket_name == "test_socket_1"
            assert socket_names == ["test_socket_0", "test_socket_1"]
        finally:
            if myserver2.is_alive():
                myserver2.kill()
    finally:
        if myserver.is_alive():
            myserver.kill()
        if myserver2.is_alive():
            myserver2.kill()


def test_socket_name_precedence(server: Server) -> None:
    """Verify socket_name takes precedence over socket_name_factory."""

    def socket_name_factory() -> str:
        return "from_factory"

    myserver = Server(
        socket_name="explicit_name",
        socket_name_factory=socket_name_factory,
    )
    myserver2 = Server(socket_name_factory=socket_name_factory)
    try:
        assert myserver.socket_name == "explicit_name"

        # Without socket_name, factory is used
        assert myserver2.socket_name == "from_factory"
    finally:
        if myserver.is_alive():
            myserver.kill()
        if myserver2.is_alive():
            myserver2.kill()


def test_server_context_manager(TestServer: ServerFactory) -> None:
    """Leaving the block does not kill the server, even one it started."""
    with TestServer() as server:
        session = server.new_session()
        assert server.is_alive()
        assert len(server.sessions) == 1
        assert session in server.sessions

    assert server.is_alive()
    assert [s.session_name for s in server.sessions] == [session.session_name]

    server.kill()


@pytest.mark.parametrize(
    "appears_during_scope", [False, True], ids=["preexisting", "appears-during-scope"]
)
@pytest.mark.parametrize("raises", [False, True], ids=["normal", "exception"])
def test_server_context_manager_spares_borrowed_server(
    TestServer: ServerFactory,
    appears_during_scope: bool,
    raises: bool,
) -> None:
    """Borrowed daemons, sessions and programs survive either exit path."""
    owner = TestServer()
    if not appears_during_scope:
        owner.new_session(session_name="important-work", shell_command="exec cat")

    failure = RuntimeError("scope failed")
    expectation = (
        pytest.raises(RuntimeError, match="scope failed")
        if raises
        else contextlib.nullcontext()
    )
    session = None
    pane = None
    pane_pid: str | None = None
    server_pid: list[str] = []
    with expectation as caught, Server(socket_name=owner.socket_name) as scoped:
        if appears_during_scope:
            owner.new_session(session_name="important-work", shell_command="exec cat")
        assert scoped.is_alive()
        session = owner.sessions.get(session_name="important-work")
        assert session is not None
        pane = session.active_pane
        assert pane is not None
        pane_pid = pane.pane_pid
        assert pane_pid is not None
        server_pid = owner.cmd("display-message", "-p", "#{pid}").stdout
        if raises:
            raise failure

    if raises:
        assert caught is not None
        assert caught.value is failure
    assert session is not None
    assert pane is not None
    assert pane_pid is not None
    assert owner.is_alive()
    assert [item.session_id for item in owner.sessions] == [session.session_id]
    assert owner.cmd("display-message", "-p", "#{pid}").stdout == server_pid
    pane.refresh()
    assert pane.pane_pid == pane_pid
    assert pane.pane_dead == "0"
    os.kill(int(pane_pid), 0)

    owner.kill()
    assert not owner.is_alive()


def test_server_context_manager_spares_the_default_socket(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """Use a private socket directory because TestServer always supplies a name."""
    monkeypatch.setenv("TMUX_TMPDIR", str(tmp_path))
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("TMUX_PANE", raising=False)

    already_running = Server()
    try:
        already_running.new_session(session_name="important-work")
        socket_path = already_running.cmd("display-message", "-p", "#{socket_path}")
        assert pathlib.Path(socket_path.stdout[0]).parent.parent == tmp_path

        with Server() as scoped:
            assert scoped.is_alive()

        assert already_running.is_alive()
        assert [session.session_name for session in already_running.sessions] == [
            "important-work",
        ]
    finally:
        if already_running.is_alive():
            already_running.kill()


def test_server_context_manager_kill_on_exit_true(
    TestServer: ServerFactory,
) -> None:
    """``kill_on_exit=True`` kills a live server the block did not start."""
    pre_existing = TestServer()
    pre_existing.new_session(session_name="important-work")

    with TestServer(
        socket_name=pre_existing.socket_name,
        kill_on_exit=True,
    ) as scoped:
        assert scoped.is_alive()

    assert not pre_existing.is_alive()


def test_server_context_manager_kill_on_exit_true_when_block_started_it(
    TestServer: ServerFactory,
) -> None:
    """``kill_on_exit=True`` tears down a server the block itself started."""
    with TestServer(kill_on_exit=True) as scoped:
        scoped.new_session(session_name="disposable")
        assert scoped.is_alive()

    assert not scoped.is_alive()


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
def test_new_session_start_directory(
    test_id: str,
    start_directory: StrPath | None,
    description: str,
    server: Server,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    user_path: pathlib.Path,
) -> None:
    """Test Server.new_session start_directory parameter handling."""
    monkeypatch.chdir(tmp_path)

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
    session = server.new_session(
        session_name=f"test_session_{test_id}",
        start_directory=actual_start_directory,
    )

    assert session.session_name == f"test_session_{test_id}"
    assert server.has_session(f"test_session_{test_id}")

    # Verify working directory if we have an expected path
    if expected_path:
        active_pane = session.active_window.active_pane
        assert active_pane is not None
        active_pane.refresh()
        assert active_pane.pane_current_path is not None
        actual_path = str(pathlib.Path(active_pane.pane_current_path).resolve())
        assert actual_path == expected_path


def test_new_session_start_directory_pathlib(
    server: Server,
    user_path: pathlib.Path,
) -> None:
    """Test Server.new_session accepts pathlib.Path for start_directory."""
    # Pass pathlib.Path directly to test pathlib.Path acceptance
    session = server.new_session(
        session_name="test_pathlib_start_dir",
        start_directory=user_path,
    )

    assert session.session_name == "test_pathlib_start_dir"
    assert server.has_session("test_pathlib_start_dir")

    # Verify working directory
    active_pane = session.active_window.active_pane
    assert active_pane is not None
    active_pane.refresh()
    assert active_pane.pane_current_path is not None
    actual_path = str(pathlib.Path(active_pane.pane_current_path).resolve())
    expected_path = str(user_path.resolve())
    assert actual_path == expected_path


def test_tmux_bin_default(server: Server) -> None:
    """Default tmux_bin is None, falls back to shutil.which."""
    assert server.tmux_bin is None


def test_tmux_bin_custom_path(caplog: pytest.LogCaptureFixture) -> None:
    """Custom tmux_bin path is used for commands.

    Uses a manual Server instance (not the ``server`` fixture) because this
    test must control the tmux_bin parameter at construction time.
    """
    tmux_path = shutil.which("tmux")
    assert tmux_path is not None
    s = Server(socket_name="test_tmux_bin", tmux_bin=tmux_path)
    try:
        assert s.tmux_bin == tmux_path
        with caplog.at_level(logging.DEBUG, logger="libtmux.common"):
            s.cmd("list-sessions")
        running_records = [
            str(r.tmux_cmd) for r in caplog.records if hasattr(r, "tmux_cmd")
        ]
        assert any(tmux_path in cmd_line for cmd_line in running_records)
    finally:
        if s.is_alive():
            s.kill()


def test_daemon_version_uses_the_socket(server: Server, tmp_path: pathlib.Path) -> None:
    """Offline diagnostics can disagree with the daemon on the selected socket."""
    client = tmp_path / "tmux-client"
    client.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = -V ]; then echo "tmux 99.0"; exit 0; fi\n'
        'exec tmux "$@"\n'
    )
    client.chmod(0o700)
    other = Server(socket_name=server.socket_name, tmux_bin=client)
    assert get_client_version(tmux_bin=other.tmux_bin) == "99.0"
    with pytest.raises(exc.LibTmuxException):
        other._get_daemon()
    assert not server.is_alive()

    server.new_session("live")
    expected = server.cmd("display-message", "-p", "#{version}").stdout
    assert [other._get_daemon().version] == expected
    assert get_client_version(tmux_bin=other.tmux_bin) == "99.0"


def test_daemon_replacement_stops_dispatch(server: Server) -> None:
    """A replacement at the same socket must not receive the first server's command."""
    server.new_session("first")
    first = server._get_daemon()
    server.kill()
    retry_until(lambda: not server.is_alive())
    server.new_session("replacement")
    second = server._get_daemon()

    assert second.pid != first.pid
    with pytest.raises(exc.TmuxTransportError, match="changed before dispatch"):
        server._cmd_on_daemon(first, "set-option", "-g", "@sent", "wrong")
    assert server.cmd("show-options", "-gqv", "@sent").stdout == []
    server._cmd_on_daemon(second, "set-option", "-g", "@sent", "right")
    assert server.cmd("show-options", "-gqv", "@sent").stdout == ["right"]


def test_daemon_guard_cannot_skip_the_check(server: Server) -> None:
    """An empty if-shell alias must disable the send along with its check."""
    server.new_session("checked")
    daemon = server._get_daemon()
    alias = server.cmd("set-option", "-g", "command-alias[99]", "if-shell=")
    assert alias.returncode == 0

    with pytest.raises(exc.TmuxTransportError, match="confirm"):
        server._cmd_on_daemon(daemon, "set-option", "-g", "@sent", "wrong")
    assert server.cmd("show-options", "-gqv", "@sent").stdout == []


def test_daemon_probe_skips_user_hooks(session: Session) -> None:
    """Only the explicit control commands should fire the hooks."""
    server = session.server
    server.set_hook("after-display-message", "set-option -ag @after x", global_=True)
    errors = server.cmd("set-hook", "-g", "command-error", "set-option -ag @error y")
    server._get_daemon()

    server.cmd("display-message", "-p", "control")
    assert server.cmd("show-options", "-gqv", "@after").stdout == ["x"]
    if errors.returncode == 0:
        assert server.cmd("kill-session", "-t", "=absent").returncode != 0
        assert server.cmd("show-options", "-gqv", "@error").stdout == ["y"]


def test_tmux_bin_invalid_path() -> None:
    """Invalid tmux_bin raises TmuxCommandNotFound."""
    from libtmux import exc

    s = Server(tmux_bin="/nonexistent/tmux")
    with pytest.raises(exc.TmuxCommandNotFound):
        s.cmd("list-sessions")


def test_tmux_bin_invalid_path_raise_if_dead() -> None:
    """Invalid tmux_bin raises TmuxCommandNotFound in raise_if_dead()."""
    from libtmux import exc

    s = Server(tmux_bin="/nonexistent/tmux")
    with pytest.raises(exc.TmuxCommandNotFound):
        s.raise_if_dead()


class ConfirmBeforeCase(t.NamedTuple):
    """Test case for confirm_before()."""

    test_id: str
    confirm_key: str
    use_default_yes: bool
    custom_confirm_key: str | None
    option_name: str
    expected_value: str
    min_tmux_version: str | None


CONFIRM_BEFORE_CASES: list[ConfirmBeforeCase] = [
    ConfirmBeforeCase(
        test_id="confirm_y",
        confirm_key="y",
        use_default_yes=False,
        custom_confirm_key=None,
        option_name="@cf_test_y",
        expected_value="yes",
        min_tmux_version="3.4",
    ),
    ConfirmBeforeCase(
        test_id="default_yes_enter",
        confirm_key="Enter",
        use_default_yes=True,
        custom_confirm_key=None,
        option_name="@cf_test_enter",
        expected_value="yes",
        min_tmux_version="3.4",
    ),
]


@pytest.mark.parametrize(
    list(ConfirmBeforeCase._fields),
    CONFIRM_BEFORE_CASES,
    ids=[c.test_id for c in CONFIRM_BEFORE_CASES],
)
def test_confirm_before(
    test_id: str,
    confirm_key: str,
    use_default_yes: bool,
    custom_confirm_key: str | None,
    option_name: str,
    expected_value: str,
    min_tmux_version: str | None,
    control_mode: t.Callable[..., t.Any],
    server: Server,
) -> None:
    """Test Server.confirm_before() with send-keys -K confirmation."""
    from tests.tmux_client import client_gte

    if min_tmux_version and not client_gte(min_tmux_version):
        pytest.skip(f"Requires tmux {min_tmux_version}+")

    with control_mode() as ctl:
        kwargs: dict[str, t.Any] = {"target_client": ctl.client_name}
        if use_default_yes:
            kwargs["default_yes"] = True
        if custom_confirm_key is not None:
            kwargs["confirm_key"] = custom_confirm_key

        server.confirm_before(f"set -g {option_name} {expected_value}", **kwargs)
        server.cmd("send-keys", "-K", "-c", ctl.client_name, confirm_key)

    result = server.cmd("show-options", "-gv", option_name)
    assert result.stdout[0] == expected_value


class CommandPromptCase(t.NamedTuple):
    """Test case for command_prompt()."""

    test_id: str
    template: str
    keys: list[str]
    inputs: str | None
    option_name: str
    expected_value: str
    min_tmux_version: str | None


COMMAND_PROMPT_CASES: list[CommandPromptCase] = [
    CommandPromptCase(
        test_id="type_and_submit",
        template="set -g @cp_typed '%1'",
        keys=["h", "e", "l", "l", "o", "Enter"],
        inputs=None,
        option_name="@cp_typed",
        expected_value="hello",
        min_tmux_version="3.4",
    ),
    CommandPromptCase(
        test_id="prefill_and_submit",
        template="set -g @cp_prefill '%1'",
        keys=["Enter"],
        inputs="prefilled",
        option_name="@cp_prefill",
        expected_value="prefilled",
        min_tmux_version="3.4",
    ),
]


@pytest.mark.parametrize(
    list(CommandPromptCase._fields),
    COMMAND_PROMPT_CASES,
    ids=[c.test_id for c in COMMAND_PROMPT_CASES],
)
def test_command_prompt(
    test_id: str,
    template: str,
    keys: list[str],
    inputs: str | None,
    option_name: str,
    expected_value: str,
    min_tmux_version: str | None,
    control_mode: t.Callable[..., t.Any],
    server: Server,
) -> None:
    """Test Server.command_prompt() with send-keys -K input."""
    from tests.tmux_client import client_gte

    if min_tmux_version and not client_gte(min_tmux_version):
        pytest.skip(f"Requires tmux {min_tmux_version}+")

    with control_mode() as ctl:
        kwargs: dict[str, t.Any] = {"target_client": ctl.client_name}
        if inputs is not None:
            kwargs["inputs"] = inputs

        server.command_prompt(template, **kwargs)

        for key in keys:
            server.cmd("send-keys", "-K", "-c", ctl.client_name, key)

    result = server.cmd("show-options", "-gv", option_name)
    assert result.stdout[0] == expected_value


@pytest.mark.parametrize(
    ("kwargs", "expected_flag", "min_tmux_version"),
    [
        ({"expand_formats": True}, "-F", None),
        ({"literal": True}, "-l", "3.6"),
        # -e is master-only (upstream 1e5f93b7); not in any 3.6 release
        ({"bspace_exit": True}, "-e", "3.7"),
        ({"no_freeze": True}, "-C", "3.7"),
    ],
    ids=["expand_formats", "literal_v36", "bspace_exit", "no_freeze"],
)
def test_command_prompt_extra_flags(
    kwargs: dict[str, t.Any],
    expected_flag: str,
    min_tmux_version: str | None,
    monkeypatch: pytest.MonkeyPatch,
    server: Server,
) -> None:
    """``command_prompt`` exposes -F/-l/-e flags.

    End-to-end behaviour for these flags depends on tmux internals
    that are awkward to drive from a headless test (format
    expansion, comma-split disabling, backspace-exit). Verify the
    constructed argv instead, matching the test_display_menu_flags
    monkeypatch pattern.
    """
    from tests.tmux_client import client_gte

    if min_tmux_version and not client_gte(min_tmux_version):
        pytest.skip(f"Requires tmux {min_tmux_version}+")

    captured: list[tuple[str, ...]] = []
    real_cmd = server.cmd

    class _StubResult(tmux_cmd):
        def __init__(self) -> None:
            self.cmd = ["tmux"]
            self.stderr = []
            self.stdout = []
            self.returncode = 0

    def fake_cmd(
        cmd: str,
        *args: str,
        target: str | int | None = None,
    ) -> tmux_cmd:
        if cmd == "command-prompt":
            captured.append((cmd, *args))
            return _StubResult()
        return real_cmd(cmd, *args, target=target)

    monkeypatch.setattr(server, "cmd", fake_cmd)
    server.command_prompt("set -g @x '%1'", **kwargs)

    assert captured, "Server.cmd was not invoked"
    _name, *flags = captured[0]
    assert expected_flag in flags


def test_command_prompt_expand_format_is_deprecated(
    monkeypatch: pytest.MonkeyPatch,
    server: Server,
) -> None:
    """``expand_format`` still passes ``-F`` and warns to use ``expand_formats``."""
    captured: list[tuple[str, ...]] = []
    real_cmd = server.cmd

    class _StubResult(tmux_cmd):
        def __init__(self) -> None:
            self.cmd = ["tmux"]
            self.stderr = []
            self.stdout = []
            self.returncode = 0

    def fake_cmd(
        cmd: str,
        *args: str,
        target: str | int | None = None,
    ) -> tmux_cmd:
        if cmd == "command-prompt":
            captured.append((cmd, *args))
            return _StubResult()
        return real_cmd(cmd, *args, target=target)

    monkeypatch.setattr(server, "cmd", fake_cmd)
    with pytest.warns(DeprecationWarning, match="expand_formats"):
        server.command_prompt("set -g @x '%1'", expand_format=True)

    (call,) = captured
    assert "-F" in call


class DisplayMenuCase(t.NamedTuple):
    """Test case for display_menu() flag variations."""

    test_id: str
    items: tuple[str, ...]
    kwargs: dict[str, t.Any]
    min_tmux_version: str | None


_MENU_ITEM = ("First", "1", "select-pane")


DISPLAY_MENU_CASES: list[DisplayMenuCase] = [
    DisplayMenuCase(
        test_id="basic",
        items=_MENU_ITEM,
        kwargs={},
        min_tmux_version=None,
    ),
    DisplayMenuCase(
        test_id="with_title",
        items=_MENU_ITEM,
        kwargs={"title": "menu_title"},
        min_tmux_version=None,
    ),
    DisplayMenuCase(
        test_id="with_position",
        items=_MENU_ITEM,
        kwargs={"x": "C", "y": "C"},
        min_tmux_version=None,
    ),
    DisplayMenuCase(
        test_id="with_starting_choice_v34",
        items=_MENU_ITEM,
        kwargs={"starting_choice": "0"},
        min_tmux_version="3.4",
    ),
    DisplayMenuCase(
        test_id="with_border_lines_v34",
        items=_MENU_ITEM,
        kwargs={"border_lines": "single"},
        min_tmux_version="3.4",
    ),
    DisplayMenuCase(
        test_id="with_style_v34",
        items=_MENU_ITEM,
        kwargs={"style": "bg=blue"},
        min_tmux_version="3.4",
    ),
    DisplayMenuCase(
        test_id="with_border_style_v34",
        items=_MENU_ITEM,
        kwargs={"border_style": "fg=red"},
        min_tmux_version="3.4",
    ),
    DisplayMenuCase(
        test_id="with_stay_open",
        items=_MENU_ITEM,
        kwargs={"stay_open": True},
        min_tmux_version=None,
    ),
    DisplayMenuCase(
        test_id="with_selected_style_v34",
        items=_MENU_ITEM,
        kwargs={"selected_style": "bg=yellow"},
        min_tmux_version="3.4",
    ),
    DisplayMenuCase(
        test_id="with_mouse_v35",
        items=_MENU_ITEM,
        kwargs={"mouse": True},
        min_tmux_version="3.5",
    ),
]


@pytest.mark.parametrize(
    list(DisplayMenuCase._fields),
    DISPLAY_MENU_CASES,
    ids=[c.test_id for c in DISPLAY_MENU_CASES],
)
def test_display_menu_flags(
    test_id: str,
    items: tuple[str, ...],
    kwargs: dict[str, t.Any],
    min_tmux_version: str | None,
    monkeypatch: pytest.MonkeyPatch,
    server: Server,
) -> None:
    """Test Server.display_menu() argument construction.

    ``Server.display_menu``'s own docstring states it cannot be tested
    with :class:`ControlMode` (``tty.sy=0`` makes tmux's
    ``menu_prepare()`` return NULL and the call hangs). Without a
    TTY-backed client there is no way to invoke ``tmux display-menu``
    end-to-end, so this test stubs ``Server.cmd`` to capture and assert
    the constructed argument vector instead — the only deviation from
    the test-suite's standard "use real tmux" pattern.
    """
    from tests.tmux_client import client_gte

    if min_tmux_version and not client_gte(min_tmux_version):
        pytest.skip(f"Requires tmux {min_tmux_version}+")

    captured: list[tuple[str, ...]] = []
    real_cmd = server.cmd

    class _StubResult(tmux_cmd):
        def __init__(self) -> None:
            self.cmd = ["tmux"]
            self.stderr = []
            self.stdout = []
            self.returncode = 0

    def fake_cmd(
        cmd: str,
        *args: str,
        target: str | int | None = None,
    ) -> tmux_cmd:
        if cmd == "display-menu":
            captured.append((cmd, *args))
            return _StubResult()
        return real_cmd(cmd, *args, target=target)

    monkeypatch.setattr(server, "cmd", fake_cmd)
    server.display_menu(*items, **kwargs)

    assert captured, "Server.cmd was not invoked"
    cmd, *flags = captured[0]
    assert cmd == "display-menu"
    # Items are appended at the end; every non-boolean flag value
    # should appear somewhere in the constructed argv. (Boolean
    # flags emit only the switch, not a value.)
    for value in kwargs.values():
        if isinstance(value, bool):
            continue
        assert str(value) in flags
    for item in items:
        assert item in flags


def test_lock_server(
    control_mode: t.Callable[..., t.Any],
    server: Server,
) -> None:
    """Test Server.lock_server() runs without error."""
    with control_mode():
        server.lock_server()


def test_lock_client(
    control_mode: t.Callable[..., t.Any],
    server: Server,
) -> None:
    """Test Server.lock_client() runs without error."""
    with control_mode():
        server.lock_client()


def test_refresh_client(
    control_mode: t.Callable[..., t.Any],
    server: Server,
) -> None:
    """Test Server.refresh_client() runs without error."""
    with control_mode():
        server.refresh_client()


def test_refresh_client_request_clipboard(
    monkeypatch: pytest.MonkeyPatch,
    server: Server,
) -> None:
    """The classic server method warns below 3.7 and sends -l from 3.7.

    ``refresh-client -l`` queries the client's clipboard via an xterm
    escape sequence, which has no observable effect under the headless
    test server, so verify the constructed argv instead.
    """
    from libtmux._internal.support import is_at_least, server_version

    captured: list[tuple[str, ...]] = []
    real_cmd = server.cmd

    class _StubResult(tmux_cmd):
        def __init__(self) -> None:
            self.cmd = ["tmux"]
            self.stderr = []
            self.stdout = []
            self.returncode = 0

    def fake_cmd(
        cmd: str,
        *args: str,
        target: str | int | None = None,
    ) -> tmux_cmd:
        if cmd == "refresh-client":
            captured.append((cmd, *args))
            return _StubResult()
        return real_cmd(cmd, *args, target=target)

    monkeypatch.setattr(server, "cmd", fake_cmd)
    if is_at_least(server_version(server), "3.7"):
        server.refresh_client(request_clipboard=True)
        assert captured == [("refresh-client", "-l")]
    else:
        with pytest.warns(UserWarning, match=r"request_clipboard requires tmux 3\.7"):
            server.refresh_client(request_clipboard=True)
        assert captured == [("refresh-client",)]


def test_suspend_client(
    control_mode: t.Callable[..., t.Any],
    server: Server,
) -> None:
    """Test Server.suspend_client() runs without error."""
    with control_mode():
        server.suspend_client()


def test_server_access_list(server: Server) -> None:
    """Test Server.server_access() list mode."""
    server.new_session(session_name="access_test")
    result = server.server_access(list_access=True)
    assert isinstance(result, list)


def test_server_access_read_only_write_mutex(server: Server) -> None:
    """``read_only`` and ``write`` are mutually exclusive."""
    with pytest.raises(ValueError, match="mutually exclusive"):
        server.server_access(allow="someuser", read_only=True, write=True)


def test_server_access_argv(
    monkeypatch: pytest.MonkeyPatch,
    server: Server,
) -> None:
    """``server_access`` emits -r/-w when read_only/write are set.

    server-access requires real OS users and ACL state, so end-to-end
    testing of the side-effect would tie the suite to system config.
    Verify the constructed argv instead.
    """
    captured: list[tuple[str, ...]] = []
    real_cmd = server.cmd

    class _StubResult(tmux_cmd):
        def __init__(self) -> None:
            self.cmd = ["tmux"]
            self.stderr = []
            self.stdout = []
            self.returncode = 0

    def fake_cmd(
        cmd: str,
        *args: str,
        target: str | int | None = None,
    ) -> tmux_cmd:
        if cmd == "server-access":
            captured.append((cmd, *args))
            return _StubResult()
        return real_cmd(cmd, *args, target=target)

    monkeypatch.setattr(server, "cmd", fake_cmd)

    server.server_access(allow="alice", read_only=True)
    assert captured[-1][1:] == ("-a", "alice", "-r")

    server.server_access(allow="bob", write=True)
    assert captured[-1][1:] == ("-a", "bob", "-w")


def test_start_server(server: Server) -> None:
    """Test Server.start_server() runs without error."""
    server.new_session(session_name="startsvr_test")
    server.start_server()  # idempotent — already running


def test_bind_unbind_key(server: Server) -> None:
    """Test Server.bind_key() and unbind_key() cycle."""
    server.new_session(session_name="bind_test")

    server.bind_key("F12", "display-message bound", key_table="root")

    # Verify binding exists
    keys = server.list_keys(key_table="root")
    assert any("F12" in line for line in keys)

    # Unbind
    server.unbind_key("F12", key_table="root")

    # Verify binding gone
    keys = server.list_keys(key_table="root")
    assert not any("F12" in line and "display-message" in line for line in keys)


def test_bind_key_forwards_one_key(
    server: Server, session: Session, tmp_path: pathlib.Path
) -> None:
    """A bound key passes through once and another binding still runs."""
    received = tmp_path / "received"
    raw_pane(session, received)
    server.bind_key("g", "send-keys replaced", key_table="root")
    server.bind_key("x", "send-keys done", key_table="root")
    server.bind_key("g", Forward.Key, key_table="root")

    with attached_terminal(server, session, drain_output=True) as (_, terminal):
        os.write(terminal, b"gx")
        retry_until(lambda: received.read_bytes().endswith(b"done"))
    assert received.read_bytes() == b"gdone"


def test_bind_key_forwards_click_without_moving_focus(
    server: Server, session: Session, tmp_path: pathlib.Path
) -> None:
    """The clicked application receives the press while the right pane stays active."""
    received = tmp_path / "received"
    left = raw_pane(session, received, mouse=True)
    right = left.split(direction=PaneDirection.Right, attach=True)
    server.cmd("set-option", "-g", "mouse", "off")
    server.bind_key("MouseDown1Pane", Forward.Mouse, key_table="root")
    assert server.cmd("show-options", "-gv", "mouse").stdout == ["off"]

    server.cmd("set-option", "-g", "mouse", "on")
    click = b"\x1b[<0;4;2M"  # SGR left press at column 4, row 2.
    with attached_terminal(server, session, drain_output=True) as (_, terminal):
        standalone = server.cmd("send-keys", "-M")
        assert standalone.returncode != 0
        assert standalone.stderr == ["no mouse target"]
        os.write(terminal, click)
        retry_until(lambda: received.read_bytes() == click)
        assert session.active_pane == right

    server.bind_key("MouseDown1Pane", "set-option -g @clicked yes", key_table="root")
    with attached_terminal(server, session, drain_output=True) as (_, terminal):
        os.write(terminal, click)
        retry_until(
            lambda: server.cmd("show-options", "-gqv", "@clicked").stdout == ["yes"]
        )
        left.send_keys("x", enter=False)
        retry_until(lambda: received.read_bytes().endswith(b"x"))
    assert received.read_bytes() == click + b"x"


def test_list_keys(server: Server) -> None:
    """Test Server.list_keys() returns key bindings."""
    server.new_session(session_name="listkeys_test")
    result = server.list_keys()
    assert isinstance(result, list)
    assert len(result) > 0  # default bindings exist


def test_list_keys_format(server: Server) -> None:
    """Server.list_keys(format_=...) applies -F on tmux 3.7+; warns below."""
    from tests.tmux_client import client_gte

    server.new_session(session_name="listkeys_fmt")
    if client_gte("3.7"):
        result = server.list_keys(format_="fmt")
        assert result
        assert all(line == "fmt" for line in result)
    else:
        with pytest.warns(UserWarning, match=r"format requires tmux 3.7"):
            server.list_keys(format_="fmt")


def test_list_commands(server: Server) -> None:
    """Test Server.list_commands() returns command listing."""
    server.new_session(session_name="listcmds_test")

    # All commands
    result = server.list_commands()
    assert len(result) > 50  # tmux has many commands

    # Filtered
    result = server.list_commands(command_name="send-keys")
    assert len(result) >= 1
    assert "send-keys" in result[0]


def test_show_messages(
    control_mode: t.Callable[..., t.Any],
    server: Server,
) -> None:
    """Test Server.show_messages() returns message log.

    ``tmux show-messages`` resolves the log against a target client
    (see ``cmd-show-messages.c``). In headless CI no client is
    attached, so spawn one via :func:`control_mode` and target it.
    """
    with control_mode() as ctl:
        result = server.show_messages(target_client=ctl.client_name)
    assert isinstance(result, list)


def test_show_messages_terminals_jobs(server: Server) -> None:
    """Test Server.show_messages(terminals=...) and (jobs=...) work clientless.

    tmux 3.6 added ``CMD_CLIENT_CANFAIL`` to ``cmd_show_messages_entry``
    (upstream commit b52dcff7, "Allow show-messages to work without a
    client"). On earlier tmux versions the command queue rejects the
    invocation with ``no current client`` before
    :c:func:`cmd_show_messages_exec` can take the ``-T``/``-J``
    early-return paths, so this clientless codepath is unreachable.
    """
    from tests.tmux_client import client_gte

    if not client_gte("3.6"):
        pytest.skip("show-messages -T/-J without a client requires tmux 3.6+")

    server.new_session(session_name="showmsg_alt_test")

    terminals = server.show_messages(terminals=True)
    assert isinstance(terminals, list)

    jobs = server.show_messages(jobs=True)
    assert isinstance(jobs, list)


def test_show_prompt_history(server: Server) -> None:
    """Test Server.show_prompt_history() returns history."""
    server.new_session(session_name="showph_test")
    result = server.show_prompt_history()
    assert isinstance(result, list)


def test_clear_prompt_history(server: Server) -> None:
    """Test Server.clear_prompt_history() clears history."""
    server.new_session(session_name="clearph_test")
    server.clear_prompt_history()
    # Verify specific type can be cleared
    server.clear_prompt_history(prompt_type="command")


def test_wait_for_set_flag(server: Server) -> None:
    """Test Server.wait_for() with set_flag."""
    server.new_session(session_name="wait_test")
    # Just set the flag — should not block or error
    server.wait_for("test_channel_set", set_flag=True)


def test_run_shell_refuses_only_captured_output(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Below the output capability, only a captured foreground command raises.

    The table entry's release is raised above any tmux to stand in for tmux
    3.3a or 3.4, which send foreground output to the pane's copy mode.
    """
    from libtmux._internal.support import capabilities

    entry = capabilities.get("run-shell-output-in-copy-mode")
    monkeypatch.setitem(
        capabilities._BY_ID, entry.id, dataclasses.replace(entry, since="99.0")
    )
    server = session.server
    pane = session.active_pane
    assert pane is not None

    with pytest.raises(exc.VersionTooLow, match="run_shell output requires tmux"):
        server.run_shell("echo captured")

    assert server.run_shell("true", background=True) is None
    assert server.run_shell("display-message -p tmux", as_tmux_command=True) == ["tmux"]
    assert server.run_shell("true", target_pane=pane.pane_id) == []


def test_run_shell_basic(server: Server) -> None:
    """Test Server.run_shell() executes command and returns output."""
    from tests.tmux_client import client_gte

    if not client_gte(capability_since("run-shell-output-in-copy-mode")):
        pytest.skip("run_shell returns output from tmux 3.5")

    server.new_session(session_name="run_shell_test")
    result = server.run_shell("echo hello_from_run_shell")
    assert result is not None
    assert any("hello_from_run_shell" in line for line in result)


def test_run_shell_background(server: Server) -> None:
    """Test Server.run_shell() in background mode."""
    server.new_session(session_name="run_shell_bg_test")
    result = server.run_shell("echo bg_test", background=True)
    assert result is None


def test_run_shell_cwd(server: Server, tmp_path: pathlib.Path) -> None:
    """``cwd=`` sets the working directory for the shell command."""
    from tests.tmux_client import client_gte

    if not client_gte(capability_since("run-shell-output-in-copy-mode")):
        pytest.skip("run_shell returns output from tmux 3.5")

    server.new_session(session_name="run_shell_cwd_test")
    result = server.run_shell("pwd", cwd=tmp_path)
    assert result is not None
    assert any(str(tmp_path) in line for line in result)


def test_run_shell_show_stderr(server: Server) -> None:
    """``show_stderr=True`` captures the command's stderr into the output."""
    from tests.tmux_client import client_gte

    if not client_gte("3.6"):
        pytest.skip("run-shell -E (JOB_SHOWSTDERR) requires tmux 3.6+")

    server.new_session(session_name="run_shell_stderr_test")
    result = server.run_shell(
        "sh -c 'echo to_stdout; echo to_stderr >&2'",
        show_stderr=True,
    )
    assert result is not None
    joined = "\n".join(result)
    assert "to_stdout" in joined
    assert "to_stderr" in joined


def test_run_shell_args(server: Server) -> None:
    """``args`` fill #{1}/#{2} in the command on tmux 3.7+; warn below."""
    from tests.tmux_client import client_gte

    server.new_session(session_name="run_shell_args_test")
    if client_gte("3.7"):
        result = server.run_shell("echo #{1}-#{2}", args=["alpha", "beta"])
        assert result == ["alpha-beta"]
    else:
        with pytest.warns(UserWarning, match=r"args requires tmux 3.7"):
            server.run_shell("echo plain", args=["alpha"], background=True)


def test_run_shell_cwd_warns_on_old_tmux(
    server: Server,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """``cwd=`` emits a warning and skips ``-c`` on tmux <3.4.

    Simulates an older daemon by patching the daemon release decision.
    """
    monkeypatch.setattr(Server, "_has_gte_version", lambda *_a: False)
    server.new_session(session_name="run_shell_cwd_warn_test")
    with pytest.warns(UserWarning, match="cwd requires tmux 3.4+"):
        server.run_shell("true", cwd=tmp_path, background=True)


def test_run_shell_show_stderr_warns_on_old_tmux(
    server: Server,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``show_stderr=True`` emits a warning and skips ``-E`` on tmux <3.6.

    Simulates an older daemon by patching the daemon release decision.
    """
    monkeypatch.setattr(Server, "_has_gte_version", lambda *_a: False)
    server.new_session(session_name="run_shell_stderr_warn_test")
    with pytest.warns(UserWarning, match="show_stderr requires tmux 3.6+"):
        server.run_shell("true", show_stderr=True, background=True)


class BufferCase(t.NamedTuple):
    """Test case for buffer operations."""

    test_id: str
    data: str
    buffer_name: str | None
    append: bool | None
    expected_content: str


BUFFER_CASES: list[BufferCase] = [
    BufferCase(
        test_id="set_show_default",
        data="hello_buf",
        buffer_name=None,
        append=None,
        expected_content="hello_buf",
    ),
    BufferCase(
        test_id="set_show_named",
        data="named_data",
        buffer_name="mybuf",
        append=None,
        expected_content="named_data",
    ),
    BufferCase(
        test_id="set_show_append",
        # set_buffer() called twice in the test body for this case;
        # the first sets "first", the second appends "_second".
        data="_second",
        buffer_name="append_test",
        append=True,
        expected_content="first_second",
    ),
]


@pytest.mark.parametrize(
    list(BufferCase._fields),
    BUFFER_CASES,
    ids=[c.test_id for c in BUFFER_CASES],
)
def test_buffer_set_show(
    test_id: str,
    data: str,
    buffer_name: str | None,
    append: bool | None,
    expected_content: str,
    server: Server,
) -> None:
    """Test Server.set_buffer() and show_buffer() cycle."""
    server.new_session(session_name=f"buf_{test_id}")
    kwargs: dict[str, t.Any] = {}
    if buffer_name is not None:
        kwargs["buffer_name"] = buffer_name

    if append:
        # Seed the buffer with "first" so the appended *data* concatenates.
        server.set_buffer("first", buffer_name=buffer_name)
        kwargs["append"] = True

    server.set_buffer(data, **kwargs)
    result = server.show_buffer(buffer_name=buffer_name)
    assert result == expected_content


def test_buffer_delete(server: Server) -> None:
    """Test Server.delete_buffer()."""
    server.new_session(session_name="buf_delete")
    server.set_buffer("to_delete", buffer_name="del_buf")
    # Verify it exists
    assert server.show_buffer(buffer_name="del_buf") == "to_delete"

    # Delete it
    server.delete_buffer(buffer_name="del_buf")

    # Verify it's gone — show-buffer should raise
    with pytest.raises(exc.LibTmuxException):
        server.show_buffer(buffer_name="del_buf")


def test_buffer_save_load(server: Server, tmp_path: pathlib.Path) -> None:
    """Test Server.save_buffer() and load_buffer() cycle."""
    server.new_session(session_name="buf_saveload")

    # Set and save
    server.set_buffer("save_test_data")
    buf_file = tmp_path / "saved_buf.txt"
    server.save_buffer(buf_file)

    # Verify file content
    assert buf_file.read_text() == "save_test_data"

    # Load into a named buffer
    server.load_buffer(buf_file, buffer_name="loaded_buf")
    assert server.show_buffer(buffer_name="loaded_buf") == "save_test_data"


def test_buffer_save_append(server: Server, tmp_path: pathlib.Path) -> None:
    """Test Server.save_buffer() with append flag."""
    server.new_session(session_name="buf_saveappend")

    buf_file = tmp_path / "append_buf.txt"

    server.set_buffer("first_line", buffer_name="app1")
    server.save_buffer(buf_file, buffer_name="app1")

    server.set_buffer("second_line", buffer_name="app2")
    server.save_buffer(buf_file, buffer_name="app2", append=True)

    content = buf_file.read_text()
    assert "first_line" in content
    assert "second_line" in content


def test_list_buffers(server: Server) -> None:
    """Test Server.list_buffers()."""
    server.new_session(session_name="buf_list")
    server.set_buffer("buf_a", buffer_name="list_a")
    server.set_buffer("buf_b", buffer_name="list_b")

    result = server.list_buffers()
    assert len(result) >= 2


def test_list_buffers_format_returns_raw_names(server: Server) -> None:
    """``format_string`` projects raw names instead of the default template."""
    server.new_session(session_name="buf_format")
    server.set_buffer("payload_a", buffer_name="fmt_a")
    server.set_buffer("payload_b", buffer_name="fmt_b")

    names = server.list_buffers(format_string="#{buffer_name}")

    assert "fmt_a" in names
    assert "fmt_b" in names
    # Default template would contain "bytes:" — raw projection must not.
    assert not any("bytes:" in line for line in names)


def test_list_buffers_filter_pushes_predicate_into_tmux(server: Server) -> None:
    """``filter=`` pushes the match into tmux's format engine (-f flag).

    Only names matching the predicate come back from tmux; no Python-side
    post-filter is needed.
    """
    server.new_session(session_name="buf_filter")
    server.set_buffer("keep_me", buffer_name="gap6match_alpha")
    server.set_buffer("keep_me", buffer_name="gap6match_beta")
    server.set_buffer("drop_me", buffer_name="gap6miss_one")

    matches = server.list_buffers(
        format_string="#{buffer_name}",
        filter="#{m:gap6match_*,#{buffer_name}}",
    )

    assert sorted(matches) == ["gap6match_alpha", "gap6match_beta"]


def test_server_search_sessions_filter(server: Server) -> None:
    """``Server.list_sessions(filter=...)`` returns only matching sessions."""
    server.new_session(session_name="gap7_keep_alpha")
    server.new_session(session_name="gap7_keep_beta")
    server.new_session(session_name="other_drop")

    matches = server.search_sessions(filter="#{m:gap7_*,#{session_name}}")
    names = sorted(s.session_name for s in matches if s.session_name)
    assert names == ["gap7_keep_alpha", "gap7_keep_beta"]


def test_server_search_windows_filter(server: Server) -> None:
    """``Server.list_windows(filter=...)`` returns only matching windows."""
    sess = server.new_session(session_name="gap7_win_demo")
    sess.new_window(window_name="gap7_target")
    sess.new_window(window_name="other_window")

    matches = server.search_windows(filter="#{m:gap7_*,#{window_name}}")
    names = sorted(w.window_name for w in matches if w.window_name)
    # Catch-all base window starts at name 'gap7_win_demo' (matches gap7_*),
    # so we expect both the original and the new gap7_target.
    assert "gap7_target" in names
    assert "other_window" not in names


def test_server_search_panes_filter_by_id(server: Server) -> None:
    """``Server.list_panes(filter=...)`` returns only the pane id we asked for."""
    sess = server.new_session(session_name="gap7_pane_demo")
    target = sess.active_window.split()

    matches = server.search_panes(filter=f"#{{m:{target.pane_id},#{{pane_id}}}}")
    assert [p.pane_id for p in matches] == [target.pane_id]


@pytest.mark.parametrize(
    ("accessor", "list_cmd"),
    [
        ("sessions", "list-sessions"),
        ("attached_sessions", "list-sessions"),
        ("clients", "list-clients"),
    ],
)
def test_lenient_list_accessors_log_and_return_empty(
    server: Server,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    accessor: str,
    list_cmd: str,
) -> None:
    """Lenient list accessors log once where they swallow a tmux failure."""
    stderr = [f"simulated list failure {index}" for index in range(125)]
    sentinel = exc.LibTmuxException("\n".join(stderr))

    def _boom(**_: object) -> list[dict[str, str]]:
        raise sentinel

    monkeypatch.setattr("libtmux.server.fetch_objs", _boom)
    with caplog.at_level(logging.ERROR, logger="libtmux.server"):
        assert list(getattr(server, accessor)) == []

    records = [record for record in caplog.records if record.levelno == logging.ERROR]
    assert len(records) == 1
    record = t.cast(t.Any, records[0])
    assert record.tmux_subcommand == list_cmd
    assert record.tmux_socket == server.socket_name
    assert record.tmux_stderr_len == len(stderr)
    assert record.tmux_stderr == stderr[:100]
    assert record.funcName == ("clients" if accessor == "clients" else "sessions")


def test_server_search_sessions_propagates_errors(
    server: Server,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``Server.search_sessions`` re-raises tmux errors instead of swallowing them.

    Mirrors the clients-propagation contract: errors are surfaced, not
    buried as an empty QueryList that's indistinguishable from "filter
    matched nothing".
    """
    sentinel = exc.LibTmuxException("simulated list-sessions failure")

    def _boom(**_: object) -> list[dict[str, str]]:
        raise sentinel

    monkeypatch.setattr("libtmux.server.fetch_objs", _boom)
    with pytest.raises(exc.LibTmuxException, match="simulated list-sessions failure"):
        server.search_sessions(filter="#{m:keep_*,#{session_name}}")


def test_server_sessions_missing_socket_returns_empty(tmp_path: pathlib.Path) -> None:
    """A not-yet-created tmux socket preserves the empty-list contract."""
    missing_server = Server(socket_path=tmp_path / "missing.sock")

    assert list(missing_server.sessions) == []


def test_server_sessions_permission_error_returns_empty(
    server: Server,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Connection errors are absorbed into the empty-list contract too."""
    sentinel = exc.LibTmuxException(
        "error connecting to /root/libtmux-review.sock (Permission denied)"
    )

    def _boom(**_: object) -> list[dict[str, str]]:
        raise sentinel

    monkeypatch.setattr("libtmux.server.fetch_objs", _boom)
    assert list(server.sessions) == []


def test_if_shell_true(server: Server) -> None:
    """Test Server.if_shell() with true condition."""
    server.new_session(session_name="ifshell_test")
    server.if_shell("true", "set -g @if_test_true yes")

    result = server.cmd("show-options", "-gv", "@if_test_true")
    assert result.stdout[0] == "yes"


def test_if_shell_false_with_else(server: Server) -> None:
    """Test Server.if_shell() with false condition and else branch."""
    server.new_session(session_name="ifshell_else")
    server.if_shell(
        "false",
        "set -g @if_else_test yes",
        else_command="set -g @if_else_test no",
    )

    result = server.cmd("show-options", "-gv", "@if_else_test")
    assert result.stdout[0] == "no"


def test_source_file(server: Server, tmp_path: pathlib.Path) -> None:
    """Test Server.source_file() sources a config file."""
    server.new_session(session_name="source_test")

    conf = tmp_path / "source_test.conf"
    conf.write_text("set -g @source_test_opt yes\n")

    server.source_file(conf)

    # Verify the option was set
    result = server.cmd("show-options", "-gv", "@source_test_opt")
    assert result.stdout[0] == "yes"


def test_source_file_quiet(server: Server) -> None:
    """Test Server.source_file() with quiet flag ignores missing files."""
    server.new_session(session_name="source_quiet")

    # Non-existent file with quiet should not raise
    server.source_file("/nonexistent/path.conf", quiet=True)


def test_list_clients(server: Server) -> None:
    """Test Server.list_clients() returns list without error."""
    server.new_session(session_name="list_clients_test")
    result = server.list_clients()
    assert isinstance(result, list)


def _remaining_client(server: Server) -> str:
    """Wait for detached clients to disappear from the daemon's list."""
    names: list[str] = []

    def one_left() -> bool:
        nonlocal names
        result = server.cmd("list-clients", "-F", "#{client_name}")
        names = result.stdout
        return result.returncode == 0 and len(names) == 1

    retry_until(one_left, seconds=2, raises=True)
    return names[0]


def test_detach_client_target_client_spans_sessions(
    control_mode: t.Callable[..., t.Any],
    server: Server,
    session: Session,
) -> None:
    """``Server.detach_client(target_client=...)`` resolves names server-wide.

    tmux's ``detach-client -t`` resolves the client over the global client
    list (``cmd-find.c``), not within any session scope. The named client
    can therefore be attached to any session — that is the reason this
    method lives on ``Server`` rather than ``Session``.
    """
    other_session = server.new_session(session_name="detach_other_t")
    OtherControlMode = functools.partial(
        ControlMode,
        server=server,
        session=other_session,
    )

    with control_mode(), OtherControlMode() as elsewhere:
        before = server.cmd("list-clients", "-F", "#{client_name}").stdout
        assert len(before) == 2
        assert elsewhere.client_name in before

        server.detach_client(target_client=elsewhere.client_name)

        assert _remaining_client(server) != elsewhere.client_name


def test_detach_client_no_target_uses_active(
    control_mode: t.Callable[..., t.Any],
    server: Server,
) -> None:
    """``Server.detach_client()`` without ``-t`` falls back to active client."""
    with control_mode(), control_mode():
        before = server.cmd("list-clients", "-F", "#{client_name}").stdout
        assert len(before) == 2

        server.detach_client()

        assert _remaining_client(server) in before


def test_detach_all_clients_keep_client_spans_sessions(
    control_mode: t.Callable[..., t.Any],
    server: Server,
    session: Session,
) -> None:
    """``Server.detach_all_clients(keep_client=...)`` is server-wide.

    Unlike ``Session.detach_client``, ``-a`` ignores session boundaries:
    a client attached to a different session must also be detached.
    """
    other_session = server.new_session(session_name="detach_all_other")
    OtherControlMode = functools.partial(
        ControlMode,
        server=server,
        session=other_session,
    )

    with control_mode() as keep, control_mode(), OtherControlMode():
        before = server.cmd("list-clients", "-F", "#{client_name}").stdout
        assert len(before) == 3

        server.detach_all_clients(keep_client=keep.client_name)

        assert _remaining_client(server) == keep.client_name


def test_detach_all_clients_no_keep_preserves_one(
    control_mode: t.Callable[..., t.Any],
    server: Server,
) -> None:
    """``-a`` without ``-t`` preserves tmux's most-recently-active client."""
    with control_mode(), control_mode():
        before = server.cmd("list-clients", "-F", "#{client_name}").stdout
        assert len(before) == 2

        server.detach_all_clients()

        assert _remaining_client(server) in before


def test_new_session_client_flags(
    server: Server,
) -> None:
    """Test Server.new_session() with client_flags flag."""
    session = server.new_session(
        session_name="flags_test",
        client_flags="no-output",
    )
    assert session.session_name == "flags_test"


class ServerDisplayMessageCase(t.NamedTuple):
    """Test case for Server.display_message() flag variations."""

    test_id: str
    cmd: str
    kwargs: dict[str, t.Any]
    expected_in_output: str | None
    min_tmux_version: str | None


SERVER_DISPLAY_MESSAGE_CASES: list[ServerDisplayMessageCase] = [
    ServerDisplayMessageCase(
        test_id="version",
        cmd="#{version}",
        kwargs={"get_text": True},
        expected_in_output=".",
        min_tmux_version=None,
    ),
    ServerDisplayMessageCase(
        test_id="socket_path_format_string",
        cmd="",
        kwargs={"get_text": True, "format_string": "#{socket_path}"},
        expected_in_output="/",
        min_tmux_version=None,
    ),
    ServerDisplayMessageCase(
        test_id="all_formats",
        cmd="",
        kwargs={"get_text": True, "all_formats": True},
        expected_in_output="session_name",
        min_tmux_version=None,
    ),
    ServerDisplayMessageCase(
        test_id="no_expand_literal",
        cmd="#{version}",
        kwargs={"get_text": True, "no_expand": True},
        expected_in_output="#{version}",
        min_tmux_version="3.4",
    ),
]


@pytest.mark.parametrize(
    list(ServerDisplayMessageCase._fields),
    SERVER_DISPLAY_MESSAGE_CASES,
    ids=[c.test_id for c in SERVER_DISPLAY_MESSAGE_CASES],
)
def test_server_display_message_flags(
    test_id: str,
    cmd: str,
    kwargs: dict[str, t.Any],
    expected_in_output: str | None,
    min_tmux_version: str | None,
    control_mode: t.Callable[..., t.Any],
    server: Server,
) -> None:
    """Server.display_message() resolves server-scoped formats without a pane.

    tmux dispatches ``display-message -p`` output through a client; the wrapper
    omits ``-t <pane-id>`` but still needs a client to receive stdout. The
    headless test environment provides one via :class:`ControlMode`.
    """
    from tests.tmux_client import client_gte

    if min_tmux_version and not client_gte(min_tmux_version):
        pytest.skip(f"Requires tmux {min_tmux_version}+")

    with control_mode() as ctl:
        call_kwargs = dict(kwargs)
        call_kwargs.setdefault("target_client", ctl.client_name)
        result = server.display_message(cmd, **call_kwargs)

    if expected_in_output is not None:
        assert result is not None
        output = "\n".join(result)
        assert expected_in_output in output


def test_server_display_message_no_text_returns_none(
    control_mode: t.Callable[..., t.Any],
    server: Server,
) -> None:
    """Without ``get_text=True`` the call renders to status line and returns None."""
    with control_mode() as ctl:
        result = server.display_message(
            "hi from libtmux", target_client=ctl.client_name
        )
    assert result is None


def test_server_display_message_target_client(
    control_mode: t.Callable[..., t.Any],
    server: Server,
) -> None:
    """``target_client`` is plumbed through as ``-c``; get_text=True returns stdout."""
    with control_mode() as ctl:
        result = server.display_message(
            "#{version}", get_text=True, target_client=ctl.client_name
        )
    assert isinstance(result, list)
    assert len(result) == 1
    assert result[0].strip() != ""


def test_server_display_message_warns_on_tmux_error(
    server: Server,
    session: Session,
) -> None:
    """Tmux stderr on ``display-message`` surfaces as a :class:`UserWarning`.

    Passing ``cmd`` and ``format_string`` together is rejected by tmux's
    argument parser with stderr ``only one of -F or argument must be
    given``. The wrapper must surface that to the caller without silently
    swallowing it.
    """
    with pytest.warns(UserWarning, match="only one of -F or argument"):
        server.display_message("x", get_text=True, format_string="#{version}")


def test_set_buffer_data_starting_with_a_dash(session: Session) -> None:
    """Buffer data that starts with ``-`` is stored, not read as a flag."""
    server = session.server

    server.set_buffer("-a", buffer_name="dash_data")

    assert server.show_buffer(buffer_name="dash_data") == "-a"


def test_run_shell_command_starting_with_a_dash(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A shell command that starts with ``-`` follows ``--`` in the argv.

    ``Server.cmd`` is replaced to read the argv: what a shell does with a
    command line that starts with ``-`` depends on the shell.
    """
    from libtmux._internal.support import capabilities

    # Only the argv is under test, so tmux 3.3a and 3.4 must not refuse first.
    entry = capabilities.get("run-shell-output-in-copy-mode")
    monkeypatch.setitem(
        capabilities._BY_ID, entry.id, dataclasses.replace(entry, since="1.0")
    )
    server = session.server
    seen: list[tuple[CmdArg, ...]] = []

    def record(
        cmd: str,
        *args: CmdArg,
        target: str | int | None = None,
    ) -> tmux_cmd:
        seen.append((cmd, *args))
        return real_cmd("display-message", "-p", "", target=target)

    real_cmd = server.cmd
    monkeypatch.setattr(server, "cmd", record)

    server.run_shell("-b")

    assert seen == [("run-shell", "--", "-b")]


@pytest.fixture
def default_umask() -> t.Iterator[None]:
    """Run a test under the common ``022`` umask, then restore the old one."""
    previous = os.umask(0o022)
    try:
        yield
    finally:
        os.umask(previous)


@pytest.mark.usefixtures("default_umask")
def test_save_buffer_creates_an_owner_only_file(
    session: Session,
    tmp_path: pathlib.Path,
) -> None:
    """A file ``save_buffer`` creates is readable by its owner only."""
    destination = tmp_path / "buffer.txt"
    session.server.set_buffer("private text", buffer_name="private")

    session.server.save_buffer(destination, buffer_name="private")

    assert destination.read_text() == "private text"
    assert stat.S_IMODE(destination.stat().st_mode) == 0o600


@pytest.mark.usefixtures("default_umask")
def test_save_buffer_keeps_the_mode_of_an_existing_file(
    session: Session,
    tmp_path: pathlib.Path,
) -> None:
    """Overwriting a file leaves the permissions its owner chose."""
    destination = tmp_path / "shared.txt"
    destination.write_text("old")
    destination.chmod(0o644)
    session.server.set_buffer("new text", buffer_name="shared")

    session.server.save_buffer(destination, buffer_name="shared")

    assert destination.read_text() == "new text"
    assert stat.S_IMODE(destination.stat().st_mode) == 0o644


def test_save_buffer_leaves_no_file_when_tmux_fails(
    session: Session,
    tmp_path: pathlib.Path,
) -> None:
    """A failed save does not leave an empty file behind."""
    destination = tmp_path / "missing.txt"

    with pytest.raises(exc.LibTmuxException, match="no buffer"):
        session.server.save_buffer(destination, buffer_name="no-such-buffer")

    assert not destination.exists()


def _future_warnings(recwarn: pytest.WarningsRecorder) -> list[warnings.WarningMessage]:
    return [w for w in recwarn if issubclass(w.category, FutureWarning)]


def test_kill_session_exact_true_ignores_prefix(server: Server) -> None:
    """``exact=True`` sends ``=name``, so ``foo`` does not kill ``foobar``."""
    server.new_session(session_name="foobar")
    server.new_session(session_name="keeper")

    with pytest.raises(exc.LibTmuxException):
        server.kill_session("foo", exact=True)
    assert server.has_session("foobar")

    server.new_session(session_name="foo")
    server.kill_session("foo", exact=True)
    assert not server.has_session("foo")
    assert server.has_session("foobar")


def test_kill_session_prefix_match_warns(server: Server) -> None:
    """A bare name that only prefix-matches still works, and warns."""
    server.new_session(session_name="foobar")
    server.new_session(session_name="keeper")

    with pytest.warns(
        FutureWarning, match=r"'foo' matches by prefix or pattern"
    ) as record:
        server.kill_session("foo")
    assert not server.has_session("foobar")
    assert record[0].filename == __file__


def test_kill_session_glob_match_warns(server: Server) -> None:
    """An ``fnmatch(3)`` pattern is the other documented bare-name form."""
    server.new_session(session_name="build-1")
    server.new_session(session_name="keeper")

    with pytest.warns(FutureWarning, match="matches by prefix or pattern"):
        server.kill_session("build-*")
    assert not server.has_session("build-1")


def test_kill_session_exact_false_keeps_prefix_silently(
    server: Server,
    recwarn: pytest.WarningsRecorder,
) -> None:
    """``exact=False`` is the explicit way to keep tmux matching, with no warning."""
    server.new_session(session_name="foobar")
    server.new_session(session_name="keeper")

    server.kill_session("foo", exact=False)
    assert not server.has_session("foobar")
    assert not _future_warnings(recwarn)


@pytest.mark.parametrize("by", ["exact_name", "id", "no_match"])
def test_kill_session_does_not_warn_when_nothing_changes(
    server: Server,
    recwarn: pytest.WarningsRecorder,
    by: str,
) -> None:
    """An exact name, an id, or a name tmux rejects anyway never warns."""
    session = server.new_session(session_name="foo")
    server.new_session(session_name="foobar")

    if by == "no_match":
        with pytest.raises(exc.LibTmuxException):
            server.kill_session("zzz")
        assert not _future_warnings(recwarn)
        return

    target = "foo" if by == "exact_name" else session.session_id
    assert target is not None
    server.kill_session(target)
    assert not server.has_session("foo")
    assert server.has_session("foobar")
    assert not _future_warnings(recwarn)


@pytest.mark.parametrize("exact", [None, True, False])
def test_kill_session_keeps_a_trailing_separator(
    server: Server, exact: bool | None
) -> None:
    """``worker;`` names its own session, not the ``worker`` beside it."""
    server.new_session("worker;")
    server.new_session("worker")

    server.kill_session("worker;", exact=exact)

    assert [session.session_name for session in server.sessions] == ["worker"]


@pytest.mark.parametrize("method", ["switch_client", "attach_session"])
def test_client_session_target_exact(
    server: Server,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
) -> None:
    """``exact=True`` sends ``=name`` and ``exact=False`` sends the bare name.

    Both calls need an attached client, so the test stubs ``cmd`` to record
    the target instead of running tmux.
    """
    seen: list[str | None] = []

    def fake_cmd(
        cmd: str, *args: object, target: str | None = None, **kwargs: object
    ) -> object:
        seen.append(target)
        raise exc.LibTmuxException(cmd)

    monkeypatch.setattr(server, "cmd", fake_cmd)
    for name in ("foo", "foo;"):
        for exact in (True, False):
            with pytest.raises(exc.LibTmuxException):
                getattr(server, method)(name, exact=exact)
    assert seen == ["=foo", "foo", "=foo\\;", "foo\\;"]


@pytest.mark.parametrize("method", ["switch_client", "attach_session"])
def test_client_session_prefix_match_warns(server: Server, method: str) -> None:
    """The default warns for a prefix match before tmux reports no client."""
    server.new_session(session_name="foobar")

    with (
        pytest.warns(FutureWarning, match="matches by prefix or pattern"),
        pytest.raises(exc.LibTmuxException),
    ):
        getattr(server, method)("foo")


@pytest.mark.parametrize("name", ["worker", "worker;", "a,b}#{pid}", "50%d", "=a"])
def test_new_session_replaces_the_last_session_on_the_same_daemon(
    server: Server, name: str
) -> None:
    """A separate kill can make the last session's daemon exit during creation."""
    original = server.new_session(name)
    replacement = server.new_session(name, kill_session=True)
    assert replacement.pid == original.pid
    assert replacement.session_id != original.session_id
    assert replacement.session_name == name
    assert server.has_session_strict(name)


def test_new_session_kill_session_matches_name_exactly(
    server: Server,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``new_session(kill_session=True)`` never kills a prefix-matching session.

    ``has_session`` is stubbed to report the name as taken, which is what a
    session ending right after the check looks like. Creation then proceeds
    without touching ``foobar``.
    """
    foobar = server.new_session(session_name="foobar")
    monkeypatch.setattr(server, "has_session", lambda *a, **k: True)

    server.new_session(session_name="foo", kill_session=True)
    foobar.refresh()
    assert foobar.session_name == "foobar"


def test_new_session_compares_an_id_shaped_name_literally(server: Server) -> None:
    """A name such as ``$1`` never stands for the session with that ID."""
    other = server.new_session("other")
    name = other.session_id
    assert name is not None

    named = server.new_session(name)
    assert named.session_name == name
    with pytest.raises(exc.TmuxSessionExists):
        server.new_session(name)

    replacement = server.new_session(name, kill_session=True)
    assert replacement.session_name == name
    other.refresh()
    assert other.session_name == "other"
    assert {s.session_id for s in server.sessions} == {
        other.session_id,
        replacement.session_id,
    }


def test_new_session_replacement_spares_the_session_of_a_client(
    control_mode: t.Callable[[], ControlMode], server: Server, session: Session
) -> None:
    """A tmux target accepts a client's name for the session it is attached to."""
    with control_mode() as client:
        created = server.new_session(client.client_name, kill_session=True)
        assert created.session_name == client.client_name
        session.refresh()


def test_failed_replacement_names_the_failing_command(
    server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The error separates a failed creation from a failed removal."""
    server.new_session("keep")
    server.new_session("worker")

    with pytest.raises(exc.LibTmuxException, match=r"^new-session: ") as error:
        server.new_session("worker", kill_session=True, x=0)
    assert error.value.subcommand == "new-session"
    assert not server.has_session_strict("worker")

    # The old session ends after its ID is read.
    monkeypatch.setattr(server, "_session_id_named", lambda _name: "$999")
    monkeypatch.setattr(server, "has_session", lambda *a, **k: True)
    with pytest.raises(exc.TmuxObjectDoesNotExist) as missing:
        server.new_session("worker", kill_session=True)
    assert missing.value.subcommand == "kill-session"
    assert not server.has_session_strict("worker")


def test_wait_for_deadline_reaps_only_its_client(
    server: Server,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing signal expires with TmuxCommandTimeout and leaves server alive."""
    server.new_session(session_name="bounded-wait", window_command="cat")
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

    monkeypatch.setattr(subprocess, "Popen", record)
    with pytest.raises(exc.TmuxCommandTimeout, match="never-signalled") as caught:
        server.wait_for("never-signalled", timeout=0.05)
    assert caught.value.__cause__ is None
    assert caught.value.timeout == 0.05
    assert caught.value.argv[-2:] == ("wait-for", "never-signalled")
    assert len(processes) == 1
    process = processes[0]
    assert process.returncode is not None
    assert process.stdout is not None and process.stdout.closed
    assert process.stderr is not None and process.stderr.closed
    assert server.cmd("display-message", "-p", "still-alive").stdout == ["still-alive"]


@pytest.mark.parametrize("timeout", [0.5, sys.float_info.max])
def test_wait_for_deadline_consumes_a_remembered_signal(
    server: Server,
    timeout: float,
) -> None:
    """A signal sent first is consumed with an ordinary or large finite bound."""
    server.new_session(session_name="remembered", window_command="cat")
    server.wait_for("remembered-signal", set_flag=True)
    server.wait_for("remembered-signal", timeout=timeout)


@pytest.mark.parametrize("bad_timeout", [True, False, "1"])
def test_wait_for_non_numeric_timeout_refuses_before_popen(
    monkeypatch: pytest.MonkeyPatch,
    bad_timeout: object,
) -> None:
    """Non-numeric wait_for timeouts raise TypeError before spawning tmux."""

    def refuse_spawn(*_args: object, **_kwargs: object) -> t.NoReturn:
        msg = "invalid timeout reached subprocess.Popen"
        raise AssertionError(msg)

    monkeypatch.setattr(subprocess, "Popen", refuse_spawn)
    with pytest.raises(TypeError, match="float, int, or None"):
        Server().wait_for("unused", timeout=t.cast("float", bad_timeout))


@pytest.mark.parametrize("timeout", [0, -1, float("nan"), float("inf")])
def test_wait_for_invalid_deadline_refuses_before_effects(
    monkeypatch: pytest.MonkeyPatch,
    timeout: float,
) -> None:
    """Invalid wait_for bounds raise ValueError without starting a tmux client."""

    def refuse_spawn(*_args: object, **_kwargs: object) -> t.NoReturn:
        msg = "invalid deadline reached subprocess.Popen"
        raise AssertionError(msg)

    monkeypatch.setattr(subprocess, "Popen", refuse_spawn)
    with pytest.raises(ValueError, match="positive finite"):
        Server().wait_for("unused", timeout=timeout)


@pytest.mark.parametrize("flag", ["lock", "unlock", "set_flag"])
def test_wait_for_deadline_refuses_channel_mutation_flags(
    monkeypatch: pytest.MonkeyPatch,
    flag: str,
) -> None:
    """A bounded signal wait refuses lock, unlock, and set_flag before dispatch."""

    def refuse_spawn(*_args: object, **_kwargs: object) -> t.NoReturn:
        msg = "mutation flag with timeout reached subprocess.Popen"
        raise AssertionError(msg)

    monkeypatch.setattr(subprocess, "Popen", refuse_spawn)
    kwargs: dict[str, t.Any] = {flag: True}
    with pytest.raises(ValueError, match="timeout bounds only an ordinary signal wait"):
        Server(tmux_bin="/not-an-executable").wait_for(
            "unused",
            timeout=0.5,
            **kwargs,
        )


def test_wait_for_preserves_legacy_subclass_and_checks_timeout_param() -> None:
    """wait_for omits timeout on legacy Server.cmd and rejects timeout=0.5."""
    calls: list[tuple[str, tuple[t.Any, ...], dict[str, t.Any]]] = []

    class RoutedServer(Server):
        def cmd(self, cmd: str, *args: object, **kwargs: object) -> tmux_cmd:
            calls.append((cmd, args, dict(kwargs)))
            return t.cast("tmux_cmd", types.SimpleNamespace(stderr=[]))

    routed = RoutedServer(tmux_bin="/not-an-executable")
    routed.wait_for("channel", lock=True)
    assert calls == [("wait-for", ("-L", "channel"), {})]
    with pytest.raises(NotImplementedError, match="explicit timeout"):
        routed.wait_for("unused", timeout=0.5)
    assert len(calls) == 1


def test_wait_for_deadline_receives_a_signal_after_registration(
    server: Server,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A same-invocation readiness signal precedes the native blocking wait."""
    server.new_session(session_name="registered-wait", window_command="cat")
    spawn = subprocess.Popen
    clients: list[subprocess.Popen[bytes]] = []

    def record(
        command: list[str],
        *,
        stdout: int | None = None,
        stderr: int | None = None,
    ) -> subprocess.Popen[bytes]:
        if command[-2:] != ["wait-for", "registered-main"]:
            return spawn(
                command,
                stdout=stdout,
                stderr=stderr,
            )
        prefix = command[:-2]
        client = spawn(
            [*prefix, "wait-for", "-S", "registered-armed", ";", *command[-2:]],
            stdout=stdout,
            stderr=stderr,
        )
        clients.append(client)
        try:
            subprocess.run(
                [
                    *prefix,
                    "wait-for",
                    "registered-armed",
                    ";",
                    "wait-for",
                    "-S",
                    "registered-main",
                ],
                timeout=0.5,
                check=True,
                capture_output=True,
            )
        except BaseException:
            client.kill()
            client.wait(timeout=0.5)
            if client.stdout is not None:
                client.stdout.close()
            if client.stderr is not None:
                client.stderr.close()
            raise
        return client

    monkeypatch.setattr(subprocess, "Popen", record)
    server.wait_for("registered-main", timeout=0.5)
    assert len(clients) == 1
    assert clients[0].returncode == 0


def test_wait_for_deadline_closes_a_pipe_held_after_client_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pipe holder cannot turn expiry cleanup into an unbounded post-kill drain."""
    spawn = subprocess.Popen
    clients: list[subprocess.Popen[bytes]] = []
    holders: list[subprocess.Popen[bytes]] = []

    def record(*_args: object, **_kwargs: object) -> subprocess.Popen[bytes]:
        read_fd, write_fd = os.pipe()
        try:
            client = spawn(
                [sys.executable, "-c", "import time; time.sleep(5)"],
                stdout=write_fd,
                stderr=subprocess.PIPE,
            )
            clients.append(client)
            client.stdout = os.fdopen(read_fd, "rb")
            holders.append(spawn(["cat"], stdin=subprocess.PIPE, stdout=write_fd))
        finally:
            os.close(write_fd)
        return client

    def _on_alarm(_signum: int, _frame: types.FrameType | None) -> t.NoReturn:
        msg = "post-kill cleanup hung draining a pipe held by a child process"
        raise AssertionError(msg)

    previous_handler = signal.signal(signal.SIGALRM, _on_alarm)
    signal.setitimer(signal.ITIMER_REAL, 2.0)
    monkeypatch.setattr(subprocess, "Popen", record)
    try:
        with pytest.raises(exc.TmuxCommandTimeout):
            Server(tmux_bin="unused").wait_for("absent", timeout=0.05)
        assert clients[0].returncode is not None
        assert clients[0].stdout is not None and clients[0].stdout.closed
        assert clients[0].stderr is not None and clients[0].stderr.closed
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0.0)
        signal.signal(signal.SIGALRM, previous_handler)
        for holder in holders:
            holder.kill()
            holder.wait(timeout=0.5)
            if holder.stdin is not None:
                holder.stdin.close()


def test_server_timeout_exempts_ordinary_and_lock_waits_but_bounds_signals(
    server: Server,
    hanging_tmux: tuple[str, pathlib.Path],
) -> None:
    """Server(timeout=0.2) leaves wait_for() and lock=True unbounded, bounds -S/-U."""
    server.new_session(session_name="server-timeout-wait", window_command="cat")
    assert server.socket_name is not None
    bounded = Server(socket_name=server.socket_name, timeout=0.2)

    def _delayed_signal() -> None:
        time.sleep(0.35)
        server.wait_for("slow-signal", set_flag=True)

    signaller = threading.Thread(target=_delayed_signal)
    signaller.start()
    try:
        bounded.wait_for("slow-signal")
    finally:
        signaller.join(timeout=2.0)

    server.wait_for("held-lock", lock=True)

    def _delayed_unlock() -> None:
        time.sleep(0.35)
        server.wait_for("held-lock", unlock=True)

    unlocker = threading.Thread(target=_delayed_unlock)
    unlocker.start()
    try:
        bounded.wait_for("held-lock", lock=True)
    finally:
        unlocker.join(timeout=2.0)
        server.wait_for("held-lock", unlock=True)

    binary, _pids_dir = hanging_tmux
    wedged = Server(tmux_bin=binary, timeout=0.2)
    with pytest.raises(exc.TmuxCommandTimeout):
        wedged.wait_for("wedged-signal", set_flag=True)
    with pytest.raises(exc.TmuxCommandTimeout):
        wedged.wait_for("wedged-lock", unlock=True)


@pytest.mark.parametrize(
    "accessor",
    [
        "sessions",
        "windows",
        "panes",
        "clients",
        "attached_sessions",
        "linked_sessions",
        "raise_if_dead",
    ],
)
def test_wedged_server_raises_command_timeout_instead_of_empty(
    hanging_tmux: tuple[str, pathlib.Path],
    accessor: str,
) -> None:
    """Listings and raise_if_dead propagate TmuxCommandTimeout on a wedged server."""
    binary, pids_dir = hanging_tmux
    wedged = Server(tmux_bin=binary, timeout=0.2)

    with pytest.raises(exc.TmuxCommandTimeout):
        if accessor == "linked_sessions":
            _ = Window(server=wedged, window_id="@0").linked_sessions
        elif accessor == "raise_if_dead":
            wedged.raise_if_dead()
        else:
            _ = getattr(wedged, accessor)

    pid_files = list(pids_dir.glob("*.pid"))
    assert len(pid_files) == 1
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_files[0].read_text(encoding="utf-8")), 0)


def test_wedged_server_is_alive_returns_false_quietly(
    hanging_tmux: tuple[str, pathlib.Path],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Server.is_alive() returns False on TmuxCommandTimeout without ERROR logs."""
    binary, pids_dir = hanging_tmux
    wedged = Server(tmux_bin=binary, timeout=0.2)

    with caplog.at_level(logging.ERROR, logger="libtmux"):
        assert wedged.is_alive() is False

    assert not caplog.records
    pid_files = list(pids_dir.glob("*.pid"))
    assert len(pid_files) == 1
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_files[0].read_text(encoding="utf-8")), 0)


def test_per_call_timeout_none_overrides_server_timeout(server: Server) -> None:
    """cmd(..., timeout=None) restores an unbounded wait on Server(timeout=0.2)."""
    server.new_session(session_name="override-unbounded", window_command="cat")
    assert server.socket_name is not None
    bounded = Server(socket_name=server.socket_name, timeout=0.2)

    with pytest.raises(exc.TmuxCommandTimeout):
        bounded.cmd("wait-for", "override-never")

    def _delayed_signal() -> None:
        time.sleep(0.35)
        server.wait_for("override-ch", set_flag=True)

    signaller = threading.Thread(target=_delayed_signal)
    signaller.start()
    try:
        res = bounded.cmd("wait-for", "override-ch", timeout=None)
        assert res.returncode == 0
    finally:
        signaller.join(timeout=2.0)


def test_interactive_tty_wrappers_exempt_server_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Interactive attach, new_session(attach=True), and popup pass timeout=None."""
    recorded: list[tuple[str, float | object | None]] = []
    fake_session_line = ""

    class SpyServer(Server):
        def cmd(
            self,
            cmd: str,
            *args: object,
            target: str | int | None = None,
            timeout: float | _UnsetType | None = _UNSET,
        ) -> tmux_cmd:
            recorded.append((cmd, timeout))
            stdout = [fake_session_line] if cmd == "new-session" else []
            return t.cast(
                "tmux_cmd",
                types.SimpleNamespace(stdout=stdout, stderr=[], returncode=0),
            )

    monkeypatch.setattr(Server, "_get_version", lambda _self: "3.7")
    from libtmux.neo import get_output_format
    from libtmux.session import Session as TmuxSession

    fields, _ = get_output_format("list-sessions", "3.7")
    from libtmux.formats import FORMAT_SEPARATOR

    vals = [""] * len(fields)
    vals[fields.index("session_id")] = "$1"
    vals[fields.index("session_name")] = "demo"
    fake_session_line = FORMAT_SEPARATOR.join(vals) + FORMAT_SEPARATOR

    srv = SpyServer(socket_name="tty-exempt", timeout=0.2)
    srv.attach_session("demo", exact=True)
    sess = TmuxSession(server=srv, session_id="$1")
    sess.attach()
    srv.new_session(attach=True)
    srv.new_session(attach=False)
    pane = Pane(server=srv, pane_id="%1")
    pane.display_popup(command="true")
    pane.display_popup(close_existing=True)

    assert recorded == [
        ("attach-session", None),
        ("attach-session", None),
        ("new-session", None),
        ("new-session", _UNSET),
        ("display-popup", None),
        ("display-popup", _UNSET),
    ]


def test_legacy_server_cmd_supports_high_level_unbounded_wrappers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Legacy Server.cmd(self, cmd, *args, target=None) works across high-level APIs."""
    from libtmux.formats import FORMAT_SEPARATOR
    from libtmux.neo import get_output_format
    from libtmux.session import Session as TmuxSession

    monkeypatch.setattr(Server, "_get_version", lambda _self: "3.7")
    fields, _ = get_output_format("list-sessions", "3.7")
    vals = [""] * len(fields)
    vals[fields.index("session_id")] = "$1"
    vals[fields.index("session_name")] = "demo"
    fake_session_line = FORMAT_SEPARATOR.join(vals) + FORMAT_SEPARATOR

    recorded: list[tuple[str, tuple[object, ...], str | int | None]] = []

    def legacy_cmd(
        _self: Server,
        cmd: str,
        *args: object,
        target: str | int | None = None,
    ) -> tmux_cmd:
        recorded.append((cmd, args, target))
        stdout = [fake_session_line] if cmd == "new-session" else []
        return t.cast(
            "tmux_cmd",
            types.SimpleNamespace(stdout=stdout, stderr=[], returncode=0),
        )

    LegacyServer = type("LegacyServer", (Server,), {"cmd": legacy_cmd})
    srv = LegacyServer(socket_name="legacy-high-level")
    assert srv.timeout is None
    srv.new_session(attach=False)
    srv.new_session(attach=True)
    srv.attach_session("demo", exact=True)
    srv.wait_for("ready")
    srv.wait_for("ready", set_flag=True)
    sess = TmuxSession(server=srv, session_id="$1")
    sess.attach()
    pane = Pane(server=srv, pane_id="%1")
    pane.display_popup(command="true")
    pane.display_popup(close_existing=True)

    assert [call[0] for call in recorded] == [
        "new-session",
        "new-session",
        "attach-session",
        "wait-for",
        "wait-for",
        "attach-session",
        "display-popup",
        "display-popup",
    ]


def test_custom_wildcard_server_cmd_rejects_server_timeout_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Server(timeout=...) and .timeout setter reject **kwargs cmd lacking timeout."""
    from libtmux.session import Session as TmuxSession

    class RoutedServer(Server):
        def cmd(self, cmd: str, *args: object, **kwargs: object) -> tmux_cmd:
            return t.cast("tmux_cmd", types.SimpleNamespace(stderr=[]))

    with pytest.raises(NotImplementedError, match="explicit timeout"):
        RoutedServer(socket_name="routed-init", timeout=0.5)

    routed = RoutedServer(socket_name="routed-setter")
    with pytest.raises(NotImplementedError, match="explicit timeout"):
        routed.timeout = 0.5
    assert routed.timeout is None

    stock_timed = Server(socket_name="monkeypatched-timed", timeout=0.5)
    monkeypatch.setattr(
        stock_timed,
        "cmd",
        lambda *_args, **_kwargs: types.SimpleNamespace(stderr=[]),
    )
    scoped_sess = TmuxSession(server=stock_timed, session_id="$1")
    with pytest.raises(NotImplementedError, match="explicit timeout"):
        scoped_sess.cmd("display-message", "-p", "hi")


def test_bare_server_targets_default_socket_over_inherited_tmux(
    monkeypatch: pytest.MonkeyPatch,
    recwarn: pytest.WarningsRecorder,
) -> None:
    """Bare ``Server()`` keeps inventory and ``new_session()`` on ``-L default``."""
    import tempfile

    short_root = pathlib.Path(tempfile.mkdtemp(prefix="lt840_"))
    default_tmpdir = short_root / "def"
    default_tmpdir.mkdir()
    priv_sock = short_root / "inh.sock"
    ctrl_sock = short_root / "ctl.sock"

    default_srv = Server(config_file="/dev/null")
    priv_srv = Server(socket_path=priv_sock, config_file="/dev/null")
    ctrl_srv = Server(socket_path=ctrl_sock, config_file="/dev/null")
    named_srv = Server(socket_name="lt840_named", config_file="/dev/null")

    try:
        priv_sess = priv_srv.new_session(
            session_name="inherited-sentinel",
            window_command="cat",
        )
        ctrl_srv.new_session(session_name="path-control", window_command="cat")

        with monkeypatch.context() as m:
            m.setenv("TMUX_TMPDIR", str(default_tmpdir))
            m.setenv("TMUX", f"{priv_sock},{os.getpid()},0")

            named_srv.new_session(session_name="name-control", window_command="cat")

            recwarn.clear()
            default_srv = Server(config_file="/dev/null")
            assert [w for w in recwarn if issubclass(w.category, FutureWarning)] == []
            assert default_srv._socket_args() == ["-Ldefault"]

            default_sess = default_srv.new_session(
                session_name="default-sentinel",
                window_command="cat",
            )
            # Both servers independently assign $0 to their first session.
            assert default_sess.session_id == priv_sess.session_id == "$0"

            native_default_sock = subprocess.run(
                ["tmux", "-L", "default", "display-message", "-p", "#{socket_path}"],
                check=True,
                capture_output=True,
                text=True,
                env={**os.environ, "TMUX_TMPDIR": str(default_tmpdir)},
            ).stdout.strip()

            bare = Server(config_file="/dev/null")
            assert repr(bare) == f"Server(socket_path={native_default_sock})"
            assert [s.session_name for s in bare.sessions] == ["default-sentinel"]

            created = bare.new_session(
                session_name="created-on-default",
                window_command="cat",
            )
            created_sock = created.cmd(
                "display-message",
                "-p",
                "#{socket_path}",
            ).stdout[0]
            assert created_sock == native_default_sock
            assert sorted(s.session_name or "" for s in bare.sessions) == [
                "created-on-default",
                "default-sentinel",
            ]
            assert [s.session_name for s in priv_srv.sessions] == [
                "inherited-sentinel",
            ]

            from_env_srv = Server.from_env()
            assert [s.session_name for s in from_env_srv.sessions] == [
                "inherited-sentinel",
            ]
            assert [s.session_name for s in named_srv.sessions] == ["name-control"]
            assert [s.session_name for s in ctrl_srv.sessions] == ["path-control"]
    finally:
        with monkeypatch.context() as m:
            m.setenv("TMUX_TMPDIR", str(default_tmpdir))
            if default_srv.is_alive():
                default_srv.kill()
            if named_srv.is_alive():
                named_srv.kill()
        if priv_srv.is_alive():
            priv_srv.kill()
        if ctrl_srv.is_alive():
            ctrl_srv.kill()
        shutil.rmtree(short_root, ignore_errors=True)


def test_new_session_preserves_parent_tmux_env_across_threads(
    monkeypatch: pytest.MonkeyPatch,
    server: Server,
) -> None:
    """``new_session()`` strips child ``TMUX`` without mutating ``os.environ``."""
    import threading

    sentinel_tmux = "/tmp/tmux-1000/parent-sentinel,4242,0"
    entered_popen = threading.Event()
    release_popen = threading.Event()
    observed_parent: list[str | None] = []
    captured_child_envs: list[t.Mapping[str, str] | None] = []
    real_popen = subprocess.Popen

    def synced_popen(
        cmd: list[str] | list[str | bytes],
        *,
        stdout: int,
        stderr: int,
        env: t.Mapping[str, str] | None = None,
    ) -> subprocess.Popen[bytes]:
        if "new-session" in cmd:
            captured_child_envs.append(env)
            entered_popen.set()
            assert release_popen.wait(timeout=5.0)
        return real_popen(
            cmd,
            stdout=stdout,
            stderr=stderr,
            env=env,
        )

    def inspector() -> None:
        assert entered_popen.wait(timeout=5.0)
        observed_parent.append(os.environ.get("TMUX"))
        release_popen.set()

    with monkeypatch.context() as m:
        m.setenv("TMUX", sentinel_tmux)
        m.setattr(subprocess, "Popen", synced_popen)

        worker = threading.Thread(target=inspector)
        worker.start()
        try:
            created = server.new_session(
                session_name="thread-safe-env",
                window_command="cat",
            )
        finally:
            release_popen.set()
            worker.join(timeout=5.0)

        assert created.session_name == "thread-safe-env"
        assert created.server == server
        assert repr(created.server).startswith("Server(socket_path=")
        assert observed_parent == [sentinel_tmux]
        assert os.environ.get("TMUX") == sentinel_tmux
        assert len(captured_child_envs) == 1
        assert captured_child_envs[0] is not None
        assert "TMUX" not in captured_child_envs[0]


def test_tmux_cmd_accepts_explicit_env(
    monkeypatch: pytest.MonkeyPatch,
    session: Session,
) -> None:
    """``tmux_cmd(..., env=...)`` passes an isolated child environment."""
    sentinel_tmux = "/tmp/tmux-1000/parent-only,9999,0"
    with monkeypatch.context() as m:
        m.setenv("TMUX", sentinel_tmux)
        clean_env = {k: v for k, v in os.environ.items() if k != "TMUX"}
        proc = tmux_cmd(
            *session.server._socket_args(),
            "new-session",
            "-d",
            "-P",
            "-F#{session_name}",
            "-s",
            "explicit-env-sess",
            env=clean_env,
        )
        assert proc.returncode == 0
        assert proc.stdout == ["explicit-env-sess"]
        assert os.environ.get("TMUX") == sentinel_tmux


@pytest.mark.parametrize("kind", ["session", "window", "pane"])
def test_context_exit_checks_original_daemon(
    TestServer: ServerFactory,
    tmp_path: pathlib.Path,
    kind: str,
) -> None:
    """A replacement daemon can reuse every native ID on the same socket."""
    path = tmp_path / "first"
    peer_path = tmp_path / "second"
    first = TestServer(socket_path=path)
    peer = TestServer(socket_path=peer_path)

    def create(server: Server) -> Session | Window | Pane:
        session = server.new_session(session_name="same")
        if kind == "session":
            return session
        if kind == "window":
            return session.new_window(window_name="same")
        return session.active_window.split()

    owned = create(first)
    replacement = create(peer)
    assert owned.pid != replacement.pid
    assert (owned.session_id, owned.window_id, owned.pane_id) == (
        replacement.session_id,
        replacement.window_id,
        replacement.pane_id,
    )
    first.kill()
    assert retry_until(lambda: not first.is_alive(), seconds=3)
    path.unlink(missing_ok=True)
    path.symlink_to(peer_path)
    try:
        with owned:
            owned.refresh()
            assert owned.pid == replacement.pid
    finally:
        path.unlink(missing_ok=True)

    replacement.refresh()
    assert replacement.pid == peer.cmd("display-message", "-p", "#{pid}").stdout[0]


@pytest.mark.parametrize("refresh", [False, True])
@pytest.mark.parametrize("kind", ["session", "window", "pane"])
def test_context_exit_for_direct_handle(
    server: Server, kind: str, refresh: bool
) -> None:
    """A caller can construct a handle with only a server and a native ID."""
    from libtmux import Session

    seed = server.new_session("seed")
    handle: Session | Window | Pane
    if kind == "session":
        session = server.new_session("temporary")
        handle = Session(
            server=server, session_id=session.session_id, kill_on_exit=True
        )
    elif kind == "window":
        window = seed.new_window(window_name="temporary")
        handle = Window(server=server, window_id=window.window_id, kill_on_exit=True)
    else:
        pane = seed.active_window.split()
        handle = Pane(server=server, pane_id=pane.pane_id, kill_on_exit=True)
    if refresh:
        handle.refresh()
    with handle:
        pass
    assert len(server.sessions) == len(server.windows) == len(server.panes) == 1
    assert server.has_session_strict("seed")


def test_context_exit_uses_unescaped_socket_name(
    TestServer: ServerFactory, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Some tmux releases escape dollar signs in the socket_path format."""
    monkeypatch.setenv("TMUX_TMPDIR", str(tmp_path))
    name = "work$HOME"
    path = resolve_socket_path(name)
    path.parent.mkdir(mode=0o700)
    owner = TestServer(socket_path=path)
    owner.new_session("seed")
    selected = Server(socket_name=name, config_file=os.devnull)
    with selected.new_session("temporary"):
        assert owner.has_session_strict("temporary")
    assert not owner.has_session_strict("temporary")
    assert owner.has_session_strict("seed")


def test_context_exit_uses_an_exact_name_for_a_partial_session(server: Server) -> None:
    """Never infer the target of a partial handle from a name prefix."""
    from libtmux import Session

    server.new_session("workers")
    with Session(server=server, session_name="work", kill_on_exit=True):
        pass
    assert server.has_session_strict("workers")
    server.new_session("work")
    with Session(server=server, session_name="work", kill_on_exit=True):
        pass
    assert not server.has_session_strict("work")
    assert server.has_session_strict("workers")


def test_context_exit_keeps_short_relative_selector(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An absolute path can exceed the socket limit for a usable relative path."""
    folder = tmp_path / ("d" * SOCKET_PATH_MAX_BYTES)
    folder.mkdir()
    monkeypatch.chdir(folder)
    server = Server(socket_path="sock", config_file=os.devnull)
    try:
        server.new_session("seed")
        with server.new_session("temporary"):
            pass
        assert not server.has_session_strict("temporary")
    finally:
        server.kill()


def test_context_exit_preserves_body_error(
    server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second failure while closing keeps the body exception primary."""
    owned = server.new_session("temporary")
    failure = ValueError("body failed")

    def unavailable(*args: str, **kwargs: str) -> t.NoReturn:
        msg = "connection refused"
        raise exc.LibTmuxException(msg)

    with monkeypatch.context() as scoped:
        scoped.setattr(Server, "cmd", unavailable)
        with pytest.raises(ValueError, match="body failed") as error, owned:
            raise failure
        assert error.value is failure
        assert "connection refused" in failure.__notes__[0]
        with pytest.raises(exc.LibTmuxException, match="connection refused"), owned:
            pass


def test_context_exit_keeps_creation_socket(
    TestServer: ServerFactory,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Overlapping session IDs on two socket roots belong to different daemons."""
    first = tmp_path / "a"
    second = tmp_path / "b"
    first.mkdir()
    second.mkdir()
    monkeypatch.setenv("TMUX_TMPDIR", str(first))
    resolve_socket_path("shared").parent.mkdir(mode=0o700)
    owner = TestServer(socket_path=resolve_socket_path("shared"))
    owner.new_session("anchor")
    selected = Server(socket_name="shared", config_file=os.devnull)
    with selected.new_session("temporary") as created:
        monkeypatch.setenv("TMUX_TMPDIR", str(second))
        resolve_socket_path("shared").parent.mkdir(mode=0o700)
        peer = TestServer(socket_path=resolve_socket_path("shared"))
        peer.new_session("anchor")
        other = peer.new_session("unrelated")
        assert other.session_id == created.session_id
        assert other.pid != created.pid

    assert peer.has_session("unrelated")
    assert not owner.has_session("temporary")


@pytest.mark.parametrize("kind", ["session", "window", "pane"])
def test_context_exit_follows_the_client_to_its_socket(
    tmp_path: pathlib.Path, kind: str
) -> None:
    """A tmux wrapper can keep its sockets where libtmux does not look."""
    binary = shutil.which("tmux")
    assert binary is not None
    client = tmp_path / "tmux"
    client.write_text(
        f'#!/bin/sh\nTMUX_TMPDIR={shlex.quote(str(tmp_path))} exec {binary} "$@"\n',
        encoding="utf-8",
    )
    client.chmod(0o700)
    server = Server(socket_name="wrapped", config_file=os.devnull, tmux_bin=str(client))
    seed = server.new_session("seed")
    try:
        created: Session | Window | Pane
        if kind == "session":
            created = server.new_session("temporary")
        elif kind == "window":
            created = seed.new_window(window_name="temporary")
        else:
            created = seed.active_window.split()
        with created:
            pass
        assert len(server.sessions) == len(server.windows) == len(server.panes) == 1
        looked_up = server.sessions.get(session_id=seed.session_id, default=None)
        assert looked_up is not None
        assert looked_up.server.socket_path is None
        looked_up.kill_on_exit = True
        with looked_up:
            pass
        assert len(server.sessions) == 0
    finally:
        server.kill()


def test_session_server_preserves_c_locale_legacy_cmd_and_shared_cache(
    server: Server,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Retained ``session.server`` matches its owner for ``-u``, timeout, and cache."""
    from libtmux._internal.support import versions

    seed = server.new_session("seed")

    # Alternating server.cmd() / session.cmd() shares owner's version cache.
    probes = 0
    real_run = versions._run

    def counting_run(argv: list[str]) -> subprocess.CompletedProcess[str]:
        nonlocal probes
        probes += 1
        return real_run(argv)

    monkeypatch.setattr(versions, "_run", counting_run)
    server.cmd("list-sessions")
    seed.cmd("list-sessions")
    after_warm = probes
    assert after_warm == 2
    server.cmd("list-sessions")
    seed.cmd("list-sessions")
    server.cmd("list-sessions")
    assert probes == after_warm

    # 2. session.server.kill() clears both caches and probes once.
    probes = 0
    seed.server.kill()
    assert probes == 1
    assert not seed.server._version_cache
    assert not server._version_cache

    # 3. Legacy Server subclass whose cmd() omits timeout works via session.server.
    server.new_session("legacy_seed")

    class LegacyServer(Server):
        def cmd(
            self,
            cmd: str,
            *args: StrPath | int,
            target: str | int | None = None,
        ) -> tmux_cmd:
            return super().cmd(cmd, *args, target=target)

    legacy = LegacyServer(socket_name=server.socket_name, config_file=os.devnull)
    legacy_sess = legacy.new_session("legacy_child")
    with pytest.raises(exc.LibTmuxException):
        legacy_sess.server.attach_session(target_session="legacy_child")
    with pytest.raises(NotImplementedError):
        legacy_sess.server.cmd("list-sessions", timeout=0.5)

    # 3b. Server subclass declaring timeout=None never receives private _UNSET.
    seen_timeouts: list[tuple[str, float | None]] = []

    class TimeoutServer(Server):
        def cmd(
            self,
            cmd: str,
            *args: StrPath | int,
            target: str | int | None = None,
            timeout: float | None = None,
        ) -> tmux_cmd:
            seen_timeouts.append((cmd, timeout))
            return super().cmd(cmd, *args, target=target, timeout=timeout)

    ts = TimeoutServer(socket_name=server.socket_name, config_file=os.devnull)
    ts_sess = ts.new_session("timeout_child")
    seen_timeouts.clear()
    ts_sess.cmd("list-sessions")
    ts_sess.cmd("list-sessions", timeout=1.5)
    assert seen_timeouts == [("list-sessions", None), ("list-sessions", 1.5)]

    # 4. session.server.new_session() keeps -u under LC_ALL=C.
    utf8_dir = tmp_path.resolve() / "café"
    utf8_dir.mkdir()
    path_bytes = os.fsencode(utf8_dir)
    script = (
        "import os\n"
        "from libtmux.server import Server\n"
        f"raw = {path_bytes!r}\n"
        "path = os.fsdecode(raw)\n"
        f"s = Server(socket_name={server.socket_name!r}, config_file={os.devnull!r})\n"
        "seed = s.new_session('c_seed')\n"
        "child = seed.server.new_session('c_child', start_directory=path)\n"
        "expected = raw.decode('utf-8')\n"
        "assert child.session_path == expected, repr((child.session_path, expected))\n"
    )
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("LC_", "LANG")) and k not in ("TMUX", "TMUX_PANE")
    }
    env.update({"LC_ALL": "C", "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0"})
    proc = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_wrapper_socket_with_dollar_name_keeps_working(
    tmp_path: pathlib.Path,
) -> None:
    """A wrapper whose socket_name contains ``$`` stays usable across tmux versions."""
    binary = shutil.which("tmux")
    assert binary is not None
    client = tmp_path / "tmux"
    client.write_text(
        f'#!/bin/sh\nTMUX_TMPDIR={shlex.quote(str(tmp_path))} exec {binary} "$@"\n',
        encoding="utf-8",
    )
    client.chmod(0o700)
    server = Server(
        socket_name="work$HOME",
        config_file=os.devnull,
        tmux_bin=str(client),
    )
    try:
        created = server.new_session("dollar")
        assert created.cmd("display-message", "-p", "#{session_name}").stdout == [
            "dollar"
        ]
    finally:
        server.kill()


def test_context_exit_ignores_unrelated_listing_fields(
    server: Server,
    tmp_path: pathlib.Path,
) -> None:
    """A format separator in a path must not prevent cleanup of a known ID."""
    directory = tmp_path / "one␞two"
    directory.mkdir()
    server.new_session("keep")
    with server.new_session("ephemeral", start_directory=directory) as owned:
        assert owned.session_id is not None
    assert not server.has_session("ephemeral")
    assert server.has_session("keep")


def test_bare_session_creation_checks_and_returns_the_creation_socket(
    TestServer: ServerFactory,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An inherited session sharing the name and ID must survive replacement."""
    monkeypatch.setenv("TMUX_TMPDIR", str(tmp_path))
    resolve_socket_path("default").parent.mkdir(mode=0o700)
    default = TestServer(socket_path=resolve_socket_path("default"))
    work = TestServer(socket_path=tmp_path / "work")
    for endpoint in (default, work):
        endpoint.new_session("anchor")
        endpoint.new_session("same")
    work.new_session("unrelated")
    monkeypatch.setenv("TMUX", f"{work.socket_path},1,0")
    server = Server(config_file=os.devnull)
    with server.new_session("same", kill_session=True) as created:
        assert created.cmd("display-message", "-p", "#{session_name}").stdout == [
            "same"
        ]
        assert default.has_session("same")
        assert work.has_session("same")

    assert not default.has_session("same")
    assert work.has_session("unrelated")
