"""Tools for reading tmux data into Python objects."""

from __future__ import annotations

import dataclasses
import enum
import functools
import logging
import time
import typing as t
from collections.abc import Iterable, Sequence

from libtmux import exc
from libtmux._compat import _UNSET, LooseVersion, _UnsetType
from libtmux.common import (
    _resolve_timeout,
    _tmux_version_key,
    _TmuxTextArg,
    escape_trailing_separator,
    get_version,
    raise_if_stderr,
    tmux_cmd,
)
from libtmux.formats import FORMAT_SEPARATOR, Format

if t.TYPE_CHECKING:
    ListCmd = t.Literal[
        "list-sessions",
        "list-windows",
        "list-panes",
        "list-clients",
    ]
    _FramedListCmd = ListCmd | t.Literal["list-buffers"]
    ListExtraArgs = Iterable[str] | None

    from libtmux.server import Server

logger = logging.getLogger(__name__)

OutputRaw = dict[str, t.Any]
OutputsRaw = list[OutputRaw]


SCOPES_BY_LIST_CMD: dict[str, frozenset[str]] = {
    "list-sessions": frozenset({"universal", "session", "window", "pane"}),
    "list-windows": frozenset({"universal", "session", "window", "pane"}),
    "list-panes": frozenset({"universal", "session", "window", "pane"}),
    "list-clients": frozenset({"universal", "session", "window", "pane", "client"}),
}
"""Format-token scopes a given tmux ``list-*`` subcommand can resolve.

A token whose scope is in the set is safe to include in that subcommand's
``-F`` template. A token whose scope is *outside* the set may be unavailable
for that command, so libtmux leaves it out.

The relationship is asymmetric: when tmux lists a parent object, it can also
report fields for that parent's active child. A session row can include its
current window and active pane fields, and a client row can include the
attached session, current window, and active pane. ``client`` scope is the
exception in the other direction: it appears only in ``list-clients`` because
session/window/pane listings do not have a client attachment to report.
"""


FIELD_VERSION: dict[str, str] = {
    # tmux 3.7 additions (verified against format.c / tmux.1 at the 3.7 tag).
    "bracket_paste_flag": "3.7",
    "pane_flags": "3.7",
    "pane_floating_flag": "3.7",
    "pane_pb_progress": "3.7",
    "pane_pb_state": "3.7",
    "pane_pipe_pid": "3.7",
    "pane_x": "3.7",
    "pane_y": "3.7",
    "pane_z": "3.7",
    "pane_zoomed_flag": "3.7",
    "synchronized_output_flag": "3.7",
}
"""Minimum tmux version that registers each format token.

Field names absent from this dict default to ``"3.3a"`` (always-safe within
the supported tmux range). Entries here represent tokens added after 3.3a
that need explicit gating to keep the ``-F`` template compatible with older
tmux versions.
"""


# Field-name prefixes that map to a single format-token scope. Resolved by
# :func:`_token_scope`. Order matters: longer prefixes win (e.g.
# ``copy_cursor_`` is a runtime token, not a generic ``copy_`` one).
_SCOPE_PREFIXES: tuple[tuple[str, str], ...] = (
    ("copy_cursor_", "event"),
    ("pane_", "pane"),
    ("window_", "window"),
    ("session_", "session"),
    ("client_", "client"),
    ("buffer_", "buffer"),
    ("mouse_", "event"),
    ("cursor_", "event"),
    ("selection_", "event"),
    ("scroll_", "event"),
    ("popup_", "event"),
)

# Per-token scope overrides for fields whose name doesn't follow the prefix
# convention. Verified against the corresponding ``format_cb_*`` in tmux's
# ``format.c`` (which context the callback dereferences — wp, wl, s, or c).
# Entries are added by the scope-gate fix commits as misclassifications are
# discovered.
_SCOPE_OVERRIDES: dict[str, str] = {
    "cursor_x": "pane",  # ft->wp->base.cx
    "cursor_y": "pane",  # ft->wp->base.cy
    "cursor_flag": "pane",  # ft->wp->base.mode
    "cursor_character": "pane",  # ft->wp
    "mouse_all_flag": "pane",  # ft->wp->base.mode MODE_MOUSE_ALL
    "mouse_any_flag": "pane",  # ft->wp->base.mode ALL_MOUSE_MODES
    "mouse_button_flag": "pane",  # ft->wp->base.mode MODE_MOUSE_BUTTON
    "mouse_sgr_flag": "pane",  # ft->wp->base.mode MODE_MOUSE_SGR
    "mouse_standard_flag": "pane",  # ft->wp->base.mode MODE_MOUSE_STANDARD
    "scroll_region_lower": "pane",  # ft->wp->base.rlower
    "scroll_region_upper": "pane",  # ft->wp->base.rupper
    "alternate_saved_x": "pane",  # ft->wp->base.saved_cx
    "alternate_saved_y": "pane",  # ft->wp->base.saved_cy
    "history_bytes": "pane",  # ft->wp
    "history_limit": "pane",  # ft->wp->base.grid->hlimit
    "history_size": "pane",  # ft->wp->base.grid->hsize
    "insert_flag": "pane",  # ft->wp->base.mode MODE_INSERT
    "keypad_cursor_flag": "pane",  # ft->wp->base.mode MODE_KCURSOR
    "keypad_flag": "pane",  # ft->wp->base.mode MODE_KKEYPAD
    "origin_flag": "pane",  # ft->wp->base.mode MODE_ORIGIN
    "wrap_flag": "pane",  # ft->wp->base.mode MODE_WRAP
    "active_window_index": "session",  # ft->s->curw->idx
    "last_window_index": "session",  # ft->s
    # tmux 3.7 pane-scope tokens that don't carry the pane_ prefix.
    "bracket_paste_flag": "pane",  # ft->wp->screen->mode MODE_BRACKETPASTE
    "synchronized_output_flag": "pane",  # ft->wp->base.mode MODE_SYNC
}


# Standalone tokens registered in tmux's ``format.c`` static table (the
# default tree of ``format_cb_*`` callbacks). They resolve in every
# ``list-*`` subcommand because their callbacks read process- or server-
# global state rather than dereferencing ``ft->c``, ``ft->s``, ``ft->wl``,
# or ``ft->wp``. Pane- and session-scoped standalones are routed via
# :data:`_SCOPE_OVERRIDES`; context-only tokens (registered outside
# ``format.c`` for a specific subcommand or mode) are routed via
# :data:`_CONTEXT_ONLY_TOKENS`.
_UNIVERSAL_TOKENS: frozenset[str] = frozenset(
    {
        "config_files",
        "host",
        "host_short",
        "line",
        "next_session_id",
        "pid",
        "socket_path",
        "start_time",
        "uid",
        "user",
        "version",
    }
)

# Tokens declared on :class:`Obj` whose callbacks are registered *outside*
# ``format.c``'s static table — i.e. they only resolve in a specific
# command context, not via ``format_defaults`` for any ``list-*``
# subcommand:
#
# - ``command_list_alias`` / ``command_list_name`` / ``command_list_usage``
#   → ``cmd-list-commands.c`` (the ``list-commands`` subcommand only).
# - ``search_match`` → ``window-copy.c`` (copy-mode pane formats only).
# - ``current_file`` → ``cfg.c`` (config parse context only).
#
# Emitting these in a ``list-sessions/windows/panes/clients/buffers`` ``-F``
# template is harmless (tmux renders unknown tokens to empty), but it
# misleads readers of the ``-F`` string about what the format engine will
# resolve in that scope. Routed to the ``"context"`` scope, which is
# explicitly excluded from every :data:`SCOPES_BY_LIST_CMD` entry.
_CONTEXT_ONLY_TOKENS: frozenset[str] = frozenset(
    {
        "command_list_alias",
        "command_list_name",
        "command_list_usage",
        "current_file",
        "search_match",
    }
)


def _token_scope(field_name: str) -> str:
    """Resolve a format token's scope from its name.

    Returns ``"universal"`` for cross-scope tokens (e.g. ``version``,
    ``socket_path``, ``host``). Returns ``"event"`` for runtime-only tokens
    that never appear in a ``list-*`` output (mouse, cursor, selection,
    popup). Returns ``"context"`` for tokens registered outside
    ``format.c``'s static table (only resolve in a specific command or
    mode context). Returns ``"pane"`` / ``"window"`` / ``"session"`` /
    ``"client"`` / ``"buffer"`` for scope-prefixed tokens.

    Fields that don't match any prefix, override, or known-token table
    fall back to ``"unknown"``. ``"unknown"`` is intentionally absent from
    every :data:`SCOPES_BY_LIST_CMD` entry, so an unclassified field is
    excluded from every ``list-*`` ``-F`` template — preventing a future
    untracked field from being silently emitted under a list command
    where it might crash older tmux. Add such a field to
    :data:`_SCOPE_OVERRIDES` (or the appropriate prefix / known-token
    table) to admit it.

    Examples
    --------
    >>> from libtmux.neo import _token_scope
    >>> _token_scope("pane_id")
    'pane'
    >>> _token_scope("window_zoomed_flag")
    'window'
    >>> _token_scope("client_name")
    'client'
    >>> _token_scope("version")
    'universal'
    >>> _token_scope("mouse_x")
    'event'

    Tokens whose name doesn't carry a scope prefix can still be scope-gated
    via :data:`_SCOPE_OVERRIDES` (verified against tmux's ``format_cb_*``).
    The override also corrects prefix-misclassified tokens — e.g.
    ``mouse_all_flag`` is a per-pane mode bit, not a runtime mouse event:

    >>> _token_scope("mouse_all_flag")
    'pane'
    >>> _token_scope("active_window_index")
    'session'

    Context-only tokens (registered outside ``format.c``'s static table)
    route to the ``"context"`` scope and are excluded from every
    ``list-*`` ``-F`` template:

    >>> _token_scope("command_list_alias")
    'context'
    >>> _token_scope("search_match")
    'context'

    Unclassified tokens fall back to ``"unknown"``, also excluded from
    every list command:

    >>> _token_scope("libtmux_test_nonexistent_token")
    'unknown'

    Notes
    -----
    Fields whose name doesn't carry one of the scope prefixes in
    :data:`_SCOPE_PREFIXES` (for example, ``bracket_paste_flag`` and
    ``synchronized_output_flag``, which are pane-scope but don't start
    with ``pane_``) MUST be classified via :data:`_SCOPE_OVERRIDES` —
    otherwise the fail-closed default returns ``"unknown"`` and
    excludes them from every ``list-*`` ``-F`` template. The drift
    catcher ``test_every_obj_field_classifies_to_known_scope`` enforces
    this on the base :class:`Obj`; subclasses that add custom fields
    must classify them via the same tables.
    """
    override = _SCOPE_OVERRIDES.get(field_name)
    if override is not None:
        return override
    for prefix, scope in _SCOPE_PREFIXES:
        if field_name.startswith(prefix):
            return scope
    if field_name in _CONTEXT_ONLY_TOKENS:
        return "context"
    if field_name in _UNIVERSAL_TOKENS:
        return "universal"
    return "unknown"


