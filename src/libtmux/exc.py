"""libtmux exceptions.

libtmux.exc
~~~~~~~~~~~

"""

from __future__ import annotations

import errno
import os
import shlex
import typing as t

if t.TYPE_CHECKING:
    from collections.abc import Sequence

    from libtmux._internal.types import StrPath
    from libtmux.neo import ListExtraArgs
    from libtmux.transaction import ResourceReceipt


_REDACTED = "***"

# tmux.c getopt("2c:CDdf:hlL:NqS:T:uUvV") plus libtmux's -8 flag.
_GLOBAL_VALUE_FLAGS = frozenset("cfLST")

# (canonical_name, alias, min_unambiguous_prefix, value_taking_short_flags)
_ENV_SUBCOMMAND_SPECS: tuple[tuple[str, str, str, frozenset[str]], ...] = (
    ("display-popup", "popup", "display-po", frozenset("bcdehsStTwxy")),
    ("new-pane", "newp", "new-p", frozenset("BceFlmpRsStTxXyY")),
    ("new-session", "new", "new-s", frozenset("ceFfnstxy")),
    ("new-window", "neww", "new-w", frozenset("ceFnt")),
    ("respawn-pane", "respawnp", "respawn-p", frozenset("cet")),
    ("respawn-window", "respawnw", "respawn-w", frozenset("cet")),
    ("split-window", "splitw", "sp", frozenset("BceFlmpRsStT")),
)
_CONTROL_ESCAPES: dict[int, str] = {
    0x00: r"\x00",
    0x09: r"\t",
    0x0A: r"\n",
    0x0D: r"\r",
    0x1B: r"\x1b",
}


def _match_env_subcommand(token: str) -> tuple[str, frozenset[str]] | None:
    """Classify *token* if it names an ``-e`` or ``set-environment`` command."""
    if not token:
        return None
    if token == "setenv" or (
        "set-environment".startswith(token) and len(token) >= len("set-e")
    ):
        return ("set-environment", frozenset("t"))
    for canonical, alias, min_prefix, value_flags in _ENV_SUBCOMMAND_SPECS:
        if token == alias or (
            canonical.startswith(token) and len(token) >= len(min_prefix)
        ):
            return ("env-flag", value_flags)
    return None


def _skip_global_flags(argv: Sequence[str], idx: int) -> int:
    """Advance *idx* past leading client-level ``tmux`` flags."""
    while idx < len(argv):
        tok = argv[idx]
        if tok == "--":
            return idx + 1
        if not tok.startswith("-") or tok == "-":
            return idx
        step = 1
        for j in range(1, len(tok)):
            if tok[j] in _GLOBAL_VALUE_FLAGS:
                step = 1 if j + 1 < len(tok) else 2
                break
        idx += step
    return idx


def _redact_env_flag_segment(
    out: list[str],
    start: int,
    end: int,
    value_flags: frozenset[str],
) -> None:
    """Mask ``-e NAME=value`` (standalone or clustered) in ``out[start:end]``."""
    i = start
    while i < end:
        tok = out[i]
        if tok == "--" or not tok.startswith("-") or tok == "-":
            break
        step = 1
        for j in range(1, len(tok)):
            ch = tok[j]
            if ch == "e":
                if j + 1 < len(tok):
                    prefix = tok[: j + 1]
                    key, eq, _ = tok[j + 1 :].partition("=")
                    if eq:
                        out[i] = f"{prefix}{key}={_REDACTED}"
                    step = 1
                else:
                    if i + 1 < end:
                        key, eq, _ = out[i + 1].partition("=")
                        if eq:
                            out[i + 1] = f"{key}={_REDACTED}"
                    step = 2
                break
            if ch in value_flags:
                step = 1 if j + 1 < len(tok) else 2
                break
        i += step


