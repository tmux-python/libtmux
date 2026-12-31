"""Helpers for tmux hooks.

tmux Hook Features
------------------
Hooks are array options (e.g., ``session-renamed[0]``, ``session-renamed[1]``)
with sparse index support (can have gaps: ``[0]``, ``[5]``, ``[10]``).

All features available in libtmux's minimum supported version (tmux 3.3a):

- Session, window, and pane-level hooks
- Window hooks via ``-w`` flag, pane hooks via ``-p`` flag
- Hook scope separation (session vs window vs pane)
- ``client-active`` hook
- ``window-resized`` hook

**tmux 3.5+**:
- ``pane-title-changed`` hook
- ``client-light-theme`` / ``client-dark-theme`` hooks
- ``command-error`` hook

**tmux 3.8+**:
- Format monitors: :meth:`~HooksMixin.set_format_monitor`
- User events: :meth:`~HooksMixin.fire_event`
- Listing templates: ``format_string`` on :meth:`~HooksMixin.show_hooks`

Bulk Operations API
-------------------
This module provides bulk operations for managing multiple indexed hooks:

- :meth:`~HooksMixin.set_hooks` - Set multiple hooks at once
"""

from __future__ import annotations

import logging
import re
import typing as t
import warnings
from dataclasses import dataclass

from libtmux._internal.constants import (
    Hooks,
)
from libtmux._internal.sparse_array import SparseArray
from libtmux._internal.support import capabilities
from libtmux.common import (
    CmdMixin,
    _format_text,
    _literal,
    escape_trailing_separator,
    raise_if_stderr,
)
from libtmux.constants import (
    DEFAULT_OPTION_SCOPE,
    HOOK_SCOPE_FLAG_MAP,
    OptionScope,
    _DefaultOptionScope,
)
from libtmux.formats import FORMAT_SEPARATOR
from libtmux.options import handle_option_error

if t.TYPE_CHECKING:
    from typing import Self

    from libtmux.formats import Format

HookDict = dict[str, str | int]
HookValues = dict[int, str] | SparseArray[str] | list[str]

logger = logging.getLogger(__name__)

#: What a format monitor samples: the session, one pane or window, or all of them.
_MONITOR_WHAT = re.compile(r"(?:[%@](?:\*|\d+))?")
_MONITOR_FIELDS = (
    "option_name",
    "hook_monitor_target",
    "hook_fire_count",
    "hook_monitor_format",
)


@dataclass(frozen=True)
class FormatMonitor:
    """A format monitor, as :meth:`HooksMixin.show_format_monitors` lists it.

    Attributes
    ----------
    name : str
        Name of the hook the monitor runs and of the event it fires. It
        begins with ``@``.
    what : str
        What tmux samples the format for: ``""`` for the session, a pane ID
        such as ``"%1"``, ``"%*"`` for every pane in the session, a window ID
        such as ``"@1"``, or ``"@*"`` for every window in the session.
    format_string : str
        The format tmux samples.
    fire_count : int
        How many changes the monitor has reported since it was set.

    Examples
    --------
    >>> FormatMonitor("@in-mode", "%1", "#{pane_in_mode}", 0)
    FormatMonitor(name='@in-mode', what='%1', format_string='#{pane_in_mode}',
    fire_count=0)

    .. versionadded:: 0.71
    """

    name: str
    what: str
    format_string: str
    fire_count: int


def _coerce_hook_value(val: object) -> str | int | SparseArray[str] | None:
    """Narrow a dynamically looked-up hook attribute to its public union."""
    if isinstance(val, SparseArray):
        typed_array: SparseArray[str] = SparseArray()
        for idx, item in val.items():
            if isinstance(item, str):
                typed_array[idx] = item
        return typed_array
    if isinstance(val, (str, int)) or val is None:
        return val
    return str(val)


