"""Wrapper for :term:`tmux(1)` server.

libtmux.server
~~~~~~~~~~~~~~

"""

from __future__ import annotations

import inspect
import logging
import os
import pathlib
import re
import secrets
import shutil
import subprocess
import tempfile
import typing as t
import warnings

from libtmux import exc
from libtmux._compat import _UNSET, _UnsetType
from libtmux._internal.dispatch import (
    ReceiptProbe,
    SupportsTmuxEngine,
    connect_or_start_probe,
    exec_server_cmd,
    exec_via_engine,
    extract_receipt_probe,
    make_receipt_probe_args,
    resolve_server_tmux_version,
)
from libtmux._internal.env import (
    TMUX,
    TMUX_TMPDIR,
    check_socket_path_length,
    resolve_ambient_socket_path,
    resolve_socket_path,
    socket_path_from_env,
)
from libtmux._internal.log_context import LOG_OUTPUT_LINE_LIMIT, object_extra
from libtmux._internal.query_list import QueryList
from libtmux._internal.support.capabilities import Daemon, capability_since
from libtmux._internal.types import StrPath
from libtmux.client import Client
from libtmux.common import (
    _format_arg,
    _format_path_arg,
    _format_text,
    _literal,
    _raise_if_command_failed,
    _raise_if_unusable_tmux,
    _resolve_timeout,
    _tmux_version_key,
    _validate_environment,
    _validate_timeout,
    get_version,
    has_gte_version,
    raise_if_stderr,
    tmux_cmd,
)
from libtmux.constants import Forward, OptionScope
from libtmux.formats import Format
from libtmux.hooks import HooksMixin
from libtmux.neo import (
    fetch_objs,
    get_output_format,
    parse_formatted_records,
)
from libtmux.pane import Pane
from libtmux.session import Session
from libtmux.window import Window

from .common import (
    EnvironmentMixin,
    PaneDict,
    SessionDict,
    WindowDict,
    escape_trailing_separator,
    session_check_name,
)
from .options import OptionsMixin

if t.TYPE_CHECKING:
    import types
    from collections.abc import Mapping
    from typing import Self, TypeAlias

    from libtmux.neo import ListCmd, ListExtraArgs, OutputsRaw
    from libtmux.ownership import Scoped

    DashLiteral: TypeAlias = t.Literal["-"]

logger = logging.getLogger(__name__)


# Double quotes protect whitespace and separators. The tmux parser still
# expands variables, tildes and escapes inside them.
_COMMAND_ESCAPES = str.maketrans(
    {"\\": r"\\", '"': r"\"", "$": r"\$", "~": r"\~", "\n": r"\n", "\r": r"\r"}
)


def _quote_command_arg(value: str) -> str:
    """Keep one argument intact when tmux parses a command string."""
    if "\0" in value:
        # tmux would silently send the prefix before the NUL.
        msg = "embedded null byte"
        raise ValueError(msg)
    return '"' + value.translate(_COMMAND_ESCAPES) + '"'


def _guard_repeat(args: tuple[str, ...], condition: str) -> tuple[str, ...] | None:
    """Keep computed counts out of a command file, which sets current_file."""
    for i, arg in enumerate(args):
        if arg in ("--", "-X"):
            break
        if arg == "-N":
            count = args[i + 1]
            if "#" not in count:
                break
            # tmux checks the count before sending keys. A failed check
            # prefixes a nonnumeric character, invalidating the count.
            guarded = "#{?" + condition + ",,x}" + count
            return (*args[: i + 1], guarded, *args[i + 2 :])
    return None


def _is_daemon_not_up_error(stderr_text: str) -> bool:
    """Return True if the error indicates the tmux server is not running."""
    return exc.is_daemon_not_running_error(stderr_text)


def _fetch_or_empty(
    server: Server,
    list_cmd: ListCmd,
    list_extra_args: ListExtraArgs = None,
    # Match `fetch_objs(filter=...)` keyword name — https://docs.astral.sh/ruff/rules/builtin-argument-shadowing/
    filter: str | Format | None = None,  # noqa: A002
) -> OutputsRaw:
    """Wrap :func:`fetch_objs`: treat a not-yet-started server as empty.

    A fresh :class:`~libtmux.Server` can be introspected via
    :attr:`Server.sessions`, :attr:`Server.windows`, etc. before the
    daemon is up. Other tmux errors, such as socket permission
    failures, still propagate.
    """
    try:
        return fetch_objs(
            server=server,
            list_cmd=list_cmd,
            list_extra_args=list_extra_args,
            filter=filter,
        )
    except exc.TmuxCommandTimeout:
        raise
    except exc.LibTmuxException as e:
        if e.args and _is_daemon_not_up_error(str(e.args[0])):
            return []
        raise


def _log_swallowed_list_error(
    server: Server,
    list_cmd: str,
    error: Exception,
) -> None:
    """Record a list failure at the boundary that converts it to empty."""
    stderr = str(error).splitlines()
    logger.error(
        "tmux command failed",
        extra={
            **object_extra(
                list_cmd,
                socket=server.socket_path or server.socket_name,
            ),
            "tmux_stderr": stderr[:LOG_OUTPUT_LINE_LIMIT],
            "tmux_stderr_len": len(stderr),
        },
        stacklevel=2,
    )


def _server_cmd_is_overridden(server: Server) -> bool:
    """Return True if ``server.cmd`` differs from stock :meth:`Server.cmd`."""
    return (
        getattr(type(server), "cmd", None) is not _SERVER_CMD
        or "cmd" in server.__dict__
    )


def _server_cmd_accepts_explicit_timeout(server: Server) -> bool:
    """Return True if ``server.cmd`` declares an explicit ``timeout`` parameter."""
    cmd_attr = getattr(server, "cmd", None)
    if not callable(cmd_attr):
        return False
    try:
        sig = inspect.signature(cmd_attr)
    except (TypeError, ValueError):
        return False
    param = sig.parameters.get("timeout")
    return param is not None and param.kind in {
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
        inspect.Parameter.KEYWORD_ONLY,
    }


def _ensure_server_cmd_supports_timeout(server: Server) -> None:
    """Raise :exc:`NotImplementedError` if custom ``Server.cmd`` omits ``timeout``."""
    if _server_cmd_is_overridden(server) and not _server_cmd_accepts_explicit_timeout(
        server
    ):
        msg = "Custom Server.cmd must accept an explicit timeout keyword argument"
        raise NotImplementedError(msg)


def _should_omit_unbounded_timeout(server: Server) -> bool:
    """Return True if an unbounded call should omit ``timeout=None``."""
    if (
        server._timeout is None
        and _server_cmd_is_overridden(server)
        and not _server_cmd_accepts_explicit_timeout(server)
    ):
        return True
    _ensure_server_cmd_supports_timeout(server)
    return False


_EngineLike = SupportsTmuxEngine
_exec_server_cmd = exec_server_cmd


def _dispatch_scoped_cmd(
    server: Server,
    cmd: str,
    *args: StrPath | int,
    target: str | int | None = None,
    timeout: float | _UnsetType | None = _UNSET,
) -> tmux_cmd:
    """Forward an object-scoped ``cmd`` call to ``server.cmd``."""
    if timeout is _UNSET:
        if server._timeout is not None:
            _ensure_server_cmd_supports_timeout(server)
        return server.cmd(cmd, *args, target=target)
    _validate_timeout(t.cast("float | None", timeout))
    _ensure_server_cmd_supports_timeout(server)
    return server.cmd(cmd, *args, target=target, timeout=timeout)


