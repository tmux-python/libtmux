"""Run and clean up a private pane program on tmux 3.8 or later."""

from __future__ import annotations

import concurrent.futures
import os
import pathlib
import sys
import tempfile
import threading
import typing as t

import libtmux

if t.TYPE_CHECKING:
    from collections.abc import Callable

    from libtmux.program import ProgramTermination


def main() -> None:
    """Assert exit evidence and preserve the parent until owned-server cleanup."""
    os.environ.pop("TMUX", None)
    os.environ.pop("TMUX_PANE", None)
    operation_error: BaseException | None = None
    cleanup_errors: list[BaseException] = []
    with tempfile.TemporaryDirectory(prefix="libtmux-program-") as directory:
        server = libtmux.Server(
            socket_path=pathlib.Path(directory) / "socket", config_file="/dev/null"
        )
        job = None
        try:
            parent = server.new_session(session_name="parent")
            identity_format = "#{pid}|#{session_id}|#{window_id}|#{pane_id}|#{pane_pid}"
            before = parent.cmd("display-message", "-p", identity_format).stdout
            job = parent.start_program(
                [
                    sys.executable,
                    "-c",
                    (
                        "line = input(); print('hello from the program'); "
                        "print('received:' + line); raise SystemExit(7)"
                    ),
                ]
            )
            cancelled = threading.Event()
            cancelled.set()
            try:
                job.wait(cancel_event=cancelled)
            except concurrent.futures.CancelledError:
                cancelled.clear()
            else:
                msg = "the observation must report cancellation"
                raise AssertionError(msg)
            job.send_text("literal ; $HOME", enter=True)
            result = job.wait(cancel_event=cancelled)
            observation = job.collect(start=-100)
            assert result.exit_status == 7
            assert result.exit_signal is None
            assert observation.lines[-2:] == (
                "hello from the program",
                "received:literal ; $HOME",
            )
            job.cleanup()
            assert parent.cmd("display-message", "-p", identity_format).stdout == before
            print(f"exit status: {result.exit_status}")
            print("\n".join(observation.lines[-2:]))
            print("cancelled observation; program completed after retry")
        except BaseException as error:  # noqa: BLE001
            operation_error = error
        finally:
            cleanup: list[Callable[[], ProgramTermination | None]] = [server.kill]
            if job is not None:
                cleanup = [job.terminate, job.cleanup, server.kill]
            for close in cleanup:
                try:
                    close()
                except BaseException as error:  # noqa: BLE001
                    cleanup_errors.append(error)
    if operation_error is not None:
        operation_error.__dict__["cleanup_errors"] = (
            *getattr(operation_error, "cleanup_errors", ()),
            *cleanup_errors,
        )
        raise operation_error
    if cleanup_errors:
        failure = cleanup_errors[0]
        failure.__dict__["cleanup_errors"] = tuple(cleanup_errors[1:])
        raise failure


if __name__ == "__main__":
    main()
