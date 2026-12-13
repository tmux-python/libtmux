"""Terminal clients on isolated tmux servers for integration tests."""

from __future__ import annotations

import contextlib
import fcntl
import os
import shlex
import struct
import subprocess
import termios
import threading
import typing as t

from libtmux.test.retry import retry_until

if t.TYPE_CHECKING:
    import pathlib
    from collections.abc import Generator

    from libtmux.pane import Pane
    from libtmux.server import Server
    from libtmux.session import Session


def raw_pane(session: Session, received: pathlib.Path, *, mouse: bool = False) -> Pane:
    """Record the bytes a terminal program reads, including control keys."""
    reporting = r"\033[?1000h\033[?1006h" if mouse else ""
    command = (
        f"stty raw -echo && printf 'ready\\r{reporting}' && "
        f"exec cat > {shlex.quote(str(received))}"
    )
    pane = session.new_window(window_shell=command, attach=True).active_pane
    assert pane is not None
    retry_until(received.exists)
    return pane


@contextlib.contextmanager
def attached_terminal(
    server: Server,
    session: Session,
    *,
    drain_output: bool = False,
    reuse: tuple[str, int] | None = None,
) -> Generator[tuple[str, int], None, None]:
    """Yield the attached client name and the master end of its test PTY."""
    socket_path = server.cmd("display-message", "-p", "#{socket_path}").stdout[0]
    prefix = [server.tmux_bin or "tmux", "-S", socket_path]
    channel = f"terminal-ready-{os.getpid()}"
    server.set_hook("client-attached[0]", f"wait-for -S {channel}", global_=True)
    env = {**os.environ, "TERM": "xterm-256color"}
    env.pop("TMUX", None)
    env.pop("TMUX_PANE", None)
    readers: list[threading.Thread] = []

    def join_readers() -> None:
        for active_reader in readers:
            active_reader.join(timeout=1)
            assert not active_reader.is_alive()

    with contextlib.ExitStack() as cleanup:
        cleanup.callback(join_readers)
        if reuse is None:
            master, slave = os.openpty()
            cleanup.callback(os.close, master)
        else:
            name, master = reuse
            slave = os.open(name, os.O_RDWR | os.O_NOCTTY)
        cleanup.callback(os.close, slave)
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 100, 0, 0))
        client = subprocess.Popen(
            [*prefix, "attach-session", "-t", str(session.session_id)],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            env=env,
            start_new_session=True,
        )

        def drain() -> None:
            with contextlib.suppress(OSError):
                while os.read(master, 65536):
                    pass

        try:
            if drain_output:
                reader = threading.Thread(target=drain, daemon=True)
                reader.start()
                readers.append(reader)
            subprocess.run(
                [*prefix, "wait-for", channel],
                check=True,
                capture_output=True,
                timeout=1,
                env=env,
            )
            name = os.ttyname(slave)
            clients = server.cmd(
                "list-clients",
                "-F",
                "#{client_pid}\t#{client_name}",
            ).stdout
            assert f"{client.pid}\t{name}" in clients
            server.unset_hook("client-attached[0]", global_=True)
            yield name, master
        finally:
            client.terminate()
            try:
                client.wait(timeout=1)
            except subprocess.TimeoutExpired:
                client.kill()
                client.wait(timeout=1)