class HooksMixin(CmdMixin):
    """Mixin for manager scoped hooks in tmux.

    Requires tmux 3.1+. For older versions, use raw commands.
    """

    default_hook_scope: OptionScope | None
    hooks: Hooks

    def __init__(self, default_hook_scope: OptionScope | None) -> None:
        """When not a user (custom) hook, scope can be implied."""
        self.default_hook_scope = default_hook_scope
        self.hooks = Hooks()

    def run_hook(
        self,
        hook: str,
        global_: bool | None = None,
        scope: OptionScope | _DefaultOptionScope | None = DEFAULT_OPTION_SCOPE,
    ) -> Self:
        """Run a hook immediately. Useful for testing."""
        if scope is DEFAULT_OPTION_SCOPE:
            scope = self.default_hook_scope

        flags: list[str] = ["-R"]

        if global_ is not None and global_:
            flags.append("-g")

        if scope is not None and not isinstance(scope, _DefaultOptionScope):
            assert scope in HOOK_SCOPE_FLAG_MAP

            flags += (HOOK_SCOPE_FLAG_MAP[scope],)

        cmd = self.cmd(
            "set-hook",
            *flags,
            hook,
        )

        if cmd.stderr:
            handle_option_error(cmd.stderr[0])

        return self

    def set_hook(
        self,
        hook: str,
        value: int | str,
        unset: bool | None = None,
        run: bool | None = None,
        append: bool | None = None,
        g: bool | None = None,
        global_: bool | None = None,
        scope: OptionScope | _DefaultOptionScope | None = DEFAULT_OPTION_SCOPE,
    ) -> Self:
        """Set hook for tmux target.

        Wraps ``$ tmux set-hook <hook> <value>``.

        Parameters
        ----------
        hook : str
            hook to set, e.g. 'aggressive-resize'
        value : int | str
            hook command.

        Raises
        ------
        :exc:`exc.OptionError`, :exc:`exc.UnknownOption`,
        :exc:`exc.InvalidOption`, :exc:`exc.AmbiguousOption`
        """
        if scope is DEFAULT_OPTION_SCOPE:
            scope = self.default_hook_scope

        if g:
            warnings.warn(
                "g argument is deprecated in favor of global_",
                category=DeprecationWarning,
                stacklevel=2,
            )
            global_ = g

        flags: list[str] = []

        if unset is not None and unset:
            assert isinstance(unset, bool)
            flags.append("-u")

        if run is not None and run:
            assert isinstance(run, bool)
            flags.append("-R")

        if append is not None and append:
            assert isinstance(append, bool)
            flags.append("-a")

        if global_ is not None and global_:
            assert isinstance(global_, bool)
            flags.append("-g")

        if scope is not None and not isinstance(scope, _DefaultOptionScope):
            assert scope in HOOK_SCOPE_FLAG_MAP

            flags += (HOOK_SCOPE_FLAG_MAP[scope],)

        cmd = self.cmd(
            "set-hook",
            *flags,
            hook,
            value,
        )

        if cmd.stderr:
            handle_option_error(cmd.stderr[0])

        return self

    def unset_hook(
        self,
        hook: str,
        global_: bool | None = None,
        scope: OptionScope | _DefaultOptionScope | None = DEFAULT_OPTION_SCOPE,
    ) -> Self:
        """Unset hook for tmux target.

        Wraps ``$ tmux set-hook -u <hook>`` / ``$ tmux set-hook -U <hook>``

        Parameters
        ----------
        hook : str
            hook to unset, e.g. 'after-show-environment'

        Raises
        ------
        :exc:`exc.OptionError`, :exc:`exc.UnknownOption`,
        :exc:`exc.InvalidOption`, :exc:`exc.AmbiguousOption`
        """
        if scope is DEFAULT_OPTION_SCOPE:
            scope = self.default_hook_scope

        flags: list[str] = ["-u"]

        if global_ is not None and global_:
            assert isinstance(global_, bool)
            flags.append("-g")

        if scope is not None and not isinstance(scope, _DefaultOptionScope):
            assert scope in HOOK_SCOPE_FLAG_MAP

            flags += (HOOK_SCOPE_FLAG_MAP[scope],)

        cmd = self.cmd(
            "set-hook",
            *flags,
            hook,
        )

        if cmd.stderr:
            handle_option_error(cmd.stderr[0])

        return self

    @t.overload
    def show_hooks(
        self,
        global_: bool | None = ...,
        scope: OptionScope | _DefaultOptionScope | None = ...,
        *,
        format_string: None = ...,
    ) -> HookDict: ...

    @t.overload
    def show_hooks(
        self,
        global_: bool | None = ...,
        scope: OptionScope | _DefaultOptionScope | None = ...,
        *,
        format_string: str | Format,
    ) -> list[str]: ...

    def show_hooks(
        self,
        global_: bool | None = False,
        scope: OptionScope | _DefaultOptionScope | None = DEFAULT_OPTION_SCOPE,
        *,
        format_string: str | Format | None = None,
    ) -> HookDict | list[str]:
        """Return a dict of hooks for the target.

        Parameters
        ----------
        global_ : bool, optional
            Pass ``-g`` flag for global hooks, default False.
        scope : OptionScope | _DefaultOptionScope | None, optional
            Hook scope (Server/Session/Window/Pane), defaults to object's scope.
        format_string : str or Format, optional
            Template tmux expands once for each hook (``-F`` flag), with
            ``#{option_name}``, ``#{option_value}``, ``#{option_array_key}``
            and ``#{hook_fire_count}`` among its variables. The lines are
            returned as tmux printed them instead of a dict. Requires tmux
            3.8.

            .. versionadded:: 0.71

        Returns
        -------
        HookDict or list[str]
            Dictionary mapping hook names to their values, or the formatted
            lines when *format_string* is given.

        Raises
        ------
        :exc:`~libtmux.exc.VersionTooLow`
            *format_string* is given and the tmux server is older than 3.8.
        :exc:`~libtmux.exc.LibTmuxException`
            *format_string* is given and tmux cannot list the hooks.

        Examples
        --------
        >>> session.set_hook('session-renamed[0]', 'display-message "test"')
        Session($...)

        >>> hooks = session.show_hooks()
        >>> isinstance(hooks, dict)
        True

        >>> 'session-renamed[0]' in hooks
        True

        Choose the fields with a template on tmux 3.8 and later:

        >>> from libtmux.common import has_gte_version
        >>> if has_gte_version("3.8"):
        ...     lines = session.show_hooks(
        ...         format_string="#{option_name}[#{option_array_key}]"
        ...     )
        ...     assert "session-renamed[0]" in lines

        >>> session.unset_hook('session-renamed')
        Session($...)
        """
        if scope is DEFAULT_OPTION_SCOPE:
            scope = self.default_hook_scope

        flags: tuple[str, ...] = ()

        if global_:
            flags += ("-g",)

        if scope is not None and not isinstance(scope, _DefaultOptionScope):
            assert scope in HOOK_SCOPE_FLAG_MAP

            flags += (HOOK_SCOPE_FLAG_MAP[scope],)

        if format_string is not None:
            capabilities.require(self, "show-options-format")
            template = escape_trailing_separator(_format_text(format_string))
            proc = self.cmd("show-hooks", *flags, "-F", template)
            raise_if_stderr(proc, "show-hooks")
            return proc.stdout

        cmd = self.cmd("show-hooks", *flags)
        output = cmd.stdout
        hooks: HookDict = {}
        for item in output:
            # Split on first whitespace only to handle multi-word hook values
            parts = item.split(None, 1)
            if len(parts) == 2:
                key, val = parts
            elif len(parts) == 1:
                key, val = parts[0], None
            else:
                logger.warning(
                    "hook parse failed",
                    extra={"tmux_subcommand": "show-hooks"},
                )
                continue

            if isinstance(val, str) and val.isdigit():
                hooks[key] = int(val)
            elif isinstance(val, str):
                hooks[key] = val

        return hooks

    def _show_hook(
        self,
        hook: str,
        global_: bool = False,
        scope: OptionScope | _DefaultOptionScope | None = DEFAULT_OPTION_SCOPE,
    ) -> list[str] | None:
        """Return value for the hook.

        Parameters
        ----------
        hook : str

        Raises
        ------
        :exc:`exc.OptionError`, :exc:`exc.UnknownOption`,
        :exc:`exc.InvalidOption`, :exc:`exc.AmbiguousOption`
        """
        if scope is DEFAULT_OPTION_SCOPE:
            scope = self.default_hook_scope

        flags: tuple[str | int, ...] = ()

        if global_:
            flags += ("-g",)

        if scope is not None and not isinstance(scope, _DefaultOptionScope):
            assert scope in HOOK_SCOPE_FLAG_MAP

            flags += (HOOK_SCOPE_FLAG_MAP[scope],)

        flags += (hook,)

        cmd = self.cmd("show-hooks", *flags)

        if cmd.stderr:
            handle_option_error(cmd.stderr[0])

        return cmd.stdout

    def show_hook(
        self,
        hook: str,
        global_: bool = False,
        scope: OptionScope | _DefaultOptionScope | None = DEFAULT_OPTION_SCOPE,
    ) -> str | int | SparseArray[str] | None:
        """Return value for a hook.

        For array hooks (e.g., ``session-renamed``), returns a
        :class:`~libtmux._internal.sparse_array.SparseArray` with hook values
        at their original indices. Use ``.keys()`` for indices and ``.values()``
        for values.

        Parameters
        ----------
        hook : str
            Hook name to query

        Returns
        -------
        str | int | SparseArray[str] | None
            Hook value. For array hooks, returns SparseArray.

        Raises
        ------
        :exc:`exc.OptionError`, :exc:`exc.UnknownOption`,
        :exc:`exc.InvalidOption`, :exc:`exc.AmbiguousOption`

        Examples
        --------
        >>> session.set_hook('session-renamed[0]', 'display-message "test"')
        Session($...)

        >>> hooks = session.show_hook('session-renamed')
        >>> isinstance(hooks, SparseArray)
        True

        >>> sorted(hooks.keys())
        [0]

        >>> session.unset_hook('session-renamed')
        Session($...)
        """
        hooks_output = self._show_hook(
            hook=hook,
            global_=global_,
            scope=scope,
        )
        if hooks_output is None:
            return None
        hooks = Hooks.from_stdout(hooks_output)

        # Check if this is an indexed query (e.g., "session-renamed[0]")
        # For indexed queries, return the specific value like _show_option does
        hook_attr = hook.lstrip("%").replace("-", "_")
        index_match = re.search(r"\[(\d+)\]$", hook_attr)
        if index_match:
            # Strip the index for attribute lookup
            base_hook_attr = re.sub(r"\[\d+\]$", "", hook_attr)
            hook_val: object = getattr(hooks, base_hook_attr, None)
            if isinstance(hook_val, SparseArray):
                return _coerce_hook_value(hook_val.get(int(index_match.group(1))))
            return _coerce_hook_value(hook_val)

        return _coerce_hook_value(getattr(hooks, hook_attr, None))

    def set_hooks(
        self,
        hook: str,
        values: HookValues,
        *,
        clear_existing: bool = False,
        global_: bool | None = None,
        scope: OptionScope | _DefaultOptionScope | None = DEFAULT_OPTION_SCOPE,
    ) -> Self:
        """Set multiple indexed hooks at once.

        Parameters
        ----------
        hook : str
            Hook name, e.g. 'session-renamed'
        values : HookValues
            Values to set. Can be:
            - dict[int, str]: {0: 'cmd1', 1: 'cmd2'} - explicit indices
            - SparseArray[str]: preserves indices from another hook
            - list[str]: ['cmd1', 'cmd2'] - sequential indices starting at 0
        clear_existing : bool
            If True, unset all existing hook values first
        global_ : bool | None
            Use global hooks
        scope : OptionScope | None
            Scope for the hook

        Returns
        -------
        Self
            Returns self for method chaining.

        Examples
        --------
        Set hooks with explicit indices:

        >>> session.set_hooks('session-renamed', {
        ...     0: 'display-message "hook 0"',
        ...     1: 'display-message "hook 1"',
        ... })
        Session($...)

        >>> hooks = session.show_hook('session-renamed')
        >>> sorted(hooks.keys())
        [0, 1]

        >>> session.unset_hook('session-renamed')
        Session($...)

        Set hooks from a list (sequential indices):

        >>> session.set_hooks('after-new-window', [
        ...     'select-pane -t 0',
        ...     'send-keys "clear" Enter',
        ... ])
        Session($...)

        >>> hooks = session.show_hook('after-new-window')
        >>> sorted(hooks.keys())
        [0, 1]

        Replace all existing hooks with ``clear_existing=True``:

        >>> session.set_hooks(
        ...     'session-renamed',
        ...     {0: 'display-message "new"'},
        ...     clear_existing=True,
        ... )
        Session($...)

        >>> hooks = session.show_hook('session-renamed')
        >>> sorted(hooks.keys())
        [0]

        >>> session.unset_hook('session-renamed')
        Session($...)

        >>> session.unset_hook('after-new-window')
        Session($...)
        """
        if clear_existing:
            self.unset_hook(hook, global_=global_, scope=scope)

        # Convert list to dict with sequential indices
        if isinstance(values, list):
            values = dict(enumerate(values))

        for index, value in values.items():
            self.set_hook(
                f"{hook}[{index}]",
                value,
                global_=global_,
                scope=scope,
            )

        return self

    def _hook_scope_flags(
        self,
        global_: bool | None,
        scope: OptionScope | _DefaultOptionScope | None,
    ) -> tuple[str, ...]:
        """Return the ``-g`` and scope flags for a hook command."""
        if scope is DEFAULT_OPTION_SCOPE:
            scope = self.default_hook_scope
        flags: tuple[str, ...] = ("-g",) if global_ else ()
        if scope is not None and not isinstance(scope, _DefaultOptionScope):
            flag = HOOK_SCOPE_FLAG_MAP[scope]
            if flag and flag not in flags:
                flags += (flag,)
        return flags

    def _format_monitor_what(self) -> str:
        """Return what a format monitor set on this object samples by default."""
        return ""

    def set_format_monitor(
        self,
        name: str,
        format_string: str | Format,
        command: str | None = None,
        *,
        what: str | None = None,
        when_true: bool = False,
        global_: bool | None = None,
        scope: OptionScope | _DefaultOptionScope | None = DEFAULT_OPTION_SCOPE,
    ) -> Self:
        """Set a format monitor: tmux samples a format and reports its changes.

        tmux expands *format_string* once a second. When the value differs
        from the previous sample, it runs the hook *name* and fires the event
        *name*, which :meth:`Server.wait_for_event() <libtmux.Server.wait_for_event>`
        can wait for. The first sample only records the value. A change that
        reverts between two samples is not seen.

        Wraps ``$ tmux set-hook -B <name>:<what>:<format> [command]``.

        Parameters
        ----------
        name : str
            Name of the monitor, beginning with ``@`` and holding no ``:``.
            Setting a name again replaces its monitor.
        format_string : str or Format
            Format tmux samples, such as ``"#{pane_in_mode}"``.
        command : str, optional
            tmux command the monitor runs on a change, stored as the hook
            *name*. A command that expands formats, such as
            ``display-message``, reads the new and previous value as
            ``#{hook_value}`` and ``#{hook_last}``. Without a command the
            hook already stored under *name* is kept, and with none stored
            the monitor only fires the event.
        what : str, optional
            What the format is sampled for: ``""`` for the session, a pane ID
            such as ``"%1"``, ``"%*"`` for every pane in the session, a
            window ID such as ``"@1"``, or ``"@*"`` for every window in the
            session. Defaults to this pane on a :class:`~libtmux.Pane`, this
            window on a :class:`~libtmux.Window`, and the session otherwise.
        when_true : bool
            Report a change only when the new value is true, that is neither
            empty nor ``0`` (``-T`` flag).
        global_ : bool, optional
            Store the monitor with the global hooks (``-g`` flag), as a
            :class:`~libtmux.Server` does by default. A global monitor
            samples the server's first session.
        scope : OptionScope, optional
            Where the monitor is stored. Defaults to the object's hook scope.
            A monitor is listed and removed in the scope that holds it.

        Raises
        ------
        :exc:`~libtmux.exc.VersionTooLow`
            The tmux server is older than 3.8. Nothing is set.
        ValueError
            *name* or *what* is not in the form above.
        :exc:`~libtmux.exc.LibTmuxException`
            tmux rejects the monitor.

        Examples
        --------
        >>> from libtmux.common import has_gte_version
        >>> if has_gte_version("3.8"):
        ...     _ = pane.set_format_monitor(
        ...         "@in-mode",
        ...         "#{pane_in_mode}",
        ...         "display-message 'mode: #{hook_value}'",
        ...     )
        ...     monitor = pane.show_format_monitors()[0]
        ...     assert monitor.name == "@in-mode"
        ...     assert monitor.what == pane.pane_id
        ...     assert monitor.format_string == "#{pane_in_mode}"
        ...     _ = pane.unset_hook("@in-mode")

        .. versionadded:: 0.71
        """
        if what is None:
            what = self._format_monitor_what()
        if not name.startswith("@") or ":" in name:
            msg = "a format monitor name begins with @ and holds no colon"
            raise ValueError(msg)
        if _MONITOR_WHAT.fullmatch(what) is None:
            msg = 'what must be "", a pane ID, "%*", a window ID or "@*"'
            raise ValueError(msg)
        capabilities.require(self, "format-monitor")

        flags = self._hook_scope_flags(global_, scope)
        if when_true:
            flags += ("-T",)
        spec = f"{name}:{what}:{_format_text(format_string)}"
        flags += ("-B", escape_trailing_separator(spec))
        if command is not None:
            flags += (escape_trailing_separator(command),)

        raise_if_stderr(self.cmd("set-hook", *flags), "set-hook")
        return self

    def unset_format_monitor(
        self,
        name: str,
        *,
        global_: bool | None = None,
        scope: OptionScope | _DefaultOptionScope | None = DEFAULT_OPTION_SCOPE,
    ) -> Self:
        """Remove a format monitor, so tmux stops sampling its format.

        tmux keeps the ``@`` option of that name, which holds the hook
        command, and a later :meth:`set_format_monitor` without a command
        runs it again. :meth:`unset_hook` removes the option and the monitor
        together. Removing a monitor that is not set does nothing.

        Wraps ``$ tmux set-hook -u -B <name>``.

        Parameters
        ----------
        name : str
            Name the monitor was set with.
        global_ : bool, optional
            Remove it from the global hooks (``-g`` flag).
        scope : OptionScope, optional
            Scope the monitor was set in. Defaults to the object's hook scope.

        Raises
        ------
        :exc:`~libtmux.exc.VersionTooLow`
            The tmux server is older than 3.8. Nothing is removed.
        :exc:`~libtmux.exc.LibTmuxException`
            tmux rejects the removal.

        Examples
        --------
        >>> from libtmux.common import has_gte_version
        >>> if has_gte_version("3.8"):
        ...     _ = window.set_format_monitor("@zoomed", "#{window_zoomed_flag}")
        ...     _ = window.unset_format_monitor("@zoomed")
        ...     assert window.show_format_monitors() == []

        .. versionadded:: 0.71
        """
        capabilities.require(self, "format-monitor")
        flags = self._hook_scope_flags(global_, scope)
        proc = self.cmd("set-hook", *flags, "-u", "-B", escape_trailing_separator(name))
        raise_if_stderr(proc, "set-hook")
        return self

    @t.overload
    def show_format_monitors(
        self,
        *,
        format_string: None = ...,
        global_: bool | None = ...,
        scope: OptionScope | _DefaultOptionScope | None = ...,
    ) -> list[FormatMonitor]: ...

    @t.overload
    def show_format_monitors(
        self,
        *,
        format_string: str | Format,
        global_: bool | None = ...,
        scope: OptionScope | _DefaultOptionScope | None = ...,
    ) -> list[str]: ...

    def show_format_monitors(
        self,
        *,
        format_string: str | Format | None = None,
        global_: bool | None = None,
        scope: OptionScope | _DefaultOptionScope | None = DEFAULT_OPTION_SCOPE,
    ) -> list[FormatMonitor] | list[str]:
        """Return the format monitors set in one scope.

        Only the monitors stored in the listed scope are returned: a pane does
        not list its window's or session's monitors.

        Wraps ``$ tmux show-hooks -B``.

        Parameters
        ----------
        format_string : str or Format, optional
            Template tmux expands once for each monitor (``-F`` flag), with
            ``#{option_name}``, ``#{hook_monitor_target}``,
            ``#{hook_monitor_format}``, ``#{hook_fire_count}`` and
            ``#{hook_fire_time}`` among its variables. The lines are returned
            as tmux printed them.
        global_ : bool, optional
            List the global hooks' monitors (``-g`` flag).
        scope : OptionScope, optional
            Scope to list. Defaults to the object's hook scope.

        Returns
        -------
        list[FormatMonitor] or list[str]
            The monitors in name order, or the formatted lines when
            *format_string* is given.

        Raises
        ------
        :exc:`~libtmux.exc.VersionTooLow`
            The tmux server is older than 3.8.
        :exc:`~libtmux.exc.LibTmuxException`
            tmux cannot list the scope, as when its pane is gone.

        Examples
        --------
        >>> from libtmux.common import has_gte_version
        >>> if has_gte_version("3.8"):
        ...     _ = session.set_format_monitor("@windows", "#{session_windows}")
        ...     assert session.show_format_monitors() == [
        ...         FormatMonitor("@windows", "", "#{session_windows}", 0)
        ...     ]
        ...     assert session.show_format_monitors(
        ...         format_string="#{option_name} fired #{hook_fire_count}"
        ...     ) == ["@windows fired 0"]
        ...     _ = session.unset_hook("@windows")

        .. versionadded:: 0.71
        """
        capabilities.require(self, "format-monitor")
        template = (
            FORMAT_SEPARATOR.join(f"#{{{field}}}" for field in _MONITOR_FIELDS)
            if format_string is None
            else _format_text(format_string)
        )
        flags = self._hook_scope_flags(global_, scope)
        proc = self.cmd(
            "show-hooks", *flags, "-B", "-F", escape_trailing_separator(template)
        )
        raise_if_stderr(proc, "show-hooks")
        if format_string is not None:
            return proc.stdout

        monitors: list[FormatMonitor] = []
        for line in proc.stdout:
            # The format comes last: it is the one field that can hold anything.
            fields = line.split(FORMAT_SEPARATOR, len(_MONITOR_FIELDS) - 1)
            if len(fields) == len(_MONITOR_FIELDS) and fields[2].isdecimal():
                name, what, fire_count, monitored = fields
                monitors.append(FormatMonitor(name, what, monitored, int(fire_count)))
        return monitors

    def _event_target(self) -> str | None:
        """Return the ID of the object an event is fired on, or None for no target."""
        return None

    def fire_event(self, name: str) -> Self:
        """Fire a user event, which tmux delivers at once.

        tmux runs the hook *name*, when one is set, and wakes each
        :meth:`Server.wait_for_event() <libtmux.Server.wait_for_event>` call
        waiting for *name*. An event nobody is waiting for is not kept.

        The event carries the object it was fired on as ``pane``, ``window``
        and ``session``: a pane reports itself with its window and session,
        a window reports its active pane, and a session its current window
        and that window's active pane. A :class:`~libtmux.Server` names no
        object, so tmux fires for its current session instead: the session
        of the pane this process runs in, or else the most recently active
        one. On a server with no session the event carries no object.

        Wraps ``$ tmux set-hook -E <name>``. On a pane, window or session,
        ``has-session`` runs first in the same tmux command, because
        ``set-hook -E`` accepts a target that is gone and then fires for
        another session.

        Parameters
        ----------
        name : str
            Event name, beginning with ``@``. It is used as typed: tmux does
            not expand it as a format.

        Raises
        ------
        :exc:`~libtmux.exc.VersionTooLow`
            The tmux server is older than 3.8. Nothing is fired.
        :exc:`~libtmux.exc.TmuxObjectDoesNotExist`
            The pane, window or session no longer exists. Nothing is fired.
        :exc:`~libtmux.exc.LibTmuxException`
            tmux rejects the event, as it does a name without ``@``.

        Examples
        --------
        >>> from libtmux.common import has_gte_version
        >>> if has_gte_version("3.8"):
        ...     _ = session.set_hook("@deployed", "set-option @last-deploy done")
        ...     _ = pane.fire_event("@deployed")
        ...     assert session.show_option("@last-deploy") == "done"

        .. versionadded:: 0.71
        """
        capabilities.require(self, "native-events")
        event = escape_trailing_separator(_literal(name))
        target = self._event_target()
        if target is None:
            proc = self.cmd("set-hook", "-E", event)
        else:
            # set-hook accepts a target that is gone. has-session fails on
            # one, and tmux then drops the rest of the sequence.
            proc = self.cmd(
                "has-session", ";", "set-hook", "-t", target, "-E", event, target=target
            )
        raise_if_stderr(proc, "set-hook")
        return self
