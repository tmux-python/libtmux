"""Pythonization of the :term:`tmux(1)` session.

libtmux.session
~~~~~~~~~~~~~~~

"""

from __future__ import annotations

import contextlib
import dataclasses
import logging
import re
import secrets
import typing as t
import warnings

from libtmux._internal.dispatch import (
    ReceiptProbe,
    extract_receipt_probe,
    make_receipt_probe_args,
)
from libtmux._internal.log_context import object_extra
from libtmux._internal.query_list import QueryList
from libtmux._internal.types import StrPath
from libtmux.common import (
    _validate_environment,
    escape_trailing_separator,
    has_gte_version,
    raise_if_stderr,
    tmux_cmd,
)
from libtmux.constants import WINDOW_DIRECTION_FLAG_MAP, OptionScope, WindowDirection
from libtmux.formats import FORMAT_SEPARATOR, Format
from libtmux.hooks import HooksMixin
from libtmux.neo import Obj, _best_winlink, fetch_obj, fetch_objs
from libtmux.options import OptionsMixin
from libtmux.pane import Pane
from libtmux.window import Window

from . import exc
from ._compat import _UNSET, _UnsetType
from .common import (
    EnvironmentMixin,
    WindowDict,
    _format_arg,
    _format_path_arg,
    session_check_name,
)

if t.TYPE_CHECKING:
    import types
    from collections.abc import Mapping
    from typing import Never, Self

    from libtmux.neo import OutputsRaw
    from libtmux.ownership import Scoped

    from .server import Server


logger = logging.getLogger(__name__)


