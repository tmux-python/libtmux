"""Helper methods and mixins for libtmux.

libtmux.common
~~~~~~~~~~~~~~

"""

from __future__ import annotations

import errno
import logging
import math
import os
import pathlib
import shutil
import subprocess
import sys
import time
import typing as t
import warnings

from . import exc
from ._compat import _UNSET, LooseVersion, _UnsetType
from ._internal import version as _version
from ._internal.log_context import (
    LOG_OUTPUT_LINE_LIMIT,
    command_extra,
    redact_stdout,
)
from ._internal.support import versions
from ._internal.types import StrPath
from ._internal.version import (
    get_version,
    get_version_str,
    has_gt_version,
    has_gte_version,
    has_lt_version,
    has_lte_version,
    has_minimum_version,
    has_version,
)
from .formats import Format, _escape_format

CmdArg: t.TypeAlias = StrPath | int

__all__ = (
    "CmdArg",
    "CmdMixin",
    "CmdProtocol",
    "EnvironmentMixin",
    "PaneDict",
    "SessionDict",
    "WindowDict",
    "WindowOptionDict",
    "escape_trailing_separator",
    "get_client_version",
    "get_libtmux_version",
    "get_version",
    "get_version_str",
    "has_gt_version",
    "has_gte_version",
    "has_lt_version",
    "has_lte_version",
    "has_minimum_version",
    "has_version",
    "raise_if_stderr",
    "session_check_name",
    "tmux_cmd",
)

logger = logging.getLogger(__name__)

_UNUSABLE_TMUX_ERRNOS = frozenset({errno.EACCES, errno.ENOENT, errno.ENOEXEC})

# Older selectors cannot represent a single wait longer than about 24 days.
_COMMUNICATE_SLICE_SECONDS = 86_400

_DEPRECATED_CONSTANTS = frozenset({"TMUX_MIN_VERSION", "TMUX_MAX_VERSION"})


def __getattr__(name: str) -> str:
    """Serve the legacy tmux version constants, warning on each access."""
    if name in _DEPRECATED_CONSTANTS:
        warnings.warn(
            f"libtmux.common.{name} is deprecated. Commands check the connected "
            "daemon automatically. Use server.raise_if_dead() to check it explicitly.",
            DeprecationWarning,
            stacklevel=2,
        )
        if name == "TMUX_MIN_VERSION":
            return _version.TMUX_MIN_VERSION
        return _version.TMUX_MAX_VERSION
    msg = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(msg)


SessionDict = dict[str, t.Any]
WindowDict = dict[str, t.Any]
WindowOptionDict = dict[str, t.Any]
PaneDict = dict[str, t.Any]


def _raise_if_unusable_tmux(error: OSError) -> None:
    """Translate an unavailable executable while preserving its OS diagnostic."""
    if error.errno in _UNUSABLE_TMUX_ERRNOS:
        raise exc.TmuxCommandNotFound(str(error)) from error


class CmdProtocol(t.Protocol):
    """Command protocol for tmux command."""

    def __call__(
        self,
        cmd: str,
        *args: CmdArg,
        target: str | int | None = None,
    ) -> tmux_cmd:
        """Wrap tmux_cmd."""
        ...


class CmdMixin:
    """Command mixin for tmux command."""

    def cmd(
        self,
        cmd: str,
        *args: CmdArg,
        target: str | int | None = None,
    ) -> tmux_cmd:
        """Execute tmux command."""
        raise NotImplementedError


