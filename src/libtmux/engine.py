"""Pluggable raw-byte command execution transports for tmux."""

from __future__ import annotations

import collections
import contextlib
import os
import pathlib
import selectors
import shlex
import subprocess
import threading
import time
import typing as t
from dataclasses import dataclass, field

from libtmux import exc
from libtmux._internal.connection import ServerConnection, check_socket_args
from libtmux._internal.control_mode import (
    Continue,
    ControlEvent,
    ControlFrame,
    ControlModeParser,
    ControlNotification,
    ControlStreamNotification,
    Exit,
    LayoutChange,
    PaneOutput,
    Pause,
    SubscriptionChanged,
    render_control_command,
    unescape_control_output,
)
from libtmux._internal.daemon_guard import (
    DaemonGuard,
    is_daemon_guard_refusal,
    wrap_daemon_guard,
)
from libtmux._internal.invocation import (
    COMMUNICATE_SLICE_SECONDS,
    check_packed_argv_limits,
    flatten_commands,
    raise_if_unusable_tmux,
    split_command_chain,
    split_direct_argv,
    validate_timeout,
)
from libtmux._internal.protocols import ClientProcess
from libtmux._internal.support.capabilities import extract_version_token

if t.TYPE_CHECKING:
    import types
    from collections.abc import Mapping, Sequence
    from typing import Self

    from libtmux._internal.connection import ServerConnectionTarget
    from libtmux._internal.types import StrPath

__all__ = (
    "AsyncTmuxEngine",
    "Continue",
    "ControlClient",
    "ControlEvent",
    "ControlFrame",
    "ControlModeEngine",
    "ControlModeParser",
    "ControlNotification",
    "DaemonGuard",
    "ExecEngine",
    "Exit",
    "LayoutChange",
    "PaneOutput",
    "Pause",
    "SubprocessEngine",
    "SubscriptionChanged",
    "TmuxEngine",
    "TmuxRequest",
    "TmuxResult",
    "unescape_control_output",
)

_CONTROL_MODE_SUBCOMMANDS: t.Final[frozenset[str]] = frozenset(
    {
        "display-message",
        "list-clients",
        "list-panes",
        "list-sessions",
        "list-windows",
        "set-option",
        "show-options",
    }
)