def _redact_set_env_segment(out: list[str], start: int, end: int) -> None:
    """Mask the value argument of ``set-environment`` in ``out[start:end]``."""
    unset_or_remove = False
    positional: list[int] = []
    i = start
    while i < end:
        tok = out[i]
        if tok == "--":
            positional.extend(range(i + 1, end))
            break
        if not tok.startswith("-") or tok == "-":
            positional.extend(range(i, end))
            break
        step = 1
        for j in range(1, len(tok)):
            ch = tok[j]
            if ch in {"r", "u"}:
                unset_or_remove = True
            elif ch == "t":
                step = 1 if j + 1 < len(tok) else 2
                break
        i += step
    if not unset_or_remove and len(positional) >= 2:
        out[positional[1]] = _REDACTED


def _redact_env_values(argv: Sequence[str]) -> list[str]:
    """Return *argv* with environment values masked and their names kept."""
    out = list(argv)
    if not out:
        return out

    idx = 0 if _match_env_subcommand(out[0]) is not None else _skip_global_flags(out, 1)

    while idx < len(out):
        end = idx
        while end < len(out) and out[end] != ";":
            end += 1
        matched = _match_env_subcommand(out[idx])
        if matched is not None:
            kind, value_flags = matched
            if kind == "env-flag":
                _redact_env_flag_segment(out, idx + 1, end, value_flags)
            else:
                _redact_set_env_segment(out, idx + 1, end)
        idx = end + 1
    return out


def _escape_control_chars(value: str) -> str:
    """Escape ASCII and C1 control characters onto a single printable line."""
    out: list[str] = []
    for ch in value:
        code = ord(ch)
        if code in _CONTROL_ESCAPES:
            out.append(_CONTROL_ESCAPES[code])
        elif code < 0x20 or 0x7F <= code <= 0x9F:
            out.append(f"\\x{code:02x}")
        else:
            out.append(ch)
    return "".join(out)


def _format_command(argv: Sequence[str]) -> str:
    """Render *argv* onto one line with environment values masked."""
    return _escape_control_chars(shlex.join(_redact_env_values(argv)))


def _format_query(query: t.Mapping[str, t.Any]) -> str:
    """Render a :meth:`QueryList.get` lookup back as ``key=value`` text.

    Examples
    --------
    >>> from libtmux.exc import _format_query
    >>> _format_query({"pane_id": "%0"})
    "pane_id='%0'"

    >>> _format_query({"window_name": "shared", "window_index": "1"})
    "window_name='shared', window_index='1'"

    >>> _format_query({})
    ''
    """
    return ", ".join(f"{key}={value!r}" for key, value in query.items())


class LibTmuxException(Exception):
    """Base Exception for libtmux Errors.

    Parameters
    ----------
    *args : object
        Forwarded to :class:`Exception`.
    subcommand : str, optional
        The tmux subcommand that produced this error (e.g. ``"last-window"``).
        When set, :meth:`__str__` formats as ``"<subcommand>: <stderr>"`` so
        downstream consumers see which tmux command failed.

        .. versionadded:: 0.57
    """

    def __init__(
        self,
        *args: object,
        subcommand: str | None = None,
    ) -> None:
        super().__init__(*args)
        self.subcommand = subcommand

    def __str__(self) -> str:
        """Render with optional ``"<subcommand>: …"`` prefix."""
        base = super().__str__()
        if self.subcommand is None:
            return base
        return f"{self.subcommand}: {base}"


class DeprecatedError(LibTmuxException):
    """Raised when a deprecated function, method, or parameter is used.

    This exception provides clear guidance on what to use instead.

    Parameters
    ----------
    deprecated : str
        The name of the deprecated API (e.g., "Pane.resize_pane()")
    replacement : str
        The recommended replacement API to use instead
    version : str
        The version when the API was deprecated (e.g., "0.28.0")
    """

    def __init__(
        self,
        *,
        deprecated: str,
        replacement: str,
        version: str,
    ) -> None:
        msg = (
            f"{deprecated} was deprecated in {version} and has been removed. "
            f"Use {replacement} instead."
        )
        super().__init__(msg)


class TmuxSessionExists(LibTmuxException):
    """Session does not exist in the server."""


class TmuxCommandNotFound(LibTmuxException):
    """Application binary for tmux not found or not executable."""


class TmuxTransportError(LibTmuxException):
    """Transport failed to communicate with the tmux client or server.

    .. versionadded:: 0.70.0
    """