def _normalize_tmux_version(version: str) -> LooseVersion:
    """Convert a tmux version string into a comparable :class:`LooseVersion`.

    tmux master is reported as ``"master"`` (or e.g. ``"3.6a-master"``);
    treat it as larger than any tagged release.

    Examples
    --------
    >>> from libtmux.neo import _normalize_tmux_version
    >>> _normalize_tmux_version("3.6a") < _normalize_tmux_version("master")
    True
    >>> _normalize_tmux_version("3.3a") < _normalize_tmux_version("3.6a")
    True
    """
    if "master" in version.lower():
        return LooseVersion("99.0")
    return LooseVersion(version)


@dataclasses.dataclass()
class Obj:
    """Dataclass of generic tmux object.

    Every field but ``server`` is a tmux format token, and tmux reports each
    one as a string. A field is ``None`` when its token was left out of the
    query or expanded to empty: tokens outside the listing's scope (see
    :data:`SCOPES_BY_LIST_CMD`) and tokens the running tmux is too old to
    register (see :data:`FIELD_VERSION`) are never requested, and copy-mode
    and command-context tokens only resolve at event time.

    Attributes
    ----------
    server : Server
        Server the object was queried from, and the connection every refresh
        re-runs its ``list-*`` command over.
    active_window_index : str | None
        Index of the session's active window.
    alternate_saved_x : str | None
        Saved cursor X position for the pane's alternate screen.
    alternate_saved_y : str | None
        Saved cursor Y position for the pane's alternate screen.
    bracket_paste_flag : str | None
        ``"1"`` when the pane's terminal has bracketed paste mode enabled.
    buffer_name : str | None
        Name of the buffer.
    buffer_sample : str | None
        Sample taken from the start of the buffer's contents.
    buffer_size : str | None
        Size of the buffer, in bytes.
    client_activity : str | None
        Time the client last had activity.
    client_cell_height : str | None
        Height of one of the client's terminal cells, in pixels.
    client_cell_width : str | None
        Width of one of the client's terminal cells, in pixels.
    client_control_mode : str | None
        ``"1"`` when the client is running in control mode.
    client_created : str | None
        Time the client was created.
    client_discarded : str | None
        Bytes discarded because the client fell behind.
    client_flags : str | None
        List of the client's flags.
    client_height : str | None
        Height of the client, in cells.
    client_key_table : str | None
        Name of the key table the client is currently using.
    client_last_session : str | None
        Name of the session the client was attached to before its current one.
    client_mode_format : str | None
        Default format string tmux's client mode (``choose-client``) renders
        each client row with.
    client_name : str | None
        Name of the client.
    client_pid : str | None
        PID of the client process.
    client_prefix : str | None
        ``"1"`` while the prefix key has been pressed.
    client_readonly : str | None
        ``"1"`` when the client is attached read-only.
    client_session : str | None
        Name of the session the client is attached to.
    client_termfeatures : str | None
        Terminal features tmux detected for the client, if any.
    client_termname : str | None
        Terminal name of the client.
    client_termtype : str | None
        Terminal type of the client, if available.
    client_tty : str | None
        Path to the client's pseudo terminal.
    client_uid : str | None
        UID of the client process.
    client_user : str | None
        User the client process runs as.
    client_utf8 : str | None
        ``"1"`` when the client supports UTF-8.
    client_width : str | None
        Width of the client, in cells.
    client_written : str | None
        Bytes written to the client.
    command_list_alias : str | None
        Command alias, when listing commands.
    command_list_name : str | None
        Command name, when listing commands.
    command_list_usage : str | None
        Command usage string, when listing commands.
    config_files : str | None
        List of the configuration files tmux loaded.
    copy_cursor_line : str | None
        Text of the line the cursor sits on in copy mode.
    copy_cursor_word : str | None
        Word under the cursor in copy mode.
    copy_cursor_x : str | None
        Cursor X position in copy mode.
    copy_cursor_y : str | None
        Cursor Y position in copy mode.
    current_file : str | None
        Configuration file currently being parsed.
    cursor_character : str | None
        Character at the pane's cursor position.
    cursor_flag : str | None
        ``"1"`` when the pane's cursor is visible.
    cursor_x : str | None
        Cursor X position in the pane.
    cursor_y : str | None
        Cursor Y position in the pane.
    history_bytes : str | None
        Bytes held in the pane's scrollback history.
    history_limit : str | None
        Maximum number of scrollback lines the pane keeps.
    history_size : str | None
        Lines currently held in the pane's scrollback history.
    insert_flag : str | None
        ``"1"`` when the pane's terminal is in insert mode.
    keypad_cursor_flag : str | None
        ``"1"`` when the pane's terminal is in application cursor key mode.
    keypad_flag : str | None
        ``"1"`` when the pane's terminal is in application keypad mode.
    last_window_index : str | None
        Index of the last window in the session.
    line : str | None
        Row number tmux assigns to the entry in the listing.
    mouse_all_flag : str | None
        ``"1"`` when the pane's terminal has all-motion mouse reporting
        enabled.
    mouse_any_flag : str | None
        ``"1"`` when the pane's terminal has any mouse reporting mode enabled.
    mouse_button_flag : str | None
        ``"1"`` when the pane's terminal has button-event mouse reporting
        enabled.
    mouse_sgr_flag : str | None
        ``"1"`` when the pane's terminal reports mouse events in SGR form.
    mouse_standard_flag : str | None
        ``"1"`` when the pane's terminal has standard mouse reporting enabled.
    next_session_id : str | None
        Session ID tmux will give the next new session.
    origin_flag : str | None
        ``"1"`` when the pane's terminal is in origin mode.
    pane_active : str | None
        ``"1"`` when this is the active pane of its window.
    pane_at_bottom : str | None
        ``"1"`` when the pane touches the bottom of the window.
    pane_at_left : str | None
        ``"1"`` when the pane touches the left of the window.
    pane_at_right : str | None
        ``"1"`` when the pane touches the right of the window.
    pane_at_top : str | None
        ``"1"`` when the pane touches the top of the window.
    pane_bg : str | None
        Pane background colour.
    pane_bottom : str | None
        Bottom edge of the pane, as a window row.
    pane_current_command : str | None
        Command running in the pane, if available.
    pane_current_path : str | None
        Working directory of the pane, if available.
    pane_dead : str | None
        ``"1"`` when the pane's process has exited and the pane is dead.
    pane_dead_signal : str | None
        Signal that killed the process in a dead pane.
    pane_dead_status : str | None
        Exit status of the process in a dead pane.
    pane_dead_time : str | None
        Time the process in a dead pane exited.
    pane_fg : str | None
        Pane foreground colour.
    pane_flags : str | None
        Pane flags: ``*`` for the active pane, ``-`` for the last used, ``Z``
        for zoomed, ``F`` for floating.
    pane_floating_flag : str | None
        ``"1"`` when the pane is floating.
    pane_format : str | None
        ``"1"`` when the format is being evaluated for a pane.
    pane_height : str | None
        Height of the pane, in cells.
    pane_id : str | None
        Unique pane ID, e.g. ``"%3"`` (the ``#D`` alias).
    pane_in_mode : str | None
        Number of modes the pane is in.
    pane_index : str | None
        Index of the pane within its window (the ``#P`` alias).
    pane_input_off : str | None
        ``"1"`` when input to the pane is disabled.
    pane_last : str | None
        ``"1"`` when this is the window's last used pane.
    pane_left : str | None
        Left edge of the pane, as a window column.
    pane_marked : str | None
        ``"1"`` when this pane is the marked pane.
    pane_marked_set : str | None
        ``"1"`` when a marked pane is set on the server.
    pane_mode : str | None
        Name of the mode the pane is in, if any.
    pane_path : str | None
        Path of the pane; the application running in it can set this.
    pane_pb_progress : str | None
        Progress percentage of the pane's progress bar; the application running
        in it can set this.
    pane_pb_state : str | None
        Pane progress bar state, one of ``hidden``, ``normal``, ``error``,
        ``indeterminate``, or ``paused``; the application running in the pane
        can set this.
    pane_pid : str | None
        PID of the first process started in the pane.
    pane_pipe : str | None
        ``"1"`` while the pane's output is being piped.
    pane_pipe_pid : str | None
        PID of the pipe process, if any.
    pane_right : str | None
        Right edge of the pane, as a window column.
    pane_search_string : str | None
        Last search string used in the pane's copy mode.
    pane_start_command : str | None
        Command the pane was started with.
    pane_start_path : str | None
        Working directory the pane was started in.
    pane_synchronized : str | None
        ``"1"`` when the pane has ``synchronize-panes`` in effect.
    pane_tabs : str | None
        Tab stop positions in the pane.
    pane_title : str | None
        Title of the pane; the application running in it can set this (the
        ``#T`` alias).
    pane_top : str | None
        Top edge of the pane, as a window row.
    pane_tty : str | None
        Path to the pane's pseudo terminal.
    pane_width : str | None
        Width of the pane, in cells.
    pane_x : str | None
        X position of the pane.
    pane_y : str | None
        Y position of the pane.
    pane_z : str | None
        Z position of the pane.
    pane_zoomed_flag : str | None
        ``"1"`` when the pane is zoomed.
    pid : str | None
        PID of the tmux server process.
    scroll_position : str | None
        Scroll position in copy mode.
    scroll_region_lower : str | None
        Bottom line of the pane's scroll region.
    scroll_region_upper : str | None
        Top line of the pane's scroll region.
    search_match : str | None
        Search match in the pane's copy mode, if any.
    selection_end_x : str | None
        X position of the end of the copy-mode selection.
    selection_end_y : str | None
        Y position of the end of the copy-mode selection.
    selection_start_x : str | None
        X position of the start of the copy-mode selection.
    selection_start_y : str | None
        Y position of the start of the copy-mode selection.
    session_activity : str | None
        Time of the session's last activity.
    session_alerts : str | None
        List of indexes of the session's windows with alerts.
    session_attached : str | None
        Number of clients attached to the session.
    session_attached_list : str | None
        List of the clients attached to the session.
    session_created : str | None
        Time the session was created.
    session_format : str | None
        ``"1"`` when the format is being evaluated for a session.
    session_group : str | None
        Name of the session group the session belongs to.
    session_group_attached : str | None
        Number of clients attached to sessions in the session group.
    session_group_attached_list : str | None
        List of the clients attached to sessions in the session group.
    session_group_list : str | None
        List of the sessions in the session group.
    session_group_many_attached : str | None
        ``"1"`` when more than one client is attached to sessions in the
        session group.
    session_group_size : str | None
        Number of sessions in the session group.
    session_grouped : str | None
        ``"1"`` when the session belongs to a session group.
    session_id : str | None
        Unique session ID, e.g. ``"$1"``.
    session_last_attached : str | None
        Time the session was last attached.
    session_many_attached : str | None
        ``"1"`` when more than one client is attached to the session.
    session_marked : str | None
        ``"1"`` when the session contains the marked pane.
    session_name : str | None
        Name of the session (the ``#S`` alias).
    session_path : str | None
        Working directory of the session.
    session_stack : str | None
        Indexes of the session's windows, most recently used first.
    session_windows : str | None
        Number of windows in the session.
    socket_path : str | None
        Path to the tmux server's socket.
    start_time : str | None
        Time the tmux server started.
    synchronized_output_flag : str | None
        ``"1"`` when the pane's terminal has synchronized output enabled.
    uid : str | None
        UID the tmux server runs as.
    user : str | None
        User the tmux server runs as.
    version : str | None
        Version of the running tmux server.
    window_active : str | None
        ``"1"`` when the window is its session's current window.
    window_active_clients : str | None
        Number of clients viewing the window.
    window_active_clients_list : str | None
        List of the clients viewing the window.
    window_active_sessions : str | None
        Number of sessions in which the window is the active one.
    window_active_sessions_list : str | None
        List of the sessions in which the window is the active one.
    window_activity : str | None
        Time of the window's last activity.
    window_activity_flag : str | None
        ``"1"`` when the window has an activity alert.
    window_bell_flag : str | None
        ``"1"`` when the window has a bell alert.
    window_bigger : str | None
        ``"1"`` when the window is larger than the client viewing it.
    window_cell_height : str | None
        Height of one of the window's cells, in pixels.
    window_cell_width : str | None
        Width of one of the window's cells, in pixels.
    window_end_flag : str | None
        ``"1"`` when the window has the highest index in the session.
    window_flags : str | None
        Window flags, with ``#`` escaped as ``##`` (the ``#F`` alias).
    window_format : str | None
        ``"1"`` when the format is being evaluated for a window.
    window_height : str | None
        Height of the window, in cells.
    window_id : str | None
        Unique window ID, e.g. ``"@2"``.
    window_index : str | None
        Index of the window in its session (the ``#I`` alias).
    window_last_flag : str | None
        ``"1"`` when the window is the session's last used one.
    window_layout : str | None
        Window layout description, ignoring zoomed panes.
    window_linked : str | None
        ``"1"`` when the window is linked across sessions.
    window_linked_sessions : str | None
        Number of sessions the window is linked into.
    window_linked_sessions_list : str | None
        List of the sessions the window is linked into.
    window_marked_flag : str | None
        ``"1"`` when the window contains the marked pane.
    window_name : str | None
        Name of the window (the ``#W`` alias).
    window_offset_x : str | None
        X offset into the window when it is larger than the client.
    window_offset_y : str | None
        Y offset into the window when it is larger than the client.
    window_panes : str | None
        Number of panes in the window.
    window_raw_flags : str | None
        Window flags, with nothing escaped.
    window_silence_flag : str | None
        ``"1"`` when the window has a silence alert.
    window_stack_index : str | None
        Index of the window in its session's most recently used stack.
    window_start_flag : str | None
        ``"1"`` when the window has the lowest index in the session.
    window_visible_layout : str | None
        Window layout description, respecting zoomed panes.
    window_width : str | None
        Width of the window, in cells.
    window_zoomed_flag : str | None
        ``"1"`` when the window is zoomed.
    wrap_flag : str | None
        ``"1"`` when the pane's terminal wraps at the right margin.

    Notes
    -----
    tmux may return fields from an object's active children along with the
    object itself. The practical consequence:

    - On a :class:`~libtmux.session.Session` row (``list-sessions``),
      every ``pane_*`` and ``window_*`` field resolves to the
      session's current window's **active pane** — *not* "the
      session's pane" (no such thing). ``session.active_window.window_id``
      and ``session.active_window.active_pane.pane_id`` are the
      canonical accessors for the same values.
    - On a :class:`~libtmux.window.Window` row (``list-windows``),
      every ``pane_*`` field resolves to that window's active pane.
    - On a :class:`~libtmux.client.Client` row (``list-clients``),
      every ``session_*``, ``window_*``, and ``pane_*`` field reflects
      the client's attached session, current window, and active pane.

    A reader who treats ``session.pane_id`` as the literal session's
    pane id (rather than "active pane of this session's current
    window") will be surprised when the active window changes.
    """

    server: Server

    active_window_index: str | None = None
    alternate_saved_x: str | None = None
    alternate_saved_y: str | None = None
    bracket_paste_flag: str | None = None
    buffer_name: str | None = None
    buffer_sample: str | None = None
    buffer_size: str | None = None
    client_activity: str | None = None
    client_cell_height: str | None = None
    client_cell_width: str | None = None
    client_control_mode: str | None = None
    client_created: str | None = None
    client_discarded: str | None = None
    client_flags: str | None = None
    client_height: str | None = None
    client_key_table: str | None = None
    client_last_session: str | None = None
    client_mode_format: str | None = None
    client_name: str | None = None
    client_pid: str | None = None
    client_prefix: str | None = None
    client_readonly: str | None = None
    client_session: str | None = None
    client_termfeatures: str | None = None
    client_termname: str | None = None
    client_termtype: str | None = None
    client_tty: str | None = None
    client_uid: str | None = None
    client_user: str | None = None
    client_utf8: str | None = None
    client_width: str | None = None
    client_written: str | None = None
    command_list_alias: str | None = None
    command_list_name: str | None = None
    command_list_usage: str | None = None
    config_files: str | None = None
    copy_cursor_line: str | None = None
    copy_cursor_word: str | None = None
    copy_cursor_x: str | None = None
    copy_cursor_y: str | None = None
    current_file: str | None = None
    cursor_character: str | None = None
    cursor_flag: str | None = None
    cursor_x: str | None = None
    cursor_y: str | None = None
    history_bytes: str | None = None
    history_limit: str | None = None
    history_size: str | None = None
    insert_flag: str | None = None
    keypad_cursor_flag: str | None = None
    keypad_flag: str | None = None
    last_window_index: str | None = None
    line: str | None = None
    mouse_all_flag: str | None = None
    mouse_any_flag: str | None = None
    mouse_button_flag: str | None = None
    mouse_sgr_flag: str | None = None
    mouse_standard_flag: str | None = None
    next_session_id: str | None = None
    origin_flag: str | None = None
    pane_active: str | None = None  # Not detected by script
    pane_at_bottom: str | None = None
    pane_at_left: str | None = None
    pane_at_right: str | None = None
    pane_at_top: str | None = None
    pane_bg: str | None = None
    pane_bottom: str | None = None
    pane_current_command: str | None = None
    pane_current_path: str | None = None
    pane_dead: str | None = None
    pane_dead_signal: str | None = None
    pane_dead_status: str | None = None
    pane_dead_time: str | None = None
    pane_fg: str | None = None
    pane_flags: str | None = None
    pane_floating_flag: str | None = None
    pane_format: str | None = None
    pane_height: str | None = None
    pane_id: str | None = None
    pane_in_mode: str | None = None
    pane_index: str | None = None
    pane_input_off: str | None = None
    pane_last: str | None = None
    pane_left: str | None = None
    pane_marked: str | None = None
    pane_marked_set: str | None = None
    pane_mode: str | None = None
    pane_path: str | None = None
    pane_pb_progress: str | None = None
    pane_pb_state: str | None = None
    pane_pid: str | None = None
    pane_pipe: str | None = None
    pane_pipe_pid: str | None = None
    pane_right: str | None = None
    pane_search_string: str | None = None
    pane_start_command: str | None = None
    pane_start_path: str | None = None
    pane_synchronized: str | None = None
    pane_tabs: str | None = None
    pane_title: str | None = None
    pane_top: str | None = None
    pane_tty: str | None = None
    pane_width: str | None = None
    pane_x: str | None = None
    pane_y: str | None = None
    pane_z: str | None = None
    pane_zoomed_flag: str | None = None
    pid: str | None = None
    scroll_position: str | None = None
    scroll_region_lower: str | None = None
    scroll_region_upper: str | None = None
    search_match: str | None = None
    selection_end_x: str | None = None
    selection_end_y: str | None = None
    selection_start_x: str | None = None
    selection_start_y: str | None = None
    session_activity: str | None = None
    session_alerts: str | None = None
    session_attached: str | None = None
    session_attached_list: str | None = None
    session_created: str | None = None
    session_format: str | None = None
    session_group: str | None = None
    session_group_attached: str | None = None
    session_group_attached_list: str | None = None
    session_group_list: str | None = None
    session_group_many_attached: str | None = None
    session_group_size: str | None = None
    session_grouped: str | None = None
    session_id: str | None = None
    session_last_attached: str | None = None
    session_many_attached: str | None = None
    session_marked: str | None = None
    session_name: str | None = None
    session_path: str | None = None
    session_stack: str | None = None
    session_windows: str | None = None
    socket_path: str | None = None
    start_time: str | None = None
    synchronized_output_flag: str | None = None
    uid: str | None = None
    user: str | None = None
    version: str | None = None
    window_active: str | None = None  # Not detected by script
    window_active_clients: str | None = None
    window_active_clients_list: str | None = None
    window_active_sessions: str | None = None
    window_active_sessions_list: str | None = None
    window_activity: str | None = None
    window_activity_flag: str | None = None
    window_bell_flag: str | None = None
    window_bigger: str | None = None
    window_cell_height: str | None = None
    window_cell_width: str | None = None
    window_end_flag: str | None = None
    window_flags: str | None = None
    window_format: str | None = None
    window_height: str | None = None
    window_id: str | None = None
    window_index: str | None = None
    window_last_flag: str | None = None
    window_layout: str | None = None
    window_linked: str | None = None
    window_linked_sessions: str | None = None
    window_linked_sessions_list: str | None = None
    window_marked_flag: str | None = None
    window_name: str | None = None
    window_offset_x: str | None = None
    window_offset_y: str | None = None
    window_panes: str | None = None
    window_raw_flags: str | None = None
    window_silence_flag: str | None = None
    window_stack_index: str | None = None
    window_start_flag: str | None = None
    window_visible_layout: str | None = None
    window_width: str | None = None
    window_zoomed_flag: str | None = None
    wrap_flag: str | None = None

    def _refresh(
        self,
        obj_key: str,
        obj_id: str,
        list_cmd: ListCmd = "list-panes",
        list_extra_args: ListExtraArgs = None,
    ) -> None:
        """Refresh dataclass fields from a single ``list-*`` row.

        Used by the public ``refresh()`` methods on :class:`~libtmux.Pane`,
        :class:`~libtmux.Window`, :class:`~libtmux.Session`, and
        :class:`~libtmux.Client`. Each subclass guards its identity field
        (``pane_id``, ``window_id``, ``session_id``, ``client_name``)
        against ``None`` before delegating here; this base method enforces
        the same precondition explicitly so the guarantee survives
        ``python -O``, where an ``assert`` would be stripped.

        A field tmux reports as empty is reset to ``None``, so a value the
        object held before it was cleared does not linger.

        Raises
        ------
        ValueError
            When ``obj_id`` is ``None``. Surfaces a clear error under
            ``python -O``, matching the contract of the public ``refresh()``
            methods.
        """
        if obj_id is None:
            msg = "Obj._refresh requires a non-None obj_id"
            raise ValueError(msg)
        obj = fetch_obj(
            obj_key=obj_key,
            obj_id=obj_id,
            list_cmd=list_cmd,
            list_extra_args=list_extra_args,
            server=self.server,
        )
        for k, v in obj.items():
            setattr(self, k, v)
        # parse_output omits empty values, so a field tmux emptied is absent.
        fields, _ = get_output_format(
            list_cmd,
            str(get_version(tmux_bin=self.server.tmux_bin)),
        )
        for k in fields:
            if k not in obj:
                setattr(self, k, None)


