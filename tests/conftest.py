"""Test-suite-wide fixtures for libtmux's own tests."""

from __future__ import annotations

import contextlib
import fcntl
import os
import pty
import signal
import struct
import subprocess
import sys
import termios
import textwrap
import typing as t

import pytest

from libtmux.test.retry import retry_until
from tests.tmux_client import clear_caches

if t.TYPE_CHECKING:
    import pathlib

    from libtmux.server import Server
    from libtmux.session import Session


@pytest.fixture(autouse=True)
def _clear_get_version_cache() -> None:
    """Flush the executable's cached tmux release before each test.

    The tests under legacy_api monkey-patch libtmux.common.tmux_cmd then
    call the deprecated get_version() to assert parsed-version behavior.
    With memoization, a prior test's cached result would mask the mock --
    this fixture guarantees a fresh subprocess lookup per test. get_version
    and get_version_str cache independently, so flush both.
    """
    clear_caches()


@pytest.fixture
def client_version_warning() -> t.Iterator[None]:
    """Legacy client helpers still work and must warn at their call site."""
    with pytest.warns(DeprecationWarning, match=r"libtmux\.common\."):
        yield


@pytest.fixture
def supported_test_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let single-purpose test clients handle just the requested command."""
    from libtmux._internal.support import versions

    def supported(
        binary: str, selectors: list[str], *, retry_disconnect: bool = False
    ) -> str:
        return versions.MINIMUM

    monkeypatch.setattr(versions, "live_version", supported)


@pytest.fixture
def hanging_tmux(
    tmp_path: pathlib.Path,
) -> t.Iterator[tuple[str, pathlib.Path]]:
    """Return a stand-in ``tmux`` executable that never answers, plus its PID dir.

    Answers ``-V`` immediately so :func:`libtmux.common.get_version` resolves,
    then records each non-version client's own PID atomically in ``pids_dir``
    and sleeps inside the same Python process (no ``/bin/sh`` fork-before-exec
    window). Any surviving stand-in process is killed on fixture teardown.
    """
    pids_dir = tmp_path / "pids"
    pids_dir.mkdir()
    binary = tmp_path / "tmux"
    binary.write_text(
        textwrap.dedent(
            f"""\
            #!{sys.executable} -S
            import os
            import sys
            import time

            if sys.argv[1:2] == ["-V"]:
                sys.stdout.write("tmux 3.7\\n")
                raise SystemExit(0)

            pid = os.getpid()
            pids_dir = {str(pids_dir)!r}
            tmp_file = os.path.join(pids_dir, f"{{pid}}.tmp")
            pid_file = os.path.join(pids_dir, f"{{pid}}.pid")
            with open(tmp_file, "w", encoding="utf-8") as fh:
                fh.write(str(pid))
            os.replace(tmp_file, pid_file)
            time.sleep(30)
            """,
        ),
        encoding="utf-8",
    )
    binary.chmod(0o755)
    try:
        yield str(binary), pids_dir
    finally:
        for pid_path in pids_dir.glob("*.pid"):
            with contextlib.suppress(OSError, ValueError):
                os.kill(int(pid_path.read_text(encoding="utf-8")), signal.SIGKILL)


@pytest.fixture
def pty_client(
    server: Server,
    session: Session,
) -> t.Iterator[t.Callable[[], str]]:
    """Attach a client on a pseudo-terminal and return its name.

    ``display-popup`` draws on a client's terminal. tmux 3.8 turned it into a
    no-op for control-mode clients, so popup tests need a terminal-backed one.
    """
    opened: list[tuple[subprocess.Popen[bytes], int, int]] = []

    def attach() -> str:
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
        tmux_bin = server.tmux_bin or "tmux"
        if server.socket_name is not None:
            socket_args = ["-L", str(server.socket_name)]
        elif server.socket_path is not None:
            socket_args = ["-S", str(server.socket_path)]
        else:
            socket_args = []
        proc = subprocess.Popen(
            [tmux_bin, *socket_args, "attach-session", "-t", str(session.session_id)],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            env={**os.environ, "TERM": "xterm-256color"},
        )
        opened.append((proc, master, slave))
        found: list[str] = []

        def registered() -> bool:
            result = server.cmd("list-clients", "-F", "#{client_pid}\t#{client_name}")
            for line in result.stdout:
                pid, _, name = line.partition("\t")
                if pid == str(proc.pid) and name:
                    found.append(name.strip())
                    return True
            return False

        retry_until(registered, 3, raises=True)
        return found[0]

    yield attach

    for proc, master, slave in opened:
        proc.kill()
        proc.wait()
        with contextlib.suppress(OSError):
            os.close(master)
        with contextlib.suppress(OSError):
            os.close(slave)
