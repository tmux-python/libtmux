"""Wire-level tmux argv packing, token escaping, and limit checks."""

from __future__ import annotations

import errno
import math
import typing as t

from libtmux import exc

UNUSABLE_TMUX_ERRNOS: t.Final[frozenset[int]] = frozenset(
    {errno.EACCES, errno.ENOENT, errno.ENOEXEC},
)

# Older selectors cannot represent a single wait longer than about 24 days.
COMMUNICATE_SLICE_SECONDS: t.Final[int] = 86_400


def raise_if_unusable_tmux(error: OSError) -> None:
    """Translate an unavailable executable while preserving its OS diagnostic."""
    if error.errno in UNUSABLE_TMUX_ERRNOS:
        raise exc.TmuxCommandNotFound(str(error)) from error


def validate_timeout(timeout: float | None) -> float | None:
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


# MAX_IMSGSIZE (16384) - IMSG_HEADER_SIZE (16) - sizeof(struct msg_command) (4).
MAX_PACKED_ARGV_BYTES: t.Final[int] = 16_364

# cmd_unpack_argv ceiling in tmux cmd.c.
MAX_PACKED_ARGV_COUNT: t.Final[int] = 1_000

_CLIENT_OPTION_VALUE_CHARS: t.Final[frozenset[str]] = frozenset("cfLST")
_CLIENT_FLAG_CHARS: t.Final[frozenset[str]] = frozenset("28CDdhlNquUvV")


class DirectArgv(t.NamedTuple):
    """Tmux CLI tokens split at the client ``getopt`` boundary.

    Attributes
    ----------
    client_args : tuple[str, ...]
        Leading client flags and values consumed before ``cmd_parse_from_arguments``.
    command_args : tuple[str, ...]
        Remaining subcommand and arguments parsed by ``cmd_parse_from_arguments``.
    """

    client_args: tuple[str, ...]
    command_args: tuple[str, ...]


class ClientOption(t.NamedTuple):
    """Normalized tmux client-level short option.

    Attributes
    ----------
    name : str
        Single-character option flag without leading ``-``.
    value : str or None
        Option value when the flag takes an argument, else ``None``.
    """

    name: str
    value: str | None


def _reject_nul(token: str) -> None:
    if "\x00" in token:
        msg = "tmux command arguments cannot contain NUL"
        raise ValueError(msg)


def _scan_client_prefix(
    raw_args: tuple[str, ...],
) -> tuple[int, tuple[ClientOption, ...]]:
    for token in raw_args:
        _reject_nul(token)
    options: list[ClientOption] = []
    index = 0
    while index < len(raw_args):
        token = raw_args[index]
        if token == "--":
            index += 1
            break
        if len(token) <= 1 or not token.startswith("-"):
            break

        option_start = len(options)
        is_client_option = True
        position = 0
        cluster = token[1:]
        while position < len(cluster):
            option = cluster[position]
            if option in _CLIENT_FLAG_CHARS:
                options.append(ClientOption(option, None))
                position += 1
                continue
            if option in _CLIENT_OPTION_VALUE_CHARS:
                attached = cluster[position + 1 :]
                if attached:
                    value: str | None = attached
                elif index + 1 < len(raw_args):
                    index += 1
                    value = raw_args[index]
                else:
                    value = None
                options.append(ClientOption(option, value))
                break
            is_client_option = False
            del options[option_start:]
            break
        if not is_client_option:
            break
        index += 1
    return index, tuple(options)


def split_direct_argv(args: t.Iterable[object]) -> DirectArgv:
    """Separate leading tmux client flags from the subcommand argv.

    Examples
    --------
    >>> from libtmux._internal.invocation import split_direct_argv
    >>> split_direct_argv(("-L", "work;", "display-message", "text;"))
    DirectArgv(client_args=('-L', 'work;'), command_args=('display-message', 'text;'))
    """
    str_args = tuple(str(arg) for arg in args)
    boundary, _options = _scan_client_prefix(str_args)
    return DirectArgv(
        client_args=str_args[:boundary],
        command_args=str_args[boundary:],
    )


def split_command_chain(
    command_args: tuple[str, ...],
) -> tuple[tuple[str, ...], ...]:
    r"""Describe the command groups in a native tmux argv tail.

    tmux uses a trailing unescaped ``;`` as a command boundary. Keep the
    original argv for execution.

    Examples
    --------
    >>> from libtmux._internal.invocation import split_command_chain
    >>> split_command_chain(("display-message", "-p", "first;", "list-sessions"))
    (('display-message', '-p', 'first'), ('list-sessions',))
    >>> split_command_chain(("display-message", "-p", r"first\;", ";"))
    (('display-message', '-p', 'first;'),)
    """
    commands: list[tuple[str, ...]] = []
    current: list[str] = []
    for token in command_args:
        if token.endswith(r"\;"):
            current.append(type(token)(token[:-2] + ";"))
        elif token.endswith(";"):
            if token != ";":
                current.append(type(token)(token[:-1]))
            if current:
                commands.append(tuple(current))
                current = []
        else:
            current.append(token)
    if current:
        commands.append(tuple(current))
    return tuple(commands)