class EnvironmentMixin(CmdMixin):
    """Mixin for manager session and server level environment variables in tmux."""

    _add_option: str | None = None

    def __init__(self, add_option: str | None = None) -> None:
        self._add_option = add_option

    def set_environment(
        self,
        name: str,
        value: str,
        *,
        expand_formats: bool | None = None,
        hidden: bool | None = None,
        expand_format: bool | None = None,
    ) -> None:
        """Set environment ``$ tmux set-environment <name> <value>``.

        Parameters
        ----------
        name : str
            The environment variable name, e.g. 'PATH'.
        value : str
            Environment value.
        expand_formats : bool, optional
            Expand tmux formats in the value once, when it is set (``-F``
            flag).

            .. versionadded:: 0.56
        hidden : bool, optional
            Mark the variable as hidden (``-h`` flag).

            .. versionadded:: 0.56
        expand_format : bool, optional
            Deprecated spelling of *expand_formats*; it still works and emits a
            :exc:`DeprecationWarning`.

        Raises
        ------
        ValueError
            If tmux returns an error.
        """
        args = ["set-environment"]
        if self._add_option:
            args += [self._add_option]

        if expand_format is not None:
            warnings.warn(
                "expand_format is deprecated in favor of expand_formats",
                category=DeprecationWarning,
                stacklevel=2,
            )
            if expand_formats is None:
                expand_formats = expand_format
        if expand_formats:
            args += ["-F"]

        if hidden:
            args += ["-h"]

        args += [
            "--",
            escape_trailing_separator(name),
            escape_trailing_separator(value),
        ]

        cmd = self.cmd(*args)

        if cmd.stderr:
            msg = f"tmux set-environment stderr: {cmd.stderr}"
            raise ValueError(msg)

    def unset_environment(self, name: str) -> None:
        """Unset environment variable ``$ tmux set-environment -u <name>``.

        Parameters
        ----------
        name : str
            The environment variable name, e.g. 'PATH'.

        Raises
        ------
        ValueError
            If tmux returns an error.
        """
        args = ["set-environment"]
        if self._add_option:
            args += [self._add_option]
        args += ["-u", "--", name]

        cmd = self.cmd(*args)

        if cmd.stderr:
            msg = f"tmux set-environment stderr: {cmd.stderr}"
            raise ValueError(msg)

    def remove_environment(self, name: str) -> None:
        """Remove environment variable ``$ tmux set-environment -r <name>``.

        Parameters
        ----------
        name : str
            The environment variable name, e.g. 'PATH'.

        Raises
        ------
        ValueError
            If tmux returns an error.
        """
        args = ["set-environment"]
        if self._add_option:
            args += [self._add_option]
        args += ["-r", "--", name]

        cmd = self.cmd(*args)

        if cmd.stderr:
            msg = f"tmux set-environment stderr: {cmd.stderr}"
            raise ValueError(msg)

    def show_environment(self) -> dict[str, bool | str]:
        """Show environment ``$ tmux show-environment -t [session]``.

        Return dict of environment variables for the session.

        .. versionchanged:: 0.13

           Removed per-item lookups. Use :meth:`libtmux.common.EnvironmentMixin.getenv`.

        Returns
        -------
        dict
            environmental variables in dict, if no name, or str if name
            entered.
        """
        tmux_args = ["show-environment"]
        if self._add_option:
            tmux_args += [self._add_option]
        cmd = self.cmd(*tmux_args)
        output = cmd.stdout
        opts = [tuple(item.split("=", 1)) for item in output]
        opts_dict: dict[str, str | bool] = {}
        for _t in opts:
            if len(_t) == 2:
                opts_dict[_t[0]] = _t[1]
            elif len(_t) == 1:
                opts_dict[_t[0]] = True
            else:
                raise exc.VariableUnpackingError(variable=_t)

        return opts_dict

    def getenv(self, name: str) -> str | bool | None:
        """Show environment variable ``$ tmux show-environment -t [session] <name>``.

        Return the value of a specific variable if the name is specified.

        .. versionadded:: 0.13

        Parameters
        ----------
        name : str
            the environment variable name. such as 'PATH'.

        Returns
        -------
        str
            Value of environment variable
        """
        tmux_args: list[str] = ["show-environment"]
        if self._add_option:
            tmux_args.append(self._add_option)
        tmux_args.append(name)
        cmd = self.cmd(*tmux_args)
        output = cmd.stdout
        opts = [tuple(item.split("=", 1)) for item in output]
        opts_dict: dict[str, str | bool] = {}
        for _t in opts:
            if len(_t) == 2:
                opts_dict[_t[0]] = _t[1]
            elif len(_t) == 1:
                opts_dict[_t[0]] = True
            else:
                raise exc.VariableUnpackingError(variable=_t)

        return opts_dict.get(name)


