"""Optional ``libvt`` terminal capture, control-mode sync, and input bridge.

Requires Python 3.12+ and the ``libtmux[vt]`` extra
(``pip install "libtmux[vt]"``). Importing :mod:`libtmux` or :mod:`libtmux.vt`
does not load ``libvt`` until a VT helper is called.

Note
----
This module is provisional while ``libvt`` is pre-``0.1`` and may evolve across
minor releases.
"""

from __future__ import annotations

import asyncio
import collections.abc
import contextlib
import importlib
import logging
import os
import shutil
import sys
import time
import typing as t
from dataclasses import dataclass

from libtmux import exc
from libtmux._compat import _UNSET, _UnsetType
from libtmux._internal.log_context import command_extra, object_extra
from libtmux._internal.support.capabilities import capability_since
from libtmux.common import (
    _raise_if_unusable_tmux,
    get_version_str,
    has_gte_version,
    raise_if_stderr,
)

if t.TYPE_CHECKING:
    import types
    from typing import Self

    from libvt.config import Limits, Policy, Profile
    from libvt.contrib.tmux.capture import TmuxCaptureResult
    from libvt.contrib.tmux.control import (
        TmuxCommandBlock,
        TmuxControlEvent,
        TmuxControlParser,
        TmuxPaneSync,
    )
    from libvt.contrib.tmux.window import TmuxWindowCaptureResult
    from libvt.input import InputEvent
    from libvt.terminal import (
        FlightRecorder,
        ScreenDelta,
        Snapshot,
        SyncToken,
        Terminal,
    )

    from libtmux.pane import Pane
    from libtmux.session import Session
    from libtmux.window import Window

logger = logging.getLogger(__name__)

_TERMINATE_TIMEOUT_SECONDS = 5.0
_READ_CHUNK_BYTES = 65_536


def _require_libvt() -> types.ModuleType:
    """Validate Python >= 3.12 and import :mod:`libvt` lazily."""
    if sys.version_info < (3, 12):
        msg = "VT integration requires Python 3.12 or later."
        raise RuntimeError(msg)
    try:
        return importlib.import_module("libvt")
    except ModuleNotFoundError as error:
        msg = (
            "libvt is required for VT integration; "
            'install with: pip install "libtmux[vt]"'
        )
        raise ModuleNotFoundError(msg) from error


def capture_pane_vt(
    pane: Pane,
    *,
    history_lines: int | None = None,
    include_saved_primary: bool = True,
    scrollback: int | None = None,
    profile: Profile | None = None,
    policy: Policy | None = None,
    limits: Limits | None = None,
    timeout: float | _UnsetType | None = _UNSET,
) -> TmuxCaptureResult:
    r"""Capture *pane* into a reconstructed ``TmuxCaptureResult``.

    Executes the single-batch ``display-message`` + ``capture-pane`` command
    built by ``build_tmux_capture_command()`` through :meth:`~libtmux.Server.cmd`,
    preserving socket path validation, command timeouts, structured ``DEBUG``
    logging, and trailing blank viewport rows.

    Parameters
    ----------
    pane : :class:`~libtmux.Pane`
        Target tmux pane.
    history_lines : int or None, optional
        Maximum scrollback lines above the viewport (``None`` for full history,
        ``0`` for viewport-only ``-S 0``, or ``N > 0`` for ``-S -N``).
    include_saved_primary : bool, default True
        Include ``capture-pane -a -q`` sections so saved primary scrollback is
        preserved while an alternate-screen TUI (``?1049``) is active.
    scrollback : int or None, optional
        Explicit scrollback line capacity for the reconstructed terminal;
        defaults to ``metadata.history_limit`` when ``None``.
    profile : Profile or None, optional
        Explicit terminal profile override; defaults to ``tmux_profile()`` for
        the server's ``tmux`` version.
    policy : Policy or None, optional
        Explicit security/reply policy override.
    limits : Limits or None, optional
        Explicit parser/buffer resource limits override.
    timeout : float or None, optional
        Subprocess timeout in seconds; inherits :attr:`~libtmux.Server.timeout`
        when omitted.

    Returns
    -------
    TmuxCaptureResult
        Reconstructed terminal, immutable snapshot, metadata, line flags, and
        capture completeness report.

    Raises
    ------
    ValueError
        When ``pane.pane_id`` is unset or *history_lines* is negative.
    TypeError
        When *history_lines* is not ``int`` or ``None``.
    :exc:`~libtmux.exc.LibTmuxException`
        When ``tmux`` reports an error (such as a missing pane).

    Examples
    --------
    >>> import pytest; _ = pytest.importorskip("libvt")  # doctest: +HIDE
    >>> import shlex, sys
    >>> from libvt.testing import serialize_vt_snapshot
    >>> from libtmux.test.retry import retry_until
    >>> from libtmux.vt import capture_pane_vt
    >>> cmd = (
    ...     "import sys; "
    ...     "sys.stdout.write('\\x1b[2J\\x1b[H\\x1b[1;36mINFO\\x1b[0m ok'); "
    ...     "sys.stdout.flush(); sys.stdin.read(1)"
    ... )
    >>> s = server.new_session(
    ...     session_name="fn-cap-vt",
    ...     x=12,
    ...     y=2,
    ...     window_command=f"{shlex.quote(sys.executable)} -u -c {shlex.quote(cmd)}",
    ... )
    >>> p = s.active_pane
    >>> assert p is not None
    >>> retry_until(lambda: "INFO" in capture_pane_vt(p, history_lines=0).snapshot.text)
    True
    >>> print(serialize_vt_snapshot(capture_pane_vt(p, history_lines=0).snapshot))
    size=12x2 cursor=(0,7,vis=True) alt=False modes=[]
    ┌────────────┐
    │INFO ok     │
    │            │
    └────────────┘
    styles:
      r0[0..4]: bold fg=cyan
    >>> _ = p.send_vt_input("enter")
    """
    _require_libvt()
    from libvt.config import DEFAULT_LIMITS
    from libvt.contrib.tmux.capture import build_tmux_capture_command
    from libvt.contrib.tmux.profile import TMUX_CAPTURE_POLICY, tmux_profile

    if pane.pane_id is None:
        msg = "Pane must have a pane_id to capture VT state"
        raise ValueError(msg)

    ver_str = get_version_str(pane.server.tmux_bin)
    cap_cmd = build_tmux_capture_command(
        pane.pane_id,
        tmux_version=ver_str,
        include_saved_primary=include_saved_primary,
        history_lines=history_lines,
    )
    proc = pane.server.cmd(*cap_cmd.argv, timeout=timeout)
    if proc.stderr:
        raise_if_stderr(proc, "capture-pane")

    eff_profile = tmux_profile(ver_str) if profile is None else profile
    eff_policy = TMUX_CAPTURE_POLICY if policy is None else policy
    eff_limits = DEFAULT_LIMITS if limits is None else limits
    return cap_cmd.parse(
        proc.stdout,
        scrollback=scrollback,
        profile=eff_profile,
        policy=eff_policy,
        limits=eff_limits,
    )


