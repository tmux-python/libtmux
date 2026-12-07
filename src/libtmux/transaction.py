"""Compensating LIFO transactions and generation-fenced resource adoption.

libtmux.transaction
~~~~~~~~~~~~~~~~~~~

"""

from __future__ import annotations

import contextlib
import dataclasses
import re
import secrets
import threading
import typing as t

from libtmux import exc
from libtmux._internal.dispatch import (
    OWNER_GENERATION_OPTION,
    ReceiptProbe,
    exec_server_cmd,
    is_valid_owner_generation,
    quote_tmux_cmd_arg,
)
from libtmux.formats import FORMAT_SEPARATOR, _escape_format
from libtmux.neo import _split_records
from libtmux.pane import Pane
from libtmux.server import Server
from libtmux.session import Session
from libtmux.window import Window

if t.TYPE_CHECKING:
    import types
    from collections.abc import Mapping
    from typing import Self, TypeAlias

    from libtmux._internal.types import StrPath
    from libtmux.constants import PaneDirection, WindowDirection
    from libtmux.formats import Format
    from libtmux.neo import ListCmd

    DashLiteral: TypeAlias = t.Literal["-"]

ResourceKind: t.TypeAlias = t.Literal["server", "session", "window", "pane"]
_ResourceT = t.TypeVar("_ResourceT", Server, Session, Window, Pane)

_exec_server_cmd = exec_server_cmd

_KIND_UNWIND_RANK: t.Final[dict[ResourceKind, int]] = {
    "pane": 0,
    "window": 1,
    "session": 2,
    "server": 3,
}


