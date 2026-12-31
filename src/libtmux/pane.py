"""Pythonization of the :ref:`tmux(1)` pane.

libtmux.pane
~~~~~~~~~~~~

"""

from __future__ import annotations

import dataclasses
import logging
import re
import secrets
import time
import typing as t
import warnings

from libtmux import exc
from libtmux._compat import _UNSET, _UnsetType, sentinel
from libtmux._internal.env import pane_id_from_env
from libtmux._internal.log_context import object_extra
from libtmux._internal.support.capabilities import capability_since
from libtmux._internal.types import StrPath
from libtmux.common import (
    _format_arg,
    _format_path_arg,
    _format_text,
    _raise_if_command_failed,
    _validate_timeout,
    escape_trailing_separator,
    get_version_str,
    has_gte_version,
    raise_if_stderr,
    tmux_cmd,
)
from libtmux.constants import (
    PANE_DIRECTION_FLAG_MAP,
    RESIZE_ADJUSTMENT_DIRECTION_FLAG_MAP,
    OptionScope,
    PaneDirection,
    ResizeAdjustmentDirection,
)
from libtmux.formats import FORMAT_SEPARATOR, Format
from libtmux.hooks import HooksMixin
from libtmux.neo import Obj, _is_target_not_found_error, fetch_obj
from libtmux.options import OptionsMixin

if t.TYPE_CHECKING:
    import types
    from typing import Never, Self

    from libtmux._internal.support.capabilities import Daemon

    from .server import Server
    from .session import Session
    from .window import Window

logger = logging.getLogger(__name__)

#: Omission lets the input type determine whether to press Enter.
_ENTER_DEFAULT: t.Any = sentinel("ENTER_DEFAULT")

#: First half of each marker :meth:`Pane.run` prints. The typed line hands the
#: two halves to ``printf`` apart, so its echo never holds a whole marker.
_RUN_MARKER = "libtmux-run-"
#: Shells whose command language cannot run the line :meth:`Pane.run` types.
_RUN_UNSUPPORTED_SHELLS = frozenset(
    {"csh", "elvish", "fish", "ion", "nu", "pwsh", "tcsh", "xonsh"},
)
_RUN_POLL_START = 0.01
_RUN_POLL_CAP = 0.1
#: History rows above the screen that each poll for the end marker reads.
_RUN_POLL_HISTORY = 1000


@dataclasses.dataclass(frozen=True)
class CommandResult:
    """How a command typed by :meth:`Pane.run` ended.

    Attributes
    ----------
    command : str
        The command as it was passed to :meth:`Pane.run`.
    exit_status : int
        The shell's ``$?`` after the command.
    output : str
        Text the command wrote to the pane, as tmux rendered it: one line per
        row, wrapped rows rejoined, standard output and standard error
        together, without colors. The typed line and the markers are left
        out. tmux 3.6 and later keep a tab; earlier releases return the
        spaces it was drawn as.
    output_complete : bool
        ``False`` when the marker that opens the output had left the pane's
        history, because the command printed more rows than ``history-limit``
        keeps or cleared the screen. *output* then starts at the oldest row
        tmux still held.

    Examples
    --------
    >>> CommandResult("true", exit_status=0, output="", output_complete=True)
    CommandResult(command='true', exit_status=0, output='', output_complete=True)

    .. versionadded:: 0.71
    """

    command: str
    exit_status: int
    output: str
    output_complete: bool


def _run_line(command: str, token: str) -> str:
    r"""Return the shell line :meth:`Pane.run` types for *command*.

    ``eval`` runs the command in the shell itself. A syntax error in a special
    builtin makes dash drop the rest of the line, end marker included, unless
    ``command`` precedes it. zsh's ``command`` runs external programs only, so
    the shell picks the prefix. The space that opens the evaluated text keeps
    bash from reading a command that starts with ``-`` as an option.

    The line holds printable ASCII only. A line editor acts on a typed tab,
    newline or ``!``, so those, the other control characters and every byte
    outside ASCII reach the shell as octal escapes that ``printf %b`` decodes.

    Examples
    --------
    >>> print(*_run_line("ls", "0f").split("; "), sep="\n")
     printf '%s%s\n' libtmux-run- 0f-start
    $([ "${ZSH_VERSION+z}" ] || echo command) eval "$(printf %b ' ls')"
    printf '%s%s:%s:\n' libtmux-run- 0f-end "$?"

    >>> line = _run_line("echo 'a\tb' !", "0f")
    >>> print(line.split("; ")[1].partition(" eval ")[2])
    "$(printf %b ' echo '\''a\0011b'\'' \0041')"

    The line never holds a marker it asks the shell to print:

    >>> "libtmux-run-0f" in line
    False
    """
    encoded = "".join(
        {"\\": "\\\\", "'": "'\\''"}.get(char, char)
        if " " <= char <= "~" and char != "!"
        else "".join(f"\\0{byte:03o}" for byte in char.encode(errors="surrogateescape"))
        for char in command
    )
    return (
        f" printf '%s%s\\n' {_RUN_MARKER} {token}-start;"
        ' $([ "${ZSH_VERSION+z}" ] || echo command)'
        f" eval \"$(printf %b ' {encoded}')\";"
        f" printf '%s%s:%s:\\n' {_RUN_MARKER} {token}-end \"$?\""
    )


def _run_parse(rows: list[str], token: str) -> tuple[bool, int | None, list[str]]:
    """Return ``(started, exit_status, output)`` read from captured *rows*.

    *started* says whether the start marker is among *rows*. *exit_status* is
    ``None`` until the end marker is there. *output* holds the rows between
    the two, or every row from the start marker on while the command runs.

    Examples
    --------
    >>> rows = ["$ typed", "libtmux-run-0f-start", "a", "b", "libtmux-run-0f-end:7:"]
    >>> _run_parse(rows, "0f")
    (True, 7, ['a', 'b'])

    Output that does not end in a newline shares its row with the end marker:

    >>> _run_parse(["libtmux-run-0f-start", "tail" + "libtmux-run-0f-end:0:"], "0f")
    (True, 0, ['tail'])

    A command that is still running has no status yet:

    >>> _run_parse(["libtmux-run-0f-start", "a", "", ""], "0f")
    (True, None, ['a'])

    A typed line that was echoed but not run holds neither marker:

    >>> _run_parse([_run_line("true", "0f")], "0f")
    (False, None, [...])
    """
    start = f"{_RUN_MARKER}{token}-start"
    end = re.compile(re.escape(f"{_RUN_MARKER}{token}-end:") + r"(\d+):")
    first = max((i for i, row in enumerate(rows) if start in row), default=None)
    output = rows if first is None else rows[first + 1 :]
    for index, row in enumerate(output):
        found = end.search(row)
        if found is not None:
            partial = row[: found.start()]
            return (
                first is not None,
                int(found.group(1)),
                [*output[:index], *([partial] if partial else [])],
            )
    while output and not output[-1].strip():
        output = output[:-1]
    return first is not None, None, output


def _key_arguments(name: str, values: list[str] | tuple[str, ...]) -> tuple[str, ...]:
    """Validate separate key or copy-mode arguments before dispatch."""
    if not isinstance(values, (list, tuple)) or not all(
        isinstance(value, str) for value in values
    ):
        msg = f"{name} must be a list or tuple of strings"
        raise TypeError(msg)
    return tuple(values)


