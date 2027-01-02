"""Helper methods and mixins for libtmux.

libtmux.common
~~~~~~~~~~~~~~

"""

from __future__ import annotations

import errno
import functools
import logging
import math
import os
import pathlib
import re
import shutil
import subprocess
import sys
import time
import typing as t
import warnings

from . import exc
from ._compat import _UNSET, LooseVersion, _UnsetType
from ._internal.log_context import (
    LOG_OUTPUT_LINE_LIMIT,
    command_extra,
    redact_stdout,
)
from ._internal.types import StrPath
from .formats import Format, _escape_format

CmdArg: t.TypeAlias = StrPath | int

logger = logging.getLogger(__name__)

_UNUSABLE_TMUX_ERRNOS = frozenset({errno.EACCES, errno.ENOENT, errno.ENOEXEC})

# Older selectors cannot represent a single wait longer than about 24 days.
_COMMUNICATE_SLICE_SECONDS = 86_400

#: Minimum version of tmux required to run libtmux
TMUX_MIN_VERSION = "3.3a"

#: Most recent version of tmux supported
TMUX_MAX_VERSION = "3.7"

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
        :exc:`~libtmux.exc.TmuxEnvironmentError`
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
            raise exc.TmuxEnvironmentError(
                "\n".join(cmd.stderr),
                subcommand="set-environment",
            )

    def unset_environment(self, name: str) -> None:
        """Unset environment variable ``$ tmux set-environment -u <name>``.

        Parameters
        ----------
        name : str
            The environment variable name, e.g. 'PATH'.

        Raises
        ------
        :exc:`~libtmux.exc.TmuxEnvironmentError`
            If tmux returns an error.
        """
        args = ["set-environment"]
        if self._add_option:
            args += [self._add_option]
        args += ["-u", "--", name]

        cmd = self.cmd(*args)

        if cmd.stderr:
            raise exc.TmuxEnvironmentError(
                "\n".join(cmd.stderr),
                subcommand="set-environment",
            )

    def remove_environment(self, name: str) -> None:
        """Remove environment variable ``$ tmux set-environment -r <name>``.

        Parameters
        ----------
        name : str
            The environment variable name, e.g. 'PATH'.

        Raises
        ------
        :exc:`~libtmux.exc.TmuxEnvironmentError`
            If tmux returns an error.
        """
        args = ["set-environment"]
        if self._add_option:
            args += [self._add_option]
        args += ["-r", "--", name]

        cmd = self.cmd(*args)

        if cmd.stderr:
            raise exc.TmuxEnvironmentError(
                "\n".join(cmd.stderr),
                subcommand="set-environment",
            )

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


def _encode_subprocess_arg(arg: CmdArg) -> str | bytes:
    """Encode *arg* when Python's filesystem encoding is not UTF-8."""
    if isinstance(arg, _TmuxTextArg):
        return arg.encode("utf-8", "surrogateescape")
    text = str(arg)
    if text.isascii():
        return text
    try:
        return os.fsencode(text)
    except UnicodeEncodeError:
        return text.encode("utf-8", "surrogateescape")


