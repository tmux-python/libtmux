"""Test-suite-wide fixtures for libtmux's own tests."""

from __future__ import annotations

import contextlib
import os
import signal
import sys
import textwrap
import typing as t

import pytest

from libtmux.common import get_version, get_version_str

if t.TYPE_CHECKING:
    import pathlib


@pytest.fixture(autouse=True)
def _clear_get_version_cache() -> None:
    """Flush the tmux-version caches before each test.

    Several tests in test_common.py and legacy_api/test_common.py
    monkey-patch libtmux.common.tmux_cmd then call get_version() to
    assert parsed-version behavior. With memoization, a prior test's
    cached result would mask the mock — this fixture guarantees a fresh
    subprocess lookup per test. get_version and get_version_str cache
    independently, so flush both.
    """
    get_version.cache_clear()
    get_version_str.cache_clear()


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
