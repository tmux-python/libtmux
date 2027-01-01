"""Internal receipt capture, fenced teardown, and handle ownership mixins."""

from __future__ import annotations

import secrets
import typing as t
import warnings

from libtmux import exc
from libtmux._compat import _UNSET, _UnsetType
from libtmux._internal.dispatch import (
    OWNER_GENERATION_OPTION,
    ReceiptProbe,
    connect_or_start_probe,
    exec_server_cmd,
    extract_receipt_probe,
    is_valid_owner_generation,
    make_receipt_probe_args,
    quote_tmux_cmd_arg,
    resolve_server_tmux_version,
)
from libtmux.common import ResourceIdentity, ResourceKind, _validate_timeout
from libtmux.formats import FORMAT_SEPARATOR, _escape_format

if t.TYPE_CHECKING:
    import types
    from typing import Self

    from libtmux.server import Server

_exec_server_cmd = exec_server_cmd
_server_tmux_version = resolve_server_tmux_version
_make_receipt_probe_args = make_receipt_probe_args
_extract_receipt_probe = extract_receipt_probe
_quote_tmux_cmd_arg = quote_tmux_cmd_arg


def _build_resource_identity(
    *,
    kind: ResourceKind,
    object_id: str | None,
    socket_path: str | None,
    probe: ReceiptProbe | None,
    row_pid: str | None = None,
    row_start_time: str | None = None,
) -> ResourceIdentity | None:
    """Construct :class:`ResourceIdentity` from creation probe or row metadata."""
    if probe is not None:
        return ResourceIdentity(
            socket_path=socket_path or probe.socket_path,
            server_pid=probe.server_pid,
            server_start_time=probe.server_start_time,
            kind=kind,
            object_id=object_id,
            generation_token=probe.owner_generation,
        )
    if (
        row_pid is not None
        and row_pid.isascii()
        and row_pid.isdecimal()
        and row_start_time is not None
        and row_start_time.isascii()
        and row_start_time.isdecimal()
    ):
        return ResourceIdentity(
            socket_path=socket_path or None,
            server_pid=int(row_pid),
            server_start_time=int(row_start_time),
            kind=kind,
            object_id=object_id,
            generation_token=None,
        )
    return None


def _parse_identity_fields(
    stdout: list[str],
    expected_count: int,
) -> list[str]:
    """Parse one ``FORMAT_SEPARATOR``-delimited identity record from *stdout*."""
    from libtmux.neo import _split_records

    records = _split_records(stdout, expected_count)
    if not records:
        msg = "tmux returned empty output while capturing resource identity"
        raise exc.LibTmuxException(msg, subcommand="display-message")
    values = records[0].split(FORMAT_SEPARATOR)
    if values and values[-1] == "":
        values.pop()
    return values