@dataclasses.dataclass()
class Pane(
    Obj,
    OptionsMixin,
    HooksMixin,
):
    """:term:`tmux(1)` :term:`Pane` [pane_manual]_.

    ``Pane`` instances can send commands directly to a pane, or traverse
    between linked tmux objects.

    **Reading it.** Every field is a tmux format token read when the pane was
    listed or last refreshed: ``""`` when tmux reports an empty value, and
    ``None`` when the listing did not request the token.
    :meth:`~libtmux.Pane.refresh` rewrites the fields in place and raises
    :exc:`~libtmux.exc.TmuxObjectDoesNotExist` when the pane has gone. The edge
    properties convert tmux's flags to bools.

    - Identity: :attr:`~libtmux.Pane.pane_id`, :attr:`~libtmux.Pane.id`
    - Position: :attr:`~libtmux.Pane.pane_index`, :attr:`~libtmux.Pane.index`
    - Size: :attr:`~libtmux.Pane.width`, :attr:`~libtmux.Pane.height`
    - Edges: :attr:`~libtmux.Pane.at_top`, :attr:`~libtmux.Pane.at_bottom`,
      :attr:`~libtmux.Pane.at_left`, :attr:`~libtmux.Pane.at_right`
    - Title: :attr:`~libtmux.Pane.title`
    - Re-read from tmux: :meth:`~libtmux.Pane.refresh`

    **Finding it.** :meth:`~libtmux.Pane.from_pane_id` asks tmux for one pane and
    raises :exc:`~libtmux.exc.TmuxObjectDoesNotExist` when it is not there.
    :meth:`~libtmux.Pane.from_env` returns the pane this process runs inside, read
    from ``$TMUX`` and ``$TMUX_PANE``, and raises :exc:`~libtmux.exc.NotInsideTmux`
    outside one.

    - By ID: :meth:`~libtmux.Pane.from_pane_id`
    - The pane you run inside: :meth:`~libtmux.Pane.from_env`
    - From a listing: :attr:`~libtmux.Server.panes`,
      :attr:`~libtmux.Window.panes`

    **Finding its parents.** Each access asks tmux.

    - Parents: :attr:`~libtmux.Pane.window`, :attr:`~libtmux.Pane.session`

    **Sending input.** :meth:`~libtmux.Pane.send_keys` presses Enter after a
    single string by default. Pass ``enter=False`` to omit it. Key sequences,
    hex bytes and client dispatch omit Enter unless you request it. A call
    without input requires ``reset``, ``repeat`` or ``copy_mode_cmd``.

    - Send keys: :meth:`~libtmux.Pane.send_keys`
    - Press Enter: :meth:`~libtmux.Pane.enter`
    - Run a command and get its exit status: :meth:`~libtmux.Pane.run`
    - Paste a buffer: :meth:`~libtmux.Pane.paste_buffer`
    - Send the prefix key: :meth:`~libtmux.Pane.send_prefix`

    **Reading output.** :meth:`~libtmux.Pane.capture_pane` returns a list with one
    string per row. ``start`` and ``end`` count from the first visible line, with
    negative numbers reaching into the history, ``-`` for the start of the history
    as ``start`` and for the end of the visible pane as ``end``. With ``to_buffer``
    it stores the capture in a tmux buffer and returns ``None``. A flag newer than
    the running tmux warns and is ignored.

    - Capture rows: :meth:`~libtmux.Pane.capture_pane`
    - Ask tmux for a format: :meth:`~libtmux.Pane.display_message`

    **Splitting and arranging.** :meth:`~libtmux.Pane.split` divides this exact
    pane, beneath it by default, and returns the new pane. Passing both ``size``
    and ``percentage`` raises :exc:`ValueError`. A resize takes an adjustment, a
    height and width, or zoom, and a height or width given as text must be digits
    or a percentage.

    - Split: :meth:`~libtmux.Pane.split`, :meth:`~libtmux.Pane.new_pane`
    - Resize: :meth:`~libtmux.Pane.resize`, :meth:`~libtmux.Pane.set_width`,
      :meth:`~libtmux.Pane.set_height`
    - Exchange two panes: :meth:`~libtmux.Pane.swap`
    - Move it into another window: :meth:`~libtmux.Pane.join`,
      :meth:`~libtmux.Pane.move`
    - Move it into a window of its own: :meth:`~libtmux.Pane.break_pane`
    - Make it active: :meth:`~libtmux.Pane.select`

    **Modes, pipes and history.** :meth:`~libtmux.Pane.pipe` copies the pane's
    output to a shell command, and stops piping when given no command.
    :meth:`~libtmux.Pane.clear_history` forgets the scrollback, and
    :meth:`~libtmux.Pane.reset` also resets the terminal state.

    - Copy mode: :meth:`~libtmux.Pane.copy_mode`
    - Pipe output: :meth:`~libtmux.Pane.pipe`
    - Scrollback and screen: :meth:`~libtmux.Pane.clear_history`,
      :meth:`~libtmux.Pane.clear`, :meth:`~libtmux.Pane.reset`
    - Title: :meth:`~libtmux.Pane.set_title`

    **Changing it.** :meth:`~libtmux.Pane.respawn` documents ``kill=True`` as
    required if the pane is still active. :meth:`~libtmux.Pane.kill` takes
    ``all_except`` to kill every other pane in the window instead.

    - Restart what it runs: :meth:`~libtmux.Pane.respawn`
    - Destroy it: :meth:`~libtmux.Pane.kill`

    **Options and hooks.** An option or hook call acts on the pane scope by
    default. The setters return the pane, so calls chain, and an unknown or
    invalid name raises :exc:`~libtmux.exc.OptionError` or one of its subclasses.

    - Options: :meth:`~libtmux.Pane.show_options`,
      :meth:`~libtmux.Pane.show_option`, :meth:`~libtmux.Pane.set_option`,
      :meth:`~libtmux.Pane.unset_option`
    - Hooks: :meth:`~libtmux.Pane.show_hooks`, :meth:`~libtmux.Pane.show_hook`,
      :meth:`~libtmux.Pane.set_hook`, :meth:`~libtmux.Pane.unset_hook`,
      :meth:`~libtmux.Pane.run_hook`

    Attributes
    ----------
    default_option_scope : OptionScope | None
        Scope :class:`~libtmux.options.OptionsMixin` falls back to when an
        option call leaves ``scope`` unset. ``OptionScope.Pane`` sends
        ``set-option`` and ``show-options`` with tmux's ``-p`` flag; ``None``
        sends no scope flag, which tmux resolves as session scope.
    default_hook_scope : OptionScope | None
        Scope :class:`~libtmux.hooks.HooksMixin` falls back to when a hook
        call leaves ``scope`` unset. ``OptionScope.Pane`` sends ``set-hook``
        and ``show-hooks`` with tmux's ``-p`` flag; ``None`` sends no scope
        flag, which tmux resolves as session scope.
    server : Server
        Server the pane was queried from, and the connection every command
        and refresh runs over.

    Examples
    --------
    >>> pane
    Pane(%1 Window(@1 1:..., Session($1 ...)))

    >>> pane in window.panes
    True

    >>> pane.window
    Window(@1 1:..., Session($1 ...))

    >>> pane.session
    Session($1 ...)

    The pane can be used as a context manager to ensure proper cleanup:

    >>> with window.split() as pane:
    ...     pane.send_keys('echo "Hello"')
    ...     # Do work with the pane
    ...     # Pane will be killed automatically when exiting the context

    Notes
    -----
    .. versionchanged:: 0.8
        Renamed from ``.tmux`` to ``.cmd``.

    References
    ----------
    .. [pane_manual] `tmux 3.7c manual, Windows and panes
       <https://libtmux.org/tmux/3.7c/manual/full/#WINDOWS_AND_PANES>`_.

           "Each window displayed by tmux may be split into one or more
           panes; each pane takes up a certain area of the display and is
           a separate terminal."

       Create a pane with `split-window
       <https://libtmux.org/tmux/3.7c/manual/split-window/>`_.
       `Upstream source
       <https://github.com/tmux/tmux/blob/3.7c/tmux.1#L1759-L1764>`_;
       `OpenBSD tmux(1) manual
       <https://man.openbsd.org/tmux.1#WINDOWS_AND_PANES>`_.
    """

    default_option_scope: OptionScope | None = OptionScope.Pane
    default_hook_scope: OptionScope | None = OptionScope.Pane
    server: Server

    def __enter__(self) -> Self:
        """Enter the context, returning self.

        Returns
        -------
        :class:`Pane`
            The pane instance
        """
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        exc_tb: types.TracebackType | None,
    ) -> None:
        """Exit the context, killing the pane if it exists.

        Parameters
        ----------
        exc_type : type[BaseException] | None
            The type of the exception that was raised
        exc_value : BaseException | None
            The instance of the exception that was raised
        exc_tb : types.TracebackType | None
            The traceback of the exception that was raised
        """
        if (
            self.pane_id is not None
            and len(self.window.panes.filter(pane_id=self.pane_id)) > 0
        ):
            self.kill()

    def refresh(self) -> None:
        """Refresh pane attributes from tmux.

        Scoped to this pane's own window (``list-panes -t %ID``), so tmux --
        not libtmux -- decides which session the pane belongs to. See
        :meth:`Pane.from_pane_id`.

        Raises
        ------
        ValueError
            When ``pane_id`` is unset. Surfaces a clear error under
            ``python -O``, where an ``assert`` would be stripped.
        :exc:`~libtmux.exc.TmuxObjectDoesNotExist`
            When the pane no longer exists.
        :exc:`~libtmux.exc.LibTmuxException`
            When tmux itself is unreachable.

        Examples
        --------
        >>> pane.refresh()
        >>> pane.pane_id
        '%1'
        """
        if self.pane_id is None:
            msg = "Pane must have a pane_id to refresh"
            raise ValueError(msg)
        return super()._refresh(
            obj_key="pane_id",
            obj_id=self.pane_id,
            list_extra_args=("-t", self.pane_id),
        )

    @classmethod
    def from_pane_id(cls, server: Server, pane_id: str) -> Pane:
        """Create Pane from existing pane_id.

        tmux's ``cmd_find`` routes a ``-t`` target by *sigil*, so a ``%``-id
        handed to ``list-panes`` resolves to that pane's window and lists it.
        Every row comes back stamped with the session tmux considers canonical
        for that window -- the most recently active one -- which is the same
        session ``display-message -t %ID '#{session_id}'`` reports. A window
        linked into several sessions therefore gets one authoritative answer
        instead of "whichever session sorted last".

        Parameters
        ----------
        server : :class:`~libtmux.server.Server`
            The tmux server holding the pane.
        pane_id : str
            Pane id, e.g. ``"%3"``.

        Returns
        -------
        :class:`Pane`

        Raises
        ------
        :exc:`~libtmux.exc.TmuxObjectDoesNotExist`
            When no such pane exists on a reachable server.
        :exc:`~libtmux.exc.LibTmuxException`
            When tmux itself is unreachable.

        Examples
        --------
        >>> Pane.from_pane_id(server=pane.server, pane_id=pane.pane_id)
        Pane(%1 Window(@1 1:..., Session($1 ...)))
        """
        pane = fetch_obj(
            obj_key="pane_id",
            obj_id=pane_id,
            server=server,
            list_cmd="list-panes",
            list_extra_args=("-t", pane_id),
        )
        return cls(server=server, **pane)

    @classmethod
    def from_env(cls, env: t.Mapping[str, str] | None = None) -> Pane:
        """Return the pane this process is running inside of.

        Reads ``$TMUX`` for the server's socket and ``$TMUX_PANE`` for the pane
        id, then asks tmux for the rest. The stale session id inside ``$TMUX``
        is never consulted, so the answer stays correct after the pane's window
        has been moved or linked elsewhere.

        Parameters
        ----------
        env : :class:`typing.Mapping`, optional
            Environment to read. Defaults to :data:`os.environ`, which is what
            a process running inside a pane wants; pass an explicit mapping to
            resolve on behalf of another pane.

        Returns
        -------
        :class:`Pane`

        Raises
        ------
        :exc:`~libtmux.exc.NotInsideTmux`
            When ``$TMUX`` or ``$TMUX_PANE`` is unset or malformed.
        :exc:`~libtmux.exc.TmuxObjectDoesNotExist`
            When the pane named by ``$TMUX_PANE`` is gone.
        :exc:`~libtmux.exc.LibTmuxException`
            When the server named by ``$TMUX`` is unreachable.

        Examples
        --------
        >>> socket_path = server.cmd(  # doctest: +HIDE
        ...     "display-message", "-p", "-t", pane.pane_id, "#{socket_path}"
        ... ).stdout[0]
        >>> env = {  # doctest: +HIDE
        ...     "TMUX": f"{socket_path},1,0",
        ...     "TMUX_PANE": pane.pane_id,
        ... }

        >>> Pane.from_env(env)
        Pane(%1 Window(@1 1:..., Session($1 ...)))

        >>> Pane.from_env(env).pane_id == pane.pane_id
        True

        Outside a pane there is nothing to resolve:

        >>> from libtmux import exc
        >>> try:
        ...     Pane.from_env({})
        ... except exc.NotInsideTmux as e:
        ...     print(e)
        Not inside a tmux pane: $TMUX is unset or empty

        .. versionadded:: 0.62
        """
        from libtmux.server import Server

        return cls.from_pane_id(
            server=Server.from_env(env),
            pane_id=pane_id_from_env(env),
        )

    #
    # Relations
    #
    @property
    def window(self) -> Window:
        """Parent window of pane."""
        assert isinstance(self.window_id, str)
        from libtmux.window import Window

        return Window.from_window_id(server=self.server, window_id=self.window_id)

    @property
    def session(self) -> Session:
        """Parent session of pane."""
        return self.window.session

    """
    Commands (pane-scoped)
    """

    def cmd(
        self,
        cmd: str,
        *args: StrPath | int,
        target: str | int | None = None,
        timeout: float | _UnsetType | None = _UNSET,
    ) -> tmux_cmd:
        """Execute tmux subcommand within pane context.

        Automatically binds target by adding  ``-t`` for object's pane ID to the
        command. Pass ``target`` to keyword arguments to override.

        Examples
        --------
        >>> pane.cmd('split-window', '-P').stdout[0]
        'libtmux...:...'

        From raw output to an enriched `Pane` object:

        >>> Pane.from_pane_id(pane_id=pane.cmd(
        ... 'split-window', '-P', '-F#{pane_id}').stdout[0], server=pane.server)
        Pane(%... Window(@... ...:..., Session($1 libtmux_...)))

        Parameters
        ----------
        target : str, optional
            Optional custom target override. By default, the target is the pane ID.
        timeout : float or None, optional
            Positive finite seconds for this command, or ``None`` to wait
            indefinitely. When omitted, inherits :attr:`Server.timeout`.
            Expiry kills and reaps the spawned tmux client and raises
            :exc:`~libtmux.exc.TmuxCommandTimeout`.

        Returns
        -------
        :meth:`server.cmd`

        Raises
        ------
        :exc:`~libtmux.exc.TmuxCommandTimeout`
            When the effective timeout elapses before the client exits.
        TypeError
            When *timeout* is neither ``int``, ``float``, nor ``None``.
        ValueError
            When *timeout* is non-positive, ``NaN``, or infinite.
        NotImplementedError
            When *timeout* is explicitly provided and a custom
            :meth:`Server.cmd` lacks an explicit ``timeout`` parameter.

        Notes
        -----
        .. versionchanged:: 0.70.0

           Added ``timeout``.
        """
        from libtmux.server import _dispatch_scoped_cmd

        if target is None:
            target = self.pane_id

        return _dispatch_scoped_cmd(
            self.server,
            cmd,
            *args,
            target=target,
            timeout=timeout,
        )

    """
    Commands (tmux-like)
    """

    def resize(
        self,
        /,
        # Adjustments
        adjustment_direction: ResizeAdjustmentDirection | None = None,
        adjustment: int | None = None,
        # Manual
        height: str | int | None = None,
        width: str | int | None = None,
        # Zoom
        zoom: bool | None = None,
        # Mouse
        mouse: bool | None = None,
        # Optional flags
        trim_below: bool | None = None,
    ) -> Pane:
        """Resize tmux pane.

        Parameters
        ----------
        adjustment_direction : ResizeAdjustmentDirection, optional
            direction to adjust, ``Up``, ``Down``, ``Left``, ``Right``.
        adjustment : ResizeAdjustmentDirection, optional

        height : int, optional
            ``resize-pane -y`` dimensions
        width : int, optional
            ``resize-pane -x`` dimensions

        zoom : bool
            expand pane

        mouse : bool
            resize via mouse

        trim_below : bool
            trim below cursor

        Raises
        ------
        :exc:`exc.LibTmuxException`,
        :exc:`exc.PaneAdjustmentDirectionRequiresAdjustment`,
        :exc:`exc.RequiresDigitOrPercentage`

        Returns
        -------
        :class:`Pane`

        Notes
        -----
        Three types of resizing are available:

        1. Adjustments: ``adjustment_direction`` and ``adjustment``.
        2. Manual resizing: ``height`` and / or ``width``.
        3. Zoom / Unzoom: ``zoom``.
        """
        tmux_args: tuple[str, ...] = ()

        # Adjustments
        if adjustment_direction:
            if adjustment is None:
                raise exc.PaneAdjustmentDirectionRequiresAdjustment
            tmux_args += (
                f"{RESIZE_ADJUSTMENT_DIRECTION_FLAG_MAP[adjustment_direction]}",
                str(adjustment),
            )
        elif height or width:
            # Manual resizing
            if height:
                if (
                    isinstance(height, str)
                    and not height.isdigit()
                    and not height.endswith("%")
                ):
                    raise exc.RequiresDigitOrPercentage
                tmux_args += (f"-y{height}",)

            if width:
                if (
                    isinstance(width, str)
                    and not width.isdigit()
                    and not width.endswith("%")
                ):
                    raise exc.RequiresDigitOrPercentage
                tmux_args += (f"-x{width}",)
        elif zoom:
            # Zoom / Unzoom
            tmux_args += ("-Z",)
        elif mouse:
            tmux_args += ("-M",)

        if trim_below:
            tmux_args += ("-T",)

        proc = self.cmd("resize-pane", *tmux_args)

        raise_if_stderr(proc, "resize-pane")

        self.refresh()
        return self

    @t.overload
    def capture_pane(
        self,
        start: t.Literal["-"] | int | None = ...,
        end: t.Literal["-"] | int | None = ...,
        *,
        escape_sequences: bool = ...,
        escape_non_printable: bool = ...,
        join_wrapped: bool = ...,
        preserve_trailing: bool = ...,
        trim_trailing: bool = ...,
        alternate_screen: bool = ...,
        quiet: bool = ...,
        mode_screen: bool = ...,
        pending: bool = ...,
        hyperlinks: bool = ...,
        line_numbers: bool = ...,
        line_flags: bool = ...,
        to_buffer: str,
    ) -> None: ...

    @t.overload
    def capture_pane(
        self,
        start: t.Literal["-"] | int | None = ...,
        end: t.Literal["-"] | int | None = ...,
        *,
        escape_sequences: bool = ...,
        escape_non_printable: bool = ...,
        join_wrapped: bool = ...,
        preserve_trailing: bool = ...,
        trim_trailing: bool = ...,
        alternate_screen: bool = ...,
        quiet: bool = ...,
        mode_screen: bool = ...,
        pending: bool = ...,
        hyperlinks: bool = ...,
        line_numbers: bool = ...,
        line_flags: bool = ...,
        to_buffer: None = ...,
    ) -> list[str]: ...

    def capture_pane(
        self,
        start: t.Literal["-"] | int | None = None,
        end: t.Literal["-"] | int | None = None,
        *,
        escape_sequences: bool = False,
        escape_non_printable: bool = False,
        join_wrapped: bool = False,
        preserve_trailing: bool = False,
        trim_trailing: bool = False,
        alternate_screen: bool = False,
        quiet: bool = False,
        mode_screen: bool = False,
        pending: bool = False,
        hyperlinks: bool = False,
        line_numbers: bool = False,
        line_flags: bool = False,
        to_buffer: str | None = None,
    ) -> list[str] | None:
        r"""Capture text from pane.

        ``$ tmux capture-pane`` to pane.
        ``$ tmux capture-pane -S -10`` to pane.
        ``$ tmux capture-pane -E 3`` to pane.
        ``$ tmux capture-pane -S - -E -`` to pane.

        Parameters
        ----------
        start : str | int, optional
            Specify the starting line number.
            Zero is the first line of the visible pane.
            Positive numbers are lines in the visible pane.
            Negative numbers are lines in the history.
            ``-`` is the start of the history.
            Default: None
        end : str | int, optional
            Specify the ending line number.
            Zero is the first line of the visible pane.
            Positive numbers are lines in the visible pane.
            Negative numbers are lines in the history.
            ``-`` is the end of the visible pane.
            Default: None
        escape_sequences : bool, optional
            Include ANSI escape sequences for text and background attributes
            (``-e`` flag). Useful for capturing colored output.
            Default: False
        escape_non_printable : bool, optional
            Escape non-printable characters as octal ``\\xxx`` format
            (``-C`` flag). Useful for binary-safe capture.
            Default: False
        join_wrapped : bool, optional
            Join wrapped lines and preserve trailing spaces (``-J`` flag).
            Lines that were wrapped by tmux will be joined back together.
            Default: False
        preserve_trailing : bool, optional
            Preserve trailing spaces at each line's end (``-N`` flag).
            Default: False
        trim_trailing : bool, optional
            Trim trailing positions with no characters (``-T`` flag).
            Only includes characters up to the last used cell.
            Requires tmux 3.4+. If used with tmux < 3.4, a warning
            is issued and the flag is ignored.
            Default: False
        alternate_screen : bool, optional
            Capture from the alternate screen (``-a`` flag).
            Default: False

            .. versionadded:: 0.56
        quiet : bool, optional
            Suppress errors silently (``-q`` flag).
            Default: False

            .. versionadded:: 0.56
        mode_screen : bool, optional
            Capture from the mode screen (e.g. copy mode) instead of the
            pane (``-M`` flag). Requires tmux 3.6+.
            Default: False

            .. versionadded:: 0.56
        pending : bool, optional
            Capture *pending output* — the bytes tmux has read from the
            pane but not yet committed to the terminal (``-P`` flag).
            These are bytes that begin an incomplete escape sequence
            and are still pending the parser's ground state (tmux's
            ``input_pending()`` / ``since_ground`` buffer), distinct
            from the default capture (the pane's screen history).
            Useful for diagnosing programs whose output stalls
            mid-sequence.
            Default: False

            .. versionadded:: 0.57
        hyperlinks : bool, optional
            Capture only hyperlink targets in the selected lines (``-H``
            flag). Requires tmux 3.7+. If used with tmux < 3.7, a warning
            is issued and the flag is ignored.
            Default: False
        line_numbers : bool, optional
            Prefix each captured line with its line number (``-L`` flag).
            Requires tmux 3.7+. If used with tmux < 3.7, a warning is issued
            and the flag is ignored.
            Default: False
        line_flags : bool, optional
            Prefix each captured line with its flags, e.g. ``H`` for a line
            with a hyperlink (``-F`` flag). Requires tmux 3.7+. If used with
            tmux < 3.7, a warning is issued and the flag is ignored.
            Default: False
        to_buffer : str, optional
            Write the capture into the named tmux buffer (``-b`` flag)
            instead of returning it. When set, ``-p`` is omitted and
            the wrapper returns ``None``.

            .. versionadded:: 0.56

        Returns
        -------
        list[str] or None
            Captured pane content, or ``None`` when *to_buffer* is set.

        Examples
        --------
        Wait for the shell to print the result and its next prompt. A
        successful send alone tells you only that tmux accepted the input.

        >>> from libtmux.test.retry import retry_until
        >>> pane = window.split(shell="sh")
        >>> _ = retry_until(lambda: pane.capture_pane() == ["$"])
        >>> pane.send_keys('echo "Hello world"')
        >>> _ = retry_until(lambda: pane.capture_pane()[-2:] == ["Hello world", "$"])
        >>> pane.capture_pane()
        ['$ echo "Hello world"', 'Hello world', '$']

        >>> print(chr(10).join(pane.capture_pane()))
        $ echo "Hello world"
        Hello world
        $
        """
        cmd = ["capture-pane"]
        if to_buffer is not None:
            cmd.extend(["-b", to_buffer])
        else:
            cmd.append("-p")
        if start is not None:
            cmd.extend(["-S", str(start)])
        if end is not None:
            cmd.extend(["-E", str(end)])
        if escape_sequences:
            cmd.append("-e")
        if escape_non_printable:
            cmd.append("-C")
        if join_wrapped:
            cmd.append("-J")
        if preserve_trailing:
            cmd.append("-N")
        if trim_trailing:
            if has_gte_version(
                capability_since("capture-trim-blank-cells"),
                tmux_bin=self.server.tmux_bin,
            ):
                cmd.append("-T")
            else:
                warnings.warn(
                    "trim_trailing requires tmux 3.4+, ignoring",
                    stacklevel=2,
                )
        if alternate_screen:
            cmd.append("-a")
        if quiet:
            cmd.append("-q")
        if mode_screen:
            if has_gte_version(
                capability_since("capture-mode-screen"), tmux_bin=self.server.tmux_bin
            ):
                cmd.append("-M")
            else:
                warnings.warn(
                    "mode_screen requires tmux 3.6+, ignoring",
                    stacklevel=2,
                )
        if pending:
            cmd.append("-P")
        if hyperlinks:
            if has_gte_version(
                capability_since("capture-line-flags"), tmux_bin=self.server.tmux_bin
            ):
                cmd.append("-H")
            else:
                warnings.warn(
                    "hyperlinks requires tmux 3.7+, ignoring",
                    stacklevel=2,
                )
        if line_numbers:
            if has_gte_version(
                capability_since("capture-line-flags"), tmux_bin=self.server.tmux_bin
            ):
                cmd.append("-L")
            else:
                warnings.warn(
                    "line_numbers requires tmux 3.7+, ignoring",
                    stacklevel=2,
                )
        if line_flags:
            if has_gte_version(
                capability_since("capture-line-flags"), tmux_bin=self.server.tmux_bin
            ):
                cmd.append("-F")
            else:
                warnings.warn(
                    "line_flags requires tmux 3.7+, ignoring",
                    stacklevel=2,
                )
        proc = self.cmd(*cmd)
        # Only a missing pane raises here: other stderr, such as "no alternate
        # screen", has always returned an empty capture.
        if _is_target_not_found_error("\n".join(proc.stderr)):
            raise_if_stderr(proc, "capture-pane")
        if to_buffer is not None:
            return None
        return proc.stdout

    def send_keys(
        self,
        cmd: str | None = None,
        enter: bool | None = _ENTER_DEFAULT,
        suppress_history: bool | None = False,
        literal: bool | None = False,
        reset: bool | None = None,
        copy_mode_cmd: str | None = None,
        repeat: int | Format | None = None,
        expand_formats: bool | None = None,
        hex_keys: bool | None = None,
        target_client: str | None = None,
        key_name: bool | None = None,
        *,
        keys: list[str] | tuple[str, ...] | None = None,
        copy_mode_args: list[str] | tuple[str, ...] | None = None,
    ) -> None:
        r"""Send text or a named key with ``tmux send-keys``.

        tmux looks up a key name such as ``C-a`` before treating the string
        as text. Pass ``literal=True`` to type the three characters. Pass
        ``enter=False`` to leave the input at the prompt.

        Parameters
        ----------
        cmd : str | None, optional
            A single key or string. Omit it to reset the terminal, set a
            copy-mode count or run a copy-mode command.

            .. versionchanged:: 0.57

               Now optional. ``None`` triggers tmux's flag-only path.
        enter : bool, optional
            Press Enter after a successful send. Defaults to true for
            ordinary strings and false for *keys*, hex bytes and client dispatch.
            A requested Enter follows the same route. If a binding detaches
            its client, the check before Enter can raise after the first
            key has run. A flag-only call or copy-mode command never adds Enter.
        suppress_history : bool, optional
            Prepend a space to command to suppress shell history, default False.

            .. versionchanged:: 0.14

               Default changed from True to False.
        literal : bool, optional
            Type key names such as ``Enter`` as text. Set ``enter=False`` to
            omit the final Enter keypress.
        reset : bool, optional
            Reset terminal state before sending keys (``-R`` flag).

            .. versionadded:: 0.56
        copy_mode_cmd : str, optional
            Run a copy-mode command (``-X``) with *copy_mode_args*. This
            ignores *cmd*, including the old empty placeholder for
            ``cancel``. See :ref:`sending-format-values`.

            .. versionadded:: 0.56
        repeat : int or Format, optional
            Repeat the input (``-N``). An integer works on tmux 3.3a. From
            tmux 3.4, pass a :class:`~libtmux.Format` to have the daemon
            compute the count. Without a key, this sends no ordinary
            input and can set the next copy-mode command's count.

            .. versionadded:: 0.56
        expand_formats : bool, optional
            Pass ``-F`` to tmux. Ordinary input such as ``#{pane_id}`` stays
            unchanged with either setting of *literal*. To type a computed
            value, render it with :meth:`display_message` and
            ``get_text=True`` first.

            .. versionadded:: 0.56
        hex_keys : bool, optional
            Send keys as hex values (``-H`` flag). Separate bytes with
            whitespace, e.g. ``"41 42"``. Each byte is a separate argument.

            .. versionadded:: 0.56
        target_client : str, optional
            Select an attached client by name or tty (``-c``). For ordinary
            keys this also selects client key dispatch (``-K``). For a
            copy-mode command it supplies the client context. If two
            clients share a tty, tmux chooses the first match. Use
            *key_name* alone for the current client. A suspended client
            can remain the first match while hidden from ``list-clients``.
            A session using the same tty spelling can make the target
            ambiguous; rename that session before dispatch.

            .. versionadded:: 0.56
        key_name : bool, optional
            Route keys through the current client's key table (``-K``).
            Choose a specific client with *target_client*. Ordinary key
            names work without this flag. Earlier versions of libtmux
            warned and sent the key to the pane on tmux 3.3a.

            .. versionadded:: 0.56
        keys : list or tuple of str, optional
            Send separate keys in one command. For example, ``("C-a", "C-b")``
            sends two control keys. Use *keys* without *cmd* or *copy_mode_cmd*.
            With *hex_keys*, supply one hex byte per element.
        copy_mode_args : list or tuple of str, optional
            Arguments following *copy_mode_cmd*. Pass a search term as a
            single element, even if it contains spaces or starts with a
            dash. libtmux adds the search delimiter where tmux needs it.

        Raises
        ------
        :exc:`~libtmux.exc.VersionTooLow`
            If the connected daemon predates tmux 3.4 and the call needs
            client dispatch, a target client or a formatted repeat count.
        :exc:`~libtmux.exc.TmuxTransportError`
            If tmux exits successfully without confirming the destination.
            Check the pane and client before retrying.
        :exc:`~libtmux.exc.LibTmuxException`
            If no attached client matches the request or a tmux command
            fails, for example because the server exited. A failed send
            skips Enter.
        ValueError
            If an argument contains a NUL byte, or the call supplies no
            input or operation. Also raised if the call requests client
            key dispatch for a copy-mode command or disables dispatch
            while targeting a client for ordinary input. An empty *keys*
            sequence or combining it with another input also raises.
            *copy_mode_args* requires *copy_mode_cmd*. ``cancel`` takes
            no arguments.
        TypeError
            If *repeat* is neither an integer nor a Format, or *keys*
            or *copy_mode_args* is not a list or tuple of strings.

        Examples
        --------
        Stage a command, then run it. Wait for the output before reading it.

        >>> from libtmux.test.retry import retry_until
        >>> pane = window.split(shell="sh")
        >>> _ = retry_until(lambda: pane.capture_pane() == ["$"])
        >>> pane.send_keys('echo "Hello world"', enter=False)
        >>> _ = retry_until(lambda: pane.capture_pane() == ['$ echo "Hello world"'])
        >>> _ = pane.enter()
        >>> _ = retry_until(lambda: pane.capture_pane()[-2:] == ["Hello world", "$"])
        >>> print('\n'.join(pane.capture_pane()))  # doctest: +NORMALIZE_WHITESPACE
        $ echo "Hello world"
        Hello world
        $

        Type two letters, then reset the terminal without pressing Enter.

        >>> pane.send_keys("w", repeat=2, enter=False)
        >>> pane.send_keys(reset=True)
        """
        if keys is not None:
            keys = _key_arguments("keys", keys)
            if not keys or cmd is not None or copy_mode_cmd is not None:
                msg = "keys must be nonempty and used without cmd or copy_mode_cmd"
                raise ValueError(msg)
        operands: tuple[str, ...] = ()
        if copy_mode_args is not None:
            if copy_mode_cmd is None:
                msg = "copy_mode_args requires copy_mode_cmd"
                raise ValueError(msg)
            operands = _key_arguments("copy_mode_args", copy_mode_args)
            if copy_mode_cmd == "cancel" and operands:
                msg = "cancel takes no arguments"
                raise ValueError(msg)

        has_keys = cmd is not None or keys is not None
        if not has_keys and copy_mode_cmd is None and not reset and repeat is None:
            msg = (
                "send_keys(cmd=None) requires at least one of: "
                "reset=True, repeat=N, copy_mode_cmd=..."
            )
            raise ValueError(msg)
        if repeat is not None and (
            isinstance(repeat, bool) or not isinstance(repeat, (int, Format))
        ):
            msg = "repeat must be an integer or Format"
            raise TypeError(msg)

        use_client = bool(key_name) or target_client is not None
        route_keys = use_client and copy_mode_cmd is None
        if key_name and copy_mode_cmd is not None:
            msg = "key_name cannot route a copy-mode command"
            raise ValueError(msg)
        if route_keys and key_name is False:
            msg = "target_client requires client key dispatch"
            raise ValueError(msg)

        daemon = None
        client_args: tuple[str, ...] = ()
        client_check = ""
        if use_client or isinstance(repeat, Format):
            daemon = self.server._get_daemon()
            if isinstance(repeat, Format):
                daemon.require("send-keys-repeat-format")
            if use_client:
                daemon.require("send-keys-client")
                client = self.server._require_client(
                    target_client,
                    pid=daemon.current_client_pid if target_client is None else None,
                )
                daemon = daemon._replace(client=client)
                if route_keys:
                    client_args += ("-K",)
                if client[0] is not None:
                    client_args += ("-c", client[0])
                    if route_keys and has_keys:
                        # A suspended client can match -c but disappear from
                        # list-clients. Check the PID that send-keys sees.
                        # An invalid count stops it before the first key.
                        client_check = "#{?#{==:#{client_pid}," + client[1] + "},,x}"

        tmux_args = client_args
        if reset:
            tmux_args += ("-R",)
        if expand_formats:
            tmux_args += ("-F",)
        if hex_keys:
            tmux_args += ("-H",)
        if literal:
            tmux_args += ("-l",)
        if repeat is not None or client_check:
            count = str(repeat) if repeat is not None else "1"
            tmux_args += ("-N", client_check + count)

        if copy_mode_cmd is not None:
            if (
                copy_mode_cmd.startswith(("search-forward", "search-backward"))
                and len(operands) == 1
                and operands[0].startswith("-")
            ):
                # Older tmux silently ignores a search with the extra delimiter.
                daemon = daemon or self.server._get_daemon()
                if daemon.supports("send-keys-copy-mode-options"):
                    operands = ("--", *operands)
            tmux_args += ("-X", copy_mode_cmd, *operands)
        elif keys is not None:
            prefix = (" ",) if suppress_history and not hex_keys else ()
            tmux_args += ("--", *prefix, *keys)
        elif cmd is not None:
            text = " " + cmd if suppress_history else cmd
            # tmux reads one byte per argument under -H.
            words = text.split() if hex_keys else [text]
            tmux_args += ("--", *_key_arguments("cmd", words))

        self._send_keys(*tmux_args, daemon=daemon)
        if enter is _ENTER_DEFAULT:
            enter = keys is None and not hex_keys and not route_keys
        if enter and copy_mode_cmd is None and has_keys:
            if client_check:
                client_args += ("-N", client_check + "1")
            self._send_keys(*client_args, "Enter", daemon=daemon)

    def _send_keys(self, *args: str, daemon: Daemon | None = None) -> None:
        """Keep a checked send and any following Enter on the same server."""
        if daemon is not None:
            target = ("-t", self.pane_id) if self.pane_id is not None else ()
            self.server._cmd_on_daemon(daemon, "send-keys", *target, *args)
            return
        proc = self.cmd("send-keys", *(escape_trailing_separator(arg) for arg in args))
        _raise_if_command_failed(proc, "send-keys")

    def run(self, command: str, *, timeout: float | None = None) -> CommandResult:
        r"""Run one command in the pane's shell and return how it ended.

        The command is typed into the shell already running in the pane, so
        ``cd``, exported variables and an activated virtualenv last into the
        next call. ``run`` returns once that shell reports the command's exit
        status. The pane must be at the prompt of a POSIX shell: ``sh``,
        ``bash`` and ``zsh`` are tested.

        Parameters
        ----------
        command : str
            A command line for the pane's shell, of one or more lines. The
            shell passes it to ``eval``, so a syntax error or an unclosed
            quote comes back as a nonzero ``exit_status``. An empty command
            reports ``0``.
        timeout : float, optional
            Seconds to wait for the command to finish. ``None`` (the default)
            waits indefinitely.

        Returns
        -------
        CommandResult
            The exit status and the output. A nonzero status is a result,
            not an exception.

        Raises
        ------
        :exc:`~libtmux.exc.PaneRunTimeout`
            The command has not finished after *timeout* seconds. ``run``
            first sends ``C-c`` to the pane, which interrupts whatever is in
            its foreground. The shell gives up the command and the rest of
            the typed line, and the pane takes the next call. A program that
            ignores the interrupt keeps the pane until it ends. ``started``
            is ``False`` when the shell never ran the line.
        :exc:`~libtmux.exc.UnsupportedShell`
            The pane's foreground program is ``fish``, ``csh``, ``tcsh``,
            ``nu``, ``elvish``, ``ion``, ``pwsh`` or ``xonsh``. Nothing is
            typed.
        :exc:`~libtmux.exc.PaneError`
            The pane is dead, is in a mode such as copy mode, has its input
            disabled or has ``synchronize-panes`` on, and nothing is typed.
            Also raised when the pane's shell exits before the command
            reports, as after ``exit``, and ``remain-on-exit`` kept the pane.
        :exc:`~libtmux.exc.TmuxObjectDoesNotExist`
            The pane does not exist, or closed before the command reported.
        :exc:`~libtmux.exc.LibTmuxException`
            tmux refuses the typed line as too long, at about 16 kilobytes.
            Nothing is typed.
        TypeError
            *timeout* is neither ``int``, ``float``, nor ``None``.
        ValueError
            *timeout* is not a positive finite number, or *command* holds a
            NUL byte.

        Notes
        -----
        ``run`` types one line that prints a start marker, evaluates the
        command, and prints an end marker with ``$?``. It then reads the
        pane at a short, growing interval until the end marker is there: a
        polling wait, which needs nothing from the shell but ``printf`` and
        ``eval``. The shell does not have to reach the tmux server. Each
        marker is printed from two halves, so the echo of the typed line
        never matches one. The typed line and both markers stay on the
        pane's screen.

        The line is added to whatever is already on the shell's input line,
        and starts with a space, which keeps it out of the history of a
        shell set up to skip such lines. ``run`` cannot tell a prompt from a
        program reading input: a line typed at an editor or a REPL is that
        program's input, and a busy shell runs it when it is free.

        A shell without a line editor, such as ``dash``, reads through the
        terminal's line buffer, which holds 4096 bytes on Linux. A longer
        line never starts there, and without *timeout* the call does not
        return.

        Only the timeout interrupts the command. A call that ends on another
        exception leaves it running in the pane. Call ``run`` on a pane from
        one thread at a time.

        .. versionadded:: 0.71

        Examples
        --------
        >>> pane = window.split(shell="sh")
        >>> result = pane.run("echo hello")
        >>> result.exit_status, result.output
        (0, 'hello')

        A failing command is a result. Shell state lasts into the next call:

        >>> pane.run("cd /; sh -c 'exit 7'").exit_status
        7
        >>> pane.run("pwd").output
        '/'

        A command that runs past *timeout* is interrupted, and the pane takes
        the next command:

        >>> try:
        ...     pane.run("echo before; sleep 30", timeout=1)
        ... except exc.PaneRunTimeout as error:
        ...     print(error.output)
        before
        >>> pane.run("echo after").output
        'after'
        """
        seconds = _validate_timeout(timeout)
        if "\0" in command:
            msg = "command must not contain a NUL byte"
            raise ValueError(msg)
        pane_id = str(self.pane_id)
        fields = (
            "pane_dead",
            "pane_in_mode",
            "pane_input_off",
            "synchronize-panes",
            "history_size",
            "pane_current_command",
        )
        proc = self.cmd(
            "display-message",
            "-p",
            FORMAT_SEPARATOR.join(f"#{{{field}}}" for field in fields),
        )
        raise_if_stderr(proc, "display-message")
        # tmux prints empty fields for a pane that is gone; send-keys reports it.
        dead, in_mode, input_off, synchronized, history_size, shell = (
            proc.stdout[0].split(FORMAT_SEPARATOR) if proc.stdout else [""] * 6
        )
        if dead == "1":
            msg = f"pane {pane_id} is dead"
            raise exc.PaneError(msg)
        if in_mode not in {"", "0"} or input_off == "1":
            msg = f"pane {pane_id} is in a mode or has its input disabled"
            raise exc.PaneError(msg)
        if synchronized == "1":
            msg = f"pane {pane_id} has synchronize-panes on"
            raise exc.PaneError(msg)
        if shell in _RUN_UNSUPPORTED_SHELLS:
            raise exc.UnsupportedShell(shell, pane_id)

        token = secrets.token_hex(8)
        deadline = None if seconds is None else time.monotonic() + seconds
        self.send_keys(_run_line(command, token), literal=True)
        seen = int(history_size or 0)
        interval = _RUN_POLL_START
        while True:
            rows, gone, size = self._run_capture(f"-{_RUN_POLL_HISTORY}")
            started, status, output = _run_parse(rows, token)
            expired = deadline is not None and time.monotonic() >= deadline
            if (
                # Rows left the polled window, or tmux trimmed the history.
                not 0 <= size - seen <= _RUN_POLL_HISTORY
                or (status is not None and not started)
                or (status is None and (expired or gone))
            ):
                rows, gone, size = self._run_capture("-")
                started, status, output = _run_parse(rows, token)
            seen = size
            if status is not None:
                return CommandResult(
                    command=command,
                    exit_status=status,
                    output="\n".join(output),
                    output_complete=started,
                )
            if gone:
                msg = f"pane {pane_id} died before the command finished"
                raise exc.PaneError(msg)
            if expired:
                assert seconds is not None
                self.send_keys("C-c", enter=False)
                raise exc.PaneRunTimeout(
                    command,
                    seconds,
                    output="\n".join(output) if started else "",
                    started=started,
                )
            left = interval if deadline is None else deadline - time.monotonic()
            time.sleep(max(min(interval, left), 0))
            interval = min(interval * 2, _RUN_POLL_CAP)

    def _run_capture(self, start: str) -> tuple[list[str], bool, int]:
        """Read the pane's rows from line *start* on.

        Returns the rows, whether the pane is dead, and its history size.
        """
        proc = self.cmd(
            "capture-pane",
            "-p",
            "-J",
            "-S",
            start,
            ";",
            "display-message",
            "-p",
            "-t",
            str(self.pane_id),
            f"#{{pane_dead}}{FORMAT_SEPARATOR}#{{history_size}}",
        )
        _raise_if_command_failed(proc, "capture-pane")
        dead, _, size = proc.stdout[-1].partition(FORMAT_SEPARATOR)
        return proc.stdout[:-1], dead != "0", int(size or 0)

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
        update_pane: bool | None = ...,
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
        update_pane: bool | None = ...,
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
        update_pane: bool | None = None,
    ) -> list[str] | None:
        """Display message to pane.

        Displays a message in target-client status line.
        The ``get_text=False`` path renders in the status line and is not
        programmatically verifiable; only ``get_text=True`` returns output.

        Parameters
        ----------
        cmd : str or Format
            Special parameters to request from pane.
            tmux expands it as a format either way; a :class:`~libtmux.Format`
            keeps text added to it literal, as in
            ``Format("Saved: ") + filename``.
        get_text : bool, optional
            Returns only text without displaying a message in
            target-client status line.
        format_string : str, optional
            Format string for output (``-F`` flag).

            .. versionadded:: 0.56
        all_formats : bool, optional
            List all format variables (``-a`` flag).

            .. versionadded:: 0.56
        verbose : bool, optional
            Show format variable types (``-v`` flag).

            .. versionadded:: 0.56
        no_expand : bool, optional
            Suppress format expansion; output is returned as a literal string
            (``-l`` flag). Requires tmux 3.4+.

            .. versionadded:: 0.56
        target_client : str, optional
            Target client (``-c`` flag).

            .. versionadded:: 0.56
        delay : int, optional
            Display time in milliseconds (``-d`` flag).

            .. versionadded:: 0.56
        notify : bool, optional
            Do not wait for input (``-N`` flag).

            .. versionadded:: 0.56
        update_pane : bool, optional
            Allow the pane to keep updating while the message is displayed
            (``-C`` flag). By default tmux freezes the pane while a status
            message is shown. Requires tmux 3.6+ (introduced upstream by
            commit ``80eb460f``).

            .. versionadded:: 0.56

        Returns
        -------
        list[str] | None
            Message output if get_text is True, otherwise None.

        Notes
        -----
        Stderr from tmux is reported via :func:`warnings.warn`, not raised.
        Callers that want to escalate to an exception can wrap the call in
        :func:`warnings.catch_warnings` with ``filterwarnings("error")``.

        .. versionchanged:: 0.57
           Reports stderr via :func:`warnings.warn` instead of raising.
        """
        tmux_args: tuple[str, ...] = ()

        if get_text:
            tmux_args += ("-p",)

        if all_formats:
            tmux_args += ("-a",)

        if verbose:
            tmux_args += ("-v",)

        if no_expand:
            if has_gte_version("3.4", tmux_bin=self.server.tmux_bin):
                tmux_args += ("-l",)
            else:
                warnings.warn(
                    "no_expand requires tmux 3.4+, ignoring",
                    stacklevel=2,
                )

        if notify:
            tmux_args += ("-N",)

        if update_pane:
            if has_gte_version("3.6", tmux_bin=self.server.tmux_bin):
                tmux_args += ("-C",)
            else:
                warnings.warn(
                    "update_pane requires tmux 3.6+, ignoring",
                    stacklevel=2,
                )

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

    def kill(
        self,
        all_except: bool | None = None,
    ) -> None:
        """Kill :class:`Pane`.

        ``$ tmux kill-pane``.

        Examples
        --------
        Kill a pane:

        >>> pane_1 = pane.split()

        >>> pane_1 in window.panes
        True

        >>> pane_1.kill()

        >>> pane_1 not in window.panes
        True

        Kill all panes except the current one:

        >>> pane.window.resize(height=100, width=100)
        Window(@1 1...)

        >>> one_pane_to_rule_them_all = pane.split()

        >>> other_panes = pane.split(
        ...     ), pane.split()

        >>> all([p in window.panes for p in other_panes])
        True

        >>> one_pane_to_rule_them_all.kill(all_except=True)

        >>> all([p not in window.panes for p in other_panes])
        True

        >>> one_pane_to_rule_them_all in window.panes
        True
        """
        flags: tuple[str, ...] = ()

        if all_except:
            flags += ("-a",)

        proc = self.cmd(
            "kill-pane",
            *flags,
        )

        raise_if_stderr(proc, "kill-pane")

        logger.info(
            "other panes killed" if all_except else "pane killed",
            extra=object_extra(
                "kill-pane",
                socket=self.server.socket_path or self.server.socket_name,
                pane=self.pane_id,
                target=self.pane_id,
            ),
        )

    """
    Commands ("climber"-helpers)

    These are commands that climb to the parent scope's methods with
    additional scoped window info.
    """

    def select(
        self,
        *,
        direction: ResizeAdjustmentDirection | None = None,
        last: bool | None = None,
        keep_zoom: bool | None = None,
        mark: bool | None = None,
        clear_mark: bool | None = None,
        disable_input: bool | None = None,
        enable_input: bool | None = None,
    ) -> Pane:
        """Select pane.

        Parameters
        ----------
        direction : ResizeAdjustmentDirection, optional
            Select the pane in the given direction (``-U``, ``-D``, ``-L``,
            ``-R``).

            .. versionadded:: 0.56
        last : bool, optional
            Select the last (previously selected) pane (``-l`` flag).

            .. versionadded:: 0.56
        keep_zoom : bool, optional
            Keep the window zoomed if it was zoomed (``-Z`` flag).

            .. versionadded:: 0.56
        mark : bool, optional
            Set the marked pane (``-m`` flag).

            .. versionadded:: 0.56
        clear_mark : bool, optional
            Clear the marked pane (``-M`` flag).

            .. versionadded:: 0.56
        disable_input : bool, optional
            Disable input to the pane (``-d`` flag).

            .. versionadded:: 0.56
        enable_input : bool, optional
            Enable input to the pane (``-e`` flag).

            .. versionadded:: 0.56

        Returns
        -------
        :class:`Pane`
            Self, for method chaining.

        Examples
        --------
        >>> pane = window.active_pane
        >>> new_pane = window.split()
        >>> pane.refresh()
        >>> active_panes = [p for p in window.panes if p.pane_active == '1']

        >>> pane in active_panes
        True
        >>> new_pane in active_panes
        False

        >>> new_pane.pane_active == '1'
        False

        >>> new_pane.select()
        Pane(...)

        >>> new_pane.pane_active == '1'
        True
        """
        tmux_args: tuple[str, ...] = ()

        if direction is not None:
            tmux_args += (RESIZE_ADJUSTMENT_DIRECTION_FLAG_MAP[direction],)

        if last:
            tmux_args += ("-l",)

        if keep_zoom:
            tmux_args += ("-Z",)

        if mark:
            tmux_args += ("-m",)

        if clear_mark:
            tmux_args += ("-M",)

        if disable_input:
            tmux_args += ("-d",)

        if enable_input:
            tmux_args += ("-e",)

        proc = self.cmd("select-pane", *tmux_args)

        raise_if_stderr(proc, "select-pane")

        self.refresh()

        return self

    def select_pane(self) -> Pane:
        """Select pane.

        Notes
        -----
        .. deprecated:: 0.30

           Deprecated in favor of :meth:`.select()`.
        """
        raise exc.DeprecatedError(
            deprecated="Pane.select_pane()",
            replacement="Pane.select()",
            version="0.30.0",
        )

    def split(
        self,
        /,
        target: int | str | None = None,
        start_directory: StrPath | Format | None = None,
        attach: bool = False,
        direction: PaneDirection | None = None,
        full_window_split: bool | None = None,
        zoom: bool | None = None,
        shell: str | None = None,
        size: str | int | None = None,
        percentage: int | None = None,
        environment: dict[str, str] | None = None,
        empty: bool | None = None,
        style: str | None = None,
        active_border_style: str | None = None,
        inactive_border_style: str | None = None,
        message: str | None = None,
        keep: bool | None = None,
    ) -> Pane:
        """Split window and return :class:`Pane`, by default beneath current pane.

        Parameters
        ----------
        target : optional
            Optional, custom *target-pane*, used by :meth:`Window.split`.
        attach : bool, optional
            make new window the current window after creating it, default
            True.
        start_directory : str, PathLike or Format, optional
            specifies the working directory in which the new window is created.
            A :class:`~libtmux.Format` is expanded by tmux; a path is used as typed.
        direction : PaneDirection, optional
            split in direction. If none is specified, assume down.
        full_window_split: bool, optional
            split across full window width or height, rather than active pane.
        zoom: bool, optional
            expand pane
        shell : str, optional
            execute a command on splitting the window.  The pane will close
            when the command exits.

            NOTE: When this command exits the pane will close.  This feature
            is useful for long-running processes where the closing of the
            window upon completion is desired.
        size: int, optional
            Cell/row count to occupy with respect to current window.
        percentage: int, optional
            Percentage (0-100) of the window to occupy (``-p`` flag).
            Mutually exclusive with *size*.

            .. versionadded:: 0.56
        environment: dict, optional
            Environmental variables for new pane. Passthrough to ``-e``.
        empty : bool, optional
            Create an empty pane with no command (``-E`` flag) instead of
            spawning the default shell. Requires tmux 3.7+. If used with
            tmux < 3.7, a warning is issued and the flag is ignored.
        style : str, optional
            Style for the new pane (``-s``). Requires tmux 3.7+.
        active_border_style : str, optional
            Active-pane border style (``-S``). Requires tmux 3.7+.
        inactive_border_style : str, optional
            Inactive-pane border style (``-R``). Requires tmux 3.7+.
        message : str, optional
            Keep the pane open (until a key is pressed) after exit, showing this
            ``remain-on-exit-format`` message (``-m``). Requires tmux 3.7+.
        keep : bool, optional
            Keep the pane open until a key is pressed after exit (``-k``).
            Requires tmux 3.7+. These 3.7 flags warn and are ignored below 3.7.

        Examples
        --------
        >>> (pane.at_left, pane.at_right,
        ...  pane.at_top, pane.at_bottom)
        (True, True,
        True, True)

        >>> new_pane = pane.split()

        >>> (new_pane.at_left, new_pane.at_right,
        ...  new_pane.at_top, new_pane.at_bottom)
        (True, True,
        False, True)

        >>> right_pane = pane.split(direction=PaneDirection.Right)

        >>> (right_pane.at_left, right_pane.at_right,
        ...  right_pane.at_top, right_pane.at_bottom)
        (False, True,
        True, False)

        >>> left_pane = pane.split(direction=PaneDirection.Left)

        >>> (left_pane.at_left, left_pane.at_right,
        ...  left_pane.at_top, left_pane.at_bottom)
        (True, False,
        True, False)

        >>> top_pane = pane.split(direction=PaneDirection.Above)

        >>> (top_pane.at_left, top_pane.at_right,
        ...  top_pane.at_top, top_pane.at_bottom)
        (False, False,
        True, False)

        >>> pane = session.new_window().active_pane

        >>> top_pane = pane.split(direction=PaneDirection.Above, full_window_split=True)

        >>> (top_pane.at_left, top_pane.at_right,
        ...  top_pane.at_top, top_pane.at_bottom)
        (True, True,
        True, False)

        >>> bottom_pane = pane.split(
        ... direction=PaneDirection.Below,
        ... full_window_split=True)

        >>> (bottom_pane.at_left, bottom_pane.at_right,
        ...  bottom_pane.at_top, bottom_pane.at_bottom)
        (True, True,
        False, True)
        """
        tmux_formats = ["#{pane_id}" + FORMAT_SEPARATOR]

        tmux_args: tuple[str, ...] = ()

        if direction:
            tmux_args += tuple(PANE_DIRECTION_FLAG_MAP[direction])
        else:
            tmux_args += tuple(PANE_DIRECTION_FLAG_MAP[PaneDirection.Below])

        if size is not None and percentage is not None:
            msg = "Cannot specify both size and percentage"
            raise ValueError(msg)

        if size is not None:
            tmux_args += (f"-l{size}",)

        if percentage is not None:
            tmux_args += (f"-p{percentage}",)

        if full_window_split:
            tmux_args += ("-f",)

        if zoom:
            tmux_args += ("-Z",)

        tmux_args += ("-P", "-F{}".format("".join(tmux_formats)))  # output

        if start_directory:
            tmux_args += (
                escape_trailing_separator(f"-c{_format_path_arg(start_directory)}"),
            )

        if not attach:
            tmux_args += ("-d",)

        if environment:
            for k, v in environment.items():
                tmux_args += (escape_trailing_separator(f"-e{k}={v}"),)

        if empty:
            if has_gte_version("3.7", tmux_bin=self.server.tmux_bin):
                tmux_args += ("-E",)
            else:
                warnings.warn(
                    "empty requires tmux 3.7+, ignoring",
                    stacklevel=2,
                )

        styling = {
            "-s": style,
            "-S": active_border_style,
            "-R": inactive_border_style,
            "-m": message,
        }
        if keep or any(v is not None for v in styling.values()):
            if has_gte_version("3.7", tmux_bin=self.server.tmux_bin):
                for flag, value in styling.items():
                    if value is not None:
                        tmux_args += (flag, escape_trailing_separator(value))
                if keep:
                    tmux_args += ("-k",)
            else:
                warnings.warn(
                    "style/border/message/keep on split require tmux 3.7+, ignoring",
                    stacklevel=2,
                )

        if shell:
            tmux_args += (escape_trailing_separator(shell),)

        pane_cmd = self.cmd("split-window", *tmux_args, target=target)

        if pane_cmd.stderr:
            if "pane too small" in pane_cmd.stderr:
                raise exc.LibTmuxException(pane_cmd.stderr)

            raise exc.LibTmuxException(
                pane_cmd.stderr,
                self.__dict__,
                self.window.panes,
            )

        pane_output = pane_cmd.stdout[0]

        pane_formatters = dict(
            zip(["pane_id"], pane_output.split(FORMAT_SEPARATOR), strict=False),
        )

        pane = self.from_pane_id(server=self.server, pane_id=pane_formatters["pane_id"])

        logger.info(
            "pane created",
            extra=object_extra(
                "split-window",
                socket=self.server.socket_path or self.server.socket_name,
                session=self.session.session_name,
                window=self.window.window_name,
                pane=pane.pane_id,
                target=target,
            ),
        )

        return pane

    def new_pane(
        self,
        /,
        target: int | str | None = None,
        start_directory: StrPath | Format | None = None,
        attach: bool = False,
        shell: str | None = None,
        environment: dict[str, str] | None = None,
        width: int | None = None,
        height: int | None = None,
        x: int | None = None,
        y: int | None = None,
        zoom: bool | None = None,
        empty: bool | None = None,
        style: str | None = None,
        active_border_style: str | None = None,
        inactive_border_style: str | None = None,
        message: str | None = None,
        keep: bool | None = None,
    ) -> Pane:
        """Create a floating :class:`Pane` via ``$ tmux new-pane`` (tmux 3.7+).

        Use :meth:`split` for a tiled pane. Floating panes sit above the tiled
        layout like a popup, but unlike a popup they are not modal and behave
        like normal panes. The returned pane has ``pane_floating_flag == "1"``.

        Parameters
        ----------
        target : int or str, optional
            Custom *target-pane*, used by :meth:`Window.new_pane`.
        start_directory : str, PathLike or Format, optional
            Working directory for the new pane (``-c`` flag).
            A :class:`~libtmux.Format` is expanded by tmux; a path is used as typed.
        attach : bool, optional
            Make the new pane the active pane, default False (``-d`` when
            not attaching).
        shell : str, optional
            Command to run in the pane. The pane closes when it exits.
        environment : dict, optional
            Environment variables for the new pane (``-e`` flag).
        width : int, optional
            Width of the floating pane in cells (``-x`` flag).
            Includes the border on tmux 3.8+; ``pane_width`` reports content cells.
        height : int, optional
            Height of the floating pane in cells (``-y`` flag).
            Includes the border on tmux 3.8+; ``pane_height`` reports content cells.
        x : int, optional
            X position of the floating pane in cells (``-X`` flag).
            Places the outer border on tmux 3.8+; ``pane_x`` reports content position.
        y : int, optional
            Y position of the floating pane in cells (``-Y`` flag).
            Places the outer border on tmux 3.8+; ``pane_y`` reports content position.
        zoom : bool, optional
            Zoom the pane (``-Z`` flag).
        empty : bool, optional
            Create an empty pane with no command (``-E`` flag).
        style : str, optional
            Style for the floating pane (``-s`` flag).
        active_border_style : str, optional
            Border style when the pane is active (``-S`` flag).
        inactive_border_style : str, optional
            Border style when the pane is inactive (``-R`` flag).
        message : str, optional
            Keep the pane open (until a key is pressed) after the command
            exits, showing this ``remain-on-exit-format`` message (``-m`` flag).
        keep : bool, optional
            Keep the pane open until a key is pressed after the command exits
            (``-k`` flag), using the default ``remain-on-exit-format``.

        Returns
        -------
        :class:`Pane`
            The newly created floating pane.

        Raises
        ------
        :exc:`libtmux.exc.LibTmuxException`
            If the tmux server is older than 3.7 (``new-pane`` is unavailable).

        Examples
        --------
        >>> from libtmux.common import has_gte_version
        >>> if has_gte_version("3.7"):
        ...     floating = pane.new_pane(width=40, height=10, shell="sleep 5")
        ...     is_floating = floating.pane_floating_flag
        ... else:
        ...     is_floating = "1"
        >>> is_floating
        '1'
        """
        if not has_gte_version(
            capability_since("floating-pane"), tmux_bin=self.server.tmux_bin
        ):
            msg = "new_pane (floating panes) requires tmux 3.7+"
            raise exc.LibTmuxException(msg)

        tmux_formats = ["#{pane_id}" + FORMAT_SEPARATOR]

        tmux_args: tuple[str, ...] = ()

        if width is not None:
            tmux_args += (f"-x{width}",)
        if height is not None:
            tmux_args += (f"-y{height}",)
        if x is not None:
            tmux_args += (f"-X{x}",)
        if y is not None:
            tmux_args += (f"-Y{y}",)
        if zoom:
            tmux_args += ("-Z",)
        if style is not None:
            tmux_args += ("-s", escape_trailing_separator(style))
        if active_border_style is not None:
            tmux_args += ("-S", escape_trailing_separator(active_border_style))
        if inactive_border_style is not None:
            tmux_args += ("-R", escape_trailing_separator(inactive_border_style))
        if message is not None:
            tmux_args += ("-m", escape_trailing_separator(message))
        if keep:
            tmux_args += ("-k",)

        tmux_args += ("-P", "-F{}".format("".join(tmux_formats)))  # output

        if start_directory:
            tmux_args += (
                escape_trailing_separator(f"-c{_format_path_arg(start_directory)}"),
            )

        if not attach:
            tmux_args += ("-d",)

        if environment:
            for k, v in environment.items():
                tmux_args += (escape_trailing_separator(f"-e{k}={v}"),)

        if empty:
            tmux_args += ("-E",)

        if shell:
            tmux_args += (escape_trailing_separator(shell),)

        pane_cmd = self.cmd("new-pane", *tmux_args, target=target)

        raise_if_stderr(pane_cmd, "new-pane")

        pane_output = pane_cmd.stdout[0]

        pane_formatters = dict(
            zip(["pane_id"], pane_output.split(FORMAT_SEPARATOR), strict=False),
        )

        pane = self.from_pane_id(server=self.server, pane_id=pane_formatters["pane_id"])

        logger.info(
            "floating pane created",
            extra=object_extra(
                "new-pane",
                socket=self.server.socket_path or self.server.socket_name,
                session=self.session.session_name,
                window=self.window.window_name,
                pane=pane.pane_id,
                target=target,
            ),
        )

        return pane

    """
    Commands (helpers)
    """

    def set_width(self, width: int) -> Pane:
        """Set pane width.

        Parameters
        ----------
        width : int
            Pane width, in cells.

        Returns
        -------
        :class:`Pane`
            Self, for method chaining.
        """
        self.resize(width=width)
        return self

    def set_height(self, height: int) -> Pane:
        """Set pane height.

        Parameters
        ----------
        height : int
            Pane height, in cells.

        Returns
        -------
        :class:`Pane`
            Self, for method chaining.
        """
        self.resize(height=height)
        return self

    def set_title(self, title: str | Format) -> Pane:
        """Set pane title via ``select-pane -T``.

        Parameters
        ----------
        title : str or Format
            Title to set for the pane.
            A :class:`~libtmux.Format` is expanded by tmux; a ``str`` is used as typed.

        Returns
        -------
        :class:`Pane`
            The pane instance, for method chaining.

        Examples
        --------
        >>> pane.set_title('my-title')
        Pane(...)

        >>> pane.pane_title
        'my-title'
        """
        proc = self.cmd(
            "select-pane", "-T", escape_trailing_separator(_format_arg(title))
        )
        raise_if_stderr(proc, "select-pane")
        self.refresh()
        return self

    def enter(self) -> Pane:
        """Send carriage return to pane.

        ``$ tmux send-keys`` send Enter to the pane.
        """
        self._send_keys("Enter")
        return self

    def display_popup(
        self,
        command: str | None = None,
        *,
        close_on_exit: bool | None = None,
        close_on_success: bool | None = None,
        close_existing: bool | None = None,
        target_client: str | None = None,
        width: int | str | None = None,
        height: int | str | None = None,
        x: int | str | None = None,
        y: int | str | None = None,
        start_directory: StrPath | Format | None = None,
        title: str | Format | None = None,
        border_lines: str | None = None,
        style: str | None = None,
        border_style: str | None = None,
        environment: dict[str, str] | None = None,
        no_border: bool | None = None,
        close_on_any_key: bool | None = None,
        no_keys: bool | None = None,
    ) -> None:
        """Display a popup overlay via ``$ tmux display-popup``.

        Requires an attached terminal client. On tmux 3.8+,
        a control client returns without opening the popup or running its command.

        Parameters
        ----------
        command : str, optional
            Shell command to run in the popup.
        close_on_exit : bool, optional
            Close popup when command exits (``-E`` flag).
        close_on_success : bool, optional
            Close popup only on success exit code (``-EE`` flag, passing ``-E``
            twice).
        close_existing : bool, optional
            Close any existing popup on the client (``-C`` flag).
        target_client : str, optional
            Display the popup on this specific client (``-c`` flag).
            When omitted, tmux selects the client attached to this
            pane's session. With multiple clients attached, pass
            *target_client* to direct the popup at one of them.
        width : int or str, optional
            Popup width (``-w`` flag).
        height : int or str, optional
            Popup height (``-h`` flag).
        x : int or str, optional
            Popup x position (``-x`` flag).
        y : int or str, optional
            Popup y position (``-y`` flag).
        start_directory : str, PathLike or Format, optional
            Working directory (``-d`` flag).
            A :class:`~libtmux.Format` is expanded by tmux; a path is used as typed.
        title : str or Format, optional
            Popup title (``-T`` flag).
            A :class:`~libtmux.Format` is expanded by tmux; a ``str`` is used as typed.
        border_lines : str, optional
            Border line style (``-b`` flag).
        style : str, optional
            Popup style (``-s`` flag).
        border_style : str, optional
            Border style (``-S`` flag).
        environment : dict, optional
            Environment variables (``-e`` flag).
        no_border : bool, optional
            Open the popup without a border (``-B`` flag). If
            *border_lines* is also set, tmux ignores it.
        close_on_any_key : bool, optional
            Dismiss the popup on any key press once the inner
            command has exited (``-k`` flag). Requires tmux 3.6+.
        no_keys : bool, optional
            Do not auto-close the popup on any close-trigger keys
            (``-N`` flag). Requires tmux 3.6+.

        Examples
        --------
        Closing an absent popup is harmless, including on a control client:

        >>> with control_mode() as ctl:
        ...     pane.display_popup(close_existing=True)
        """
        if close_on_exit and close_on_success:
            msg = (
                "close_on_exit and close_on_success are mutually exclusive: "
                "use close_on_exit=True for -E (close on any exit) "
                "or close_on_success=True for -EE (close on zero exit code only)"
            )
            raise ValueError(msg)

        tmux_args: tuple[str, ...] = ()

        if close_existing:
            tmux_args += ("-C",)

        if target_client is not None:
            tmux_args += ("-c", target_client)

        if close_on_exit:
            tmux_args += ("-E",)

        if close_on_success:
            tmux_args += ("-E", "-E")

        if width is not None:
            tmux_args += ("-w", str(width))

        if height is not None:
            tmux_args += ("-h", str(height))

        if x is not None:
            tmux_args += ("-x", str(x))

        if y is not None:
            tmux_args += ("-y", str(y))

        if start_directory is not None:
            tmux_args += (
                "-d",
                escape_trailing_separator(_format_path_arg(start_directory)),
            )

        if title is not None:
            tmux_args += ("-T", escape_trailing_separator(_format_arg(title)))

        if border_lines is not None:
            tmux_args += ("-b", escape_trailing_separator(border_lines))

        if style is not None:
            tmux_args += ("-s", escape_trailing_separator(style))

        if border_style is not None:
            tmux_args += ("-S", escape_trailing_separator(border_style))

        if environment:
            for k, v in environment.items():
                tmux_args += (escape_trailing_separator(f"-e{k}={v}"),)

        if no_border:
            tmux_args += ("-B",)

        if close_on_any_key:
            if has_gte_version("3.6", tmux_bin=self.server.tmux_bin):
                tmux_args += ("-k",)
            else:
                warnings.warn(
                    "close_on_any_key requires tmux 3.6+, ignoring",
                    stacklevel=2,
                )

        if no_keys:
            if has_gte_version("3.6", tmux_bin=self.server.tmux_bin):
                tmux_args += ("-N",)
            else:
                warnings.warn(
                    "no_keys requires tmux 3.6+, ignoring",
                    stacklevel=2,
                )

        if command is not None:
            tmux_args += (escape_trailing_separator(command),)

        from libtmux.server import _should_omit_unbounded_timeout

        if close_existing or _should_omit_unbounded_timeout(self.server):
            proc = self.cmd("display-popup", *tmux_args)
        else:
            proc = self.cmd("display-popup", *tmux_args, timeout=None)

        raise_if_stderr(proc, "display-popup")

    def paste_buffer(
        self,
        *,
        buffer_name: str | None = None,
        delete_after: bool | None = None,
        linefeed_separator: bool | None = None,
        bracket: bool | None = None,
        separator: str | None = None,
        no_vis: bool | None = None,
    ) -> None:
        """Paste a buffer into the pane via ``$ tmux paste-buffer``.

        Parameters
        ----------
        buffer_name : str, optional
            Name of the buffer to paste (``-b`` flag).
        delete_after : bool, optional
            Delete the buffer after pasting (``-d`` flag).
        linefeed_separator : bool, optional
            Use newline as the line separator instead of carriage return
            (``-r`` flag).
        bracket : bool, optional
            Use bracketed paste mode (``-p`` flag).
        separator : str, optional
            Separator between lines (``-s`` flag).
        no_vis : bool, optional
            Paste the buffer's raw bytes without passing them through
            ``vis(3)`` escaping (``-S`` flag). tmux 3.7 escapes pasted
            content by default; set this to restore the raw behaviour.
            Requires tmux 3.7+. If used with tmux < 3.7, a warning is issued
            and the flag is ignored.

        Examples
        --------
        >>> server.set_buffer('pasted_text')
        >>> pane.paste_buffer()
        """
        tmux_args: tuple[str, ...] = ()

        if delete_after:
            tmux_args += ("-d",)

        if linefeed_separator:
            tmux_args += ("-r",)

        if bracket:
            tmux_args += ("-p",)

        if buffer_name is not None:
            tmux_args += ("-b", buffer_name)

        if separator is not None:
            tmux_args += ("-s", separator)

        if no_vis:
            if has_gte_version(
                capability_since("paste-buffer-no-vis"), tmux_bin=self.server.tmux_bin
            ):
                tmux_args += ("-S",)
            else:
                warnings.warn(
                    "no_vis requires tmux 3.7+, ignoring",
                    stacklevel=2,
                )

        proc = self.cmd("paste-buffer", *tmux_args)

        raise_if_stderr(proc, "paste-buffer")

    def pipe(
        self,
        command: str | Format | None = None,
        *,
        output_only: bool | None = None,
        input_only: bool | None = None,
        toggle: bool | None = None,
    ) -> None:
        """Pipe pane output to a shell command via ``$ tmux pipe-pane``.

        Parameters
        ----------
        command : str or Format, optional
            Shell command to pipe to. If None, stops piping. tmux expands it as
            a format either way; a :class:`~libtmux.Format` keeps text added to
            it literal.
        output_only : bool, optional
            Only pipe output from the pane (``-O`` flag).
        input_only : bool, optional
            Only pipe input to the pane (``-I`` flag).
        toggle : bool, optional
            Toggle piping on/off (``-o`` flag).

        Examples
        --------
        >>> pane.pipe('cat >> /tmp/output.txt')

        Stop piping:

        >>> pane.pipe()
        """
        tmux_args: tuple[str, ...] = ()

        if output_only:
            tmux_args += ("-O",)

        if input_only:
            tmux_args += ("-I",)

        if toggle:
            tmux_args += ("-o",)

        if command is not None:
            tmux_args += (escape_trailing_separator(_format_text(command)),)

        proc = self.cmd("pipe-pane", *tmux_args)

        raise_if_stderr(proc, "pipe-pane")

    def copy_mode(
        self,
        *,
        scroll_up: bool | None = None,
        exit_on_bottom: bool | None = None,
        mouse_drag: bool | None = None,
        cancel: bool | None = None,
        page_down: bool | None = None,
        source_pane: str | None = None,
    ) -> None:
        """Enter copy mode via ``$ tmux copy-mode``.

        Parameters
        ----------
        scroll_up : bool, optional
            Start scrolled up one page (``-u`` flag).
        exit_on_bottom : bool, optional
            Exit copy mode when scrolling reaches the bottom of the
            history (``-e`` flag).
        mouse_drag : bool, optional
            Start mouse drag (``-M`` flag).
        cancel : bool, optional
            Cancel copy mode and any other modes (``-q`` flag).
        page_down : bool, optional
            Scroll a page down if already in copy mode (``-d`` flag).
            Requires tmux 3.5+.
        source_pane : str, optional
            Source pane whose contents should be displayed in copy
            mode (``-s`` flag). Lets you scroll/copy from another
            pane's history.

        Examples
        --------
        >>> pane.copy_mode()
        """
        tmux_args: tuple[str, ...] = ()

        if scroll_up:
            tmux_args += ("-u",)

        if exit_on_bottom:
            tmux_args += ("-e",)

        if mouse_drag:
            tmux_args += ("-M",)

        if page_down:
            if has_gte_version("3.5", tmux_bin=self.server.tmux_bin):
                tmux_args += ("-d",)
            else:
                warnings.warn(
                    "page_down requires tmux 3.5+, ignoring",
                    stacklevel=2,
                )

        if source_pane is not None:
            tmux_args += ("-s", source_pane)

        if cancel:
            tmux_args += ("-q",)

        proc = self.cmd("copy-mode", *tmux_args)

        raise_if_stderr(proc, "copy-mode")

    def clock_mode(self) -> None:
        """Enter clock mode via ``$ tmux clock-mode``.

        >>> pane.clock_mode()
        """
        proc = self.cmd("clock-mode")

        raise_if_stderr(proc, "clock-mode")

    def display_panes(
        self,
        *,
        duration: int | None = None,
        no_select: bool | None = None,
    ) -> None:
        """Show pane numbers via ``$ tmux display-panes``.

        Requires an attached client.

        Parameters
        ----------
        duration : int, optional
            Duration in milliseconds to display pane numbers (``-d`` flag).
        no_select : bool, optional
            Do not select a pane on keypress (``-N`` flag).

        Examples
        --------
        >>> with control_mode() as ctl:
        ...     window.active_pane.display_panes()
        """
        tmux_args: tuple[str, ...] = ()

        if duration is not None:
            tmux_args += ("-d", str(duration))

        if no_select:
            tmux_args += ("-N",)

        proc = self.server.cmd("display-panes", *tmux_args)

        raise_if_stderr(proc, "display-panes")

    def choose_buffer(self) -> None:
        """Enter buffer chooser via ``$ tmux choose-buffer``.

        >>> pane.choose_buffer()
        """
        proc = self.cmd("choose-buffer")

        raise_if_stderr(proc, "choose-buffer")

    def choose_client(self) -> None:
        """Enter client chooser via ``$ tmux choose-client``.

        >>> pane.choose_client()
        """
        proc = self.cmd("choose-client")

        raise_if_stderr(proc, "choose-client")

    def choose_tree(
        self,
        *,
        sessions_collapsed: bool | None = None,
        windows_collapsed: bool | None = None,
        format_string: str | None = None,
        filter_expression: str | None = None,
        sort_order: t.Literal["index", "name", "time", "size"] | None = None,
        reverse: bool | None = None,
        zoom: bool | None = None,
    ) -> None:
        """Enter tree chooser via ``$ tmux choose-tree``.

        Parameters
        ----------
        sessions_collapsed : bool, optional
            Start with sessions collapsed (``-s`` flag).
        windows_collapsed : bool, optional
            Start with windows collapsed (``-w`` flag).
        format_string : str, optional
            Format for each item shown in the chooser (``-F`` flag).
        filter_expression : str, optional
            Filter expression evaluated per item; only items whose
            filter expands non-zero are shown (``-f`` flag).
        sort_order : str, optional
            Sort field (``-O`` flag).
        reverse : bool, optional
            Reverse the sort order (``-r`` flag).
        zoom : bool, optional
            Zoom the pane while the chooser is active (``-Z`` flag).

        Examples
        --------
        >>> pane.choose_tree()
        """
        tmux_args: tuple[str, ...] = ()

        if sessions_collapsed:
            tmux_args += ("-s",)

        if windows_collapsed:
            tmux_args += ("-w",)

        if zoom:
            tmux_args += ("-Z",)

        if reverse:
            tmux_args += ("-r",)

        if format_string is not None:
            tmux_args += ("-F", escape_trailing_separator(format_string))

        if filter_expression is not None:
            tmux_args += ("-f", filter_expression)

        if sort_order is not None:
            tmux_args += ("-O", sort_order)

        proc = self.cmd("choose-tree", *tmux_args)

        raise_if_stderr(proc, "choose-tree")

    def customize_mode(self) -> None:
        """Enter customize mode via ``$ tmux customize-mode``.

        >>> pane.customize_mode()
        """
        proc = self.cmd("customize-mode")

        raise_if_stderr(proc, "customize-mode")

    def find_window(
        self,
        match_string: str,
        *,
        match_content: bool | None = None,
        case_insensitive: bool | None = None,
        match_name: bool | None = None,
        regex: bool | None = None,
        match_title: bool | None = None,
    ) -> None:
        """Search for a window matching a string via ``$ tmux find-window``.

        Opens a choose-tree filtered to matching windows.

        Parameters
        ----------
        match_string : str
            String to search for in window names, titles, and content.
        match_content : bool, optional
            Match visible pane content (``-C`` flag).
        case_insensitive : bool, optional
            Case-insensitive matching (``-i`` flag).
        match_name : bool, optional
            Match window name only (``-N`` flag).
        regex : bool, optional
            Treat match string as a regex (``-r`` flag).
        match_title : bool, optional
            Match pane title (``-T`` flag).

        Examples
        --------
        >>> pane.find_window('sh')
        """
        tmux_args: tuple[str, ...] = ()

        if match_content:
            tmux_args += ("-C",)

        if case_insensitive:
            tmux_args += ("-i",)

        if match_name:
            tmux_args += ("-N",)

        if regex:
            tmux_args += ("-r",)

        if match_title:
            tmux_args += ("-T",)

        tmux_args += (match_string,)

        proc = self.cmd("find-window", *tmux_args)

        raise_if_stderr(proc, "find-window")

    def send_prefix(self, *, secondary: bool | None = None) -> None:
        """Send the prefix key to the pane via ``$ tmux send-prefix``.

        Parameters
        ----------
        secondary : bool, optional
            Send the secondary prefix key (``-2`` flag).

        Examples
        --------
        >>> pane.send_prefix()
        """
        tmux_args: tuple[str, ...] = ()

        if secondary:
            tmux_args += ("-2",)

        proc = self.cmd("send-prefix", *tmux_args)

        raise_if_stderr(proc, "send-prefix")

    def respawn(
        self,
        *,
        shell: str | None = None,
        start_directory: StrPath | Format | None = None,
        environment: dict[str, str] | None = None,
        kill: bool | None = None,
    ) -> None:
        """Respawn the pane process via ``$ tmux respawn-pane``.

        Parameters
        ----------
        shell : str, optional
            Shell command to run in the respawned pane.
        start_directory : str, PathLike or Format, optional
            Working directory for the respawned pane (``-c`` flag).
            A :class:`~libtmux.Format` is expanded by tmux; a path is used as typed.
        environment : dict, optional
            Environment variables (``-e`` flag).
        kill : bool, optional
            Kill the current process before respawning (``-k`` flag).
            Required if the pane is still active.

        Examples
        --------
        >>> pane = window.split(shell='sleep 1m')
        >>> pane.respawn(kill=True, shell='sh')
        """
        tmux_args: tuple[str, ...] = ()

        if kill:
            tmux_args += ("-k",)

        if start_directory is not None:
            tmux_args += (
                escape_trailing_separator(f"-c{_format_path_arg(start_directory)}"),
            )

        if environment:
            for k, v in environment.items():
                tmux_args += (escape_trailing_separator(f"-e{k}={v}"),)

        if shell:
            tmux_args += (escape_trailing_separator(shell),)

        proc = self.cmd("respawn-pane", *tmux_args)

        raise_if_stderr(proc, "respawn-pane")

    def move(
        self,
        target: str | Pane | Window,
        *,
        vertical: bool = True,
        detach: bool = True,
        full_window: bool | None = None,
        size: str | int | None = None,
        before: bool | None = None,
    ) -> None:
        """Move this pane to another window via ``$ tmux move-pane``.

        Similar to :meth:`join` but invokes the ``move-pane`` command directly.

        Parameters
        ----------
        target : str, Pane, or Window
            Target pane or window to move into.
        vertical : bool, optional
            Split vertically (``-v`` flag), default True. False for
            horizontal (``-h``).
        detach : bool, optional
            Do not switch to the target window (``-d`` flag), default True.
        full_window : bool, optional
            Use the full window width/height (``-f`` flag).
        size : str or int, optional
            Size for the moved pane (``-l`` flag).
        before : bool, optional
            Place the pane before the target (``-b`` flag).

        Examples
        --------
        >>> pane_to_move = window.split(shell='sleep 1m')
        >>> w2 = session.new_window(window_name='move_target')
        >>> pane_to_move.move(w2)
        """
        tmux_args: tuple[str, ...] = ()

        if vertical:
            tmux_args += ("-v",)
        else:
            tmux_args += ("-h",)

        if detach:
            tmux_args += ("-d",)

        if full_window:
            tmux_args += ("-f",)

        if size is not None:
            tmux_args += (f"-l{size}",)

        if before:
            tmux_args += ("-b",)

        from libtmux.window import Window

        if isinstance(target, Pane):
            target_id = str(target.pane_id)
        elif isinstance(target, Window):
            target_id = str(target.window_id)
        else:
            target_id = target

        tmux_args += ("-s", str(self.pane_id), "-t", target_id)

        # Use server.cmd to avoid auto-adding -t from self.cmd
        proc = self.server.cmd("move-pane", *tmux_args)

        raise_if_stderr(proc, "move-pane")

    def join(
        self,
        target: str | Pane | Window,
        *,
        vertical: bool = True,
        detach: bool = True,
        full_window: bool | None = None,
        size: str | int | None = None,
        before: bool | None = None,
    ) -> None:
        """Join this pane into another window/pane via ``$ tmux join-pane``.

        This is the inverse of :meth:`break_pane`.

        Parameters
        ----------
        target : str, Pane, or Window
            Target pane or window to join into.
        vertical : bool, optional
            Join vertically (``-v`` flag), default True. Set to False for
            horizontal (``-h``).
        detach : bool, optional
            Do not switch to the target window (``-d`` flag), default True.
        full_window : bool, optional
            Join spanning the full window width/height (``-f`` flag).
        size : str or int, optional
            Size for the joined pane (``-l`` flag).
        before : bool, optional
            Place the pane before the target (``-b`` flag).

        Examples
        --------
        >>> pane_to_join = window.split(shell='sleep 1m')
        >>> new_window = pane_to_join.break_pane()
        >>> pane_to_join.join(window)
        """
        tmux_args: tuple[str, ...] = ()

        if vertical:
            tmux_args += ("-v",)
        else:
            tmux_args += ("-h",)

        if detach:
            tmux_args += ("-d",)

        if full_window:
            tmux_args += ("-f",)

        if size is not None:
            tmux_args += (f"-l{size}",)

        if before:
            tmux_args += ("-b",)

        from libtmux.window import Window

        if isinstance(target, Pane):
            target_id = str(target.pane_id)
        elif isinstance(target, Window):
            target_id = str(target.window_id)
        else:
            target_id = target

        tmux_args += ("-s", str(self.pane_id), "-t", target_id)

        # Use server.cmd to avoid auto-adding -t from self.cmd
        proc = self.server.cmd("join-pane", *tmux_args)

        raise_if_stderr(proc, "join-pane")

    def break_pane(
        self,
        *,
        detach: bool = True,
        window_name: str | None = None,
    ) -> Window:
        """Break this pane out into its own window via ``$ tmux break-pane``.

        Parameters
        ----------
        detach : bool, optional
            Do not switch to the new window (``-d`` flag), default True.
        window_name : str, optional
            Name for the new window (``-n`` flag).

        Returns
        -------
        :class:`Window`
            The window containing the pane after the break. tmux moves the
            existing window when this is its only pane.

        Examples
        --------
        >>> pane_to_break = window.split(shell='sleep 1m')
        >>> new_window = pane_to_break.break_pane(window_name='broken')
        >>> new_window.window_name
        'broken'
        """
        # tmux 3.7 segfaults break-pane when -n is absent and ignores -n when
        # given (NULL-deref); 3.7a reverted it. When needed, pass a placeholder
        # -n then set the real name via rename-window below. Compare the raw
        # version string to gate the workaround on the literal 3.7 release only.
        breaks_without_name = get_version_str(tmux_bin=self.server.tmux_bin) == "3.7"

        tmux_args: tuple[str, ...] = ("-P", "-F#{window_id}")

        if detach:
            tmux_args += ("-d",)

        if window_name is not None:
            tmux_args += ("-n", window_name)
        elif breaks_without_name:
            tmux_args += ("-n", "libtmux")

        tmux_args += ("-s", str(self.pane_id))

        # Use server.cmd to avoid auto-adding -t from self.cmd
        proc = self.server.cmd("break-pane", *tmux_args)

        raise_if_stderr(proc, "break-pane")
        if proc.returncode != 0:
            msg = f"tmux exited with status {proc.returncode}"
            raise exc.LibTmuxException(msg, subcommand="break-pane")

        window_id = proc.stdout[0].strip() if proc.stdout else None
        if not window_id:
            # tmux through 3.5 relinks a sole pane before printing its window ID.
            self.refresh()
            window_id = self.window_id
            if not window_id:
                msg = "tmux moved the pane but its destination window is unknown"
                raise exc.LibTmuxException(msg, subcommand="break-pane")

        from libtmux.window import Window

        window = Window.from_window_id(server=self.server, window_id=window_id)

        if window_name is not None and breaks_without_name:
            window.rename_window(window_name)

        return window

    def swap(
        self,
        target: str | Pane | None = None,
        *,
        detach: bool | None = None,
        move_up: bool | None = None,
        move_down: bool | None = None,
        keep_zoom: bool | None = None,
    ) -> None:
        """Swap this pane with another via ``$ tmux swap-pane``.

        Parameters
        ----------
        target : str or Pane, optional
            Target pane to swap with. Can be a pane ID string or Pane object.
            Mutually exclusive with *move_up* / *move_down*.

            .. versionchanged:: 0.56
               Now optional; required only when *move_up* / *move_down* are
               not set.
        detach : bool, optional
            Do not change the active pane (``-d`` flag).
        move_up : bool, optional
            Swap with the pane above (``-U`` flag). Mutually exclusive with
            *target* and *move_down*.
        move_down : bool, optional
            Swap with the pane below (``-D`` flag). Mutually exclusive with
            *target* and *move_up*.
        keep_zoom : bool, optional
            Keep the window zoomed if it was zoomed (``-Z`` flag).

        Examples
        --------
        >>> pane1 = window.active_pane
        >>> pane2 = window.split()
        >>> pane1_id, pane2_id = pane1.pane_id, pane2.pane_id
        >>> pane1.swap(pane2)
        >>> pane1.refresh()
        >>> pane2.refresh()
        """
        if move_up and move_down:
            msg = "move_up and move_down are mutually exclusive"
            raise exc.LibTmuxException(msg)

        if target is not None and (move_up or move_down):
            msg = "target is mutually exclusive with move_up/move_down"
            raise exc.LibTmuxException(msg)

        if target is None and not move_up and not move_down:
            msg = "swap requires target or move_up=True or move_down=True"
            raise exc.LibTmuxException(msg)

        tmux_args: tuple[str, ...] = ()

        if detach:
            tmux_args += ("-d",)

        if move_up:
            tmux_args += ("-U",)

        if move_down:
            tmux_args += ("-D",)

        if keep_zoom:
            tmux_args += ("-Z",)

        if target is not None:
            target_id = target.pane_id if isinstance(target, Pane) else target
            tmux_args += ("-s", str(target_id))

        proc = self.cmd("swap-pane", *tmux_args)

        raise_if_stderr(proc, "swap-pane")

    def clear_history(self, *, reset_hyperlinks: bool | None = None) -> None:
        """Clear pane history buffer via ``$ tmux clear-history``.

        Parameters
        ----------
        reset_hyperlinks : bool, optional
            Also reset hyperlinks (``-H`` flag). Requires tmux 3.4+.

            .. versionadded:: 0.56

        Examples
        --------
        >>> pane.clear_history()
        """
        tmux_args: tuple[str, ...] = ()

        if reset_hyperlinks:
            if has_gte_version("3.4", tmux_bin=self.server.tmux_bin):
                tmux_args += ("-H",)
            else:
                warnings.warn(
                    "reset_hyperlinks requires tmux 3.4+, ignoring",
                    stacklevel=2,
                )

        proc = self.cmd("clear-history", *tmux_args)

        raise_if_stderr(proc, "clear-history")

    def clear(self) -> Pane:
        """Clear pane."""
        self.send_keys("reset")
        return self

    def reset(self) -> Pane:
        r"""Reset terminal state and clear pane history.

        Sends ``send-keys -R`` and ``clear-history`` to the pane in one
        targeted tmux command sequence so output cannot land in the
        freshly-cleared grid between the terminal-state reset and the
        history clear.

        Examples
        --------
        >>> pane.reset()
        Pane(%... Window(@... ...:..., Session($1 libtmux_...)))
        """
        assert self.pane_id is not None
        self.server.cmd(
            "send-keys",
            "-t",
            self.pane_id,
            "-R",
            ";",
            "clear-history",
            "-t",
            self.pane_id,
        )
        return self

    #
    # Dunder
    #
    def __eq__(self, other: object) -> bool:
        """Equal operator for :class:`Pane` object."""
        if isinstance(other, Pane):
            return self.pane_id == other.pane_id
        return False

    def __repr__(self) -> str:
        """Representation of :class:`Pane` object."""
        return f"{self.__class__.__name__}({self.pane_id} {self.window})"

    #
    # Aliases
    #
    @property
    def id(self) -> str | None:
        """Alias of :attr:`Pane.pane_id`.

        >>> pane.id
        '%1'

        >>> pane.id == pane.pane_id
        True
        """
        return self.pane_id

    @property
    def index(self) -> str | None:
        """Alias of :attr:`Pane.pane_index`.

        >>> pane.index
        '0'

        >>> pane.index == pane.pane_index
        True
        """
        return self.pane_index

    @property
    def height(self) -> str | None:
        """Alias of :attr:`Pane.pane_height`.

        >>> pane.height.isdigit()
        True

        >>> pane.height == pane.pane_height
        True
        """
        return self.pane_height

    @property
    def width(self) -> str | None:
        """Alias of :attr:`Pane.pane_width`.

        >>> pane.width.isdigit()
        True

        >>> pane.width == pane.pane_width
        True
        """
        return self.pane_width

    @property
    def title(self) -> str | None:
        """Alias for :attr:`pane_title`.

        >>> pane.set_title('test-alias')
        Pane(...)

        >>> pane.title == pane.pane_title
        True
        """
        return self.pane_title

    @property
    def at_top(self) -> bool:
        """Typed, converted wrapper around :attr:`Pane.pane_at_top`.

        >>> pane.pane_at_top
        '1'

        >>> pane.at_top
        True
        """
        return self.pane_at_top == "1"

    @property
    def at_bottom(self) -> bool:
        """Typed, converted wrapper around :attr:`Pane.pane_at_bottom`.

        >>> pane.pane_at_bottom
        '1'

        >>> pane.at_bottom
        True
        """
        return self.pane_at_bottom == "1"

    @property
    def at_left(self) -> bool:
        """Typed, converted wrapper around :attr:`Pane.pane_at_left`.

        >>> pane.pane_at_left
        '1'

        >>> pane.at_left
        True
        """
        return self.pane_at_left == "1"

    @property
    def at_right(self) -> bool:
        """Typed, converted wrapper around :attr:`Pane.pane_at_right`.

        >>> pane.pane_at_right
        '1'

        >>> pane.at_right
        True
        """
        return self.pane_at_right == "1"

    #
    # Legacy: Redundant stuff we want to remove
    #
    def split_window(
        self,
        target: int | str | None = None,
        attach: bool = False,
        start_directory: StrPath | None = None,
        vertical: bool = True,
        shell: str | None = None,
        size: str | int | None = None,
        percent: int | None = None,  # deprecated
        environment: dict[str, str] | None = None,
    ) -> Pane:  # New Pane, not self
        """Split window at pane and return newly created :class:`Pane`.

        Parameters
        ----------
        attach : bool, optional
            Attach / select pane after creation.
        start_directory : str or PathLike, optional
            specifies the working directory in which the new pane is created.
        vertical : bool, optional
            split vertically
        percent: int, optional
            percentage to occupy with respect to current pane
        environment: dict, optional
            Environmental variables for new pane. Passthrough to ``-e``.

        Notes
        -----
        .. deprecated:: 0.33

           Deprecated in favor of :meth:`.split`.
        """
        raise exc.DeprecatedError(
            deprecated="Pane.split_window()",
            replacement="Pane.split()",
            version="0.33.0",
        )

    def get(self, key: str, default: object = None) -> Never:
        """Return key-based lookup. Deprecated by attributes.

        .. deprecated:: 0.17

           Deprecated by attribute lookup, e.g. ``pane['window_name']`` is now
           accessed via ``pane.window_name``.

        """
        raise exc.DeprecatedError(
            deprecated="Pane.get()",
            replacement="direct attribute access (e.g., pane.pane_id)",
            version="0.17.0",
        )

    def __getitem__(self, key: str) -> Never:
        """Return item lookup by key. Deprecated in favor of attributes.

        .. deprecated:: 0.17

           Deprecated in favor of attributes. e.g. ``pane['window_name']`` is now
           accessed via ``pane.window_name``.

        """
        raise exc.DeprecatedError(
            deprecated="Pane[key] lookup",
            replacement="direct attribute access (e.g., pane.pane_id)",
            version="0.17.0",
        )

    def resize_pane(
        self,
        # Adjustments
        adjustment_direction: ResizeAdjustmentDirection | None = None,
        adjustment: int | None = None,
        # Manual
        height: str | int | None = None,
        width: str | int | None = None,
        # Zoom
        zoom: bool | None = None,
        # Mouse
        mouse: bool | None = None,
        # Optional flags
        trim_below: bool | None = None,
    ) -> Pane:
        """Resize pane, deprecated by :meth:`Pane.resize`.

        .. deprecated:: 0.28

           Deprecated by :meth:`Pane.resize`.
        """
        raise exc.DeprecatedError(
            deprecated="Pane.resize_pane()",
            replacement="Pane.resize()",
            version="0.28.0",
        )
