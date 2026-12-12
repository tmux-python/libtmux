"""Immutable sampled pane text and capture provenance."""

from __future__ import annotations

import dataclasses
import inspect
import time
import typing as t

from libtmux import exc
from libtmux._compat import _UNSET, _UnsetType
from libtmux.common import _validate_timeout, raise_if_stderr

if t.TYPE_CHECKING:
    from libtmux.pane import Pane


def _pane_cmd_accepts_explicit_timeout(pane: Pane) -> bool:
    """Return True if ``pane.cmd`` declares an explicit ``timeout`` parameter."""
    try:
        sig = inspect.signature(pane.cmd)
    except (TypeError, ValueError):
        return False
    param = sig.parameters.get("timeout")
    return param is not None and param.kind in {
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
        inspect.Parameter.KEYWORD_ONLY,
    }


@dataclasses.dataclass(frozen=True, slots=True)
class PaneObservation:
    """Retain decoded capture text without a live pane or server reference.

    ``lines`` and ``command`` are owned tuples. The interval counts controller
    monotonic nanoseconds around one command; it is not a server timestamp.
    ``pane_id`` records the requested target. Its daemon/object lifetime remains
    unknown with the legacy pane handle, so ``target_lifetime_verified`` is None.

    Attributes
    ----------
    pane_id : str
        Requested tmux pane ID.
    lines : tuple[str, ...]
        Owned decoded text, preserving the command's trailing-empty-line policy.
    command : tuple[str, ...]
        Actual command argv reported by the selected backend.
    start, end : int | "-" | None
        Requested capture range; None leaves that endpoint at tmux's default.
    join_wrapped : bool
        Whether the capture requested joined physical lines with ``-J``.
    started_ns, finished_ns : int
        Controller monotonic nanoseconds immediately before and after the command.
    target_lifetime_verified : bool | None
        None: the legacy pane handle supplies no daemon or pane lifetime proof.
    """

    pane_id: str
    lines: tuple[str, ...] = dataclasses.field(repr=False)
    command: tuple[str, ...] = dataclasses.field(repr=False)
    start: t.Literal["-"] | int | None
    end: t.Literal["-"] | int | None
    join_wrapped: bool
    started_ns: int
    finished_ns: int
    target_lifetime_verified: bool | None = dataclasses.field(default=None, init=False)

    @property
    def text(self) -> str:
        """Return retained lines joined with LF, without terminal-column semantics."""
        return "\n".join(self.lines)

    @classmethod
    def capture(
        cls,
        pane: Pane,
        *,
        start: t.Literal["-"] | int | None = None,
        end: t.Literal["-"] | int | None = None,
        join_wrapped: bool = False,
        max_text_codepoints: int = 1_048_576,
        timeout: float | _UnsetType | None = _UNSET,
    ) -> PaneObservation:
        """Capture once through the supplied pane's command route.

        The call retains plain decoded text using the existing command's
        trailing-empty-line policy. The text limit includes LF between lines
        and counts Python Unicode code points. It applies after transport
        decoding; it is not a transport memory cap.

        Parameters
        ----------
        pane : Pane
            Borrowed pane providing the backend and target. No cleanup is acquired.
        start, end : int | "-" | None
            Requested tmux line range, using ordinary capture-pane semantics.
        join_wrapped : bool
            Join wrapped physical lines using tmux's capture policy.
        max_text_codepoints : int
            Positive admission limit for retained decoded text, including LF.
        timeout : float or None, optional
            Positive finite seconds for the capture command, or ``None`` to wait
            indefinitely. When omitted, inherits :attr:`~libtmux.Server.timeout`
            through :meth:`~libtmux.Pane.cmd`.

        Raises
        ------
        ValueError
            Invalid selection, *timeout*, absent pane ID, or text exceeding the limit.
        TypeError
            ``join_wrapped`` is not a bool, or *timeout* is neither ``int``,
            ``float``, nor ``None``.
        NotImplementedError
            *timeout* is explicitly provided and a custom ``pane.cmd`` or
            :meth:`~libtmux.Server.cmd` lacks an explicit ``timeout`` parameter.
        :exc:`~libtmux.exc.TmuxCommandTimeout`
            The capture command exceeds its effective timeout.
        :exc:`~libtmux.exc.LibTmuxException`
            The capture command reports stderr or a nonzero/unknown exit status.

        Notes
        -----
        Backend exceptions, including :exc:`~libtmux.exc.TmuxCommandTimeout`,
        propagate unchanged. Omitting *timeout* preserves the selected backend's
        blocking defaults; this method adds no cancellation operation beyond
        *timeout*. A retained value survives pane removal while referenced, but
        supplies no continuity, durable storage, hidden terminal state, or
        application-completion proof.
        """
        if (
            isinstance(max_text_codepoints, bool)
            or not isinstance(max_text_codepoints, int)
            or max_text_codepoints <= 0
        ):
            msg = "max_text_codepoints must be a positive integer"
            raise ValueError(msg)
        for name, value in (("start", start), ("end", end)):
            if value is not None and (
                isinstance(value, bool) or not (isinstance(value, int) or value == "-")
            ):
                msg = f"{name} must be an integer, '-' or None"
                raise ValueError(msg)
        if not isinstance(join_wrapped, bool):
            msg = "join_wrapped must be a bool"
            raise TypeError(msg)
        validated_timeout: float | _UnsetType | None
        if isinstance(timeout, _UnsetType):
            validated_timeout = _UNSET
        else:
            validated_timeout = _validate_timeout(timeout)
        pane_id = pane.pane_id
        if not pane_id:
            msg = "Pane must have a pane_id to capture"
            raise ValueError(msg)
        args = ["-p"]
        if start is not None:
            args.extend(("-S", str(start)))
        if end is not None:
            args.extend(("-E", str(end)))
        if join_wrapped:
            args.append("-J")
        if isinstance(validated_timeout, _UnsetType):
            started_ns = time.monotonic_ns()
            result = pane.cmd("capture-pane", *args, target=pane_id)
            finished_ns = time.monotonic_ns()
        else:
            from libtmux.pane import Pane as _Pane

            if (
                type(pane).cmd is not _Pane.cmd or "cmd" in vars(pane)
            ) and not _pane_cmd_accepts_explicit_timeout(pane):
                msg = "Custom Pane.cmd must accept an explicit timeout keyword argument"
                raise NotImplementedError(msg)
            started_ns = time.monotonic_ns()
            result = pane.cmd(
                "capture-pane",
                *args,
                target=pane_id,
                timeout=validated_timeout,
            )
            finished_ns = time.monotonic_ns()
        raise_if_stderr(result, "capture-pane")
        if result.returncode != 0:
            msg = f"command exited with status {result.returncode}"
            raise exc.LibTmuxException(msg, subcommand="capture-pane")
        lines = tuple(result.stdout)
        text_size = sum(map(len, lines)) + max(0, len(lines) - 1)
        if text_size > max_text_codepoints:
            msg = "captured text exceeds max_text_codepoints"
            raise ValueError(msg)
        return cls(
            pane_id=pane_id,
            lines=lines,
            command=tuple(result.cmd),
            start=start,
            end=end,
            join_wrapped=join_wrapped,
            started_ns=started_ns,
            finished_ns=finished_ns,
        )
