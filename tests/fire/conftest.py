"""Private native tmux servers for the FIRE corpus."""

from __future__ import annotations

import contextlib
import os
import pathlib
import shlex
import shutil
import subprocess
import sys
import tempfile
import typing as t

import pytest

from libtmux import Server

from .support import Arena, wait_for

if t.TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterator


@contextlib.contextmanager
def _arena(folder: pathlib.Path, selected: pathlib.Path) -> Generator[Arena]:
    # UNIX sockets must fit even when pytest uses a deep work directory.
    with tempfile.TemporaryDirectory(prefix="fire-case-", dir="/tmp") as directory:
        runtime = pathlib.Path(directory)
        executable = selected
        if selected.name != "tmux":
            native = runtime / "native"
            native.mkdir()
            executable = native / "tmux"
            executable.symlink_to(selected)
        version = (
            subprocess.check_output([executable, "-V"], timeout=3).decode().strip()
        )
        assert version.startswith("tmux "), version
        endpoint = runtime / "server"
        client = runtime / "tmux"
        client.write_text(
            f'#!/bin/sh\nexec {shlex.quote(str(executable))} -N "$@"\n',
            encoding="utf-8",
        )
        client.chmod(0o700)
        server = Server(
            socket_path=endpoint, config_file=os.devnull, tmux_bin=client, timeout=3
        )
        arena = Arena(
            server, executable, endpoint, folder, version.removeprefix("tmux ")
        )
        with (folder / "tmux.log").open("wb") as log:
            daemon = subprocess.Popen(
                [executable, "-D", "-f", os.devnull, "-S", endpoint],
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
            )
        try:
            wait_for(endpoint.exists, f"socket at {endpoint}")
            assert arena.native(
                "display-message", "-p", "#{pid}|#{version}"
            ).strip() == (f"{daemon.pid}|{arena.version}".encode())
            yield arena
        finally:
            log_path = folder / "tmux.log"
            if daemon.poll() is not None:
                pytest.fail(
                    f"Private tmux exited early with status {daemon.returncode}. "
                    f"Log: {log_path}"
                )
            daemon.terminate()
            try:
                daemon.wait(timeout=2)
            except subprocess.TimeoutExpired:
                daemon.kill()
                daemon.wait(timeout=2)
                pytest.fail(f"Private tmux needed SIGKILL. Log: {log_path}")
            assert daemon.returncode == 0, log_path


@pytest.fixture
def fire_factory(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Callable[[], Arena]]:
    """Start a separately owned server on each call and reap it at teardown."""
    for name in (
        "TMUX",
        "TMUX_PANE",
        "TMUX_TMPDIR",
        "LIBTMUX_SOCKET",
        "LIBTMUX_SOCKET_NAME",
        "LIBTMUX_SOCKET_PATH",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SHELL", "/bin/sh")
    monkeypatch.setenv(
        "LC_ALL", "en_US.UTF-8" if sys.platform == "darwin" else "C.UTF-8"
    )
    requested = os.environ.get("LIBTMUX_TEST_TMUX", "").strip() or "tmux"
    path = shutil.which(requested)
    if path is None:
        pytest.fail(f"Cannot execute selected tmux {requested!r}.")
    selected = pathlib.Path(path).absolute()
    with contextlib.ExitStack() as stack:
        counter = 0

        def create() -> Arena:
            nonlocal counter
            counter += 1
            folder = tmp_path / f"server-{counter}"
            folder.mkdir()
            return stack.enter_context(_arena(folder, selected))

        yield create


@pytest.fixture
def fire(fire_factory: Callable[[], Arena]) -> Arena:
    """Return a fresh private native tmux server."""
    return fire_factory()