class TmuxCommandTimeout(TmuxTransportError, TimeoutError):
    """A tmux client invocation exceeded its wall-clock timeout.

    The spawned tmux client is killed with ``SIGKILL`` and reaped before this
    exception is raised. Commands already accepted by the tmux server, as well
    as running panes and the server itself, are not rolled back or stopped.
    Environment assignments in the formatted message have their values masked
    to ``***`` and control characters escaped onto a single line.

    Parameters
    ----------
    argv : Sequence[str]
        Command vector of the timed-out tmux client.
    timeout : float
        Timeout in seconds that the command exceeded.

    Attributes
    ----------
    argv : tuple[str, ...]
        Immutable command vector of the timed-out tmux client.
    timeout : float
        Timeout in seconds that the command exceeded.

    Examples
    --------
    >>> from libtmux import exc
    >>> err = exc.TmuxCommandTimeout(["tmux", "wait-for", "build-done"], 0.5)
    >>> err.argv
    ('tmux', 'wait-for', 'build-done')
    >>> err.cmd
    ['tmux', 'wait-for', 'build-done']
    >>> err.timeout
    0.5
    >>> str(err)
    'tmux command timed out after 0.5s: tmux wait-for build-done'
    >>> issubclass(exc.TmuxCommandTimeout, exc.LibTmuxException)
    True
    >>> issubclass(exc.TmuxCommandTimeout, TimeoutError)
    True

    .. versionadded:: 0.70.0
    """

    def __init__(self, argv: Sequence[str], timeout: float) -> None:
        self.argv: tuple[str, ...] = tuple(argv)
        self.timeout: float = float(timeout)
        super().__init__(
            f"tmux command timed out after {self.timeout}s: "
            f"{_format_command(self.argv)}",
        )

    @property
    def cmd(self) -> list[str]:
        """Return :attr:`argv` as a mutable ``list[str]`` copy."""
        return list(self.argv)

    def __reduce__(
        self,
    ) -> tuple[type[TmuxCommandTimeout], tuple[tuple[str, ...], float]]:
        """Serialize :attr:`argv` and :attr:`timeout` across worker processes."""
        return (type(self), (self.argv, self.timeout))


class NotInsideTmux(LibTmuxException):
    """Raised when the process is not running inside a tmux pane.

    tmux exports ``$TMUX`` and ``$TMUX_PANE`` into the environment of every
    pane it spawns. The ``from_env()`` family raises this when one of them is
    missing or malformed -- i.e. the caller is not (or is no longer)
    recognizable as a tmux pane's child process.

    Parameters
    ----------
    variable : str, optional
        Name of the offending environment variable, e.g. ``"TMUX"``.
    reason : str
        Why it is unusable. Defaults to ``"unset or empty"``.
    *args : object
        Forwarded to :class:`LibTmuxException`.

    Examples
    --------
    >>> from libtmux import exc
    >>> str(exc.NotInsideTmux("TMUX"))
    'Not inside a tmux pane: $TMUX is unset or empty'

    >>> str(exc.NotInsideTmux("TMUX_PANE", reason="not a pane id"))
    'Not inside a tmux pane: $TMUX_PANE is not a pane id'

    >>> str(exc.NotInsideTmux())
    'Not inside a tmux pane'

    It is part of the :exc:`LibTmuxException` hierarchy:

    >>> issubclass(exc.NotInsideTmux, exc.LibTmuxException)
    True

    .. versionadded:: 0.62
    """

    def __init__(
        self,
        variable: str | None = None,
        *args: object,
        reason: str = "unset or empty",
    ) -> None:
        if variable is None:
            super().__init__("Not inside a tmux pane", *args)
            return
        super().__init__(
            f"Not inside a tmux pane: ${variable} is {reason}",
            *args,
        )