@functools.cache
def get_output_format(
    list_cmd: str = "list-panes",
    tmux_version: str = "3.3a",
) -> tuple[tuple[str, ...], str]:
    """Return field names and tmux format string filtered by scope and version.

    Only emits tokens whose scope is reachable from *list_cmd* (per
    :data:`SCOPES_BY_LIST_CMD`) and whose minimum tmux version (per
    :data:`FIELD_VERSION`) is at or below *tmux_version*. Runtime-only
    tokens (``mouse_*``, ``cursor_*``, popups) are excluded from every
    ``list-*`` template — they only resolve in event-time format contexts.

    Parameters
    ----------
    list_cmd : str
        The tmux list subcommand the format string is being built for.
        Determines which token scopes are reachable.
    tmux_version : str
        The live tmux version. Used to gate post-3.3a tokens. Defaults to
        ``"3.3a"`` (the project's minimum) for safe fallback when the
        caller can't yet detect the version.

    Returns
    -------
    tuple[tuple[str, ...], str]
        A tuple of (field_names, tmux_format_string) restricted to tokens
        the given *list_cmd* and *tmux_version* can resolve.

    Examples
    --------
    >>> from libtmux.neo import get_output_format
    >>> fields, fmt = get_output_format("list-sessions", "3.6a")
    >>> 'session_id' in fields
    True
    >>> 'pane_id' in fields  # active pane for the listed session
    True
    >>> 'client_name' in fields  # upward not allowed
    False
    >>> 'server' in fields
    False

    Pane scope picks up window and session tokens too:

    >>> fields, _ = get_output_format("list-panes", "3.6a")
    >>> all(t in fields for t in ('pane_id', 'window_id', 'session_id'))
    True

    ``list-clients`` adds fields for the attached client:

    >>> fields, _ = get_output_format("list-clients", "3.6a")
    >>> 'client_name' in fields
    True
    >>> 'pane_id' in fields
    True
    """
    allowed_scopes = SCOPES_BY_LIST_CMD.get(
        list_cmd,
        frozenset({"universal", "session", "window", "pane"}),
    )
    live_ver = _normalize_tmux_version(tmux_version)

    formats: list[str] = []
    for f in Obj.__dataclass_fields__:
        if f == "server":
            continue
        if _token_scope(f) not in allowed_scopes:
            continue
        min_v = FIELD_VERSION.get(f)
        if min_v is not None and _normalize_tmux_version(min_v) > live_ver:
            continue
        formats.append(f)

    tmux_format = "".join(f"#{{{n}}}{FORMAT_SEPARATOR}" for n in formats)
    return tuple(formats), tmux_format