def capture_window_vt(
    window: Window,
    *,
    history_lines: int | None = 0,
    include_saved_primary: bool = False,
    scrollback: int | None = None,
    profile: Profile | None = None,
    policy: Policy | None = None,
    limits: Limits | None = None,
    timeout: float | _UnsetType | None = _UNSET,
) -> TmuxWindowCaptureResult:
    r"""Capture *window* and composite all visible panes into a ``Snapshot``.

    Queries live window geometry, border styles, and ``pane-border-format``
    via ``build_tmux_window_list_command()``, captures every pane in one
    command batch via ``build_tmux_window_capture_command()``, and composites
    pane cells, box-drawing dividers and junctions, ``pane-border-status``
    labels, and the active pane's cursor into a single window ``Snapshot``.

    Parameters
    ----------
    window : :class:`~libtmux.Window`
        Target tmux window.
    history_lines : int or None, default 0
        Maximum scrollback lines captured per pane (``0`` for viewport-only
        ``-S 0``, ``None`` for full history, or ``N > 0`` for ``-S -N``).
    include_saved_primary : bool, default False
        Include ``capture-pane -a -q`` sections on each pane so saved primary
        scrollback is available in ``result.panes[pane_id]``.
    scrollback : int or None, optional
        Explicit per-pane scrollback line capacity override.
    profile : Profile or None, optional
        Explicit terminal profile override; defaults to ``tmux_profile()`` for
        the server's ``tmux`` version.
    policy : Policy or None, optional
        Explicit security/reply policy override.
    limits : Limits or None, optional
        Explicit parser/buffer resource limits override.
    timeout : float or None, optional
        Subprocess timeout in seconds; inherits :attr:`~libtmux.Server.timeout`
        when omitted.

    Returns
    -------
    TmuxWindowCaptureResult
        Composited window ``snapshot``, per-pane ``panes`` mapping, parsed
        ``layout``, ``zoomed`` state, and ``layout_stable`` check.

    Raises
    ------
    ValueError
        When ``window.window_id`` is unset or *history_lines* is negative.
    TypeError
        When *history_lines* is not ``int`` or ``None``.
    :exc:`~libtmux.exc.LibTmuxException`
        When ``tmux`` reports an error (such as a missing window).

    Examples
    --------
    >>> import pytest; _ = pytest.importorskip("libvt")  # doctest: +HIDE
    >>> import shlex, sys
    >>> from libvt.testing import serialize_vt_snapshot
    >>> from libtmux.constants import PaneDirection
    >>> from libtmux.test.retry import retry_until
    >>> from libtmux.vt import capture_window_vt
    >>> py = shlex.quote(sys.executable)
    >>> left_cmd = (
    ...     "import sys; "
    ...     "sys.stdout.write('\\x1b[2J\\x1b[H\\x1b[1;36mapi\\x1b[0m\\r\\nok'); "
    ...     "sys.stdout.flush(); sys.stdin.read(1)"
    ... )
    >>> right_cmd = (
    ...     "import sys; "
    ...     "sys.stdout.write('\\x1b[2J\\x1b[H\\x1b[32mworker\\x1b[0m\\r\\nidle'); "
    ...     "sys.stdout.flush(); sys.stdin.read(1)"
    ... )
    >>> s = server.new_session(
    ...     session_name="fn-win-vt",
    ...     x=15,
    ...     y=3,
    ...     window_command=f"{py} -u -c {shlex.quote(left_cmd)}",
    ... )
    >>> w = s.active_window
    >>> _ = w.set_option("pane-border-style", "default")
    >>> _ = w.set_option("pane-active-border-style", "fg=green")
    >>> p_right = w.split(
    ...     direction=PaneDirection.Right,
    ...     attach=True,
    ...     shell=f"{py} -u -c {shlex.quote(right_cmd)}",
    ...     size=7,
    ... )
    >>> def _ready() -> bool:
    ...     txt = capture_window_vt(w).snapshot.text
    ...     return "ok" in txt and "idle" in txt
    >>> retry_until(_ready)
    True
    >>> print(serialize_vt_snapshot(capture_window_vt(w).snapshot))
    size=15x3 cursor=(1,12,vis=True) alt=False modes=[]
    ┌───────────────┐
    │api    │worker │
    │ok     │idle   │
    │       │       │
    └───────────────┘
    styles:
      r0[0..3]: bold fg=cyan
      r0[8..14]: fg=green
      r2[7..8]: fg=green
    >>> for p in w.panes:
    ...     _ = p.send_vt_input("enter")
    """
    _require_libvt()
    from libvt.config import DEFAULT_LIMITS
    from libvt.contrib.tmux.profile import TMUX_CAPTURE_POLICY, tmux_profile
    from libvt.contrib.tmux.window import (
        build_tmux_window_capture_command,
        build_tmux_window_list_command,
    )

    if window.window_id is None:
        msg = "Window must have a window_id to capture VT state"
        raise ValueError(msg)
    if history_lines is not None:
        if isinstance(history_lines, bool) or not isinstance(history_lines, int):
            msg = (
                f"history_lines must be int or None, got {type(history_lines).__name__}"
            )
            raise TypeError(msg)
        if history_lines < 0:
            msg = f"history_lines must be >= 0, got {history_lines}"
            raise ValueError(msg)

    ver_str = get_version_str(window.server.tmux_bin)
    list_cmd = build_tmux_window_list_command(window.window_id)
    list_proc = window.server.cmd(*list_cmd.argv, timeout=timeout)
    if list_proc.stderr:
        raise_if_stderr(list_proc, "list-panes")
    layout = list_cmd.parse(list_proc.stdout)

    cap_cmd = build_tmux_window_capture_command(
        layout,
        tmux_version=ver_str,
        include_saved_primary=include_saved_primary,
        history_lines=history_lines,
    )
    cap_proc = window.server.cmd(*cap_cmd.argv, timeout=timeout)
    if cap_proc.stderr:
        raise_if_stderr(cap_proc, "capture-pane")

    eff_profile = tmux_profile(ver_str) if profile is None else profile
    eff_policy = TMUX_CAPTURE_POLICY if policy is None else policy
    eff_limits = DEFAULT_LIMITS if limits is None else limits
    return cap_cmd.parse(
        cap_proc.stdout,
        scrollback=scrollback,
        profile=eff_profile,
        policy=eff_policy,
        limits=eff_limits,
    )


def _encode_for_terminal_target(
    event: InputEvent | str,
    target: Terminal | Snapshot | TmuxCaptureResult | VtPaneHandle,
) -> bytes:
    """Encode *event* against *target*'s active modes and keyboard state."""
    from libvt.contrib.tmux.capture import TmuxCaptureResult
    from libvt.input import KeyEvent, encode_input
    from libvt.modes import ModeState
    from libvt.terminal import Terminal

    ev = KeyEvent.parse(event) if isinstance(event, str) else event
    unwrapped = (
        target.terminal
        if isinstance(target, (TmuxCaptureResult, VtPaneHandle))
        else target
    )
    if isinstance(unwrapped, Terminal):
        encoded = unwrapped.encode(ev)
    else:
        encoded = encode_input(
            ev,
            modes=ModeState(set(unwrapped.modes)),
            active_is_alt=unwrapped.active_is_alt,
        )
    assert isinstance(encoded, bytes)
    return encoded