class Server(
    EnvironmentMixin,
    OptionsMixin,
    HooksMixin,
):
    """:term:`tmux(1)` :term:`Server` [server_manual]_.

    - :attr:`Server.sessions` [:class:`Session`, ...]

      - :attr:`Session.windows` [:class:`Window`, ...]

        - :attr:`Window.panes` [:class:`Pane`, ...]

          - :class:`Pane`

    A :class:`Server` is the handle to one tmux server, named by its socket.
    Creating one starts nothing and contacts nothing;
    :meth:`Server.new_session` starts the server when none is running. Each
    read of :attr:`Server.sessions`, or of any list below it, runs a tmux
    command, so you get the server as it is now and pay a round trip for it.

    Pass ``socket_name`` or ``socket_path`` to choose which server it
    addresses. With neither, it addresses your default tmux server; a
    ``socket_name`` of your own gives a separate server that leaves that one
    alone.

    **What is on here.** Members group by what you reach for them to do.

    **Connecting.** ``config_file`` and ``colors`` pass through to every tmux
    command and ``tmux_bin`` names the binary; the socket and these settings
    read back as :attr:`Server.socket_name`, :attr:`Server.socket_path`,
    :attr:`Server.config_file`, :attr:`Server.colors` and
    :attr:`Server.tmux_bin`. :meth:`Server.from_env` addresses the server this
    process is already running inside. :meth:`Server.is_alive` answers whether
    a server is listening, and :meth:`Server.raise_if_dead` raises when none
    is. :meth:`Server.start_server` starts a server without a session, which
    tmux ends again at once under its default ``exit-empty`` setting.

    **Finding one thing.** :meth:`Server.has_session` takes a session name and
    answers ``True`` or ``False``. For the object itself, look it up in a list
    with :meth:`~libtmux._internal.query_list.QueryList.get`, as in
    ``server.sessions.get(session_id="$1", default=None)``. Without
    ``default``, a miss raises :exc:`~libtmux.exc.ObjectDoesNotExist`.

    **Listing everything.** :attr:`Server.sessions`, :attr:`Server.windows`,
    and :attr:`Server.panes` list everything on the server.
    :attr:`Server.clients` lists the attached terminals as
    :class:`~libtmux.Client` objects, and :attr:`Server.attached_sessions`
    lists the sessions that have a client on them. Each is a
    :class:`~libtmux._internal.query_list.QueryList`.
    :meth:`Server.list_clients` returns tmux's raw lines for the same clients.

    An empty list can mean "nothing there" or "no server". When nothing is
    listening, all five lists read as empty, and :attr:`Server.sessions`,
    :attr:`Server.clients`, and :attr:`Server.attached_sessions` also read as
    empty on any other tmux failure instead of raising.
    :meth:`Server.list_clients` raises :exc:`~libtmux.exc.LibTmuxException`
    instead. Check :meth:`Server.is_alive`, or call
    :meth:`Server.raise_if_dead` to get an exception.

    **Querying things and getting around.**
    :meth:`~libtmux._internal.query_list.QueryList.filter` and
    :meth:`~libtmux._internal.query_list.QueryList.get` select from any of
    those lists by field lookup in Python (see :ref:`querylist-filtering`).
    :meth:`Server.search_sessions`, :meth:`Server.search_windows`, and
    :meth:`Server.search_panes` hand tmux a filter instead, so the rows it
    rejects never become objects (see :ref:`native-filtering`); a malformed
    filter matches nothing and reports no error. To move between levels, go
    down with :attr:`Session.windows` and :attr:`Window.panes`, up with
    :attr:`Pane.window`, :attr:`Pane.session`, and :attr:`Window.session`, and
    to whatever has focus with :attr:`Session.active_window`,
    :attr:`Session.active_pane`, and :attr:`Window.active_pane` (see
    :ref:`traversal`).

    **Changing things.** :meth:`Server.new_session` creates a session.
    :meth:`Server.kill_session` ends one; a bare name that matches no session
    exactly falls back to a prefix match, so pass ``=name`` to match one
    session exactly. :meth:`Server.kill` ends the
    server and every session on it; leaving a ``with`` block leaves the
    server running unless :attr:`Server.kill_on_exit` is set (see
    :ref:`context_managers`). With no socket
    named, that server is your default tmux.

    **Options and hooks.** :meth:`Server.show_option`,
    :meth:`Server.show_options`, :meth:`Server.set_option`, and
    :meth:`Server.unset_option` read and write server options.
    :meth:`Server.show_hook`, :meth:`Server.show_hooks`,
    :meth:`Server.set_hook`, :meth:`Server.set_hooks`,
    :meth:`Server.unset_hook`, and :meth:`Server.run_hook` do the same for
    hooks. Both default to the server scope, through
    :attr:`Server.default_option_scope` and :attr:`Server.default_hook_scope`
    (see :ref:`options-and-hooks`). The server's global environment is
    :meth:`Server.show_environment`, :meth:`Server.getenv`,
    :meth:`Server.set_environment`, :meth:`Server.unset_environment`, and
    :meth:`Server.remove_environment`.

    **Everything else tmux keeps.** Paste buffers are
    :meth:`Server.set_buffer`, :meth:`Server.show_buffer`,
    :meth:`Server.list_buffers`, :meth:`Server.delete_buffer`,
    :meth:`Server.save_buffer`, and :meth:`Server.load_buffer`. Key bindings
    are :meth:`Server.bind_key`, :meth:`Server.unbind_key`, and
    :meth:`Server.list_keys`. :meth:`Server.list_commands` lists the commands
    tmux knows and :meth:`Server.source_file` loads a configuration file.
    :meth:`Server.run_shell` and :meth:`Server.if_shell` run shell commands,
    :meth:`Server.wait_for` waits on, signals, or locks a channel, and
    :meth:`Server.server_access` manages which users may attach. The message
    log is :meth:`Server.show_messages`; :meth:`Server.display_message` shows
    a message, or with ``get_text=True`` returns the expanded text. The prompt
    history is :meth:`Server.show_prompt_history` and
    :meth:`Server.clear_prompt_history`.

    **Things that need a terminal.** These need a terminal or other attached
    client and raise :exc:`~libtmux.exc.LibTmuxException` without one:
    :meth:`Server.attach_session`, :meth:`Server.switch_client`,
    :meth:`Server.detach_client`, :meth:`Server.detach_all_clients`,
    :meth:`Server.lock_client`, :meth:`Server.suspend_client`,
    :meth:`Server.refresh_client`, :meth:`Server.display_menu`,
    :meth:`Server.command_prompt`, and :meth:`Server.confirm_before`.
    :meth:`Server.display_menu` needs a real terminal; a control-mode client
    does not count. :meth:`Server.lock_server` locks every attached client and
    does nothing when there are none. See :ref:`clients`.

    Anything tmux can do that is not listed here goes through
    :meth:`Server.cmd`. It runs any tmux command against this server and
    returns a :class:`~libtmux.common.tmux_cmd` holding ``stdout``,
    ``stderr``, and ``returncode``; a tmux error shows up there instead of
    being raised.

    A tmux socket is a UNIX domain socket, so its path is capped by
    ``sockaddr_un`` -- 107 bytes on Linux, 103 on macOS. An explicit
    *socket_path* is handed to tmux unchanged, so it is measured here and an
    over-long one raises :exc:`~libtmux.exc.SocketPathTooLong` from the
    constructor.

    Naming a server is free. A *socket_name* resolves against ``$TMUX_TMPDIR``
    when tmux runs, so it is measured then rather than now: a named or bare
    :class:`Server` can always be constructed and asked :meth:`is_alive`, and
    the first command that would have to bind the socket is what raises. When
    the depth is not yours to choose -- a pytest ``tmp_path``, a nested
    worktree, a CI checkout under a long workspace prefix -- put the socket
    under :func:`tempfile.mkdtemp` or point ``$TMUX_TMPDIR`` at something
    short.

    **Connecting.** Constructing a :class:`~libtmux.Server` runs no tmux command
    of its own; it records the socket and settings every later call uses.
    :meth:`~libtmux.Server.from_env` reads ``$TMUX`` without a subprocess, raises
    :exc:`~libtmux.exc.NotInsideTmux` when it is unset, and does not check that the
    server is alive. :meth:`~libtmux.Server.is_alive` answers a bool and never
    raises, where :meth:`~libtmux.Server.raise_if_dead` raises
    :exc:`~libtmux.exc.TmuxCommandNotFound`,
    :exc:`~libtmux.exc.TmuxCommandTimeout`, or
    :class:`subprocess.CalledProcessError`.

    - Name a server: :class:`~libtmux.Server`, :meth:`~libtmux.Server.from_env`
    - Is anything listening: :meth:`~libtmux.Server.is_alive`,
      :meth:`~libtmux.Server.raise_if_dead`
    - Start the daemon: :meth:`~libtmux.Server.start_server`

    **Finding one thing.** Each ``from_*_id`` constructor asks tmux for one object
    and raises :exc:`~libtmux.exc.TmuxObjectDoesNotExist` when it is not there.
    ``get`` on a listing returns exactly one match, and raises
    :exc:`~libtmux.exc.ObjectDoesNotExist` for none unless a default is passed,
    and :exc:`~libtmux.exc.MultipleObjectsReturned` for several.
    :meth:`~libtmux.Server.has_session` answers a bool, matches the name exactly
    unless ``exact=False``, and raises :exc:`~libtmux.exc.BadSessionName` for an
    empty name or one holding a period or colon.

    - By ID: :meth:`~libtmux.Session.from_session_id`,
      :meth:`~libtmux.Window.from_window_id`, :meth:`~libtmux.Pane.from_pane_id`
    - One match from a listing:
      :meth:`~libtmux._internal.query_list.QueryList.get`
    - Exists, without returning it: :meth:`~libtmux.Server.has_session`

    **Listing everything.** Each access reads tmux again and returns a
    :class:`~libtmux._internal.query_list.QueryList`, so a list you keep is a
    snapshot. :attr:`~libtmux.Server.sessions` and :attr:`~libtmux.Server.clients`
    answer an empty list when the tmux command fails — except on
    :exc:`~libtmux.exc.TmuxCommandTimeout`, which propagates when a timeout is
    configured — so tell "no sessions" from "tmux unreachable" with
    :meth:`~libtmux.Server.is_alive`. :attr:`~libtmux.Server.windows` and
    :attr:`~libtmux.Server.panes` answer empty only while the daemon is not up and
    raise on other tmux errors. Windows and panes span every session.

    - Listings: :attr:`~libtmux.Server.sessions`, :attr:`~libtmux.Server.windows`,
      :attr:`~libtmux.Server.panes`, :attr:`~libtmux.Server.clients`
    - With a client attached: :attr:`~libtmux.Server.attached_sessions`

    **Filtering.** ``filter`` on a listing runs in Python against the full list.
    The ``search_*`` methods hand tmux a ``-f`` format expression instead, and tmux
    drops rows before any object is built. A malformed expression expands to empty
    and hides every row without an error.

    - In Python: :meth:`~libtmux._internal.query_list.QueryList.filter`
    - In tmux: :meth:`~libtmux.Server.search_sessions`,
      :meth:`~libtmux.Server.search_windows`, :meth:`~libtmux.Server.search_panes`

    **Creating and destroying.** :meth:`~libtmux.Server.new_session` creates a
    detached session and returns it. A name already in use raises
    :exc:`~libtmux.exc.TmuxSessionExists` unless ``kill_session=True``.
    :meth:`~libtmux.Server.kill_session` passes its target to tmux, which matches
    it with ``fnmatch(3)``, so ``asdf`` also kills ``asdfasd``.
    :meth:`~libtmux.Server.kill` stops the server and returns quietly when no
    daemon is running.

    - New session: :meth:`~libtmux.Server.new_session`
    - Kill one session: :meth:`~libtmux.Server.kill_session`
    - Stop the server: :meth:`~libtmux.Server.kill`

    **Clients.** :attr:`~libtmux.Server.clients` returns typed
    :class:`~libtmux.Client` objects and :meth:`~libtmux.Server.list_clients`
    returns tmux's raw lines. Switching and attaching take a session name, which
    raises :exc:`~libtmux.exc.BadSessionName` when it is empty or holds a period
    or colon. Locking the server, and refreshing, suspending or locking a client,
    need an attached client.

    - Listing: :attr:`~libtmux.Server.clients`,
      :meth:`~libtmux.Server.list_clients`
    - Move one: :meth:`~libtmux.Server.switch_client`,
      :meth:`~libtmux.Server.attach_session`
    - Detach: :meth:`~libtmux.Server.detach_client`,
      :meth:`~libtmux.Server.detach_all_clients`
    - Refresh, suspend or lock one: :meth:`~libtmux.Server.refresh_client`,
      :meth:`~libtmux.Server.suspend_client`, :meth:`~libtmux.Server.lock_client`
    - Lock the server: :meth:`~libtmux.Server.lock_server`

    **Options, hooks and environment.** These calls come from mixins and act on
    the server scope by default. The option and hook setters return the object, so
    calls chain, and an unknown or invalid option or hook name raises
    :exc:`~libtmux.exc.OptionError` or one of its subclasses. The environment
    calls act on the server's global environment, and the setters raise
    :exc:`ValueError` when tmux reports an error.

    - Options: :meth:`~libtmux.Server.show_options`,
      :meth:`~libtmux.Server.show_option`, :meth:`~libtmux.Server.set_option`,
      :meth:`~libtmux.Server.unset_option`
    - Hooks: :meth:`~libtmux.Server.show_hooks`,
      :meth:`~libtmux.Server.show_hook`, :meth:`~libtmux.Server.set_hook`,
      :meth:`~libtmux.Server.set_hooks`, :meth:`~libtmux.Server.unset_hook`,
      :meth:`~libtmux.Server.run_hook`
    - Environment: :meth:`~libtmux.Server.show_environment`,
      :meth:`~libtmux.Server.getenv`, :meth:`~libtmux.Server.set_environment`,
      :meth:`~libtmux.Server.unset_environment`,
      :meth:`~libtmux.Server.remove_environment`

    **Buffers and key bindings.** Each wraps the tmux command of the same name and
    raises :exc:`~libtmux.exc.LibTmuxException` when tmux writes to stderr.

    - Buffers: :meth:`~libtmux.Server.list_buffers`,
      :meth:`~libtmux.Server.show_buffer`, :meth:`~libtmux.Server.set_buffer`,
      :meth:`~libtmux.Server.delete_buffer`, :meth:`~libtmux.Server.save_buffer`,
      :meth:`~libtmux.Server.load_buffer`
    - Key bindings: :meth:`~libtmux.Server.list_keys`,
      :meth:`~libtmux.Server.bind_key`, :meth:`~libtmux.Server.unbind_key`

    **Messages, prompts and access.** The command list, the message log, prompt
    history and access control each have their own method.

    - The command list: :meth:`~libtmux.Server.list_commands`
    - The message log: :meth:`~libtmux.Server.show_messages`
    - Show a message or evaluate a format:
      :meth:`~libtmux.Server.display_message`
    - Prompt history: :meth:`~libtmux.Server.show_prompt_history`,
      :meth:`~libtmux.Server.clear_prompt_history`
    - Access control: :meth:`~libtmux.Server.server_access`

    **Things that need a terminal.** Menus and prompts draw on an attached client.
    A menu needs a TTY-backed client, so a control-mode client cannot show one. A
    prompt or a confirmation always runs in the background and needs tmux 3.3 or
    newer; answer it by sending ``send-keys -K -c <client>`` through
    :meth:`~libtmux.Server.cmd`.

    - Display a menu: :meth:`~libtmux.Server.display_menu`
    - Open a command prompt: :meth:`~libtmux.Server.command_prompt`
    - Ask for confirmation: :meth:`~libtmux.Server.confirm_before`

    **Running a command.** Anything tmux can do that has no method here goes
    through :meth:`~libtmux.Server.cmd`, which adds the socket, config file and
    color flags and returns a :class:`~libtmux.common.tmux_cmd` holding the
    return code, stdout and stderr. It does not check them. The shell and sourcing
    helpers do, and raise :exc:`~libtmux.exc.LibTmuxException`.

    - One command: :meth:`~libtmux.Server.cmd`
    - Shell and conditionals: :meth:`~libtmux.Server.run_shell`,
      :meth:`~libtmux.Server.if_shell`, :meth:`~libtmux.Server.wait_for`
    - Configuration: :meth:`~libtmux.Server.source_file`

    Parameters
    ----------
    socket_name : str, optional
    socket_path : str, optional
    config_file : str, optional
    colors : str, optional
    on_init : callable, optional
    socket_name_factory : callable, optional
    tmux_bin : str or pathlib.Path, optional
    kill_on_exit : bool, optional
        Whether leaving a ``with`` block kills the server. Off by default.
        See :attr:`Server.kill_on_exit`.

        .. versionadded:: 0.69
    timeout : float, optional
        Default positive finite timeout in seconds for commands and listings
        run against this server, or ``None`` (the default) to wait
        indefinitely. Interactive TTY calls and unbounded channel waits are
        exempt. See :attr:`Server.timeout`.

        .. versionadded:: 0.70.0

    Examples
    --------
    >>> server
    Server(socket_name=libtmux_test...)

    >>> server.sessions
    [Session($1 ...)]

    >>> server.sessions[0].windows
    [Window(@1 1:..., Session($1 ...))]

    >>> server.sessions[0].active_window
    Window(@1 1:..., Session($1 ...))

    >>> server.sessions[0].active_pane
    Pane(%1 Window(@1 1:..., Session($1 ...)))

    Look one session up in the list. With ``default=None`` a miss gives
    ``None``:

    >>> server.sessions.get(session_id=session.session_id) == session
    True

    >>> server.sessions.get(session_id="$99", default=None) is None
    True

    An empty list does not say whether a server is listening:

    >>> idle = Server(socket_name="no_exist")
    >>> idle.sessions
    []

    >>> idle.is_alive()
    False

    A server can be used as a context manager to scope a block, but unlike
    :class:`~libtmux.Session`, :class:`~libtmux.Window` and
    :class:`~libtmux.Pane`, **leaving the block does not kill it**. A server is
    a handle on a socket, and holding one says nothing about who started the
    daemon behind it — often it is the tmux the reader has been working in all
    day. Ask for teardown when you want it:

    >>> with Server(socket_name="libtmux_doctest_scoped", kill_on_exit=True) as scoped:
    ...     _ = scoped.new_session()
    >>> scoped.is_alive()
    False

    A ``socket_path`` is handed to tmux unchanged, so one that cannot fit in a
    UNIX socket address is refused where it was written:

    >>> from libtmux.server import Server as TmuxServer
    >>> try:
    ...     TmuxServer(socket_path="/tmp/" + "d" * 120 + "/sock")
    ... except exc.SocketPathTooLong as e:
    ...     print(e.length)
    130

    A name resolves against ``$TMUX_TMPDIR``, which tmux re-reads when it runs,
    so its length is only knowable at dispatch. The directory has to exist:
    tmux falls back to ``/tmp`` when it cannot resolve one, and a socket it
    never binds is not worth measuring. The server builds, and one at an
    unbindable address is simply not alive:

    >>> deep = request.getfixturevalue("tmp_path") / ("d" * 120)
    >>> deep.mkdir()

    >>> with monkeypatch.context() as m:
    ...     m.setenv("TMUX_TMPDIR", str(deep))
    ...     named = TmuxServer(socket_name="dev")
    ...     named.is_alive()
    False

    The command that would have had to bind it says so, with the byte count
    tmux would not have given:

    >>> with monkeypatch.context() as m:
    ...     m.setenv("TMUX_TMPDIR", str(deep))
    ...     try:
    ...         named.cmd("list-sessions")
    ...     except exc.SocketPathTooLong as e:
    ...         print(e.socket_name)
    dev

    References
    ----------
    .. [server_manual] `tmux 3.7c manual, Clients and sessions
       <https://libtmux.org/tmux/3.7c/manual/full/#CLIENTS_AND_SESSIONS>`_.

           "The tmux server manages clients, sessions, windows and panes.
           Clients are attached to sessions to interact with them, either when
           they are created with the `new-session
           <https://libtmux.org/tmux/3.7c/manual/new-session/>`_ command,
           or later with the `attach-session
           <https://libtmux.org/tmux/3.7c/manual/attach-session/>`_ command.
           Each session has one or more windows linked
           into it. Windows may be linked to multiple sessions and are made up
           of one or more panes, each of which contains a pseudo terminal."

       `Upstream source
       <https://github.com/tmux/tmux/blob/3.7c/tmux.1#L1048-L1063>`_;
       `OpenBSD tmux(1) manual
       <https://man.openbsd.org/tmux.1#CLIENTS_AND_SESSIONS>`_.
    """

    socket_name: str | None = None
    """Passthrough to ``[-L socket-name]``"""
    socket_path: str | pathlib.Path | None = None
    """Passthrough to ``[-S socket-path]``"""
    config_file: str | None = None
    """Passthrough to ``[-f file]``"""
    colors: int | None = None
    """``256`` or ``88``"""
    child_id_attribute = "session_id"
    """Unique child ID used by :class:`~libtmux.common.TmuxRelationalObject`"""
    formatter_prefix = "server_"
    """Namespace used for :class:`~libtmux.common.TmuxMappingObject`"""

    default_option_scope: OptionScope | None = OptionScope.Server
    """For option management."""
    default_hook_scope: OptionScope | None = OptionScope.Server
    """For hook management."""
    tmux_bin: str | None = None
    """Custom path to tmux binary. Falls back to ``shutil.which("tmux")``."""
    kill_on_exit: bool = False
    """Whether leaving a ``with`` block kills the server.

    Off by default. A :class:`Server` is a handle on a socket, not a
    connection, so the same handle addresses a daemon whether or not this
    process started it — scoping one is not grounds to destroy it.
    """
    _timeout: float | None = None
    _created: bool | None = None
    _creation_probe: ReceiptProbe | None = None
    engine: _EngineLike | None = None

    def __init__(
        self,
        socket_name: str | None = None,
        socket_path: str | pathlib.Path | None = None,
        config_file: str | None = None,
        colors: int | None = None,
        on_init: t.Callable[[Server], None] | None = None,
        socket_name_factory: t.Callable[[], str] | None = None,
        tmux_bin: str | pathlib.Path | None = None,
        kill_on_exit: bool = False,
        *,
        timeout: float | None = None,
        **kwargs: object,
    ) -> None:
        EnvironmentMixin.__init__(self, "-g")
        self._timeout = _validate_timeout(timeout)
        if self._timeout is not None:
            _ensure_server_cmd_supports_timeout(self)
        self.tmux_bin = str(tmux_bin) if tmux_bin is not None else None
        self.kill_on_exit = kill_on_exit
        raw_engine = kwargs.get("engine")
        if raw_engine is not None and not isinstance(raw_engine, _EngineLike):
            msg = "engine must provide a synchronous execute(request) method"
            raise TypeError(msg)
        self.engine = raw_engine
        self._created = None
        self._windows: list[WindowDict] = []
        self._panes: list[PaneDict] = []

        if socket_path is not None:
            # ``socket_path`` is the one socket libtmux passes through
            # unchanged, as ``-S<path>``, so its length is settled here and
            # measuring it now costs the caller nothing it can still change.
            # A name or a bare server resolves against the environment tmux
            # reads at exec, which is not knowable yet -- those are measured in
            # :meth:`_socket_args`.
            if self.engine is None or getattr(self.engine, "endpoint", None) is None:
                check_socket_path_length(socket_path)
            self.socket_path = socket_path
        elif socket_name is not None:
            self.socket_name = socket_name
        elif socket_name_factory is not None:
            self.socket_name = socket_name_factory()
        elif self.engine is None and os.environ.get(TMUX):
            try:
                inherited = socket_path_from_env()
            except exc.NotInsideTmux:
                inherited = None
            if inherited is not None:
                default_sock = resolve_socket_path()
                inherited_path = pathlib.Path(inherited)
                resolved_inherited = (
                    inherited_path.parent.resolve() / inherited_path.name
                    if inherited_path.parent.exists()
                    else inherited_path
                )
                if (
                    inherited_path != default_sock
                    and resolved_inherited != default_sock
                ):
                    warnings.warn(
                        f"Server() is inheriting non-default socket {inherited!r} from "
                        "$TMUX; a future release will connect to the default socket. "
                        "Use Server.from_env() to target the current pane's server, "
                        "or pass socket_name='default' for the default server.",
                        FutureWarning,
                        stacklevel=2,
                    )

        if config_file:
            self.config_file = config_file

        if colors:
            self.colors = colors

        if on_init is not None:
            on_init(self)

    @property
    def created(self) -> bool | None:
        """Whether :meth:`connect_or_start` started a new daemon or reused one."""
        return self._created

    def own(self, *, timeout: float | None = None) -> Scoped[Self]:
        """Accept fenced teardown responsibility for this live tmux server."""
        from libtmux.ownership import Scoped

        return Scoped.adopt(self, timeout=timeout)

    def connect_or_start(self) -> Self:
        """Connect to an existing daemon or start one with ``exit-empty off``."""
        startup = connect_or_start_probe(self)
        self._created = startup.created
        self._creation_probe = (
            ReceiptProbe(
                server_pid=startup.server_pid,
                server_start_time=startup.server_start_time,
                owner_generation=startup.owner_generation,
                socket_path=startup.socket_path,
            )
            if startup.owner_generation is not None
            else None
        )
        return self

    def scoped_connect_or_start(
        self,
        *,
        timeout: float | None = None,
    ) -> Scoped[Self]:
        """Connect to or start this server and return its :class:`Scoped` guard.

        Sets ``owns_teardown=True`` when this call started the daemon and
        ``owns_teardown=False`` when an existing daemon was already listening.
        """
        from libtmux.ownership import Scoped, ScopedIdentity, _capture_identity

        validated_timeout = _validate_timeout(timeout)
        startup = connect_or_start_probe(
            self,
            timeout=_UNSET if validated_timeout is None else validated_timeout,
        )
        self._created = startup.created
        if startup.owner_generation is not None and startup.server_pid > 0:
            identity = ScopedIdentity(
                socket_path=startup.socket_path,
                server_pid=startup.server_pid,
                server_start_time=startup.server_start_time,
                generation_token=startup.owner_generation,
                kind="server",
                object_id=None,
            )
        else:
            identity = _capture_identity(
                self,
                "server",
                None,
                timeout=validated_timeout,
            )
        return Scoped(
            self,
            server=self,
            identity=identity,
            created=startup.created,
            adopted=False,
            owns_teardown=startup.created,
            timeout=validated_timeout,
        )

    @property
    def timeout(self) -> float | None:
        """Default timeout in seconds for commands and listings on this server.

        ``None`` waits indefinitely. Assigning a new value validates that it is
        ``None`` or a positive finite ``int`` or ``float``. Individual
        :meth:`cmd` calls can override this default, including back to ``None``.

        Examples
        --------
        >>> srv = Server(timeout=2.5)
        >>> srv.timeout
        2.5
        >>> srv.timeout = None
        >>> srv.timeout is None
        True

        .. versionadded:: 0.70.0
        """
        return self._timeout

    @timeout.setter
    def timeout(self, value: float | None) -> None:
        validated = _validate_timeout(value)
        if validated is not None:
            _ensure_server_cmd_supports_timeout(self)
        self._timeout = validated

    @classmethod
    def from_env(cls, env: t.Mapping[str, str] | None = None) -> Server:
        """Return the tmux server this process's pane is attached to.

        Reads the socket path out of ``$TMUX``, which tmux exports into every
        pane it spawns as ``"<socket_path>,<server_pid>,<session_id>"``. Only
        the socket path is used: the pid and the session id are frozen at pane
        spawn, and the session id goes stale as soon as the pane's window is
        moved between sessions. Costs no tmux subprocess -- it is a pure read
        of the environment.

        Parameters
        ----------
        env : :class:`typing.Mapping`, optional
            Environment to read. Defaults to :data:`os.environ`, which is what
            a process running inside a pane wants; pass an explicit mapping to
            resolve on behalf of another pane.

        Returns
        -------
        :class:`Server`
            Server bound to the socket named by ``$TMUX``. Not verified to be
            alive -- use :meth:`Server.is_alive` for that.

        Raises
        ------
        :exc:`~libtmux.exc.NotInsideTmux`
            When ``$TMUX`` is unset, empty, or not shaped like tmux's triple.

        Examples
        --------
        >>> from libtmux.server import Server as TmuxServer  # doctest: +HIDE
        >>> socket_path = server.cmd(  # doctest: +HIDE
        ...     "display-message", "-p", "-t", pane.pane_id, "#{socket_path}"
        ... ).stdout[0]
        >>> env = {  # doctest: +HIDE
        ...     "TMUX": f"{socket_path},1,0",
        ...     "TMUX_PANE": pane.pane_id,
        ... }

        >>> TmuxServer.from_env(env)
        Server(socket_path=...)

        >>> TmuxServer.from_env(env).is_alive()
        True

        Outside a pane there is no server to name:

        >>> try:
        ...     TmuxServer.from_env({})
        ... except exc.NotInsideTmux as e:
        ...     print(e)
        Not inside a tmux pane: $TMUX is unset or empty

        .. versionadded:: 0.62
        """
        return cls(socket_path=socket_path_from_env(env))

    def __enter__(self) -> Self:
        """Enter the context, returning self.

        Do not probe the daemon or claim ownership of it. Teardown depends on
        :attr:`Server.kill_on_exit` when the block exits.

        Returns
        -------
        :class:`Server`
            The server instance

        Examples
        --------
        >>> with Server() as scoped:
        ...     _ = scoped.new_session()
        ...     scoped.is_alive()
        True
        """
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        exc_tb: types.TracebackType | None,
    ) -> None:
        """Exit the context, killing the server only if asked to.

        A :class:`Server` is a handle on a socket, not a connection, so the
        same handle addresses a daemon whether or not this process started it.
        Scoping one to a block is therefore not grounds to destroy it, and the
        default socket is usually the tmux the reader has been working in all
        day. Set :attr:`Server.kill_on_exit` when teardown is what you want.

        This is why a server differs from :class:`~libtmux.Session`,
        :class:`~libtmux.Window` and :class:`~libtmux.Pane`, which do tear
        themselves down.

        Parameters
        ----------
        exc_type : type[BaseException] | None
            The type of the exception that was raised
        exc_value : BaseException | None
            The instance of the exception that was raised
        exc_tb : types.TracebackType | None
            The traceback of the exception that was raised

        Examples
        --------
        A server survives the block, even one the block started:

        >>> booted = Server()
        >>> with booted:
        ...     _ = booted.new_session()
        >>> booted.is_alive()
        True
        >>> booted.kill()

        ``kill_on_exit=True`` asks for teardown:

        >>> disposable = Server(kill_on_exit=True)
        >>> with disposable:
        ...     _ = disposable.new_session()
        >>> disposable.is_alive()
        False

        .. versionchanged:: 0.69

           Previously killed any live server on the way out, including one the
           block did not start. Pass ``kill_on_exit=True`` for that.
        """
        if self.kill_on_exit and self.is_alive():
            self.kill()

    def is_alive(self) -> bool:
        """Return True if tmux server alive.

        Every way of failing to reach the server — including exceeding
        :attr:`timeout` (:exc:`~libtmux.exc.TmuxCommandTimeout`) — returns
        ``False`` here without logging an error, so this stays answerable for
        any :class:`Server` that exists. Callers who need to distinguish a
        stopped server from a wedged one use :meth:`raise_if_dead`.

        >>> tmux = Server(socket_name="no_exist")
        >>> assert not tmux.is_alive()

        A socket path too long to bind is one of those ways -- nothing can be
        listening at an address the kernel cannot hold:

        >>> from libtmux.server import Server as TmuxServer
        >>> deep = request.getfixturevalue("tmp_path") / ("d" * 120)
        >>> deep.mkdir()

        >>> with monkeypatch.context() as m:
        ...     m.delenv("TMUX", raising=False)
        ...     m.setenv("TMUX_TMPDIR", str(deep))
        ...     assert not TmuxServer(socket_name="unbindable").is_alive()
        """
        try:
            res = self.cmd("list-sessions")
        except Exception:
            return False
        return res.returncode == 0

    def raise_if_dead(self) -> None:
        """Raise if server not connected.

        Honours :attr:`timeout` when probing ``list-sessions``.

        Raises
        ------
        :exc:`exc.TmuxCommandNotFound`
            When the tmux binary cannot be found or executed.
            When the operating system attempted the launch, its diagnostic is
            available as the exception message and cause.
        :exc:`~libtmux.exc.SocketPathTooLong`
            When the socket this server names cannot fit in a UNIX socket
            address, so no tmux command could ever reach it.
        :exc:`~libtmux.exc.TmuxCommandTimeout`
            When :attr:`timeout` is set and ``list-sessions`` does not finish
            in time.
        :class:`subprocess.CalledProcessError`
            When the tmux server is not running (non-zero exit from
            ``list-sessions``).
        :class:`OSError`
            When the operating system rejects the launch for another reason.

        >>> tmux = Server(socket_name="no_exist")
        >>> try:
        ...     tmux.raise_if_dead()
        ... except Exception as e:
        ...     print(type(e))
        <class 'subprocess.CalledProcessError'>

        .. versionchanged:: 0.70.0
            Honours :attr:`timeout` and raises
            :exc:`~libtmux.exc.TmuxCommandTimeout` when the probe times out.
        """
        resolved = self.tmux_bin or shutil.which("tmux")
        if resolved is None:
            msg = "tmux executable not found on PATH"
            raise exc.TmuxCommandNotFound(msg)

        cmd_args: list[str] = [*self._socket_args(), "list-sessions"]
        if self.config_file:
            cmd_args.insert(0, f"-f{self.config_file}")

        list_cmd = [resolved, *cmd_args]
        try:
            subprocess.check_call(
                list_cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=self._timeout,
            )
        except subprocess.TimeoutExpired:
            assert self._timeout is not None
            raise exc.TmuxCommandTimeout(list_cmd, self._timeout) from None
        except OSError as error:
            _raise_if_unusable_tmux(error)
            raise

    #
    # Command
    #
    def _socket_args(self) -> list[str]:
        """Return this server's ``-S``/``-L`` flags, measuring the socket path.

        Every path that spawns tmux for this server builds its argv from here,
        which is what makes the measurement total: a socket flag cannot reach
        tmux without having been measured on the way.

        A tmux socket is a UNIX domain socket, so its path has to fit in
        :data:`~libtmux._internal.env.SOCKET_PATH_MAX_BYTES`. An explicit
        :attr:`socket_path` is settled the moment it is passed and is measured
        in ``__init__``; measuring it again here is free and keeps this method
        total over every flag it renders.

        A name or a bare server is different, and is measured only here, for
        the same reason ``colors`` is checked at this point: naming a server is
        not using one, so :meth:`is_alive` has to stay answerable for a server
        that cannot be reached. It also reads ``$TMUX_TMPDIR`` at the moment
        the tmux binary would read it, so an environment changed after
        construction is measured as tmux sees it rather than as it once was.

        Returns
        -------
        list[str]
            ``["-S<path>"]``, ``["-L<name>"]``, or ``[]`` for a bare server,
            which leaves tmux to pick the socket itself -- ``$TMUX`` inside a
            pane, and a path under ``$TMUX_TMPDIR`` outside one.

        Raises
        ------
        :exc:`~libtmux.exc.SocketPathTooLong`
            When the socket path -- given, or resolved from ``socket_name`` --
            cannot fit in a UNIX socket address.

        Examples
        --------
        >>> server._socket_args()
        ['-Llibtmux_test...']

        >>> from libtmux.server import Server as TmuxServer
        >>> TmuxServer(socket_path="/tmp/short/sock")._socket_args()
        ['-S/tmp/short/sock']

        A bare server names no socket, and tmux falls back to its own default:

        >>> TmuxServer()._socket_args()
        []

        A path too long to bind is refused here, before tmux is spawned:

        >>> try:
        ...     TmuxServer(socket_path="/tmp/" + "d" * 120 + "/sock")._socket_args()
        ... except exc.SocketPathTooLong as e:
        ...     print(e.length)
        130

        .. versionadded:: 0.66
        """
        tmpdir = os.environ.get(TMUX_TMPDIR) or None

        if self.engine is None or getattr(self.engine, "endpoint", None) is None:
            if self.socket_path:
                check_socket_path_length(self.socket_path)
            elif self.socket_name:
                # ``-L`` sends tmux to ``$TMUX_TMPDIR`` whatever ``$TMUX`` says, so
                # the name resolves against the directory even inside a pane.
                check_socket_path_length(
                    resolve_socket_path(self.socket_name),
                    socket_name=self.socket_name,
                    env_var=TMUX_TMPDIR if tmpdir else None,
                    env_value=tmpdir,
                )
            else:
                # A bare client prefers the pane's own socket and only computes a
                # path under ``$TMUX_TMPDIR`` when there is no pane to inherit.
                inside_pane = bool(os.environ.get(TMUX))
                check_socket_path_length(
                    resolve_ambient_socket_path(),
                    env_var=TMUX_TMPDIR if tmpdir and not inside_pane else None,
                    env_value=None if inside_pane else tmpdir,
                )

        args: list[str] = []
        if self.socket_path:
            args.append(f"-S{self.socket_path}")
        if self.socket_name:
            args.append(f"-L{self.socket_name}")
        return args

    def cmd(
        self,
        cmd: str,
        *args: StrPath | int,
        target: str | int | None = None,
        timeout: float | _UnsetType | None = _UNSET,
    ) -> tmux_cmd:
        """Execute tmux command respective of socket name and file, return output.

        Examples
        --------
        >>> server.cmd('display-message', 'hi')
        <libtmux.common.tmux_cmd object at ...>

        New session:

        >>> server.cmd('new-session', '-d', '-P', '-F#{session_id}').stdout[0]
        '$2'

        >>> session.cmd('new-window', '-P').stdout[0]
        'libtmux...:2.0'

        Output of `tmux -L ... new-window -P -F#{window_id}` to a `Window` object:

        >>> Window.from_window_id(window_id=session.cmd(
        ... 'new-window', '-P', '-F#{window_id}').stdout[0], server=session.server)
        Window(@4 3:..., Session($1 libtmux_...))

        Create a pane from a window:

        >>> window.cmd('split-window', '-P', '-F#{pane_id}').stdout[0]
        '%5'

        Output of `tmux -L ... split-window -P -F#{pane_id}` to a `Pane` object:

        >>> Pane.from_pane_id(pane_id=window.cmd(
        ... 'split-window', '-P', '-F#{pane_id}').stdout[0], server=window.server)
        Pane(%... Window(@... ...:..., Session($1 libtmux_...)))

        Bound a blocking command with a per-call timeout:

        >>> try:
        ...     server.cmd('wait-for', 'unanswered-channel', timeout=0.05)
        ... except exc.TmuxCommandTimeout as err:
        ...     err.timeout
        0.05

        Parameters
        ----------
        target : str, optional
            Optional custom target.
        timeout : float or None, optional
            Positive finite seconds for this command, or ``None`` to wait
            indefinitely. When omitted, inherits :attr:`Server.timeout`.
            Expiry kills and reaps the spawned tmux client and raises
            :exc:`~libtmux.exc.TmuxCommandTimeout`.

        Returns
        -------
        :class:`common.tmux_cmd`

        Raises
        ------
        :exc:`~libtmux.exc.SocketPathTooLong`
            When the socket path -- given, or resolved from ``socket_name`` --
            cannot fit in a UNIX socket address. See :meth:`_socket_args`.
        :exc:`~libtmux.exc.UnknownColorOption`
            When ``colors`` is neither 88 nor 256.
        :exc:`~libtmux.exc.TmuxCommandTimeout`
            When the effective timeout elapses before the client exits.
        TypeError
            When *timeout* is neither ``int``, ``float``, nor ``None``.
        ValueError
            When *timeout* is non-positive, ``NaN``, or infinite.

        Notes
        -----
        Arguments reach tmux unchanged. tmux ends a command at an argument
        whose last character is ``;`` and runs the following arguments as the
        next command, so ``server.cmd("display-message", "-p", "a", ";",
        "display-message", "-p", "b")`` runs two commands. To pass a value
        that ends in ``;`` as data, escape it with
        :func:`~libtmux.common.escape_trailing_separator`. The typed methods
        (:meth:`new_session`, :meth:`Pane.send_keys`, ``set_option`` and
        others) escape the values they receive. Arguments that are tmux
        commands (hook commands, menu item commands, ``command-prompt``
        templates) pass through as given.

        .. versionchanged:: 0.70.0

            Added ``timeout``.

        .. versionchanged:: 0.8

            Renamed from ``.tmux`` to ``.cmd``.
        """
        effective_timeout = _resolve_timeout(timeout, self._timeout)
        if self.engine is not None:
            return exec_via_engine(
                self,
                self.engine,
                cmd,
                *args,
                target=target,
                effective_timeout=effective_timeout,
            )

        svr_args: list[str | int] = [*self._socket_args(), cmd]
        if self.config_file:
            svr_args.insert(0, f"-f{self.config_file}")
        if self.colors:
            if self.colors == 256:
                svr_args.insert(0, "-2")
            elif self.colors == 88:
                svr_args.insert(0, "-8")
            else:
                raise exc.UnknownColorOption

        cmd_args: list[StrPath | int] = (
            ["-t", str(target), *args] if target is not None else [*args]
        )

        return tmux_cmd(
            *svr_args,
            *cmd_args,
            tmux_bin=self.tmux_bin,
            timeout=effective_timeout,
        )

    def _get_daemon(self) -> Daemon:
        """Read the connected server without running display-message hooks."""
        # Expand in the current client's context. list-commands prints one
        # line for send-keys and has no after-list-commands hook.
        probe = self.cmd(
            "-N",
            "run-shell",
            "-C",
            "list-commands -F '#{pid}-#{client_pid}-#{version}' send-keys",
        )
        _raise_if_command_failed(probe, "run-shell")
        if len(probe.stdout) == 1:
            pid, _, rest = probe.stdout[0].partition("-")
            client_pid, _, version = rest.partition("-")
            if pid.isdecimal() and version:
                try:
                    _tmux_version_key(version)
                except ValueError as error:
                    raise exc.VersionTooLow(str(error)) from error
                return Daemon(pid, version, client_pid)
        msg = "tmux did not report a daemon version"
        raise exc.LibTmuxException(msg)

    def _cmd_on_daemon(self, daemon: Daemon, cmd: str, *args: str) -> None:
        """Run the command only inside the branch that checked its destination."""
        identity = f"{daemon.pid}-{daemon.version}"
        condition = "#{==:#{pid}-#{version}," + identity + "}"
        if daemon.client is not None:
            name, pid = daemon.client
            if name is None:
                selected = "#{==:#{client_pid}," + pid + "}"
                condition = "#{&&:" + condition + "," + selected + "}"
        # An alias can replace if-shell with a no-op. Keep both the command
        # and its confirmation in the true branch, never after if-shell.
        words = " ".join(_quote_command_arg(arg) for arg in args)
        # User hooks can print their own lines alongside the confirmation.
        tag = secrets.token_hex(8)
        branch = f"{cmd} {words} ; list-commands -F '{tag}-#{{pid}}-#{{version}}' {cmd}"
        # With signed char, tmux reads a raw 0xff as EOF. The parser
        # decodes the octal escape after reading the input.
        encoded = os.fsencode(branch).replace(b"\xff", rb"\377")
        # Leave room for the header and argv separators in a 16 KiB message.
        # Direct dispatch preserves the caller's tty and current_file format.
        if len(os.fsencode(condition)) + len(encoded) <= 16_000:
            proc = self.cmd("-N", "if-shell", "-F", condition, os.fsdecode(encoded))
        elif cmd == "send-keys" and (guarded := _guard_repeat(args, condition)):
            argv = (escape_trailing_separator(arg) for arg in guarded)
            _raise_if_command_failed(self.cmd("-N", cmd, *argv), cmd)
            return
        else:
            # Escaping can double the size of a valid message. Read the
            # complete command without taking stdin away from tmux.
            with tempfile.NamedTemporaryFile() as source:
                header = f"if-shell -F {_quote_command_arg(condition)} {{ "
                source.write(os.fsencode(header) + encoded + b" }\n")
                source.flush()
                # tmux globs the path from the daemon's working directory.
                path = re.sub(r"([\\*?\[\]])", r"\\\1", os.path.realpath(source.name))
                proc = self.cmd("-N", "source-file", path)
        if (
            proc.returncode
            and proc.stderr == ["repeat count invalid"]
            and daemon.client is not None
            and daemon.client[0] is not None
        ):
            name, pid = daemon.client
            try:
                current = self._require_client(name)
            except exc.LibTmuxException:
                current = None
            if current is None or current[1] != pid:
                msg = f"tmux did not confirm dispatch to client PID {pid}"
                raise exc.TmuxTransportError(msg, subcommand=cmd)
        _raise_if_command_failed(proc, cmd)
        if f"{tag}-{identity}" not in proc.stdout:
            msg = "tmux daemon changed before dispatch or did not confirm the command"
            if daemon.client is not None:
                msg = f"tmux did not confirm dispatch to client PID {daemon.client[1]}"
            raise exc.TmuxTransportError(msg, subcommand=cmd)

    @property
    def attached_sessions(self) -> list[Session]:
        """Return active :class:`Session` instances.

        Examples
        --------
        >>> server.attached_sessions
        []

        Returns
        -------
        list[:class:`Session`]
            Sessions that are attached.
        """
        return self.sessions.filter(session_attached__noeq="1")

    def has_session(self, target_session: str, exact: bool = True) -> bool:
        """Return True if session exists.

        Parameters
        ----------
        target_session : str
            session name
        exact : bool
            match the session name exactly. tmux uses fnmatch by default.
            Internally prepends ``=`` to the session in ``$ tmux has-session``.

        Raises
        ------
        :exc:`exc.BadSessionName`

        Returns
        -------
        bool
        """
        session_check_name(target_session)

        if exact:
            target_session = f"={target_session}"

        proc = self.cmd("has-session", target=target_session)

        return bool(not proc.returncode)

    def has_session_strict(self, target_session: str, exact: bool = True) -> bool:
        """Return True if *target_session* exists; raise on dead or broken sockets.

        Parameters
        ----------
        target_session : str
            Session name to check.
        exact : bool
            Match *target_session* exactly (prepends ``=``).

        Returns
        -------
        bool
            ``True`` when found, ``False`` on a confirmed miss on a live daemon.

        Raises
        ------
        :exc:`~libtmux.exc.BadSessionName`
            When *target_session* is invalid.
        :exc:`~libtmux.exc.TmuxSessionLookupError`
            When the server is unreachable, stopped, or returns an unexpected
            error.
        """
        session_check_name(target_session)
        target = f"={target_session}" if exact else target_session
        try:
            proc = _exec_server_cmd(self, "has-session", target=target)
        except (
            exc.TmuxCommandTimeout,
            exc.TmuxCommandNotFound,
            exc.SocketPathTooLong,
        ):
            raise
        except (exc.LibTmuxException, OSError) as err:
            raise exc.TmuxSessionLookupError(
                str(err), subcommand="has-session"
            ) from err

        if proc.returncode == 0 and not proc.stderr:
            return True
        detail = "\n".join(proc.stderr)
        if (
            exc.is_target_not_found_error(detail)
            or detail.strip() == "no current target"
        ):
            return False
        raise exc.TmuxSessionLookupError(
            detail or f"has-session exited with status {proc.returncode}",
            subcommand="has-session",
        )

    def get_session(self, session_name: str) -> Session:
        """Return the exact session named *session_name* from a live server.

        Raises
        ------
        :exc:`~libtmux.exc.BadSessionName`
            When *session_name* is empty or contains ``.``, ``:``, or NUL.
        :exc:`~libtmux.exc.TmuxObjectDoesNotExist`
            When the server is live and no session has *session_name*.
        :exc:`~libtmux.exc.TmuxSessionLookupError`
            When the server is stopped, unreachable, or broken.
        """
        session_check_name(session_name)
        try:
            rows = fetch_objs(server=self, list_cmd="list-sessions")
        except (
            exc.TmuxCommandTimeout,
            exc.TmuxCommandNotFound,
            exc.SocketPathTooLong,
        ):
            raise
        except (exc.LibTmuxException, OSError) as err:
            raise exc.TmuxSessionLookupError(
                str(err), subcommand="list-sessions"
            ) from err

        matches = [row for row in rows if row.get("session_name") == session_name]
        if not matches:
            raise exc.TmuxObjectDoesNotExist(
                obj_key="session_name",
                obj_id=session_name,
                list_cmd="list-sessions",
                list_extra_args=(),
            )
        if len(matches) > 1:
            raise exc.MultipleObjectsReturned(
                count=len(matches),
                query={"session_name": session_name},
            )
        return Session(server=self, **matches[0])

    def _expand_session_format_if_alive(self, session_name: Format) -> str | None:
        """Expand *session_name* on a live daemon, or return ``None`` if not up."""
        try:
            proc = _exec_server_cmd(
                self, "display-message", "-p", session_name.template
            )
        except (
            exc.TmuxCommandTimeout,
            exc.TmuxCommandNotFound,
            exc.SocketPathTooLong,
        ):
            raise
        except (exc.LibTmuxException, OSError) as err:
            raise exc.TmuxSessionLookupError(
                str(err), subcommand="display-message"
            ) from err

        if proc.stderr or proc.returncode:
            detail = "\n".join(proc.stderr)
            if exc.is_daemon_not_running_error(detail):
                return None
            if detail.strip() == "no current target":
                return ""
            raise exc.TmuxSessionLookupError(
                detail or f"display-message exited with status {proc.returncode}",
                subcommand="display-message",
            )
        return "\n".join(proc.stdout)

    def get_or_create_session(
        self,
        session_name: str | Format,
        *,
        start_directory: StrPath | Format | None = None,
        window_name: str | Format | None = None,
        window_command: str | None = None,
        x: int | DashLiteral | None = None,
        y: int | DashLiteral | None = None,
        environment: Mapping[str, str] | None = None,
        kill_on_exit: bool | None = None,
    ) -> Session:
        """Return an existing exact-match session or create a detached one.

        Sets :attr:`Session.created` to ``True`` when created and ``False``
        when reused. When *kill_on_exit* is ``None`` and an existing session is
        reused, sets :attr:`Session.kill_on_exit` to ``False`` so ``with``
        never destroys a borrowed session. Reconciles concurrent
        ``duplicate session:`` races into clean reuse.
        """
        _validate_environment(environment)
        if isinstance(session_name, str):
            session_check_name(session_name)

        for _attempt in range(3):
            resolved_name: str | None
            if isinstance(session_name, Format):
                resolved_name = self._expand_session_format_if_alive(session_name)
                if resolved_name:
                    session_check_name(resolved_name)
            else:
                resolved_name = session_name

            if resolved_name:
                try:
                    rows = fetch_objs(server=self, list_cmd="list-sessions")
                except (
                    exc.TmuxCommandTimeout,
                    exc.TmuxCommandNotFound,
                    exc.SocketPathTooLong,
                ):
                    raise
                except (exc.LibTmuxException, OSError) as err:
                    if not exc.is_daemon_not_running_error(str(err)):
                        raise exc.TmuxSessionLookupError(
                            str(err), subcommand="list-sessions"
                        ) from err
                    rows = []

                matches = [
                    row for row in rows if row.get("session_name") == resolved_name
                ]
                if len(matches) > 1:
                    raise exc.MultipleObjectsReturned(
                        count=len(matches),
                        query={"session_name": resolved_name},
                    )
                if matches:
                    reused = Session(
                        server=self,
                        kill_on_exit=False if kill_on_exit is None else kill_on_exit,
                        **matches[0],
                    )
                    reused._created = False
                    return reused

            try:
                created = self._create_session_direct(
                    session_name=session_name,
                    attach=False,
                    start_directory=start_directory,
                    window_name=window_name,
                    window_command=window_command,
                    x=x,
                    y=y,
                    environment=environment,
                    kill_on_exit=True if kill_on_exit is None else kill_on_exit,
                )
            except exc.TmuxSessionExists:
                continue
            return created

        target_name = (
            self._expand_session_format_if_alive(session_name)
            if isinstance(session_name, Format)
            else session_name
        )
        if not target_name:
            msg = f"failed to converge on session {session_name!r}"
            raise exc.TmuxSessionLookupError(msg, subcommand="new-session")
        reused = self.get_session(target_name)
        reused._created = False
        reused.kill_on_exit = False if kill_on_exit is None else kill_on_exit
        return reused

    def scoped_session(
        self,
        session_name: str | Format,
        *,
        policy: t.Literal["get_or_create", "create", "reuse"] = "get_or_create",
        kill_session: bool = False,
        start_directory: StrPath | Format | None = None,
        window_name: str | Format | None = None,
        window_command: str | None = None,
        x: int | DashLiteral | None = None,
        y: int | DashLiteral | None = None,
        environment: Mapping[str, str] | None = None,
    ) -> Scoped[Session]:
        """Return a single-use :class:`~libtmux.ownership.Scoped` session guard."""
        from libtmux.ownership import Scoped, _build_created_guard, _capture_identity

        if policy not in {"get_or_create", "create", "reuse"}:
            msg = (
                f"invalid policy {policy!r}; expected 'get_or_create', "
                "'create', or 'reuse'"
            )
            raise ValueError(msg)
        if kill_session and policy != "create":
            msg = "kill_session=True requires policy='create'"
            raise ValueError(msg)

        _validate_environment(environment)

        if policy == "reuse":
            if isinstance(session_name, Format):
                expanded = self._expand_session_format_if_alive(session_name)
                if expanded is None:
                    msg = "tmux server is not running"
                    raise exc.TmuxSessionLookupError(msg, subcommand="list-sessions")
                if not expanded:
                    raise exc.TmuxObjectDoesNotExist(
                        obj_key="session_name",
                        obj_id=str(session_name),
                        list_cmd="list-sessions",
                        list_extra_args=(),
                    )
                target_name = expanded
            else:
                target_name = session_name
            reused = self.get_session(target_name)
            reused._created = False
            reused.kill_on_exit = False
            identity = _capture_identity(
                self,
                "session",
                reused.session_id,
                expected_pid=(
                    int(reused.pid) if reused.pid and reused.pid.isdecimal() else None
                ),
                expected_start_time=(
                    int(reused.start_time)
                    if reused.start_time and reused.start_time.isdecimal()
                    else None
                ),
            )
            return Scoped(
                reused,
                server=self,
                identity=identity,
                created=False,
                adopted=False,
                owns_teardown=False,
            )

        if policy == "create":
            if isinstance(session_name, str):
                session_check_name(session_name)
            if kill_session:
                created = self.new_session(
                    session_name=session_name,
                    kill_session=True,
                    attach=False,
                    start_directory=start_directory,
                    window_name=window_name,
                    window_command=window_command,
                    x=x,
                    y=y,
                    environment=environment,
                )
                created.kill_on_exit = False
            else:
                created = self._create_session_direct(
                    session_name=session_name,
                    attach=False,
                    start_directory=start_directory,
                    window_name=window_name,
                    window_command=window_command,
                    x=x,
                    y=y,
                    environment=environment,
                    kill_on_exit=False,
                )
            return _build_created_guard(created)

        session = self.get_or_create_session(
            session_name,
            start_directory=start_directory,
            window_name=window_name,
            window_command=window_command,
            x=x,
            y=y,
            environment=environment,
            kill_on_exit=False,
        )
        if session.created:
            return _build_created_guard(session)

        identity = _capture_identity(
            self,
            "session",
            session.session_id,
            expected_pid=(
                int(session.pid) if session.pid and session.pid.isdecimal() else None
            ),
            expected_start_time=(
                int(session.start_time)
                if session.start_time and session.start_time.isdecimal()
                else None
            ),
        )
        return Scoped(
            session,
            server=self,
            identity=identity,
            created=False,
            adopted=False,
            owns_teardown=False,
        )

    def kill(self) -> None:
        """Kill tmux server.

        >>> svr = Server(socket_name="testing")
        >>> svr
        Server(socket_name=testing)

        >>> svr.new_session()
        Session(...)

        >>> svr.is_alive()
        True

        >>> svr.kill()

        >>> svr.is_alive()
        False
        """
        proc = self.cmd("kill-server")
        if proc.stderr:
            stderr_text = " ".join(str(line) for line in proc.stderr)
            if _is_daemon_not_up_error(stderr_text):
                return
            raise exc.LibTmuxException(proc.stderr)
        logger.info(
            "server killed",
            extra=object_extra(
                "kill-server",
                socket=self.socket_path or self.socket_name,
            ),
        )

    def _session_target(
        self,
        target_session: str | int,
        exact: bool | None,
    ) -> str | int:
        """Return the tmux target for a session name, honouring ``exact``.

        ``exact=True`` always sends ``=name``; ``exact=False`` sends the bare
        name and keeps tmux's exact, prefix, then ``fnmatch(3)`` resolution.
        ``exact=None`` behaves like ``False`` and warns only when the bare name
        has no exact match but tmux would still resolve it.
        """
        if isinstance(target_session, int) or target_session.startswith(("$", "=")):
            return target_session
        if exact:
            return f"={target_session}"
        if exact is False:
            return target_session
        if self.has_session(target_session, exact=True):
            return f"={target_session}"
        if self.has_session(target_session, exact=False):
            warnings.warn(
                f"session target {target_session!r} matches by prefix or "
                "pattern; a future release matches names exactly. Pass "
                "exact=True to opt in now, or exact=False to keep it.",
                FutureWarning,
                stacklevel=3,
            )
            return target_session
        return f"={target_session}"

    def kill_session(
        self,
        target_session: str | int,
        exact: bool | None = None,
    ) -> Server:
        """Kill tmux session.

        Parameters
        ----------
        target_session : str or int
            Session name or id such as ``$1``.
        exact : bool, optional
            ``True`` matches the name exactly. ``False`` keeps tmux's exact,
            prefix, then ``fnmatch(3)`` match. ``None`` (default) acts like
            ``False``, and warns with :class:`FutureWarning` when only a prefix
            or pattern matches.

        Returns
        -------
        :class:`Server`

        Raises
        ------
        :exc:`exc.BadSessionName`
        """
        proc = self.cmd(
            "kill-session",
            target=self._session_target(target_session, exact),
        )

        raise_if_stderr(proc, "kill-session")

        logger.info(
            "session killed",
            extra=object_extra(
                "kill-session",
                socket=self.socket_path or self.socket_name,
                target=target_session,
            ),
        )

        return self

    def run_shell(
        self,
        command: str | Format,
        *,
        background: bool | None = None,
        delay: str | None = None,
        as_tmux_command: bool | None = None,
        target_pane: str | None = None,
        cwd: StrPath | Format | None = None,
        show_stderr: bool | None = None,
        args: list[str] | None = None,
    ) -> list[str] | None:
        r"""Execute a shell command via ``$ tmux run-shell``.

        Parameters
        ----------
        command : str or Format
            Shell command to execute. tmux expands it as a format either way;
            a :class:`~libtmux.Format` keeps text added to it literal.
        background : bool, optional
            Run in background (``-b`` flag).
        delay : str, optional
            Delay before execution (``-d`` flag).
        as_tmux_command : bool, optional
            Parse argument as a tmux command instead of a shell command
            (``-C`` flag).
        target_pane : str, optional
            Target pane for output (``-t`` flag).
        cwd : str, PathLike or Format, optional
            Start directory for the shell command (``-c`` flag). When
            omitted, tmux uses the target client's current working
            directory. Requires tmux 3.4+; on older tmux a warning is
            emitted and the kwarg is ignored.
            A :class:`~libtmux.Format` is expanded by tmux; a path is used as typed.

            Note: tmux's ``-c`` is a *start directory*, not subprocess
            semantics. If ``chdir(cwd)`` fails, tmux falls back to the
            user's home directory, then to ``/``, rather than raising
            — unlike Python's ``subprocess.Popen(cwd=)`` which errors
            on a failed chdir.

            .. versionadded:: 0.57
        show_stderr : bool, optional
            Combine the command's stderr into the captured output stream
            (``-E`` flag, maps to ``JOB_SHOWSTDERR``). Requires tmux 3.6+;
            on older tmux a warning is emitted and the kwarg is ignored.

            .. versionadded:: 0.57
        args : list of str, optional
            Positional arguments passed after *command*, expanded as
            ``#{1}``, ``#{2}``, … inside it. Requires tmux 3.7+; warns and
            is ignored on older tmux.

        Returns
        -------
        list[str] | None
            Stdout lines, or None when *background* is True.

        Raises
        ------
        :exc:`~libtmux.exc.VersionTooLow`
            On tmux 3.3a and 3.4, for a shell command run without
            *background*, *as_tmux_command* or *target_pane*. Those releases
            send its output to the pane's copy mode instead of returning it.

        Examples
        --------
        >>> server.run_shell('true', background=True) is None
        True
        """
        captures_output = not (background or as_tmux_command or target_pane)
        output_since = capability_since("run-shell-output-in-copy-mode")
        if captures_output and not has_gte_version(
            output_since, tmux_bin=self.tmux_bin
        ):
            # tmux 3.3a and 3.4 send a foreground run-shell's output to the
            # pane's copy mode, not back to the caller.
            msg = f"run_shell output requires tmux {output_since}+"
            raise exc.VersionTooLow(msg)

        tmux_args: tuple[str, ...] = ()

        if background:
            tmux_args += ("-b",)

        if delay is not None:
            tmux_args += ("-d", delay)

        if as_tmux_command:
            tmux_args += ("-C",)

        if target_pane is not None:
            tmux_args += ("-t", target_pane)

        if cwd is not None:
            expands_cwd = has_gte_version(
                capability_since("run-shell-start-directory-format"),
                tmux_bin=self.tmux_bin,
            )
            if isinstance(cwd, Format) and not expands_cwd:
                # Before 3.8, tmux uses run-shell -c as given, without expanding it.
                msg = "cwd=Format(...) requires tmux 3.8+"
                raise exc.LibTmuxException(msg)
            if not has_gte_version(
                capability_since("run-shell-start-directory"), tmux_bin=self.tmux_bin
            ):
                warnings.warn(
                    "cwd requires tmux 3.4+, ignoring",
                    stacklevel=2,
                )
            elif expands_cwd:
                # From 3.8, tmux expands run-shell -c as a format.
                start = cwd.template if isinstance(cwd, Format) else _literal(str(cwd))
                tmux_args += ("-c", start)
            else:
                tmux_args += ("-c", str(cwd))

        if show_stderr:
            if has_gte_version(
                capability_since("run-shell-show-stderr"), tmux_bin=self.tmux_bin
            ):
                tmux_args += ("-E",)
            else:
                warnings.warn(
                    "show_stderr requires tmux 3.6+, ignoring",
                    stacklevel=2,
                )

        tmux_args += ("--", _format_text(command))

        if args:
            if has_gte_version(
                capability_since("run-shell-args"), tmux_bin=self.tmux_bin
            ):
                tmux_args += tuple(args)
            else:
                warnings.warn(
                    "args requires tmux 3.7+, ignoring",
                    stacklevel=2,
                )

        proc = self.cmd("run-shell", *tmux_args)

        raise_if_stderr(proc, "run-shell")

        if background:
            return None
        return proc.stdout

    def wait_for(
        self,
        channel: str,
        *,
        lock: bool | None = None,
        unlock: bool | None = None,
        set_flag: bool | None = None,
        timeout: float | None = None,
    ) -> None:
        """Wait for, signal, or lock a channel via ``$ tmux wait-for``.

        Ordinary channel waits and ``lock=True`` calls wait indefinitely by
        default even when :attr:`Server.timeout` is set, so a server-wide
        command timeout does not cut short a rendezvous or abandon a queued
        lock request. Immediate ``set_flag=True`` and ``unlock=True`` calls
        inherit :attr:`Server.timeout` so a wedged server cannot stall them.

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
        timeout : float, optional
            Positive finite seconds for an ordinary signal wait, or ``None``
            (the default) to wait indefinitely. Cannot be combined with
            *lock*, *unlock*, or *set_flag*.

        Raises
        ------
        :exc:`~libtmux.exc.TmuxCommandTimeout`
            When *timeout* elapses on an ordinary wait, or :attr:`Server.timeout`
            elapses on a ``set_flag`` or ``unlock`` call.
        TypeError
            When *timeout* is neither ``int``, ``float``, nor ``None``.
        ValueError
            When *timeout* is non-positive, ``NaN``, infinite, or combined with
            *lock*, *unlock*, or *set_flag*.
        NotImplementedError
            When a custom :meth:`Server.cmd` lacks an explicit ``timeout``
            keyword parameter.

        Examples
        --------
        >>> server.new_session(session_name='wait_test')
        Session(...)
        >>> server.wait_for('test_channel', set_flag=True)
        >>> server.wait_for('test_channel', timeout=0.5)

        >>> try:
        ...     server.wait_for('unanswered_channel', timeout=0.05)
        ... except exc.TmuxCommandTimeout as err:
        ...     err.timeout
        0.05

        Notes
        -----
        .. versionchanged:: 0.70.0

            Added ``timeout``.
        """
        tmux_args: tuple[str, ...] = ()

        if lock:
            tmux_args += ("-L",)

        if unlock:
            tmux_args += ("-U",)

        if set_flag:
            tmux_args += ("-S",)

        tmux_args += (channel,)

        if timeout is not None:
            _validate_timeout(timeout)
            if lock or unlock or set_flag:
                msg = "timeout bounds only an ordinary signal wait"
                raise ValueError(msg)
            _ensure_server_cmd_supports_timeout(self)
            proc = self.cmd("wait-for", *tmux_args, timeout=timeout)
        elif (set_flag or unlock) and not lock:
            if self._timeout is not None:
                _ensure_server_cmd_supports_timeout(self)
            proc = self.cmd("wait-for", *tmux_args)
        elif _should_omit_unbounded_timeout(self):
            proc = self.cmd("wait-for", *tmux_args)
        else:
            proc = self.cmd("wait-for", *tmux_args, timeout=None)

        raise_if_stderr(proc, "wait-for")

    def bind_key(
        self,
        key: str,
        command: str | Forward,
        *,
        key_table: str | None = None,
        note: str | None = None,
        repeat: bool | None = None,
    ) -> None:
        """Bind a key to a command via ``$ tmux bind-key``.

        Parameters
        ----------
        key : str
            Key to bind (e.g. ``C-a``, ``F12``, ``M-x``).
        command : str or Forward
            A tmux command string, or :class:`~libtmux.constants.Forward`
            to pass on the triggering key or mouse event. ``Forward.Mouse``
            leaves the server's mouse setting and keyboard focus alone.
        key_table : str, optional
            Key table to bind in (``-T`` flag). Defaults to ``prefix``.
        note : str, optional
            Note for the binding (``-N`` flag).
        repeat : bool, optional
            Allow the key to repeat (``-r`` flag).

        Examples
        --------
        >>> server.bind_key('F12', 'display-message test', key_table='root')
        >>> server.unbind_key('F12', key_table='root')
        >>> from libtmux.constants import Forward
        >>> server.bind_key("g", Forward.Key, key_table="root")
        >>> server.unbind_key("g", key_table="root")
        """
        tmux_args: tuple[str, ...] = ()

        if repeat:
            tmux_args += ("-r",)

        if note is not None:
            tmux_args += ("-N", note)

        if key_table is not None:
            tmux_args += ("-T", key_table)

        tmux_args += (key, command.value if isinstance(command, Forward) else command)

        proc = self.cmd("bind-key", *tmux_args)

        raise_if_stderr(proc, "bind-key")

    def unbind_key(
        self,
        key: str | None = None,
        *,
        key_table: str | None = None,
        all_keys: bool | None = None,
        quiet: bool | None = None,
    ) -> None:
        """Unbind a key via ``$ tmux unbind-key``.

        Parameters
        ----------
        key : str, optional
            Key to unbind. Required unless *all_keys* is True.
        key_table : str, optional
            Key table (``-T`` flag). Defaults to ``prefix``.
        all_keys : bool, optional
            Unbind all keys (``-a`` flag).
        quiet : bool, optional
            Suppress errors for missing bindings (``-q`` flag).

        Examples
        --------
        >>> server.bind_key('F11', 'display-message test', key_table='root')
        >>> server.unbind_key('F11', key_table='root')
        """
        tmux_args: tuple[str, ...] = ()

        if all_keys:
            tmux_args += ("-a",)

        if quiet:
            tmux_args += ("-q",)

        if key_table is not None:
            tmux_args += ("-T", key_table)

        if key is not None:
            tmux_args += (key,)

        proc = self.cmd("unbind-key", *tmux_args)

        raise_if_stderr(proc, "unbind-key")

    def list_keys(
        self,
        *,
        key_table: str | None = None,
        format_: str | None = None,
    ) -> list[str]:
        """List key bindings via ``$ tmux list-keys``.

        Parameters
        ----------
        key_table : str, optional
            Filter by key table (``-T`` flag).
        format_ : str, optional
            Custom output format applied to each line (``-F`` flag).
            Requires tmux 3.7+; warns and is ignored on older tmux.

        Returns
        -------
        list[str]
            Key binding lines.

        Examples
        --------
        >>> result = server.list_keys()
        >>> isinstance(result, list)
        True
        """
        tmux_args: tuple[str, ...] = ()

        if key_table is not None:
            tmux_args += ("-T", key_table)

        if format_ is not None:
            if has_gte_version(
                capability_since("list-keys-format"), tmux_bin=self.tmux_bin
            ):
                tmux_args += ("-F", format_)
            else:
                warnings.warn(
                    "format requires tmux 3.7+, ignoring",
                    stacklevel=2,
                )

        proc = self.cmd("list-keys", *tmux_args)

        raise_if_stderr(proc, "list-keys")

        return proc.stdout

    def list_commands(self, *, command_name: str | None = None) -> list[str]:
        """List tmux commands via ``$ tmux list-commands``.

        Parameters
        ----------
        command_name : str, optional
            Filter to a specific command.

        Returns
        -------
        list[str]
            Command listing lines.

        Examples
        --------
        >>> result = server.list_commands(command_name='send-keys')
        >>> len(result) >= 1
        True
        """
        tmux_args: tuple[str, ...] = ()

        if command_name is not None:
            tmux_args += (command_name,)

        proc = self.cmd("list-commands", *tmux_args)

        raise_if_stderr(proc, "list-commands")

        return proc.stdout

    def lock_server(self) -> None:
        """Lock the tmux server via ``$ tmux lock-server``.

        Locks every attached client; with none attached it does nothing.

        >>> with control_mode() as ctl:
        ...     server.lock_server()
        """
        proc = self.cmd("lock-server")

        raise_if_stderr(proc, "lock-server")

    def server_access(
        self,
        *,
        allow: str | None = None,
        deny: str | None = None,
        list_access: bool | None = None,
        read_only: bool | None = None,
        write: bool | None = None,
    ) -> list[str] | None:
        """Manage server access control via ``$ tmux server-access``.

        Parameters
        ----------
        allow : str, optional
            Allow a user (``-a`` flag).
        deny : str, optional
            Deny a user (``-d`` flag).
        list_access : bool, optional
            List access rules (``-l`` flag).
        read_only : bool, optional
            Force the user to attach read-only (``-r`` flag). Implies
            allow if the user is not already in the ACL. Mutually
            exclusive with *write* — tmux rejects ``-r -w``.
        write : bool, optional
            Allow the user to attach read-write (``-w`` flag). Implies
            allow if the user is not already in the ACL. Mutually
            exclusive with *read_only*.

        Returns
        -------
        list[str] | None
            Access list when *list_access* is True, None otherwise.

        Examples
        --------
        >>> isinstance(server.server_access(list_access=True), list)
        True
        """
        if read_only and write:
            msg = "read_only and write are mutually exclusive (tmux rejects -r -w)"
            raise ValueError(msg)

        tmux_args: tuple[str, ...] = ()

        if allow is not None:
            tmux_args += ("-a", allow)

        if deny is not None:
            tmux_args += ("-d", deny)

        if list_access:
            tmux_args += ("-l",)

        if read_only:
            tmux_args += ("-r",)

        if write:
            tmux_args += ("-w",)

        proc = self.cmd("server-access", *tmux_args)

        raise_if_stderr(proc, "server-access")

        if list_access:
            return proc.stdout
        return None

    def _require_client(
        self, target: str | None, *, pid: str | None = None
    ) -> tuple[str | None, str]:
        """Keep the current client implicit unless the caller requested a name."""
        tag = secrets.token_hex(8)
        if target is not None:
            # display-message and send-keys share tmux's native -c lookup.
            # list-clients can hide a suspended client that -c still selects.
            sessions = self.cmd("-N", "list-sessions", "-F", tag + "\t#{session_name}")
            _raise_if_command_failed(sessions, "list-sessions")
            session_names = {
                fields[1]
                for row in sessions.stdout
                if len(fields := row.split("\t", 1)) == 2 and fields[0] == tag
            }
            client_name = target.removesuffix(":")
            context_targets = [client_name]
            if client_name.startswith("/dev/"):
                context_targets.insert(0, client_name.removeprefix("/dev/"))
            elif client_name.startswith(("pts/", "tty")):
                context_targets.insert(0, "/dev/" + client_name)
            context_target = next(
                (name for name in context_targets if name not in session_names), None
            )
            if context_target is None:
                msg = f"client target {target!r} conflicts with a session name"
                raise exc.LibTmuxException(msg, subcommand="send-keys")
            selected = self.cmd(
                "-N",
                "display-message",
                "-p",
                "-c",
                target,
                # Targeting the same client keeps its formats in that
                # client's session instead of the command client's session.
                # The colon makes tmux parse a session target, so an exact
                # window name cannot shadow the client name.
                "-t",
                context_target + ":",
                "-F",
                tag + "\t#{client_pid}",
            )
            _raise_if_command_failed(selected, "display-message")
            for row in selected.stdout:
                fields = row.split("\t", 1)
                if len(fields) == 2 and fields[0] == tag and fields[1].isdecimal():
                    return target, fields[1]
            msg = f"no attached tmux client {target!r}"
            raise exc.LibTmuxException(msg, subcommand="send-keys")

        # An after-list-clients hook may print arbitrary text.
        clients = self.cmd(
            "-N",
            "list-clients",
            "-F",
            tag + "\t#{client_pid}",
        )
        _raise_if_command_failed(clients, "list-clients")
        for row in clients.stdout:
            fields = row.split("\t", 1)
            if len(fields) != 2 or fields[0] != tag:
                continue
            _, client_pid = fields
            if not client_pid.isdecimal() or (pid is not None and client_pid != pid):
                continue
            return None, client_pid
        msg = "no attached tmux client"
        raise exc.LibTmuxException(msg, subcommand="send-keys")

    def refresh_client(
        self,
        *,
        target_client: str | None = None,
        request_clipboard: bool = False,
    ) -> None:
        """Refresh a client's display via ``$ tmux refresh-client``.

        Requires an attached client.

        Parameters
        ----------
        target_client : str, optional
            Target client (``-t`` flag).
        request_clipboard : bool, optional
            Request the terminal clipboard with ``-l`` on tmux 3.7+.
            On older versions this option warns and is ignored. To request
            the clipboard of a specific terminal on tmux 3.6a or later,
            use :meth:`~libtmux.Client.request_clipboard`.

        Examples
        --------
        >>> with control_mode() as ctl:
        ...     server.refresh_client()
        """
        tmux_args: tuple[str, ...] = ()

        if target_client is not None:
            tmux_args += ("-t", target_client)

        if request_clipboard:
            if has_gte_version("3.7", tmux_bin=self.tmux_bin):
                tmux_args += ("-l",)
            else:
                warnings.warn(
                    "request_clipboard requires tmux 3.7+, ignoring",
                    stacklevel=2,
                )

        proc = self.cmd("refresh-client", *tmux_args)

        raise_if_stderr(proc, "refresh-client")

    def suspend_client(self, *, target_client: str | None = None) -> None:
        """Suspend a client via ``$ tmux suspend-client``.

        Requires an attached client.

        Parameters
        ----------
        target_client : str, optional
            Target client (``-t`` flag).

        Examples
        --------
        >>> with control_mode() as ctl:
        ...     server.suspend_client()
        """
        tmux_args: tuple[str, ...] = ()

        if target_client is not None:
            tmux_args += ("-t", target_client)

        proc = self.cmd("suspend-client", *tmux_args)

        raise_if_stderr(proc, "suspend-client")

    def lock_client(self, *, target_client: str | None = None) -> None:
        """Lock a client via ``$ tmux lock-client``.

        Requires an attached client.

        Parameters
        ----------
        target_client : str, optional
            Target client (``-t`` flag).

        Examples
        --------
        >>> with control_mode() as ctl:
        ...     server.lock_client()
        """
        tmux_args: tuple[str, ...] = ()

        if target_client is not None:
            tmux_args += ("-t", target_client)

        proc = self.cmd("lock-client", *tmux_args)

        raise_if_stderr(proc, "lock-client")

    def detach_client(
        self,
        *,
        target_client: str | None = None,
        shell_command: str | None = None,
    ) -> None:
        """Detach a specific client via ``$ tmux detach-client``.

        Maps to ``$ tmux detach-client [-t <target_client>]``. tmux
        resolves ``-t`` over the global client list (see
        ``cmd-find.c``); the named client may be attached to any
        session, so this method lives on :class:`Server` rather than
        :class:`Session`.

        Parameters
        ----------
        target_client : str, optional
            Client name (``-t`` flag). When omitted, tmux falls back to
            the most-recently-active client.
        shell_command : str, optional
            Run a shell command on the detached client after detach
            (``-E`` flag).

        See Also
        --------
        :meth:`Session.detach_client` : detach every client attached to
            a session (``-s`` flag).
        :meth:`detach_all_clients` : detach every client on the server
            (``-a`` flag).

        .. versionadded:: 0.56

        Examples
        --------
        >>> with control_mode() as ctl:
        ...     server.detach_client(target_client=ctl.client_name)
        """
        tmux_args: tuple[str, ...] = ()

        if shell_command is not None:
            tmux_args += ("-E", shell_command)

        if target_client is not None:
            tmux_args += ("-t", target_client)

        proc = self.cmd("detach-client", *tmux_args)

        raise_if_stderr(proc, "detach-client")

    def detach_all_clients(
        self,
        *,
        keep_client: str | None = None,
        shell_command: str | None = None,
    ) -> None:
        """Detach every client on this server via ``$ tmux detach-client -a``.

        tmux's ``-a`` always preserves one client; when *keep_client* is
        omitted, the most-recently-active client survives.

        Parameters
        ----------
        keep_client : str, optional
            Client to preserve (``-t`` flag). All other clients on the
            server, regardless of which session they are attached to,
            are detached.
        shell_command : str, optional
            Run a shell command on the detached client(s) after detach
            (``-E`` flag).

        See Also
        --------
        :meth:`Session.detach_client` : detach every client attached to
            a session (``-s`` flag).
        :meth:`detach_client` : detach a single named client (``-t``
            flag).

        .. versionadded:: 0.56

        Examples
        --------
        >>> with control_mode() as ctl:
        ...     server.detach_all_clients(keep_client=ctl.client_name)
        """
        tmux_args: tuple[str, ...] = ("-a",)

        if shell_command is not None:
            tmux_args += ("-E", shell_command)

        if keep_client is not None:
            tmux_args += ("-t", keep_client)

        proc = self.cmd("detach-client", *tmux_args)

        raise_if_stderr(proc, "detach-client")

    def confirm_before(
        self,
        command: str,
        *,
        prompt: str | None = None,
        confirm_key: str | None = None,
        default_yes: bool | None = None,
        target_client: str | None = None,
    ) -> None:
        """Run a command after confirmation via ``$ tmux confirm-before``.

        Always uses ``-b`` (background) to avoid blocking the command queue.
        Use ``send-keys -K -c <client>`` to provide the confirmation key.

        Parameters
        ----------
        command : str
            Tmux command to run after confirmation.
        prompt : str, optional
            Custom prompt text (``-p`` flag).
        confirm_key : str, optional
            Key to accept as confirmation (``-c`` flag). Default is ``y``.
            Requires tmux 3.4+.
        default_yes : bool, optional
            Make Enter default to yes (``-y`` flag). Requires tmux 3.4+.
        target_client : str, optional
            Target client (``-t`` flag).

        Examples
        --------
        Interactive confirmation requires tmux 3.4+; the wrapper itself
        works on 3.3+ but the ``send-keys -K -c <client>`` round-trip
        used here is unreliable on 3.3a:

        >>> from libtmux.common import has_gte_version
        >>> if has_gte_version("3.4"):
        ...     with control_mode() as ctl:
        ...         server.confirm_before(
        ...             'set -g @cf_test yes',
        ...             target_client=ctl.client_name,
        ...         )
        ...         _ = server.cmd('send-keys', '-K', '-c', ctl.client_name, 'y')
        ...         result = server.cmd('show-options', '-gv', '@cf_test').stdout[0]
        ... else:
        ...     result = 'yes'
        >>> result
        'yes'
        """
        tmux_args: tuple[str, ...] = ("-b",)

        if prompt is not None:
            tmux_args += ("-p", prompt)

        if confirm_key is not None:
            if has_gte_version("3.4", tmux_bin=self.tmux_bin):
                tmux_args += ("-c", confirm_key)
            else:
                warnings.warn(
                    "confirm_key requires tmux 3.4+, ignoring",
                    stacklevel=2,
                )

        if default_yes:
            if has_gte_version("3.4", tmux_bin=self.tmux_bin):
                tmux_args += ("-y",)
            else:
                warnings.warn(
                    "default_yes requires tmux 3.4+, ignoring",
                    stacklevel=2,
                )

        if target_client is not None:
            tmux_args += ("-t", target_client)

        tmux_args += (command,)

        proc = self.cmd("confirm-before", *tmux_args)

        raise_if_stderr(proc, "confirm-before")

    def command_prompt(
        self,
        template: str,
        *,
        prompt: str | None = None,
        inputs: str | None = None,
        target_client: str | None = None,
        one_key: bool | None = None,
        key_only: bool | None = None,
        on_input_change: bool | None = None,
        numeric: bool | None = None,
        prompt_type: t.Literal["command", "search", "target", "window-target"]
        | None = None,
        expand_formats: bool | None = None,
        literal: bool | None = None,
        bspace_exit: bool | None = None,
        no_freeze: bool | None = None,
        expand_format: bool | None = None,
    ) -> None:
        """Open a command prompt via ``$ tmux command-prompt``.

        Always uses ``-b`` (background) to avoid blocking the command queue.
        Use ``send-keys -K -c <client>`` to type into the prompt and submit.

        Parameters
        ----------
        template : str
            Tmux command template. Use ``%1``, ``%2`` for prompt values.
        prompt : str, optional
            Custom prompt text (``-p`` flag). Commas separate multiple prompts.
        inputs : str, optional
            Pre-fill prompt input (``-I`` flag). Commas separate multiple.
        target_client : str, optional
            Target client (``-t`` flag).
        one_key : bool, optional
            Accept only one key press (``-1`` flag).
        key_only : bool, optional
            Only accept key presses, not text (``-k`` flag).
        on_input_change : bool, optional
            Run template on each keystroke (``-i`` flag).
        numeric : bool, optional
            Accept only numeric input (``-N`` flag).
        prompt_type : str, optional
            Prompt type (``-T`` flag).
        expand_formats : bool, optional
            Pass the template through ``args_make_commands_prepare``
            (``-F`` flag) so format strings expand.
        literal : bool, optional
            Disable splitting *prompt* on commas — treat it as a single
            prompt (``-l`` flag). Requires tmux 3.6+.
        bspace_exit : bool, optional
            Close the prompt when the user empties it with backspace
            (``-e`` flag, ``PROMPT_BSPACE_EXIT``). Requires tmux 3.7+ (upstream master).
        no_freeze : bool, optional
            Do not freeze panes while the prompt is open (``-C`` flag,
            ``PROMPT_NOFREEZE``), matching ``display-message -C``. Requires
            tmux 3.7+; warns and is ignored on older tmux.

        Examples
        --------
        Interactive prompts require tmux 3.4+; the wrapper itself works
        on 3.3+ but the ``send-keys -K -c <client>`` round-trip used
        here is unreliable on 3.3a:

        >>> from libtmux.common import has_gte_version
        >>> if has_gte_version("3.4"):
        ...     with control_mode() as ctl:
        ...         server.command_prompt(
        ...             "set -g @cp_test '%1'",
        ...             target_client=ctl.client_name,
        ...         )
        ...         for key in ['h', 'i', 'Enter']:
        ...             _ = server.cmd('send-keys', '-K', '-c', ctl.client_name, key)
        ...         result = server.cmd('show-options', '-gv', '@cp_test').stdout[0]
        ... else:
        ...     result = 'hi'
        >>> result
        'hi'
        """
        tmux_args: tuple[str, ...] = ("-b",)

        if one_key:
            tmux_args += ("-1",)

        if key_only:
            tmux_args += ("-k",)

        if on_input_change:
            tmux_args += ("-i",)

        if numeric:
            tmux_args += ("-N",)

        if expand_format is not None:
            warnings.warn(
                "expand_format is deprecated in favor of expand_formats",
                category=DeprecationWarning,
                stacklevel=2,
            )
            if expand_formats is None:
                expand_formats = expand_format
        if expand_formats:
            tmux_args += ("-F",)

        if literal:
            if has_gte_version("3.6", tmux_bin=self.tmux_bin):
                tmux_args += ("-l",)
            else:
                warnings.warn(
                    "literal requires tmux 3.6+, ignoring",
                    stacklevel=2,
                )

        if bspace_exit:
            if has_gte_version("3.7", tmux_bin=self.tmux_bin):
                tmux_args += ("-e",)
            else:
                warnings.warn(
                    "bspace_exit requires tmux 3.7+ (upstream master), ignoring",
                    stacklevel=2,
                )

        if no_freeze:
            if has_gte_version("3.7", tmux_bin=self.tmux_bin):
                tmux_args += ("-C",)
            else:
                warnings.warn(
                    "no_freeze requires tmux 3.7+, ignoring",
                    stacklevel=2,
                )

        if prompt is not None:
            tmux_args += ("-p", prompt)

        if inputs is not None:
            tmux_args += ("-I", inputs)

        if prompt_type is not None:
            tmux_args += ("-T", prompt_type)

        if target_client is not None:
            tmux_args += ("-t", target_client)

        tmux_args += (template,)

        proc = self.cmd("command-prompt", *tmux_args)

        raise_if_stderr(proc, "command-prompt")

    def display_menu(
        self,
        *items: str,
        title: str | Format | None = None,
        target_pane: str | None = None,
        target_client: str | None = None,
        x: int | str | None = None,
        y: int | str | None = None,
        starting_choice: int | str | None = None,
        border_lines: str | None = None,
        style: str | None = None,
        border_style: str | None = None,
        selected_style: str | None = None,
        mouse: bool | None = None,
        stay_open: bool | None = None,
    ) -> None:
        """Display a popup menu via ``$ tmux display-menu``.

        Requires a TTY-backed attached client. Control-mode clients have
        ``tty.sy=0``, which causes ``menu_prepare()`` to return NULL.
        This method cannot be tested with
        :class:`~libtmux._internal.control_mode.ControlMode`.

        Parameters
        ----------
        *items : str
            Menu items as positional args in tmux's ``name key command``
            triple format. Use empty strings for separators. tmux expands
            item names as formats, so a name such as
            ``#{?pane_marked,Unmark,Mark}`` changes with the pane, and a name
            that expands to nothing hides its item.
        title : str or Format, optional
            Menu title (``-T`` flag).
            A :class:`~libtmux.Format` is expanded by tmux; a ``str`` is used as typed.
        target_pane : str, optional
            Target pane for format expansion (``-t`` flag).
        target_client : str, optional
            Target client (``-c`` flag).
        x : int or str, optional
            Menu x position (``-x`` flag).
        y : int or str, optional
            Menu y position (``-y`` flag).
        starting_choice : int or str, optional
            Pre-selected item index (``-C`` flag). Use ``-`` for none.
            Requires tmux 3.4+.
        border_lines : str, optional
            Border line style (``-b`` flag). Requires tmux 3.4+.
        style : str, optional
            Menu style (``-s`` flag). Requires tmux 3.4+.
        border_style : str, optional
            Border style (``-S`` flag). Requires tmux 3.4+.
        selected_style : str, optional
            Style for the currently selected menu item (``-H`` flag).
            Requires tmux 3.4+.
        mouse : bool, optional
            Always enable mouse handling in the menu (``-M`` flag).
            Requires tmux 3.5+.
        stay_open : bool, optional
            Keep the menu open when the mouse is released (``-O`` flag).

        Examples
        --------
        Cannot run end-to-end (requires a TTY-backed client; see the
        ``tty.sy=0`` note above). For broader coverage, see
        ``tests/test_server.py::test_display_menu_flags``.

        >>> captured = []
        >>> def fake_cmd(name, *args, **_kw):
        ...     captured.append((name, args))
        ...     return type('R', (), {'stderr': [], 'stdout': []})()
        >>> monkeypatch.setattr(server, 'cmd', fake_cmd)
        >>> server.display_menu('First', '1', 'select-pane', title='menu')
        >>> captured[0][0]
        'display-menu'
        """
        tmux_args: tuple[str, ...] = ()

        if title is not None:
            tmux_args += ("-T", escape_trailing_separator(_format_arg(title)))

        if target_client is not None:
            tmux_args += ("-c", target_client)

        if target_pane is not None:
            tmux_args += ("-t", target_pane)

        if x is not None:
            tmux_args += ("-x", str(x))

        if y is not None:
            tmux_args += ("-y", str(y))

        if starting_choice is not None:
            if has_gte_version("3.4", tmux_bin=self.tmux_bin):
                tmux_args += ("-C", str(starting_choice))
            else:
                warnings.warn(
                    "starting_choice requires tmux 3.4+, ignoring",
                    stacklevel=2,
                )

        if border_lines is not None:
            if has_gte_version("3.4", tmux_bin=self.tmux_bin):
                tmux_args += ("-b", escape_trailing_separator(border_lines))
            else:
                warnings.warn(
                    "border_lines requires tmux 3.4+, ignoring",
                    stacklevel=2,
                )

        if style is not None:
            if has_gte_version("3.4", tmux_bin=self.tmux_bin):
                tmux_args += ("-s", escape_trailing_separator(style))
            else:
                warnings.warn(
                    "style requires tmux 3.4+, ignoring",
                    stacklevel=2,
                )

        if border_style is not None:
            if has_gte_version("3.4", tmux_bin=self.tmux_bin):
                tmux_args += ("-S", escape_trailing_separator(border_style))
            else:
                warnings.warn(
                    "border_style requires tmux 3.4+, ignoring",
                    stacklevel=2,
                )

        if selected_style is not None:
            if has_gte_version("3.4", tmux_bin=self.tmux_bin):
                tmux_args += ("-H", escape_trailing_separator(selected_style))
            else:
                warnings.warn(
                    "selected_style requires tmux 3.4+, ignoring",
                    stacklevel=2,
                )

        if mouse:
            if has_gte_version("3.5", tmux_bin=self.tmux_bin):
                tmux_args += ("-M",)
            else:
                warnings.warn(
                    "mouse requires tmux 3.5+, ignoring",
                    stacklevel=2,
                )

        if stay_open:
            tmux_args += ("-O",)

        # Items are (name, key, command) triples. A command is a tmux command
        # string and passes through; the name and key are labels.
        tmux_args += tuple(
            escape_trailing_separator(item) if index % 3 != 2 else item
            for index, item in enumerate(items)
        )

        proc = self.cmd("display-menu", *tmux_args)

        raise_if_stderr(proc, "display-menu")

    def start_server(self) -> None:
        """Start the tmux server via ``$ tmux start-server``.

        Usually not needed since the server starts automatically on first
        session creation.

        >>> server.start_server()
        """
        proc = self.cmd("start-server")

        raise_if_stderr(proc, "start-server")

    def show_messages(
        self,
        *,
        target_client: str | None = None,
        terminals: bool | None = None,
        jobs: bool | None = None,
    ) -> list[str]:
        """Show server message log via ``$ tmux show-messages``.

        Without ``-T``/``-J``, tmux resolves the message log against a
        target client; if no client is attached and *target_client* is
        omitted, tmux raises ``no current client``. Provide
        *target_client* (e.g. via :class:`~libtmux._internal.control_mode.ControlMode`)
        when running headless, or use *terminals*/*jobs* — those modes
        don't require a client.

        Parameters
        ----------
        target_client : str, optional
            Target client (``-t`` flag).
        terminals : bool, optional
            List terminal capabilities and flags instead of the message
            log (``-T`` flag).
        jobs : bool, optional
            Print the tmux job server summary instead of the message
            log (``-J`` flag).

        Returns
        -------
        list[str]
            Server message log lines (or terminal/job summary when
            *terminals*/*jobs* is set).

        Examples
        --------
        >>> with control_mode() as ctl:
        ...     result = server.show_messages(target_client=ctl.client_name)
        >>> isinstance(result, list)
        True
        """
        tmux_args: tuple[str, ...] = ()

        if terminals:
            tmux_args += ("-T",)

        if jobs:
            tmux_args += ("-J",)

        if target_client is not None:
            tmux_args += ("-t", target_client)

        proc = self.cmd("show-messages", *tmux_args)

        raise_if_stderr(proc, "show-messages")

        return proc.stdout

    @t.overload
    def display_message(
        self,
        cmd: str | Format,
        get_text: t.Literal[True],
        *,
        format_string: str | None = ...,
        all_formats: bool | None = ...,
        verbose: bool | None = ...,
        no_expand: bool | None = ...,
        target_client: str | None = ...,
        delay: int | None = ...,
        notify: bool | None = ...,
    ) -> list[str]: ...

    @t.overload
    def display_message(
        self,
        cmd: str | Format,
        get_text: t.Literal[False] = ...,
        *,
        format_string: str | None = ...,
        all_formats: bool | None = ...,
        verbose: bool | None = ...,
        no_expand: bool | None = ...,
        target_client: str | None = ...,
        delay: int | None = ...,
        notify: bool | None = ...,
    ) -> None: ...

    def display_message(
        self,
        cmd: str | Format,
        get_text: bool = False,
        *,
        format_string: str | None = None,
        all_formats: bool | None = None,
        verbose: bool | None = None,
        no_expand: bool | None = None,
        target_client: str | None = None,
        delay: int | None = None,
        notify: bool | None = None,
    ) -> list[str] | None:
        """Display message at server scope via ``$ tmux display-message``.

        Like :meth:`Pane.display_message` but without ``-t <pane-id>`` injection.
        tmux's ``cmd-display-message`` entry uses ``CMD_FIND_CANFAIL`` so the
        target is optional; server-scoped format reads (``#{version}``,
        ``#{socket_path}``, ``#{pid}``) resolve without a specific pane handle.

        With no client attached and ``target_client`` omitted, the status-line
        path (``get_text=False``) issues a ``no current client`` warning. Use
        ``get_text=True`` for headless reads, or pair with
        :class:`~libtmux._internal.control_mode.ControlMode`.

        Notes
        -----
        Stderr from tmux is reported via :func:`warnings.warn`, not raised.
        tmux uses stderr for both genuine errors and informational messages,
        and the right escalation depends on tmux version and call shape.
        Callers that want to escalate to an exception can wrap the call in
        :func:`warnings.catch_warnings` with ``filterwarnings("error")``.

        .. versionchanged:: 0.57
           Reports stderr via :func:`warnings.warn` instead of raising.

        Parameters
        ----------
        cmd : str or Format
            Format string to display or evaluate (e.g. ``"#{version}"``).
            Pass ``""`` together with ``all_formats=True`` to dump every
            variable.
            tmux expands it as a format either way; a :class:`~libtmux.Format`
            keeps text added to it literal, as in
            ``Format("Saved: ") + filename``.

            .. versionadded:: 0.57
        get_text : bool, optional
            Return tmux's stdout instead of rendering to the status line
            (``-p`` flag).

            .. versionadded:: 0.57
        format_string : str, optional
            Alternative format template (``-F`` flag).

            .. versionadded:: 0.57
        all_formats : bool, optional
            List all format variables (``-a`` flag).

            .. versionadded:: 0.57
        verbose : bool, optional
            Show format variable types (``-v`` flag).

            .. versionadded:: 0.57
        no_expand : bool, optional
            Output the literal string without format expansion (``-l`` flag).
            Requires tmux 3.4+.

            .. versionadded:: 0.57
        target_client : str, optional
            Target client (``-c`` flag).

            .. versionadded:: 0.57
        delay : int, optional
            Display time in milliseconds (``-d`` flag).

            .. versionadded:: 0.57
        notify : bool, optional
            Do not wait for input (``-N`` flag).

            .. versionadded:: 0.57

        Returns
        -------
        list[str] | None
            Message output if ``get_text`` is True, otherwise ``None``.

        Examples
        --------
        Read tmux version without needing a pane handle:

        >>> result = server.display_message("#{version}", get_text=True)
        >>> isinstance(result, list) and len(result) == 1
        True

        Dump every format variable:

        >>> result = server.display_message("", get_text=True, all_formats=True)
        >>> any("session_name=" in line for line in result)
        True
        """
        tmux_args: tuple[str, ...] = ()

        if get_text:
            tmux_args += ("-p",)

        if all_formats:
            tmux_args += ("-a",)

        if verbose:
            tmux_args += ("-v",)

        if no_expand:
            if has_gte_version("3.4", tmux_bin=self.tmux_bin):
                tmux_args += ("-l",)
            else:
                warnings.warn(
                    "no_expand requires tmux 3.4+, ignoring",
                    stacklevel=2,
                )

        if notify:
            tmux_args += ("-N",)

        if target_client is not None:
            tmux_args += ("-c", target_client)

        if delay is not None:
            tmux_args += ("-d", str(delay))

        if format_string is not None:
            tmux_args += ("-F", escape_trailing_separator(format_string))

        if cmd:
            tmux_args += ("--", escape_trailing_separator(_format_text(cmd)))

        proc = self.cmd("display-message", *tmux_args)
        if proc.stderr:
            warnings.warn(
                f"display-message: {'; '.join(proc.stderr)}",
                stacklevel=2,
            )

        if get_text:
            return proc.stdout

        return None

    def show_prompt_history(
        self,
        *,
        prompt_type: t.Literal["command", "search", "target", "window-target"]
        | None = None,
    ) -> list[str]:
        """Show prompt history via ``$ tmux show-prompt-history``.

        Parameters
        ----------
        prompt_type : str, optional
            Prompt type to show (``-T`` flag).

        Returns
        -------
        list[str]
            Prompt history lines.

        Examples
        --------
        >>> isinstance(server.show_prompt_history(), list)
        True
        """
        tmux_args: tuple[str, ...] = ()

        if prompt_type is not None:
            tmux_args += ("-T", prompt_type)

        proc = self.cmd("show-prompt-history", *tmux_args)

        raise_if_stderr(proc, "show-prompt-history")

        return proc.stdout

    def clear_prompt_history(
        self,
        *,
        prompt_type: t.Literal["command", "search", "target", "window-target"]
        | None = None,
    ) -> None:
        """Clear prompt history via ``$ tmux clear-prompt-history``.

        Parameters
        ----------
        prompt_type : str, optional
            Prompt type to clear (``-T`` flag).

        Examples
        --------
        >>> server.clear_prompt_history()
        """
        tmux_args: tuple[str, ...] = ()

        if prompt_type is not None:
            tmux_args += ("-T", prompt_type)

        proc = self.cmd("clear-prompt-history", *tmux_args)

        raise_if_stderr(proc, "clear-prompt-history")

    def set_buffer(
        self,
        data: str,
        *,
        buffer_name: str | None = None,
        append: bool | None = None,
    ) -> None:
        """Set a paste buffer via ``$ tmux set-buffer``.

        Parameters
        ----------
        data : str
            Data to store in the buffer.
        buffer_name : str, optional
            Name of the buffer (``-b`` flag).
        append : bool, optional
            Append to the buffer instead of replacing (``-a`` flag).

        Examples
        --------
        >>> server.set_buffer('hello')
        >>> server.show_buffer()
        'hello'
        """
        tmux_args: tuple[str, ...] = ()

        if append:
            tmux_args += ("-a",)

        if buffer_name is not None:
            tmux_args += ("-b", buffer_name)

        tmux_args += ("--", data)

        proc = self.cmd("set-buffer", *tmux_args)

        raise_if_stderr(proc, "set-buffer")

    def show_buffer(self, *, buffer_name: str | None = None) -> str:
        """Show content of a paste buffer via ``$ tmux show-buffer``.

        Parameters
        ----------
        buffer_name : str, optional
            Name of the buffer (``-b`` flag). Defaults to the most recent.

        Returns
        -------
        str
            Buffer content.

        Examples
        --------
        >>> server.set_buffer('test_data')
        >>> server.show_buffer()
        'test_data'
        """
        tmux_args: tuple[str, ...] = ()

        if buffer_name is not None:
            tmux_args += ("-b", buffer_name)

        proc = self.cmd("show-buffer", *tmux_args)

        raise_if_stderr(proc, "show-buffer")

        return "\n".join(proc.stdout)

    def delete_buffer(self, *, buffer_name: str | None = None) -> None:
        """Delete a paste buffer via ``$ tmux delete-buffer``.

        Parameters
        ----------
        buffer_name : str, optional
            Name of the buffer to delete (``-b`` flag). Defaults to the most
            recent.

        Examples
        --------
        >>> server.set_buffer('to_delete', buffer_name='del_buf')
        >>> server.delete_buffer(buffer_name='del_buf')
        """
        tmux_args: tuple[str, ...] = ()

        if buffer_name is not None:
            tmux_args += ("-b", buffer_name)

        proc = self.cmd("delete-buffer", *tmux_args)

        raise_if_stderr(proc, "delete-buffer")

    def save_buffer(
        self,
        path: StrPath,
        *,
        buffer_name: str | None = None,
        append: bool | None = None,
    ) -> None:
        """Save a paste buffer to a file via ``$ tmux save-buffer``.

        Parameters
        ----------
        path : str or PathLike
            File path to save the buffer to, used as typed. A file this call creates is
            readable and writable by its owner only; an existing file keeps
            its permissions.
        buffer_name : str, optional
            Name of the buffer (``-b`` flag). Defaults to the most recent.
        append : bool, optional
            Append to the file instead of overwriting (``-a`` flag).

        Examples
        --------
        >>> import pathlib
        >>> server.set_buffer('save_me')
        >>> path = pathlib.Path(request.config.rootdir) / '..' / 'tmp_save.txt'
        >>> server.save_buffer(str(path))
        """
        tmux_args: tuple[str, ...] = ()

        if append:
            tmux_args += ("-a",)

        if buffer_name is not None:
            tmux_args += ("-b", buffer_name)

        destination = pathlib.Path(path).expanduser()
        # tmux expands the path as a format; keep it literal.
        tmux_args += (_literal(str(destination)),)

        # tmux creates the file world-readable under the usual umask. Create
        # it first so a new file is owner-only; "-" is tmux's stdout.
        created = False
        if str(path) != "-":
            try:
                os.close(
                    os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
                )
                created = True
            except OSError:
                # It exists and keeps its mode, or tmux reports the problem.
                pass

        proc = self.cmd("save-buffer", *tmux_args)

        if proc.stderr and created:
            destination.unlink(missing_ok=True)

        raise_if_stderr(proc, "save-buffer")

    def load_buffer(
        self,
        path: StrPath | Format,
        *,
        buffer_name: str | None = None,
    ) -> None:
        """Load a file into a paste buffer via ``$ tmux load-buffer``.

        Parameters
        ----------
        path : str, PathLike or Format
            File path to load into the buffer.
            A :class:`~libtmux.Format` is expanded by tmux; a path is used as typed.
        buffer_name : str, optional
            Name of the buffer (``-b`` flag).

        Examples
        --------
        >>> import pathlib
        >>> path = pathlib.Path(request.config.rootdir) / '..' / 'tmp_load.txt'
        >>> _ = path.write_text('loaded')
        >>> server.load_buffer(str(path), buffer_name='loaded_buf')
        """
        tmux_args: tuple[str, ...] = ()

        if buffer_name is not None:
            tmux_args += ("-b", buffer_name)

        tmux_args += (_format_path_arg(path),)

        proc = self.cmd("load-buffer", *tmux_args)

        raise_if_stderr(proc, "load-buffer")

    def list_buffers(
        self,
        *,
        format_string: str | None = None,
        # Match public keyword name — https://docs.astral.sh/ruff/rules/builtin-argument-shadowing/
        filter: str | Format | None = None,  # noqa: A002
    ) -> list[str]:
        """List paste buffers via ``$ tmux list-buffers``.

        Without arguments returns tmux's default template
        (``name: N bytes: "sample"``) — kept for backward compatibility.
        Pass *format_string* to request a specific tmux format, or *filter*
        to have tmux return only matching buffers.

        Parameters
        ----------
        format_string : str, optional
            Output template (``-F`` flag). Example: ``"#{buffer_name}"`` for
            raw names only.

            .. versionadded:: 0.57
        filter : str or Format, optional
            Filter expression evaluated by tmux (``-f`` flag). Buffers for
            which the expanded expression is false are omitted. Example:
            ``"#{m:libtmux_mcp_*,#{buffer_name}}"``.

            Note: this kwarg shadows the Python builtin ``filter`` by design —
            it mirrors tmux's own flag name (``-f filter``) for grep-friendly
            symmetry between the wrapper and the tmux manual.

            .. warning::

                tmux silently expands a malformed filter (unclosed
                ``#{...}``, unknown format token) to empty, which the
                filter treats as false — every row is suppressed and no
                stderr is emitted. A bad filter is
                indistinguishable from "filter matched nothing"; verify
                filter syntax against the FORMATS section of ``tmux(1)``.

            .. versionadded:: 0.57

        Returns
        -------
        list[str]
            Raw output lines.

        Examples
        --------
        Default template (backward-compatible):

        >>> server.set_buffer('buf_data')
        >>> result = server.list_buffers()
        >>> len(result) >= 1
        True

        Project just the names:

        >>> server.set_buffer('hello', buffer_name='gap6_demo')
        >>> 'gap6_demo' in server.list_buffers(format_string='#{buffer_name}')
        True

        Filter via tmux:

        >>> matches = server.list_buffers(
        ...     format_string='#{buffer_name}',
        ...     filter='#{m:gap6_*,#{buffer_name}}',
        ... )
        >>> 'gap6_demo' in matches
        True
        """
        tmux_args: tuple[str, ...] = ()

        if format_string is not None:
            tmux_args += ("-F", escape_trailing_separator(format_string))

        if filter is not None:
            tmux_args += ("-f", _format_text(filter))

        proc = self.cmd("list-buffers", *tmux_args)

        raise_if_stderr(proc, "list-buffers")

        return proc.stdout

    def if_shell(
        self,
        shell_command: str | Format,
        tmux_command: str,
        *,
        else_command: str | None = None,
        background: bool | None = None,
        target_pane: str | None = None,
    ) -> None:
        """Execute a tmux command conditionally via ``$ tmux if-shell``.

        Parameters
        ----------
        shell_command : str or Format
            Shell command whose exit status determines which tmux command runs.
            tmux expands it as a format either way; a :class:`~libtmux.Format`
            keeps text added to it literal.
        tmux_command : str
            Tmux command to run if *shell_command* succeeds (exit 0).
        else_command : str, optional
            Tmux command to run if *shell_command* fails (non-zero exit).
        background : bool, optional
            Run the shell command in the background (``-b`` flag).
        target_pane : str, optional
            Target pane for format expansion (``-t`` flag).

        Examples
        --------
        >>> server.if_shell('true', 'set -g @if_test yes')
        >>> server.cmd('show-options', '-gv', '@if_test').stdout[0]
        'yes'
        """
        tmux_args: tuple[str, ...] = ()

        if background:
            tmux_args += ("-b",)

        if target_pane is not None:
            tmux_args += ("-t", target_pane)

        tmux_args += (_format_text(shell_command), tmux_command)

        if else_command is not None:
            tmux_args += (else_command,)

        proc = self.cmd("if-shell", *tmux_args)

        raise_if_stderr(proc, "if-shell")

    def source_file(
        self,
        path: StrPath,
        *,
        quiet: bool | None = None,
        parse_only: bool | None = None,
        verbose: bool | None = None,
    ) -> None:
        """Source a tmux configuration file via ``$ tmux source-file``.

        Parameters
        ----------
        path : str or PathLike
            Path to the configuration file.
        quiet : bool, optional
            Suppress errors for missing files (``-q`` flag).
        parse_only : bool, optional
            Check syntax only, do not execute (``-n`` flag).
        verbose : bool, optional
            Show parsed commands (``-v`` flag).

        Examples
        --------
        >>> import pathlib
        >>> conf = pathlib.Path(request.config.rootdir) / '..' / 'tmp_src.conf'
        >>> _ = conf.write_text('set -g @test_source yes')
        >>> server.source_file(str(conf))
        """
        tmux_args: tuple[str, ...] = ()

        if quiet:
            tmux_args += ("-q",)

        if parse_only:
            tmux_args += ("-n",)

        if verbose:
            tmux_args += ("-v",)

        tmux_args += (str(pathlib.Path(path).expanduser()),)

        proc = self.cmd("source-file", *tmux_args)

        raise_if_stderr(proc, "source-file")

    def list_clients(self) -> list[str]:
        """List connected clients via ``$ tmux list-clients``.

        Returns
        -------
        list[str]
            Raw output lines from list-clients.

        Examples
        --------
        >>> isinstance(server.list_clients(), list)
        True
        """
        proc = self.cmd("list-clients")

        raise_if_stderr(proc, "list-clients")

        return proc.stdout

    def switch_client(self, target_session: str, exact: bool | None = None) -> None:
        """Switch tmux client.

        Parameters
        ----------
        target_session : str
            name of the session.
        exact : bool, optional
            ``True`` matches the name exactly. ``False`` keeps tmux's exact,
            prefix, then ``fnmatch(3)`` match. ``None`` (default) acts like
            ``False``, and warns with :class:`FutureWarning` when only a prefix
            or pattern matches.

        Raises
        ------
        :exc:`exc.BadSessionName`
        """
        session_check_name(target_session)

        proc = self.cmd(
            "switch-client",
            target=self._session_target(target_session, exact),
        )

        raise_if_stderr(proc, "switch-client")

    def attach_session(
        self,
        target_session: str | None = None,
        exact: bool | None = None,
    ) -> None:
        """Attach tmux session.

        Parameters
        ----------
        target_session : str
            name of the session.
        exact : bool, optional
            ``True`` matches the name exactly. ``False`` keeps tmux's exact,
            prefix, then ``fnmatch(3)`` match. ``None`` (default) acts like
            ``False``, and warns with :class:`FutureWarning` when only a prefix
            or pattern matches.

        Raises
        ------
        :exc:`exc.BadSessionName`
        """
        session_check_name(target_session)
        target: str | int | None = target_session
        if target_session is not None:
            target = self._session_target(target_session, exact)
        proc = (
            self.cmd("attach-session", target=target)
            if _should_omit_unbounded_timeout(self)
            else self.cmd("attach-session", target=target, timeout=None)
        )

        raise_if_stderr(proc, "attach-session")

    def new_session(
        self,
        session_name: str | Format | None = None,
        kill_session: bool = False,
        attach: bool = False,
        start_directory: StrPath | Format | None = None,
        window_name: str | Format | None = None,
        window_command: str | None = None,
        x: int | DashLiteral | None = None,
        y: int | DashLiteral | None = None,
        environment: Mapping[str, str] | None = None,
        *args: object,
        detach_others: bool | None = None,
        no_size: bool | None = None,
        client_flags: str | None = None,
        **kwargs: object,
    ) -> Session:
        """Create new session, returns new :class:`Session`.

        Uses ``-P`` flag to print session info, ``-F`` for return formatting
        returns new Session object.

        ``$ tmux new-session -d`` will create the session in the background
        ``$ tmux new-session -Ad`` will move to the session name if it already
        exists. todo: make an option to handle this.

        Parameters
        ----------
        session_name : str or Format, optional
            A :class:`~libtmux.Format` is expanded by tmux; a ``str`` is used as typed.
            ::

                $ tmux new-session -s <session_name>
        attach : bool, optional
            create session in the foreground. ``attach=False`` is equivalent
            to::

                $ tmux new-session -d

        Other Parameters
        ----------------
        kill_session : bool, optional
            Kill current session if ``$ tmux has-session``.
            Useful for testing workspaces. Needs a plain ``str``
            *session_name*; with a :class:`~libtmux.Format` it raises
            :exc:`ValueError`.
        start_directory : str, PathLike or Format, optional
            specifies the working directory in which the
            new session is created.
            A :class:`~libtmux.Format` is expanded by tmux; a path is used as typed.
        window_name : str or Format, optional
            A :class:`~libtmux.Format` is expanded by tmux; a ``str`` is used as typed.
            ::

                $ tmux new-session -n <window_name>
        window_command : str, optional
            execute a command on starting the session.  The window will close
            when the command exits. NOTE: When this command exits the window
            will close.  This feature is useful for long-running processes
            where the closing of the window upon completion is desired.
        x : int | str, optional
            Force the specified width instead of the tmux default for a
            detached session
        y : int | str, optional
            Force the specified height instead of the tmux default for a
            detached session
        detach_others : bool, optional
            Detach other clients from the session (``-D`` flag).

            .. versionadded:: 0.56
        no_size : bool, optional
            Do not set the initial window size (``-X`` flag).

            .. versionadded:: 0.56
        client_flags : str, optional
            Set client flags (``-f`` flag), e.g. ``no-output``,
            ``read-only``.

            .. versionadded:: 0.56

        Returns
        -------
        :class:`Session`

        Raises
        ------
        :exc:`exc.BadSessionName`

        Examples
        --------
        Sessions can be created without a session name (0.14.2+):

        >>> server.new_session()
        Session($2 2)

        Creating them in succession will enumerate IDs (via tmux):

        >>> server.new_session()
        Session($3 3)

        With a `session_name`:

        >>> server.new_session(session_name='my session')
        Session($4 my session)
        """
        _validate_environment(environment)
        if isinstance(session_name, Format) and kill_session:
            msg = (
                "kill_session=True needs a plain session name: a Format's name "
                "is known only after tmux creates the session"
            )
            raise ValueError(msg)

        # A Format's name is known only after tmux expands it; tmux validates
        # it then and refuses a duplicate itself.
        if isinstance(session_name, str):
            session_check_name(session_name)

            if self.has_session(session_name):
                if kill_session:
                    proc = self.cmd("kill-session", target=f"={session_name}")
                    raise_if_stderr(proc, "kill-session")
                    logger.info(
                        "existing session killed",
                        extra=object_extra(
                            "kill-session",
                            socket=self.socket_path or self.socket_name,
                            session=session_name,
                        ),
                    )
                else:
                    msg = f"Session named {session_name} exists"
                    raise exc.TmuxSessionExists(
                        msg,
                    )

        raw_kill_on_exit = kwargs.get("kill_on_exit")
        if raw_kill_on_exit is not None and not isinstance(raw_kill_on_exit, bool):
            msg = "kill_on_exit must be a bool or None"
            raise TypeError(msg)
        return self._create_session_direct(
            session_name=session_name,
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
            kill_on_exit=raw_kill_on_exit,
        )

    def _create_session_direct(
        self,
        *,
        session_name: str | Format | None = None,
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
        """Invoke ``new-session`` directly and parse its formatted session record."""
        logger.debug(
            "creating session",
            extra=object_extra(
                "new-session",
                socket=self.socket_path or self.socket_name,
                session=None if session_name is None else str(session_name),
            ),
        )

        tmux_version = resolve_server_tmux_version(self, version_getter=get_version)
        _fields, format_string = get_output_format("list-sessions", tmux_version)

        tmux_args: tuple[str | int, ...] = (
            "-P",
            f"-F{format_string}",
        )

        if detach_others:
            tmux_args += ("-D",)

        if no_size:
            tmux_args += ("-X",)

        if client_flags is not None:
            tmux_args += ("-f", client_flags)

        if session_name is not None:
            tmux_args += (escape_trailing_separator(f"-s{_format_arg(session_name)}"),)

        if not attach:
            tmux_args += ("-d",)

        if start_directory:
            tmux_args += (
                "-c",
                escape_trailing_separator(_format_path_arg(start_directory)),
            )

        if window_name:
            tmux_args += ("-n", escape_trailing_separator(_format_arg(window_name)))

        if x is not None:
            tmux_args += ("-x", x)

        if y is not None:
            tmux_args += ("-y", y)

        if environment:
            for k, v in environment.items():
                tmux_args += (escape_trailing_separator(f"-e{k}={v}"),)

        if window_command:
            tmux_args += (escape_trailing_separator(window_command),)

        if not attach:
            tmux_args += make_receipt_probe_args(secrets.token_hex(16))
            proc = _exec_server_cmd(
                self,
                "new-session",
                *tmux_args,
                scrub_tmux_env=True,
            )
        elif _should_omit_unbounded_timeout(self):
            proc = _exec_server_cmd(
                self,
                "new-session",
                *tmux_args,
                scrub_tmux_env=True,
            )
        else:
            proc = _exec_server_cmd(
                self,
                "new-session",
                *tmux_args,
                timeout=None,
                scrub_tmux_env=True,
            )

        if proc.stderr:
            stderr_text = "\n".join(proc.stderr)
            if any(
                line.startswith("duplicate session:") or ": duplicate session:" in line
                for line in proc.stderr
            ):
                raise exc.TmuxSessionExists(stderr_text, subcommand="new-session")
            raise_if_stderr(proc, "new-session")
        if proc.returncode:
            msg = f"new-session exited with status {proc.returncode}"
            raise exc.LibTmuxException(msg, subcommand="new-session")

        record_lines, probe = extract_receipt_probe(proc.stdout)
        records = parse_formatted_records(record_lines, "list-sessions", tmux_version)
        if len(records) != 1:
            msg = f"new-session returned {len(records)} records; expected 1"
            raise exc.LibTmuxException(msg, subcommand="new-session")
        session_data = records[0]

        session = Session(server=self, kill_on_exit=kill_on_exit, **session_data)
        session._created = True
        session._creation_probe = probe

        logger.info(
            "session created",
            extra=object_extra(
                "new-session",
                socket=self.socket_path or self.socket_name,
                session=session.session_name,
                target=session.session_id,
            ),
        )

        return session

    #
    # Relations
    #
    @property
    def sessions(self) -> QueryList[Session]:
        """Sessions contained in server.

        Can be accessed via
        :meth:`.sessions.get() <libtmux._internal.query_list.QueryList.get()>` and
        :meth:`.sessions.filter() <libtmux._internal.query_list.QueryList.filter()>`

        Returns an empty :class:`~libtmux._internal.query_list.QueryList` when
        tmux's ``list-sessions`` fails — no running daemon, a missing socket, a
        permission error, or a subprocess failure — except on
        :exc:`~libtmux.exc.TmuxCommandTimeout`, which propagates when a timeout
        is configured. To distinguish "no sessions" from "tmux unreachable",
        call :meth:`Server.is_alive` or :meth:`Server.raise_if_dead`. A
        swallowed failure is logged once at ``ERROR`` on ``libtmux.server``; see
        :ref:`logging`.
        """
        try:
            sessions: list[Session] = [
                Session(server=self, **obj)
                for obj in fetch_objs(server=self, list_cmd="list-sessions")
            ]
        except exc.TmuxCommandTimeout:
            raise
        except (exc.LibTmuxException, OSError) as error:
            _log_swallowed_list_error(self, "list-sessions", error)
            return QueryList([])
        return QueryList(sessions)

    @property
    def windows(self) -> QueryList[Window]:
        """Windows contained in server's sessions.

        Can be accessed via
        :meth:`.windows.get() <libtmux._internal.query_list.QueryList.get()>` and
        :meth:`.windows.filter() <libtmux._internal.query_list.QueryList.filter()>`
        """
        windows: list[Window] = [
            Window(server=self, **obj)
            for obj in _fetch_or_empty(
                server=self,
                list_cmd="list-windows",
                list_extra_args=("-a",),
            )
        ]

        return QueryList(windows)

    @property
    def panes(self) -> QueryList[Pane]:
        """Panes contained in tmux server (across all windows in all sessions).

        Can be accessed via
        :meth:`.panes.get() <libtmux._internal.query_list.QueryList.get()>` and
        :meth:`.panes.filter() <libtmux._internal.query_list.QueryList.filter()>`
        """
        panes: list[Pane] = [
            Pane(server=self, **obj)
            for obj in _fetch_or_empty(
                server=self,
                list_cmd="list-panes",
                list_extra_args=("-a",),
            )
        ]

        return QueryList(panes)

    @property
    def clients(self) -> QueryList[Client]:
        """Clients attached to this tmux server.

        Each attached terminal is a separate :class:`Client`. ``server.clients``
        returns the typed view; ``client.client_readonly``, ``client.client_termtype``,
        ``client.client_session`` etc. read tmux's ``client_*`` format tokens.

        Returns an empty :class:`~libtmux._internal.query_list.QueryList` when
        tmux's ``list-clients`` fails — no running daemon, a missing socket, a
        permission error, or a subprocess failure — except on
        :exc:`~libtmux.exc.TmuxCommandTimeout`, which propagates when a timeout
        is configured. To distinguish "no clients attached" from "tmux
        unreachable", call :meth:`Server.is_alive` or
        :meth:`Server.raise_if_dead`. A swallowed failure is logged once at
        ``ERROR`` on ``libtmux.server``.

        Returns
        -------
        :class:`~libtmux._internal.query_list.QueryList` of :class:`Client`

        Examples
        --------
        >>> with control_mode() as ctl:
        ...     names = [c.client_name for c in server.clients]
        ...     ctl.client_name in names
        True
        """
        try:
            clients: list[Client] = [
                Client(server=self, **obj)
                for obj in fetch_objs(server=self, list_cmd="list-clients")
            ]
        except exc.TmuxCommandTimeout:
            raise
        except (exc.LibTmuxException, OSError) as error:
            _log_swallowed_list_error(self, "list-clients", error)
            return QueryList([])
        return QueryList(clients)

    def search_sessions(
        self,
        *,
        # Match public keyword name — https://docs.astral.sh/ruff/rules/builtin-argument-shadowing/
        filter: str | Format | None = None,  # noqa: A002
    ) -> QueryList[Session]:
        """Sessions, optionally filtered by tmux before rows are returned.

        Like :attr:`Server.sessions` but adds an optional ``filter`` kwarg
        passed to ``$ tmux list-sessions -f <filter>``.

        Parameters
        ----------
        filter : str or Format, optional
            tmux format expression (``-f`` flag). tmux omits sessions whose
            expanded expression is false before libtmux builds objects.

            .. warning::

                tmux silently expands a malformed filter (unclosed
                ``#{...}``, unknown format token) to empty, which the
                filter treats as false — every row is suppressed and no
                stderr is emitted. A bad filter is
                indistinguishable from "filter matched nothing"; verify
                filter syntax against the FORMATS section of ``tmux(1)``.

            .. versionadded:: 0.57

        Returns
        -------
        :class:`~libtmux._internal.query_list.QueryList` of :class:`Session`

        See Also
        --------
        :attr:`Server.sessions` : unfiltered :class:`QueryList` of every
            session (Python-side ``.filter()`` runs against this).
        :ref:`native-filtering` : when to pick ``search_*`` over
            ``QueryList.filter()``.

        Examples
        --------
        >>> server.new_session(session_name='gap7_alpha')
        Session($... gap7_alpha)
        >>> server.new_session(session_name='other_beta')
        Session($... other_beta)
        >>> matches = server.search_sessions(filter='#{m:gap7_*,#{session_name}}')
        >>> [s.session_name for s in matches]
        ['gap7_alpha']
        """
        sessions: list[Session] = [
            Session(server=self, **obj)
            for obj in _fetch_or_empty(
                server=self,
                list_cmd="list-sessions",
                filter=filter,
            )
        ]
        return QueryList(sessions)

    def search_windows(
        self,
        *,
        # Match public keyword name — https://docs.astral.sh/ruff/rules/builtin-argument-shadowing/
        filter: str | Format | None = None,  # noqa: A002
    ) -> QueryList[Window]:
        """All windows across sessions, optionally filtered by tmux.

        Like :attr:`Server.windows` but with a ``filter`` kwarg passed to
        ``$ tmux list-windows -a -f <filter>``.

        Parameters
        ----------
        filter : str or Format, optional
            tmux format expression (``-f`` flag).

            .. warning::

                tmux silently expands a malformed filter (unclosed
                ``#{...}``, unknown format token) to empty, which the
                filter treats as false — every row is suppressed and no
                stderr is emitted. A bad filter is
                indistinguishable from "filter matched nothing"; verify
                filter syntax against the FORMATS section of ``tmux(1)``.

            .. versionadded:: 0.57

        See Also
        --------
        :attr:`Server.windows` : unfiltered :class:`QueryList` of every
            window across every session (Python-side ``.filter()`` runs
            against this).
        :ref:`native-filtering` : when to pick ``search_*`` over
            ``QueryList.filter()``.

        Examples
        --------
        >>> sess = server.new_session(session_name='gap7_win_demo')
        >>> _ = sess.new_window(window_name='gap7_target')
        >>> _ = sess.new_window(window_name='other_window')
        >>> matches = server.search_windows(filter='#{m:gap7_*,#{window_name}}')
        >>> any(w.window_name == 'gap7_target' for w in matches)
        True
        >>> any(w.window_name == 'other_window' for w in matches)
        False
        """
        windows: list[Window] = [
            Window(server=self, **obj)
            for obj in _fetch_or_empty(
                server=self,
                list_cmd="list-windows",
                list_extra_args=("-a",),
                filter=filter,
            )
        ]

        return QueryList(windows)

    def search_panes(
        self,
        *,
        # Match public keyword name — https://docs.astral.sh/ruff/rules/builtin-argument-shadowing/
        filter: str | Format | None = None,  # noqa: A002
    ) -> QueryList[Pane]:
        """All panes across the server, optionally filtered by tmux.

        Like :attr:`Server.panes` but with a ``filter`` kwarg passed to
        ``$ tmux list-panes -a -f <filter>``. tmux drops non-matching panes
        before libtmux builds objects.

        Parameters
        ----------
        filter : str or Format, optional
            tmux format expression (``-f`` flag). Example:
            ``'#{m:%5,#{pane_id}}'`` (id match) or
            ``'#{C/i:libtmux,#{pane_current_command}}'`` (case-insensitive
            substring on the current command).

            .. warning::

                tmux silently expands a malformed filter (unclosed
                ``#{...}``, unknown format token) to empty, which the
                filter treats as false — every row is suppressed and no
                stderr is emitted. A bad filter is
                indistinguishable from "filter matched nothing"; verify
                filter syntax against the FORMATS section of ``tmux(1)``.

            .. versionadded:: 0.57

        See Also
        --------
        :attr:`Server.panes` : unfiltered :class:`QueryList` of every
            pane (Python-side ``.filter()`` runs against this).
        :ref:`native-filtering` : when to pick ``search_*`` over
            ``QueryList.filter()``.

        Examples
        --------
        >>> sess = server.new_session(session_name='gap7_pane_demo')
        >>> window = sess.active_window
        >>> target_pane = window.split()
        >>> matches = server.search_panes(
        ...     filter=f'#{{m:{target_pane.pane_id},#{{pane_id}}}}'
        ... )
        >>> [p.pane_id for p in matches] == [target_pane.pane_id]
        True
        """
        panes: list[Pane] = [
            Pane(server=self, **obj)
            for obj in _fetch_or_empty(
                server=self,
                list_cmd="list-panes",
                list_extra_args=("-a",),
                filter=filter,
            )
        ]

        return QueryList(panes)

    #
    # Dunder
    #
    def __eq__(self, other: object) -> bool:
        """Equal operator for :class:`Server` object."""
        if isinstance(other, Server):
            return (
                self.socket_name == other.socket_name
                and self.socket_path == other.socket_path
            )
        return False

    def __repr__(self) -> str:
        """Representation of :class:`Server` object.

        A server given neither ``socket_name`` nor ``socket_path`` talks to
        whichever socket a bare tmux client would: ``$TMUX`` when it runs
        inside a pane, and the path resolved from ``$TMUX_TMPDIR`` otherwise.
        That is the path shown, so the repr names the server the object will
        actually reach.

        Examples
        --------
        >>> from libtmux.server import Server
        >>> Server(socket_name="libtmux_repr_demo")
        Server(socket_name=libtmux_repr_demo)

        >>> Server(socket_path="/run/user/1000/tmux-1000/demo")
        Server(socket_path=/run/user/1000/tmux-1000/demo)

        Outside a pane the socket directory is the one ``$TMUX_TMPDIR`` names:

        >>> with monkeypatch.context() as m:
        ...     m.delenv("TMUX", raising=False)
        ...     m.setenv("TMUX_TMPDIR", "/usr")
        ...     Server()
        Server(socket_path=/usr/tmux-.../default)

        Inside one, ``$TMUX`` names the socket outright and the directory is
        not consulted:

        >>> import warnings  # doctest: +HIDE
        >>> with monkeypatch.context() as m, warnings.catch_warnings():
        ...     warnings.simplefilter("ignore", FutureWarning)  # doctest: +HIDE
        ...     m.setenv("TMUX", "/tmp/tmux-1000/inherited,8421,0")
        ...     m.setenv("TMUX_TMPDIR", "/usr")
        ...     Server()
        Server(socket_path=/tmp/tmux-1000/inherited)
        """
        if self.socket_name is not None:
            return f"{self.__class__.__name__}(socket_name={self.socket_name})"
        if self.socket_path is not None:
            return f"{self.__class__.__name__}(socket_path={self.socket_path})"
        return f"{self.__class__.__name__}(socket_path={resolve_ambient_socket_path()})"

    #
    # Legacy: Redundant stuff we want to remove
    #
    def kill_server(self) -> None:
        """Kill tmux server.

        Notes
        -----
        .. deprecated:: 0.30

           Deprecated in favor of :meth:`.kill()`.

        """
        raise exc.DeprecatedError(
            deprecated="Server.kill_server()",
            replacement="Server.kill()",
            version="0.30.0",
        )

    def _list_panes(self) -> list[PaneDict]:
        """Return list of panes in :py:obj:`dict` form.

        Retrieved from ``$ tmux(1) list-panes`` stdout.

        The :py:obj:`list` is derived from ``stdout`` in
        :class:`util.tmux_cmd` which wraps :py:class:`subprocess.Popen`.

        .. deprecated:: 0.17

           Deprecated in favor of :attr:`.panes`.

        """
        raise exc.DeprecatedError(
            deprecated="Server._list_panes()",
            replacement="Server.panes property",
            version="0.17.0",
        )

    def _update_panes(self) -> Server:
        """Update internal pane data and return ``self`` for chainability.

        .. deprecated:: 0.17

           Deprecated in favor of :attr:`.panes` and returning ``self``.

        Returns
        -------
        :class:`Server`
        """
        raise exc.DeprecatedError(
            deprecated="Server._update_panes()",
            replacement="Server.panes property",
            version="0.17.0",
        )

    def get_by_id(self, session_id: str) -> Session | None:
        """Return session by id. Deprecated in favor of :meth:`.sessions.get()`.

        .. deprecated:: 0.16

           Deprecated by :meth:`.sessions.get()`.

        """
        raise exc.DeprecatedError(
            deprecated="Server.get_by_id()",
            replacement="Server.sessions.get(session_id=..., default=None)",
            version="0.16.0",
        )

    def where(self, kwargs: dict[str, t.Any]) -> list[Session]:
        """Filter through sessions, return list of :class:`Session`.

        .. deprecated:: 0.17

           Deprecated by :meth:`.session.filter()`.

        """
        raise exc.DeprecatedError(
            deprecated="Server.where()",
            replacement="Server.sessions.filter()",
            version="0.17.0",
        )

    def find_where(self, kwargs: dict[str, t.Any]) -> Session | None:
        """Filter through sessions, return first :class:`Session`.

        .. deprecated:: 0.17

           Slated to be removed in favor of :meth:`.sessions.get()`.

        """
        raise exc.DeprecatedError(
            deprecated="Server.find_where()",
            replacement="Server.sessions.get(default=None, **kwargs)",
            version="0.17.0",
        )

    def _list_windows(self) -> list[WindowDict]:
        """Return list of windows in :py:obj:`dict` form.

        Retrieved from ``$ tmux(1) list-windows`` stdout.

        The :py:obj:`list` is derived from ``stdout`` in
        :class:`common.tmux_cmd` which wraps :py:class:`subprocess.Popen`.

        .. deprecated:: 0.17

           Slated to be removed in favor of :attr:`.windows`.

        """
        raise exc.DeprecatedError(
            deprecated="Server._list_windows()",
            replacement="Server.windows property",
            version="0.17.0",
        )

    def _update_windows(self) -> Server:
        """Update internal window data and return ``self`` for chainability.

        .. deprecated:: 0.17

           Deprecated in favor of :attr:`.windows` and returning ``self``.

        """
        raise exc.DeprecatedError(
            deprecated="Server._update_windows()",
            replacement="Server.windows property",
            version="0.17.0",
        )

    @property
    def _sessions(self) -> list[SessionDict]:
        """Property / alias to return :meth:`~._list_sessions`.

        .. deprecated:: 0.17

           Slated to be removed in favor of :attr:`.sessions`.

        """
        raise exc.DeprecatedError(
            deprecated="Server._sessions",
            replacement="Server.sessions property",
            version="0.17.0",
        )

    def _list_sessions(self) -> list[SessionDict]:
        """Return list of session object dictionaries.

        .. deprecated:: 0.17

           Slated to be removed in favor of :attr:`.sessions`.
        """
        raise exc.DeprecatedError(
            deprecated="Server._list_sessions()",
            replacement="Server.sessions property",
            version="0.17.0",
        )

    def list_sessions(self) -> list[Session]:
        """Return list of :class:`Session` from the ``tmux(1)`` session.

        .. deprecated:: 0.17

           Slated to be removed in favor of :attr:`.sessions`.

        Returns
        -------
        list of :class:`Session`
        """
        raise exc.DeprecatedError(
            deprecated="Server.list_sessions()",
            replacement="Server.sessions property",
            version="0.17.0",
        )

    @property
    def children(self) -> QueryList[Session]:
        """Was used by TmuxRelationalObject (but that's longer used in this class).

        .. deprecated:: 0.17

           Slated to be removed in favor of :attr:`.sessions`.

        """
        raise exc.DeprecatedError(
            deprecated="Server.children",
            replacement="Server.sessions property",
            version="0.17.0",
        )


_SERVER_CMD = Server.cmd
