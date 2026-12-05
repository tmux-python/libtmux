"""Drivers and observations for the FIRE corpus."""

from __future__ import annotations

import contextlib
import os
import pathlib
import secrets
import shlex
import subprocess
import sys
import typing as t
from dataclasses import dataclass

from libtmux.test.retry import retry_until

if t.TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from libtmux import Pane, Server, Session, Window

_WORKER = pathlib.Path(__file__).with_name("worker.py")
_SINK = _WORKER.parent.parent / "fixtures" / "fire_job.py"


def existing_server_client(
    runtime: pathlib.Path, executable: pathlib.Path
) -> pathlib.Path:
    """Keep a later public command from spawning a replacement for a stopped daemon."""
    client = runtime / "existing-tmux"
    client.write_text(
        f'#!/bin/sh\nexec {shlex.quote(str(executable))} -N "$@"\n', encoding="utf-8"
    )
    client.chmod(0o700)
    return client


def wait_for(read: Callable[[], bool], witness: str) -> None:
    """Require the controlled workflow's named milestone."""
    assert retry_until(read, seconds=4, interval=0.01, raises=False), witness


def read_server_identity(
    executable: pathlib.Path, socket: pathlib.Path, daemon: subprocess.Popen[bytes]
) -> bytes:
    """Wait for the foreground daemon to answer an identity query."""
    reply: subprocess.CompletedProcess[bytes] | None = None

    def answered() -> bool:
        nonlocal reply
        reply = subprocess.run(
            [
                executable,
                "-N",
                "-S",
                socket,
                "display-message",
                "-p",
                "#{pid}|#{version}",
            ],
            check=False,
            capture_output=True,
            timeout=3,
        )
        return reply.returncode == 0 or daemon.poll() is not None

    retry_until(answered, seconds=4, interval=0.01, raises=False)
    assert reply is not None
    reply.check_returncode()
    return reply.stdout


def worker(mode: str, *arguments: str | pathlib.Path) -> str:
    """Return the command line for a controlled child or byte sink."""
    source = _SINK if mode == "sink" else _WORKER
    return shlex.join(
        ["exec", sys.executable, "-I", str(source), mode, *map(str, arguments)]
    )


def active_pane(owner: Session | Window) -> Pane:
    """Read the live pane object, including its native ID."""
    pane = owner.active_pane
    assert pane is not None and pane.pane_id is not None
    return pane


def pane_id(pane: Pane) -> str:
    """Return the pane's native target ID."""
    assert pane.pane_id is not None
    return pane.pane_id


@dataclass(frozen=True)
class Arena:
    """A public libtmux server and a subprocess observer at its private socket."""

    public: Server
    executable: pathlib.Path
    endpoint: pathlib.Path
    folder: pathlib.Path
    version: str

    def run(
        self, *args: str, check: bool = True, timeout: float = 3
    ) -> subprocess.CompletedProcess[bytes]:
        """Issue a separately observed native command."""
        return subprocess.run(
            [self.executable, "-N", "-S", self.endpoint, *args],
            check=check,
            capture_output=True,
            timeout=timeout,
        )

    def native(self, *args: str) -> bytes:
        """Return the native operation's stdout as bytes."""
        return self.run(*args).stdout

    def display(self, target: str, template: str) -> str:
        """Read the format result while keeping spaces as data."""
        return (
            self.native("display-message", "-p", "-t", target, template)
            .decode()
            .removesuffix("\n")
        )

    def session(
        self,
        name: str = "fire",
        *,
        command: str | None = None,
        cols: int = 24,
        rows: int = 5,
        window_name: str = "main",
    ) -> Session:
        """Create a detached session through the production API."""
        return self.public.new_session(
            name,
            window_name=window_name,
            window_command=command or worker("idle"),
            x=cols,
            y=rows,
        )

    def program(self, *chunks: bytes, cols: int = 24, rows: int = 5) -> Child:
        """Run a child that pauses after each output milestone."""
        token = secrets.token_hex(6)
        inputs = []
        for index, chunk in enumerate(chunks):
            path = self.folder / f"{token}-{index}.bytes"
            path.write_bytes(chunk)
            inputs.append(path)
        return self.child("display", *inputs, cols=cols, rows=rows)

    def child(
        self, mode: str, *arguments: str | pathlib.Path, cols: int = 24, rows: int = 5
    ) -> Child:
        """Start a controlled child on a fresh pane."""
        token = secrets.token_hex(6)
        folder = self.folder / token
        folder.mkdir()
        session = self.session(
            f"fire-{token}",
            command=worker(mode, folder, token, *arguments),
            cols=cols,
            rows=rows,
        )
        return Child(self, active_pane(session), folder, token)


@dataclass(frozen=True)
class Child:
    """A target pane and the child's independent out-of-band observations."""

    arena: Arena
    pane: Pane
    folder: pathlib.Path
    token: str

    @property
    def target(self) -> str:
        """Return the scoped native pane ID."""
        return pane_id(self.pane)

    def title(self, number: int) -> str:
        """Return the value for a named point in the output sequence."""
        return f"fire-{self.token}-{number}"

    def wait_title(self, number: int) -> None:
        """Wait for tmux to consume an emitted title at this pane."""
        title = self.title(number)
        wait_for(
            lambda: self.arena.display(self.target, "#{pane_title}") == title,
            f"{self.target} never reported {title!r}",
        )

    def release(self, name: str) -> None:
        """Open the worker's explicitly named gate."""
        (self.folder / name).touch()

    def read(self, name: str) -> bytes:
        """Read the complete bytes after the worker atomically publishes them."""
        path = self.folder / name
        wait_for(path.exists, f"Missing receipt {path}")
        return path.read_bytes()

    @contextlib.contextmanager
    def retain_pty(self) -> Generator[None]:
        """Hold the slave through status reaping, then allow PTY hangup."""
        path = self.arena.display(self.target, "#{pane_tty}")
        descriptor = os.open(path, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            yield
        finally:
            os.close(descriptor)
