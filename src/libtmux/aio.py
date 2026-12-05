"""Asynchronous tmux server and subprocess transport over :mod:`libtmux.engine`."""

from __future__ import annotations

import asyncio
import contextlib
import os
import secrets
import subprocess
import typing as t
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from libtmux import exc
from libtmux._compat import _UNSET, _UnsetType
from libtmux._internal.connection import (
    ServerConnection,
    ServerConnectionTarget,
    merge_connection_constraints,
)
from libtmux._internal.daemon_guard import (
    DaemonGuard,
    is_daemon_guard_refusal,
)
from libtmux._internal.env import check_socket_path_length, socket_path_from_env
from libtmux._internal.invocation import (
    raise_if_unusable_tmux,
    validate_timeout,
)
from libtmux._internal.protocols import HasConnection, SupportsTmuxVersion
from libtmux._internal.support.capabilities import (
    capability_since,
    extract_version_token,
    normalize_version_for_loose,
    supports_interval,
)
from libtmux._internal.types import StrPath
from libtmux.common import (
    CmdArg,
    _command_output_lines,
    _resolve_timeout,
    escape_trailing_separator,
    raise_if_stderr,
)
from libtmux.engine import (
    AsyncTmuxEngine,
    TmuxRequest,
    TmuxResult,
    _prepare_argv_and_guard,
    _prepare_local_launch,
)
from libtmux.neo import OutputsRaw, _split_records, get_output_format, parse_output

__all__ = (
    "AsyncCommandResult",
    "AsyncServer",
    "AsyncSubprocessEngine",
    "adispatch",
    "adispatch_batch",
)


@t.runtime_checkable
class _SupportsAsyncBatchExecution(t.Protocol):
    async def execute_batch(
        self, requests: Sequence[TmuxRequest]
    ) -> list[TmuxResult]: ...


@t.runtime_checkable
class _SupportsAsyncConnection(HasConnection, t.Protocol):
    def with_connection(self, connection: ServerConnection) -> AsyncTmuxEngine: ...


async def _reap_async_process(process: asyncio.subprocess.Process) -> None:
    """Kill, close pipe transports, and reap an aborted async tmux client."""
    if process.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
    transport = getattr(process, "_transport", None)
    if isinstance(transport, asyncio.BaseTransport):
        transport.close()
    await process.wait()


async def _cancel_and_reap(
    process: asyncio.subprocess.Process,
    comm_task: asyncio.Task[tuple[bytes, bytes]],
) -> None:
    """Cancel *comm_task* and finish reaping *process* even under repeated cancels."""
    comm_task.cancel()
    reap_task = asyncio.create_task(_reap_async_process(process))
    extra_cancel: asyncio.CancelledError | None = None
    try:
        while not reap_task.done():
            try:
                await asyncio.shield(reap_task)
            except asyncio.CancelledError as err:
                extra_cancel = err
    finally:
        with contextlib.suppress(BaseException):
            await comm_task
    if extra_cancel is not None:
        raise extra_cancel


@dataclass(frozen=True, slots=True)
class AsyncCommandResult:
    r"""Decoded line and raw-byte result returned by :mod:`libtmux.aio` calls.

    Attributes
    ----------
    cmd : list[str]
        Full command vector dispatched by the engine.
    stdout : list[str]
        UTF-8 decoded standard-output lines, trailing empty lines removed.
    stderr : list[str]
        UTF-8 decoded standard-error lines, empty lines removed.
    raw_stdout : bytes
        Unmodified standard-output bytes.
    raw_stderr : bytes
        Unmodified standard-error bytes.
    returncode : int
        Exit status reported by tmux.

    Examples
    --------
    >>> from libtmux.aio import AsyncCommandResult
    >>> res = AsyncCommandResult.from_raw(
    ...     TmuxResult(argv=("tmux", "display-message", "-p", "hi"), stdout=b"hi\n"),
    ...     subcommand="display-message",
    ... )
    >>> res.stdout, res.ok
    (['hi'], True)
    """

    cmd: list[str]
    stdout: list[str]
    stderr: list[str]
    raw_stdout: bytes
    raw_stderr: bytes
    returncode: int

    @property
    def ok(self) -> bool:
        """Return ``True`` when ``returncode == 0``."""
        return self.returncode == 0

    @classmethod
    def from_raw(
        cls,
        result: TmuxResult,
        *,
        subcommand: str = "",
    ) -> AsyncCommandResult:
        """Adapt a raw :class:`~libtmux.engine.TmuxResult` with ``tmux_cmd`` parity."""
        stdout_lines, stderr_lines = _command_output_lines(
            result, subcommand=subcommand
        )
        return cls(
            cmd=list(result.argv),
            stdout=stdout_lines,
            stderr=stderr_lines,
            raw_stdout=result.stdout,
            raw_stderr=result.stderr,
            returncode=result.returncode,
        )