def parse_output(
    output: str,
    list_cmd: str = "list-panes",
    tmux_version: str = "3.3a",
) -> OutputRaw:
    """Parse a tmux ``-F`` line into a dict keyed by Obj field name.

    The (*list_cmd*, *tmux_version*) pair must match what was passed to
    :func:`get_output_format` when the ``-F`` template was built —
    otherwise the field order won't line up with the split values.

    Parameters
    ----------
    output : str
        Raw tmux output line produced with a template from
        :func:`get_output_format`.
    list_cmd : str
        Same value passed to :func:`get_output_format`.
    tmux_version : str
        Same value passed to :func:`get_output_format`.

    Returns
    -------
    OutputRaw
        A dict mapping every requested field name to its value. A field tmux
        reports as empty is ``""``; a field that was not requested is absent.

    Examples
    --------
    >>> from libtmux.neo import get_output_format, parse_output
    >>> from libtmux.formats import FORMAT_SEPARATOR
    >>> fields, fmt = get_output_format("list-sessions", "3.6a")
    >>> values = [''] * len(fields)
    >>> values[fields.index('session_id')] = '$1'
    >>> result = parse_output(
    ...     FORMAT_SEPARATOR.join(values) + FORMAT_SEPARATOR,
    ...     list_cmd="list-sessions",
    ...     tmux_version="3.6a",
    ... )
    >>> result['session_id']
    '$1'

    A requested field tmux left empty is an empty string:

    >>> result['session_name']
    ''

    A field the listing does not request is absent:

    >>> 'client_name' in result
    False
    """
    formats, _ = get_output_format(list_cmd, tmux_version)
    values = output.split(FORMAT_SEPARATOR)

    # Remove the trailing empty string from the split
    if values and values[-1] == "":
        values = values[:-1]

    return dict(zip(formats, values, strict=True))


# tmux 3.7 and later print a row without its remaining fields, and still exit 0,
# when expanding it takes 100 ms (tmux-3-7-format-time-limit-listings):
# https://github.com/tmux/tmux/issues/5367
_ROW_END = "end"
"""Literal text after a row's fields. A row without its end was cut short."""

_ROW_END_EXPR = f"#{{?#{{==:1,1}},{_ROW_END},}}"
"""Conditional row terminator so tmux 3.7c checks the time limit at row end."""

_LISTING_ATTEMPTS = 5
_LISTING_COPIES = 3
"""Copies a repeat asks for: a busy server cuts some row in nearly every listing,
but rarely the same row in all three."""

_MAX_COMMAND_BYTES = 16_000
"""Just under the size at which the tmux client reports ``command too long``."""

_MAX_COMMAND_ARGS = 1000
"""Maximum argument count ``cmd_unpack_argv`` accepts in tmux."""

_ROW_KEY: dict[_FramedListCmd, tuple[str, ...]] = {
    "list-sessions": ("session_id",),
    "list-windows": ("session_id", "window_index", "window_id"),
    "list-panes": ("session_id", "window_index", "window_id", "pane_id"),
    "list-clients": ("client_name",),
    "list-buffers": ("buffer_name",),
}
"""Fields that identify one row within a listing, including winlink index."""

_EXTERNAL_FIELDS: frozenset[str] = frozenset(
    {"pane_current_command", "pane_current_path"},
)
"""Format fields read from the OS rather than frozen inside ``cmdq_next()``."""

_SERVER_CONSISTENCY_FIELDS = ("pid", "start_time", "next_session_id")
_SESSION_CONSISTENCY_FIELDS = (
    "session_name",
    "session_windows",
    "active_window_index",
    "last_window_index",
    "session_stack",
    "session_attached",
    "session_group",
)
_WINDOW_CONSISTENCY_FIELDS = (
    "window_name",
    "window_active",
    "window_panes",
    "window_layout",
    "window_width",
    "window_height",
    "window_zoomed_flag",
)


class _RowState(enum.Enum):
    """Sentinel for a row whose in-format filter evaluated false."""

    SKIPPED = "skipped"


_ParsedRow: t.TypeAlias = str | _RowState | None


# Framed row wire format (fail-closed hook probe: missing ``n`` means hooked or cut):
#   unfiltered: r<copy>[n]<SEP>f0<SEP>...<SEP>end\n
#   filtered:   r<copy>[n]<SEP>1<SEP>f0<SEP>...<SEP>end\n
#               r<copy>[n]<SEP>0<SEP>end\n
#   prefix cut: r<copy>\n
def _row_start(copy: int, sep: str = FORMAT_SEPARATOR) -> str:
    """Return the unhooked delimiter prefix for copy *copy* inside a tmux command."""
    return f"r{copy}n{sep}"


def _row_template_start(
    copy: int,
    list_cmd: _FramedListCmd,
    sep: str = FORMAT_SEPARATOR,
) -> str:
    """Return the row prefix with a fail-closed ``after-<list_cmd>`` probe."""
    return f"r{copy}#{{?after-{list_cmd},,n}}{sep}"


def _version_at_least_3_7(tmux_version: str) -> bool:
    """Return True when *tmux_version* is tmux 3.7 or newer."""
    try:
        return _tmux_version_key(tmux_version) >= _tmux_version_key("3.7")
    except ValueError:
        return _normalize_tmux_version(tmux_version) >= _normalize_tmux_version("3.7")