def _literal(value: str) -> str:
    """Escape ``#`` so tmux stores *value* instead of expanding it as a format.

    See :func:`libtmux.formats._escape_format` for why ``#{a:35}``, not ``##``.

    Examples
    --------
    >>> _literal("build#2")
    'build#{a:35}2'
    >>> _literal("plain")
    'plain'
    """
    return _escape_format(value)


def _format_arg(value: str | Format) -> str:
    """Render a name or title: a ``str`` stays literal, a :class:`Format` expands.

    >>> _format_arg("a#b")
    'a#{a:35}b'
    >>> _format_arg(Format("#{session_name}"))
    '#{session_name}'
    """
    if isinstance(value, Format):
        return value.template
    return _literal(value)


def _format_path_arg(value: StrPath | Format) -> str:
    """Render a start directory; a :class:`Format` reaches tmux as written.

    A path has ``~`` expanded first; a format is left to tmux.

    >>> _format_path_arg("/tmp/a#b")
    '/tmp/a#{a:35}b'
    >>> _format_path_arg(Format("#{pane_current_path}"))
    '#{pane_current_path}'
    """
    if isinstance(value, Format):
        return value.template
    return _literal(str(pathlib.Path(value).expanduser()))


class _TmuxTextArg(str):
    """A tmux text or format argument encoded as UTF-8 regardless of locale."""


def _format_text(value: str | Format) -> _TmuxTextArg:
    """Render an argument tmux always expands: both forms reach tmux as written.

    >>> _format_text("#{pane_id}")
    '#{pane_id}'
    >>> _format_text(Format("#{pane_id}-") + "50%")
    '#{pane_id}-50#{a:37}'
    """
    if isinstance(value, Format):
        return _TmuxTextArg(value.template)
    return _TmuxTextArg(value)


def raise_if_stderr(proc: tmux_cmd, subcommand: str) -> None:
    """Raise :exc:`LibTmuxException` tagged with the tmux subcommand on stderr.

    When tmux reports that the target does not exist (``can't find pane:
    %1``), the exception is :exc:`~libtmux.exc.TmuxObjectDoesNotExist`, a
    subclass, carrying the same text.

    Centralizes the ``if proc.stderr: raise exc.LibTmuxException(proc.stderr)``
    pattern scattered across the wrappers. Tags the exception with the
    originating tmux subcommand so downstream consumers (e.g. libtmux-mcp's
    ``handle_tool_errors``) keep the "which tmux command failed" context.

    Parameters
    ----------
    proc : :class:`tmux_cmd`
        Result of a :meth:`Server.cmd` / :meth:`Session.cmd` / etc. call.
    subcommand : str
        The tmux subcommand the wrapper invoked, e.g. ``"last-window"``,
        ``"swap-pane"``. Surfaces in ``str(exc)`` as a ``"<subcommand>: …"``
        prefix.

    Raises
    ------
    :exc:`LibTmuxException`
        When ``proc.stderr`` is non-empty.
    :exc:`~libtmux.exc.TmuxObjectDoesNotExist`
        When ``proc.stderr`` says the target does not exist.

    Examples
    --------
    >>> from libtmux.common import raise_if_stderr
    >>> from libtmux import exc
    >>> proc = session.cmd("display-message", "-p", "#{session_id}")
    >>> raise_if_stderr(proc, "display-message")  # no stderr → no raise

    .. versionadded:: 0.57
    """
    if proc.stderr:
        from libtmux.neo import _is_target_not_found_error

        stderr = "\n".join(proc.stderr)
        if _is_target_not_found_error(stderr):
            raise exc.TmuxObjectDoesNotExist._from_stderr(stderr, subcommand)
        raise exc.LibTmuxException(stderr, subcommand=subcommand)


def _raise_if_command_failed(proc: tmux_cmd, subcommand: str) -> None:
    """Raise for stderr or an unsuccessful exit from a tmux command."""
    raise_if_stderr(proc, subcommand)
    if proc.returncode == 0:
        return
    msg = (
        "did not report an exit status"
        if proc.returncode is None
        else f"exited with status {proc.returncode}"
    )
    raise exc.LibTmuxException(msg, subcommand=subcommand)