@dataclass(frozen=True, slots=True)
class TmuxRequest:
    """Transport-neutral tmux invocation request.

    Attributes
    ----------
    commands : tuple[tuple[str, ...], ...]
        Ordered tmux commands to execute in one invocation group. Empty only
        when client-level flags such as ``("-V",)`` are supplied in
        ``client_args``.
    client_args : tuple[str, ...]
        Per-invocation tmux client flags (such as ``"-u"``, ``"-N"``, ``"-v"``,
        ``"-D"``, ``"-f"``) placed before the first subcommand.
    stdin : bytes or None
        Raw standard-input payload for commands reading ``"-"``.
    timeout : float or None
        Wall-clock deadline in seconds; ``None`` leaves blocking commands
        unbounded.
    env : typing.Mapping[str, str] or None
        Environment variables for this invocation.
    inherit_env : bool
        When ``True`` (default), ``env`` overlays :data:`os.environ`; when
        ``False``, ``env`` replaces the process environment completely.
    cwd : pathlib.Path or None
        Working directory for the client process.
    daemon_guard : DaemonGuard or None
        Optional ``#{pid}`` and ``#{start_time}`` generation fence.
    tmux_bin : str or None
        Optional per-request executable override.

    Examples
    --------
    >>> from libtmux.engine import TmuxRequest
    >>> req = TmuxRequest.from_args("list-sessions", "-F#S")
    >>> req.commands
    (('list-sessions', '-F#S'),)
    >>> req.subcommand
    'list-sessions'
    """

    commands: tuple[tuple[str, ...], ...]
    client_args: tuple[str, ...] = ()
    stdin: bytes | None = None
    timeout: float | None = None
    env: Mapping[str, str] | None = None
    inherit_env: bool = True
    cwd: pathlib.Path | None = None
    daemon_guard: DaemonGuard | None = None
    tmux_bin: str | None = None
    _native_command_args: tuple[str, ...] | None = field(
        default=None,
        kw_only=True,
        repr=False,
    )
    _check_socket_path: bool = field(
        default=False, kw_only=True, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        """Normalize and validate command and client tokens."""
        validated_timeout = validate_timeout(self.timeout)
        norm_client = tuple(str(arg) for arg in self.client_args)
        norm_cmds = tuple(tuple(str(token) for token in cmd) for cmd in self.commands)
        native_args = self._native_command_args
        if native_args is not None and split_command_chain(native_args) != norm_cmds:
            # Replacing the command groups creates a structured request.
            native_args = None
        if any("\x00" in arg for arg in norm_client) or any(
            "\x00" in tok for cmd in norm_cmds for tok in cmd
        ):
            msg = "tmux command arguments cannot contain NUL"
            raise ValueError(msg)
        if any(not cmd for cmd in norm_cmds):
            msg = "tmux command tuple cannot be empty"
            raise ValueError(msg)
        if not norm_cmds and not norm_client and native_args is None:
            msg = "TmuxRequest requires at least one command or client flag"
            raise ValueError(msg)
        if self.cwd is not None and not isinstance(self.cwd, pathlib.Path):
            object.__setattr__(self, "cwd", pathlib.Path(self.cwd))
        object.__setattr__(self, "timeout", validated_timeout)
        object.__setattr__(self, "client_args", norm_client)
        object.__setattr__(self, "commands", norm_cmds)
        object.__setattr__(self, "_native_command_args", native_args)

    @classmethod
    def from_args(
        cls,
        *args: StrPath | int,
        client_args: Sequence[str] = (),
        stdin: bytes | None = None,
        timeout: float | None = None,
        env: Mapping[str, str] | None = None,
        inherit_env: bool = True,
        cwd: StrPath | None = None,
        daemon_guard: DaemonGuard | None = None,
        tmux_bin: StrPath | None = None,
        _check_socket_path: bool = False,
    ) -> TmuxRequest:
        """Build a request that preserves native tmux CLI tokens.

        Leading client-level flags (for example ``"-Lwork"`` or ``"-V"``) are
        split into ``client_args`` automatically so callers may pass raw CLI
        vectors or pure subcommand tokens. ``commands`` describes command
        boundaries, while ``command_args`` retains the original command tail.

        Examples
        --------
        >>> from libtmux.engine import TmuxRequest
        >>> req = TmuxRequest.from_args("-Lwork", "list-panes", "-a")
        >>> req.client_args, req.commands
        (('-Lwork',), (('list-panes', '-a'),))
        """
        split = split_direct_argv(args)
        merged_client = (*client_args, *split.client_args)
        commands = split_command_chain(split.command_args)
        return cls(
            commands=commands,
            client_args=merged_client,
            stdin=stdin,
            timeout=timeout,
            env=env,
            inherit_env=inherit_env,
            cwd=pathlib.Path(cwd) if cwd is not None else None,
            daemon_guard=daemon_guard,
            tmux_bin=str(tmux_bin) if tmux_bin is not None else None,
            _native_command_args=split.command_args,
            _check_socket_path=_check_socket_path,
        )

    @property
    def command_args(self) -> tuple[str, ...]:
        """Return the native command tail before adding invocation flags."""
        if self._native_command_args is not None:
            return self._native_command_args
        return flatten_commands(self.commands, check_imsg_limits=False)

    @property
    def subcommand(self) -> str:
        """First subcommand name, or ``""`` for client-flag-only requests."""
        return self.commands[0][0] if self.commands and self.commands[0] else ""


@dataclass(frozen=True, slots=True)
class TmuxResult:
    r"""Byte-oriented outcome of executing a :class:`TmuxRequest`.

    Attributes
    ----------
    argv : tuple[str, ...]
        Full command vector dispatched by the engine.
    stdout : bytes
        Raw standard output or the payload of a successful control reply.
    stderr : bytes
        Raw standard error or the payload of a failed control reply.
    returncode : int
        Process exit status, or ``0`` for ``%end`` and ``1`` for ``%error``
        in control mode.
    _process : subprocess.Popen[bytes] or None
        Underlying child process when dispatched by a subprocess engine;
        excluded from equality, hashing, and :func:`repr`.

    Examples
    --------
    >>> from libtmux.engine import TmuxResult
    >>> res = TmuxResult(argv=("tmux", "list-sessions"), stdout=b"$0\n")
    >>> res.stdout, res.returncode
    (b'$0\n', 0)
    """

    argv: tuple[str, ...]
    stdout: bytes = b""
    stderr: bytes = b""
    returncode: int = 0
    _process: subprocess.Popen[bytes] | subprocess.Popen[str] | None = field(
        default=None,
        repr=False,
        compare=False,
        hash=False,
    )


@t.runtime_checkable
class TmuxEngine(t.Protocol):
    r"""Synchronous tmux command transport protocol.

    Examples
    --------
    >>> from libtmux.engine import TmuxEngine, TmuxRequest, TmuxResult
    >>> class EchoEngine:
    ...     endpoint = None
    ...     def execute(self, request: TmuxRequest) -> TmuxResult:
    ...         return TmuxResult(argv=("tmux", *request.commands[0]), stdout=b"ok\n")
    >>> isinstance(EchoEngine(), TmuxEngine)
    True
    """

    @property
    def endpoint(self) -> str | None:
        """Transport endpoint identifier (``None`` for local host)."""
        ...

    def execute(self, request: TmuxRequest) -> TmuxResult:
        """Execute *request* synchronously and return its raw byte result."""
        ...


@t.runtime_checkable
class AsyncTmuxEngine(t.Protocol):
    """Asynchronous tmux command transport protocol."""

    @property
    def endpoint(self) -> str | None:
        """Transport endpoint identifier (``None`` for local host)."""
        ...

    async def execute(self, request: TmuxRequest) -> TmuxResult:
        """Execute *request* asynchronously and return its raw byte result."""
        ...


def _build_process_env(request: TmuxRequest) -> dict[str, str] | None:
    if not request.inherit_env:
        return dict(request.env) if request.env is not None else {}
    if request.env is not None:
        return {**os.environ, **request.env}
    return None


def _prepare_argv_and_guard(
    connection: ServerConnection,
    request: TmuxRequest,
) -> tuple[tuple[str, ...], str | None]:
    command_args = request.command_args
    guard_marker: str | None = None
    if request.daemon_guard is not None:
        command_args, guard_marker = wrap_daemon_guard(
            command_args, request.daemon_guard
        )
    check_packed_argv_limits(command_args)
    argv = connection.argv(
        *request.client_args,
        *command_args,
        tmux_bin=request.tmux_bin,
    )
    return argv, guard_marker


def _prepare_local_launch(
    connection: ServerConnection, request: TmuxRequest
) -> tuple[tuple[str, ...], str | None, dict[str, str] | None]:
    argv, guard_marker = _prepare_argv_and_guard(connection, request)
    proc_env = _build_process_env(request)
    if request._check_socket_path:
        if proc_env is None:
            proc_env = dict(os.environ)
        check_socket_args(argv[1:], env=proc_env, cwd=request.cwd)
    return argv, guard_marker, proc_env


def _to_bytes(data: bytes | str | None) -> bytes:
    if data is None:
        return b""
    if isinstance(data, bytes):
        return data
    return data.encode("utf-8", errors="surrogateescape")


def _run_popen_request(
    argv: tuple[str, ...],
    request: TmuxRequest,
    guard_marker: str | None,
    proc_env: dict[str, str] | None,
) -> TmuxResult:
    cmd_list = list(argv)
    try:
        if request.stdin is None and proc_env is None and request.cwd is None:
            process: subprocess.Popen[bytes] | subprocess.Popen[str] = subprocess.Popen(
                cmd_list,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        else:
            process = subprocess.Popen(
                cmd_list,
                stdin=subprocess.PIPE if request.stdin is not None else None,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=proc_env,
                cwd=request.cwd,
            )
    except OSError as error:
        raise_if_unusable_tmux(error)
        raise

    deadline = None if request.timeout is None else time.monotonic() + request.timeout
    pending_stdin = request.stdin
    try:
        while True:
            if deadline is None:
                interval = None
            else:
                remaining = deadline - time.monotonic()
                interval = min(max(remaining, 0.0), COMMUNICATE_SLICE_SECONDS)
            try:
                if pending_stdin is not None:
                    raw_out, raw_err = process.communicate(
                        input=pending_stdin,
                        timeout=interval,
                    )
                    pending_stdin = None
                else:
                    raw_out, raw_err = process.communicate(timeout=interval)
                break
            except subprocess.TimeoutExpired:
                pending_stdin = None
                if deadline is not None and time.monotonic() < deadline:
                    continue
                if process.poll() is None:
                    process.kill()
                process.wait()
                assert request.timeout is not None
                raise exc.TmuxCommandTimeout(argv, request.timeout) from None
        returncode = process.returncode
    except BaseException as error:
        try:
            if not isinstance(error, exc.TmuxCommandTimeout):
                if process.poll() is None:
                    process.kill()
                process.wait()
        finally:
            # Draining pipes after SIGKILL can hang on an inherited fd.
            for stream in (process.stdin, process.stdout, process.stderr):
                if stream is not None:
                    stream.close()
        raise

    stdout_bytes = _to_bytes(raw_out)
    stderr_bytes = _to_bytes(raw_err)
    if (
        guard_marker is not None
        and request.daemon_guard is not None
        and is_daemon_guard_refusal(stderr_bytes, guard_marker)
    ):
        raise exc.TmuxServerRestarted(
            request.daemon_guard.pid,
            request.daemon_guard.start_time,
        )

    return TmuxResult(
        argv=argv,
        stdout=stdout_bytes,
        stderr=stderr_bytes,
        returncode=returncode,
        _process=process,
    )


def _feed_spawned_stdin(
    process: subprocess.Popen[bytes],
    payload: bytes | None,
) -> None:
    """Deliver *payload* to a spawned client's stdin without pipe deadlock."""
    if payload is None or process.stdin is None:
        return
    pipe = process.stdin

    def _write_and_close() -> None:
        try:
            pipe.write(payload)
        except BrokenPipeError:
            pass
        finally:
            with contextlib.suppress(OSError):
                pipe.close()

    if len(payload) <= 16384:
        try:
            _write_and_close()
        except BaseException:
            if process.poll() is None:
                process.kill()
            process.wait()
            raise
    else:
        writer = threading.Thread(target=_write_and_close, daemon=True)
        writer.start()


def _validate_transport_target(value: str, kind: str) -> str:
    if not value or not value.strip():
        msg = f"ExecEngine {kind} must be non-empty"
        raise ValueError(msg)
    if value.startswith("-"):
        msg = f"ExecEngine {kind} cannot start with '-': {value!r}"
        raise ValueError(msg)
    return value


class SubprocessEngine:
    r"""Default engine executing one ``tmux`` CLI process per request.

    Parameters
    ----------
    connection : ServerConnection, optional
        Binary and server flags to dispatch through.

    Examples
    --------
    >>> from libtmux.engine import SubprocessEngine, TmuxRequest
    >>> engine = SubprocessEngine.for_server(server)
    >>> engine.execute(TmuxRequest.from_args("display-message", "-p", "hi")).stdout
    b'hi\n'
    """

    def __init__(self, connection: ServerConnection | None = None) -> None:
        self._conn = connection if connection is not None else ServerConnection()

    @property
    def endpoint(self) -> None:
        """Local host endpoint (always ``None``)."""
        return None

    @classmethod
    def of(
        cls,
        tmux_bin: StrPath | None = None,
        server_args: Sequence[str] = (),
    ) -> SubprocessEngine:
        """Build an engine from an explicit binary path and server flags."""
        return cls(ServerConnection.of(tmux_bin, server_args))

    @classmethod
    def for_server(cls, server: ServerConnectionTarget) -> SubprocessEngine:
        """Build an engine targeting *server*'s configured socket and flags."""
        return cls(ServerConnection.from_server(server))

    def with_connection(self, connection: ServerConnection) -> SubprocessEngine:
        """Return a new engine dispatching over *connection*."""
        return type(self)(connection)

    @property
    def connection(self) -> ServerConnection:
        """Underlying :class:`~libtmux._internal.connection.ServerConnection`."""
        return self._conn

    @property
    def tmux_bin(self) -> str | None:
        """Declared tmux executable, or ``None`` when resolved from ``$PATH``."""
        return self._conn.tmux_bin

    @property
    def server_args(self) -> tuple[str, ...]:
        """Server-selecting flags placed before every subcommand."""
        return self._conn.args

    def tmux_version(self) -> str | None:
        """Return the memoized tmux version string, or ``None``."""
        return self._conn.tmux_version()

    def command_line(self, request: TmuxRequest) -> tuple[str, ...]:
        """Render the full argv *request* would execute."""
        argv, _marker = _prepare_argv_and_guard(self._conn, request)
        return argv

    def execute(self, request: TmuxRequest) -> TmuxResult:
        """Execute *request* via :class:`subprocess.Popen` in binary mode."""
        argv, guard_marker, proc_env = _prepare_local_launch(self._conn, request)
        return _run_popen_request(argv, request, guard_marker, proc_env)

    def execute_batch(self, requests: Sequence[TmuxRequest]) -> list[TmuxResult]:
        """Execute *requests* sequentially, one process per request."""
        return [self.execute(req) for req in requests]

    def spawn_client(self, request: TmuxRequest) -> ClientProcess:
        """Spawn *request* without waiting for completion."""
        argv, _marker, proc_env = _prepare_local_launch(self._conn, request)
        try:
            process = subprocess.Popen(
                argv,
                stdin=(
                    subprocess.PIPE if request.stdin is not None else subprocess.DEVNULL
                ),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=proc_env,
                cwd=request.cwd,
            )
        except OSError as error:
            raise_if_unusable_tmux(error)
            raise
        _feed_spawned_stdin(process, request.stdin)
        return ClientProcess(argv=argv, process=process)


class ExecEngine:
    """Run ``tmux`` via an external transport (``docker exec``, ``ssh``, sandbox).

    Parameters
    ----------
    prefix : typing.Sequence[str]
        Leading command tokens prepended before the ``tmux`` executable (for
        example ``("docker", "exec", "-i", "my-container")`` or
        ``("bwrap", "--ro-bind", "/", "/", "--")``).
    connection : ServerConnection, optional
        Remote ``tmux`` executable name (defaults to ``"tmux"``) and server
        flags.
    endpoint : str, optional
        Explicit endpoint label; defaults to ``"exec:<prefix>"``.
    shell : bool, optional
        Join ``tmux`` and its arguments with :func:`shlex.join` into a single
        word. Set ``True`` for transports such as ``ssh`` and ``su -c`` that
        re-parse trailing arguments through a remote shell; pass-through
        transports (``docker exec``, ``kubectl exec``, sandbox wrappers) keep
        ``shell=False``.

    Examples
    --------
    >>> from libtmux.engine import ExecEngine, TmuxRequest
    >>> engine = ExecEngine.docker("app")
    >>> engine.endpoint
    'exec:docker exec -i app'
    >>> engine.command_line(TmuxRequest.from_args("list-sessions"))
    ('docker', 'exec', '-i', 'app', 'tmux', 'list-sessions')
    >>> ExecEngine.ssh("ci@host", options=("-p", "2222")).command_line(
    ...     TmuxRequest.from_args("display-message", "-p", "a b")
    ... )
    ('ssh', '-p', '2222', 'ci@host', "tmux display-message -p 'a b'")
    >>> ExecEngine.sandbox(("bwrap", "--dev-bind", "/", "/", "--")).command_line(
    ...     TmuxRequest.from_args("list-sessions")
    ... )
    ('bwrap', '--dev-bind', '/', '/', '--', 'tmux', 'list-sessions')
    """

    def __init__(
        self,
        prefix: t.Sequence[str],
        connection: ServerConnection | None = None,
        *,
        endpoint: str | None = None,
        shell: bool = False,
    ) -> None:
        if not prefix:
            msg = "ExecEngine requires a non-empty command prefix"
            raise ValueError(msg)
        self._prefix = tuple(str(part) for part in prefix)
        if any("\x00" in part for part in self._prefix):
            msg = "ExecEngine prefix cannot contain NUL"
            raise ValueError(msg)
        base_conn = (
            connection if connection is not None else ServerConnection(tmux_bin="tmux")
        )
        if base_conn.tmux_bin is None:
            base_conn = ServerConnection.of(tmux_bin="tmux", args=base_conn.args)
        self._conn = base_conn
        self._endpoint = endpoint or f"exec:{shlex.join(self._prefix)}"
        self._shell = shell
        self._version: str | None = None
        self._version_probed = False

    @classmethod
    def docker(
        cls,
        container: str,
        *,
        user: str | None = None,
        connection: ServerConnection | None = None,
        endpoint: str | None = None,
        shell: bool = False,
    ) -> Self:
        """Build an engine targeting a container via ``docker exec -i``.

        ``TmuxRequest.env`` and ``cwd`` apply to the local ``docker`` client.
        """
        validated = _validate_transport_target(container, "container")
        prefix = ["docker", "exec", "-i"]
        if user is not None:
            prefix += ["-u", user]
        return cls(
            [*prefix, validated],
            connection=connection,
            endpoint=endpoint,
            shell=shell,
        )

    @classmethod
    def kubectl(
        cls,
        pod: str,
        *,
        namespace: str | None = None,
        container: str | None = None,
        connection: ServerConnection | None = None,
        endpoint: str | None = None,
        shell: bool = False,
    ) -> Self:
        """Build an engine targeting a Kubernetes pod via ``kubectl exec -i``.

        ``TmuxRequest.env`` and ``cwd`` apply to the local ``kubectl`` client.
        """
        validated = _validate_transport_target(pod, "pod")
        prefix = ["kubectl", "exec", "-i"]
        if namespace is not None:
            prefix += ["-n", namespace]
        if container is not None:
            prefix += ["-c", container]
        return cls(
            [*prefix, validated, "--"],
            connection=connection,
            endpoint=endpoint,
            shell=shell,
        )

    @classmethod
    def ssh(
        cls,
        host: str,
        *,
        options: Sequence[str] = (),
        connection: ServerConnection | None = None,
        endpoint: str | None = None,
        shell: bool = True,
    ) -> Self:
        """Build an engine targeting a remote host via ``ssh`` (``shell=True``).

        ``TmuxRequest.env`` and ``cwd`` apply to the local ``ssh`` client.
        """
        validated = _validate_transport_target(host, "host")
        return cls(
            ["ssh", *options, validated],
            connection=connection,
            endpoint=endpoint,
            shell=shell,
        )

    @classmethod
    def sandbox(
        cls,
        prefix: Sequence[str],
        *,
        connection: ServerConnection | None = None,
        endpoint: str | None = None,
        shell: bool = False,
    ) -> Self:
        """Build an engine running ``tmux`` inside a sandbox exec wrapper."""
        return cls(
            prefix,
            connection=connection,
            endpoint=endpoint,
            shell=shell,
        )

    @property
    def endpoint(self) -> str:
        """Distinct endpoint label identifying the wrapper target."""
        return self._endpoint

    @property
    def prefix(self) -> tuple[str, ...]:
        """Wrapper command prefix."""
        return self._prefix

    @property
    def shell(self) -> bool:
        """Whether remote ``tmux`` argv is joined into a shell-quoted command."""
        return self._shell

    @property
    def connection(self) -> ServerConnection:
        """Remote tmux binary and server flags."""
        return self._conn

    def with_connection(self, connection: ServerConnection) -> ExecEngine:
        """Return a copy targeting *connection* over the same wrapper prefix."""
        target = (
            connection
            if connection.tmux_bin is not None
            else ServerConnection.of(tmux_bin="tmux", args=connection.args)
        )
        rebound = ExecEngine(
            self._prefix,
            target,
            endpoint=self._endpoint,
            shell=self._shell,
        )
        rebound._version = self._version
        rebound._version_probed = self._version_probed
        return rebound

    def _format_full_argv(self, tmux_argv: Sequence[str]) -> tuple[str, ...]:
        if self._shell:
            return (*self._prefix, shlex.join(tmux_argv))
        return (*self._prefix, *tmux_argv)

    def command_line(self, request: TmuxRequest) -> tuple[str, ...]:
        """Render wrapper prefix followed by remote ``tmux`` argv."""
        tmux_argv, _marker = _prepare_argv_and_guard(self._conn, request)
        return self._format_full_argv(tmux_argv)

    def tmux_version(self) -> str | None:
        """Probe ``tmux -V`` once through the transport prefix."""
        if not self._version_probed:
            self._version_probed = True
            probe = (self._conn.tmux_bin or "tmux", "-V")
            full_argv = self._format_full_argv(probe)
            probe_req = TmuxRequest.from_args("-V", timeout=30.0)
            try:
                result = _run_popen_request(full_argv, probe_req, None, None)
            except (exc.LibTmuxException, exc.TmuxCommandTimeout, OSError):
                return None
            if result.returncode == 0 and result.stdout:
                first_line = result.stdout.splitlines()[0].decode(
                    "utf-8",
                    errors="replace",
                )
                self._version = extract_version_token(first_line) or None
        return self._version

    def execute(self, request: TmuxRequest) -> TmuxResult:
        """Execute *request* through the wrapper prefix."""
        tmux_argv, guard_marker = _prepare_argv_and_guard(self._conn, request)
        full_argv = self._format_full_argv(tmux_argv)
        return _run_popen_request(
            full_argv, request, guard_marker, _build_process_env(request)
        )

    def execute_batch(self, requests: Sequence[TmuxRequest]) -> list[TmuxResult]:
        """Execute *requests* sequentially through the wrapper prefix."""
        return [self.execute(req) for req in requests]

    def spawn_client(self, request: TmuxRequest) -> ClientProcess:
        """Spawn a non-blocking wrapper client process."""
        full_argv = self.command_line(request)
        proc_env = _build_process_env(request)
        try:
            process = subprocess.Popen(
                full_argv,
                stdin=(
                    subprocess.PIPE if request.stdin is not None else subprocess.DEVNULL
                ),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=proc_env,
                cwd=request.cwd,
            )
        except OSError as error:
            raise_if_unusable_tmux(error)
            raise
        _feed_spawned_stdin(process, request.stdin)
        return ClientProcess(argv=full_argv, process=process)


class ControlModeEngine:
    """Persistent ``tmux -u -C`` pipelining engine for ``tmux >= 3.7``.

    Selected canonical commands pipeline over one persistent control client,
    matching only ``flags == 1`` ``%begin``/``%end``/``%error`` blocks so unsolicited
    ``flags == 0`` ``after-*`` hook output cannot corrupt replies. Requests
    with other command names, CLI escapes, or process overrides go through
    :class:`SubprocessEngine` on the same connection. tmux can resolve an
    allowed name as a configured alias. Results still describe the frame tmux
    emits, which can have an empty payload.

    Connection setup can also fall back before dispatch. Transport failures
    during dispatch or reply collection propagate. tmux may already have
    applied some or all of the requested commands. The next request opens a
    fresh control connection after an interrupted exchange.

    Parameters
    ----------
    connection : ServerConnection, optional
        Binary and server flags to dispatch through.
    default_timeout : float
        Default timeout in seconds for control-mode replies.
    """

    def __init__(
        self,
        connection: ServerConnection | None = None,
        *,
        default_timeout: float = 10.0,
    ) -> None:
        validated_default = validate_timeout(default_timeout)
        if validated_default is None:
            msg = "default_timeout must be a positive finite number of seconds"
            raise ValueError(msg)
        self._conn = connection if connection is not None else ServerConnection()
        self._fallback = SubprocessEngine(self._conn)
        self._default_timeout: float = validated_default
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._selector: selectors.BaseSelector | None = None
        self._parser = ControlModeParser()
        self._version_checked = False
        self.unsolicited_frames: collections.deque[ControlFrame] = collections.deque(
            maxlen=1024
        )
        self.notifications: collections.deque[ControlStreamNotification] = (
            collections.deque(maxlen=1024)
        )

    @property
    def endpoint(self) -> None:
        """Local host endpoint (always ``None``)."""
        return None

    @classmethod
    def for_server(
        cls,
        server: ServerConnectionTarget,
        *,
        default_timeout: float = 10.0,
    ) -> ControlModeEngine:
        """Build a control-mode engine using *server*'s effective local connection."""
        engine: object = getattr(server, "engine", None)
        connection: object = None
        if isinstance(engine, TmuxEngine) and engine.endpoint is None:
            connection = getattr(engine, "connection", None)
        if not isinstance(connection, ServerConnection):
            connection = ServerConnection.from_server(server)
        return cls(connection, default_timeout=default_timeout)

    @property
    def connection(self) -> ServerConnection:
        """Underlying :class:`~libtmux._internal.connection.ServerConnection`."""
        return self._conn

    def with_connection(self, connection: ServerConnection) -> t.Self:
        """Return this persistent engine when it already uses *connection*."""
        if connection != self._conn:
            raise exc.EngineConfigurationMismatch(
                self,
                "bind the control engine with ControlModeEngine.for_server(server)",
                server_connection=connection,
                engine_connection=self._conn,
            )
        return self

    def tmux_version(self) -> str | None:
        """Return the memoized tmux version string, or ``None``."""
        return self._conn.tmux_version()

    def command_line(self, request: TmuxRequest) -> tuple[str, ...]:
        """Render the logical argv *request* represents."""
        return self._fallback.command_line(request)

    def _can_use_control_mode(self, request: TmuxRequest) -> bool:
        if (
            request.stdin is not None
            or request.env is not None
            or not request.inherit_env
            or request.cwd is not None
            or request.daemon_guard is not None
            or request.tmux_bin is not None
            or len(request.commands) != 1
        ):
            return False
        if any(flag != "-u" for flag in request.client_args):
            return False
        if request.subcommand not in _CONTROL_MODE_SUBCOMMANDS:
            return False
        command_args = request.command_args
        if request.subcommand == "display-message":
            args = command_args[1:]
            if args[:1] != ("-p",):
                return False
            if args[1:2] in (("-F",), ("-l",)):
                args = args[1:]
            if len(args) != 2 or args[-1].startswith("-"):
                return False
        return all(
            (token == "" or token.isprintable())
            and not any(char in token for char in "\\;'")
            for token in command_args
        )

    def _ensure_version_supported(self) -> None:
        if self._version_checked:
            return
        from libtmux._internal.support.capabilities import (
            capability_since,
            probe_daemon_identity,
            supports_interval,
        )

        min_ver = capability_since("control-mode")
        identity = probe_daemon_identity(self._fallback)
        version = (
            identity.version if identity is not None else self._conn.tmux_version()
        )
        if version is not None and not supports_interval(version, since=min_ver):
            msg = (
                f"ControlModeEngine requires connected tmux {min_ver} or newer "
                f"(observed {version})"
            )
            raise exc.VersionTooLow(msg)
        self._version_checked = True

    def _ensure_connected_locked(
        self, timeout: float, *, check_socket: bool
    ) -> subprocess.Popen[bytes]:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        self._close_locked()
        client_env = dict(os.environ) if check_socket else None
        if check_socket:
            check_socket_args(self._conn.args, env=client_env)
        self._ensure_version_supported()

        # Check that the server is reachable before spawning `-u -C` without a
        # subcommand (which creates an unattached control client on a live server,
        # or exits immediately if no server/sessions exist unless kept alive).
        probe = self._fallback.execute(
            TmuxRequest(
                commands=(("list-sessions", "-F", "#{session_id}"),),
                client_args=("-u",),
                env=client_env,
                inherit_env=client_env is None,
            )
        )
        if probe.returncode != 0 or not probe.stdout.strip():
            msg = (
                probe.stderr.decode("utf-8", errors="replace").strip()
                or "no live session to attach control client"
            )
            raise exc.TmuxTransportError(msg)
        first_session = (
            probe.stdout.splitlines()[0].decode("ascii", errors="replace").strip()
        )

        argv = self._conn.argv(
            "-u",
            "-C",
            "attach-session",
            "-f",
            "no-output,no-detach-on-destroy",
            "-t",
            first_session,
        )
        try:
            proc = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=client_env,
            )
        except OSError as error:
            raise_if_unusable_tmux(error)
            raise

        sel = selectors.DefaultSelector()
        assert proc.stdout is not None
        sel.register(proc.stdout, selectors.EVENT_READ)
        self._proc = proc
        self._selector = sel
        self._parser = ControlModeParser()

        # Drain the initial attach %begin ... 0 / %end ... 0 frame with a ping.
        frames = self._send_and_collect_locked(
            [render_control_command((("display-message", "-p", ""),))],
            timeout=timeout,
            timeout_argv=argv,
        )
        if len(frames) != 1:
            self._close_locked()
            msg = "failed to synchronize control-mode session"
            raise exc.TmuxTransportError(msg)
        return proc

    def _send_and_collect_locked(
        self,
        wire_lines: list[bytes],
        *,
        timeout: float,
        timeout_argv: Sequence[str],
    ) -> list[ControlFrame]:
        assert self._proc is not None
        assert self._proc.stdin is not None

        payload = b"".join(wire_lines)
        try:
            try:
                self._proc.stdin.write(payload)
                self._proc.stdin.flush()
            except BrokenPipeError as err:
                msg = "tmux control-mode stdin pipe closed unexpectedly"
                raise exc.TmuxTransportError(msg) from err
            return self._collect_replies_locked(len(wire_lines), timeout, timeout_argv)
        except BaseException:
            # Replies from the interrupted exchange belong to the old client.
            with contextlib.suppress(BaseException):
                self._close_locked(force=True)
            raise

    def _collect_replies_locked(
        self,
        expected: int,
        timeout: float,
        timeout_argv: Sequence[str],
    ) -> list[ControlFrame]:
        assert self._selector is not None

        replies: list[ControlFrame] = []
        deadline = time.monotonic() + timeout

        while len(replies) < expected:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise exc.TmuxCommandTimeout(timeout_argv, timeout)
            events = self._selector.select(remaining)
            if not events:
                continue
            for key, _ in events:
                chunk = os.read(key.fd, 65536)
                if not chunk:
                    msg = "tmux control-mode client exited before completing replies"
                    raise exc.TmuxTransportError(msg)
                for ev in self._parser.feed(chunk):
                    if isinstance(ev, ControlFrame):
                        if ev.is_command_reply:
                            replies.append(ev)
                        else:
                            self.unsolicited_frames.append(ev)
                    elif isinstance(ev, ControlNotification) and ev.kind == "exit":
                        self.notifications.append(ev)
                    else:
                        self.notifications.append(ev)
        return replies

    @staticmethod
    def _frame_to_result(argv: tuple[str, ...], frame: ControlFrame) -> TmuxResult:
        if frame.ok:
            return TmuxResult(
                argv=argv,
                stdout=frame.payload,
                stderr=b"",
                returncode=0,
            )
        return TmuxResult(
            argv=argv,
            stdout=b"",
            stderr=frame.payload,
            returncode=1,
        )

    def execute(self, request: TmuxRequest) -> TmuxResult:
        """Execute *request*, pipelining over ``tmux -u -C`` when eligible."""
        if not self._can_use_control_mode(request):
            return self._fallback.execute(request)

        argv = self._fallback.command_line(request)
        wire = render_control_command(request.commands)
        timeout = (
            request.timeout if request.timeout is not None else self._default_timeout
        )

        with self._lock:
            try:
                self._ensure_connected_locked(
                    timeout=timeout, check_socket=request._check_socket_path
                )
            except exc.TmuxCommandTimeout:
                raise
            except exc.TmuxTransportError:
                return self._fallback.execute(request)
            frames = self._send_and_collect_locked(
                [wire],
                timeout=timeout,
                timeout_argv=argv,
            )
        return self._frame_to_result(argv, frames[0])

    def execute_batch(self, requests: Sequence[TmuxRequest]) -> list[TmuxResult]:
        """Execute *requests* in order, pipelining contiguous control-eligible runs."""
        if not requests:
            return []
        if not all(self._can_use_control_mode(req) for req in requests):
            results: list[TmuxResult] = []
            run_reqs: list[TmuxRequest] = []

            def flush_run() -> None:
                if not run_reqs:
                    return
                results.extend(self._execute_control_batch(run_reqs))
                run_reqs.clear()

            for req in requests:
                if self._can_use_control_mode(req):
                    run_reqs.append(req)
                else:
                    flush_run()
                    results.append(self._fallback.execute(req))
            flush_run()
            return results
        return self._execute_control_batch(requests)

    def _execute_control_batch(
        self,
        requests: Sequence[TmuxRequest],
    ) -> list[TmuxResult]:
        wire_lines = [render_control_command(req.commands) for req in requests]
        argvs = [self._fallback.command_line(req) for req in requests]
        timeouts = [req.timeout for req in requests if req.timeout is not None]
        timeout = min(timeouts) if timeouts else self._default_timeout

        with self._lock:
            try:
                self._ensure_connected_locked(
                    timeout=timeout,
                    check_socket=any(req._check_socket_path for req in requests),
                )
            except exc.TmuxCommandTimeout:
                raise
            except exc.TmuxTransportError:
                return [self._fallback.execute(req) for req in requests]
            frames = self._send_and_collect_locked(
                wire_lines,
                timeout=timeout,
                timeout_argv=argvs[0],
            )
        return [
            self._frame_to_result(argv, frame)
            for argv, frame in zip(argvs, frames, strict=True)
        ]

    def close(self) -> None:
        """Detach and reap the persistent ``tmux -u -C`` client if active."""
        with self._lock:
            self._close_locked()

    def _close_locked(self, *, force: bool = False) -> None:
        selector, self._selector = self._selector, None
        proc, self._proc = self._proc, None
        if selector is not None:
            with contextlib.suppress(Exception):
                selector.close()
        if proc is None:
            return
        try:
            if force:
                # Kill the client before closing its possibly buffered stdin.
                proc.kill()
                proc.wait()
                return
            if proc.stdin is not None:
                with contextlib.suppress(OSError):
                    # Empty newline detaches tmux -C cleanly.
                    proc.stdin.write(b"\n")
                    proc.stdin.close()
            if proc.poll() is None:
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    proc.terminate()
                    try:
                        proc.wait(timeout=1.0)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
        finally:
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                if pipe is not None:
                    with contextlib.suppress(OSError):
                        pipe.close()

    def __enter__(self) -> t.Self:
        """Enter context manager."""
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: types.TracebackType | None,
    ) -> None:
        """Close the persistent control client on context exit."""
        self.close()