class SocketPathTooLong(LibTmuxException):
    """A tmux socket path is longer than a UNIX socket address can hold.

    ``sun_path`` in ``struct sockaddr_un`` is a fixed-size buffer, so a path
    over the platform's limit can never be connected to, whatever the
    filesystem allows. tmux says ``error connecting to <path> (File name too
    long)``, which names the path but not how far over it is, nor which
    variable made it that long.

    The overrun is usually inherited rather than typed: a deep pytest
    ``tmp_path``, an XDG runtime dir, a nested worktree, a long
    ``$TMUX_TMPDIR``. So the message adds the numbers tmux leaves out -- how
    many bytes over the limit, and where the length came from.

    Parameters
    ----------
    socket_path : str or :class:`os.PathLike`
        The path that does not fit. Measured in bytes, as the kernel does.
    limit : int
        Bytes available for a socket path on this platform.
    *args : object
        Forwarded to :class:`LibTmuxException`.
    socket_name : str, optional
        Set when the path was *resolved* from a socket name rather than passed
        in, in which case the length came from ``$TMUX_TMPDIR``.
    env_var : str, optional
        Environment variable the directory came from, when one did.
    env_value : str, optional
        What that variable held, so the caller can see what to shorten.

    Attributes
    ----------
    socket_path : str or :class:`os.PathLike`
        The path that does not fit.
    length : int
        Length of *socket_path* in bytes.
    limit : int
        Bytes available for a socket path on this platform.
    over : int
        Bytes to cut before the path fits.
    socket_name : str or None
        Socket name the path was resolved from, if any.
    env_var : str or None
        Environment variable the directory came from, if any.
    env_value : str or None
        Value that variable held, if any.

    Examples
    --------
    >>> from libtmux import exc
    >>> print(exc.SocketPathTooLong("/tmp/" + "d" * 120 + "/sock", 107))
    Socket path is 130 bytes, 23 over the 107 byte limit: /tmp/ddd...

    A path nobody typed says where it came from, and what to shorten:

    >>> print(
    ...     exc.SocketPathTooLong(
    ...         "/tmp/" + "d" * 120 + "/tmux-1000/dev",
    ...         107,
    ...         socket_name="dev",
    ...         env_var="TMUX_TMPDIR",
    ...         env_value="/tmp/" + "d" * 120,
    ...     )
    ... )
    Socket path for socket_name='dev' is 139 bytes, 32 over the 107 byte
    limit: /tmp/ddd... Inherited from $TMUX_TMPDIR: shorten it, or pass a
    socket_path under a shorter directory.

    The numbers and the provenance are readable, for a caller that would
    rather format its own message:

    >>> e = exc.SocketPathTooLong("/tmp/" + "d" * 120 + "/sock", 107)
    >>> e.length, e.over, e.limit, e.env_var
    (130, 23, 107, None)

    It is part of the :exc:`LibTmuxException` hierarchy, so
    ``except LibTmuxException`` catches it:

    >>> issubclass(exc.SocketPathTooLong, exc.LibTmuxException)
    True

    .. versionadded:: 0.63
    """

    def __init__(
        self,
        socket_path: StrPath,
        limit: int,
        *args: object,
        socket_name: str | None = None,
        env_var: str | None = None,
        env_value: str | None = None,
    ) -> None:
        self.socket_path: StrPath = socket_path
        self.length: int = len(os.fsencode(socket_path))
        self.limit: int = limit
        self.over: int = self.length - limit
        self.socket_name: str | None = socket_name
        self.env_var: str | None = env_var
        self.env_value: str | None = env_value

        subject = "Socket path"
        if socket_name is not None:
            subject += f" for socket_name={socket_name!r}"
        message = (
            f"{subject} is {self.length} bytes, {self.over} over the "
            f"{limit} byte limit: {socket_path}"
        )
        if env_var is not None:
            message += (
                f" Inherited from ${env_var}: shorten it, or pass a "
                f"socket_path under a shorter directory."
            )
        super().__init__(message, *args)


