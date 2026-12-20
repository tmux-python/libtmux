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
import re
import shutil
import sys
import time
import typing as t

from libtmux import exc
from libtmux._compat import _UNSET, _UnsetType
from libtmux._internal.env import resolve_socket_path
from libtmux._internal.log_context import command_extra, object_extra
from libtmux._internal.support.capabilities import capability_since
from libtmux.common import (
    get_version_str,
    has_gte_version,
    raise_if_stderr,
)

if t.TYPE_CHECKING:
    import types
    from typing import Self

    from libvt.aio import AsyncObserver
    from libvt.config import Limits
    from libvt.contrib.tmux import ControlClient, PaneCapture, PaneObserver
    from libvt.frame import Changes, Fidelity, Frame, Region, Revision
    from libvt.input import InputEvent
    from libvt.observation import View
    from libvt.recorder import FlightRecorder
    from libvt.terminal import Terminal
    from libvt.testing import CursorExpectation

    from libtmux.pane import Pane
    from libtmux.session import Session

logger = logging.getLogger(__name__)

_TERMINATE_TIMEOUT_SECONDS = 5.0
_PANE_ID_RE = re.compile(r"^%[0-9]+$")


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
    limits: Limits | None = None,
    timeout: float | _UnsetType | None = _UNSET,
) -> PaneCapture:
    r"""Capture *pane* into a reconstructed ``PaneCapture``.

    Executes the single-batch ``display-message`` + ``capture-pane`` command
    built by ``libvt.contrib.tmux.capture_pane()`` through
    :meth:`~libtmux.Server.cmd`, preserving socket path validation, command
    timeouts, structured ``DEBUG`` logging, and trailing blank viewport rows.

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
    limits : Limits or None, optional
        Explicit parser/buffer resource limits override.
    timeout : float or None, optional
        Subprocess timeout in seconds; inherits :attr:`~libtmux.Server.timeout`
        when omitted.

    Returns
    -------
    PaneCapture
        Reconstructed immutable ``Frame``, optional saved primary ``Frame`` and
        history, metadata, line flags, and capture fidelity report.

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
    >>> retry_until(lambda: "INFO" in capture_pane_vt(p, history_lines=0).frame.text)
    True
    >>> frame = capture_pane_vt(p, history_lines=0).frame
    >>> print(serialize_vt_snapshot(frame, include_cursor_shape=False))
    libvt-frame 2 2x12
    ┌────────────┐
    │INFO ok     │
    │            │
    └────────────┘
    row 0 used=7 written=7
    style 0,0:4 fg=ansi:cyan bg=default bold
    cursor 0,7 visible
    >>> _ = p.send_vt_input("enter")
    """
    _require_libvt()
    from libvt.config import Limits as VtLimits
    from libvt.contrib.tmux import capture_pane

    if pane.pane_id is None:
        msg = "Pane must have a pane_id to capture VT state"
        raise ValueError(msg)

    ver_str = get_version_str(pane.server.tmux_bin)
    eff_limits = VtLimits() if limits is None else limits
    cap_cmd = capture_pane(
        pane.pane_id,
        tmux_version=ver_str,
        include_saved_primary=include_saved_primary,
        history_lines=history_lines,
        limits=eff_limits,
    )
    proc = pane.server.cmd(*cap_cmd.argv, timeout=timeout)
    if proc.stderr:
        raise_if_stderr(proc, "capture-pane")

    return cap_cmd.parse(proc.stdout)


