"""Single-use RAII teardown guards for tmux resources.

libtmux.ownership
~~~~~~~~~~~~~~~~~

Separates referencing a remote tmux object (:class:`~libtmux.Server`,
:class:`~libtmux.Session`, :class:`~libtmux.Window`, :class:`~libtmux.Pane`)
from owning teardown responsibility (:class:`Scoped` and
:class:`ScopedIdentity`).
"""

from __future__ import annotations

import dataclasses
import re
import secrets
import threading
import typing as t

from libtmux import exc
from libtmux._compat import _UNSET
from libtmux._internal.dispatch import (
    OWNER_GENERATION_OPTION,
    ReceiptProbe,
    exec_server_cmd,
    is_valid_owner_generation,
    quote_tmux_cmd,
)
from libtmux.common import _validate_timeout
from libtmux.exc import CreationCleanupError, StaleTmuxOwner
from libtmux.formats import _escape_format

if t.TYPE_CHECKING:
    import types
    from collections.abc import Mapping

    from libtmux.pane import Pane
    from libtmux.server import Server
    from libtmux.session import Session
    from libtmux.window import Window

    AnyTmuxResource: t.TypeAlias = Server | Session | Window | Pane

Resource_co = t.TypeVar(
    "Resource_co",
    bound="Server | Session | Window | Pane",
    covariant=True,
)
AdoptedT = t.TypeVar("AdoptedT", bound="Server | Session | Window | Pane")
ObjectKind: t.TypeAlias = t.Literal["server", "session", "window", "pane"]

__all__ = (
    "CreationCleanupError",
    "Scoped",
    "ScopedIdentity",
    "StaleTmuxOwner",
)