class ObjectDoesNotExist(LibTmuxException):
    """A lookup expected one object and matched none.

    Raised by :meth:`~libtmux._internal.query_list.QueryList.get` when nothing
    matches and no ``default`` was passed.

    Parameters
    ----------
    *args : object
        A ready-made message, forwarded to :class:`LibTmuxException`. When
        omitted, the message is built from *query*.
    query : :class:`~collections.abc.Mapping`, optional
        The lookup that matched nothing, e.g. ``{"pane_id": "%99"}``.
        Annotated ``object`` so a subclass can forward ``**kwargs``.

    Examples
    --------
    >>> from libtmux import exc
    >>> str(exc.ObjectDoesNotExist())
    'No objects found'

    A lookup that named what it wanted says so:

    >>> str(exc.ObjectDoesNotExist(query={"pane_id": "%99"}))
    "No objects found: pane_id='%99'"

    It is part of the :exc:`LibTmuxException` hierarchy, so
    ``except LibTmuxException`` catches it:

    >>> issubclass(exc.ObjectDoesNotExist, exc.LibTmuxException)
    True

    .. versionchanged:: 0.62

        Re-based on :exc:`LibTmuxException` and given a message.
    """

    def __init__(
        self,
        *args: object,
        query: object = None,
    ) -> None:
        self.query = t.cast("t.Mapping[str, t.Any] | None", query)
        if args:
            super().__init__(*args)
            return
        msg = "No objects found"
        if self.query:
            msg += f": {_format_query(self.query)}"
        super().__init__(msg)


class MultipleObjectsReturned(LibTmuxException):
    """A lookup expected one object and matched several.

    Raised by :meth:`~libtmux._internal.query_list.QueryList.get`. Unlike
    :exc:`ObjectDoesNotExist`, a ``default`` does **not** suppress it: a
    ``default`` is a stand-in for an object that is *absent*, and an ambiguous
    lookup is not an absent one. Silently answering with one of several equally
    valid matches is how you end up driving the wrong pane.

    On a server-wide collection, several matches for a single id is ordinary
    and means the window is linked into more than one session. See
    :ref:`winlinks` for what to do about it.

    Parameters
    ----------
    *args : object
        A ready-made message, forwarded to :class:`LibTmuxException`. When
        omitted, the message is built from *count* and *query*.
    count : int, optional
        How many objects the lookup matched.
    query : :class:`~collections.abc.Mapping`, optional
        The lookup that matched them, e.g. ``{"pane_id": "%0"}``.
        Both are annotated ``object`` so a subclass can forward ``**kwargs``.

    Examples
    --------
    >>> from libtmux import exc
    >>> str(exc.MultipleObjectsReturned())
    'Multiple objects returned'

    A lookup that matched too much reports how much, and for what:

    >>> str(exc.MultipleObjectsReturned(count=2, query={"pane_id": "%0"}))
    "Multiple objects returned (2): pane_id='%0'"

    It is part of the :exc:`LibTmuxException` hierarchy, so
    ``except LibTmuxException`` catches it:

    >>> issubclass(exc.MultipleObjectsReturned, exc.LibTmuxException)
    True

    .. versionadded:: 0.62

        Added to :mod:`libtmux.exc` as a :exc:`LibTmuxException` subclass with
        a message.
    """

    def __init__(
        self,
        *args: object,
        count: object = None,
        query: object = None,
    ) -> None:
        self.count = t.cast("int | None", count)
        self.query = t.cast("t.Mapping[str, t.Any] | None", query)
        if args:
            super().__init__(*args)
            return
        msg = "Multiple objects returned"
        if self.count is not None:
            msg += f" ({self.count})"
        if self.query:
            msg += f": {_format_query(self.query)}"
        super().__init__(msg)