class AsyncSubprocessEngine:
    r"""Asynchronous engine awaiting a ``tmux`` CLI process per request.

    Terminates and reaps child processes on cancellation and deadline expiry so
    aborted coroutines never leak orphan ``tmux`` clients.

    Parameters
    ----------
    connection : ServerConnection, optional
        Binary and server flags to dispatch through.

    Examples
    --------
    >>> import asyncio
    >>> from libtmux.aio import AsyncSubprocessEngine, adispatch
    >>> engine = AsyncSubprocessEngine.for_server(server)
    >>> asyncio.run(adispatch(engine, "display-message", "-p", "hi")).stdout
    ['hi']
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
    ) -> AsyncSubprocessEngine:
        """Build an async engine from an explicit binary path and server flags."""
        return cls(ServerConnection.of(tmux_bin, server_args))

    @classmethod
    def for_server(cls, server: ServerConnectionTarget) -> AsyncSubprocessEngine:
        """Build an async engine targeting *server*'s configured socket and flags."""
        return cls(ServerConnection.from_server(server))

    def with_connection(
        self,
        connection: ServerConnection,
    ) -> AsyncSubprocessEngine:
        """Return a new async engine dispatching over *connection*."""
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
        argv, _ = _prepare_argv_and_guard(self._conn, request)
        return argv

    async def execute(self, request: TmuxRequest) -> TmuxResult:
        """Execute *request* via :func:`asyncio.create_subprocess_exec`."""
        argv, guard_marker, proc_env = _prepare_local_launch(self._conn, request)
        stdin_mode = (
            asyncio.subprocess.PIPE
            if request.stdin is not None
            else asyncio.subprocess.DEVNULL
        )

        try:
            process = await asyncio.create_subprocess_exec(
                *argv,
                stdin=stdin_mode,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=proc_env,
                cwd=request.cwd,
            )
        except OSError as error:
            raise_if_unusable_tmux(error)
            raise

        comm_task = asyncio.create_task(process.communicate(input=request.stdin))
        try:
            if request.timeout is not None:
                stdout_bytes, stderr_bytes = await asyncio.wait_for(
                    comm_task,
                    timeout=request.timeout,
                )
            else:
                stdout_bytes, stderr_bytes = await comm_task
        except TimeoutError:
            await _cancel_and_reap(process, comm_task)
            assert request.timeout is not None
            raise exc.TmuxCommandTimeout(argv, request.timeout) from None
        except BaseException:
            await _cancel_and_reap(process, comm_task)
            raise

        returncode = process.returncode if process.returncode is not None else -1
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
        )

    async def execute_batch(
        self,
        requests: Sequence[TmuxRequest],
    ) -> list[TmuxResult]:
        """Execute *requests* sequentially in order."""
        return [await self.execute(req) for req in requests]


async def adispatch(
    engine: AsyncTmuxEngine,
    *args: CmdArg,
    client_args: Sequence[str] = (),
    stdin: bytes | None = None,
    timeout: float | None = None,
    env: Mapping[str, str] | None = None,
    inherit_env: bool = True,
    cwd: StrPath | None = None,
    daemon_guard: DaemonGuard | None = None,
    _check_socket_path: bool = False,
) -> AsyncCommandResult:
    """Execute one tmux command over an :class:`~libtmux.engine.AsyncTmuxEngine`."""
    request = TmuxRequest.from_args(
        *args,
        client_args=client_args,
        stdin=stdin,
        timeout=timeout,
        env=env,
        inherit_env=inherit_env,
        cwd=cwd,
        daemon_guard=daemon_guard,
        _check_socket_path=_check_socket_path,
    )
    raw = await engine.execute(request)
    return AsyncCommandResult.from_raw(raw, subcommand=request.subcommand)