@dataclasses.dataclass(frozen=True, slots=True)
class ResourceReceipt:
    """Immutable ownership token pinning a tmux object to one daemon generation.

    Attributes
    ----------
    kind : ResourceKind
        Hierarchy level: ``"server"``, ``"session"``, ``"window"``, or
        ``"pane"``.
    object_id : str
        Tmux identifier (``"$N"``, ``"@N"``, ``"%N"``) or socket path for a
        server receipt.
    socket_path : str
        Server socket path reported by ``#{socket_path}``.
    server_pid : int
        Daemon process ID reported by ``#{pid}`` on the target host.
    server_start_time : int
        Daemon start timestamp reported by ``#{start_time}`` in epoch seconds.
    owner_generation : str
        Random token stored in ``@libtmux_owner_generation`` on the server's
        global option table.
    session_id : str | None
        Containing session ID for session, window, and pane receipts.
    window_id : str | None
        Containing window ID for window and pane receipts.
    """

    kind: ResourceKind
    object_id: str
    socket_path: str
    server_pid: int
    server_start_time: int
    owner_generation: str
    session_id: str | None = None
    window_id: str | None = None

    def to_dict(self) -> dict[str, str | int | None]:
        """Serialize this receipt into a JSON-compatible dictionary."""
        return {
            "kind": self.kind,
            "object_id": self.object_id,
            "socket_path": self.socket_path,
            "server_pid": self.server_pid,
            "server_start_time": self.server_start_time,
            "owner_generation": self.owner_generation,
            "session_id": self.session_id,
            "window_id": self.window_id,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> ResourceReceipt:
        """Reconstruct a :class:`ResourceReceipt` from :meth:`to_dict` output."""
        kind_raw = data.get("kind")
        if kind_raw == "server":
            kind: ResourceKind = "server"
        elif kind_raw == "session":
            kind = "session"
        elif kind_raw == "window":
            kind = "window"
        elif kind_raw == "pane":
            kind = "pane"
        else:
            msg = f"Invalid receipt kind: {kind_raw!r}"
            raise ValueError(msg)

        object_id = data.get("object_id")
        socket_path = data.get("socket_path")
        pid_raw = data.get("server_pid")
        start_raw = data.get("server_start_time")
        gen_raw = data.get("owner_generation")
        session_id = data.get("session_id")
        window_id = data.get("window_id")
        if (
            not isinstance(object_id, str)
            or not object_id
            or not isinstance(socket_path, str)
            or not isinstance(pid_raw, int)
            or isinstance(pid_raw, bool)
            or pid_raw <= 0
            or not isinstance(start_raw, int)
            or isinstance(start_raw, bool)
            or start_raw < 0
            or not isinstance(gen_raw, str)
            or not is_valid_owner_generation(gen_raw)
            or (
                session_id is not None
                and (
                    not isinstance(session_id, str)
                    or not re.fullmatch(r"\$[0-9]+", session_id)
                )
            )
            or (
                window_id is not None
                and (
                    not isinstance(window_id, str)
                    or not re.fullmatch(r"@[0-9]+", window_id)
                )
            )
        ):
            msg = "Malformed ResourceReceipt payload"
            raise ValueError(msg)
        if kind != "server":
            prefix = {"session": "$", "window": "@", "pane": "%"}[kind]
            if not re.fullmatch(re.escape(prefix) + r"[0-9]+", object_id):
                msg = f"Invalid {kind} object_id: {object_id!r}"
                raise ValueError(msg)
        return cls(
            kind=kind,
            object_id=object_id,
            socket_path=socket_path,
            server_pid=pid_raw,
            server_start_time=start_raw,
            owner_generation=gen_raw,
            session_id=session_id,
            window_id=window_id,
        )


def _parse_int_token(raw: str, field_name: str, subcommand: str) -> int:
    """Parse an integer tmux format token such as ``#{pid}`` or ``#{start_time}``."""
    try:
        return int(raw)
    except ValueError as err:
        msg = f"Invalid {field_name} value from tmux: {raw!r}"
        raise exc.TmuxTransportError(msg, subcommand=subcommand) from err


def _split_receipt_rows(stdout: list[str], field_count: int) -> list[list[str]]:
    """Split separator-delimited receipt rows while preserving embedded newlines."""
    records = _split_records(stdout, field_count)
    rows: list[list[str]] = []
    for record in records:
        parts = record.split(FORMAT_SEPARATOR)
        if parts and parts[-1] == "":
            parts.pop()
        rows.append(parts)
    return rows


def _receipt_from_creation_probe(
    server: Server,
    resource: Server | Session | Window | Pane,
) -> ResourceReceipt | None:
    """Build a :class:`ResourceReceipt` from an inline creation probe if available."""
    probe: object = getattr(resource, "_creation_probe", None)
    if not isinstance(probe, ReceiptProbe):
        return None

    fallback_sock = str(server.socket_path or server.socket_name or "default")
    if isinstance(resource, Server):
        sock = probe.socket_path or ""
        return ResourceReceipt(
            kind="server",
            object_id=sock or fallback_sock,
            socket_path=sock,
            server_pid=probe.server_pid,
            server_start_time=probe.server_start_time,
            owner_generation=probe.owner_generation,
        )

    prior_pid = getattr(resource, "pid", None)
    prior_start = getattr(resource, "start_time", None)
    if (
        isinstance(prior_pid, str)
        and prior_pid.isascii()
        and prior_pid.isdecimal()
        and int(prior_pid) != probe.server_pid
    ) or (
        isinstance(prior_start, str)
        and prior_start.isascii()
        and prior_start.isdecimal()
        and int(prior_start) != probe.server_start_time
    ):
        msg = "daemon changed between creation and receipt capture"
        raise exc.StaleTmuxOwner(msg)

    res_sock = getattr(resource, "socket_path", None)
    sock_str = (
        res_sock
        if isinstance(res_sock, str) and res_sock
        else (probe.socket_path or "")
    )
    if isinstance(resource, Session) and resource.session_id:
        return ResourceReceipt(
            kind="session",
            object_id=resource.session_id,
            socket_path=sock_str,
            server_pid=probe.server_pid,
            server_start_time=probe.server_start_time,
            owner_generation=probe.owner_generation,
            session_id=resource.session_id,
        )
    if isinstance(resource, Window) and resource.window_id:
        return ResourceReceipt(
            kind="window",
            object_id=resource.window_id,
            socket_path=sock_str,
            server_pid=probe.server_pid,
            server_start_time=probe.server_start_time,
            owner_generation=probe.owner_generation,
            session_id=resource.session_id or None,
            window_id=resource.window_id,
        )
    if isinstance(resource, Pane) and resource.pane_id:
        return ResourceReceipt(
            kind="pane",
            object_id=resource.pane_id,
            socket_path=sock_str,
            server_pid=probe.server_pid,
            server_start_time=probe.server_start_time,
            owner_generation=probe.owner_generation,
            session_id=resource.session_id or None,
            window_id=resource.window_id or None,
        )
    return None


def capture_receipt(
    server: Server,
    resource: Server | Session | Window | Pane,
    *,
    use_cached_probe: bool = False,
) -> ResourceReceipt:
    """Atomically stamp owner generation if unset and capture *resource* identity.

    Parameters
    ----------
    server : Server
        Server handle owning *resource*.
    resource : Server, Session, Window, or Pane
        Target tmux resource to snapshot.
    use_cached_probe : bool
        When ``True``, reuse the inline creation probe captured during detached
        creation if present so zero extra tmux commands are needed.

    Returns
    -------
    ResourceReceipt
        Pinned receipt suitable for fenced teardown.
    """
    if isinstance(resource, Server):
        if resource != server:
            msg = "Cannot adopt a Server handle bound to a different socket"
            raise ValueError(msg)
    elif resource.server != server:
        msg = f"Cannot adopt {type(resource).__name__} from a different Server"
        raise ValueError(msg)

    if use_cached_probe:
        cached = _receipt_from_creation_probe(server, resource)
        if cached is not None:
            return cached

    candidate = secrets.token_hex(16)
    stamp_prefix: tuple[str, ...] = (
        "set-option",
        "-soq",
        OWNER_GENERATION_OPTION,
        candidate,
        ";",
    )
    header_fmt = (
        f"#{{socket_path}}{FORMAT_SEPARATOR}"
        f"#{{pid}}{FORMAT_SEPARATOR}"
        f"#{{start_time}}{FORMAT_SEPARATOR}"
        f"#{{{OWNER_GENERATION_OPTION}}}{FORMAT_SEPARATOR}"
    )

    list_cmd_typed: ListCmd = "list-sessions"
    if isinstance(resource, Server):
        subcommand = "display-message"
        field_count = 4
        query_args: tuple[str, ...] = ("display-message", "-p", header_fmt)
        target_id: str | None = None
    elif isinstance(resource, Session):
        if not resource.session_id:
            msg = "Session must have a session_id to capture a receipt"
            raise ValueError(msg)
        subcommand = "list-sessions"
        list_cmd_typed = "list-sessions"
        field_count = 5
        target_id = resource.session_id
        query_args = (
            "list-sessions",
            f"-F{header_fmt}#{{session_id}}{FORMAT_SEPARATOR}",
        )
    elif isinstance(resource, Window):
        if not resource.window_id:
            msg = "Window must have a window_id to capture a receipt"
            raise ValueError(msg)
        subcommand = "list-windows"
        list_cmd_typed = "list-windows"
        field_count = 6
        target_id = resource.window_id
        query_args = (
            "list-windows",
            "-t",
            target_id,
            (
                f"-F{header_fmt}#{{session_id}}{FORMAT_SEPARATOR}"
                f"#{{window_id}}{FORMAT_SEPARATOR}"
            ),
        )
    elif isinstance(resource, Pane):
        if not resource.pane_id:
            msg = "Pane must have a pane_id to capture a receipt"
            raise ValueError(msg)
        subcommand = "list-panes"
        list_cmd_typed = "list-panes"
        field_count = 7
        target_id = resource.pane_id
        query_args = (
            "list-panes",
            "-t",
            target_id,
            (
                f"-F{header_fmt}#{{session_id}}{FORMAT_SEPARATOR}"
                f"#{{window_id}}{FORMAT_SEPARATOR}#{{pane_id}}{FORMAT_SEPARATOR}"
            ),
        )
    else:
        msg = f"Unsupported resource type: {type(resource).__name__}"
        raise TypeError(msg)

    proc = _exec_server_cmd(server, *stamp_prefix, *query_args)
    if proc.stderr:
        stderr_text = "\n".join(proc.stderr)
        if exc.is_target_not_found_error(stderr_text):
            raise exc.TmuxObjectDoesNotExist._from_stderr(stderr_text, subcommand)
        if exc.is_daemon_not_running_error(stderr_text):
            raise exc.TmuxSessionLookupError(stderr_text, subcommand=subcommand)
        raise exc.LibTmuxException(stderr_text, subcommand=subcommand)
    if proc.returncode != 0:
        msg = f"tmux {subcommand} exited with status {proc.returncode}"
        raise exc.TmuxTransportError(msg, subcommand=subcommand)

    rows = _split_receipt_rows(proc.stdout, field_count)
    if isinstance(resource, Server):
        if not rows:
            msg = "tmux returned no server identity metadata"
            raise exc.TmuxTransportError(msg, subcommand=subcommand)
        sock_path, pid_s, start_s, gen = rows[0]
        if not is_valid_owner_generation(gen):
            msg = "tmux returned malformed @libtmux_owner_generation value"
            raise exc.TmuxTransportError(msg, subcommand=subcommand)
        fallback_id = str(server.socket_path or server.socket_name or "default")
        return ResourceReceipt(
            kind="server",
            object_id=sock_path or fallback_id,
            socket_path=sock_path,
            server_pid=_parse_int_token(pid_s, "pid", subcommand),
            server_start_time=_parse_int_token(start_s, "start_time", subcommand),
            owner_generation=gen,
        )

    assert target_id is not None
    expected_pid_str = getattr(resource, "pid", None)
    expected_start_str = getattr(resource, "start_time", None)
    if rows and (expected_pid_str or expected_start_str):
        live_sock, live_pid_s, live_start_s, _ = rows[0][:4]
        live_pid = _parse_int_token(live_pid_s, "pid", subcommand)
        live_start = _parse_int_token(live_start_s, "start_time", subcommand)
        expected_pid = (
            int(expected_pid_str)
            if isinstance(expected_pid_str, str)
            and expected_pid_str.isascii()
            and expected_pid_str.isdecimal()
            else live_pid
        )
        expected_start = (
            int(expected_start_str)
            if isinstance(expected_start_str, str)
            and expected_start_str.isascii()
            and expected_start_str.isdecimal()
            else live_start
        )
        if expected_pid != live_pid or expected_start != live_start:
            kind_name: ResourceKind = (
                "session"
                if isinstance(resource, Session)
                else "window"
                if isinstance(resource, Window)
                else "pane"
            )
            raise exc.StaleTmuxOwner(
                receipt=ResourceReceipt(
                    kind=kind_name,
                    object_id=target_id,
                    socket_path=live_sock,
                    server_pid=expected_pid,
                    server_start_time=expected_start,
                    owner_generation="",
                )
            )

    matched = [row for row in rows if row[-1] == target_id]
    if not matched:
        obj_key = (
            "session_id"
            if isinstance(resource, Session)
            else "window_id"
            if isinstance(resource, Window)
            else "pane_id"
        )
        extra = () if isinstance(resource, Session) else ("-t", target_id)
        raise exc.TmuxObjectDoesNotExist(
            obj_key=obj_key,
            obj_id=target_id,
            list_cmd=list_cmd_typed,
            list_extra_args=extra,
        )

    chosen = matched[0]
    sock_path, pid_s, start_s, gen = chosen[:4]
    if not is_valid_owner_generation(gen):
        msg = "tmux returned malformed @libtmux_owner_generation value"
        raise exc.TmuxTransportError(msg, subcommand=subcommand)
    pid_val = _parse_int_token(pid_s, "pid", subcommand)
    start_val = _parse_int_token(start_s, "start_time", subcommand)

    if isinstance(resource, Session):
        return ResourceReceipt(
            kind="session",
            object_id=chosen[4],
            socket_path=sock_path,
            server_pid=pid_val,
            server_start_time=start_val,
            owner_generation=gen,
            session_id=chosen[4],
        )
    if isinstance(resource, Window):
        return ResourceReceipt(
            kind="window",
            object_id=chosen[5],
            socket_path=sock_path,
            server_pid=pid_val,
            server_start_time=start_val,
            owner_generation=gen,
            session_id=chosen[4] or None,
            window_id=chosen[5],
        )
    return ResourceReceipt(
        kind="pane",
        object_id=chosen[6],
        socket_path=sock_path,
        server_pid=pid_val,
        server_start_time=start_val,
        owner_generation=gen,
        session_id=chosen[4] or None,
        window_id=chosen[5] or None,
    )


def reap_receipt(server: Server, receipt: ResourceReceipt) -> bool:
    """Destroy *receipt*'s target inside a queue-atomic generation fence."""
    stale_marker = f"__libtmux_stale_owner_{secrets.token_hex(8)}"
    escaped_gen = _escape_format(receipt.owner_generation)
    owner_condition = (
        f"#{{&&:#{{==:#{{pid}},{receipt.server_pid}}},"
        f"#{{&&:#{{==:#{{start_time}},{receipt.server_start_time}}},"
        f"#{{==:#{{{OWNER_GENERATION_OPTION}}},{escaped_gen}}}}}}}"
    )
    if receipt.kind == "pane":
        subcommand = "kill-pane"
        kill_cmd = f"kill-pane -t {quote_tmux_cmd_arg(receipt.object_id)}"
    elif receipt.kind == "window":
        subcommand = "kill-window"
        kill_cmd = f"kill-window -t {quote_tmux_cmd_arg(receipt.object_id)}"
    elif receipt.kind == "session":
        subcommand = "kill-session"
        kill_cmd = f"kill-session -t {quote_tmux_cmd_arg(receipt.object_id)}"
    elif receipt.kind == "server":
        subcommand = "kill-server"
        kill_cmd = "kill-server"
    else:
        msg = f"Unsupported receipt kind: {receipt.kind!r}"
        raise ValueError(msg)

    proc = _exec_server_cmd(
        server,
        "if-shell",
        "-F",
        owner_condition,
        kill_cmd,
        stale_marker,
    )
    stderr_text = "\n".join(proc.stderr)
    if stale_marker in stderr_text:
        raise exc.StaleTmuxOwner(receipt=receipt)
    if stderr_text:
        if exc.is_target_not_found_error(
            stderr_text
        ) or exc.is_daemon_not_running_error(stderr_text):
            return False
        raise exc.LibTmuxException(stderr_text, subcommand=subcommand)
    if proc.returncode != 0:
        msg = f"tmux {subcommand} exited with status {proc.returncode}"
        raise exc.TmuxTransportError(msg, subcommand=subcommand)
    return True


def _is_subsumed_by_ancestor(
    receipt: ResourceReceipt,
    *,
    pending_servers: set[tuple[int, int, str]],
    pending_sessions: set[tuple[str, int, int, str]],
    pending_windows: set[tuple[str, int, int, str]],
) -> bool:
    """Return True if an owned ancestor in the batch already destroys *receipt*."""
    gen_key = (
        receipt.server_pid,
        receipt.server_start_time,
        receipt.owner_generation,
    )
    if receipt.kind != "server" and gen_key in pending_servers:
        return True
    if (
        receipt.kind in {"window", "pane"}
        and receipt.session_id is not None
        and (receipt.session_id, *gen_key) in pending_sessions
    ):
        return True
    return bool(
        receipt.kind == "pane"
        and receipt.window_id is not None
        and (receipt.window_id, *gen_key) in pending_windows
    )


class TmuxTransaction:
    """Compensating LIFO ledger for multi-step tmux creation and adoption.

    Modeled on :class:`contextlib.ExitStack` and database ``BEGIN`` /
    :meth:`commit` / :meth:`rollback`. Resources newly created through ``tx``
    (or explicitly registered via :meth:`adopt`) are tracked as
    :class:`ResourceReceipt` entries. Reused handles from
    :meth:`get_or_create_session` and :meth:`get_or_create_window`, as well as
    borrowed handles from :meth:`get_session` and :meth:`get_window`, are never
    pushed onto the rollback stack.

    Parameters
    ----------
    server : Server
        Target tmux server for all operations in this transaction.
    commit_on_exit : bool
        When ``False`` (the default), leaving a ``with`` block without calling
        :meth:`commit` unwinds all uncommitted receipts via :meth:`rollback`.
        When ``True``, a normal exit calls :meth:`commit` automatically and
        only an escaping exception triggers :meth:`rollback`.
    """

    server: Server

    def __init__(self, server: Server, *, commit_on_exit: bool = False) -> None:
        self.server = server
        self._commit_on_exit = commit_on_exit
        self._owned: list[ResourceReceipt] = []
        self._pending: list[ResourceReceipt] = []
        self._committed = False
        self._entered = False
        self._closed = False
        self._lock = threading.RLock()

    @property
    def owned(self) -> tuple[ResourceReceipt, ...]:
        """Receipts currently owned by this transaction."""
        with self._lock:
            return tuple(self._owned)

    @property
    def pending(self) -> tuple[ResourceReceipt, ...]:
        """Uncommitted receipts armed for rollback."""
        with self._lock:
            return tuple(self._pending)

    @property
    def committed(self) -> bool:
        """Whether all tracked operations have been committed."""
        with self._lock:
            return self._committed

    def __enter__(self) -> Self:
        """Enter the single-use transaction context."""
        with self._lock:
            if self._closed or self._entered:
                msg = "TmuxTransaction is single-use and has already been entered"
                raise RuntimeError(msg)
            self._entered = True
            return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: types.TracebackType | None,
    ) -> None:
        """Commit or roll back uncommitted resources on scope exit."""
        del exc_tb
        with self._lock:
            self._closed = True
            if exc_type is not None:
                if self._pending:
                    self._unwind(body_error=exc_val)
                return
            if self._commit_on_exit:
                self.commit()
                return
            if not self._committed and self._pending:
                self._unwind(body_error=None)

    def _push_receipt(self, receipt: ResourceReceipt) -> ResourceReceipt:
        """Append *receipt* to the ledger unless already armed."""
        with self._lock:
            key = (receipt.kind, receipt.object_id, receipt.owner_generation)
            if not any(
                (r.kind, r.object_id, r.owner_generation) == key for r in self._pending
            ):
                self._pending.append(receipt)
                self._owned.append(receipt)
            self._committed = False
            return receipt

    def _record_created(self, resource: _ResourceT) -> _ResourceT:
        """Capture a receipt for a newly created resource, cleaning up on failure."""
        try:
            receipt = capture_receipt(
                self.server,
                resource,
                use_cached_probe=True,
            )
        except Exception:
            with contextlib.suppress(exc.LibTmuxException, OSError):
                resource.kill()
            raise
        self._push_receipt(receipt)
        return resource

    def connect_or_start(self) -> Server:
        """Connect to or start :attr:`server`, tracking teardown if started here."""
        self.server.connect_or_start()
        if self.server.created is True:
            self._record_created(self.server)
        return self.server

    def new_session(
        self,
        session_name: str | Format | None = None,
        *,
        kill_session: bool = False,
        attach: bool = False,
        start_directory: StrPath | Format | None = None,
        window_name: str | Format | None = None,
        window_command: str | None = None,
        x: int | DashLiteral | None = None,
        y: int | DashLiteral | None = None,
        environment: Mapping[str, str] | None = None,
        detach_others: bool | None = None,
        no_size: bool | None = None,
        client_flags: str | None = None,
        kill_on_exit: bool | None = None,
    ) -> Session:
        """Create a new session and record it on the LIFO rollback stack."""
        session = self.server.new_session(
            session_name=session_name,
            kill_session=kill_session,
            attach=attach,
            start_directory=start_directory,
            window_name=window_name,
            window_command=window_command,
            x=x,
            y=y,
            environment=environment,
            detach_others=detach_others,
            no_size=no_size,
            client_flags=client_flags,
            kill_on_exit=kill_on_exit,
        )
        return self._record_created(session)

    def get_or_create_session(
        self,
        session_name: str | Format,
        *,
        attach: bool = False,
        start_directory: StrPath | Format | None = None,
        window_name: str | Format | None = None,
        window_command: str | None = None,
        x: int | DashLiteral | None = None,
        y: int | DashLiteral | None = None,
        environment: Mapping[str, str] | None = None,
        kill_on_exit: bool | None = None,
    ) -> Session:
        """Reuse an existing session or create and track a new one."""
        session = self.server.get_or_create_session(
            session_name,
            attach=attach,
            start_directory=start_directory,
            window_name=window_name,
            window_command=window_command,
            x=x,
            y=y,
            environment=environment,
            kill_on_exit=kill_on_exit,
        )
        if session.created:
            return self._record_created(session)
        return session

    def get_session(self, session_name: str) -> Session:
        """Look up an existing session without adding it to the rollback stack."""
        return self.server.get_session(session_name, kill_on_exit=False)

    def new_window(
        self,
        session: Session,
        window_name: str | Format | None = None,
        *,
        start_directory: StrPath | Format | None = None,
        attach: bool = False,
        window_index: str = "",
        window_shell: str | None = None,
        environment: Mapping[str, str] | None = None,
        direction: WindowDirection | None = None,
        target_window: str | None = None,
        kill_existing: bool | None = None,
        select_existing: bool | None = None,
        kill_on_exit: bool | None = None,
    ) -> Window:
        """Create a window in *session* and record it when ``window.created``."""
        if session.server != self.server:
            msg = "Session belongs to a different Server than this transaction"
            raise ValueError(msg)
        window = session.new_window(
            window_name=window_name,
            start_directory=start_directory,
            attach=attach,
            window_index=window_index,
            window_shell=window_shell,
            environment=environment,
            direction=direction,
            target_window=target_window,
            kill_existing=kill_existing,
            select_existing=select_existing,
            kill_on_exit=kill_on_exit,
        )
        if window.created:
            return self._record_created(window)
        return window

    def get_or_create_window(
        self,
        session: Session,
        window_name: str | Format,
        *,
        attach: bool = False,
        start_directory: StrPath | Format | None = None,
        window_shell: str | None = None,
        environment: Mapping[str, str] | None = None,
        direction: WindowDirection | None = None,
        kill_on_exit: bool | None = None,
    ) -> Window:
        """Reuse an existing window in *session* or create and track a new one."""
        if session.server != self.server:
            msg = "Session belongs to a different Server than this transaction"
            raise ValueError(msg)
        window = session.get_or_create_window(
            window_name,
            attach=attach,
            start_directory=start_directory,
            window_shell=window_shell,
            environment=environment,
            direction=direction,
            kill_on_exit=kill_on_exit,
        )
        if window.created:
            return self._record_created(window)
        return window

    def get_window(self, session: Session, window_name: str) -> Window:
        """Look up an existing window in *session* without tracking it."""
        if session.server != self.server:
            msg = "Session belongs to a different Server than this transaction"
            raise ValueError(msg)
        return session.get_window(window_name, kill_on_exit=False)

    def split(
        self,
        target: Window | Pane,
        *,
        start_directory: StrPath | Format | None = None,
        attach: bool = False,
        direction: PaneDirection | None = None,
        full_window_split: bool | None = None,
        zoom: bool | None = None,
        shell: str | None = None,
        size: str | int | None = None,
        percentage: int | None = None,
        environment: Mapping[str, str] | None = None,
        empty: bool | None = None,
        style: str | None = None,
        active_border_style: str | None = None,
        inactive_border_style: str | None = None,
        message: str | None = None,
        keep: bool | None = None,
        kill_on_exit: bool | None = None,
    ) -> Pane:
        """Split *target* and record the new pane on the LIFO rollback stack."""
        if target.server != self.server:
            msg = f"{type(target).__name__} belongs to a different Server"
            raise ValueError(msg)
        pane = target.split(
            start_directory=start_directory,
            attach=attach,
            direction=direction,
            full_window_split=full_window_split,
            zoom=zoom,
            shell=shell,
            size=size,
            percentage=percentage,
            environment=dict(environment) if environment is not None else None,
            empty=empty,
            style=style,
            active_border_style=active_border_style,
            inactive_border_style=inactive_border_style,
            message=message,
            keep=keep,
            kill_on_exit=kill_on_exit,
        )
        return self._record_created(pane)

    def adopt(self, resource: _ResourceT) -> _ResourceT:
        """Adopt a pre-existing *resource* onto this transaction's teardown stack."""
        receipt = capture_receipt(self.server, resource)
        self._push_receipt(receipt)
        return resource

    def adopt_receipt(self, receipt: ResourceReceipt) -> ResourceReceipt:
        """Push a previously captured :class:`ResourceReceipt` onto the stack."""
        return self._push_receipt(receipt)

    def commit(self) -> None:
        """Disarm rollback for all currently tracked creations and adoptions."""
        with self._lock:
            self._pending.clear()
            self._committed = True

    def rollback(self) -> None:
        """Unwind uncommitted receipts in parent-pruned LIFO order."""
        with self._lock:
            self._unwind(body_error=None)

    def _unwind(self, *, body_error: BaseException | None) -> None:
        """Execute fenced teardown across roots in ``_pending``, collecting errors."""
        if not self._pending:
            return

        pending_servers = {
            (r.server_pid, r.server_start_time, r.owner_generation)
            for r in self._pending
            if r.kind == "server"
        }
        pending_sessions = {
            (r.object_id, r.server_pid, r.server_start_time, r.owner_generation)
            for r in self._pending
            if r.kind == "session"
        }
        pending_windows = {
            (r.object_id, r.server_pid, r.server_start_time, r.owner_generation)
            for r in self._pending
            if r.kind == "window"
            and (
                r.server_pid,
                r.server_start_time,
                r.owner_generation,
            )
            not in pending_servers
            and (
                r.session_id is None
                or (
                    r.session_id,
                    r.server_pid,
                    r.server_start_time,
                    r.owner_generation,
                )
                not in pending_sessions
            )
        }

        roots = [
            item
            for _, item in sorted(
                enumerate(self._pending),
                key=lambda pair: (_KIND_UNWIND_RANK[pair[1].kind], -pair[0]),
            )
            if not _is_subsumed_by_ancestor(
                item,
                pending_servers=pending_servers,
                pending_sessions=pending_sessions,
                pending_windows=pending_windows,
            )
        ]

        rollback_errors: list[BaseException] = []
        failed_roots: set[tuple[ResourceKind, str, str]] = set()
        failed_server_gens: set[tuple[int, int, str]] = set()
        failed_session_keys: set[tuple[str, int, int, str]] = set()
        failed_window_keys: set[tuple[str, int, int, str]] = set()

        for receipt in roots:
            try:
                reap_receipt(self.server, receipt)
            except (exc.LibTmuxException, OSError) as err:
                rollback_errors.append(err)
                failed_roots.add(
                    (receipt.kind, receipt.object_id, receipt.owner_generation)
                )
                gen_key = (
                    receipt.server_pid,
                    receipt.server_start_time,
                    receipt.owner_generation,
                )
                if receipt.kind == "server":
                    failed_server_gens.add(gen_key)
                elif receipt.kind == "session":
                    failed_session_keys.add((receipt.object_id, *gen_key))
                elif receipt.kind == "window":
                    failed_window_keys.add((receipt.object_id, *gen_key))

        def _should_retain(r: ResourceReceipt) -> bool:
            if (r.kind, r.object_id, r.owner_generation) in failed_roots:
                return True
            gen_key = (r.server_pid, r.server_start_time, r.owner_generation)
            if r.kind != "server" and gen_key in failed_server_gens:
                return True
            if (
                r.kind in {"window", "pane"}
                and r.session_id is not None
                and (r.session_id, *gen_key) in failed_session_keys
            ):
                return True
            return bool(
                r.kind == "pane"
                and r.window_id is not None
                and (r.window_id, *gen_key) in failed_window_keys
            )

        self._pending = [r for r in self._pending if _should_retain(r)]
        self._owned = [r for r in self._owned if _should_retain(r)]

        if rollback_errors:
            err = exc.TransactionRollbackError(
                body_error=body_error,
                rollback_errors=rollback_errors,
                receipts=self._pending,
            )
            if body_error is not None:
                raise err from body_error
            raise err