class TmuxObjectDoesNotExist(ObjectDoesNotExist):
    """tmux has no object with the id that was asked for.

    Examples
    --------
    >>> from libtmux import exc
    >>> str(exc.TmuxObjectDoesNotExist())
    'Could not find object'

    >>> str(
    ...     exc.TmuxObjectDoesNotExist(
    ...         obj_key="pane_id",
    ...         obj_id="%99",
    ...         list_cmd="list-panes",
    ...         list_extra_args=("-t", "%99"),
    ...     )
    ... )
    "Could not find pane_id=%99 for list-panes ('-t', '%99')"
    """

    def __init__(
        self,
        obj_key: str | None = None,
        obj_id: str | None = None,
        list_cmd: str | None = None,
        list_extra_args: ListExtraArgs | None = None,
        *args: object,
    ) -> None:
        if all(arg is not None for arg in [obj_key, obj_id, list_cmd, list_extra_args]):
            super().__init__(
                f"Could not find {obj_key}={obj_id} for {list_cmd} "
                f"{list_extra_args if list_extra_args is not None else ''}",
            )
            return
        super().__init__("Could not find object")

    @classmethod
    def _from_stderr(cls, stderr: str, subcommand: str) -> TmuxObjectDoesNotExist:
        """Build the error from tmux's own ``can't find ...`` message.

        Examples
        --------
        >>> str(TmuxObjectDoesNotExist._from_stderr("can't find pane: %9", "kill-pane"))
        "kill-pane: can't find pane: %9"
        """
        error = cls()
        error.args = (stderr,)
        error.subcommand = subcommand
        return error


class VersionTooLow(LibTmuxException):
    """Raised if tmux below the minimum version to use libtmux."""


class BadSessionName(LibTmuxException):
    """Disallowed session name for tmux (empty, contains periods or colons)."""

    def __init__(
        self,
        reason: str,
        session_name: str | None = None,
        *args: object,
    ) -> None:
        msg = f"Bad session name: {reason}"
        if session_name is not None:
            msg += f" (session name: {session_name})"
        super().__init__(msg)


class OptionError(LibTmuxException):
    """Root error for any error involving invalid, ambiguous or bad options."""


class UnknownOption(OptionError):
    """Option unknown to tmux show-option(s) or show-window-option(s)."""


class UnknownColorOption(UnknownOption):
    """Unknown color option."""

    def __init__(self, *args: object) -> None:
        super().__init__("Server.colors must equal 88 or 256")


class InvalidOption(OptionError):
    """Option invalid to tmux."""


class AmbiguousOption(OptionError):
    """Option that could potentially match more than one."""


class WaitTimeout(LibTmuxException):
    """Function timed out without meeting condition."""


class VariableUnpackingError(LibTmuxException):
    """Error unpacking variable."""

    def __init__(
        self,
        variable: t.Sequence[str] | str | None = None,
        *args: object,
    ) -> None:
        super().__init__(f"Unexpected variable: {variable!s}")


class PaneError(LibTmuxException):
    """Any type of pane related error."""


class PaneNotFound(PaneError):
    """Pane not found."""

    def __init__(self, pane_id: str | None = None, *args: object) -> None:
        if pane_id is not None:
            super().__init__(f"Pane not found: {pane_id}")
            return
        super().__init__("Pane not found")


class WindowError(LibTmuxException):
    """Any type of window related error."""


class MultipleActiveWindows(WindowError):
    """Multiple active windows."""

    def __init__(self, count: int, *args: object) -> None:
        super().__init__(f"Multiple active windows: {count} found")


class NoActiveWindow(WindowError):
    """No active window found."""

    def __init__(self, *args: object) -> None:
        super().__init__("No active windows found")


class NoWindowsExist(WindowError):
    """No windows exist for object."""

    def __init__(self, *args: object) -> None:
        super().__init__("No windows exist for object")


class AdjustmentDirectionRequiresAdjustment(LibTmuxException, ValueError):
    """If *adjustment_direction* is set, *adjustment* must be set."""

    def __init__(self) -> None:
        super().__init__("adjustment_direction requires adjustment")


class WindowAdjustmentDirectionRequiresAdjustment(
    WindowError,
    AdjustmentDirectionRequiresAdjustment,
):
    """ValueError for :meth:`libtmux.Window.resize_window`."""


class PaneAdjustmentDirectionRequiresAdjustment(
    WindowError,
    AdjustmentDirectionRequiresAdjustment,
):
    """ValueError for :meth:`libtmux.Pane.resize_pane`."""


class RequiresDigitOrPercentage(LibTmuxException, ValueError):
    """Requires digit (int or str digit) or a percentage."""

    def __init__(self) -> None:
        super().__init__("Requires digit (int or str digit) or a percentage.")