def send_pane_vt_input(
    pane: Pane,
    event: InputEvent | str,
    *,
    terminal: Terminal | Snapshot | TmuxCaptureResult | VtPaneHandle | None = None,
    timeout: float | _UnsetType | None = _UNSET,
) -> bytes:
    """Encode *event* for *pane*'s active VT modes and send via ``send-keys -H``.

    Parameters
    ----------
    pane : :class:`~libtmux.Pane`
        Target tmux pane.
    event : InputEvent or str
        Structured ``KeyEvent``, ``MouseEvent``, ``FocusEvent``, or
        ``PasteEvent``, or a key chord string parsed via ``KeyEvent.parse()``
        (for example ``"up"``, ``"ctrl+c"``, ``"shift+tab"``).
    terminal : Terminal, Snapshot, TmuxCaptureResult, VtPaneHandle, or None
        Pre-captured or live terminal state: ``Terminal``,
        ``TmuxCaptureResult``, and ``VtPaneHandle`` supply active DEC modes,
        ``modifyOtherKeys``, Kitty keyboard flags, and ``?1016`` cell pixel
        dimensions, while ``Snapshot`` supplies active DEC modes and
        alternate-screen state. When ``None``, captures viewport metadata from
        *pane* first (``history_lines=0``).
    timeout : float or None, optional
        Subprocess timeout in seconds; inherits :attr:`~libtmux.Server.timeout`
        when omitted.

    Returns
    -------
    bytes
        Exact wire bytes sent to the pane (``b""`` when suppressed by active
        modes, such as an unreported mouse move).

    Raises
    ------
    :exc:`~libtmux.exc.VersionTooLow`
        When *terminal* is ``None`` and *event* is a ``PasteEvent`` on
        ``tmux < 3.7`` or a ``FocusEvent`` on ``tmux < 3.8``, where one-shot
        format metadata does not expose the corresponding mode flag.
    """
    _require_libvt()
    from libvt.input import FocusEvent, PasteEvent

    if pane.pane_id is None:
        msg = "Pane must have a pane_id to send VT input"
        raise ValueError(msg)

    if terminal is None:
        if isinstance(event, PasteEvent):
            paste_since = capability_since("bracket-paste-format")
            if not has_gte_version(paste_since, tmux_bin=pane.server.tmux_bin):
                msg = (
                    f"one-shot PasteEvent requires tmux {paste_since}+; "
                    "pass terminal= from observe_vt()"
                )
                raise exc.VersionTooLow(msg)
        elif isinstance(event, FocusEvent):
            focus_since = capability_since("pane-private-modes-format")
            if not has_gte_version(focus_since, tmux_bin=pane.server.tmux_bin):
                msg = (
                    f"one-shot FocusEvent requires tmux {focus_since}+; "
                    "pass terminal= from observe_vt()"
                )
                raise exc.VersionTooLow(msg)

    eff_target: Terminal | Snapshot | TmuxCaptureResult | VtPaneHandle = (
        capture_pane_vt(
            pane,
            history_lines=0,
            include_saved_primary=False,
            timeout=timeout,
        ).terminal
        if terminal is None
        else terminal
    )
    payload = _encode_for_terminal_target(event, eff_target)
    for offset in range(0, len(payload), 900):
        chunk = payload[offset : offset + 900]
        proc = pane.cmd(
            "send-keys",
            "-H",
            *(f"{b:02x}" for b in chunk),
            timeout=timeout,
        )
        raise_if_stderr(proc, "send-keys")
        if proc.returncode != 0:
            msg = f"send-keys exited with status {proc.returncode}"
            raise exc.LibTmuxException(msg, subcommand="send-keys")
    return payload


