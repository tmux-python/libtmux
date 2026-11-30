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
import collections
import collections.abc
import contextlib
import importlib
import logging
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
class _HandshakeOp:
    pane_id: str
    is_resync: bool
    future: asyncio.Future[TmuxCaptureResult] | None


@dataclass(slots=True)
class _CommandOp:
    command_line: str
    future: asyncio.Future[TmuxCommandBlock] | None


_ControlOp: t.TypeAlias = _HandshakeOp | _CommandOp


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
        self._active_op: _ControlOp | None = None
        self._op_queue: collections.deque[_ControlOp] = collections.deque()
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
        pending: list[_ControlOp] = []
        if self._active_op is not None:
            pending.append(self._active_op)
            self._active_op = None
        while self._op_queue:
            pending.append(self._op_queue.popleft())
        for op in pending:
            if isinstance(op, _HandshakeOp) and not op.is_resync:
                h = self._handles.get(op.pane_id)
                if h is not None and h.sync.terminal is None:
                    self._handles.pop(op.pane_id, None)
            if op.future is not None and not op.future.done():
                op.future.set_exception(self._close_error)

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

    async def _kick_next_op(self) -> None:
        from libvt.contrib.tmux.control import TmuxAttachPhase

        while (
            self._attached
            and not self._closed
            and self._active_op is None
            and self._op_queue
        ):
            op = self._op_queue.popleft()
            if isinstance(op, _CommandOp):
                self._active_op = op
                try:
                    await self._write_line(op.command_line)
                except exc.LibTmuxException as error:
                    self._active_op = None
                    if op.future is not None and not op.future.done():
                        op.future.set_exception(error)
                    continue
                return

            handle = self._handles.get(op.pane_id)
            if handle is None:
                if op.future is not None and not op.future.done():
                    op.future.set_exception(
                        exc.LibTmuxException(f"Pane {op.pane_id} is no longer watched")
                    )
                continue
            if not op.is_resync and handle.sync.phase == TmuxAttachPhase.LIVE:
                if op.future is not None and not op.future.done():
                    op.future.set_result(handle.capture_result)
                continue
            self._active_op = op
            cmd_line = (
                handle.sync.resync() if op.is_resync else handle.sync.begin_attach()
            )
            try:
                await self._write_line(cmd_line)
            except exc.LibTmuxException as error:
                self._active_op = None
                if not op.is_resync and handle.sync.terminal is None:
                    self._handles.pop(op.pane_id, None)
                if op.future is not None and not op.future.done():
                    op.future.set_exception(error)
                continue
            return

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
        self._op_queue.append(_CommandOp(command_line=command_line, future=fut))
        await self._kick_next_op()
        async with asyncio.timeout(timeout):
            return await asyncio.shield(fut)

    async def _enqueue_handshake(
        self,
        pane_id: str,
        *,
        is_resync: bool,
        background: bool = False,
    ) -> asyncio.Future[TmuxCaptureResult] | None:
        from libvt.contrib.tmux.capture import TmuxCaptureResult

        loop = asyncio.get_running_loop()
        if (
            isinstance(self._active_op, _HandshakeOp)
            and self._active_op.pane_id == pane_id
            and self._active_op.is_resync == is_resync
        ):
            if not background and self._active_op.future is None:
                fut = asyncio.Future[TmuxCaptureResult](loop=loop)
                fut.add_done_callback(_silence_orphan_future)
                self._active_op.future = fut
            return self._active_op.future

        for queued in self._op_queue:
            if (
                isinstance(queued, _HandshakeOp)
                and queued.pane_id == pane_id
                and queued.is_resync == is_resync
            ):
                if not background and queued.future is None:
                    fut = asyncio.Future[TmuxCaptureResult](loop=loop)
                    fut.add_done_callback(_silence_orphan_future)
                    queued.future = fut
                return queued.future

        fut_opt: asyncio.Future[TmuxCaptureResult] | None = None
        if not background:
            fut_opt = asyncio.Future[TmuxCaptureResult](loop=loop)
            fut_opt.add_done_callback(_silence_orphan_future)
        self._op_queue.append(
            _HandshakeOp(pane_id=pane_id, is_resync=is_resync, future=fut_opt)
        )
        await self._kick_next_op()
        return fut_opt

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
        from libvt.contrib.tmux.control import TmuxAttachPhase, TmuxPaneSync

        self._raise_if_closed()
        pane_id = pane if isinstance(pane, str) else pane.pane_id
        if pane_id is None:
            msg = "Pane must have a pane_id to watch"
            raise ValueError(msg)

        handle = self._handles.get(pane_id)
        if handle is not None and handle.sync.phase == TmuxAttachPhase.LIVE:
            return handle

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

        fut = await self._enqueue_handshake(pane_id, is_resync=False)
        assert fut is not None
        async with asyncio.timeout(timeout):
            await asyncio.shield(fut)
        return handle

    async def _resync_pane(
        self,
        pane_id: str,
        *,
        timeout: float = 5.0,
    ) -> TmuxCaptureResult:
        self._raise_if_closed()
        handle = self._handles.get(pane_id)
        if handle is None:
            msg = f"Pane {pane_id} is not watched by this observer"
            raise KeyError(msg)
        fut = await self._enqueue_handshake(pane_id, is_resync=True)
        assert fut is not None
        async with asyncio.timeout(timeout):
            return await asyncio.shield(fut)

    async def _dispatch_event(self, event: TmuxControlEvent) -> None:
        from libvt.contrib.tmux.control import (
            TmuxAttachPhase,
            TmuxCommandBlock,
            TmuxContinue,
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

        if isinstance(event, TmuxContinue):
            handle = self._handles.get(event.pane_id)
            if handle is not None and handle.sync.phase == TmuxAttachPhase.PAUSED:
                await self._enqueue_handshake(
                    event.pane_id,
                    is_resync=True,
                    background=True,
                )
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
                await self._kick_next_op()
                return

            if event.flags != 1:
                return

            active_op = self._active_op
            if active_op is None:
                return

            if isinstance(active_op, _CommandOp):
                self._active_op = None
                if event.is_error:
                    msg = (
                        b"\n".join(event.lines).decode("utf-8", errors="replace")
                        or "tmux -C command failed"
                    )
                    if active_op.future is not None and not active_op.future.done():
                        active_op.future.set_exception(exc.LibTmuxException(msg))
                elif active_op.future is not None and not active_op.future.done():
                    active_op.future.set_result(event)
                await self._kick_next_op()
                return

            active_handle = self._handles.get(active_op.pane_id)
            if active_handle is None:
                self._active_op = None
                if active_op.future is not None and not active_op.future.done():
                    active_op.future.set_exception(
                        exc.LibTmuxException(
                            f"Pane {active_op.pane_id} is no longer watched"
                        )
                    )
                await self._kick_next_op()
                return

            needs_continue = active_handle.sync.phase in (
                TmuxAttachPhase.PAUSING,
                TmuxAttachPhase.CAPTURING,
            )
            try:
                follow_up = active_handle.sync.handle_event(event)
            except Exception as error:
                err = exc.LibTmuxException(str(error))
                if not event.is_error:
                    # Non-%error ProtocolError (such as a truncated capture block)
                    # leaves trailing batch replies in flight; close the pipe so
                    # subsequent operations cannot consume misaligned blocks.
                    self._fail_pending_ops(err)
                    if self._proc is not None and self._proc.stdin is not None:
                        self._proc.stdin.close()
                    return
                self._active_op = None
                if not active_op.is_resync and active_handle.sync.terminal is None:
                    self._handles.pop(active_op.pane_id, None)
                if needs_continue:
                    resume_cmd = f"refresh-client -A '{active_op.pane_id}:continue'"
                    self._op_queue.appendleft(
                        _CommandOp(command_line=resume_cmd, future=None)
                    )
                if active_op.future is not None and not active_op.future.done():
                    active_op.future.set_exception(err)
                await self._kick_next_op()
                return

            if follow_up is not None:
                await self._write_line(follow_up)
            if active_handle.sync.phase == TmuxAttachPhase.LIVE:
                self._active_op = None
                if active_op.future is not None and not active_op.future.done():
                    active_op.future.set_result(active_handle.capture_result)
                await self._kick_next_op()
            return

        if isinstance(event, (TmuxOutput, TmuxExtendedOutput)):
            out_handle = self._handles.get(event.pane_id)
            if out_handle is not None:
                out_handle.recorder.record(event.data)

        for handle in list(self._handles.values()):
            follow_up = handle.sync.handle_event(event)
            if follow_up is not None:
                await self._write_line(follow_up)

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
    target: Pane | VtPaneHandle | TmuxCaptureResult | Terminal | Snapshot,
) -> Terminal | Snapshot:
    """Extract a ``Terminal`` or ``Snapshot`` from *target*."""
    _require_libvt()
    from libvt.contrib.tmux.capture import TmuxCaptureResult
    from libvt.terminal import Snapshot, Terminal

    if isinstance(target, (Terminal, Snapshot)):
        return target
    if isinstance(target, TmuxCaptureResult):
        return target.terminal
    if isinstance(target, VtPaneHandle):
        return target.terminal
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


__all__ = (
    "VtPaneHandle",
    "VtSessionObserver",
    "assert_pane_screen",
    "assert_pane_screen_box",
    "capture_pane_vt",
    "observe_pane_vt",
    "send_pane_vt_input",
)
