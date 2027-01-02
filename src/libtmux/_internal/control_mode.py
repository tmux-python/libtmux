"""Control-mode client context manager for tmux testing.

Provides a context manager that spawns a ``tmux -C attach-session``
subprocess, creating a real tmux client for commands such as ``detach-client``.
Popup execution requires a terminal client on tmux 3.8+.
"""

from __future__ import annotations

import logging
import os
import subprocess
import typing as t

from libtmux import exc
from libtmux._internal.log_context import command_extra, object_extra
from libtmux._internal.support import versions
from libtmux.test.retry import retry_until

if t.TYPE_CHECKING:
    import types
    from typing import Self

    from libtmux.server import Server
    from libtmux.session import Session

logger = logging.getLogger(__name__)

_TERMINATE_TIMEOUT_SECONDS = 5


class ControlMode:
    """Context manager that spawns a tmux control-mode client.

    Creates a real client attached to the session, visible in
    ``Server.list_clients()``. The client communicates via the tmux
    control protocol on stdout.

    While active, ``Server.list_clients()`` will include this client.

    Parameters
    ----------
    server : Server
        The tmux server instance.
    session : Session
        The session to attach to.

    Examples
    --------
    >>> with ControlMode(server=server, session=session) as ctl:
    ...     clients = server.list_clients()
    ...     assert len(clients) > 0
    ...     assert ctl.client_name != ''
    """

    server: Server
    session: Session
    client_name: str
    stdout: t.IO[str]

    _proc: subprocess.Popen[str]
    _write_fd: int

    def __init__(self, server: Server, session: Session) -> None:
        session_server = getattr(session, "server", None)
        self.server = (
            session_server
            if session_server is not None
            and getattr(session_server, "_command_owner", None) is server
            else server
        )
        self.session = session

    def __enter__(self) -> Self:
        """Spawn control-mode client and wait for registration."""
        client_env = (
            self.server._effective_client_env()
            if hasattr(self.server, "_effective_client_env")
            else None
        )
        socket_args = (
            self.server._socket_args(client_env)
            if client_env is not None
            else self.server._socket_args()
        )
        tmux_bin = self.server.tmux_bin or "tmux"

        cmd = [
            tmux_bin,
            *socket_args,
            "-C",
            "attach-session",
            "-t",
            str(self.session.session_id),
        ]

        self._log_extra = {
            **command_extra(cmd),
            **object_extra("attach-session", target=self.session.session_id),
        }

        with (
            versions.client_environment(client_env),
            versions.deadline_scope(cmd, self.server.timeout),
        ):
            checked, fence_marker = versions.prepare(cmd)

        read_fd, self._write_fd = os.pipe()
        try:
            try:
                self._proc = subprocess.Popen(
                    checked,
                    stdin=read_fd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    env=client_env,
                )
            finally:
                # subprocess owns read_fd now
                os.close(read_fd)
        except BaseException:
            # __exit__ will not run if __enter__ fails
            os.close(self._write_fd)
            raise

        logger.debug("control mode client started", extra=self._log_extra)

        assert self._proc.stdout is not None
        self.stdout = self._proc.stdout
        client_pid = str(self._proc.pid)

        def client_registered() -> bool:
            if self._proc.poll() is not None:
                err_text = (
                    self._proc.stderr.read() if self._proc.stderr is not None else ""
                )
                out_text = (
                    self._proc.stdout.read() if self._proc.stdout is not None else ""
                )
                if fence_marker is not None:
                    try:
                        versions.check_result(
                            f"{err_text}\n{out_text}",
                            fence_marker,
                            cache=self.server._version_cache,
                        )
                    except exc.VersionTooLow:
                        owner = getattr(self.server, "_command_owner", self.server)
                        if owner is not self.server:
                            owner._version_cache.clear()
                        raise
                msg = (
                    err_text.strip()
                    or out_text.strip()
                    or f"tmux exited with status {self._proc.returncode}"
                )
                raise exc.LibTmuxException(msg, subcommand="attach-session")
            result = self.server._run_command(
                "list-clients",
                "-F",
                "#{client_pid}\t#{client_name}",
                env=client_env,
            )
            for line in result.stdout:
                pid, _, client_name = line.partition("\t")
                if pid == client_pid and client_name:
                    self.client_name = client_name.strip()
                    return True
            return False

        try:
            retry_until(client_registered, 3, raises=True)
        except Exception:
            os.close(self._write_fd)
            self._terminate()
            raise

        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: types.TracebackType | None,
    ) -> None:
        """Terminate control-mode client."""
        # Close write end — causes the control-mode client to exit (EOF on stdin)
        os.close(self._write_fd)

        self._terminate()

    def _terminate(self) -> None:
        """Stop the client, escalating to ``SIGKILL`` if it does not exit."""
        self._proc.terminate()
        try:
            self._proc.wait(timeout=_TERMINATE_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            logger.warning(
                "control mode client killed after timeout",
                extra=self._log_extra,
            )
            self._proc.kill()
            self._proc.wait()