def _encode_for_terminal_target(
    event: InputEvent | str,
    target: Terminal | Frame | PaneCapture | VtPaneHandle,
) -> bytes:
    """Encode *event* against *target*'s active modes and keyboard state."""
    from libvt.contrib.tmux import PaneCapture
    from libvt.input import InputState, Key, encode
    from libvt.modes import DecMode
    from libvt.terminal import Terminal

    ev: InputEvent = Key.parse(event) if isinstance(event, str) else event
    if isinstance(target, Terminal):
        return target.encode(ev)

    if isinstance(target, PaneCapture):
        frame = target.frame
        raw_mok = target.metadata.get("modify_other_keys")
        mok = (
            raw_mok if isinstance(raw_mok, int) and not isinstance(raw_mok, bool) else 0
        )
    elif isinstance(target, VtPaneHandle):
        term = target._attach_recorder()
        if term is not None:
            return term.encode(ev)
        frame = target.frame
        mok = 0
    else:
        frame = target
        mok = 0

    if frame.input_state is not None:
        state = frame.input_state
    else:
        modes = frame.modes
        mouse_tracking = next(
            (
                int(mode)
                for mode in (
                    DecMode.ANY_MOTION,
                    DecMode.BUTTON_MOTION,
                    DecMode.MOUSE_BUTTON,
                    DecMode.X10_MOUSE,
                )
                if mode in modes
            ),
            0,
        )
        mouse_encoding = next(
            (
                int(mode)
                for mode in (
                    DecMode.PIXEL_MOUSE,
                    DecMode.URXVT_MOUSE,
                    DecMode.SGR_MOUSE,
                    DecMode.UTF8_MOUSE,
                )
                if mode in modes
            ),
            0,
        )
        state = InputState(
            modify_other_keys=mok,
            application_cursor=DecMode.APPLICATION_CURSOR in modes,
            application_keypad=DecMode.APPLICATION_KEYPAD in modes,
            mouse_tracking=mouse_tracking,
            mouse_encoding=mouse_encoding,
            focus_reporting=DecMode.FOCUS in modes,
            bracketed_paste=DecMode.BRACKETED_PASTE in modes,
            auto_repeat=True,
            backarrow_is_bs=DecMode.BACKARROW in modes,
            alternate_scroll=(
                frame.buffer_kind == "alternate" and DecMode.ALTERNATE_SCROLL in modes
            ),
        )
    return encode(ev, state, cell_pixels=frame.cell_pixels)