def _adopt_resource_identity(
    server: Server,
    kind: ResourceKind,
    object_id: str | None = None,
    *,
    timeout: float | _UnsetType | None = _UNSET,
    start_if_absent: bool = False,
    prior_pid: str | None = None,
    prior_start_time: str | None = None,
) -> tuple[ResourceIdentity, bool]:
    """Capture a queue-atomic :class:`ResourceIdentity` receipt on *server*.

    Returns ``(identity, was_created)``. When *start_if_absent* is ``True``
    (used by :meth:`Server.connect_or_start`), delegates to
    :func:`connect_or_start_probe` so ``was_created`` uses tmux's
    ``global_environ`` startup proof without mutating ``exit-empty`` on
    pre-existing CLI servers.
    """
    if timeout is not _UNSET and timeout is not None:
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
            msg = "timeout must be a float, int, or None"
            raise TypeError(msg)
        _validate_timeout(float(timeout))

    if start_if_absent and kind == "server":
        startup = connect_or_start_probe(server, timeout=timeout)
        return (
            ResourceIdentity(
                socket_path=startup.socket_path,
                server_pid=startup.server_pid,
                server_start_time=startup.server_start_time,
                kind="server",
                object_id=None,
                generation_token=startup.owner_generation,
            ),
            startup.created,
        )

    if kind != "server" and not object_id:
        msg = f"Cannot adopt {kind} without a {kind}_id"
        raise ValueError(msg)

    probe_token = secrets.token_hex(16)
    base_fmt = (
        f"#{{socket_path}}{FORMAT_SEPARATOR}"
        f"#{{pid}}{FORMAT_SEPARATOR}"
        f"#{{start_time}}{FORMAT_SEPARATOR}"
        f"#{{{OWNER_GENERATION_OPTION}}}{FORMAT_SEPARATOR}"
    )
    if kind == "server":
        fmt = base_fmt
        display_args: tuple[str, ...] = ("display-message", "-p", fmt)
        expected_fields = 4
    else:
        assert object_id is not None
        fmt = f"{base_fmt}#{{{kind}_id}}{FORMAT_SEPARATOR}"
        display_args = ("display-message", "-p", "-t", object_id, fmt)
        expected_fields = 5

    proc = exec_server_cmd(
        server,
        "set-option",
        "-soq",
        OWNER_GENERATION_OPTION,
        probe_token,
        ";",
        *display_args,
        timeout=timeout,
    )
    stderr_text = "\n".join(proc.stderr)
    if proc.returncode != 0 or proc.stderr:
        if exc.is_target_not_found_error(stderr_text):
            raise exc.TmuxObjectDoesNotExist._from_stderr(
                stderr_text,
                "display-message",
            )
        if exc.is_daemon_not_running_error(stderr_text):
            raise exc.TmuxObjectDoesNotExist._from_stderr(
                stderr_text or "no server running",
                "display-message",
            )
        raise exc.LibTmuxException(
            stderr_text or f"tmux exited with status {proc.returncode}",
            subcommand="display-message",
        )

    vals = _parse_identity_fields(proc.stdout, expected_fields)
    if len(vals) < expected_fields:
        msg = f"Incomplete identity fields returned by tmux: {vals!r}"
        raise exc.LibTmuxException(msg, subcommand="display-message")

    sock_val, pid_val, start_val, gen_val = vals[:4]
    if expected_fields == 5:
        verified_id = vals[4]
        if verified_id != object_id:
            raise exc.TmuxObjectDoesNotExist(
                obj_key=f"{kind}_id",
                obj_id=object_id,
                list_cmd="display-message",
                list_extra_args=("-t", str(object_id)),
            )
    if (
        not pid_val.isascii()
        or not pid_val.isdecimal()
        or int(pid_val) <= 0
        or not start_val.isascii()
        or not start_val.isdecimal()
        or not is_valid_owner_generation(gen_val)
    ):
        msg = "Invalid server identity or reserved generation token from tmux"
        raise exc.LibTmuxException(msg, subcommand="display-message")

    live_pid = int(pid_val)
    live_start = int(start_val)
    if (
        prior_pid is not None
        and prior_pid.isascii()
        and prior_pid.isdecimal()
        and int(prior_pid) != live_pid
    ) or (
        prior_start_time is not None
        and prior_start_time.isascii()
        and prior_start_time.isdecimal()
        and int(prior_start_time) != live_start
    ):
        stale_msg = (
            f"Refusing to adopt {kind} {object_id or ''}: handle refers to an "
            "older tmux daemon incarnation"
        ).strip()
        raise exc.StaleTmuxOwner(stale_msg, subcommand="display-message")

    return (
        ResourceIdentity(
            socket_path=sock_val or None,
            server_pid=live_pid,
            server_start_time=live_start,
            kind=kind,
            object_id=object_id,
            generation_token=gen_val,
        ),
        False,
    )