def _wrap_filter_for_format(filter_str: str, tmux_version: str) -> str | None:
    """Escape *filter_str* for embedding in ``#{?#{&&:1,<expr>},...}``.

    Mirrors tmux's ``format_skip1``: escapes top-level ``,`` and ``}``,
    handles trailing lone ``#`` according to the tmux version (literal on
    ``< 3.7``, dropped on ``>= 3.7``), and returns ``None`` when the filter
    cannot be safely wrapped (unclosed ``#{``, or top-level ``#(...)`` /
    ``#[...]`` containing ``,``, ``}``, or ``#{``, or left unclosed) so
    callers fall back to ``-f``.
    """
    out: list[str] = []
    i = 0
    length = len(filter_str)
    brackets = 0
    drop_trailing_hash = _version_at_least_3_7(tmux_version)

    while i < length:
        ch = filter_str[i]
        if ch == "#":
            if i + 1 == length:
                if brackets > 0:
                    return None
                if not drop_trailing_hash:
                    out.append("##")
                i += 1
                continue
            nxt = filter_str[i + 1]
            if brackets == 0 and nxt in {"(", "["}:
                close = ")" if nxt == "(" else "]"
                depth = 1
                j = i + 2
                while j < length and depth > 0:
                    if filter_str[j] == nxt:
                        depth += 1
                    elif filter_str[j] == close:
                        depth -= 1
                    j += 1
                if depth != 0:
                    return None
                inner = filter_str[i + 2 : j - 1]
                if "," in inner or "}" in inner or "#{" in inner:
                    return None
                out.append(filter_str[i:j])
                i = j
                continue
            if nxt in ",#{}:":
                if nxt == "{":
                    brackets += 1
                out.append(ch)
                out.append(nxt)
                i += 2
                continue
            out.append(ch)
            i += 1
            continue
        if ch == "}" and brackets > 0:
            brackets -= 1
            out.append(ch)
            i += 1
            continue
        if brackets == 0 and ch in ",}":
            out.append(f"#{ch}")
            i += 1
            continue
        out.append(ch)
        i += 1

    if brackets > 0:
        return None
    return "".join(out)


def _parse_copy_tag(text: str, copies: int) -> tuple[int, bool] | None:
    """Return ``(copy_idx, hook_active)`` for canonical ``r<copy>[n]``.

    The probe is fail-closed: ``n`` confirms no ``after-<list_cmd>`` hook was
    set; its absence marks the row hooked (or cut inside the probe).
    """
    if text == "r0n":
        return (0, False) if copies > 0 else None
    if text == "r0":
        return (0, True) if copies > 0 else None
    if copies > 1:
        if text == "r1n":
            return (1, False)
        if text == "r1":
            return (1, True)
    if copies > 2:
        if text == "r2n":
            return (2, False)
        if text == "r2":
            return (2, True)
    if copies <= 3 or len(text) < 2 or text[0] != "r":
        return None
    if text[-1] == "n":
        digits = text[1:-1]
        hook_active = False
    else:
        digits = text[1:]
        hook_active = True
    if not digits or not digits.isascii() or not digits.isdigit():
        return None
    if len(digits) > 1 and digits[0] == "0":
        return None
    copy_idx = int(digits)
    if copy_idx < copies:
        return (copy_idx, hook_active)
    return None


def _parse_bare_prefix(line: str, copies: int) -> int | None:
    """Return ``copy_idx`` for a bare prefix-cut line ``r<copy>``, else ``None``."""
    for copy_idx in range(copies):
        if line == f"r{copy_idx}":
            return copy_idx
    return None


def _parse_inter_row(
    text: str,
    *,
    min_copy: int,
    copies: int,
) -> tuple[tuple[int | None, ...], str, int] | None:
    """Parse blank and bare prefix-cut lines before the next row tag or EOF."""
    lines = text.split("\n")
    items: list[int | None] = []
    cur_min = min_copy
    for line in lines[:-1]:
        if line == "":
            items.append(None)
            continue
        bare = _parse_bare_prefix(line, copies)
        if bare is None or bare < cur_min:
            return None
        items.append(bare)
        cur_min = bare
    return (tuple(items), lines[-1], cur_min)


def _peel_trailing_inter_items(
    lines: list[str],
    *,
    min_copy: int,
    max_copy: int,
    copies: int,
) -> tuple[str, tuple[int | None, ...]]:
    """Peel trailing blank and bare prefix-cut lines after the cut row's line 0."""
    rev_items: list[int | None] = []
    cur_max = max_copy
    end = len(lines)
    while end > 1:
        line = lines[end - 1]
        if line == "":
            rev_items.append(None)
            end -= 1
            continue
        bare = _parse_bare_prefix(line, copies)
        if bare is not None and min_copy <= bare <= cur_max:
            rev_items.append(bare)
            cur_max = bare
            end -= 1
            continue
        break
    return ("\n".join(lines[:end]), tuple(reversed(rev_items)))


def _match_row_end(tail: str, row_end: str = _ROW_END) -> int | None:
    """Match a whole-row terminator at the start of *tail*."""
    if tail.startswith(f"{row_end}\n"):
        return len(row_end) + 1
    return None


def _match_cut_boundary(
    token: str,
    *,
    is_last: bool,
    min_copy: int,
    copies: int,
) -> tuple[str, tuple[int | None, ...], tuple[int, bool] | None] | None:
    """Check whether *token* ends a cut row at EOF or before the next copy tag.

    Returns ``(text_before_newline, trailing_inter_items, next_tag_or_none)``.
    """
    if is_last:
        if token.endswith("\n"):
            prefix = token[:-1]
            if "\n" not in prefix:
                return (prefix, (), None)
            before, items = _peel_trailing_inter_items(
                prefix.split("\n"),
                min_copy=min_copy,
                max_copy=copies - 1,
                copies=copies,
            )
            return (before, items, None)
        return (token, (), None)
    if "\n" in token:
        prefix, next_tag = token.rsplit("\n", 1)
        parsed_tag = _parse_copy_tag(next_tag, copies)
        if parsed_tag is not None and parsed_tag[0] >= min_copy:
            if "\n" not in prefix:
                return (prefix, (), parsed_tag)
            before, items = _peel_trailing_inter_items(
                prefix.split("\n"),
                min_copy=min_copy,
                max_copy=parsed_tag[0],
                copies=copies,
            )
            return (before, items, parsed_tag)
    return None


def _parse_error(
    field_count: int,
    *,
    sep: str = FORMAT_SEPARATOR,
    detail: str | None = None,
) -> exc.LibTmuxException:
    """Build the parse exception for unexpected framed tmux output."""
    if detail is not None:
        return exc.LibTmuxException(f"tmux output could not be parsed: {detail}")
    msg = (
        f"tmux output could not be parsed for {field_count} fields per record. "
        f"A format value probably contains the field separator "
        f"({sep!r}), or tmux emitted unexpected output."
    )
    return exc.LibTmuxException(msg)


_InterItem: t.TypeAlias = int | None


def _cut_candidates(
    tokens: list[str],
    pos: int,
    field_count: int,
    *,
    copy_idx: int,
    copies: int,
    filtered: bool,
    row_end: str = _ROW_END,
) -> list[tuple[int, tuple[_InterItem, ...], tuple[int, bool] | None]]:
    """Return valid cut boundaries ``(j, inter_items, next_tag)`` from *pos*."""
    candidates: list[tuple[int, tuple[_InterItem, ...], tuple[int, bool] | None]] = []
    max_fields = field_count + 1 if filtered else field_count
    upper = min(len(tokens), pos + max_fields + 2)
    for j in range(pos + 1, upper):
        boundary = _match_cut_boundary(
            tokens[j],
            is_last=(j == len(tokens) - 1),
            min_copy=copy_idx,
            copies=copies,
        )
        if boundary is None:
            continue
        before, inter_items, next_tag = boundary
        count = j - pos - 1
        if filtered:
            if count == 0:
                if before != "":
                    continue
            else:
                marker = tokens[pos + 1]
                if marker not in {"0", "1"}:
                    continue
                if marker == "0" and (count >= 2 or before != ""):
                    continue
        if before == row_end and count < max_fields:
            continue
        if count == max_fields and before != "":
            continue
        candidates.append((j, inter_items, next_tag))
    return candidates


_ParseState: t.TypeAlias = tuple[int, str]


class _WholeStep(t.NamedTuple):
    """Whole-row transition found by :func:`_find_parse_steps`."""

    copy_idx: int
    hook_active: bool
    next_pos: int
    fields_start: int
    inter_items: tuple[_InterItem, ...]


class _SkippedStep(t.NamedTuple):
    """Filtered-out row transition found by :func:`_find_parse_steps`."""

    copy_idx: int
    hook_active: bool
    next_pos: int
    inter_items: tuple[_InterItem, ...]


class _CutStep(t.NamedTuple):
    """Cut-row transition found by :func:`_find_parse_steps`."""

    copy_idx: int
    hook_active: bool
    next_pos: int
    inter_items: tuple[_InterItem, ...]
    next_tag: tuple[int, bool] | None


_ParseStep: t.TypeAlias = _WholeStep | _SkippedStep | _CutStep


class _DfsFrame:
    """Stack frame for iterative DAG search in :func:`_find_parse_steps`."""

    __slots__ = (
        "candidates",
        "copy_idx",
        "hook_active",
        "index",
        "state",
        "tried_skipped",
        "tried_whole",
    )

    def __init__(
        self,
        state: _ParseState,
        copy_idx: int,
        hook_active: bool,
    ) -> None:
        self.state = state
        self.copy_idx = copy_idx
        self.hook_active = hook_active
        self.tried_whole = False
        self.tried_skipped = False
        self.candidates: (
            list[tuple[int, tuple[_InterItem, ...], tuple[int, bool] | None]] | None
        ) = None
        self.index = 0