def send_pane_vt_input(
    pane: Pane,
    event: InputEvent | str,
    *,
    terminal: Terminal | Frame | PaneCapture | VtPaneHandle | None = None,
    timeout: float | _UnsetType | None = _UNSET,
) -> bytes:
    """Encode *event* for *pane*'s active VT modes and send via ``send-keys -H``.

    Parameters
    ----------
    pane : :class:`~libtmux.Pane`
        Target tmux pane.
    event : InputEvent or str
        Structured ``Key``, ``Mouse``, ``Focus``, ``Text``, or ``Paste``, or a
        key chord string parsed via ``Key.parse()`` (for example ``"up"``,
        ``"ctrl+c"``, ``"shift+tab"``).
    terminal : Terminal, Frame, PaneCapture, VtPaneHandle, or None
        Pre-captured or live terminal state: ``Terminal``, ``PaneCapture``,
        ``VtPaneHandle``, and ``Frame`` supply active DEC modes (and
        ``modifyOtherKeys``, Kitty keyboard flags, and ``?1016`` cell pixel
        dimensions when available). When ``None``, captures viewport metadata
        from *pane* first (``history_lines=0``).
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
        When *terminal* is ``None`` and *event* is a ``Paste`` on
        ``tmux < 3.7`` or a ``Focus`` on ``tmux < 3.8``, where one-shot format
        metadata does not expose the corresponding mode flag.
    """
    _require_libvt()
    from libvt.input import Focus, Paste

    if pane.pane_id is None:
        msg = "Pane must have a pane_id to send VT input"
        raise ValueError(msg)

    if terminal is None:
        if isinstance(event, Paste):
            paste_since = capability_since("bracket-paste-format")
            if not has_gte_version(paste_since, tmux_bin=pane.server.tmux_bin):
                msg = (
                    f"one-shot Paste requires tmux {paste_since}+; "
                    "pass terminal= from observe_vt()"
                )
                raise exc.VersionTooLow(msg)
        elif isinstance(event, Focus):
            focus_since = capability_since("pane-private-modes-format")
            if not has_gte_version(focus_since, tmux_bin=pane.server.tmux_bin):
                msg = (
                    f"one-shot Focus requires tmux {focus_since}+; "
                    "pass terminal= from observe_vt()"
                )
                raise exc.VersionTooLow(msg)

    eff_target: Terminal | Frame | PaneCapture | VtPaneHandle = (
        capture_pane_vt(
            pane,
            history_lines=0,
            include_saved_primary=False,
            timeout=timeout,
        )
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
    recorder : FlightRecorder
        Bounded raw-byte ring buffer capturing recent ``%output`` bytes for
        timeout diagnostics.
    """

    def __init__(
        self,
        observer: VtSessionObserver,
        pane_id: str,
        pane_observer: PaneObserver,
    ) -> None:
        from libvt.recorder import FlightRecorder

        self._observer = observer
        self.pane_id = pane_id
        self._pane = pane_observer
        self.recorder: FlightRecorder = FlightRecorder()
        self._attach_recorder()

    def _attach_recorder(self) -> Terminal | None:
        from libvt.terminal import Terminal

        term = getattr(self._pane, "_term", None)
        if isinstance(term, Terminal):
            if term.recorder is None:
                term._raw_recorder = self.recorder
            return term
        return None

    @property
    def frame(self) -> Frame:
        """Read the current immutable pane publication."""
        try:
            frame = self._pane.frame
        except Exception as error:
            from libvt.errors import VtError

            if isinstance(error, VtError):
                raise exc.LibTmuxException(str(error)) from error
            raise
        self._attach_recorder()
        return frame

    @property
    def fidelity(self) -> Fidelity:
        """Read the capture guarantees established for this pane."""
        return self.frame.fidelity

    def changes_since(self, revision: Revision | None = None) -> Changes:
        """Return cell and metadata damage since *revision*."""
        try:
            return self._pane.changes_since(revision)
        except Exception as error:
            from libvt.errors import VtError

            if isinstance(error, VtError):
                raise exc.LibTmuxException(str(error)) from error
            raise

    def open_view(self) -> View:
        """Open an independent scrollback/selection view on this pane."""
        return self._pane.open_view()

    def observe(
        self,
        *,
        capacity: int = 64,
        max_bytes: int = 8_388_608,
    ) -> AsyncObserver:
        """Subscribe to future pane publications with bounded memory."""
        return self._pane.observe(capacity=capacity, max_bytes=max_bytes)

    async def wait_until(
        self,
        predicate: collections.abc.Callable[[Frame], object] | str,
        *,
        timeout: float = 5.0,
        sync_timeout: float = 1.0,
    ) -> Frame:
        """Wait until *predicate* matches on a published ``Frame`` and return it.

        Parameters
        ----------
        predicate : Callable[[Frame], object] or str
            Condition evaluated on each committed ``Frame``, or a non-empty
            substring matched via ``frame.find()``.
        timeout : float, default 5.0
            Maximum seconds to wait before raising :exc:`TimeoutError` with a
            boxed visual render and flight-recorder diagnostic.
        sync_timeout : float, default 1.0
            Maximum seconds to hold a stalled ``?2026`` synchronized-output
            frame before expiring the hold automatically.

        Returns
        -------
        Frame
            Tear-free committed frame that satisfied *predicate*.

        Raises
        ------
        TimeoutError
            When *timeout* elapses before *predicate* returns a truthy value.
        :exc:`~libtmux.exc.LibTmuxException`
            When the underlying ``tmux -C`` client exits or loses the pane
            before *predicate* matches.
        """
        from libvt.codec import format_explain
        from libvt.errors import EndOfStream, ObservationGap, VtError, WaitTimeout
        from libvt.recorder import format_flight_recorder
        from libvt.testing import format_screen_box

        check: collections.abc.Callable[[Frame], bool] = (
            (lambda f: bool(f.find(predicate)))
            if isinstance(predicate, str)
            else (lambda f: bool(predicate(f)))
        )
        deadline = time.monotonic() + timeout
        sync_hold_token: object = None
        sync_started_at: float | None = None

        def _check_sync_hold(now: float) -> float | None:
            nonlocal sync_hold_token, sync_started_at
            term = self._attach_recorder()
            if term is None or term.sync_hold is None:
                sync_hold_token = None
                sync_started_at = None
                return None
            token = term.sync_hold
            if token != sync_hold_token or sync_started_at is None:
                sync_hold_token = token
                sync_started_at = now
            elapsed = now - sync_started_at
            if elapsed >= sync_timeout:
                term.expire_sync(token)
                sync_hold_token = None
                sync_started_at = None
                return None
            return max(0.0, sync_timeout - elapsed)

        while True:
            now = time.monotonic()
            _check_sync_hold(now)
            try:
                async with self._pane.observe() as seen:
                    initial = seen.initial
                    if check(initial):
                        return initial
                    while True:
                        now = time.monotonic()
                        remaining = deadline - now
                        if remaining <= 0:
                            break
                        hold_wait = _check_sync_hold(now)
                        wait_slice = (
                            min(remaining, hold_wait)
                            if hold_wait is not None
                            else remaining
                        )
                        try:
                            return await seen.wait_for(check, timeout=wait_slice)
                        except WaitTimeout:
                            if time.monotonic() >= deadline:
                                break
                            continue
                break
            except ObservationGap as gap:
                self._attach_recorder()
                if gap.baseline is not None:
                    if check(gap.baseline):
                        return gap.baseline
                    if time.monotonic() < deadline:
                        continue
                    break
                raise exc.LibTmuxException(gap.reason) from gap
            except (EndOfStream, VtError) as error:
                raise exc.LibTmuxException(str(error)) from error

        term = self._attach_recorder()
        if term is not None and term.sync_hold is not None:
            term.expire_sync(term.sync_hold)
            latest = term.frame
            if check(latest):
                return latest

        latest_frame = self._pane.frame
        box = format_screen_box(latest_frame)
        recorder_text = (
            format_flight_recorder(term) if term is not None else "Flight Recorder:"
        )
        if "recent_bytes" not in recorder_text:
            tail = self.recorder.tail(256)
            extra = [
                f"  recent_bytes ({len(tail)}/{self.recorder.total_bytes}B): {tail!r}"
            ]
            explained = format_explain(tail)
            if explained:
                extra.extend(f"    {ln}" for ln in explained.splitlines()[-12:])
            recorder_text = f"{recorder_text}\n" + "\n".join(extra)
        msg = (
            f"Timed out after {timeout}s waiting on pane {self.pane_id}:\n"
            f"{box}\n{recorder_text}"
        )
        raise TimeoutError(msg)

    async def resync(self, *, timeout: float = 5.0) -> Frame:
        """Trigger an explicit recapture in place and return the new ``Frame``."""
        try:
            async with asyncio.timeout(timeout):
                frame = await self._pane.resync()
        except Exception as error:
            from libvt.errors import VtError

            if isinstance(error, VtError):
                raise exc.LibTmuxException(str(error)) from error
            raise
        self._attach_recorder()
        return frame

    async def send_input(
        self,
        event: InputEvent | str,
        *,
        timeout: float = 5.0,
    ) -> bytes:
        """Encode *event* for this pane's active modes and send over ``tmux -C``."""
        from libvt.errors import VtError

        client = self._observer._require_client()
        payload = _encode_for_terminal_target(event, self)
        try:
            async with (
                asyncio.timeout(timeout),
                client.control_pane(self.pane_id) as ctrl,
            ):
                await ctrl.send(payload)
        except VtError as error:
            raise exc.LibTmuxException(str(error)) from error
        return payload


class VtSessionObserver:
    """Async ``tmux -C`` client multiplexing :class:`VtPaneHandle` observers.

    Wraps :class:`libvt.contrib.tmux.ControlClient` to multiplex watched panes
    in a session over a single ``tmux -C attach-session`` subprocess.

    Attributes
    ----------
    session : :class:`~libtmux.Session`
        Session attached by this ``tmux -C`` client.
    history_lines : int or None
        Default scrollback line hint stored for callers.
    ignore_size : bool
        Whether passive client attachment avoids altering window geometry.
    """

    def __init__(
        self,
        session: Session,
        *,
        history_lines: int | None = None,
        ignore_size: bool = True,
    ) -> None:
        _require_libvt()
        if session.session_id is None:
            msg = "Session must have a session_id to observe VT state"
            raise ValueError(msg)
        self.session = session
        self.history_lines = history_lines
        self.ignore_size = ignore_size

        self._client_ctx: (
            contextlib.AbstractAsyncContextManager[ControlClient] | None
        ) = None
        self._client: ControlClient | None = None
        self._handles: dict[str, VtPaneHandle] = {}
        self._closed: bool = False
        self._log_extra: dict[str, object] = {}

    def _require_client(self) -> ControlClient:
        if self._closed or self._client is None:
            msg = "tmux -C control client closed"
            raise exc.LibTmuxException(msg)
        return self._client

    async def __aenter__(self) -> Self:
        """Attach the ``tmux -C`` control client and start tracking panes."""
        from libvt.contrib.tmux import connect
        from libvt.errors import VtError

        assert self.session.session_id is not None
        server = self.session.server
        resolved = server.tmux_bin or shutil.which("tmux")
        if not resolved:
            msg = "tmux executable not found on PATH"
            raise exc.TmuxCommandNotFound(msg)

        socket_path = server.socket_path or resolve_socket_path(server.socket_name)
        if logger.isEnabledFor(logging.DEBUG):
            cmd = [
                resolved,
                "-S",
                str(socket_path),
                "-C",
                "attach-session",
                "-t",
                self.session.session_id,
            ]
            self._log_extra = {
                **command_extra(cmd),
                **object_extra(
                    "attach-session",
                    socket=server.socket_path or server.socket_name,
                    session=self.session.session_id,
                ),
            }
            logger.debug("vt control client started", extra=self._log_extra)

        ctx = connect(
            socket=socket_path,
            executable=resolved,
            session=self.session.session_id,
        )
        self._client_ctx = ctx
        self._closed = False
        try:
            async with asyncio.timeout(_TERMINATE_TIMEOUT_SECONDS):
                self._client = await ctx.__aenter__()
        except VtError as error:
            self._client_ctx = None
            self._client = None
            self._closed = True
            raise exc.LibTmuxException(str(error)) from error
        except BaseException:
            self._client_ctx = None
            self._client = None
            self._closed = True
            raise
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: types.TracebackType | None,
    ) -> None:
        """Close the ``tmux -C`` client and reap its subprocess."""
        await self.aclose()

    async def aclose(self) -> None:
        """Shut down the ``tmux -C`` subprocess and detach any watched panes."""
        self._closed = True
        ctx = self._client_ctx
        self._client_ctx = None
        self._client = None
        if ctx is not None:
            with contextlib.suppress(BrokenPipeError, ConnectionResetError, OSError):
                await ctx.__aexit__(None, None, None)

    async def watch_pane(
        self,
        pane: Pane | str,
        *,
        history_lines: int | None = None,
        timeout: float = 5.0,
    ) -> VtPaneHandle:
        """Attach to *pane* on this ``tmux -C`` client and wait until live.

        Parameters
        ----------
        pane : :class:`~libtmux.Pane` or str
            Target :class:`~libtmux.Pane` or ``"%<id>"`` pane ID string.
        history_lines : int or None, optional
            Accepted for call-site parity with one-shot captures.
        timeout : float, default 5.0
            Maximum seconds to complete the pause + capture + continue
            handshake.

        Returns
        -------
        :class:`VtPaneHandle`
            Live-synchronized handle whose ``frame`` updates automatically.
        """
        from libvt.errors import VtError

        _ = history_lines
        client = self._require_client()
        pane_id = pane if isinstance(pane, str) else pane.pane_id
        if pane_id is None:
            msg = "Pane must have a pane_id to watch"
            raise ValueError(msg)
        if not _PANE_ID_RE.fullmatch(pane_id):
            msg = f"Invalid tmux pane_id {pane_id!r}"
            raise ValueError(msg)

        existing = self._handles.get(pane_id)
        if existing is not None:
            return existing

        try:
            async with asyncio.timeout(timeout):
                pane_obs = await client.watch_pane(pane_id)
        except VtError as error:
            self._handles.pop(pane_id, None)
            raise exc.LibTmuxException(str(error)) from error
        except BaseException:
            self._handles.pop(pane_id, None)
            raise

        handle = VtPaneHandle(self, pane_id, pane_obs)
        self._handles[pane_id] = handle
        return handle