@dataclasses.dataclass(frozen=True, slots=True)
class ScopedIdentity:
    """Immutable daemon incarnation and object identifier accepted by a guard.

    Attributes
    ----------
    socket_path : str | None
        Socket path or endpoint reported by the tmux server.
    server_pid : int
        PID of the tmux server process when ownership was accepted.
    server_start_time : int
        Start timestamp (epoch seconds) reported by the tmux server.
    generation_token : str
        Random 128-bit hex token stored in ``@libtmux_owner_generation`` on
        the server, distinguishing daemon replacements even under PID and
        one-second ``start_time`` collisions without touching ``os.environ``.
    kind : ObjectKind
        Hierarchy level: ``"server"``, ``"session"``, ``"window"``, or
        ``"pane"``.
    object_id : str | None
        Immutable tmux sigil identifier (``"$N"``, ``"@N"``, ``"%N"``), or
        ``None`` when *kind* is ``"server"``.
    """

    socket_path: str | None
    server_pid: int
    server_start_time: int
    generation_token: str
    kind: ObjectKind
    object_id: str | None = None

    @property
    def start_time(self) -> int:
        """Alias for :attr:`server_start_time`."""
        return self.server_start_time

    @property
    def _condition(self) -> str:
        """Format condition verifying the exact daemon incarnation."""
        escaped_gen = _escape_format(self.generation_token)
        return (
            "#{&&:"
            f"#{{&&:#{{==:#{{pid}},{self.server_pid}}},"
            f"#{{==:#{{start_time}},{self.server_start_time}}}}},"
            f"#{{==:#{{{OWNER_GENERATION_OPTION}}},{escaped_gen}}}}}"
        )

    def to_dict(self) -> dict[str, str | int | None]:
        """Serialize this receipt into a JSON-compatible dictionary."""
        return {
            "socket_path": self.socket_path,
            "server_pid": self.server_pid,
            "server_start_time": self.server_start_time,
            "generation_token": self.generation_token,
            "kind": self.kind,
            "object_id": self.object_id,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> ScopedIdentity:
        """Reconstruct a :class:`ScopedIdentity` from :meth:`to_dict` output."""
        kind_raw = data.get("kind")
        if kind_raw == "server":
            kind: ObjectKind = "server"
        elif kind_raw == "session":
            kind = "session"
        elif kind_raw == "window":
            kind = "window"
        elif kind_raw == "pane":
            kind = "pane"
        else:
            msg = f"invalid ScopedIdentity kind: {kind_raw!r}"
            raise ValueError(msg)

        socket_path = data.get("socket_path")
        pid_raw = data.get("server_pid")
        start_raw = data.get("server_start_time")
        gen_raw = data.get("generation_token")
        object_id = data.get("object_id")
        if (
            (socket_path is not None and not isinstance(socket_path, str))
            or not isinstance(pid_raw, int)
            or isinstance(pid_raw, bool)
            or pid_raw <= 0
            or not isinstance(start_raw, int)
            or isinstance(start_raw, bool)
            or start_raw < 0
            or not isinstance(gen_raw, str)
            or not is_valid_owner_generation(gen_raw)
            or (object_id is not None and not isinstance(object_id, str))
        ):
            msg = "malformed ScopedIdentity payload"
            raise ValueError(msg)

        if kind == "server":
            if object_id is not None:
                msg = "server ScopedIdentity cannot carry an object_id"
                raise ValueError(msg)
        else:
            prefix = {"session": "$", "window": "@", "pane": "%"}[kind]
            if object_id is None or not re.fullmatch(
                re.escape(prefix) + r"[0-9]+",
                object_id,
            ):
                msg = f"invalid {kind} ID: {object_id!r}"
                raise ValueError(msg)

        return cls(
            socket_path=socket_path,
            server_pid=pid_raw,
            server_start_time=start_raw,
            generation_token=gen_raw,
            kind=kind,
            object_id=object_id,
        )


def _extract_resource_metadata(
    resource: object,
) -> tuple[Server, ObjectKind, str | None, int | None, int | None]:
    """Validate *resource* and return its server, kind, ID, and prior daemon tags."""
    from libtmux.pane import Pane
    from libtmux.server import Server
    from libtmux.session import Session
    from libtmux.window import Window

    if isinstance(resource, Server):
        return resource, "server", None, None, None

    if isinstance(resource, Session):
        kind: ObjectKind = "session"
        object_id = resource.session_id
        prefix = "$"
    elif isinstance(resource, Window):
        kind = "window"
        object_id = resource.window_id
        prefix = "@"
    elif isinstance(resource, Pane):
        kind = "pane"
        object_id = resource.pane_id
        prefix = "%"
    else:
        msg = "ownership requires a Server, Session, Window, or Pane instance"
        raise TypeError(msg)

    if object_id is None or not re.fullmatch(re.escape(prefix) + r"[0-9]+", object_id):
        msg = f"invalid {kind} ID: {object_id!r}"
        raise ValueError(msg)

    prior_pid = (
        int(resource.pid)
        if isinstance(resource.pid, str)
        and resource.pid.isascii()
        and resource.pid.isdecimal()
        else None
    )
    prior_start = (
        int(resource.start_time)
        if isinstance(resource.start_time, str)
        and resource.start_time.isascii()
        and resource.start_time.isdecimal()
        else None
    )
    return resource.server, kind, object_id, prior_pid, prior_start


def _capture_identity(
    server: Server,
    kind: ObjectKind,
    object_id: str | None,
    *,
    timeout: float | None = None,
    expected_pid: int | None = None,
    expected_start_time: int | None = None,
) -> ScopedIdentity:
    """Initialize ``@libtmux_owner_generation`` and read identity atomically."""
    validated_timeout = _validate_timeout(timeout)
    token = secrets.token_hex(16)
    target_args: tuple[str, ...] = ("-t", object_id) if object_id is not None else ()
    id_expr = f"#{{{kind}_id}}" if object_id is not None else ""
    fmt = (
        f"#{{pid}}|#{{start_time}}|#{{{OWNER_GENERATION_OPTION}}}|"
        f"{id_expr}|#{{socket_path}}"
    )

    result = exec_server_cmd(
        server,
        "set-option",
        "-soq",
        OWNER_GENERATION_OPTION,
        token,
        ";",
        "display-message",
        "-p",
        *target_args,
        fmt,
        timeout=_UNSET if validated_timeout is None else validated_timeout,
    )

    if result.returncode or result.stderr:
        detail = "\n".join(result.stderr)
        if object_id is not None and exc.is_target_not_found_error(detail):
            raise exc.TmuxObjectDoesNotExist(
                obj_key=f"{kind}_id",
                obj_id=object_id,
                list_cmd="display-message",
                list_extra_args=("-t", object_id),
            )
        if kind == "server" and exc.is_daemon_not_running_error(detail):
            raise exc.TmuxObjectDoesNotExist(
                obj_key="server",
                obj_id=str(server.socket_path or server.socket_name or "default"),
                list_cmd="display-message",
                list_extra_args=(),
            )
        raise exc.LibTmuxException(
            detail or f"exit status {result.returncode}",
            subcommand="display-message",
        )

    raw_payload = "\n".join(result.stdout)
    fields = raw_payload.split("|", 4) if raw_payload else []
    if (
        len(fields) != 5
        or not fields[0].isascii()
        or not fields[0].isdecimal()
        or int(fields[0]) <= 0
        or not fields[1].isascii()
        or not fields[1].isdecimal()
        or not is_valid_owner_generation(fields[2])
    ):
        msg = "tmux returned invalid ownership identity or reserved generation token"
        raise exc.LibTmuxException(msg)

    server_pid = int(fields[0])
    server_start_time = int(fields[1])
    generation_token = fields[2]
    reported_id = fields[3]

    if expected_pid is not None and server_pid != expected_pid:
        msg = "the resource handle refers to an older tmux daemon incarnation"
        raise exc.StaleTmuxOwner(msg)
    if expected_start_time is not None and server_start_time != expected_start_time:
        msg = "the resource handle refers to an older tmux daemon incarnation"
        raise exc.StaleTmuxOwner(msg)

    if object_id is not None:
        if reported_id == "":
            raise exc.TmuxObjectDoesNotExist(
                obj_key=f"{kind}_id",
                obj_id=object_id,
                list_cmd="display-message",
                list_extra_args=("-t", object_id),
            )
        if reported_id != object_id:
            msg = (
                f"tmux returned mismatched {kind} ID {reported_id!r} for {object_id!r}"
            )
            raise exc.LibTmuxException(msg)
    elif reported_id != "":
        msg = f"tmux returned unexpected object ID {reported_id!r} for server"
        raise exc.LibTmuxException(msg)

    engine = server.engine
    raw_endpoint = getattr(engine, "endpoint", None) if engine is not None else None
    endpoint_str = raw_endpoint if isinstance(raw_endpoint, str) else None
    socket_path: str | None = fields[4] or (
        str(server.socket_path) if server.socket_path is not None else endpoint_str
    )
    return ScopedIdentity(
        socket_path=socket_path,
        server_pid=server_pid,
        server_start_time=server_start_time,
        generation_token=generation_token,
        kind=kind,
        object_id=object_id,
    )


def _run_rollback_kill(
    server: Server,
    kind: t.Literal["session", "window", "pane"],
    object_id: str,
    pid_str: str | None,
    start_time_str: str | None,
) -> None:
    """Execute the fenced rollback kill for a newly created object."""
    kill_cmd = f"kill-{kind}"
    if (
        pid_str is not None
        and pid_str.isascii()
        and pid_str.isdecimal()
        and start_time_str is not None
        and start_time_str.isascii()
        and start_time_str.isdecimal()
    ):
        cond = (
            f"#{{&&:#{{==:#{{pid}},{int(pid_str)}}},"
            f"#{{==:#{{start_time}},{int(start_time_str)}}}}}"
        )
        stale = f"libtmux-rollback-stale-{secrets.token_hex(8)}"
        res = exec_server_cmd(
            server,
            "if-shell",
            "-F",
            cond,
            quote_tmux_cmd((kill_cmd, "-t", object_id)),
            stale,
        )
        detail = "\n".join(res.stderr)
        if stale in detail:
            msg = "daemon changed before creation rollback could run"
            raise exc.StaleTmuxOwner(msg)
    else:
        res = exec_server_cmd(server, kill_cmd, "-t", object_id)
        detail = "\n".join(res.stderr)
    if (
        (res.returncode or res.stderr)
        and not exc.is_target_not_found_error(detail)
        and not exc.is_daemon_not_running_error(detail)
    ):
        raise exc.LibTmuxException(
            detail or f"exit status {res.returncode}",
            subcommand=kill_cmd,
        )


def _rollback_newly_created(
    server: Server,
    kind: t.Literal["session", "window", "pane"],
    object_id: str,
    pid_str: str | None,
    start_time_str: str | None,
    cause: BaseException,
) -> None:
    """Roll back a newly created object when capturing its ownership receipt fails."""
    try:
        _run_rollback_kill(server, kind, object_id, pid_str, start_time_str)
    except Exception as cleanup_exc:
        raise exc.CreationCleanupError(cause, cleanup_exc, owner=None) from cleanup_exc


class Scoped(t.Generic[Resource_co]):
    """Single-use RAII guard separating a tmux handle from teardown ownership.

    Holds ``value`` alongside an immutable :class:`ScopedIdentity` receipt.
    Reused handles set ``owns_teardown`` to ``False`` so ``close()`` and
    ``with`` exit leave the remote object untouched. Newly created and
    explicitly adopted resources set ``owns_teardown`` to ``True`` and run a
    queue-atomic ``if-shell -F`` check verifying ``(pid, start_time,
    @libtmux_owner_generation, object_id)`` before destroying the resource.

    Parameters
    ----------
    value : Server, Session, Window, or Pane
        Live handle wrapped by this guard.
    server : Server
        Server through which fenced teardown commands execute.
    identity : ScopedIdentity
        Frozen daemon incarnation and object identity.
    created : bool
        ``True`` if this scope created the resource.
    adopted : bool
        ``True`` if this scope adopted a pre-existing resource via ``own()``.
    owns_teardown : bool
        ``True`` if ``close()`` / ``__exit__`` will destroy the resource.
    timeout : float, optional
        Per-attempt teardown timeout in seconds, or ``None`` to inherit
        :attr:`Server.timeout`.
    """

    def __init__(
        self,
        value: Resource_co,
        *,
        server: Server,
        identity: ScopedIdentity,
        created: bool,
        adopted: bool = False,
        owns_teardown: bool,
        timeout: float | None = None,
    ) -> None:
        self._value = value
        self._server = server
        self._identity = identity
        self._created = bool(created)
        self._adopted = bool(adopted)
        self._owns_teardown = bool(owns_teardown)
        self._timeout = _validate_timeout(timeout)
        self._entered = False
        self._closed = False
        self._preserved = False
        self._cleanup_error: BaseException | None = None
        self._lock = threading.RLock()

    @property
    def value(self) -> Resource_co:
        """Return the underlying tmux handle."""
        return self._value

    @property
    def created(self) -> bool:
        """Whether this scope created the resource."""
        return self._created

    @property
    def adopted(self) -> bool:
        """Whether this scope adopted a pre-existing resource."""
        return self._adopted

    @property
    def owns_teardown(self) -> bool:
        """Whether ``close()`` or context exit will destroy the resource."""
        return self._owns_teardown

    @property
    def closed(self) -> bool:
        """Whether ``close()`` has completed cleanly."""
        return self._closed

    @property
    def preserved(self) -> bool:
        """Whether ``preserve()`` released teardown responsibility."""
        return self._preserved

    @property
    def identity(self) -> ScopedIdentity:
        """Return the frozen daemon incarnation and object identity."""
        return self._identity

    @property
    def cleanup_error(self) -> BaseException | None:
        """Return the exception from the most recent failed ``close()``, if any."""
        return self._cleanup_error

    def preserve(self) -> Resource_co:
        """Release teardown responsibility and return :attr:`value`.

        Raises
        ------
        RuntimeError
            If ``close()`` has already completed.
        """
        with self._lock:
            if self._closed:
                msg = "cannot preserve an already-closed Scoped guard"
                raise RuntimeError(msg)
            self._preserved = True
            self._owns_teardown = False
            return self._value

    @staticmethod
    def preserve_all(*guards: Scoped[AnyTmuxResource]) -> None:
        """Release teardown responsibility across every guard in *guards*."""
        for guard in guards:
            guard.preserve()

    def _destroy_fenced(self) -> None:
        """Run one queue-atomic ``if-shell -F`` fenced kill on ``self._server``."""
        identity = self._identity
        command = f"kill-{identity.kind}"
        kill_argv: tuple[str, ...] = (
            (command, "-t", identity.object_id)
            if identity.object_id is not None
            else (command,)
        )
        stale_marker = f"libtmux-stale-owner-{secrets.token_hex(8)}"

        result = exec_server_cmd(
            self._server,
            "if-shell",
            "-F",
            identity._condition,
            quote_tmux_cmd(kill_argv),
            stale_marker,
            timeout=_UNSET if self._timeout is None else self._timeout,
        )

        if result.returncode or result.stderr:
            detail = "\n".join(result.stderr)
            if stale_marker in detail:
                msg = "the endpoint now names a different tmux daemon"
                raise exc.StaleTmuxOwner(msg, identity=identity, subcommand=command)
            if identity.object_id is not None and exc.is_target_not_found_error(detail):
                return
            if exc.is_daemon_not_running_error(detail):
                return
            raise exc.LibTmuxException(
                detail or f"exit status {result.returncode}",
                subcommand=command,
            )

    def close(self) -> None:
        """Destroy the owned resource; idempotent when closed, preserved, or reused.

        Raises
        ------
        :exc:`~libtmux.exc.StaleTmuxOwner`
            When a replacement tmux daemon is listening on the endpoint.
        :exc:`~libtmux.exc.LibTmuxException`
            When teardown fails for another tmux or transport reason. The
            exception is retained on :attr:`cleanup_error` and cleared once a
            subsequent retry succeeds.
        """
        with self._lock:
            if self._closed:
                return
            if not self._owns_teardown:
                self._closed = True
                self._cleanup_error = None
                return
            try:
                self._destroy_fenced()
            except Exception as error:
                self._cleanup_error = error
                raise
            self._closed = True
            self._owns_teardown = False
            self._cleanup_error = None

    def __enter__(self) -> Resource_co:
        """Enter the single-use scope and return :attr:`value`.

        Raises
        ------
        RuntimeError
            If the guard has already been entered, closed, or preserved.
        """
        with self._lock:
            if self._closed:
                msg = "cannot enter a closed Scoped guard"
                raise RuntimeError(msg)
            if self._preserved:
                msg = "cannot enter a preserved Scoped guard"
                raise RuntimeError(msg)
            if self._entered:
                msg = "Scoped guard is single-use and has already been entered"
                raise RuntimeError(msg)
            self._entered = True
            return self._value

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        exc_tb: types.TracebackType | None,
    ) -> None:
        """Run :meth:`close` and pair dual failures in :exc:`CreationCleanupError`."""
        del exc_type, exc_tb
        try:
            self.close()
        except Exception as cleanup_exc:
            if exc_value is not None:
                raise exc.CreationCleanupError(
                    exc_value,
                    cleanup_exc,
                    owner=self,
                ) from exc_value
            raise

    @classmethod
    def adopt(
        cls,
        resource: AdoptedT,
        *,
        timeout: float | None = None,
    ) -> Scoped[AdoptedT]:
        """Accept fenced teardown responsibility for a pre-existing tmux resource.

        Parameters
        ----------
        resource : Server, Session, Window, or Pane
            Live tmux object to adopt.
        timeout : float, optional
            Timeout in seconds for identity capture and each ``close()`` call.

        Returns
        -------
        Scoped[AdoptedT]
            Guard with ``owns_teardown=True``, ``created=False``, and
            ``adopted=True``.
        """
        validated_timeout = _validate_timeout(timeout)
        server, kind, object_id, prior_pid, prior_start = _extract_resource_metadata(
            resource
        )
        identity = _capture_identity(
            server,
            kind,
            object_id,
            timeout=validated_timeout,
            expected_pid=prior_pid,
            expected_start_time=prior_start,
        )
        return Scoped(
            resource,
            server=server,
            identity=identity,
            created=False,
            adopted=True,
            owns_teardown=True,
            timeout=validated_timeout,
        )

    @t.overload
    @classmethod
    def from_identity(
        cls,
        server: Server,
        identity: ScopedIdentity,
        *,
        value: AdoptedT,
        created: bool = ...,
        adopted: bool = ...,
        timeout: float | None = ...,
    ) -> Scoped[AdoptedT]: ...

    @t.overload
    @classmethod
    def from_identity(
        cls,
        server: Server,
        identity: ScopedIdentity,
        *,
        value: None = ...,
        created: bool = ...,
        adopted: bool = ...,
        timeout: float | None = ...,
    ) -> Scoped[AnyTmuxResource]: ...

    @classmethod
    def from_identity(
        cls,
        server: Server,
        identity: ScopedIdentity,
        *,
        value: AdoptedT | None = None,
        created: bool = False,
        adopted: bool = True,
        timeout: float | None = None,
    ) -> Scoped[AnyTmuxResource]:
        """Reconstruct a fenced guard from a saved :class:`ScopedIdentity` receipt."""
        from libtmux.pane import Pane
        from libtmux.session import Session
        from libtmux.window import Window

        validated_timeout = _validate_timeout(timeout)
        resolved_value: AnyTmuxResource
        if value is not None:
            resolved_value = value
        elif identity.kind == "server":
            resolved_value = server
        elif identity.kind == "session":
            resolved_value = Session(
                server=server,
                session_id=identity.object_id,
                kill_on_exit=False,
            )
        elif identity.kind == "window":
            resolved_value = Window(
                server=server,
                window_id=identity.object_id,
                kill_on_exit=False,
            )
        else:
            resolved_value = Pane(
                server=server,
                pane_id=identity.object_id,
                kill_on_exit=False,
            )
        return Scoped(
            resolved_value,
            server=server,
            identity=identity,
            created=created,
            adopted=adopted,
            owns_teardown=True,
            timeout=validated_timeout,
        )

    def __repr__(self) -> str:
        """Render guard state and underlying value without spawning tmux."""
        return (
            f"{self.__class__.__name__}({self._value!r}, "
            f"created={self._created}, adopted={self._adopted}, "
            f"owns_teardown={self._owns_teardown})"
        )