def parse_client_options(args: t.Iterable[object]) -> tuple[ClientOption, ...]:
    """Parse normalized leading tmux client options.

    Examples
    --------
    >>> from libtmux._internal.invocation import parse_client_options
    >>> parse_client_options(("-uqLwork", "list-sessions"))[-1]
    ClientOption(name='L', value='work')
    """
    str_args = tuple(str(arg) for arg in args)
    _boundary, options = _scan_client_prefix(str_args)
    return options


def escape_command_token(token: str) -> str:
    r"""Escape a structured argument's final ``;`` for the native CLI.

    tmux consumes one backslash before a final semicolon. Add that backslash
    even when the argument already contains literal backslashes.

    Examples
    --------
    >>> from libtmux._internal.invocation import escape_command_token
    >>> escape_command_token("echo hi;")
    'echo hi\\;'
    >>> escape_command_token(r"echo hi\;").count("\\")
    2
    >>> escape_command_token("a;b")
    'a;b'
    """
    _reject_nul(token)
    if token.endswith(";"):
        return type(token)(f"{token[:-1]}\\;")
    return token


def check_packed_argv_limits(command_tokens: tuple[str, ...]) -> int:
    """Return packed size or raise :exc:`~libtmux.exc.TmuxCommandTooLong`."""
    argc = len(command_tokens)
    packed_bytes = sum(
        len(tok.encode("utf-8", errors="surrogateescape")) + 1 for tok in command_tokens
    )
    if argc > MAX_PACKED_ARGV_COUNT or packed_bytes > MAX_PACKED_ARGV_BYTES:
        raise exc.TmuxCommandTooLong(
            packed_bytes=packed_bytes,
            argc=argc,
            max_bytes=MAX_PACKED_ARGV_BYTES,
            max_argc=MAX_PACKED_ARGV_COUNT,
        )
    return packed_bytes


def pack_command_batches(
    commands: t.Iterable[tuple[str, ...]],
) -> list[tuple[str, ...]]:
    """Pack CLI vectors with escaped data tokens into bounded command batches."""
    batches: list[tuple[str, ...]] = []
    batch: list[str] = []
    packed_bytes = 0

    for command in commands:
        tokens = flatten_commands((command,), check_imsg_limits=False)
        size = check_packed_argv_limits(tokens)
        if batch and (
            packed_bytes + 2 + size > MAX_PACKED_ARGV_BYTES
            or len(batch) + 1 + len(tokens) > MAX_PACKED_ARGV_COUNT
        ):
            batches.append(tuple(batch))
            batch = []
            packed_bytes = 0

        if batch:
            batch.append(";")
            packed_bytes += 2
        batch.extend(tokens)
        packed_bytes += size

    if batch:
        batches.append(tuple(batch))
    return batches


def flatten_commands(
    commands: tuple[tuple[str, ...], ...],
    *,
    check_imsg_limits: bool = True,
) -> tuple[str, ...]:
    r"""Flatten structured command tuples into an escaped CLI argv tail.

    Each command's data tokens pass through :func:`escape_command_token`; bare
    ``";"`` tokens are inserted only between distinct commands in *commands*.

    Examples
    --------
    >>> from libtmux._internal.invocation import flatten_commands
    >>> flatten_commands((("send-keys", "a;"), ("list-panes",)))
    ('send-keys', 'a\\;', ';', 'list-panes')
    """
    flat: list[str] = []
    for cmd_index, cmd in enumerate(commands):
        if not cmd:
            msg = "tmux command tuple cannot be empty"
            raise ValueError(msg)
        if cmd_index > 0:
            flat.append(";")
        flat.extend(escape_command_token(token) for token in cmd)
    result = tuple(flat)
    if check_imsg_limits and result:
        check_packed_argv_limits(result)
    return result


def escape_format_literal(value: str) -> str:
    """Escape ``#`` as ``##`` for tmux flags that expand format strings.

    Examples
    --------
    >>> from libtmux._internal.invocation import escape_format_literal
    >>> escape_format_literal("issue-#42")
    'issue-##42'
    """
    _reject_nul(value)
    return value.replace("#", "##")