_TARGET_NOT_FOUND_PREFIXES: tuple[str, ...] = (
    "can't find session: ",
    "can't find window: ",
    "can't find pane: ",
    "can't find client: ",
    "no such session: ",
    "no such window: ",
    "no such pane: ",
    "session not found: ",
)
_NO_CURRENT_TARGET_LINES: frozenset[str] = frozenset(
    {
        "no current target",
        "no current session",
        "no current window",
        "no current pane",
    }
)


def is_daemon_not_running_error(stderr_text: str) -> bool:
    """Return True when tmux stderr indicates no server is listening on the socket.

    Matches tmux's two disconnected-socket diagnostics in ``client.c``:
    ``no server running`` (``ECONNREFUSED`` on a stale socket) and
    ``error connecting to ... (No such file or directory)`` (``ENOENT`` when
    the socket path has not been bound yet). Permission errors and other
    socket failures return ``False``.

    Parameters
    ----------
    stderr_text : str
        Standard error text emitted by the tmux client.

    Returns
    -------
    bool
        ``True`` when the failure means no daemon is listening.

    Examples
    --------
    >>> from libtmux.exc import is_daemon_not_running_error
    >>> is_daemon_not_running_error("no server running on /tmp/tmux-1000/default")
    True
    >>> is_daemon_not_running_error(
    ...     "error connecting to /tmp/tmux-1000/nope (No such file or directory)"
    ... )
    True
    >>> is_daemon_not_running_error(
    ...     "error connecting to /tmp/tmux-1000/nope (Permission denied)"
    ... )
    False
    """
    if not stderr_text:
        return False
    reasons = {
        "No such file or directory",
        "Connection refused",
        os.strerror(errno.ENOENT),
        os.strerror(errno.ECONNREFUSED),
    }
    for line in stderr_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        candidate = stripped
        head, sep, rest = stripped.partition(": ")
        if sep and head and head[0].islower() and head.replace("-", "").isalnum():
            candidate = rest
        if candidate == "no server running" or candidate.startswith(
            "no server running on "
        ):
            return True
        if candidate.startswith("error connecting to ") and any(
            f"({reason})" in candidate for reason in reasons
        ):
            return True
        break
    return False


def is_target_not_found_error(stderr_text: str) -> bool:
    """Return True when tmux stderr starts with a ``cmd_find`` missing-target prefix.

    Matches only the four exact prefixes emitted by ``cmd_find_target`` and
    ``cmd_find_client`` in tmux's ``cmd-find.c``: ``can't find session:``,
    ``can't find window:``, ``can't find pane:``, and ``can't find client:``.
    Arbitrary shell output or socket paths containing ``can't find`` later in
    a line do not match.

    Parameters
    ----------
    stderr_text : str
        Raw standard error text emitted by tmux.

    Returns
    -------
    bool
        ``True`` when a live tmux server rejected the target as absent.

    Examples
    --------
    >>> from libtmux.exc import is_target_not_found_error
    >>> is_target_not_found_error("can't find pane: %99")
    True
    >>> is_target_not_found_error("sh: 1: can't find session: nope")
    False
    """
    for line in stderr_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped in _NO_CURRENT_TARGET_LINES or stripped.startswith(
            _TARGET_NOT_FOUND_PREFIXES
        ):
            return True
        head, sep, rest = stripped.partition(": ")
        if (
            sep
            and head
            and head[0].islower()
            and head.replace("-", "").isalnum()
            and (
                rest in _NO_CURRENT_TARGET_LINES
                or rest.startswith(_TARGET_NOT_FOUND_PREFIXES)
            )
        ):
            return True
    return False


class TmuxEnvironmentError(LibTmuxException, ValueError):
    """Environment variable name or value cannot be passed to tmux or ``Popen``.

    Raised when an environment mapping has an empty variable name, ``=`` inside
    a variable name, or an embedded NUL byte in a variable name or value.

    Examples
    --------
    >>> from libtmux import exc
    >>> issubclass(exc.TmuxEnvironmentError, (exc.LibTmuxException, ValueError))
    True
    """