def _validate_timeout(timeout: float | None) -> float | None:
    """Validate an optional positive finite timeout in seconds."""
    if timeout is None:
        return None
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        msg = "timeout must be a float, int, or None"
        raise TypeError(msg)
    try:
        validated = float(timeout)
    except OverflowError:
        msg = "timeout must be a positive finite number of seconds"
        raise ValueError(msg) from None
    if not math.isfinite(validated) or validated <= 0:
        msg = "timeout must be a positive finite number of seconds"
        raise ValueError(msg)
    return validated


def _resolve_timeout(
    timeout: float | _UnsetType | None,
    default: float | None,
) -> float | None:
    """Return *default* when *timeout* is unset, else validate *timeout*."""
    if timeout is _UNSET:
        return default
    return _validate_timeout(t.cast("float | None", timeout))


def escape_trailing_separator(value: str) -> str:
    r"""Return ``value`` as one tmux argument that keeps a final ``;``.

    tmux ends a command at an argument whose last character is ``;`` and
    starts the next one there. It reads a backslash before that ``;`` as an
    escape and passes the ``;`` through as data. Typed libtmux methods call
    this on every free-text value they place in a command, so a value ends
    up in tmux unchanged.

    Examples
    --------
    >>> escape_trailing_separator("abc;")
    'abc\\;'

    A ``;`` inside the value, and a value without one, are unchanged:

    >>> escape_trailing_separator("a;b")
    'a;b'

    A value that already ends in ``\;`` gets its own escape:

    >>> escape_trailing_separator("abc\\;")
    'abc\\\\;'
    """
    if value.endswith(";"):
        escaped = f"{value[:-1]}\\;"
        if isinstance(value, _TmuxTextArg):
            return _TmuxTextArg(escaped)
        return escaped
    return value


def get_client_version(
    tmux_bin: StrPath | None = None, *, timeout: float | None = None
) -> str:
    """Read the selected client executable's version without contacting a server.

    Return the current ``tmux -V`` report without the executable name, preserving
    patch letters and development suffixes. Each call runs the client again.
    An older client can report its release even when libtmux would refuse to
    start it. Commands check the connected daemon separately.

    Parameters
    ----------
    tmux_bin : str or os.PathLike, optional
        Executable to run. Defaults to ``tmux`` on ``PATH``.
    timeout : float, optional
        Shorter deadline in seconds for the five-second version probe.

    Raises
    ------
    :exc:`~libtmux.exc.TmuxCommandTimeout`
        The supplied deadline expires.
    :exc:`~libtmux.exc.TmuxCommandNotFound`
        The executable cannot be launched.
    :exc:`~libtmux.exc.VersionTooLow`
        The client does not report a version.

    Examples
    --------
    >>> from libtmux.common import get_client_version
    >>> bool(get_client_version())
    True

    .. versionadded:: 0.72.0
    """
    binary = os.fspath(tmux_bin) if tmux_bin is not None else "tmux"
    with versions.deadline_scope([binary, "-V"], _validate_timeout(timeout)):
        return versions.executable_version(binary)


def _decode_command_output(output: bytes) -> str:
    """Project subprocess bytes into the historical text view."""
    return (
        output.decode("utf-8", errors="backslashreplace")
        .replace("\r\n", "\n")
        .replace("\r", "\n")
    )