def _find_parse_steps(
    tokens: list[str],
    field_count: int,
    *,
    copies: int,
    filtered: bool = False,
    row_end: str = _ROW_END,
) -> tuple[list[_ParseStep], tuple[_InterItem, ...]] | None:
    """Find a valid parse path from token 0 to EOF, preferring whole rows.

    Every popped frame is memoized in ``dead`` so each reachable
    ``(pos, cur)`` state is expanded at most once, keeping worst-case
    runtime ``O(len(tokens) * copies * field_count)``.
    """
    last_idx = len(tokens) - 1
    initial = _parse_inter_row(tokens[0], min_copy=0, copies=copies)
    if initial is None:
        return None
    start_items, start_remainder, start_min = initial
    start: _ParseState = (0, start_remainder)
    if start[1] == "" and start[0] == last_idx:
        return ([], start_items)
    start_tag = _parse_copy_tag(start[1], copies)
    if start_tag is None or start_tag[0] < start_min:
        return None

    whole_stride = field_count + 2 if filtered else field_count + 1
    fields_offset = 2 if filtered else 1
    dead: set[_ParseState] = set()
    frames: list[_DfsFrame] = [_DfsFrame(start, start_tag[0], start_tag[1])]
    path: list[_ParseStep] = []

    while frames:
        frame = frames[-1]
        pos = frame.state[0]
        copy_idx = frame.copy_idx
        hook_active = frame.hook_active
        parse_step: _ParseStep | None = None
        next_state: _ParseState | None = None
        next_min = copy_idx

        if not frame.tried_whole:
            frame.tried_whole = True
            end_pos = pos + whole_stride
            can_match = end_pos < len(tokens) and (
                not filtered or tokens[pos + 1] == "1"
            )
            consumed = _match_row_end(tokens[end_pos], row_end) if can_match else None
            if consumed is not None:
                after = _parse_inter_row(
                    tokens[end_pos][consumed:],
                    min_copy=copy_idx,
                    copies=copies,
                )
                if after is not None:
                    inter_items, remainder, next_min = after
                    candidate_state: _ParseState = (end_pos, remainder)
                    if candidate_state not in dead:
                        parse_step = _WholeStep(
                            copy_idx,
                            hook_active,
                            end_pos,
                            pos + fields_offset,
                            inter_items,
                        )
                        next_state = candidate_state

        if parse_step is None and filtered and not frame.tried_skipped:
            frame.tried_skipped = True
            skip_pos = pos + 2
            can_skip = skip_pos < len(tokens) and tokens[pos + 1] == "0"
            consumed = _match_row_end(tokens[skip_pos], row_end) if can_skip else None
            if consumed is not None:
                after = _parse_inter_row(
                    tokens[skip_pos][consumed:],
                    min_copy=copy_idx,
                    copies=copies,
                )
                if after is not None:
                    inter_items, remainder, next_min = after
                    candidate_state = (skip_pos, remainder)
                    if candidate_state not in dead:
                        parse_step = _SkippedStep(
                            copy_idx,
                            hook_active,
                            skip_pos,
                            inter_items,
                        )
                        next_state = candidate_state
        elif not filtered:
            frame.tried_skipped = True

        if parse_step is None:
            if frame.candidates is None:
                frame.candidates = _cut_candidates(
                    tokens,
                    pos,
                    field_count,
                    copy_idx=copy_idx,
                    copies=copies,
                    filtered=filtered,
                    row_end=row_end,
                )
            while frame.index < len(frame.candidates):
                j, inter_items, next_tag = frame.candidates[frame.index]
                frame.index += 1
                if next_tag is None:
                    candidate_state = (last_idx, "")
                    next_min = copy_idx
                else:
                    suffix = "n" if not next_tag[1] else ""
                    candidate_state = (j, f"r{next_tag[0]}{suffix}")
                    next_min = next_tag[0]
                if candidate_state not in dead:
                    parse_step = _CutStep(
                        copy_idx,
                        hook_active,
                        j,
                        inter_items,
                        next_tag,
                    )
                    next_state = candidate_state
                    break

        if parse_step is None or next_state is None:
            dead.add(frame.state)
            frames.pop()
            if path:
                path.pop()
            continue

        path.append(parse_step)
        if next_state[1] == "" and next_state[0] == last_idx:
            return (path, start_items)

        next_parsed = _parse_copy_tag(next_state[1], copies)
        if next_parsed is None:
            dead.add(next_state)
            path.pop()
            continue
        if next_parsed[0] < next_min:
            path.pop()
            continue

        frames.append(_DfsFrame(next_state, next_parsed[0], next_parsed[1]))

    return None


def _apply_pending_blanks(
    copy_rows: list[list[_ParsedRow]],
    ambiguous: list[bool],
    *,
    prev_copy: int | None,
    copy_idx: int | None,
    copies: int,
    pending_blanks: int,
) -> None:
    """Attribute blank lines to a single copy or mark spanning copies ambiguous."""
    if not pending_blanks:
        return
    if copy_idx is not None:
        if prev_copy is None:
            if copy_idx == 0:
                copy_rows[0].extend([None] * pending_blanks)
            else:
                for k in range(copy_idx + 1):
                    ambiguous[k] = True
        elif prev_copy == copy_idx:
            copy_rows[prev_copy].extend([None] * pending_blanks)
        else:
            for k in range(prev_copy, copy_idx + 1):
                ambiguous[k] = True
        return
    assert prev_copy is not None
    if prev_copy == copies - 1:
        copy_rows[prev_copy].extend([None] * pending_blanks)
    else:
        for k in range(prev_copy, copies):
            ambiguous[k] = True


def _apply_inter_row_items(
    items: tuple[_InterItem, ...],
    copy_rows: list[list[_ParsedRow]],
    ambiguous: list[bool],
    *,
    prev_copy: int | None,
    pending_blanks: int,
    hook_seen: bool,
    copies: int,
) -> tuple[int | None, int, bool]:
    """Apply blank lines and bare prefix-cut ``r<copy>`` lines between rows."""
    for item in items:
        if item is None:
            pending_blanks += 1
            continue
        _apply_pending_blanks(
            copy_rows,
            ambiguous,
            prev_copy=prev_copy,
            copy_idx=item,
            copies=copies,
            pending_blanks=pending_blanks,
        )
        pending_blanks = 0
        copy_rows[item].append(None)
        hook_seen = True
        prev_copy = item
    return (prev_copy, pending_blanks, hook_seen)


def _parse_framed_listings(
    output: str,
    field_count: int,
    *,
    copies: int = 1,
    filtered: bool = False,
    sep: str = FORMAT_SEPARATOR,
    row_end: str = _ROW_END,
) -> tuple[list[list[_ParsedRow] | None], bool]:
    """Parse one or more copy-tagged ``-F`` listings by exact token stride.

    A format value may contain newlines or text matching ``r<copy>[n]`` or
    ``end`` across adjacent fields, so rows are parsed by exact stride after
    splitting on *sep* with memoized backtracking when a boundary fails to
    reach EOF. A blank line between two different copy tags is marked
    ambiguous (``None``) for every copy spanning the boundary.

    Parameters
    ----------
    output : str
        Unstripped stdout from tmux.
    field_count : int
        Fields requested for each row (excluding the ``0``/``1`` filter flag).
    copies : int, optional
        Number of listing copies chained in the tmux command.
    filtered : bool, optional
        Whether rows carry an in-format filter flag (``1<SEP><fields>`` or
        ``0<SEP>end``).
    sep : str, optional
        Field separator used to frame the listing.
    row_end : str, optional
        End-of-row sentinel emitted after each whole or skipped row.

    Returns
    -------
    tuple[list[list[_ParsedRow] | None], bool]
        Per-copy row lists (``None`` for an ambiguous copy, ``None`` inside a
        list for a cut row, ``_RowState.SKIPPED`` for a filtered-out row) and
        whether any row prefix reported an active ``after-list-*`` hook or
        was cut before its separator.

    Raises
    ------
    :exc:`~libtmux.exc.LibTmuxException`
        If *field_count* or *copies* is non-positive, or if *output* holds
        unexpected framing or separator counts.
    """
    if field_count <= 0:
        raise _parse_error(
            field_count,
            sep=sep,
            detail=f"expected positive field_count, got {field_count}.",
        )
    if copies <= 0:
        raise _parse_error(
            field_count,
            sep=sep,
            detail=f"expected positive copies, got {copies}.",
        )
    if output == "":
        return ([[] for _ in range(copies)], False)

    tokens = output.split(sep)
    found = _find_parse_steps(
        tokens,
        field_count,
        copies=copies,
        filtered=filtered,
        row_end=row_end,
    )
    if found is None:
        raise _parse_error(field_count, sep=sep)
    steps, start_items = found

    copy_rows: list[list[_ParsedRow]] = [[] for _ in range(copies)]
    ambiguous = [False] * copies
    prev_copy, pending_blanks, hook_seen = _apply_inter_row_items(
        start_items,
        copy_rows,
        ambiguous,
        prev_copy=None,
        pending_blanks=0,
        hook_seen=False,
        copies=copies,
    )

    for parse_step in steps:
        copy_idx = parse_step.copy_idx
        hook_seen = hook_seen or parse_step.hook_active
        _apply_pending_blanks(
            copy_rows,
            ambiguous,
            prev_copy=prev_copy,
            copy_idx=copy_idx,
            copies=copies,
            pending_blanks=pending_blanks,
        )
        pending_blanks = 0

        if isinstance(parse_step, _WholeStep):
            record = (
                sep.join(tokens[parse_step.fields_start : parse_step.next_pos]) + sep
            )
            copy_rows[copy_idx].append(record)
        elif isinstance(parse_step, _SkippedStep):
            copy_rows[copy_idx].append(_RowState.SKIPPED)
        else:
            copy_rows[copy_idx].append(None)

        prev_copy, pending_blanks, hook_seen = _apply_inter_row_items(
            parse_step.inter_items,
            copy_rows,
            ambiguous,
            prev_copy=copy_idx,
            pending_blanks=0,
            hook_seen=hook_seen,
            copies=copies,
        )

    if prev_copy is None:
        if copies == 1:
            return ([[None] * pending_blanks], hook_seen)
        return ([None] * copies, hook_seen)

    _apply_pending_blanks(
        copy_rows,
        ambiguous,
        prev_copy=prev_copy,
        copy_idx=None,
        copies=copies,
        pending_blanks=pending_blanks,
    )

    return (
        [None if ambiguous[k] else copy_rows[k] for k in range(copies)],
        hook_seen,
    )


def _split_records(listing: str, field_count: int) -> list[str | None]:
    r"""Regroup one framed listing into one string per object.

    Parameters
    ----------
    listing : str
        Unstripped single-copy output from tmux ending in ``\\n``, or ``""``.
    field_count : int
        Fields requested for each row.

    Returns
    -------
    list[str or None]
        One string per row, with a separator after every value. ``None`` marks a
        row tmux cut short.

    Raises
    ------
    :exc:`~libtmux.exc.LibTmuxException`
        If a row holds unexpected framing or separator counts.
    """
    parsed, _hook_seen = _parse_framed_listings(
        listing,
        field_count,
        copies=1,
        filtered=False,
    )
    rows = parsed[0]
    assert rows is not None
    return [row if isinstance(row, str) else None for row in rows]