def _build_created_guard(
    resource: AdoptedT,
    *,
    timeout: float | None = None,
) -> Scoped[AdoptedT]:
    """Build a :class:`Scoped` guard for a newly created resource."""
    server, kind, object_id, prior_pid, prior_start = _extract_resource_metadata(
        resource
    )
    probe: object = getattr(resource, "_creation_probe", None)
    if isinstance(probe, ReceiptProbe):
        if (prior_pid is not None and prior_pid != probe.server_pid) or (
            prior_start is not None and prior_start != probe.server_start_time
        ):
            msg = "daemon changed between creation and handle hydration"
            if kind != "server" and object_id is not None:
                _rollback_newly_created(
                    server,
                    kind,
                    object_id,
                    str(probe.server_pid),
                    str(probe.server_start_time),
                    exc.StaleTmuxOwner(msg),
                )
            raise exc.StaleTmuxOwner(msg)
        engine = server.engine
        raw_endpoint = getattr(engine, "endpoint", None) if engine is not None else None
        endpoint_str = raw_endpoint if isinstance(raw_endpoint, str) else None
        sock_attr = getattr(resource, "socket_path", None)
        sock_path: str | None = (
            sock_attr
            if isinstance(sock_attr, str) and sock_attr
            else probe.socket_path
            or (
                str(server.socket_path)
                if server.socket_path is not None
                else endpoint_str
            )
        )
        identity = ScopedIdentity(
            socket_path=sock_path,
            server_pid=probe.server_pid,
            server_start_time=probe.server_start_time,
            generation_token=probe.owner_generation,
            kind=kind,
            object_id=object_id,
        )
        return Scoped(
            resource,
            server=server,
            identity=identity,
            created=True,
            adopted=False,
            owns_teardown=True,
            timeout=timeout,
        )

    try:
        identity = _capture_identity(
            server,
            kind,
            object_id,
            timeout=timeout,
            expected_pid=prior_pid,
            expected_start_time=prior_start,
        )
    except Exception as error:
        if kind != "server" and object_id is not None:
            _rollback_newly_created(
                server,
                kind,
                object_id,
                str(prior_pid) if prior_pid is not None else None,
                str(prior_start) if prior_start is not None else None,
                error,
            )
        raise
    return Scoped(
        resource,
        server=server,
        identity=identity,
        created=True,
        adopted=False,
        owns_teardown=True,
        timeout=timeout,
    )