@contextlib.asynccontextmanager
async def observe_pane_vt(
    pane: Pane,
    *,
    history_lines: int | None = None,
    ignore_size: bool = True,
    attach_timeout: float = 5.0,
) -> collections.abc.AsyncGenerator[VtPaneHandle]:
    """Open a single-pane :class:`VtSessionObserver` yielding :class:`VtPaneHandle`."""
    async with VtSessionObserver(
        pane.session,
        history_lines=history_lines,
        ignore_size=ignore_size,
    ) as observer:
        yield await observer.watch_pane(pane, timeout=attach_timeout)


def _resolve_screen_target(
    target: Pane | VtPaneHandle | PaneCapture | Terminal | Region,
) -> Terminal | Region:
    """Extract a ``Terminal`` or ``Region``/``Frame`` from *target*."""
    _require_libvt()
    from libvt.contrib.tmux import PaneCapture
    from libvt.frame import Region
    from libvt.terminal import Terminal

    if isinstance(target, (Terminal, Region)):
        return target
    if isinstance(target, PaneCapture):
        return target.frame
    if isinstance(target, VtPaneHandle):
        return target.frame
    return capture_pane_vt(
        target,
        history_lines=0,
        include_saved_primary=False,
    ).frame


def assert_pane_screen(
    target: Pane | VtPaneHandle | PaneCapture | Terminal | Region,
    expected: str | collections.abc.Sequence[str],
    *,
    cursor: CursorExpectation = ...,
) -> None:
    r"""Assert that *target*'s visible text (and optional *cursor*) matches *expected*.

    Accepts a :class:`~libtmux.Pane` directly (capturing its active viewport via
    :func:`capture_pane_vt`), a live :class:`VtPaneHandle`, a
    ``PaneCapture``, or a ``libvt`` ``Terminal`` / ``Frame`` / ``Region``.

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
    >>> retry_until(lambda: "done" in p.capture_vt(history_lines=0).frame.text)
    True
    >>> assert_pane_screen(p, "ready\ndone", cursor=(1, 4))
    >>> _ = p.send_vt_input("enter")
    """
    resolved = _resolve_screen_target(target)
    from libvt.testing import assert_screen

    assert_screen(resolved, expected, cursor=cursor)


def assert_pane_screen_box(
    target: Pane | VtPaneHandle | PaneCapture | Terminal | Region,
    expected: str,
    *,
    cursor: CursorExpectation = ...,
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
    >>> retry_until(lambda: "done" in p.capture_vt(history_lines=0).frame.text)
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
    from libvt.testing import assert_box

    assert_box(resolved, expected, cursor=cursor)


__all__ = (
    "VtPaneHandle",
    "VtSessionObserver",
    "assert_pane_screen",
    "assert_pane_screen_box",
    "capture_pane_vt",
    "observe_pane_vt",
    "send_pane_vt_input",
)