class VtPaneHandle:
    """Live-synchronized VT view of one ``tmux`` pane on :class:`VtSessionObserver`.

    Attributes
    ----------
    pane_id : str
        Target ``%<id>`` pane identifier.
    sync : TmuxPaneSync
        Underlying sans-I/O two-phase pane synchronization state machine.
    recorder : FlightRecorder
        Bounded raw-byte ring buffer capturing recent ``%output`` bytes for
        timeout diagnostics.
    """

    def __init__(
        self,
        observer: VtSessionObserver,
        pane_id: str,
        sync: TmuxPaneSync,
    ) -> None:
        from libvt.terminal import FlightRecorder

        self._observer = observer
        self.pane_id = pane_id
        self.sync = sync
        self.recorder: FlightRecorder = FlightRecorder()

    @property
    def terminal(self) -> Terminal:
        """Return the live passive-observer ``Terminal``."""
        term = self.sync.terminal
        if term is None:
            msg = f"Pane {self.pane_id} has not completed initial attach"
            raise RuntimeError(msg)
        return term

    @property
    def capture_result(self) -> TmuxCaptureResult:
        """Return the latest baseline or resync ``TmuxCaptureResult``."""
        res = self.sync.capture_result
        if res is None:
            msg = f"Pane {self.pane_id} has no completed capture result"
            raise RuntimeError(msg)
        return res

    def snapshot(self) -> Snapshot:
        """Capture an immutable point-in-time ``Snapshot``."""
        return self.terminal.snapshot()

    def sync_token(self) -> SyncToken:
        """Return an opaque watermark token for :meth:`changes_since`."""
        return self.terminal.sync_token()

    def changes_since(self, token: SyncToken) -> ScreenDelta:
        """Compute dirty-row or full-resync delta since *token*."""
        return self.terminal.changes_since(token)

    async def wait_until(
        self,
        predicate: collections.abc.Callable[[Snapshot], object] | str,
        *,
        timeout: float = 5.0,
        sync_timeout: float = 1.0,
    ) -> Snapshot:
        """Wait until *predicate* matches on ``terminal.committed`` and return it.

        Parameters
        ----------
        predicate : Callable[[Snapshot], object] or str
            Condition evaluated on the tear-free committed ``Snapshot`` after
            each batch of control-mode events, or a plain substring checked
            against ``snapshot.text``.
        timeout : float, default 5.0
            Maximum seconds to wait before raising :exc:`TimeoutError` with a
            boxed visual render and flight-recorder diagnostic.
        sync_timeout : float, default 1.0
            Maximum seconds to hold a stalled ``?2026`` synchronized-output
            frame before expiring the hold automatically.

        Returns
        -------
        Snapshot
            Tear-free committed snapshot that satisfied *predicate*.

        Raises
        ------
        TimeoutError
            When *timeout* elapses before *predicate* returns a truthy value.
        :exc:`~libtmux.exc.LibTmuxException`
            When the underlying ``tmux -C`` client exits before *predicate*
            matches.
        """
        from libvt.codec import format_explain
        from libvt.testing import format_flight_recorder, format_screen_box

        check: collections.abc.Callable[[Snapshot], object] = (
            (lambda snap: predicate in snap.text)
            if isinstance(predicate, str)
            else predicate
        )
        deadline = time.monotonic() + timeout
        sync_started_at: float | None = None
        sync_gen_tracked: int | None = None
        async with self._observer._cond:
            while True:
                term = self.terminal
                now = time.monotonic()
                if term.synchronized:
                    cur_gen = term.committed_generation
                    assert isinstance(cur_gen, int)
                    if sync_gen_tracked != cur_gen or sync_started_at is None:
                        sync_gen_tracked = cur_gen
                        sync_started_at = now
                    elif now - sync_started_at >= sync_timeout:
                        term.expire_synchronized_output()
                        sync_started_at = None
                        sync_gen_tracked = None
                else:
                    sync_started_at = None
                    sync_gen_tracked = None

                snap = term.committed
                if check(snap):
                    return snap
                self._observer._raise_if_closed()

                remaining = deadline - now
                if remaining <= 0:
                    if term.synchronized:
                        term.expire_synchronized_output()
                        snap = term.committed
                        if check(snap):
                            return snap
                    break
                wait_slice = (
                    min(remaining, max(0.0, sync_started_at + sync_timeout - now))
                    if (term.synchronized and sync_started_at is not None)
                    else remaining
                )
                with contextlib.suppress(TimeoutError):
                    async with asyncio.timeout(wait_slice):
                        await self._observer._cond.wait()

        self.terminal.expire_synchronized_output()
        box = format_screen_box(self.terminal)
        recorder = format_flight_recorder(self.terminal)
        if self.recorder.total_bytes > 0:
            tail = self.recorder.tail(256)
            extra = [
                f"  recent_bytes ({len(tail)}/{self.recorder.total_bytes}B): {tail!r}"
            ]
            explained = format_explain(tail)
            if explained:
                extra.extend(f"    {ln}" for ln in explained.splitlines()[-12:])
            recorder = f"{recorder}\n" + "\n".join(extra)
        msg = (
            f"Timed out after {timeout}s waiting on pane {self.pane_id}:\n"
            f"{box}\n{recorder}"
        )
        raise TimeoutError(msg)

    async def resync(self, *, timeout: float = 5.0) -> TmuxCaptureResult:
        """Trigger an explicit two-phase resynchronization in place.

        Preserves ``handle.terminal`` object identity while advancing its epoch
        so held ``SyncToken`` watermarks report ``full_resync=True``.
        """
        return await self._observer._resync_pane(self.pane_id, timeout=timeout)

    async def send_input(
        self,
        event: InputEvent | str,
        *,
        timeout: float = 5.0,
    ) -> bytes:
        """Encode *event* for :attr:`terminal` modes and send over ``tmux -C``."""
        payload = _encode_for_terminal_target(event, self.terminal)
        for offset in range(0, len(payload), 900):
            chunk = payload[offset : offset + 900]
            hex_bytes = " ".join(f"{b:02x}" for b in chunk)
            await self._observer._execute_command(
                f"send-keys -H -t '{self.pane_id}' {hex_bytes}",
                timeout=timeout,
            )
        return payload


_FutureT = t.TypeVar("_FutureT")


def _silence_orphan_future(fut: asyncio.Future[_FutureT]) -> None:
    """Mark background-shielded future exceptions retrieved if outer wait cancelled."""
    if not fut.cancelled():
        fut.exception()


@dataclass(slots=True)
class _CommandOp:
    marker: bytes
    command_line: str
    future: asyncio.Future[TmuxCommandBlock] | None