async def adispatch_batch(
    engine: AsyncTmuxEngine,
    commands: Sequence[Sequence[CmdArg] | TmuxRequest],
    *,
    timeout: float | None = None,
    _check_socket_path: bool = False,
) -> list[AsyncCommandResult]:
    """Apply the timeout to command vectors. Explicit requests keep their own."""
    requests = [
        item
        if isinstance(item, TmuxRequest)
        else TmuxRequest.from_args(
            *item,
            timeout=timeout,
            _check_socket_path=_check_socket_path,
        )
        for item in commands
    ]
    if isinstance(engine, _SupportsAsyncBatchExecution):
        raw_results = await engine.execute_batch(requests)
    else:
        raw_results = [await engine.execute(req) for req in requests]
    return [
        AsyncCommandResult.from_raw(raw, subcommand=req.subcommand)
        for req, raw in zip(requests, raw_results, strict=True)
    ]


class AsyncServer:
    """Asynchronous counterpart to :class:`~libtmux.Server`.

    Parameters
    ----------
    socket_name : str, optional
        Server socket name (``-L``).
    socket_path : str or pathlib.Path, optional
        Server socket path (``-S``).
    config_file : str, optional
        Configuration file path (``-f``).
    colors : int, optional
        ``256`` or ``88`` terminal color flag.
    tmux_bin : str, optional
        Explicit ``tmux`` executable path.
    engine : AsyncTmuxEngine, optional
        Custom asynchronous transport; defaults to :class:`AsyncSubprocessEngine`.

    Examples
    --------
    >>> import asyncio
    >>> from libtmux.aio import AsyncServer
    >>> async_srv = AsyncServer(socket_name=server.socket_name)
    >>> asyncio.run(async_srv.is_alive())
    True
    """

    def __init__(
        self,
        socket_name: str | None = None,
        socket_path: StrPath | None = None,
        config_file: str | None = None,
        colors: int | None = None,
        tmux_bin: str | None = None,
        *,
        engine: AsyncTmuxEngine | None = None,
        timeout: float | None = None,
    ) -> None:
        self._timeout = validate_timeout(timeout)
        if socket_path is not None:
            check_socket_path_length(socket_path)
        self.socket_name = socket_name
        self.socket_path = socket_path
        self.config_file = config_file
        self.colors = colors
        self.tmux_bin = tmux_bin
        self._engine = engine
        self._default_engine: AsyncSubprocessEngine | None = None
        self._version_lock = asyncio.Lock()
        self._cached_tmux_version: str | _UnsetType | None = _UNSET
        if engine is not None and isinstance(engine, HasConnection):
            _ = self.engine

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> t.Self:
        """Return an :class:`AsyncServer` bound to the socket named by ``$TMUX``.

        Examples
        --------
        >>> from libtmux.aio import AsyncServer
        >>> AsyncServer.from_env({"TMUX": "/tmp/tmux-1000/work,123,0"}).socket_path
        '/tmp/tmux-1000/work'
        """
        return cls(socket_path=socket_path_from_env(env))

    @property
    def timeout(self) -> float | None:
        """Default positive finite timeout in seconds, or ``None``."""
        return self._timeout

    @timeout.setter
    def timeout(self, value: float | None) -> None:
        self._timeout = validate_timeout(value)

    @property
    def connection(self) -> ServerConnection:
        """Connection flags derived from this server's socket and binary fields."""
        return ServerConnection.from_server(self)

    @property
    def engine(self) -> AsyncTmuxEngine:
        """Resolved :class:`~libtmux.engine.AsyncTmuxEngine` for dispatch."""
        conn = self.connection
        injected = self._engine
        if injected is not None:
            if conn.is_unconfigured or not isinstance(injected, HasConnection):
                return injected
            resolution = merge_connection_constraints(injected.connection, conn)
            if resolution.conflicts:
                fields = ", ".join(resolution.conflicts)
                raise exc.EngineConfigurationMismatch(
                    injected,
                    f"explicit AsyncServer {fields} constraint conflicts with engine",
                    server_connection=conn,
                    engine_connection=injected.connection,
                )
            if not resolution.missing:
                return injected
            if not isinstance(injected, _SupportsAsyncConnection):
                fields = ", ".join(resolution.missing)
                raise exc.EngineConfigurationMismatch(
                    injected,
                    f"pinned async engine cannot safely rebind to add {fields}",
                    server_connection=conn,
                    engine_connection=injected.connection,
                )
            return injected.with_connection(resolution.connection)
        default = self._default_engine
        if default is None or default.connection != conn:
            default = AsyncSubprocessEngine(conn)
            self._default_engine = default
        return default

    async def cmd(
        self,
        cmd: str,
        *args: CmdArg,
        target: str | int | None = None,
        timeout: float | _UnsetType | None = _UNSET,
        client_args: Sequence[str] = (),
        stdin: bytes | None = None,
        env: Mapping[str, str] | None = None,
        inherit_env: bool = True,
        cwd: StrPath | None = None,
        daemon_guard: DaemonGuard | None = None,
    ) -> AsyncCommandResult:
        """Execute one tmux command asynchronously."""
        effective_timeout = _resolve_timeout(timeout, self._timeout)
        full_args: tuple[CmdArg, ...] = (
            ("-t", str(target), *args) if target is not None else args
        )
        return await adispatch(
            self.engine,
            cmd,
            *full_args,
            client_args=client_args,
            stdin=stdin,
            timeout=effective_timeout,
            env=env,
            inherit_env=inherit_env,
            cwd=cwd,
            daemon_guard=daemon_guard,
            _check_socket_path=True,
        )

    async def cmd_batch(
        self,
        commands: Sequence[Sequence[CmdArg] | TmuxRequest],
    ) -> list[AsyncCommandResult]:
        """Apply the server timeout to vectors. Explicit requests keep their own."""
        return await adispatch_batch(
            self.engine,
            commands,
            timeout=self._timeout,
            _check_socket_path=True,
        )

    async def is_alive(self) -> bool:
        """Return ``True`` when ``list-sessions`` exits zero."""
        try:
            res = await self.cmd("list-sessions")
        except exc.EngineConfigurationMismatch:
            raise
        except Exception:  # noqa: BLE001
            return False
        return res.ok

    async def raise_if_dead(self) -> None:
        """Raise :exc:`subprocess.CalledProcessError` when unreachable."""
        res = await self.cmd("list-sessions")
        if not res.ok:
            raise subprocess.CalledProcessError(
                res.returncode,
                res.cmd,
                output="\n".join(res.stdout),
                stderr="\n".join(res.stderr),
            )

    async def _resolve_tmux_version(self) -> str | None:
        if not isinstance(self._cached_tmux_version, _UnsetType):
            return self._cached_tmux_version
        async with self._version_lock:
            if not isinstance(self._cached_tmux_version, _UnsetType):
                return self._cached_tmux_version
            engine = self.engine
            if isinstance(engine, AsyncSubprocessEngine):
                needs_strip = (
                    "TMUX" in os.environ and not engine.connection.names_server
                )
                clean_env = (
                    {k: v for k, v in os.environ.items() if k != "TMUX"}
                    if needs_strip
                    else None
                )
                marker = f"__libtmux_cap_{secrets.token_hex(6)}_"
                probe = await engine.execute(
                    TmuxRequest(
                        commands=(
                            (
                                "run-shell",
                                "-C",
                                f"{marker}#{{version}}/#{{pid}}/#{{start_time}}",
                            ),
                        ),
                        client_args=("-u", "-N"),
                        env=clean_env,
                        timeout=self._timeout if self._timeout is not None else 5.0,
                    )
                )
                stderr_text = probe.stderr.decode("utf-8", errors="replace")
                prefix = f"unknown command: {marker}"
                for raw_line in stderr_text.splitlines():
                    idx = raw_line.find(prefix)
                    if idx != -1:
                        parts = raw_line[idx + len(prefix) :].strip().split("/")
                        if len(parts) == 3 and parts[0]:
                            self._cached_tmux_version = parts[0]
                            return parts[0]
                res = await adispatch(engine, "-V", timeout=self._timeout)
                version = (
                    extract_version_token(res.stdout[0])
                    if res.ok and res.stdout
                    else None
                )
                self._cached_tmux_version = version
                return version
            if isinstance(engine, SupportsTmuxVersion):
                version = engine.tmux_version()
                self._cached_tmux_version = version
                return version
            return None

    async def list_sessions(
        self,
        *,
        tmux_version: str | None = None,
    ) -> OutputsRaw:
        """Query session dictionaries asynchronously via :mod:`libtmux.neo` formats."""
        resolved_ver = tmux_version
        if resolved_ver is None:
            probed = await self._resolve_tmux_version()
            resolved_ver = (
                normalize_version_for_loose(probed) if probed is not None else "3.3a"
            )
        fields, fmt = get_output_format("list-sessions", resolved_ver)
        res = await self.cmd("list-sessions", f"-F{fmt}", client_args=("-u",))
        if res.returncode or res.stderr:
            return []
        return [
            parse_output(record, "list-sessions", resolved_ver)
            for record in _split_records(res.stdout, len(fields))
        ]

    async def kill(self) -> None:
        """Send ``kill-server`` asynchronously."""
        await self.cmd("kill-server")

    async def _require_wait_for_inspect(self, label: str) -> None:
        min_ver = capability_since("wait-for-inspect")
        version = await self._resolve_tmux_version()
        if version is not None:
            if not supports_interval(version, since=min_ver):
                msg = f"{label} requires tmux {min_ver}+ (observed {version})"
                raise exc.VersionTooLow(msg)
            return
        msg = f"{label} requires tmux {min_ver}+"
        raise exc.VersionTooLow(msg)

    @t.overload
    async def wait_for(
        self,
        channel: str,
        *,
        list_waiters: t.Literal[True],
        lock: None = None,
        unlock: None = None,
        set_flag: None = None,
        wake_waiter: None = None,
        timeout: None = None,
    ) -> list[str]: ...

    @t.overload
    async def wait_for(
        self,
        channel: str,
        *,
        lock: bool | None = None,
        unlock: bool | None = None,
        set_flag: bool | None = None,
        list_waiters: t.Literal[False] | None = None,
        wake_waiter: str | None = None,
        timeout: float | None = None,
    ) -> None: ...

    @t.overload
    async def wait_for(
        self,
        channel: str,
        *,
        lock: bool | None = None,
        unlock: bool | None = None,
        set_flag: bool | None = None,
        list_waiters: bool | None = None,
        wake_waiter: str | None = None,
        timeout: float | None = None,
    ) -> list[str] | None: ...

    async def wait_for(
        self,
        channel: str,
        *,
        lock: bool | None = None,
        unlock: bool | None = None,
        set_flag: bool | None = None,
        list_waiters: bool | None = None,
        wake_waiter: str | None = None,
        timeout: float | None = None,
    ) -> list[str] | None:
        """Wait for, signal, lock, or inspect a channel asynchronously.

        Cancelling an awaiting :class:`asyncio.Task` or exceeding *timeout*
        terminates and reaps the spawned ``tmux wait-for`` client deterministically.
        On ``tmux >= 3.8``, ``cmd_wait_for_client_lost`` withdraws the cancelled
        client from the server's waiter and locker queues immediately; on
        ``tmux < 3.8``, the OS subprocess is reaped while the server retains
        the disconnected waiter entry until *channel* is signalled or flushed.

        Parameters
        ----------
        channel : str
            Channel name.
        lock : bool, optional
            Lock the channel (``-L`` flag).
        unlock : bool, optional
            Unlock the channel (``-U`` flag).
        set_flag : bool, optional
            Set the channel flag and wake waiters (``-S`` flag).
        list_waiters : bool, optional
            List client names currently waiting on or locking *channel*
            (``-l`` flag, requires ``tmux >= 3.8``). Returns ``list[str]``.
        wake_waiter : str, optional
            Wake one named client on *channel* without waking sibling waiters
            (``-w`` flag, requires ``tmux >= 3.8``).
        timeout : float, optional
            Positive finite seconds for an ordinary signal wait, or ``None``
            (the default) to wait indefinitely even when :attr:`timeout` is set.
            Immediate actions (*set_flag*, *unlock*, *list_waiters*,
            *wake_waiter*) inherit :attr:`timeout`.

        Returns
        -------
        list[str] | None
            Waiting and locking client names when ``list_waiters=True``, else
            ``None``.

        Examples
        --------
        >>> import asyncio
        >>> from libtmux.aio import AsyncServer, AsyncSubprocessEngine
        >>> async_srv = AsyncServer(engine=AsyncSubprocessEngine.for_server(server))
        >>> asyncio.run(async_srv.wait_for("aio_doc_chan", set_flag=True))
        >>> asyncio.run(async_srv.wait_for("aio_doc_chan", timeout=0.5))
        """
        if wake_waiter is not None and not wake_waiter:
            msg = "wake_waiter must be a non-empty client name"
            raise ValueError(msg)

        has_inspect = bool(list_waiters) or wake_waiter is not None
        if (
            has_inspect
            and sum(
                bool(flag)
                for flag in (
                    lock,
                    unlock,
                    set_flag,
                    list_waiters,
                    wake_waiter is not None,
                )
            )
            > 1
        ):
            msg = (
                "list_waiters and wake_waiter cannot be combined with other "
                "wait-for action flags"
            )
            raise ValueError(msg)

        if timeout is not None:
            validate_timeout(timeout)
            if lock or unlock or set_flag or has_inspect:
                msg = "timeout bounds only an ordinary signal wait"
                raise ValueError(msg)

        if list_waiters:
            await self._require_wait_for_inspect("list_waiters")
        elif wake_waiter is not None:
            await self._require_wait_for_inspect("wake_waiter")

        tmux_args: tuple[str, ...] = ()
        if list_waiters:
            tmux_args += ("-l",)
        elif wake_waiter is not None:
            tmux_args += ("-w", escape_trailing_separator(wake_waiter))
        else:
            if lock:
                tmux_args += ("-L",)
            if unlock:
                tmux_args += ("-U",)
            if set_flag:
                tmux_args += ("-S",)
        tmux_args += (escape_trailing_separator(channel),)

        if timeout is not None:
            proc = await self.cmd("wait-for", *tmux_args, timeout=timeout)
        elif ((set_flag or unlock) and not lock) or has_inspect:
            proc = await self.cmd("wait-for", *tmux_args)
        else:
            proc = await self.cmd("wait-for", *tmux_args, timeout=None)

        raise_if_stderr(proc, "wait-for")
        if list_waiters:
            return list(proc.stdout)
        return None

    async def list_waiters(self, channel: str) -> list[str]:
        r"""List client names waiting on or locking *channel* (``tmux >= 3.8``).

        Examples
        --------
        >>> import asyncio
        >>> from libtmux.aio import AsyncServer
        >>> from libtmux.engine import TmuxRequest, TmuxResult
        >>> class Stub38:
        ...     endpoint = None
        ...     def tmux_version(self) -> str:
        ...         return "3.8"
        ...     async def execute(self, req: TmuxRequest) -> TmuxResult:
        ...         return TmuxResult(argv=("tmux",), stdout=b"client-42\n")
        >>> asyncio.run(AsyncServer(engine=Stub38()).list_waiters("build"))
        ['client-42']
        """
        return await self.wait_for(channel, list_waiters=True)

    async def wake_waiter(self, channel: str, waiter: str) -> None:
        """Wake one named *waiter* on *channel* (``tmux >= 3.8``).

        Examples
        --------
        >>> import asyncio
        >>> from libtmux.aio import AsyncServer
        >>> from libtmux.engine import TmuxRequest, TmuxResult
        >>> class Stub38:
        ...     endpoint = None
        ...     def tmux_version(self) -> str:
        ...         return "3.8"
        ...     async def execute(self, req: TmuxRequest) -> TmuxResult:
        ...         return TmuxResult(argv=("tmux", *req.command_args))
        >>> asyncio.run(AsyncServer(engine=Stub38()).wake_waiter("build", "client-42"))
        """
        await self.wait_for(channel, wake_waiter=waiter)