@dataclasses.dataclass()
class Session(
    Obj,
    EnvironmentMixin,
    OptionsMixin,
    HooksMixin,
):
    """:term:`tmux(1)` :term:`Session` [session_manual]_.

    Holds :class:`Window` objects.

    **Reading it.** Every field is a tmux format token read when the session was
    listed or last refreshed: ``""`` when tmux reports an empty value, and
    ``None`` when the listing did not request the token.
    :meth:`~libtmux.Session.refresh` rewrites the fields in place and raises
    :exc:`~libtmux.exc.TmuxObjectDoesNotExist` when the session has gone.

    - Identity: :attr:`~libtmux.Session.session_id`,
      :attr:`~libtmux.Session.id`
    - Name: :attr:`~libtmux.Session.session_name`, :attr:`~libtmux.Session.name`
    - Re-read from tmux: :meth:`~libtmux.Session.refresh`

    **Finding it.** :meth:`~libtmux.Session.from_session_id` asks tmux for one
    session and raises :exc:`~libtmux.exc.TmuxObjectDoesNotExist` when it is gone.
    :meth:`~libtmux.Session.from_env` resolves the session of the pane this
    process runs inside, through ``$TMUX_PANE``, and raises
    :exc:`~libtmux.exc.NotInsideTmux` outside one.

    - By ID: :meth:`~libtmux.Session.from_session_id`
    - The session you run inside: :meth:`~libtmux.Session.from_env`
    - From a listing: :attr:`~libtmux.Server.sessions`
    - By name, without returning it: :meth:`~libtmux.Server.has_session`

    **Finding what is inside.** Each access reads tmux again and returns a
    :class:`~libtmux._internal.query_list.QueryList`. Unlike
    :attr:`~libtmux.Server.sessions`, these raise
    :exc:`~libtmux.exc.LibTmuxException` when tmux writes to stderr.
    :attr:`~libtmux.Session.active_window` raises
    :exc:`~libtmux.exc.NoActiveWindow` or
    :exc:`~libtmux.exc.MultipleActiveWindows` unless exactly one window is active.
    :attr:`~libtmux.Session.active_pane` is the active window's active pane, or
    ``None``.

    - Windows and panes: :attr:`~libtmux.Session.windows`,
      :attr:`~libtmux.Session.panes`
    - The active ones: :attr:`~libtmux.Session.active_window`,
      :attr:`~libtmux.Session.active_pane`
    - Filtered by tmux: :meth:`~libtmux.Session.search_windows`,
      :meth:`~libtmux.Session.search_panes`

    **Moving the selection.** Each returns the window that is now active and
    raises :exc:`~libtmux.exc.LibTmuxException` when tmux refuses.

    - Relative: :meth:`~libtmux.Session.next_window`,
      :meth:`~libtmux.Session.previous_window`,
      :meth:`~libtmux.Session.last_window`
    - A named window: :meth:`~libtmux.Session.select_window`

    **Adding windows.** :meth:`~libtmux.Session.new_window` returns the new
    :class:`~libtmux.Window`. It is created detached unless ``attach=True``, and
    it takes the next free index unless ``window_index`` names one.

    - New window: :meth:`~libtmux.Session.new_window`
    - Next to a window you hold: :meth:`~libtmux.Window.new_window`

    **Changing it.** :meth:`~libtmux.Session.rename_session` raises
    :exc:`~libtmux.exc.BadSessionName` for an empty name or one holding a period
    or colon, refreshes the session and returns it.
    :meth:`~libtmux.Session.kill` closes the linked windows and detaches every
    client, and ``group=True`` needs tmux 3.7 or later, below which it warns and is
    ignored.

    - Rename: :meth:`~libtmux.Session.rename_session`
    - Destroy it: :meth:`~libtmux.Session.kill`
    - Close one window: :meth:`~libtmux.Session.kill_window`
    - Detach its clients: :meth:`~libtmux.Session.detach_client`
    - Attach a terminal or switch to it: :meth:`~libtmux.Session.attach`,
      :meth:`~libtmux.Session.switch_client`

    **Options, hooks and environment.** An option or hook call leaves the scope
    flag off by default, which tmux resolves as session scope. The setters return
    the session, so calls chain, and an unknown or invalid name raises
    :exc:`~libtmux.exc.OptionError` or one of its subclasses. The environment
    calls act on this session and raise :exc:`ValueError` when tmux reports an
    error.

    - Options: :meth:`~libtmux.Session.show_options`,
      :meth:`~libtmux.Session.show_option`, :meth:`~libtmux.Session.set_option`,
      :meth:`~libtmux.Session.unset_option`
    - Hooks: :meth:`~libtmux.Session.show_hooks`,
      :meth:`~libtmux.Session.show_hook`, :meth:`~libtmux.Session.set_hook`,
      :meth:`~libtmux.Session.unset_hook`, :meth:`~libtmux.Session.run_hook`
    - Environment: :meth:`~libtmux.Session.show_environment`,
      :meth:`~libtmux.Session.getenv`, :meth:`~libtmux.Session.set_environment`,
      :meth:`~libtmux.Session.unset_environment`,
      :meth:`~libtmux.Session.remove_environment`

    Parameters
    ----------
    server : :class:`Server`
        Server the session was queried from, and the connection every command
        and refresh runs over.

    Attributes
    ----------
    default_option_scope : OptionScope | None
        Scope :class:`~libtmux.options.OptionsMixin` falls back to when an
        option call leaves ``scope`` unset. ``None`` sends ``set-option`` and
        ``show-options`` with no scope flag, which tmux resolves as session
        scope; ``OptionScope.Session`` maps to that same empty flag.
    default_hook_scope : OptionScope | None
        Scope :class:`~libtmux.hooks.HooksMixin` falls back to when a hook
        call leaves ``scope`` unset. ``None`` sends ``set-hook`` and
        ``show-hooks`` with no scope flag, which tmux resolves as session
        scope.
    kill_on_exit : bool | None
        Whether leaving a ``with`` block kills this session. ``None`` kills a
        session created by the caller and warns on an unowned handle.

    Examples
    --------
    >>> session
    Session($1 ...)

    >>> session.windows
    [Window(@1 ...:..., Session($1 ...)]

    >>> session.active_window
    Window(@1 ...:..., Session($1 ...))

    >>> session.active_pane
    Pane(%1 Window(@1 ...:..., Session($1 ...)))

    The session can be used as a context manager to ensure proper cleanup:

    >>> with server.new_session() as session:
    ...     window = session.new_window()
    ...     # Do work with the window
    ...     # Session will be killed automatically when exiting the context

    References
    ----------
    .. [session_manual] `tmux 3.7c manual, Description
       <https://libtmux.org/en/tmux/3.7c/manual/full/#DESCRIPTION>`_.

           "When tmux is started, it creates a new session with a single window
           and displays it on screen..."

           "A session is a single collection of pseudo terminals under the
           management of tmux.  Each session has one or more windows linked to
           it."

       Create a session with `new-session
       <https://libtmux.org/en/tmux/3.7c/manual/new-session/>`_ or attach
       a terminal with `attach-session
       <https://libtmux.org/en/tmux/3.7c/manual/attach-session/>`_.
       `Upstream source
       <https://github.com/tmux/tmux/blob/3.7c/tmux.1#L44-L60>`_;
       `OpenBSD tmux(1) manual
       <https://man.openbsd.org/tmux.1#DESCRIPTION>`_.
    """

    default_option_scope: OptionScope | None = None
    default_hook_scope: OptionScope | None = None
    server: Server
    kill_on_exit: bool | None = dataclasses.field(
        default=None,
        kw_only=True,
        repr=False,
        compare=False,
    )
    _created: bool = dataclasses.field(
        default=False,
        init=False,
        repr=False,
        compare=False,
    )

    _creation_probe: ReceiptProbe | None = dataclasses.field(
        default=None,
        init=False,
        repr=False,
        compare=False,
    )

    @property
    def created(self) -> bool:
        """Whether this handle was returned by the call that created the session."""
        return self._created

    def own(self, *, timeout: float | None = None) -> Scoped[Self]:
        """Accept fenced teardown responsibility for this live session."""
        from libtmux.ownership import Scoped

        return Scoped.adopt(self, timeout=timeout)

    def __enter__(self) -> Self:
        """Enter the context, returning self.

        Returns
        -------
        :class:`Session`
            The session instance
        """
        if self.kill_on_exit is None and not self._created:
            warnings.warn(
                "Entering 'with' on an unowned Session kills it on exit; "
                "a future release will only kill sessions created by the caller. "
                "Pass kill_on_exit=True (or use session.own()) to destroy it, or "
                "kill_on_exit=False to leave it running.",
                FutureWarning,
                stacklevel=2,
            )
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        exc_tb: types.TracebackType | None,
    ) -> None:
        """Exit context, killing the session unless ``kill_on_exit`` is ``False``."""
        if self.kill_on_exit is False:
            return
        if self.session_id is not None:
            try:
                self.kill()
            except exc.TmuxObjectDoesNotExist:
                return
            except exc.LibTmuxException as err:
                if (
                    exc.is_daemon_not_running_error(str(err))
                    or exc.is_target_not_found_error(str(err))
                    or "no current target" in str(err)
                ):
                    return
                raise
        elif self.session_name is not None and self.server.has_session(
            self.session_name
        ):
            with contextlib.suppress(exc.TmuxObjectDoesNotExist):
                self.kill()

    def refresh(self) -> None:
        """Refresh session attributes from tmux.

        Raises
        ------
        ValueError
            When ``session_id`` is unset. Surfaces a clear error under
            ``python -O``, where an ``assert`` would be stripped.
        """
        if self.session_id is None:
            msg = "Session must have a session_id to refresh"
            raise ValueError(msg)
        return super()._refresh(
            obj_key="session_id",
            obj_id=self.session_id,
            list_cmd="list-sessions",
        )

    @classmethod
    def from_session_id(cls, server: Server, session_id: str) -> Session:
        """Create Session from existing session_id.

        Parameters
        ----------
        server : :class:`~libtmux.server.Server`
            The tmux server holding the session.
        session_id : str
            Session id, e.g. ``"$1"``.

        Returns
        -------
        :class:`Session`

        Raises
        ------
        :exc:`~libtmux.exc.TmuxObjectDoesNotExist`
            When no such session exists on a reachable server.

        Examples
        --------
        >>> Session.from_session_id(
        ...     server=session.server, session_id=session.session_id
        ... )
        Session($1 ...)
        """
        session = fetch_obj(
            obj_key="session_id",
            obj_id=session_id,
            list_cmd="list-sessions",
            server=server,
        )
        return cls(server=server, **session)

    @classmethod
    def from_env(cls, env: t.Mapping[str, str] | None = None) -> Session:
        """Return the session this process's pane belongs to.

        The session id baked into ``$TMUX`` is frozen at pane spawn and goes
        stale the moment the pane's window is moved or linked elsewhere, so it
        is never read. tmux is asked instead: the pane row that
        :meth:`Pane.from_env` fetches is stamped with the session tmux
        considers canonical for that pane's window.

        Parameters
        ----------
        env : :class:`typing.Mapping`, optional
            Environment to read. Defaults to :data:`os.environ`.

        Returns
        -------
        :class:`Session`

        Raises
        ------
        :exc:`~libtmux.exc.NotInsideTmux`
            When ``$TMUX`` or ``$TMUX_PANE`` is unset or malformed.
        :exc:`~libtmux.exc.TmuxObjectDoesNotExist`
            When the pane named by ``$TMUX_PANE`` is gone.
        :exc:`~libtmux.exc.LibTmuxException`
            When the server named by ``$TMUX`` is unreachable.
        ValueError
            When the resolved pane carries no ``session_id``. Surfaces a clear
            error under ``python -O``, where an ``assert`` would be stripped.

        Examples
        --------
        >>> socket_path = server.cmd(  # doctest: +HIDE
        ...     "display-message", "-p", "-t", pane.pane_id, "#{socket_path}"
        ... ).stdout[0]

        Even a deliberately wrong session id in ``$TMUX`` cannot mislead it:

        >>> env = {"TMUX": f"{socket_path},1,999", "TMUX_PANE": pane.pane_id}
        >>> Session.from_env(env).session_id == session.session_id
        True

        >>> Session.from_env(env)
        Session($1 ...)

        .. versionadded:: 0.62
        """
        pane = Pane.from_env(env)
        if pane.session_id is None:
            msg = "Pane must have a session_id to resolve its session"
            raise ValueError(msg)
        return cls.from_session_id(
            server=pane.server,
            session_id=pane.session_id,
        )

    #
    # Relations
    #
    @property
    def windows(self) -> QueryList[Window]:
        """Windows contained by session.

        Can be accessed via
        :meth:`.windows.get() <libtmux._internal.query_list.QueryList.get()>` and
        :meth:`.windows.filter() <libtmux._internal.query_list.QueryList.filter()>`
        """
        windows: list[Window] = [
            Window(server=self.server, **obj)
            for obj in fetch_objs(
                list_cmd="list-windows",
                list_extra_args=["-t", str(self.session_id)],
                server=self.server,
            )
            if obj.get("session_id") == self.session_id
        ]

        return QueryList(windows)

    @property
    def panes(self) -> QueryList[Pane]:
        """Panes contained by session's windows.

        Can be accessed via
        :meth:`.panes.get() <libtmux._internal.query_list.QueryList.get()>` and
        :meth:`.panes.filter() <libtmux._internal.query_list.QueryList.filter()>`
        """
        panes: list[Pane] = [
            Pane(server=self.server, **obj)
            for obj in fetch_objs(
                list_cmd="list-panes",
                list_extra_args=["-s", "-t", str(self.session_id)],
                server=self.server,
            )
            if obj.get("session_id") == self.session_id
        ]

        return QueryList(panes)

    def search_windows(
        self,
        *,
        # Match public keyword name — https://docs.astral.sh/ruff/rules/builtin-argument-shadowing/
        filter: str | Format | None = None,  # noqa: A002
    ) -> QueryList[Window]:
        """Windows in this session, optionally filtered by tmux.

        Like :attr:`Session.windows` but with a ``filter`` kwarg passed to
        ``$ tmux list-windows -t <session> -f <filter>``.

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
        :attr:`Session.windows` : unfiltered :class:`QueryList` of every
            window in this session (Python-side ``.filter()`` runs
            against this).
        :ref:`native-filtering` : when to pick ``search_*`` over
            ``QueryList.filter()``.

        Examples
        --------
        >>> _ = session.new_window(window_name='gap7s_target')
        >>> _ = session.new_window(window_name='other_window')
        >>> matches = session.search_windows(filter='#{m:gap7s_*,#{window_name}}')
        >>> [w.window_name for w in matches]
        ['gap7s_target']
        """
        windows: list[Window] = [
            Window(server=self.server, **obj)
            for obj in fetch_objs(
                list_cmd="list-windows",
                list_extra_args=["-t", str(self.session_id)],
                server=self.server,
                filter=filter,
            )
            if obj.get("session_id") == self.session_id
        ]

        return QueryList(windows)

    def search_panes(
        self,
        *,
        # Match public keyword name — https://docs.astral.sh/ruff/rules/builtin-argument-shadowing/
        filter: str | Format | None = None,  # noqa: A002
    ) -> QueryList[Pane]:
        """Panes in this session, optionally filtered by tmux.

        Like :attr:`Session.panes` but with a ``filter`` kwarg passed to
        ``$ tmux list-panes -s -t <session> -f <filter>``.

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
        :attr:`Session.panes` : unfiltered :class:`QueryList` of every
            pane in this session (Python-side ``.filter()`` runs against
            this).
        :ref:`native-filtering` : when to pick ``search_*`` over
            ``QueryList.filter()``.

        Examples
        --------
        >>> target_pane = session.active_window.split()
        >>> matches = session.search_panes(
        ...     filter=f'#{{m:{target_pane.pane_id},#{{pane_id}}}}'
        ... )
        >>> [p.pane_id for p in matches] == [target_pane.pane_id]
        True
        """
        panes: list[Pane] = [
            Pane(server=self.server, **obj)
            for obj in fetch_objs(
                list_cmd="list-panes",
                list_extra_args=["-s", "-t", str(self.session_id)],
                server=self.server,
                filter=filter,
            )
            if obj.get("session_id") == self.session_id
        ]

        return QueryList(panes)

    #
    # Command
    #
    def cmd(
        self,
        cmd: str,
        *args: StrPath | int,
        target: str | int | None = None,
        timeout: float | _UnsetType | None = _UNSET,
    ) -> tmux_cmd:
        """Execute tmux subcommand within session context.

        Automatically binds target by adding  ``-t`` for object's session ID to the
        command. Pass ``target`` to keyword arguments to override.

        Examples
        --------
        >>> session.cmd('new-window', '-P').stdout[0]
        'libtmux...:....0'

        From raw output to an enriched `Window` object:

        >>> Window.from_window_id(window_id=session.cmd(
        ... 'new-window', '-P', '-F#{window_id}').stdout[0], server=session.server)
        Window(@... ...:..., Session($1 libtmux_...))

        Parameters
        ----------
        target : str, optional
            Optional custom target override. By default, the target is the session ID.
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

        .. versionchanged:: 0.34

           Passing target by ``-t`` is ignored. Use ``target`` keyword argument instead.

        .. versionchanged:: 0.8

            Renamed from ``.tmux`` to ``.cmd``.
        """
        from libtmux.server import _dispatch_scoped_cmd

        if target is None:
            target = self.session_id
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

    def lock_session(self) -> None:
        """Lock this session via ``$ tmux lock-session``.

        >>> session.lock_session()
        """
        proc = self.cmd("lock-session")

        raise_if_stderr(proc, "lock-session")

    def detach_client(
        self,
        *,
        shell_command: str | None = None,
    ) -> None:
        """Detach every client attached to this session.

        Maps to ``$ tmux detach-client -s <session_id>`` — the only
        ``detach-client`` flag group that is genuinely session-scoped.

        Parameters
        ----------
        shell_command : str, optional
            Run a shell command on the detached client(s) after detach
            (``-E`` flag).

        See Also
        --------
        :meth:`Server.detach_client` : detach a specific client by name
            (``-t`` flag) — server-wide client lookup, not session-scoped.
        :meth:`Server.detach_all_clients` : detach every client on the
            server (``-a`` flag).

        Examples
        --------
        >>> with control_mode() as ctl:
        ...     session.detach_client()
        """
        tmux_args: tuple[str, ...] = ()

        if shell_command is not None:
            tmux_args += ("-E", shell_command)

        tmux_args += ("-s", str(self.session_id))

        proc = self.server.cmd("detach-client", *tmux_args)

        raise_if_stderr(proc, "detach-client")

    def last_window(self) -> Window:
        """Select the last (previously selected) window.

        Wraps ``$ tmux last-window``.

        Returns
        -------
        :class:`Window`
            The newly active window.

        Examples
        --------
        >>> w1 = session.new_window(window_name='lw_a')
        >>> w2 = session.new_window(window_name='lw_b', attach=True)
        >>> session.last_window()
        Window(...)
        """
        proc = self.cmd("last-window")

        raise_if_stderr(proc, "last-window")

        return self.active_window

    def next_window(self) -> Window:
        """Select the next window.

        Wraps ``$ tmux next-window``.

        Returns
        -------
        :class:`Window`
            The newly active window.

        Examples
        --------
        >>> w = session.new_window(window_name='nw_test')
        >>> session.next_window()
        Window(...)
        """
        proc = self.cmd("next-window")

        raise_if_stderr(proc, "next-window")

        return self.active_window

    def previous_window(self) -> Window:
        """Select the previous window.

        Wraps ``$ tmux previous-window``.

        Returns
        -------
        :class:`Window`
            The newly active window.

        Examples
        --------
        >>> w = session.new_window(window_name='pw_test')
        >>> session.previous_window()
        Window(...)
        """
        proc = self.cmd("previous-window")

        raise_if_stderr(proc, "previous-window")

        return self.active_window

    def select_window(self, target_window: str | int) -> Window:
        """Select window and return the selected window.

        Parameters
        ----------
        window : str
            ``target_window`` can also be 'last-window' (``-l``), 'next-window'
            (``-n``), or 'previous-window' (``-p``)

        Returns
        -------
        :class:`Window`

        Notes
        -----
        .. todo::

            assure ``-l``, ``-n``, ``-p`` work.
        """
        # Note that we also provide the session ID here, since cmd()
        # will not automatically add it as there is already a '-t'
        # argument provided.
        target = f"{self.session_id}:{target_window}"

        proc = self.cmd("select-window", target=target)

        raise_if_stderr(proc, "select-window")

        return self.active_window

    #
    # Computed properties
    #
    @property
    def active_pane(self) -> Pane | None:
        """Return the active :class:`Pane` object."""
        return self.active_window.active_pane

    @property
    def active_window(self) -> Window:
        """Return the active :class:`Window` object."""
        active_windows = self.windows.filter(window_active="1")

        if len(active_windows) == 1:
            return next(iter(active_windows))
        if len(active_windows) == 0:
            raise exc.NoActiveWindow
        raise exc.MultipleActiveWindows(count=len(active_windows))

        if len(self._windows) == 0:
            raise exc.NoWindowsExist
        return None

    def attach(
        self,
        exit_: bool | None = None,
        flags_: list[str] | None = None,
    ) -> Session:
        """Return ``$ tmux attach-session`` aka alias: ``$ tmux attach``.

        Examples
        --------
        >>> session = server.new_session()

        >>> session not in server.attached_sessions
        True
        """
        flags: tuple[str, ...] = ()

        if exit_ is not None and exit_:
            flags += ("-x",)

        if flags_ is not None:
            flags += tuple(f"{','.join(flags_)}")

        from libtmux.server import _should_omit_unbounded_timeout

        proc = (
            self.cmd("attach-session", *flags)
            if _should_omit_unbounded_timeout(self.server)
            else self.cmd("attach-session", *flags, timeout=None)
        )

        raise_if_stderr(proc, "attach-session")

        return self

    def kill(
        self,
        all_except: bool | None = None,
        clear: bool | None = None,
        group: bool | None = None,
    ) -> None:
        """Kill :class:`Session`, closes linked windows and detach all clients.

        ``$ tmux kill-session``.

        Parameters
        ----------
        all_except : bool, optional
            Kill all sessions in server except this one.
        clear : bool, optional
            Clear alerts (bell, activity, or silence) in all windows.
        group : bool, optional
            Kill all sessions in this session's group (``-g`` flag).
            Requires tmux 3.7+. If used with tmux < 3.7, a warning is issued
            and the flag is ignored.

        Examples
        --------
        Kill a session:

        >>> session_1 = server.new_session()

        >>> session_1 in server.sessions
        True

        >>> session_1.kill()

        >>> session_1 not in server.sessions
        True

        Kill all sessions except the current one:

        >>> one_session_to_rule_them_all = server.new_session()

        >>> other_sessions = server.new_session(
        ...     ), server.new_session()

        >>> all([w in server.sessions for w in other_sessions])
        True

        >>> one_session_to_rule_them_all.kill(all_except=True)

        >>> all([w not in server.sessions for w in other_sessions])
        True

        >>> one_session_to_rule_them_all in server.sessions
        True
        """
        flags: tuple[str, ...] = ()

        if all_except:
            flags += ("-a",)

        if clear:  # Clear alerts (bell, activity, or silence) in all windows
            flags += ("-C",)

        if group:  # Kill all sessions in this session's group (tmux 3.7+)
            if has_gte_version("3.7", tmux_bin=self.server.tmux_bin):
                flags += ("-g",)
            else:
                warnings.warn(
                    "group requires tmux 3.7+, ignoring",
                    stacklevel=2,
                )

        proc = self.cmd(
            "kill-session",
            *flags,
        )

        raise_if_stderr(proc, "kill-session")

        logger.info(
            "other sessions killed" if all_except else "session killed",
            extra=object_extra(
                "kill-session",
                socket=self.server.socket_path or self.server.socket_name,
                session=self.session_name,
                target=self.session_id,
            ),
        )

    def switch_client(self) -> Session:
        """Switch client to session.

        Raises
        ------
        :exc:`exc.LibTmuxException`
        """
        proc = self.cmd("switch-client")

        raise_if_stderr(proc, "switch-client")

        return self

    def rename_session(self, new_name: str | Format) -> Session:
        """Rename session and return new :class:`Session` object.

        Parameters
        ----------
        new_name : str or Format
            New session name.
            A :class:`~libtmux.Format` is expanded by tmux; a ``str`` is used as typed.

        Raises
        ------
        :exc:`exc.BadSessionName`
        """
        # tmux validates a Format's result after expanding it.
        if isinstance(new_name, str):
            session_check_name(new_name)

        proc = self.cmd(
            "rename-session", "--", escape_trailing_separator(_format_arg(new_name))
        )

        raise_if_stderr(proc, "rename-session")

        self.refresh()

        logger.info(
            "session renamed",
            extra=object_extra(
                "rename-session",
                socket=self.server.socket_path or self.server.socket_name,
                session=str(new_name),
                target=self.session_id,
            ),
        )

        return self

    def _find_window_by_name(self, window_name: str | Format) -> Window | None:
        """Return this session's window named *window_name*, if there is one.

        A ``str`` is compared as typed. A :class:`~libtmux.Format` is expanded
        once against the session, as tmux expands a new window's name.

        Raises
        ------
        :exc:`~libtmux.exc.LibTmuxException`
            More than one window has the name.

        Examples
        --------
        >>> logs = session.new_window(window_name="find-logs")
        >>> session._find_window_by_name("find-logs") == logs
        True
        >>> session._find_window_by_name("find-missing") is None
        True
        """
        name = self._expand_window_name(window_name)
        matches = [window for window in self.windows if window.window_name == name]
        if len(matches) > 1:
            msg = f"multiple windows named {name}"
            raise exc.LibTmuxException(msg, subcommand="new-window")
        return matches[0] if matches else None

    def _expand_window_name(self, window_name: str | Format) -> str:
        """Return *window_name* as tmux names a new window in this session.

        A ``str`` is returned as typed; a :class:`~libtmux.Format` is expanded
        once against the session.

        Examples
        --------
        >>> session._expand_window_name("#S")
        '#S'
        >>> session._expand_window_name(Format("#{session_id}")) == session.session_id
        True
        """
        if not isinstance(window_name, Format):
            return window_name
        proc = self.cmd("display-message", "-p", window_name.template)
        raise_if_stderr(proc, "display-message")
        return proc.stdout[0] if proc.stdout else ""

    def _require_window_name(
        self,
        window: Window | None,
        window_name: str | Format | None,
        where: str,
    ) -> Window | None:
        """Return *window* when it has *window_name*; ``select_existing`` asked.

        Raises
        ------
        :exc:`~libtmux.exc.LibTmuxException`
            *window* exists and *window_name* is given but differs.

        Examples
        --------
        >>> named = session.new_window(window_name="require-name")
        >>> session._require_window_name(named, None, "x") == named
        True
        >>> session._require_window_name(named, "require-name", "x") == named
        True
        >>> session._require_window_name(named, "other", "x")
        Traceback (most recent call last):
        ...
        libtmux.exc.LibTmuxException: ...is named 'require-name', not 'other'...
        """
        if window is None or window_name is None:
            return window
        name = self._expand_window_name(window_name)
        if window.window_name != name:
            msg = (
                f"select_existing: window {where} is named {window.window_name!r}, "
                f"not {name!r}; pass no window_name to reuse it whatever its name"
            )
            raise exc.LibTmuxException(msg, subcommand="new-window")
        return window

    def _find_existing_window(
        self,
        window_name: str | Format | None,
        *,
        window_index: str,
        target_window: str | None,
    ) -> Window | None:
        """Return the window ``select_existing`` names, if it exists.

        ``target_window`` may be a window ID, or a session ID or exact session
        name with an optional ``:index``; a bare number is an index in this
        session. An index is absolute, or relative to the session's active
        window (``+2``, ``-1``, ``+``, ``-``), as tmux counts it. The window at
        an index or window ID is returned whatever its name when *window_name*
        is ``None``, as tmux 3.8 does; otherwise it must have that name.
        Without an index, *window_name* is looked up by
        :meth:`Session._find_window_by_name`.

        Raises
        ------
        :exc:`~libtmux.exc.LibTmuxException`
            The target or index is not one of those forms, the target names no
            session, the window at the index or window ID has another name, or
            more than one window has the name.

        Examples
        --------
        >>> logs = session.new_window(window_name="find-index", window_index="7")
        >>> session._find_existing_window(
        ...     None, window_index="7", target_window=None
        ... ) == logs
        True
        >>> session._find_existing_window(
        ...     None, window_index="8", target_window=None
        ... ) is None
        True
        """
        if target_window and re.fullmatch(r"@[0-9]+", target_window):
            window = next(
                (w for w in self.server.windows if w.window_id == target_window),
                None,
            )
            if window is None:
                return None
            return window.session._require_window_name(
                window, window_name, target_window
            )
        session: Session = self
        index = window_index or ""
        if target_window:
            session_part, colon, index = target_window.partition(":")
            if not colon and session_part.isdigit():
                session_part, index = "", session_part
            if session_part:
                attribute = (
                    "session_id" if session_part.startswith("$") else "session_name"
                )
                found = [
                    s
                    for s in self.server.sessions
                    if getattr(s, attribute) == session_part
                ]
                if not found:
                    msg = f"select_existing found no session {session_part}"
                    raise exc.LibTmuxException(msg, subcommand="new-window")
                session = found[0]
        if index:
            relative = re.fullmatch(r"([+-])([0-9]*)", index)
            if relative is not None:
                origin = int(session.active_window.window_index or "0")
                offset = int(relative.group(2) or "1")
                wanted = (
                    origin + offset if relative.group(1) == "+" else origin - offset
                )
            elif index.isdigit():
                wanted = int(index)
            else:
                msg = f"select_existing cannot resolve window index {index}"
                raise exc.LibTmuxException(msg, subcommand="new-window")
            window = next(
                (w for w in session.windows if w.window_index == str(wanted)),
                None,
            )
            return session._require_window_name(
                window, window_name, f"{session.session_id}:{wanted}"
            )
        if window_name is None:
            return None
        return session._find_window_by_name(window_name)

    def _expand_window_name_strict(self, window_name: str | Format) -> str:
        """Expand *window_name* against this session, classifying socket errors."""
        if not isinstance(window_name, Format):
            if "\x00" in window_name:
                msg = "window_name cannot contain NUL"
                raise ValueError(msg)
            return window_name
        try:
            proc = self.cmd("display-message", "-p", window_name.template)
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
            if (
                exc.is_target_not_found_error(detail)
                or detail.strip() == "no current target"
            ):
                raise exc.TmuxObjectDoesNotExist(
                    obj_key="session_id",
                    obj_id=str(self.session_id),
                    list_cmd="display-message",
                    list_extra_args=("-t", str(self.session_id)),
                )
            raise exc.TmuxSessionLookupError(
                detail or f"display-message exited with status {proc.returncode}",
                subcommand="display-message",
            )
        return "\n".join(proc.stdout)

    def _fetch_session_window_rows_strict(self) -> OutputsRaw:
        """List windows in this session, distinguishing target miss from dead socket."""
        try:
            rows = fetch_objs(
                list_cmd="list-windows",
                list_extra_args=["-t", str(self.session_id)],
                server=self.server,
            )
        except (
            exc.TmuxCommandTimeout,
            exc.TmuxCommandNotFound,
            exc.SocketPathTooLong,
        ):
            raise
        except exc.TmuxObjectDoesNotExist:
            raise
        except (exc.LibTmuxException, OSError) as err:
            detail = str(err)
            if exc.is_target_not_found_error(detail) or "no current target" in detail:
                raise exc.TmuxObjectDoesNotExist(
                    obj_key="session_id",
                    obj_id=str(self.session_id),
                    list_cmd="list-windows",
                    list_extra_args=("-t", str(self.session_id)),
                ) from err
            raise exc.TmuxSessionLookupError(detail, subcommand="list-windows") from err
        return [row for row in rows if row.get("session_id") == self.session_id]

    def get_window(self, window_name: str) -> Window:
        """Return the exact window named *window_name* in this session.

        Raises
        ------
        :exc:`~libtmux.exc.TmuxObjectDoesNotExist`
            When the window (or this session) does not exist on a live server.
        :exc:`~libtmux.exc.TmuxSessionLookupError`
            When the server socket is dead, unreachable, or broken.
        :exc:`~libtmux.exc.MultipleObjectsReturned`
            When multiple distinct windows in this session share *window_name*.
        """
        if not isinstance(window_name, str) or "\x00" in window_name:
            msg = "window_name must be a str without NUL"
            raise ValueError(msg)

        rows = self._fetch_session_window_rows_strict()
        matches = [row for row in rows if row.get("window_name") == window_name]
        if not matches:
            raise exc.TmuxObjectDoesNotExist(
                obj_key="window_name",
                obj_id=window_name,
                list_cmd="list-windows",
                list_extra_args=("-t", str(self.session_id)),
            )
        distinct_ids = {row.get("window_id") for row in matches}
        if len(distinct_ids) > 1:
            raise exc.MultipleObjectsReturned(
                count=len(distinct_ids),
                query={"window_name": window_name},
            )
        return Window(server=self.server, **_best_winlink(matches))

    def get_or_create_window(
        self,
        window_name: str | Format,
        *,
        attach: bool = False,
        start_directory: StrPath | Format | None = None,
        window_shell: str | None = None,
        environment: Mapping[str, str] | None = None,
        direction: WindowDirection | None = None,
        kill_on_exit: bool | None = None,
    ) -> Window:
        """Return an existing exact-match window in this session or create one.

        Sets :attr:`Window.created` to ``True`` when created and ``False`` when
        reused. Sets :attr:`Window.kill_on_exit` to ``False`` when reused (if
        *kill_on_exit* is ``None``) so ``with`` never kills a borrowed window.
        """
        _validate_environment(environment)
        target_name = self._expand_window_name_strict(window_name)
        rows = self._fetch_session_window_rows_strict()
        matches = [row for row in rows if row.get("window_name") == target_name]
        distinct_ids = {row.get("window_id") for row in matches}
        if len(distinct_ids) > 1:
            raise exc.MultipleObjectsReturned(
                count=len(distinct_ids),
                query={"window_name": target_name},
            )
        if matches:
            reused = Window(
                server=self.server,
                kill_on_exit=False if kill_on_exit is None else kill_on_exit,
                **_best_winlink(matches),
            )
            reused._created = False
            if attach:
                proc = self.cmd("select-window", target=reused.window_id)
                raise_if_stderr(proc, "select-window")
                reused.refresh()
            return reused

        new_win_fn = getattr(self.new_window, "__func__", self.new_window)
        if new_win_fn is Session.new_window:
            result = self.new_window(
                window_name=window_name,
                start_directory=start_directory,
                attach=attach,
                window_shell=window_shell,
                environment=dict(environment) if environment is not None else None,
                direction=direction,
                select_existing=True,
            )
        else:
            result = self.new_window(
                window_name=window_name,
                start_directory=start_directory,
                attach=attach,
                window_shell=window_shell,
                environment=dict(environment) if environment is not None else None,
                direction=direction,
            )
        if not result.created:
            result.kill_on_exit = False if kill_on_exit is None else kill_on_exit
            return result
        result.kill_on_exit = True if kill_on_exit is None else kill_on_exit
        return result

    def scoped_window(
        self,
        window_name: str | Format,
        *,
        policy: t.Literal["get_or_create", "create", "reuse"] = "get_or_create",
        kill_existing: bool | None = None,
        attach: bool = False,
        start_directory: StrPath | Format | None = None,
        window_shell: str | None = None,
        environment: Mapping[str, str] | None = None,
        direction: WindowDirection | None = None,
    ) -> Scoped[Window]:
        """Return a single-use :class:`~libtmux.ownership.Scoped` window guard."""
        from libtmux.ownership import Scoped, _build_created_guard, _capture_identity

        if policy not in {"get_or_create", "create", "reuse"}:
            msg = (
                f"invalid policy {policy!r}; expected 'get_or_create', "
                "'create', or 'reuse'"
            )
            raise ValueError(msg)
        if kill_existing and policy != "create":
            msg = "kill_existing=True requires policy='create'"
            raise ValueError(msg)

        _validate_environment(environment)

        if policy == "reuse":
            target_name = self._expand_window_name_strict(window_name)
            reused = self.get_window(target_name)
            reused._created = False
            reused.kill_on_exit = False
            if attach:
                proc = self.cmd("select-window", target=reused.window_id)
                raise_if_stderr(proc, "select-window")
                reused.refresh()
            identity = _capture_identity(
                self.server,
                "window",
                reused.window_id,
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
                server=self.server,
                identity=identity,
                created=False,
                adopted=False,
                owns_teardown=False,
            )

        if policy == "create":
            created = self.new_window(
                window_name=window_name,
                start_directory=start_directory,
                attach=attach,
                window_shell=window_shell,
                environment=dict(environment) if environment is not None else None,
                direction=direction,
                kill_existing=kill_existing,
                kill_on_exit=False,
            )
            return _build_created_guard(created)

        window = self.get_or_create_window(
            window_name,
            attach=attach,
            start_directory=start_directory,
            window_shell=window_shell,
            environment=environment,
            direction=direction,
            kill_on_exit=False,
        )
        if window.created:
            return _build_created_guard(window)

        identity = _capture_identity(
            self.server,
            "window",
            window.window_id,
            expected_pid=(
                int(window.pid) if window.pid and window.pid.isdecimal() else None
            ),
            expected_start_time=(
                int(window.start_time)
                if window.start_time and window.start_time.isdecimal()
                else None
            ),
        )
        return Scoped(
            window,
            server=self.server,
            identity=identity,
            created=False,
            adopted=False,
            owns_teardown=False,
        )

    def new_window(
        self,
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
        """Create new window, returns new :class:`Window`.

        By default, this will make the window active. For the new window
        to be created and not set to current, pass in ``attach=False``.

        Parameters
        ----------
        window_name : str or Format, optional
            A :class:`~libtmux.Format` is expanded by tmux; a ``str`` is used as typed.
        start_directory : str, PathLike or Format, optional
            working directory in which the new window is created.
            A :class:`~libtmux.Format` is expanded by tmux; a path is used as typed.
        attach : bool, optional
            make new window the current window after creating it, default True.
        window_index : str
            create the new window at the given index position. Default is empty
            string which will create the window in the next available position.
        window_shell : str, optional
            execute a command on starting the window.  The window will close
            when the command exits.

            .. note::
                When this command exits the window will close.  This feature is
                useful for long-running processes where the closing of the
                window upon completion is desired.

        direction : WindowDirection, optional
            Insert window before or after target window.

        target_window : str, optional
            Used by :meth:`Window.new_window` to specify the target window.
        kill_existing : bool, optional
            Destroy the window at the target index if it already exists
            (``-k`` flag). Combining it with ``select_existing`` raises
            :exc:`ValueError`.

            .. versionadded:: 0.56
        select_existing : bool, optional
            Return the existing window instead of creating another (tmux's
            ``-S`` flag). libtmux finds it itself, so every tmux release
            returns the same window: the window at ``window_index`` or at a
            ``target_window`` index, or the window a ``target_window`` window
            ID names; otherwise the window with this name, in this session or
            the session ``target_window`` names. Without a ``window_name``, the
            window at an index or window ID is returned whatever its name, as
            tmux 3.8 does. With one, that window must have the name: another
            name raises :exc:`~libtmux.exc.LibTmuxException` and nothing is
            created, where tmux 3.8 would return the window. A ``str`` name is
            compared as typed, and a :class:`~libtmux.Format` is expanded once
            against the session first. The window is selected only with
            ``attach=True``. Two windows with the name, or a ``target_window``
            that is not a window ID, session ID, exact session name or index,
            also raise :exc:`~libtmux.exc.LibTmuxException`.

            The lookup and the creation are separate tmux commands, so two
            callers can both create the window, and a relative index such as
            ``+2`` counts from the window active at the lookup. tmux reads a
            name containing a backslash back with the backslash doubled once it
            has stored the name escaped (after
            :meth:`~libtmux.Window.rename_window`, and for any new window from
            tmux 3.7), so such a name is not found and another window is
            created. A :class:`~libtmux.Format` name is expanded with
            ``display-message``, where ``#{command}`` reads ``display-message``
            while tmux names the window ``new-window``, so that name is not
            found either.

            Entering ``with`` on the returned :class:`~libtmux.Window` kills it
            on exit, even when an existing window was returned.

            .. versionadded:: 0.56

        .. versionchanged:: 0.28.0

           ``attach`` default changed from ``True`` to ``False``.

        See Also
        --------
        :meth:`Window.new_window()`

        Examples
        --------
        >>> window_initial = session.new_window(window_name='Example')
        >>> window_initial
        Window(@... 2:Example, Session($1 libtmux_...))
        >>> window_initial.window_index
        '2'

        >>> window_before = session.new_window(
        ... window_name='Window before', direction=WindowDirection.Before)
        >>> window_initial.refresh()
        >>> window_before
        Window(@... 1:Window before, Session($1 libtmux_...))
        >>> window_initial
        Window(@... 3:Example, Session($1 libtmux_...))

        >>> window_after = session.new_window(
        ... window_name='Window after', direction=WindowDirection.After)
        >>> window_initial.refresh()
        >>> window_after.refresh()
        >>> window_after
        Window(@... 3:Window after, Session($1 libtmux_...))
        >>> window_initial
        Window(@... 4:Example, Session($1 libtmux_...))
        >>> window_before
        Window(@... 1:Window before, Session($1 libtmux_...))

        Returns
        -------
        :class:`Window`
            The newly created window.
        """
        _validate_environment(environment)
        if select_existing and kill_existing:
            msg = (
                "select_existing and kill_existing cannot be combined: one "
                "returns the existing window, the other replaces it"
            )
            raise ValueError(msg)

        window_args: tuple[str, ...] = ()

        if not attach:
            window_args += ("-d",)

        window_args += ("-P",)

        # Catch empty string and default (`None`)
        if start_directory:
            window_args += (
                escape_trailing_separator(f"-c{_format_path_arg(start_directory)}"),
            )

        window_args += ("-F#{window_id}",)  # output
        if window_name is not None:
            window_args += ("-n", escape_trailing_separator(_format_arg(window_name)))

        if environment:
            for k, v in environment.items():
                window_args += (escape_trailing_separator(f"-e{k}={v}"),)

        if direction is not None:
            window_args += (WINDOW_DIRECTION_FLAG_MAP[direction],)

        if kill_existing:
            window_args += ("-k",)

        # tmux's -S matches differently per release (an index only from 3.8)
        # and prints nothing on reuse, so libtmux finds the window itself.
        if select_existing:
            existing = self._find_existing_window(
                window_name,
                window_index=window_index,
                target_window=target_window,
            )
            if existing is not None:
                existing._created = False
                if kill_on_exit is not None:
                    existing.kill_on_exit = kill_on_exit
                if attach:
                    proc = self.cmd("select-window", target=existing.window_id)
                    raise_if_stderr(proc, "select-window")
                return existing
            if (
                isinstance(window_name, str)
                and not isinstance(window_name, Format)
                and not window_index
                and not target_window
                and "\\" not in window_name
                and "#" not in window_name
            ):
                window_args += ("-S",)

        # Empty string for window_index selects the first available index.
        target = f"{self.session_id}:{window_index}"
        if target_window:
            target = target_window
        else:
            window_args += (f"-t{self.session_id}:{window_index}",)

        if window_shell:
            window_args += (escape_trailing_separator(window_shell),)

        window_args += make_receipt_probe_args(secrets.token_hex(16))

        cmd = self.cmd("new-window", *window_args, target=target)

        raise_if_stderr(cmd, "new-window")

        remaining_stdout, probe = extract_receipt_probe(cmd.stdout)
        if not remaining_stdout and select_existing:
            raced = self._find_existing_window(
                window_name,
                window_index=window_index,
                target_window=target_window,
            )
            if raced is not None:
                raced._created = False
                if kill_on_exit is not None:
                    raced.kill_on_exit = kill_on_exit
                if attach:
                    proc = self.cmd("select-window", target=raced.window_id)
                    raise_if_stderr(proc, "select-window")
                    raced.refresh()
                return raced
        window_output = remaining_stdout[0]

        window_formatters = dict(
            zip(["window_id"], window_output.split(FORMAT_SEPARATOR), strict=False),
        )

        window = Window.from_window_id(
            server=self.server,
            window_id=window_formatters["window_id"],
        )
        window._created = True
        window._creation_probe = probe
        if kill_on_exit is not None:
            window.kill_on_exit = kill_on_exit

        logger.info(
            "window created",
            extra=object_extra(
                "new-window",
                socket=self.server.socket_path or self.server.socket_name,
                session=self.session_name,
                window=window.window_name,
                target=target,
            ),
        )

        return window

    def kill_window(self, target_window: str | int | None = None) -> None:
        """Close a tmux window, and all panes inside it, ``$ tmux kill-window``.

        Kill the current window or the window at ``target-window``. removing it
        from any sessions to which it is linked.

        Parameters
        ----------
        target_window : str | int, optional
            Window to kill. An index or a name is resolved within this
            session; a window id (``@1``) or a target that names a session
            (``other:1``) is passed to tmux as given.

        Raises
        ------
        :exc:`libtmux.exc.LibTmuxException`
            If tmux returns an error.
        """
        target: str | int | None = target_window
        if target_window is not None:
            target = str(target_window)
            if not target.startswith("@") and ":" not in target:
                # tmux resolves a bare index or name in its own current session.
                target = f"{self.session_id}:{target}"

        proc = self.cmd("kill-window", target=target)

        raise_if_stderr(proc, "kill-window")

        logger.info(
            "window killed",
            extra=object_extra(
                "kill-window",
                socket=self.server.socket_path or self.server.socket_name,
                session=self.session_name,
                target=target,
            ),
        )

    #
    # Dunder
    #
    def __eq__(self, other: object) -> bool:
        """Equal operator for :class:`Session` object."""
        if isinstance(other, Session):
            return self.session_id == other.session_id
        return False

    def __repr__(self) -> str:
        """Representation of :class:`Session` object."""
        return f"{self.__class__.__name__}({self.session_id} {self.session_name})"

    #
    # Aliases
    #
    @property
    def id(self) -> str | None:
        """Alias of :attr:`Session.session_id`.

        >>> session.id
        '$1'

        >>> session.id == session.session_id
        True
        """
        return self.session_id

    @property
    def name(self) -> str | None:
        """Alias of :attr:`Session.session_name`.

        >>> session.name
        'libtmux_...'

        >>> session.name == session.session_name
        True
        """
        return self.session_name

    #
    # Legacy: Redundant stuff we want to remove
    #
    @property
    def attached_pane(self) -> Pane | None:
        """Return the active :class:`Pane` object.

        Notes
        -----
        .. deprecated:: 0.31

           Deprecated in favor of :meth:`.active_pane`.
        """
        raise exc.DeprecatedError(
            deprecated="Session.attached_pane",
            replacement="Session.active_pane",
            version="0.31.0",
        )

    @property
    def attached_window(self) -> Window:
        """Return the active :class:`Window` object.

        Notes
        -----
        .. deprecated:: 0.31

           Deprecated in favor of :meth:`.active_window`.
        """
        raise exc.DeprecatedError(
            deprecated="Session.attached_window",
            replacement="Session.active_window",
            version="0.31.0",
        )

    def attach_session(self) -> Session:
        """Return ``$ tmux attach-session`` aka alias: ``$ tmux attach``.

        Notes
        -----
        .. deprecated:: 0.30

           Deprecated in favor of :meth:`.attach()`.
        """
        raise exc.DeprecatedError(
            deprecated="Session.attach_session()",
            replacement="Session.attach()",
            version="0.30.0",
        )

    def kill_session(self) -> None:
        """Destroy session.

        Notes
        -----
        .. deprecated:: 0.30

           Deprecated in favor of :meth:`.kill()`.
        """
        raise exc.DeprecatedError(
            deprecated="Session.kill_session()",
            replacement="Session.kill()",
            version="0.30.0",
        )

    def get(self, key: str, default: object = None) -> Never:
        """Return key-based lookup. Deprecated by attributes.

        .. deprecated:: 0.17

           Deprecated by attribute lookup.e.g. ``session['session_name']`` is now
           accessed via ``session.session_name``.

        """
        raise exc.DeprecatedError(
            deprecated="Session.get()",
            replacement="direct attribute access (e.g., session.session_name)",
            version="0.17.0",
        )

    def __getitem__(self, key: str) -> Never:
        """Return item lookup by key. Deprecated in favor of attributes.

        .. deprecated:: 0.17

           Deprecated in favor of attributes. e.g. ``session['session_name']`` is now
           accessed via ``session.session_name``.

        """
        raise exc.DeprecatedError(
            deprecated="Session[key] lookup",
            replacement="direct attribute access (e.g., session.session_name)",
            version="0.17.0",
        )

    def get_by_id(self, session_id: str) -> Window | None:
        """Return window by id. Deprecated in favor of :meth:`.windows.get()`.

        .. deprecated:: 0.16

           Deprecated by :meth:`.windows.get()`.

        """
        raise exc.DeprecatedError(
            deprecated="Session.get_by_id()",
            replacement="Session.windows.get(window_id=..., default=None)",
            version="0.16.0",
        )

    def where(self, kwargs: dict[str, t.Any]) -> list[Window]:
        """Filter through windows, return list of :class:`Window`.

        .. deprecated:: 0.17

           Deprecated by :meth:`.windows.filter()`.

        """
        raise exc.DeprecatedError(
            deprecated="Session.where()",
            replacement="Session.windows.filter()",
            version="0.17.0",
        )

    def find_where(self, kwargs: dict[str, t.Any]) -> Window | None:
        """Filter through windows, return first :class:`Window`.

        .. deprecated:: 0.17

           Slated to be removed in favor of :meth:`.windows.get()`.

        """
        raise exc.DeprecatedError(
            deprecated="Session.find_where()",
            replacement="Session.windows.get(default=None, **kwargs)",
            version="0.17.0",
        )

    def _list_windows(self) -> list[WindowDict]:
        """Return list of windows (deprecated in favor of :attr:`.windows`).

        .. deprecated:: 0.17

           Slated to be removed in favor of :attr:`.windows`.

        """
        raise exc.DeprecatedError(
            deprecated="Session._list_windows()",
            replacement="Session.windows property",
            version="0.17.0",
        )

    @property
    def _windows(self) -> list[WindowDict]:
        """Property / alias to return :meth:`Session._list_windows`.

        .. deprecated:: 0.17

           Slated to be removed in favor of :attr:`.windows`.

        """
        raise exc.DeprecatedError(
            deprecated="Session._windows",
            replacement="Session.windows property",
            version="0.17.0",
        )

    def list_windows(self) -> list[Window]:
        """Return a list of :class:`Window` from the ``tmux(1)`` session.

        .. deprecated:: 0.17

           Slated to be removed in favor of :attr:`.windows`.

        """
        raise exc.DeprecatedError(
            deprecated="Session.list_windows()",
            replacement="Session.windows property",
            version="0.17.0",
        )

    @property
    def children(self) -> QueryList[Window]:
        """Was used by TmuxRelationalObject (but that's longer used in this class).

        .. deprecated:: 0.17

           Slated to be removed in favor of :attr:`.windows`.

        """
        raise exc.DeprecatedError(
            deprecated="Session.children",
            replacement="Session.windows property",
            version="0.17.0",
        )