class VtSessionObserver:
    """Async ``tmux -C`` client multiplexing :class:`VtPaneHandle` observers.

    Spawns ``tmux -C attach-session`` with raw ``bytes`` pipes so multi-byte
    UTF-8 sequences split across ``%output`` notifications are reassembled
    losslessly by ``TmuxControlParser``.

    Attributes
    ----------
    session : :class:`~libtmux.Session`
        Session attached by this ``tmux -C`` client.
    history_lines : int or None
        Default scrollback line bound for panes watched on this observer.
    scrollback : int
        Default scrollback capacity in lines for panes watched on this observer.
    ignore_size : bool
        Whether ``-f ignore-size`` is passed to ``attach-session``.
    """

    def __init__(
        self,
        session: Session,
        *,
        history_lines: int | None = None,
        scrollback: int = 2_000,
        ignore_size: bool = True,
        profile: Profile | None = None,
        policy: Policy | None = None,
        limits: Limits | None = None,
    ) -> None:
        _require_libvt()
        if session.session_id is None:
            msg = "Session must have a session_id to observe VT state"
            raise ValueError(msg)
        self.session = session
        self.history_lines = history_lines
        self.scrollback = scrollback
        self.ignore_size = ignore_size
        self._profile = profile
        self._policy = policy
        self._limits = limits

        self._cond = asyncio.Condition()
        self._proc: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._stderr_chunks: list[bytes] = []
        self._stderr_bytes: int = 0
        self._parser: TmuxControlParser | None = None
        self._handles: dict[str, VtPaneHandle] = {}
        self._attach_future: asyncio.Future[None] | None = None
        self._active_command: _CommandOp | None = None
        self._pending_commands: dict[bytes, _CommandOp] = {}
        self._pane_futures: dict[str, list[asyncio.Future[TmuxCaptureResult]]] = {}
        self._close_error: exc.LibTmuxException | None = None
        self._attached: bool = False
        self._closed: bool = False
        self._tmux_version_str: str = ""
        self._log_extra: dict[str, object] = {}

    async def __aenter__(self) -> Self:
        """Spawn the raw-byte ``tmux -C`` client and start its event reader."""
        from libvt.contrib.tmux.control import TmuxControlParser

        assert self.session.session_id is not None
        server = self.session.server
        resolved = server.tmux_bin or shutil.which("tmux")
        if not resolved:
            msg = "tmux executable not found on PATH"
            raise exc.TmuxCommandNotFound(msg)

        self._tmux_version_str = get_version_str(server.tmux_bin)
        size_flags = ["-f", "ignore-size"] if self.ignore_size else []
        cmd = [
            resolved,
            *server._socket_args(),
            "-C",
            "attach-session",
            *size_flags,
            "-t",
            self.session.session_id,
        ]
        if logger.isEnabledFor(logging.DEBUG):
            self._log_extra = {
                **command_extra(cmd),
                **object_extra(
                    "attach-session",
                    socket=server.socket_path or server.socket_name,
                    session=self.session.session_id,
                ),
            }
            logger.debug("vt control client started", extra=self._log_extra)

        try:
            self._proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as error:
            _raise_if_unusable_tmux(error)
            raise

        loop = asyncio.get_running_loop()
        self._parser = TmuxControlParser()
        self._attach_future = asyncio.Future[None](loop=loop)
        self._attach_future.add_done_callback(_silence_orphan_future)
        self._close_error = None
        self._attached = False
        self._closed = False
        self._stderr_chunks = []
        self._stderr_bytes = 0
        self._stderr_task = asyncio.create_task(self._drain_stderr())
        self._reader_task = asyncio.create_task(self._read_loop())
        try:
            await self._wait_until_attached()
        except BaseException:
            await self.aclose()
            raise
        return self

    async def _wait_until_attached(self) -> None:
        assert self._attach_future is not None
        async with asyncio.timeout(_TERMINATE_TIMEOUT_SECONDS):
            await asyncio.shield(self._attach_future)

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: types.TracebackType | None,
    ) -> None:
        """Close the ``tmux -C`` client and reap its subprocess."""
        await self.aclose()

    def _fail_pending_ops(self, error: exc.LibTmuxException) -> None:
        if self._close_error is None:
            self._close_error = error
        self._closed = True
        if self._attach_future is not None and not self._attach_future.done():
            self._attach_future.set_exception(self._close_error)
        if self._active_command is not None:
            if (
                self._active_command.future is not None
                and not self._active_command.future.done()
            ):
                self._active_command.future.set_exception(self._close_error)
            self._active_command = None
        pending_cmds = list(self._pending_commands.values())
        self._pending_commands.clear()
        for op in pending_cmds:
            if op.future is not None and not op.future.done():
                op.future.set_exception(self._close_error)
        pane_futs = list(self._pane_futures.items())
        self._pane_futures.clear()
        for pane_id, futures in pane_futs:
            handle = self._handles.get(pane_id)
            if handle is not None and handle.sync.terminal is None:
                self._handles.pop(pane_id, None)
            for fut in futures:
                if not fut.done():
                    fut.set_exception(self._close_error)

    def _resolve_pane_futures(self, pane_id: str, result: TmuxCaptureResult) -> None:
        futures = self._pane_futures.pop(pane_id, ())
        for fut in futures:
            if not fut.done():
                fut.set_result(result)

    def _fail_pane_futures(self, pane_id: str, error: exc.LibTmuxException) -> None:
        futures = self._pane_futures.pop(pane_id, ())
        for fut in futures:
            if not fut.done():
                fut.set_exception(error)

    def _discard_pane_future(
        self,
        pane_id: str,
        fut: asyncio.Future[TmuxCaptureResult],
    ) -> None:
        futures = self._pane_futures.get(pane_id)
        if futures is None:
            return
        with contextlib.suppress(ValueError):
            futures.remove(fut)
        if not futures:
            self._pane_futures.pop(pane_id, None)

    async def aclose(self) -> None:
        """Shut down the ``tmux -C`` subprocess and wake any waiting callers."""
        proc = self._proc
        if proc is None:
            return
        self._proc = None
        self._fail_pending_ops(exc.LibTmuxException("tmux -C control client closed"))
        for handle in self._handles.values():
            if handle.sync.terminal is not None:
                handle.sync.terminal.expire_synchronized_output()

        if proc.stdin is not None:
            proc.stdin.close()
            with contextlib.suppress(OSError, BrokenPipeError, ConnectionResetError):
                await proc.stdin.wait_closed()

        if self._reader_task is not None:
            self._reader_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._reader_task
            self._reader_task = None

        if self._stderr_task is not None:
            self._stderr_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._stderr_task
            self._stderr_task = None

        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=_TERMINATE_TIMEOUT_SECONDS)
            except TimeoutError:
                logger.warning(
                    "vt control client killed after timeout",
                    extra=self._log_extra,
                )
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()

        async with self._cond:
            self._cond.notify_all()

    def _raise_if_closed(self) -> None:
        if self._closed:
            if self._close_error is not None:
                raise self._close_error
            msg = "tmux -C control client closed"
            raise exc.LibTmuxException(msg)

    async def _write_line(self, command_line: str) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None or self._closed:
            self._raise_if_closed()
            msg = "tmux -C control client is not running"
            raise exc.LibTmuxException(msg)
        try:
            proc.stdin.write(command_line.encode("ascii") + b"\n")
            await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError, OSError) as error:
            err = self._close_error or exc.LibTmuxException(
                f"tmux -C control pipe closed: {error}"
            )
            self._fail_pending_ops(err)
            raise err from error

    async def _send_command(
        self,
        command_line: str,
        *,
        future: asyncio.Future[TmuxCommandBlock] | None,
    ) -> None:
        self._raise_if_closed()
        marker_str = f"__LIBTMUX_CMD_{os.urandom(16).hex()}__"
        marker = marker_str.encode("ascii")
        op = _CommandOp(marker=marker, command_line=command_line, future=future)
        self._pending_commands[marker] = op
        try:
            await self._write_line(f"display-message -p {marker_str}\n{command_line}")
        except exc.LibTmuxException:
            self._pending_commands.pop(marker, None)
            raise

    async def _execute_command(
        self,
        command_line: str,
        *,
        timeout: float,
    ) -> TmuxCommandBlock:
        from libvt.contrib.tmux.control import TmuxCommandBlock

        self._raise_if_closed()
        loop = asyncio.get_running_loop()
        fut = asyncio.Future[TmuxCommandBlock](loop=loop)
        fut.add_done_callback(_silence_orphan_future)
        await self._send_command(command_line, future=fut)
        async with asyncio.timeout(timeout):
            return await asyncio.shield(fut)

    async def watch_pane(
        self,
        pane: Pane | str,
        *,
        history_lines: int | None = None,
        scrollback: int | None = None,
        timeout: float = 5.0,
    ) -> VtPaneHandle:
        """Attach to *pane* on this ``tmux -C`` client and wait until ``LIVE``.

        Parameters
        ----------
        pane : :class:`~libtmux.Pane` or str
            Target :class:`~libtmux.Pane` or ``"%<id>"`` pane ID string.
        history_lines : int or None, optional
            Per-pane scrollback line bound override; defaults to
            :attr:`VtSessionObserver.history_lines`.
        scrollback : int or None, optional
            Per-pane scrollback capacity override; defaults to
            :attr:`VtSessionObserver.scrollback`.
        timeout : float, default 5.0
            Maximum seconds to complete the two-phase pause + capture + continue
            handshake.

        Returns
        -------
        :class:`VtPaneHandle`
            Live-synchronized handle whose ``terminal`` updates automatically.
        """
        from libvt.contrib.tmux.capture import TmuxCaptureResult
        from libvt.contrib.tmux.control import TmuxAttachPhase, TmuxPaneSync

        self._raise_if_closed()
        pane_id = pane if isinstance(pane, str) else pane.pane_id
        if pane_id is None:
            msg = "Pane must have a pane_id to watch"
            raise ValueError(msg)

        handle = self._handles.get(pane_id)
        if handle is not None and handle.sync.phase == TmuxAttachPhase.LIVE:
            return handle

        start_batch = False
        if handle is None:
            eff_hist = self.history_lines if history_lines is None else history_lines
            eff_sb = self.scrollback if scrollback is None else scrollback
            sync = TmuxPaneSync(
                pane_id,
                tmux_version=self._tmux_version_str,
                scrollback=eff_sb,
                history_lines=eff_hist,
                profile=self._profile,
                policy=self._policy,
                limits=self._limits,
            )
            handle = VtPaneHandle(self, pane_id, sync)
            self._handles[pane_id] = handle
            start_batch = True
        elif handle.sync.phase not in (
            TmuxAttachPhase.PAUSING,
            TmuxAttachPhase.CAPTURING,
            TmuxAttachPhase.CHECKING_SCOPE,
        ):
            start_batch = True

        loop = asyncio.get_running_loop()
        fut = asyncio.Future[TmuxCaptureResult](loop=loop)
        fut.add_done_callback(_silence_orphan_future)
        self._pane_futures.setdefault(pane_id, []).append(fut)
        if start_batch:
            try:
                cmd = handle.sync.begin_attach()
            except Exception as error:
                self._discard_pane_future(pane_id, fut)
                if handle.sync.terminal is None:
                    self._handles.pop(pane_id, None)
                msg = str(error)
                raise exc.LibTmuxException(msg) from error
            try:
                await self._write_line(cmd)
            except BaseException:
                self._discard_pane_future(pane_id, fut)
                if handle.sync.terminal is None:
                    self._handles.pop(pane_id, None)
                raise
        try:
            async with asyncio.timeout(timeout):
                await asyncio.shield(fut)
        finally:
            if not fut.done():
                self._discard_pane_future(pane_id, fut)
        return handle

    async def snapshot_window(
        self,
        window: Window | str,
        *,
        watch_missing: bool = True,
        timeout: float = 5.0,
    ) -> Snapshot:
        """Composite a multi-pane *window* ``Snapshot`` over ``tmux -C``.

        Queries live window layout, border styles, and ``pane-border-format``
        on this control client and composites tear-free ``committed`` snapshots
        from watched :class:`VtPaneHandle` instances.

        Parameters
        ----------
        window : :class:`~libtmux.Window` or str
            Target :class:`~libtmux.Window` or ``"@<id>"`` window ID string.
        watch_missing : bool, default True
            Automatically attach any panes in *window* not yet watched on this
            observer before compositing.
        timeout : float, default 5.0
            Maximum seconds for layout queries and any initial pane handshakes.

        Returns
        -------
        Snapshot
            Composited window ``Snapshot`` with pane cells, borders, junctions,
            ``pane-border-status``, and active-pane cursor.
        """
        from libvt.contrib.tmux.control import TmuxAttachPhase
        from libvt.contrib.tmux.profile import tmux_profile
        from libvt.contrib.tmux.window import (
            TMUX_WINDOW_METADATA_FORMAT,
            TMUX_WINDOW_PANE_FORMAT,
            TmuxPaneSource,
            TmuxWindowLayout,
            composite_tmux_window,
        )

        self._raise_if_closed()
        window_id = window if isinstance(window, str) else window.window_id
        if window_id is None:
            msg = "Window must have a window_id to snapshot"
            raise ValueError(msg)
        if (
            not window_id.startswith("@")
            or not window_id[1:].isascii()
            or not window_id[1:].isdigit()
        ):
            msg = f"window_id must be '@<ascii_digits>', got {window_id!r}"
            raise ValueError(msg)

        pane_prefix = "__LIBTMUX_WIN_PANE__:"
        async with asyncio.timeout(timeout):
            win_block = await self._execute_command(
                f"display-message -p -t '{window_id}' '{TMUX_WINDOW_METADATA_FORMAT}'",
                timeout=timeout,
            )
            panes_block = await self._execute_command(
                f"list-panes -t '{window_id}' -F "
                f"'{pane_prefix}{TMUX_WINDOW_PANE_FORMAT}'",
                timeout=timeout,
            )
            win_raw = b"\n".join(win_block.lines).decode("utf-8", errors="replace")
            pane_raws: list[str] = []
            for raw_ln in panes_block.lines:
                ln = raw_ln.decode("utf-8", errors="replace")
                if ln.startswith(pane_prefix):
                    pane_raws.append(ln[len(pane_prefix) :])
                elif pane_raws:
                    pane_raws[-1] = f"{pane_raws[-1]}\n{ln}"
            layout = TmuxWindowLayout.from_format_lines(win_raw, pane_raws)

            sources: dict[str, TmuxPaneSource] = {}
            for wp in layout.panes:
                handle = self._handles.get(wp.pane_id)
                if (
                    handle is None or handle.sync.phase != TmuxAttachPhase.LIVE
                ) and watch_missing:
                    handle = await self.watch_pane(wp.pane_id, timeout=timeout)
                if handle is not None and handle.sync.terminal is not None:
                    sources[wp.pane_id] = handle.terminal.committed

        eff_profile = (
            tmux_profile(self._tmux_version_str)
            if self._profile is None
            else self._profile
        )
        return composite_tmux_window(
            layout,
            sources,
            tmux_version=self._tmux_version_str,
            profile=eff_profile,
        )

    async def _resync_pane(
        self,
        pane_id: str,
        *,
        timeout: float = 5.0,
    ) -> TmuxCaptureResult:
        from libvt.contrib.tmux.capture import TmuxCaptureResult

        self._raise_if_closed()
        handle = self._handles.get(pane_id)
        if handle is None:
            msg = f"Pane {pane_id} is not watched by this observer"
            raise KeyError(msg)
        loop = asyncio.get_running_loop()
        fut = asyncio.Future[TmuxCaptureResult](loop=loop)
        fut.add_done_callback(_silence_orphan_future)
        self._pane_futures.setdefault(pane_id, []).append(fut)
        try:
            cmd = handle.sync.resync()
        except Exception as error:
            self._discard_pane_future(pane_id, fut)
            msg = str(error)
            raise exc.LibTmuxException(msg) from error
        try:
            await self._write_line(cmd)
        except BaseException:
            self._discard_pane_future(pane_id, fut)
            raise
        try:
            async with asyncio.timeout(timeout):
                return await asyncio.shield(fut)
        finally:
            if not fut.done():
                self._discard_pane_future(pane_id, fut)

    async def _dispatch_event(self, event: TmuxControlEvent) -> None:
        from libvt.contrib.tmux.control import (
            TmuxAttachPhase,
            TmuxCommandBlock,
            TmuxExit,
            TmuxExtendedOutput,
            TmuxOutput,
        )

        if isinstance(event, TmuxExit):
            reason = (
                f"tmux -C exited: {event.reason}" if event.reason else "tmux -C exited"
            )
            self._fail_pending_ops(exc.LibTmuxException(reason))
            return

        if isinstance(event, TmuxCommandBlock):
            if not self._attached:
                self._attached = True
                if event.is_error:
                    msg = b"\n".join(event.lines).decode("utf-8", errors="replace")
                    err = exc.LibTmuxException(msg or "tmux -C attach-session failed")
                    self._fail_pending_ops(err)
                    return
                if self._attach_future is not None and not self._attach_future.done():
                    self._attach_future.set_result(None)
                return

            if event.flags != 1:
                return

            if self._active_command is not None:
                cmd_op = self._active_command
                self._active_command = None
                if event.is_error:
                    msg = (
                        b"\n".join(event.lines).decode("utf-8", errors="replace")
                        or "tmux -C command failed"
                    )
                    if cmd_op.future is not None and not cmd_op.future.done():
                        cmd_op.future.set_exception(exc.LibTmuxException(msg))
                elif cmd_op.future is not None and not cmd_op.future.done():
                    cmd_op.future.set_result(event)
                return

            if (
                not event.is_error
                and not event.truncated
                and len(event.lines) == 1
                and event.lines[0] in self._pending_commands
            ):
                self._active_command = self._pending_commands.pop(event.lines[0])
                return

        if isinstance(event, (TmuxOutput, TmuxExtendedOutput)):
            out_handle = self._handles.get(event.pane_id)
            if out_handle is not None:
                out_handle.recorder.record(event.data)

        follow_ups: list[str] = []
        resume_panes: list[str] = []
        for pane_id, handle in list(self._handles.items()):
            prev_phase = handle.sync.phase
            try:
                follow_up = handle.sync.handle_event(event)
            except Exception as error:
                err = exc.LibTmuxException(str(error))
                if handle.sync.terminal is None:
                    self._handles.pop(pane_id, None)
                self._fail_pane_futures(pane_id, err)
                if prev_phase == TmuxAttachPhase.CAPTURING:
                    resume_panes.append(pane_id)
                continue

            if follow_up is not None:
                follow_ups.append(follow_up)

            phase = handle.sync.phase
            if phase == TmuxAttachPhase.LIVE and pane_id in self._pane_futures:
                self._resolve_pane_futures(pane_id, handle.capture_result)
            elif phase == TmuxAttachPhase.OUT_OF_SCOPE:
                if handle.sync.terminal is None:
                    self._handles.pop(pane_id, None)
                if pane_id in self._pane_futures:
                    self._fail_pane_futures(
                        pane_id,
                        exc.LibTmuxException(
                            f"Pane {pane_id} is outside observer session "
                            f"{self.session.session_id}"
                        ),
                    )

        for cmd in follow_ups:
            await self._write_line(cmd)
        for pane_id in resume_panes:
            await self._send_command(
                f"refresh-client -A '{pane_id}:continue'",
                future=None,
            )

    async def _drain_stderr(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        while True:
            chunk = await proc.stderr.read(4096)
            if not chunk:
                break
            if self._stderr_bytes < 8192:
                take = chunk[: 8192 - self._stderr_bytes]
                self._stderr_chunks.append(take)
                self._stderr_bytes += len(take)

    async def _read_loop(self) -> None:
        proc = self._proc
        parser = self._parser
        if proc is None or proc.stdout is None or parser is None:
            return
        close_err: exc.LibTmuxException | None = None
        try:
            while True:
                chunk = await proc.stdout.read(_READ_CHUNK_BYTES)
                if not chunk:
                    break
                events = parser.feed(chunk)
                if not events:
                    continue
                for ev in events:
                    await self._dispatch_event(ev)
                async with self._cond:
                    self._cond.notify_all()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            close_err = (
                error
                if isinstance(error, exc.LibTmuxException)
                else exc.LibTmuxException(str(error))
            )
        finally:
            if close_err is None and not self._closed:
                if self._stderr_task is not None and not self._stderr_task.done():
                    with contextlib.suppress(TimeoutError, asyncio.CancelledError):
                        await asyncio.wait_for(
                            asyncio.shield(self._stderr_task),
                            timeout=0.05,
                        )
                stderr_msg = (
                    b"".join(self._stderr_chunks)
                    .decode("utf-8", errors="replace")
                    .strip()
                )
                if stderr_msg:
                    close_err = exc.LibTmuxException(
                        f"tmux -C control client closed: {stderr_msg}"
                    )
            self._fail_pending_ops(
                close_err or exc.LibTmuxException("tmux -C control client closed")
            )
            async with self._cond:
                self._cond.notify_all()


@contextlib.asynccontextmanager
async def observe_pane_vt(
    pane: Pane,
    *,
    history_lines: int | None = None,
    scrollback: int = 2_000,
    ignore_size: bool = True,
    attach_timeout: float = 5.0,
    profile: Profile | None = None,
    policy: Policy | None = None,
    limits: Limits | None = None,
) -> collections.abc.AsyncGenerator[VtPaneHandle]:
    """Open a single-pane :class:`VtSessionObserver` yielding :class:`VtPaneHandle`."""
    async with VtSessionObserver(
        pane.session,
        history_lines=history_lines,
        scrollback=scrollback,
        ignore_size=ignore_size,
        profile=profile,
        policy=policy,
        limits=limits,
    ) as observer:
        yield await observer.watch_pane(pane, timeout=attach_timeout)


def _resolve_screen_target(
    target: (
        Pane
        | Window
        | VtPaneHandle
        | TmuxCaptureResult
        | TmuxWindowCaptureResult
        | Terminal
        | Snapshot
    ),
) -> Terminal | Snapshot:
    """Extract a ``Terminal`` or ``Snapshot`` from *target*."""
    _require_libvt()
    from libvt.contrib.tmux.capture import TmuxCaptureResult
    from libvt.contrib.tmux.window import TmuxWindowCaptureResult
    from libvt.terminal import Snapshot, Terminal

    from libtmux.window import Window

    if isinstance(target, (Terminal, Snapshot)):
        return target
    if isinstance(target, TmuxCaptureResult):
        return target.terminal
    if isinstance(target, TmuxWindowCaptureResult):
        return target.snapshot
    if isinstance(target, VtPaneHandle):
        return target.terminal
    if isinstance(target, Window):
        return capture_window_vt(target).snapshot
    return capture_pane_vt(
        target,
        history_lines=0,
        include_saved_primary=False,
    ).terminal


def assert_pane_screen(
    target: Pane | VtPaneHandle | TmuxCaptureResult | Terminal | Snapshot,
    expected: str | collections.abc.Sequence[str],
    *,
    cursor: tuple[int, int] | None = None,
) -> None:
    r"""Assert that *target*'s visible text (and optional *cursor*) matches *expected*.

    Accepts a :class:`~libtmux.Pane` directly (capturing its active viewport via
    :func:`capture_pane_vt`), a live :class:`VtPaneHandle`, a
    ``TmuxCaptureResult``, or a ``libvt`` ``Terminal`` / ``Snapshot``.

    Examples
    --------
    >>> import pytest; _ = pytest.importorskip("libvt")  # doctest: +HIDE
    >>> import shlex, sys
    >>> from libtmux.test.retry import retry_until
    >>> from libtmux.vt import assert_pane_screen
    >>> cmd = (
    ...     "import sys; sys.stdout.write('\\x1b[2J\\x1b[Hready\\r\\ndone'); "
    ...     "sys.stdout.flush(); sys.stdin.read(1)"
    ... )
    >>> s = server.new_session(
    ...     session_name="assert-scr-vt",
    ...     x=10,
    ...     y=2,
    ...     window_command=f"{shlex.quote(sys.executable)} -u -c {shlex.quote(cmd)}",
    ... )
    >>> p = s.active_pane
    >>> assert p is not None
    >>> retry_until(lambda: "done" in p.capture_vt(history_lines=0).snapshot.text)
    True
    >>> assert_pane_screen(p, "ready\ndone", cursor=(1, 4))
    >>> _ = p.send_vt_input("enter")
    """
    resolved = _resolve_screen_target(target)
    from libvt.testing import assert_screen

    assert_screen(resolved, expected, cursor=cursor)


def assert_pane_screen_box(
    target: Pane | VtPaneHandle | TmuxCaptureResult | Terminal | Snapshot,
    expected: str,
    *,
    cursor: tuple[int, int] | None = None,
) -> None:
    r"""Assert that *target* matches a column-exact ``┌──┐`` / ``│..│`` boxed diagram.

    Examples
    --------
    >>> import pytest; _ = pytest.importorskip("libvt")  # doctest: +HIDE
    >>> import shlex, sys
    >>> from libtmux.test.retry import retry_until
    >>> from libtmux.vt import assert_pane_screen_box
    >>> cmd = (
    ...     "import sys; sys.stdout.write('\\x1b[2J\\x1b[H日本ok\\r\\ndone'); "
    ...     "sys.stdout.flush(); sys.stdin.read(1)"
    ... )
    >>> s = server.new_session(
    ...     session_name="assert-box-vt",
    ...     x=8,
    ...     y=2,
    ...     window_command=f"{shlex.quote(sys.executable)} -u -c {shlex.quote(cmd)}",
    ... )
    >>> p = s.active_pane
    >>> assert p is not None
    >>> retry_until(lambda: "done" in p.capture_vt(history_lines=0).snapshot.text)
    True
    >>> assert_pane_screen_box(
    ...     p,
    ...     '''
    ...     ┌────────┐
    ...     │日本ok  │
    ...     │done    │
    ...     └────────┘
    ...     ''',
    ...     cursor=(1, 4),
    ... )
    >>> _ = p.send_vt_input("enter")
    """
    resolved = _resolve_screen_target(target)
    from libvt.testing import assert_screen_box

    assert_screen_box(resolved, expected, cursor=cursor)


def assert_window_screen(
    target: Window | TmuxWindowCaptureResult | Snapshot,
    expected: str | collections.abc.Sequence[str],
    *,
    cursor: tuple[int, int] | None = None,
) -> None:
    r"""Assert that *target*'s composited window text matches *expected*.

    Accepts a :class:`~libtmux.Window` directly (capturing and compositing all
    panes via :func:`capture_window_vt`), a ``TmuxWindowCaptureResult``, or a
    composited ``Snapshot``.

    Examples
    --------
    >>> import pytest; _ = pytest.importorskip("libvt")  # doctest: +HIDE
    >>> import shlex, sys
    >>> from libtmux.constants import PaneDirection
    >>> from libtmux.test.retry import retry_until
    >>> from libtmux.vt import assert_window_screen
    >>> py = shlex.quote(sys.executable)
    >>> left_cmd = (
    ...     "import sys; sys.stdout.write('\\x1b[2J\\x1b[Hleft'); "
    ...     "sys.stdout.flush(); sys.stdin.read(1)"
    ... )
    >>> right_cmd = (
    ...     "import sys; sys.stdout.write('\\x1b[2J\\x1b[Hright'); "
    ...     "sys.stdout.flush(); sys.stdin.read(1)"
    ... )
    >>> s = server.new_session(
    ...     session_name="assert-win-vt",
    ...     x=11,
    ...     y=1,
    ...     window_command=f"{py} -u -c {shlex.quote(left_cmd)}",
    ... )
    >>> w = s.active_window
    >>> _ = w.split(
    ...     direction=PaneDirection.Right,
    ...     attach=True,
    ...     shell=f"{py} -u -c {shlex.quote(right_cmd)}",
    ...     size=5,
    ... )
    >>> def _ready() -> bool:
    ...     txt = w.capture_vt().snapshot.text
    ...     return "left" in txt and "right" in txt
    >>> retry_until(_ready)
    True
    >>> assert_window_screen(w, "left │right")
    >>> for p in w.panes:
    ...     _ = p.send_vt_input("enter")
    """
    resolved = _resolve_screen_target(target)
    from libvt.testing import assert_screen

    assert_screen(resolved, expected, cursor=cursor)


def assert_window_screen_box(
    target: Window | TmuxWindowCaptureResult | Snapshot,
    expected: str,
    *,
    cursor: tuple[int, int] | None = None,
) -> None:
    r"""Assert that *target* matches a column-exact composited window box diagram.

    Examples
    --------
    >>> import pytest; _ = pytest.importorskip("libvt")  # doctest: +HIDE
    >>> import shlex, sys
    >>> from libtmux.constants import PaneDirection
    >>> from libtmux.test.retry import retry_until
    >>> from libtmux.vt import assert_window_screen_box
    >>> py = shlex.quote(sys.executable)
    >>> left_cmd = (
    ...     "import sys; sys.stdout.write('\\x1b[2J\\x1b[H日本\\r\\nok'); "
    ...     "sys.stdout.flush(); sys.stdin.read(1)"
    ... )
    >>> right_cmd = (
    ...     "import sys; sys.stdout.write('\\x1b[2J\\x1b[Hgo\\r\\n42'); "
    ...     "sys.stdout.flush(); sys.stdin.read(1)"
    ... )
    >>> s = server.new_session(
    ...     session_name="assert-wbox-vt",
    ...     x=11,
    ...     y=2,
    ...     window_command=f"{py} -u -c {shlex.quote(left_cmd)}",
    ... )
    >>> w = s.active_window
    >>> _ = w.split(
    ...     direction=PaneDirection.Right,
    ...     attach=True,
    ...     shell=f"{py} -u -c {shlex.quote(right_cmd)}",
    ...     size=5,
    ... )
    >>> def _ready() -> bool:
    ...     txt = w.capture_vt().snapshot.text
    ...     return "ok" in txt and "42" in txt
    >>> retry_until(_ready)
    True
    >>> assert_window_screen_box(
    ...     w,
    ...     '''
    ...     ┌───────────┐
    ...     │日本 │go   │
    ...     │ok   │42   │
    ...     └───────────┘
    ...     ''',
    ...     cursor=(1, 8),
    ... )
    >>> for p in w.panes:
    ...     _ = p.send_vt_input("enter")
    """
    resolved = _resolve_screen_target(target)
    from libvt.testing import assert_screen_box

    assert_screen_box(resolved, expected, cursor=cursor)


__all__ = (
    "VtPaneHandle",
    "VtSessionObserver",
    "assert_pane_screen",
    "assert_pane_screen_box",
    "assert_window_screen",
    "assert_window_screen_box",
    "capture_pane_vt",
    "capture_window_vt",
    "observe_pane_vt",
    "send_pane_vt_input",
)