def _consistent_snapshot(
    rows: list[list[str]],
    field_idx: dict[str, int],
    list_cmd: _FramedListCmd,
) -> bool:
    """Return True if *rows* satisfy single-moment server/session/window invariants."""
    if not rows:
        return True
    server_indices = [
        field_idx[name] for name in _SERVER_CONSISTENCY_FIELDS if name in field_idx
    ]
    if server_indices:
        expected_server = tuple(rows[0][index] for index in server_indices)
        for row in rows[1:]:
            if tuple(row[index] for index in server_indices) != expected_server:
                return False

    session_key_idx = field_idx.get("session_id")
    session_indices = [
        field_idx[name] for name in _SESSION_CONSISTENCY_FIELDS if name in field_idx
    ]
    if session_key_idx is not None and session_indices:
        seen_sessions: dict[str, tuple[str, ...]] = {}
        for row in rows:
            sid = row[session_key_idx]
            sig = tuple(row[index] for index in session_indices)
            prev = seen_sessions.setdefault(sid, sig)
            if prev != sig:
                return False

    winlink_key_names = _ROW_KEY["list-windows"]
    window_indices = [
        field_idx[name] for name in _WINDOW_CONSISTENCY_FIELDS if name in field_idx
    ]
    has_winlink_key = all(name in field_idx for name in winlink_key_names)
    if has_winlink_key and window_indices:
        winlink_key_indices = tuple(field_idx[name] for name in winlink_key_names)
        seen_windows: dict[tuple[str, ...], tuple[str, ...]] = {}
        for row in rows:
            wkey = tuple(row[index] for index in winlink_key_indices)
            sig = tuple(row[index] for index in window_indices)
            prev = seen_windows.setdefault(wkey, sig)
            if prev != sig:
                return False

    if list_cmd == "list-windows" and session_key_idx is not None:
        wa_idx = field_idx.get("window_active")
        wi_idx = field_idx.get("window_index")
        awi_idx = field_idx.get("active_window_index")
        if wa_idx is not None:
            active_by_session: set[str] = set()
            for row in rows:
                sid = row[session_key_idx]
                is_active = row[wa_idx] == "1"
                if is_active:
                    if sid in active_by_session:
                        return False
                    active_by_session.add(sid)
                if (
                    wi_idx is not None
                    and awi_idx is not None
                    and is_active != (row[wi_idx] == row[awi_idx])
                ):
                    return False

    if list_cmd == "list-panes" and has_winlink_key:
        pa_idx = field_idx.get("pane_active")
        if pa_idx is not None:
            winlink_key_indices = tuple(field_idx[name] for name in winlink_key_names)
            active_by_winlink: set[tuple[str, ...]] = set()
            for row in rows:
                if row[pa_idx] == "1":
                    wkey = tuple(row[index] for index in winlink_key_indices)
                    if wkey in active_by_winlink:
                        return False
                    active_by_winlink.add(wkey)

    return True


def _merge_listings(
    listings: Sequence[Sequence[_ParsedRow] | None],
    fields: tuple[str, ...],
    list_cmd: _FramedListCmd = "list-panes",
    *,
    allow_merge: bool = True,
    sep: str = FORMAT_SEPARATOR,
) -> list[str] | None:
    """Return every row whole, or ``None`` when *listings* cannot supply that.

    Accepts ``[]`` only when every copy was empty. Prefers a non-empty copy
    that is whole by itself. Otherwise fills cut rows across copies only when
    *allow_merge* is True, all copies are unambiguous and equal in length,
    every copy agrees whether each row matched the filter, overlapping matched
    rows agree on every non-OS-external field, keys are unique, and the merged
    rows satisfy single-moment server, session, and window invariants.
    """
    if listings and all(listing == [] for listing in listings):
        return []

    for listing in listings:
        if (
            listing is not None
            and listing
            and all(record is not None for record in listing)
        ):
            return [record for record in listing if isinstance(record, str)]

    if not allow_merge or len(listings) < 2:
        return None
    if any(listing is None for listing in listings):
        return None
    concrete = [listing for listing in listings if listing is not None]
    lengths = {len(listing) for listing in concrete}
    if len(lengths) != 1 or 0 in lengths:
        return None

    field_idx = {name: index for index, name in enumerate(fields)}
    key_indices = tuple(
        field_idx[name] for name in _ROW_KEY[list_cmd] if name in field_idx
    )
    stable_indices = tuple(
        index for index, name in enumerate(fields) if name not in _EXTERNAL_FIELDS
    )

    merged: list[str] = []
    chosen_rows: list[list[str]] = []
    seen_keys: set[tuple[str, ...]] = set()
    for versions in zip(*concrete, strict=True):
        complete = [record for record in versions if record is not None]
        if not complete:
            return None
        has_skipped = any(record is _RowState.SKIPPED for record in complete)
        whole = [record for record in complete if isinstance(record, str)]
        if has_skipped:
            if whole:
                return None
            continue
        split_rows = [record.split(sep)[:-1] for record in whole]
        first_stable = tuple(split_rows[0][index] for index in stable_indices)
        if any(
            tuple(row[index] for index in stable_indices) != first_stable
            for row in split_rows[1:]
        ):
            return None
        if key_indices:
            row_key = tuple(split_rows[0][index] for index in key_indices)
            if row_key in seen_keys:
                return None
            seen_keys.add(row_key)
        merged.append(whole[0])
        chosen_rows.append(split_rows[0])

    if not _consistent_snapshot(chosen_rows, field_idx, list_cmd):
        return None
    return merged


def _build_framed_row_body(
    format_string: str,
    wrapped_filter: str | None,
    sep: str,
    row_end: str = _ROW_END,
) -> str:
    """Return the per-row format body after the copy/hook prefix."""
    end_expr = _ROW_END_EXPR if row_end == _ROW_END else f"#{{?#{{==:1,1}},{row_end},}}"
    if wrapped_filter is None:
        return f"{format_string}{end_expr}"
    return (
        f"#{{?#{{&&:1,{wrapped_filter}}},"
        f"1{sep}{format_string}{end_expr},"
        f"0{sep}{end_expr}}}"
    )


def _run_framed_listing(
    *,
    list_cmd: _FramedListCmd,
    fields: tuple[str, ...],
    row_body: str,
    base_args: Sequence[str],
    filtered: bool,
    sep: str,
    row_end: str,
    effective_timeout: float | None,
    run_cmd: t.Callable[[Sequence[str], float | None], tmux_cmd],
    warn_logger: logging.Logger,
) -> list[str]:
    """Run a framed tmux listing, repeating cut rows within *effective_timeout*."""
    sample_copy = [
        list_cmd,
        *base_args,
        _TmuxTextArg(f"-F{_row_template_start(0, list_cmd, sep)}{row_body}"),
    ]
    copy_bytes = (
        sum(len(arg.encode("utf-8", "surrogateescape")) + 1 for arg in sample_copy) + 2
    )
    copy_args = len(sample_copy) + 1
    max_copies = max(
        1,
        min(
            _LISTING_COPIES,
            _MAX_COMMAND_BYTES // copy_bytes,
            _MAX_COMMAND_ARGS // copy_args,
        ),
    )

    hook_seen = False
    remaining = effective_timeout
    started = time.monotonic()
    for attempt in range(_LISTING_ATTEMPTS):
        run_copies = 1 if attempt == 0 or hook_seen else max_copies
        command: list[str] = []
        for copy in range(run_copies):
            if copy:
                command.append(";")
            command.extend(
                [
                    list_cmd,
                    *base_args,
                    _TmuxTextArg(
                        f"-F{_row_template_start(copy, list_cmd, sep)}{row_body}"
                    ),
                ],
            )

        try:
            proc = run_cmd(command, remaining)
        except exc.TmuxCommandTimeout as error:
            if effective_timeout is None:
                raise
            # Name the caller's bound, not what an earlier attempt left of it.
            raise exc.TmuxCommandTimeout(error.argv, effective_timeout) from None

        raise_if_stderr(proc, list_cmd)
        if proc.returncode != 0:
            msg = (
                "did not report an exit status"
                if proc.returncode is None
                else f"exited with status {proc.returncode}"
            )
            raise exc.LibTmuxException(msg, subcommand=list_cmd)

        parsed, copy_hook_seen = _parse_framed_listings(
            proc._stdout_text,
            len(fields),
            copies=run_copies,
            filtered=filtered,
            sep=sep,
            row_end=row_end,
        )
        hook_seen = hook_seen or copy_hook_seen
        records = _merge_listings(
            parsed,
            fields,
            list_cmd,
            allow_merge=not copy_hook_seen,
            sep=sep,
        )
        if records is not None:
            if attempt:
                warn_logger.warning(
                    "tmux cut listing rows short, listing repeated",
                    extra={"tmux_subcommand": list_cmd},
                )
            return records

        if effective_timeout is not None:
            remaining = effective_timeout - (time.monotonic() - started)
            if remaining <= 0:
                raise exc.TmuxCommandTimeout(proc.cmd, effective_timeout)

    msg = (
        f"tmux cut {list_cmd} rows short in {_LISTING_ATTEMPTS} attempts. tmux 3.7 "
        f"and later stop expanding a row's format after 100 ms, and the tmux server "
        f"was too busy to finish every row in that time."
    )
    raise exc.LibTmuxException(msg)