def _tmux_needs_utf8_flag(env: t.Mapping[str, str] | None = None) -> bool:
    """Return True when tmux would clear ``CLIENT_UTF8`` and mangle UTF-8 output."""
    source = os.environ if env is None else env
    if source.get("TMUX"):
        return False
    locale_val = (
        source.get("LC_ALL") or source.get("LC_CTYPE") or source.get("LANG") or ""
    ).upper()
    return "UTF-8" not in locale_val and "UTF8" not in locale_val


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
        stderr = "\n".join(proc.stderr)
        if exc.is_target_not_found_error(stderr):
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
    env : Mapping[str, str], optional
        Environment mapping for the spawned ``tmux`` client process. When
        omitted, inherits the current process environment.
    cwd : str or os.PathLike, optional
        Working directory for the spawned ``tmux`` client process.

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
        cwd: StrPath | None = None,
    ) -> None:
        validated_timeout = _validate_timeout(timeout)
        resolved = tmux_bin or shutil.which("tmux")
        cmd = [resolved or "tmux", *(str(c) for c in args)]

        self.cmd = cmd

        if not resolved:
            msg = "tmux executable not found on PATH"
            raise exc.TmuxCommandNotFound(msg)

        log_extra = command_extra(cmd) if logger.isEnabledFor(logging.DEBUG) else None
        if log_extra is not None:
            logger.debug("tmux command dispatched", extra=log_extra)

        argv: list[str] | list[str | bytes] = cmd
        if sys.getfilesystemencoding() != "utf-8":
            argv = [
                _encode_subprocess_arg(resolved or "tmux"),
                *(_encode_subprocess_arg(c) for c in args),
            ]

        try:
            if env is None and cwd is None:
                self.process = subprocess.Popen(
                    argv,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
            elif cwd is None:
                assert env is not None
                self.process = subprocess.Popen(
                    argv,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    env=dict(env),
                )
            else:
                self.process = subprocess.Popen(
                    argv,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    cwd=cwd,
                    env=dict(env) if env is not None else None,
                )
        except OSError as error:
            _raise_if_unusable_tmux(error)
            raise

        deadline = (
            None if validated_timeout is None else time.monotonic() + validated_timeout
        )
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
                    raise exc.TmuxCommandTimeout(cmd, validated_timeout) from None
            returncode = self.process.returncode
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

        self.returncode = returncode
        self._raw_stdout = stdout
        self._raw_stderr = stderr

        stdout_split = _decode_command_output(stdout).split("\n")
        # remove trailing newlines from stdout
        while stdout_split and stdout_split[-1] == "":
            stdout_split.pop()

        stderr_split = _decode_command_output(stderr).split("\n")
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


class _TmuxVersionUnavailable(Exception):
    """Internal signal: this tmux predates the ``-V`` flag (pre-1.7)."""


def _no_version_flag_fallback() -> str:
    """Return a synthetic version string when tmux lacks ``-V``.

    OpenBSD ships a ``-V``-less base tmux, so assume the maximum supported
    version; any other platform is genuinely too old.
    """
    if sys.platform.startswith("openbsd"):  # openbsd has no tmux -V
        return f"{TMUX_MAX_VERSION}-openbsd"
    msg = (
        f"libtmux supports tmux {TMUX_MIN_VERSION} and greater. This system"
        " does not meet the minimum tmux version requirement."
    )
    raise exc.LibTmuxException(msg)


_TMUX_VERSION_RE: t.Final[re.Pattern[str]] = re.compile(
    r"^(?:next-(0|[1-9]\d*)\.(0|[1-9]\d*)|(0|[1-9]\d*)\.(0|[1-9]\d*)([a-z]?)(?:-rc(\d*))?)$",
)


def _tmux_version_key(version: str) -> tuple[int, int, int, int, int]:
    """Return a sortable key in tmux's release order.

    Orders ``next-X.Y < X.Y-rc < X.Y-rcN < X.Y < X.Ya`` and rejects strings
    tmux never prints.

    Parameters
    ----------
    version : str
        tmux release identifier such as ``"3.2a"``, ``"3.7"``, ``"3.8-rc1"``,
        or ``"next-3.9"``.

    Returns
    -------
    tuple[int, int, int, int, int]
        Sortable tuple ``(major, minor, stage, rc_number, patch_letter)``.

    Raises
    ------
    ValueError
        If *version* does not match tmux's release grammar.

    Examples
    --------
    >>> versions = ["3.7a", "3.7", "3.7-rc2", "3.7-rc", "next-3.7"]
    >>> sorted(versions, key=_tmux_version_key)
    ['next-3.7', '3.7-rc', '3.7-rc2', '3.7', '3.7a']
    """
    match = _TMUX_VERSION_RE.match(version.strip())
    if match is None:
        msg = f"Not a tmux release string: {version!r}"
        raise ValueError(msg)
    if match.group(1) is not None:
        return (int(match.group(1)), int(match.group(2)), 0, 0, 0)
    major = int(match.group(3))
    minor = int(match.group(4))
    patch = match.group(5)
    rc_digits = match.group(6)
    letter = ord(patch) - ord("a") + 1 if patch else 0
    if rc_digits is not None:
        if letter:
            msg = f"Release candidate cannot carry a patch letter: {version!r}"
            raise ValueError(msg)
        return (major, minor, 1, int(rc_digits) if rc_digits else 0, 0)
    return (major, minor, 2, 0, letter)


def _query_version(tmux_bin: str | None = None) -> str:
    """Return the raw ``tmux -V`` version token, letter suffix intact.

    Runs ``tmux -V`` and extracts the version token (e.g. ``"3.7a"``,
    ``"master"``, ``"next-3.8"``). Not memoized -- :func:`get_version` and
    :func:`get_version_str` each cache their own result on top of this query.

    Parameters
    ----------
    tmux_bin : str, optional
        Path to tmux binary. If *None*, uses the system tmux.

    Returns
    -------
    str
        Raw version token from ``tmux -V``.

    Raises
    ------
    _TmuxVersionUnavailable
        tmux predates the ``-V`` flag; callers apply
        :func:`_no_version_flag_fallback`.
    :exc:`~libtmux.exc.VersionTooLow`
        tmux reported another error on ``-V``.
    """
    proc = tmux_cmd("-V", tmux_bin=tmux_bin)
    if proc.stderr:
        if proc.stderr[0] == "tmux: unknown option -- V":
            raise _TmuxVersionUnavailable
        raise exc.VersionTooLow(proc.stderr)

    return proc.stdout[0].split("tmux ")[1]


@functools.cache
def get_version_str(tmux_bin: str | None = None) -> str:
    """Return the tmux version string verbatim, preserving letter suffixes.

    :func:`get_version` normalizes point releases for numeric comparison
    (``"3.7a"`` becomes ``LooseVersion("3.7")``). This helper keeps the raw
    suffix, so callers can distinguish patch releases whose behavior differs
    -- for example the tmux 3.7 break-pane crash, reverted in 3.7a.

    Parameters
    ----------
    tmux_bin : str, optional
        Path to tmux binary. If *None*, uses the system tmux.

    Returns
    -------
    str
        Raw tmux version, e.g. ``"3.7a"``. Git builds return ``"master"``;
        OpenBSD base tmux returns ``"<max>-openbsd"``.

    Examples
    --------
    >>> isinstance(get_version_str(), str)
    True

    Notes
    -----
    Memoized via :func:`functools.cache`, keyed on *tmux_bin*, independently of
    :func:`get_version`. Call ``get_version_str.cache_clear()`` after swapping
    the tmux binary.
    """
    try:
        return _query_version(tmux_bin=tmux_bin)
    except _TmuxVersionUnavailable:
        return _no_version_flag_fallback()


@functools.cache
def get_version(tmux_bin: str | None = None) -> LooseVersion:
    """Return tmux version.

    If tmux is built from git master, the version returned will be the latest
    version appended with -master, e.g. ``2.4-master``.

    If using OpenBSD's base system tmux, the version will have ``-openbsd``
    appended to the latest version, e.g. ``2.4-openbsd``.

    Parameters
    ----------
    tmux_bin : str, optional
        Path to tmux binary. If *None*, uses the system tmux from
        :func:`shutil.which`.

    Returns
    -------
    :class:`distutils.version.LooseVersion`
        tmux version according to *tmux_bin* if provided, otherwise the
        system tmux from :func:`shutil.which`

    Notes
    -----
    Memoized via :func:`functools.cache`, keyed on the *tmux_bin* argument
    (``None`` is a distinct key from any explicit path), independently of
    :func:`get_version_str`. The cache is sticky across ``PATH`` changes and
    on-disk binary swaps when *tmux_bin* is ``None`` or the same path string --
    call ``get_version.cache_clear()`` to invalidate. Tests that monkey-patch
    :class:`tmux_cmd` should call ``cache_clear()`` before asserting
    parsed-version behavior.
    """
    try:
        version = _query_version(tmux_bin=tmux_bin)
    except _TmuxVersionUnavailable:
        # OpenBSD base tmux lacks ``-V``; skip letter-stripping on the synthetic.
        return LooseVersion(_no_version_flag_fallback())

    # Allow latest tmux HEAD
    if version == "master":
        return LooseVersion(f"{TMUX_MAX_VERSION}-master")

    version = re.sub(r"[a-z-]", "", version)

    return LooseVersion(version)


def has_version(version: str, tmux_bin: str | None = None) -> bool:
    """Return True if tmux version installed.

    Parameters
    ----------
    version : str
        version number, e.g. '3.2a'
    tmux_bin : str, optional
        Path to tmux binary. If *None*, uses the system tmux.

    Returns
    -------
    bool
        True if version matches
    """
    return get_version(tmux_bin=tmux_bin) == LooseVersion(version)


def has_gt_version(min_version: str, tmux_bin: str | None = None) -> bool:
    """Return True if tmux version greater than minimum.

    Parameters
    ----------
    min_version : str
        tmux version, e.g. '3.2a'
    tmux_bin : str, optional
        Path to tmux binary. If *None*, uses the system tmux.

    Returns
    -------
    bool
        True if version above min_version
    """
    return get_version(tmux_bin=tmux_bin) > LooseVersion(min_version)


def has_gte_version(min_version: str, tmux_bin: str | None = None) -> bool:
    """Return True if tmux version greater or equal to minimum.

    Parameters
    ----------
    min_version : str
        tmux version, e.g. '3.2a'
    tmux_bin : str, optional
        Path to tmux binary. If *None*, uses the system tmux.

    Returns
    -------
    bool
        True if version above or equal to min_version
    """
    return get_version(tmux_bin=tmux_bin) >= LooseVersion(min_version)


def has_lte_version(max_version: str, tmux_bin: str | None = None) -> bool:
    """Return True if tmux version less or equal to minimum.

    Parameters
    ----------
    max_version : str
        tmux version, e.g. '3.2a'
    tmux_bin : str, optional
        Path to tmux binary. If *None*, uses the system tmux.

    Returns
    -------
    bool
         True if version below or equal to max_version
    """
    return get_version(tmux_bin=tmux_bin) <= LooseVersion(max_version)


def has_lt_version(max_version: str, tmux_bin: str | None = None) -> bool:
    """Return True if tmux version less than minimum.

    Parameters
    ----------
    max_version : str
        tmux version, e.g. '3.2a'
    tmux_bin : str, optional
        Path to tmux binary. If *None*, uses the system tmux.

    Returns
    -------
    bool
        True if version below max_version
    """
    return get_version(tmux_bin=tmux_bin) < LooseVersion(max_version)


def has_minimum_version(raises: bool = True, tmux_bin: str | None = None) -> bool:
    """Return True if tmux meets version requirement. Version >= 3.3a.

    Parameters
    ----------
    raises : bool
        raise exception if below minimum version requirement
    tmux_bin : str, optional
        Path to tmux binary. If *None*, uses the system tmux.

    Returns
    -------
    bool
        True if tmux meets minimum required version.

    Raises
    ------
    libtmux.exc.VersionTooLow
        tmux version below minimum required for libtmux

    Notes
    -----
    .. versionchanged:: 0.49.0
        Minimum version bumped to 3.2a. For older tmux, use libtmux v0.48.x.

    .. versionchanged:: 0.7.0
        No longer returns version, returns True or False

    .. versionchanged:: 0.1.7
        Versions will now remove trailing letters per
        `Issue 55 <https://github.com/tmux-python/tmuxp/issues/55>`_.
    """
    current_version = get_version(tmux_bin=tmux_bin)
    if current_version < LooseVersion(TMUX_MIN_VERSION):
        if raises:
            msg = (
                f"libtmux only supports tmux {TMUX_MIN_VERSION} and greater. This "
                f"system has {current_version} installed. Upgrade your "
                "tmux to use libtmux, or use libtmux v0.48.x for older tmux versions."
            )
            raise exc.VersionTooLow(msg)
        return False
    return True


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