class tmux_cmd:
    """Run any :term:`tmux(1)` command through :py:mod:`subprocess`.

    Parameters
    ----------
    *args : object
        tmux argv, stringified after the executable.
    tmux_bin : str, optional
        Executable path; otherwise resolve ``tmux`` on ``PATH``.
    timeout : float, optional
        Positive finite seconds, or ``None`` (the default) to wait
        indefinitely. Expiry kills and reaps the spawned tmux client and raises
        :exc:`~libtmux.exc.TmuxCommandTimeout`. Server mutations already
        accepted by tmux are not rolled back.
    env : :class:`typing.Mapping`, optional
        Environment mapping for the spawned tmux client, or ``None`` (the
        default) to inherit :data:`os.environ` unchanged.

    Raises
    ------
    :exc:`~libtmux.exc.TmuxCommandNotFound`
        When the ``tmux`` executable cannot be found or executed.
    :exc:`~libtmux.exc.TmuxCommandTimeout`
        When *timeout* elapses before the tmux client exits.
    :class:`OSError`
        When the operating system rejects the launch for another reason.
    TypeError
        When *timeout* is neither ``int``, ``float``, nor ``None``.
    ValueError
        When *timeout* is non-positive, ``NaN``, or infinite.

    Examples
    --------
    Create a new session, check for error:

    >>> proc = tmux_cmd(f'-L{server.socket_name}', 'new-session', '-d', '-P', '-F#S')
    >>> if proc.stderr:
    ...     raise exc.LibTmuxException(
    ...         'Command: %s returned error: %s' % (proc.cmd, proc.stderr)
    ...     )
    ...

    >>> print(f'tmux command returned {" ".join(proc.stdout)}')
    tmux command returned 2

    Bound a command that waits for a signal which never arrives:

    >>> try:
    ...     server.cmd("wait-for", "deadline-example", timeout=0.01)
    ... except exc.TmuxCommandTimeout as error:
    ...     error.timeout
    0.01

    Equivalent to:

    .. code-block:: console

        $ tmux new-session -s my session

    Notes
    -----
    Arguments are passed to tmux unchanged, so an argument ending in ``;``
    ends the command there and starts the next. Use
    :func:`escape_trailing_separator` for a value that must stay data.

    .. versionchanged:: 0.70.0
        Added *timeout*.

    .. versionchanged:: 0.8
        Renamed from ``tmux`` to ``tmux_cmd``.
    """

    cmd: list[str]
    returncode: int | None
    stdout: list[str]
    stderr: list[str]
    _raw_stdout: bytes
    _raw_stderr: bytes

    def __init__(
        self,
        *args: CmdArg,
        tmux_bin: str | None = None,
        timeout: float | None = None,
        env: t.Mapping[str, str] | None = None,
        _version_cache: versions.VersionCache | None = None,
    ) -> None:
        validated_timeout = _validate_timeout(timeout)
        resolved = tmux_bin or (
            shutil.which("tmux", path=os.pathsep.join(os.get_exec_path(env)))
            if env is not None
            else shutil.which("tmux")
        )
        cmd = [resolved or "tmux", *(c if isinstance(c, str) else str(c) for c in args)]

        self.cmd = cmd

        if not resolved:
            msg = "tmux executable not found on PATH"
            raise exc.TmuxCommandNotFound(msg)

        active = versions.active_deadline()
        inherited_deadline = (
            active.deadline
            if active is not None
            and validated_timeout is not None
            and active.timeout == validated_timeout
            else None
        )
        with (
            versions.client_environment(env),
            versions.deadline_scope(
                cmd,
                validated_timeout,
                deadline=inherited_deadline,
            ) as deadline,
        ):
            dispatched, marker = versions.prepare(cmd, cache=_version_cache)

            log_extra = (
                command_extra(cmd) if logger.isEnabledFor(logging.DEBUG) else None
            )
            if log_extra is not None:
                logger.debug("tmux command dispatched", extra=log_extra)

            stdout, stderr, returncode = self._dispatch(
                dispatched,
                deadline=deadline,
                validated_timeout=validated_timeout,
                env=env,
            )

        self._raw_stdout = stdout
        self._raw_stderr = stderr
        stderr_text = _decode_command_output(stderr)
        if _version_cache is not None and versions.daemon_gone(stderr_text):
            # A failed batch can already have made changes. Never replay it.
            _version_cache.clear()
        versions.check_result(stderr_text, marker, cache=_version_cache)
        self.returncode = returncode

        stdout_split = _decode_command_output(stdout).split("\n")
        # remove trailing newlines from stdout
        while stdout_split and stdout_split[-1] == "":
            stdout_split.pop()

        stderr_split = stderr_text.split("\n")
        self.stderr = list(filter(None, stderr_split))  # filter empty values

        if "has-session" in cmd and len(self.stderr) and not stdout_split:
            self.stdout = [self.stderr[0]]
        else:
            self.stdout = stdout_split

        if log_extra is not None:
            logger.debug(
                "tmux command completed",
                extra={
                    **log_extra,
                    "tmux_exit_code": self.returncode,
                    "tmux_stdout": redact_stdout(
                        cmd,
                        self.stdout[:LOG_OUTPUT_LINE_LIMIT],
                    ),
                    "tmux_stderr": self.stderr[:LOG_OUTPUT_LINE_LIMIT],
                    "tmux_stdout_len": len(self.stdout),
                    "tmux_stderr_len": len(self.stderr),
                },
            )

    def _dispatch(
        self,
        argv: list[str],
        *,
        deadline: float | None,
        validated_timeout: float | None,
        env: t.Mapping[str, str] | None,
    ) -> tuple[bytes, bytes, int | None]:
        native_args: list[str] | list[str | bytes] = argv
        if sys.getfilesystemencoding() != "utf-8" and any(
            isinstance(c, _TmuxTextArg) for c in argv
        ):
            native_args = [
                c.encode("utf-8", "surrogateescape")
                if isinstance(c, _TmuxTextArg)
                else c
                for c in argv
            ]

        try:
            if env is None:
                self.process = subprocess.Popen(
                    native_args,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
            else:
                self.process = subprocess.Popen(
                    native_args,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    env=env,
                )
        except OSError as error:
            _raise_if_unusable_tmux(error)
            raise

        try:
            while True:
                if deadline is None:
                    interval = None
                else:
                    remaining = deadline - time.monotonic()
                    interval = min(max(remaining, 0.0), _COMMUNICATE_SLICE_SECONDS)
                try:
                    stdout, stderr = self.process.communicate(timeout=interval)
                    break
                except subprocess.TimeoutExpired:
                    if deadline is not None and time.monotonic() < deadline:
                        continue
                    if self.process.poll() is None:
                        self.process.kill()
                    self.process.wait()
                    assert validated_timeout is not None
                    raise exc.TmuxCommandTimeout(self.cmd, validated_timeout) from None
        except BaseException as error:
            try:
                if not isinstance(error, exc.TmuxCommandTimeout):
                    if self.process.poll() is None:
                        self.process.kill()
                    self.process.wait()
            finally:
                # Draining pipes after SIGKILL can hang on an inherited fd.
                for stream in (
                    self.process.stdin,
                    self.process.stdout,
                    self.process.stderr,
                ):
                    if stream is not None:
                        stream.close()
            raise
        else:
            returncode = self.process.returncode
            assert returncode is None or isinstance(returncode, int)
            return stdout, stderr, returncode


def _raw_streams(result: object) -> tuple[bytes, bytes] | None:
    """Return the byte streams when a command result supplies both."""
    stdout = getattr(result, "_raw_stdout", None)
    if not isinstance(stdout, bytes):
        stdout = getattr(result, "raw_stdout", None)
    stderr = getattr(result, "_raw_stderr", None)
    if not isinstance(stderr, bytes):
        stderr = getattr(result, "raw_stderr", None)
    if isinstance(stdout, bytes) and isinstance(stderr, bytes):
        return stdout, stderr
    return None


def session_check_name(session_name: str | None) -> None:
    """Raise exception session name invalid, modeled after tmux function.

    tmux(1) session names may not be empty, or include periods or colons.
    These delimiters are reserved for noting session, window and pane.

    Parameters
    ----------
    session_name : str
        Name of session.

    Raises
    ------
    :exc:`exc.BadSessionName`
        Invalid session name.
    """
    if session_name is None or len(session_name) == 0:
        raise exc.BadSessionName(reason="empty", session_name=session_name)
    if "." in session_name:
        raise exc.BadSessionName(reason="contains periods", session_name=session_name)
    if ":" in session_name:
        raise exc.BadSessionName(reason="contains colons", session_name=session_name)


def get_libtmux_version() -> LooseVersion:
    """Return libtmux version is a PEP386 compliant format.

    Returns
    -------
    distutils.version.LooseVersion
        libtmux version
    """
    from libtmux.__about__ import __version__

    return LooseVersion(__version__)