class TmuxSessionLookupError(TmuxTransportError):
    """Session or window existence could not be determined from the tmux server.

    Raised by strict lookup helpers (:meth:`~libtmux.Server.has_session_strict`,
    :meth:`~libtmux.Server.get_session`, :meth:`~libtmux.Session.get_window`,
    and :meth:`~libtmux.Server.get_or_create_session` on broken sockets) when
    tmux fails for any reason other than a confirmed target miss on a live
    server.

    Examples
    --------
    >>> from libtmux import exc
    >>> issubclass(exc.TmuxSessionLookupError, exc.TmuxTransportError)
    True
    """


class StaleTmuxOwner(LibTmuxException):
    """Refused teardown because the tmux daemon generation no longer matches.

    Raised when a fenced teardown (:meth:`~libtmux.Server.reap` or
    :class:`~libtmux.TmuxTransaction`) detects that the server's ``(pid,
    start_time, @libtmux_owner_generation)`` differs from the captured
    :class:`~libtmux.ResourceReceipt`, preventing accidental destruction of
    reused IDs such as ``$0``, ``@0``, or ``%0`` on a replacement server.

    Parameters
    ----------
    *args : object
        Optional custom message forwarded to :class:`LibTmuxException`.
    receipt : ResourceReceipt, optional
        The receipt whose owner check failed.

    Attributes
    ----------
    receipt : ResourceReceipt | None
        The receipt whose owner check failed, when available.
    """

    def __init__(
        self,
        *args: object,
        receipt: ResourceReceipt | None = None,
    ) -> None:
        self.receipt: ResourceReceipt | None = receipt
        if args:
            super().__init__(*args)
            return
        if receipt is not None:
            msg = (
                f"Refusing to reap {receipt.kind} {receipt.object_id!r}: "
                f"tmux server generation no longer matches "
                f"(expected pid={receipt.server_pid}, "
                f"start_time={receipt.server_start_time}, "
                f"generation={receipt.owner_generation!r})"
            )
            super().__init__(msg)
            return
        super().__init__("tmux server generation no longer matches recorded owner")


class CreationCleanupError(LibTmuxException):
    """Cleanup failed while unwinding created or adopted tmux resources.

    Parameters
    ----------
    *args : object
        Optional message forwarded to :class:`LibTmuxException`.
    body_error : BaseException, optional
        Exception raised by the body prior to cleanup, if any.
    rollback_errors : Sequence[BaseException]
        Errors raised by individual cleanup operations, in unwind order.
    receipts : Sequence[ResourceReceipt]
        Remaining uncommitted receipts whose cleanup did not complete.

    Attributes
    ----------
    body_error : BaseException | None
        Exception raised by the body prior to cleanup, if any.
    rollback_errors : tuple[BaseException, ...]
        Immutable sequence of errors raised during cleanup.
    receipts : tuple[ResourceReceipt, ...]
        Remaining uncommitted receipts eligible for retry.
    """

    def __init__(
        self,
        *args: object,
        body_error: BaseException | None = None,
        rollback_errors: Sequence[BaseException] = (),
        receipts: Sequence[ResourceReceipt] = (),
    ) -> None:
        self.body_error: BaseException | None = body_error
        self.rollback_errors: tuple[BaseException, ...] = tuple(rollback_errors)
        self.receipts: tuple[ResourceReceipt, ...] = tuple(receipts)
        if args:
            super().__init__(*args)
            return
        details = "; ".join(f"{type(e).__name__}: {e}" for e in self.rollback_errors)
        msg = (
            f"Rollback encountered {len(self.rollback_errors)} error(s) "
            f"({len(self.receipts)} uncommitted receipt(s) remaining)"
        )
        if details:
            msg = f"{msg}: {details}"
        super().__init__(msg)


class TransactionRollbackError(CreationCleanupError):
    """Raised by :class:`~libtmux.TmuxTransaction` when LIFO rollback fails.

    Retains :attr:`~CreationCleanupError.body_error`, all collected
    :attr:`~CreationCleanupError.rollback_errors`, and remaining uncommitted
    :attr:`~CreationCleanupError.receipts` so callers can inspect or retry.
    """