def fetch_objs(
    server: Server,
    list_cmd: ListCmd,
    list_extra_args: ListExtraArgs = None,
    # Match public keyword name — https://docs.astral.sh/ruff/rules/builtin-argument-shadowing/
    filter: str | Format | None = None,  # noqa: A002
    *,
    timeout: float | _UnsetType | None = _UNSET,
) -> OutputsRaw:
    """Fetch a listing of raw data from a tmux command.

    Runs a tmux list command (e.g. ``list-sessions``) with the format string
    from :func:`get_output_format` and parses each row of output into a dict.

    tmux 3.7 and later cut a row short when expanding it takes 100 ms, which
    happens when the tmux server is starved of CPU time. When *filter* can be
    embedded inside ``-F``, libtmux evaluates it there so a timed-out filter
    is detected as a cut row instead of silently omitting objects. Malformed
    or unsupported filters fall back to ``-f`` with trailing ``;`` escaped.
    The listing repeats up to four more times (five attempts total), with up
    to three copies in one tmux command (fewer when arguments approach tmux's
    command limits), until every row is whole. An ``after-<list_cmd>`` hook
    check in each row prefix detects active hooks on attempt 0 (even when
    every row is cut mid-line) on tmux 3.5+, dropping later attempts to one
    copy. Logs one ``WARNING`` on ``libtmux.neo`` when a repeated listing
    succeeds.

    Parameters
    ----------
    server : :class:`~libtmux.server.Server`
        The tmux server to query.
    list_cmd : ListCmd
        The tmux list command to run, e.g. ``"list-sessions"``,
        ``"list-windows"``, or ``"list-panes"``.
    list_extra_args : ListExtraArgs, optional
        Extra arguments appended to the tmux command (e.g. ``("-a",)``
        for all windows/panes, or ``["-t", session_id]`` to filter).
    filter : str or Format, optional
        Filter expression evaluated by tmux. When possible, libtmux embeds it
        inside ``-F`` so tmux 3.7+ cannot silently drop matching rows on a
        100 ms timeout; otherwise it passes ``-f`` with trailing ``;`` escaped.

        .. warning::

            tmux silently expands a malformed filter (unclosed ``#{...}``,
            unknown format token) to empty, which is treated as false —
            every row is suppressed and no stderr is emitted. A bad filter
            is indistinguishable from "filter matched nothing"; verify the
            expression against the FORMATS section of ``tmux(1)``. See
            :ref:`native-filtering` for the typed wrappers that share this
            caveat.

        .. versionadded:: 0.57
    timeout : float or None, optional
        Positive finite seconds to wait for the listing, repeats included, or
        ``None`` to wait indefinitely. When omitted, inherits
        :attr:`Server.timeout`.

        .. versionadded:: 0.70.0

    Returns
    -------
    OutputsRaw
        A list of dicts, each mapping tmux format field names to their
        non-empty string values.

    Raises
    ------
    :exc:`~libtmux.exc.TmuxCommandTimeout`
        If the listing exceeds its timeout.
    :exc:`~libtmux.exc.LibTmuxException`
        If the tmux command writes to stderr or exits nonzero, a value contains
        the field separator, or tmux still cuts rows short after the last repeat.
    TypeError
        When *timeout* is neither ``int``, ``float``, nor ``None``.
    ValueError
        When *timeout* is non-positive, ``NaN``, or infinite.

    Examples
    --------
    >>> from libtmux.neo import fetch_objs
    >>> objs = fetch_objs(server=server, list_cmd="list-sessions")
    >>> isinstance(objs, list)
    True
    >>> isinstance(objs[0], dict)
    True
    >>> 'session_id' in objs[0]
    True
    """
    effective_timeout = _resolve_timeout(timeout, server.timeout)
    tmux_version = str(get_version(tmux_bin=server.tmux_bin))
    fields, format_string = get_output_format(list_cmd, tmux_version)

    base_args: list[str] = []

    if list_extra_args is not None and isinstance(list_extra_args, Iterable):
        base_args.extend(list_extra_args)

    wrapped_filter: str | None = None
    if filter is not None:
        raw_filter = str(filter)
        wrapped_filter = _wrap_filter_for_format(raw_filter, tmux_version)
        if wrapped_filter is None:
            base_args.extend(
                ["-f", _TmuxTextArg(escape_trailing_separator(raw_filter))]
            )

    filtered = wrapped_filter is not None
    row_body = _build_framed_row_body(format_string, wrapped_filter, FORMAT_SEPARATOR)
    records = _run_framed_listing(
        list_cmd=list_cmd,
        fields=fields,
        row_body=row_body,
        base_args=base_args,
        filtered=filtered,
        sep=FORMAT_SEPARATOR,
        row_end=_ROW_END,
        effective_timeout=effective_timeout,
        run_cmd=lambda command, remaining: tmux_cmd(
            "-u",
            *server._socket_args(),
            *command,
            tmux_bin=server.tmux_bin,
            timeout=remaining,
        ),
        warn_logger=logger,
    )
    return [parse_output(record, list_cmd, tmux_version) for record in records]


def _is_target_not_found_error(stderr_text: str) -> bool:
    """Return True if tmux failed because the ``-t`` target does not exist.

    A live tmux server rejects an unknown target with ``can't find <kind>:
    <target>`` on stderr (``cmd_find_target`` in tmux's ``cmd-find.c``), for
    every object kind and every supported tmux version. Every *other* failure
    -- a stopped daemon, a missing socket, a permission error -- says something
    else, and stays a :exc:`~libtmux.exc.LibTmuxException`.

    This is the mirror image of :func:`libtmux.server._is_daemon_not_up_error`:
    together they answer "is the object gone, or is the server gone?" from the
    same stderr text.

    Parameters
    ----------
    stderr_text : str
        tmux's stderr, as carried by the raised
        :exc:`~libtmux.exc.LibTmuxException`.

    Returns
    -------
    bool
        True when the object named by ``-t`` does not exist on a reachable
        server.

    Examples
    --------
    >>> from libtmux.neo import _is_target_not_found_error
    >>> _is_target_not_found_error("can't find pane: %99")
    True
    >>> _is_target_not_found_error("can't find window: @99")
    True
    >>> _is_target_not_found_error("can't find session: $99")
    True

    A server that isn't there is a different answer:

    >>> _is_target_not_found_error("no server running on /tmp/tmux-1000/default")
    False
    >>> _is_target_not_found_error(
    ...     "error connecting to /tmp/tmux-1000/nope (No such file or directory)"
    ... )
    False
    """
    return "can't find " in stderr_text


def _best_winlink(rows: OutputsRaw) -> OutputRaw:
    """Pick the winlink row tmux would select.

    A ``list-windows`` listing enumerates :term:`winlinks <winlink>` --
    ``(session, index, window)`` edges -- not windows. ``link-window`` can attach
    one window to a session at several indexes at once, so the same
    ``window_id`` may appear on several rows, each with a different
    ``window_index``.

    tmux selects the current winlink when it contains the window, otherwise the
    first. ``#{window_active}`` identifies the current row, and the lowest
    ``window_index`` is tmux's first -- chosen explicitly here, so the caller
    need not pre-sort the rows.

    Parameters
    ----------
    rows : OutputsRaw
        Non-empty rows for one object id in one session. Order does not
        matter: the current winlink wins, otherwise the lowest
        ``window_index``.

    Returns
    -------
    OutputRaw
        The row naming the winlink tmux would act on.

    Examples
    --------
    One row is the whole answer:

    >>> from libtmux.neo import _best_winlink
    >>> _best_winlink([{"window_id": "@0", "window_index": "1"}])["window_index"]
    '1'

    A window linked into one session twice gives two rows. When the session is
    sitting on the higher-indexed link, that is the one tmux acts on:

    >>> _best_winlink([
    ...     {"window_id": "@0", "window_index": "1", "window_active": "0"},
    ...     {"window_id": "@0", "window_index": "5", "window_active": "1"},
    ... ])["window_index"]
    '5'

    When the session is sitting on some *other* window, neither link is current,
    and tmux falls back to the first:

    >>> _best_winlink([
    ...     {"window_id": "@0", "window_index": "1", "window_active": "0"},
    ...     {"window_id": "@0", "window_index": "5", "window_active": "0"},
    ... ])["window_index"]
    '1'

    The fallback reads the lowest index, not the first row, so a listing that
    happened to arrive high-index-first still answers tmux's first:

    >>> _best_winlink([
    ...     {"window_id": "@0", "window_index": "5", "window_active": "0"},
    ...     {"window_id": "@0", "window_index": "1", "window_active": "0"},
    ... ])["window_index"]
    '1'
    """
    if len(rows) == 1:
        return rows[0]

    for row in rows:
        if row.get("window_active") == "1":
            return row

    return min(rows, key=lambda row: int(row["window_index"]))


def fetch_obj(
    server: Server,
    obj_key: str,
    obj_id: str,
    list_cmd: ListCmd = "list-panes",
    list_extra_args: ListExtraArgs = None,
    *,
    timeout: float | _UnsetType | None = _UNSET,
) -> OutputRaw:
    """Fetch the single ``list-*`` row whose *obj_key* equals *obj_id*.

    A listing enumerates :term:`winlinks <winlink>`, so a window linked into one
    session at two indexes matches twice. :func:`_best_winlink` then picks the
    row tmux itself would act on, rather than whichever sorted last.

    Parameters
    ----------
    server : :class:`~libtmux.server.Server`
        The tmux server to query.
    obj_key : str
        Identity field to match, e.g. ``"pane_id"``.
    obj_id : str
        Value the identity field must equal, e.g. ``"%3"``.
    list_cmd : ListCmd
        tmux list subcommand to run.
    list_extra_args : ListExtraArgs, optional
        Extra arguments appended verbatim to the tmux command, e.g.
        ``("-t", "%3")`` to scope the listing to one object's parent.
    timeout : float or None, optional
        Positive finite seconds to wait for the listing command, or ``None``
        to wait indefinitely. When omitted, inherits :attr:`Server.timeout`.

        .. versionadded:: 0.70.0

    Returns
    -------
    OutputRaw
        The matching row, as a dict of tmux format fields.

    Raises
    ------
    :exc:`~libtmux.exc.TmuxCommandTimeout`
        When the listing command exceeds its timeout.
    :exc:`~libtmux.exc.TmuxObjectDoesNotExist`
        When the object does not exist -- whether tmux said so on stderr
        (``can't find pane: %99``, for a ``-t``-scoped listing) or the object
        simply never appeared in the rows.
    :exc:`~libtmux.exc.LibTmuxException`
        For every other tmux failure, notably an unreachable server.
    TypeError
        When *timeout* is neither ``int``, ``float``, nor ``None``.
    ValueError
        When *timeout* is non-positive, ``NaN``, or infinite.

    Examples
    --------
    >>> from libtmux.neo import fetch_obj
    >>> fetch_obj(
    ...     server=pane.server,
    ...     obj_key="pane_id",
    ...     obj_id=pane.pane_id,
    ...     list_cmd="list-panes",
    ...     list_extra_args=("-t", pane.pane_id),
    ... )["pane_id"] == pane.pane_id
    True

    A pane that does not exist on a live server is a
    :exc:`~libtmux.exc.TmuxObjectDoesNotExist`, not a bare tmux error:

    >>> from libtmux import exc
    >>> try:
    ...     fetch_obj(
    ...         server=pane.server,
    ...         obj_key="pane_id",
    ...         obj_id="%99999",
    ...         list_cmd="list-panes",
    ...         list_extra_args=("-t", "%99999"),
    ...     )
    ... except exc.TmuxObjectDoesNotExist as e:
    ...     print(e)
    Could not find pane_id=%99999 for list-panes ('-t', '%99999')
    """
    try:
        obj_formatters_filtered = fetch_objs(
            server=server,
            list_cmd=list_cmd,
            list_extra_args=list_extra_args,
            timeout=timeout,
        )
    except exc.TmuxCommandTimeout:
        raise
    except exc.LibTmuxException as e:
        # Scoped missing targets arrive on stderr; keep lookup semantics aligned.
        if not _is_target_not_found_error(str(e)):
            raise
        raise exc.TmuxObjectDoesNotExist(
            obj_key=obj_key,
            obj_id=obj_id,
            list_cmd=list_cmd,
            list_extra_args=list_extra_args,
        ) from e

    matches = [row for row in obj_formatters_filtered if row.get(obj_key) == obj_id]

    if not matches:
        raise exc.TmuxObjectDoesNotExist(
            obj_key=obj_key,
            obj_id=obj_id,
            list_cmd=list_cmd,
            list_extra_args=list_extra_args,
        )

    return _best_winlink(matches)