def _fenced_teardown(
    server: Server,
    identity: ResourceIdentity,
    *,
    timeout: float | _UnsetType | None = _UNSET,
) -> bool:
    """Destroy *identity* only when the exact owning tmux daemon still matches.

    Returns ``True`` when tmux executed the kill command, or ``False`` when the
    daemon or target resource was already absent.
    """
    daemon_cond = (
        f"#{{&&:#{{==:#{{pid}},{identity.server_pid}}},"
        f"#{{==:#{{start_time}},{identity.server_start_time}}}}}"
    )
    if identity.generation_token is not None:
        escaped_gen = _escape_format(identity.generation_token)
        daemon_cond = (
            f"#{{&&:{daemon_cond},"
            f"#{{==:#{{{OWNER_GENERATION_OPTION}}},{escaped_gen}}}}}"
        )

    subcommand = f"kill-{identity.kind}"
    if identity.kind == "server":
        true_cmd = "kill-server"
    else:
        if not identity.object_id:
            msg = f"Fenced teardown for {identity.kind} requires object_id"
            raise ValueError(msg)
        true_cmd = f"{subcommand} -t {quote_tmux_cmd_arg(identity.object_id)}"

    marker = f"__libtmux_stale_owner_{secrets.token_hex(8)}"
    proc = exec_server_cmd(
        server,
        "if-shell",
        "-F",
        daemon_cond,
        true_cmd,
        marker,
        timeout=timeout,
    )
    stderr_text = "\n".join(proc.stderr)
    if marker in stderr_text:
        target_desc = f" {identity.object_id}" if identity.object_id else ""
        msg = (
            f"Refusing to destroy {identity.kind}{target_desc}: "
            "tmux daemon on socket no longer matches recorded owner identity"
        )
        raise exc.StaleTmuxOwner(msg, identity=identity, subcommand=subcommand)

    if proc.returncode != 0 or proc.stderr:
        if exc.is_daemon_not_running_error(stderr_text):
            return False
        if identity.kind != "server" and exc.is_target_not_found_error(stderr_text):
            return False
        raise exc.LibTmuxException(
            stderr_text or f"tmux exited with status {proc.returncode}",
            subcommand=subcommand,
        )
    return True


def _unfenced_kill_by_id(
    server: Server,
    subcommand: str,
    target_id: str,
) -> None:
    """Fallback ID-scoped kill for legacy unowned handles without a receipt."""
    proc = exec_server_cmd(server, subcommand, target=target_id)
    stderr_text = "\n".join(proc.stderr)
    if proc.returncode != 0 or proc.stderr:
        if exc.is_daemon_not_running_error(stderr_text):
            return
        if exc.is_target_not_found_error(stderr_text):
            return
        raise exc.LibTmuxException(
            stderr_text or f"tmux exited with status {proc.returncode}",
            subcommand=subcommand,
        )


class _LifecycleHandleMixin:
    """Shared handle ownership state for session, window, and pane objects."""

    server: Server
    kill_on_exit: bool | None
    _created: bool = False
    _identity: ResourceIdentity | None = None
    _closed_by_context: bool = False

    @property
    def created(self) -> bool:
        """Whether this handle created the underlying tmux resource."""
        return self._created

    @property
    def identity(self) -> ResourceIdentity | None:
        """Recorded daemon and object identity receipt, if owned."""
        return self._identity

    def preserve(self) -> Self:
        """Keep the resource alive when leaving a ``with`` block."""
        self.kill_on_exit = False
        return self

    def _enter_lifecycle_context(self) -> Self:
        """Validate re-entry, warn on legacy unowned entry, and return ``self``."""
        if self._closed_by_context:
            msg = (
                f"Cannot re-enter {type(self).__name__} after leaving a 'with' "
                "block that destroyed it"
            )
            raise RuntimeError(msg)
        if not self._created and self.kill_on_exit is None:
            warnings.warn(
                f"Entering 'with' on an unowned {type(self).__name__} currently "
                "destroys it on exit; a future release will leave borrowed objects "
                "running. Call .own() (or set kill_on_exit=True) to destroy it on "
                "exit, or set kill_on_exit=False to keep it.",
                FutureWarning,
                stacklevel=3,
            )
        return self

    def _exit_lifecycle_context(
        self,
        exc_value: BaseException | None,
        *,
        fallback_subcommand: str,
        fallback_target_id: str | None,
        fallback_legacy: t.Callable[[], None] | None = None,
    ) -> None:
        """Run fenced or fallback teardown, preserving both body and cleanup errors."""
        should_kill = self.kill_on_exit if self.kill_on_exit is not None else True
        if not should_kill:
            return
        try:
            if self._identity is not None:
                _fenced_teardown(self.server, self._identity)
            elif fallback_target_id is not None:
                _unfenced_kill_by_id(
                    self.server,
                    fallback_subcommand,
                    fallback_target_id,
                )
            elif fallback_legacy is not None:
                fallback_legacy()
        except Exception as cleanup_exc:
            if exc_value is not None:
                raise exc.CreationCleanupError(
                    exc_value,
                    cleanup_exc,
                    resource=self,
                ) from exc_value
            raise
        self._closed_by_context = True

    @staticmethod
    def _ignore_exit_args(
        exc_type: type[BaseException] | None,
        exc_tb: types.TracebackType | None,
    ) -> None:
        """Keep unused ``__exit__`` parameters typed without runtime cost."""
        del exc_type, exc_tb