class ControlClient:
    r"""Stateful ``tmux -u -C`` session client for subscriptions and live events.

    Spawns ``tmux -u -C attach-session`` on ``tmux >= 3.7``, drains the initial
    unsolicited attach guard (``flags == 0``), matches only solicited
    (``flags == 1``) ``%begin`` / ``%end`` / ``%error`` frames to
    :meth:`run_command` callers so asynchronous ``after-*`` hooks never corrupt
    command replies, and streams ``%subscription-changed``, ``%output``,
    ``%layout-change``, ``%pause``, ``%continue``, and ``%exit`` notifications.

    Parameters
    ----------
    server : ServerConnectionTarget
        Target :class:`~libtmux.Server`.
    session : str or object, optional
        Session ID (e.g. ``"$0"``) or :class:`~libtmux.Session` to attach;
        defaults to the first live session on *server*.
    default_timeout : float
        Default timeout in seconds for control commands and waits.
    max_events : int
        Maximum queued notifications retained between :meth:`poll_events`
        drains (default ``4096``); older notifications drop when full.

    Examples
    --------
    >>> from libtmux.engine import ControlClient
    >>> if server.capabilities().supports("control-mode"):
    ...     with ControlClient(server, session) as ctl:
    ...         frame = ctl.run_command("display-message", "-p", "#{session_name}")
    ...         ok = frame.ok and len(frame.lines) == 1
    ... else:
    ...     ok = True
    >>> ok
    True
    """

    def __init__(
        self,
        server: ServerConnectionTarget,
        session: object | None = None,
        *,
        default_timeout: float = 10.0,
        max_events: int = 4096,
    ) -> None:
        validated_default = validate_timeout(default_timeout)
        if validated_default is None:
            msg = "default_timeout must be a positive finite number of seconds"
            raise ValueError(msg)
        if (
            isinstance(max_events, bool)
            or not isinstance(max_events, int)
            or max_events <= 0
        ):
            msg = "max_events must be a positive integer"
            raise ValueError(msg)
        engine: object = getattr(server, "engine", None)
        connection: object = None
        if isinstance(engine, TmuxEngine) and engine.endpoint is None:
            connection = getattr(engine, "connection", None)
        if not isinstance(connection, ServerConnection):
            connection = ServerConnection.from_server(server)
        self._conn = connection
        self._probe_engine = SubprocessEngine(self._conn)
        if session is None:
            self._session_target: str | None = None
        elif isinstance(session, str):
            self._session_target = session
        else:
            sid = getattr(session, "session_id", None)
            if not isinstance(sid, str) or not sid:
                msg = "session must be a session_id string, Session, or None"
                raise TypeError(msg)
            self._session_target = sid
        self._default_timeout: float = validated_default
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._selector: selectors.BaseSelector | None = None
        self._parser = ControlModeParser()
        self.unsolicited_frames: collections.deque[ControlFrame] = collections.deque(
            maxlen=1024
        )
        self._replies: list[ControlFrame] = []
        self._events: collections.deque[ControlStreamNotification] = collections.deque(
            maxlen=max_events
        )

    @property
    def connection(self) -> ServerConnection:
        """Underlying :class:`~libtmux._internal.connection.ServerConnection`."""
        return self._conn

    def open(self, *, timeout: float | None = None) -> Self:
        """Spawn and synchronize the ``tmux -u -C`` client if not already open."""
        effective = (
            self._default_timeout
            if timeout is None
            else (validate_timeout(timeout) or self._default_timeout)
        )
        with self._lock:
            self._ensure_open_locked(effective)
        return self

    def _ensure_open_locked(self, timeout: float) -> subprocess.Popen[bytes]:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        self._close_locked()

        from libtmux._internal.support.capabilities import (
            capability_since,
            probe_daemon_identity,
            supports_interval,
        )

        min_ver = capability_since("control-mode")
        identity = probe_daemon_identity(self._probe_engine)
        version = (
            identity.version if identity is not None else self._conn.tmux_version()
        )
        if version is not None and not supports_interval(version, since=min_ver):
            msg = (
                f"ControlClient requires connected tmux {min_ver} or newer "
                f"(observed {version})"
            )
            raise exc.VersionTooLow(msg)

        client_env = dict(os.environ)
        check_socket_args(self._conn.args, env=client_env)

        target_session = self._session_target
        if target_session is None:
            probe = self._probe_engine.execute(
                TmuxRequest(
                    commands=(("list-sessions", "-F", "#{session_id}"),),
                    client_args=("-u",),
                    env=client_env,
                    inherit_env=False,
                )
            )
            if probe.returncode != 0 or not probe.stdout.strip():
                msg = (
                    probe.stderr.decode("utf-8", errors="replace").strip()
                    or "no live session to attach control client"
                )
                raise exc.TmuxTransportError(msg)
            target_session = (
                probe.stdout.splitlines()[0].decode("ascii", errors="replace").strip()
            )

        argv = self._conn.argv("-u", "-C", "attach-session", "-t", target_session)
        try:
            proc = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=client_env,
            )
        except OSError as error:
            raise_if_unusable_tmux(error)
            raise

        sel = selectors.DefaultSelector()
        assert proc.stdout is not None
        sel.register(proc.stdout, selectors.EVENT_READ)
        self._proc = proc
        self._selector = sel
        self._parser = ControlModeParser()

        # Synchronize past the initial unsolicited attach block (flags == 0).
        ping_line = render_control_command((("display-message", "-p", ""),))
        frame = self._send_one_locked(ping_line, timeout=timeout, timeout_argv=argv)
        if not frame.ok:
            self._close_locked(force=True)
            msg = (
                frame.payload.decode("utf-8", errors="replace").strip()
                or "failed to attach control client"
            )
            raise exc.TmuxTransportError(msg)
        return proc

    def _send_one_locked(
        self,
        wire_line: bytes,
        *,
        timeout: float,
        timeout_argv: Sequence[str],
    ) -> ControlFrame:
        assert self._proc is not None
        assert self._proc.stdin is not None
        assert self._selector is not None

        try:
            try:
                self._proc.stdin.write(wire_line)
                self._proc.stdin.flush()
            except BrokenPipeError as err:
                msg = "tmux control-mode stdin pipe closed unexpectedly"
                raise exc.TmuxTransportError(msg) from err
            return self._collect_one_reply_locked(timeout, timeout_argv)
        except BaseException:
            with contextlib.suppress(BaseException):
                self._close_locked(force=True)
            raise

    def _collect_one_reply_locked(
        self,
        timeout: float,
        timeout_argv: Sequence[str],
    ) -> ControlFrame:
        assert self._selector is not None
        deadline = time.monotonic() + timeout
        while not self._replies:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise exc.TmuxCommandTimeout(timeout_argv, timeout)
            ready = self._selector.select(remaining)
            if not ready:
                continue
            for key, _ in ready:
                chunk = os.read(key.fd, 65536)
                if not chunk:
                    msg = "tmux control-mode client exited before completing reply"
                    raise exc.TmuxTransportError(msg)
                for ev in self._parser.feed_bytes(chunk):
                    if isinstance(ev, ControlFrame):
                        if ev.is_command_reply:
                            self._replies.append(ev)
                        else:
                            self.unsolicited_frames.append(ev)
                    else:
                        self._events.append(ev)
        return self._replies.pop(0)

    def run_command(
        self,
        *args: str,
        timeout: float | None = None,
    ) -> ControlFrame:
        """Submit one structured command over ``tmux -u -C`` and return its frame."""
        if not args or all(not token.strip() for token in args):
            msg = "control-mode command cannot be empty"
            raise ValueError(msg)
        wire_line = render_control_command((tuple(args),))
        effective = (
            self._default_timeout
            if timeout is None
            else (validate_timeout(timeout) or self._default_timeout)
        )
        with self._lock:
            self._ensure_open_locked(effective)
            return self._send_one_locked(
                wire_line,
                timeout=effective,
                timeout_argv=self._conn.argv(*args),
            )

    def subscribe(
        self,
        name: str,
        target: str,
        format_string: str,
        *,
        timeout: float | None = None,
    ) -> ControlFrame:
        """Register a ``refresh-client -B name:target:format`` subscription."""
        if not name or ":" in name:
            msg = "subscription name must be non-empty and cannot contain ':'"
            raise ValueError(msg)
        if ":" in target:
            msg = "subscription target cannot contain ':'"
            raise ValueError(msg)
        spec = f"{name}:{target}:{format_string}"
        return self.run_command("refresh-client", "-B", spec, timeout=timeout)

    def unsubscribe(
        self,
        name: str,
        *,
        timeout: float | None = None,
    ) -> ControlFrame:
        """Remove a registered subscription via ``refresh-client -B name``."""
        if not name or ":" in name:
            msg = "subscription name must be non-empty and cannot contain ':'"
            raise ValueError(msg)
        return self.run_command("refresh-client", "-B", name, timeout=timeout)

    def set_client_flags(
        self,
        *flags: str,
        timeout: float | None = None,
    ) -> ControlFrame:
        """Update control-client flags via ``refresh-client -f``."""
        if not flags:
            msg = "set_client_flags() requires at least one flag"
            raise ValueError(msg)
        return self.run_command(
            "refresh-client", "-f", ",".join(flags), timeout=timeout
        )

    def set_pane_output(
        self,
        pane_id: str,
        action: t.Literal["on", "off", "pause", "continue"],
        *,
        timeout: float | None = None,
    ) -> ControlFrame:
        """Control pane output delivery via ``refresh-client -A pane:action``."""
        if action not in ("on", "off", "pause", "continue"):
            msg = f"invalid pane output action: {action!r}"
            raise ValueError(msg)
        return self.run_command(
            "refresh-client",
            "-A",
            f"{pane_id}:{action}",
            timeout=timeout,
        )

    def poll_events(self, timeout: float = 0.0) -> list[ControlStreamNotification]:
        """Drain queued notifications, optionally polling the pipe up to *timeout*."""
        if timeout < 0:
            msg = "timeout must be >= 0"
            raise ValueError(msg)
        with self._lock:
            if self._selector is not None and self._proc is not None:
                deadline = time.monotonic() + timeout
                while True:
                    remaining = max(0.0, deadline - time.monotonic())
                    ready = self._selector.select(remaining)
                    if not ready:
                        break
                    eof = False
                    for key, _ in ready:
                        chunk = os.read(key.fd, 65536)
                        if not chunk:
                            eof = True
                            break
                        for ev in self._parser.feed_bytes(chunk):
                            if isinstance(ev, ControlFrame):
                                self.unsolicited_frames.append(ev)
                            else:
                                self._events.append(ev)
                    if eof or timeout == 0.0:
                        break
            drained = list(self._events)
            self._events.clear()
            return drained

    def wait_for_subscription(
        self,
        name: str,
        *,
        predicate: t.Callable[[SubscriptionChanged], bool] | None = None,
        timeout: float | None = None,
    ) -> SubscriptionChanged:
        """Wait until a matching ``%subscription-changed`` event arrives."""
        effective = (
            self._default_timeout
            if timeout is None
            else (validate_timeout(timeout) or self._default_timeout)
        )
        deadline = time.monotonic() + effective
        with self._lock:
            self._ensure_open_locked(effective)
            while True:
                for idx, ev in enumerate(self._events):
                    if (
                        isinstance(ev, SubscriptionChanged)
                        and ev.name == name
                        and (predicate is None or predicate(ev))
                    ):
                        del self._events[idx]
                        return ev
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise exc.TmuxCommandTimeout(
                        self._conn.argv("refresh-client", "-B", name),
                        effective,
                    )
                assert self._selector is not None
                ready = self._selector.select(remaining)
                if not ready:
                    continue
                for key, _ in ready:
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        msg = (
                            "tmux control-mode client exited while waiting for "
                            f"subscription {name!r}"
                        )
                        raise exc.TmuxTransportError(msg)
                    for ev in self._parser.feed_bytes(chunk):
                        if isinstance(ev, ControlFrame):
                            self.unsolicited_frames.append(ev)
                        else:
                            self._events.append(ev)

    def close(self) -> None:
        """Detach and reap the ``tmux -u -C`` client subprocess."""
        with self._lock:
            self._close_locked()

    def _close_locked(self, *, force: bool = False) -> None:
        selector, self._selector = self._selector, None
        proc, self._proc = self._proc, None
        if selector is not None:
            with contextlib.suppress(Exception):
                selector.close()
        if proc is None:
            return
        try:
            if force:
                proc.kill()
                proc.wait()
                return
            if proc.stdin is not None:
                with contextlib.suppress(OSError):
                    proc.stdin.write(b"\n")
                    proc.stdin.close()
            if proc.poll() is None:
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    proc.terminate()
                    try:
                        proc.wait(timeout=1.0)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
        finally:
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                if pipe is not None:
                    with contextlib.suppress(OSError):
                        pipe.close()

    def __enter__(self) -> Self:
        """Attach and synchronize the control client."""
        return self.open()

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: types.TracebackType | None,
    ) -> None:
        """Detach and reap the control client on exit."""
        self.close()
