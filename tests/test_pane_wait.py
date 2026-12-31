"""Tests for :meth:`libtmux.Pane.wait`."""

from __future__ import annotations

import threading
import time
import typing as t

import pytest

from libtmux import exc
from libtmux._internal.support.capabilities import capability_since
from libtmux.common import has_gte_version
from libtmux.pane import Pane, PaneExit
from libtmux.test.retry import retry_until

if t.TYPE_CHECKING:
    from libtmux.session import Session
    from libtmux.window import Window

EVENTS = has_gte_version(capability_since("pane-exit-event"))


@pytest.fixture(params=["events", "polling"])
def method(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    """Run a test through the event wait and through polling."""
    if request.param == "polling":

        def poll_instead(
            self: Pane, deadline: float | None, timeout: float | None
        ) -> None:
            return None

        monkeypatch.setattr(Pane, "_wait_exit_event", poll_instead)
    elif not EVENTS:
        pytest.skip("tmux reports pane exits as events from 3.8")
    return str(request.param)


def start(session: Session, command: str, *, retain: bool) -> Pane:
    """Start *command* in a new pane, kept after exit when *retain* is set."""
    window: Window = session.new_window(window_name="wait", attach=False)
    if retain:
        window.set_option("remain-on-exit", "on")
    return window.split(attach=False, shell=command)


def waiters(session: Session) -> list[str]:
    """Return the clients tmux lists as waiting for a pane exit event."""
    return [
        name
        for event in ("pane-died", "pane-exited")
        for name in session.server.cmd("wait-for", "-E", "-l", event).stdout
    ]


def test_wait_reports_exit_status(session: Session, method: str) -> None:
    """A retained pane reports its exit status and stays as a dead pane."""
    pane = start(session, "sleep 0.3; exit 7", retain=True)

    result = pane.wait(timeout=10)

    assert result == PaneExit(str(pane.pane_id), 7, None, observed=True)
    pane.refresh()
    assert pane.pane_dead == "1"


def test_wait_reports_signal(session: Session, method: str) -> None:
    """A signalled process reports the signal and no status."""
    pane = start(session, "sleep 0.3; kill -TERM $$", retain=True)

    result = pane.wait(timeout=10)

    assert (result.exit_status, result.observed) == (None, True)
    assert result.exit_signal in {"15", "TERM"}


def test_wait_reads_a_pane_that_died_earlier(session: Session, method: str) -> None:
    """An exit before the call is read from the dead pane, not waited for."""
    pane = start(session, "exit 3", retain=True)

    def dead() -> bool:
        pane.refresh()
        return pane.pane_dead == "1"

    retry_until(dead, 5)
    started = time.monotonic()

    assert pane.wait(timeout=10).exit_status == 3
    assert time.monotonic() - started < 5


def test_wait_times_out_and_leaves_the_pane(session: Session, method: str) -> None:
    """A timeout raises, keeps the process running and leaves no waiter."""
    pane = start(session, "sleep 600", retain=False)

    with pytest.raises(exc.WaitTimeout, match=r"still running after 0\.5 seconds"):
        pane.wait(timeout=0.5)

    pane.refresh()
    assert pane.pane_dead == "0"
    if EVENTS:
        retry_until(lambda: waiters(session) == [], 5)


def test_wait_for_a_pane_tmux_closes(session: Session, method: str) -> None:
    """Without ``remain-on-exit`` only the event wait sees the exit status."""
    pane = start(session, "sleep 0.3; exit 7", retain=False)

    result = pane.wait(timeout=10)

    if method == "events":
        assert result == PaneExit(str(pane.pane_id), 7, None, observed=True)
    else:
        assert result == PaneExit(str(pane.pane_id), None, None, observed=False)


def test_wait_for_a_killed_pane(session: Session, method: str) -> None:
    """A killed pane fires no event, and the wait still returns."""
    pane = start(session, "sleep 600", retain=False)
    killer = threading.Timer(0.3, pane.kill)
    killer.start()
    try:
        result = pane.wait(timeout=10)
    finally:
        killer.join()

    assert result == PaneExit(str(pane.pane_id), None, None, observed=False)


def test_wait_for_a_missing_pane(session: Session, method: str) -> None:
    """A pane that is already gone returns at once, unobserved."""
    pane = start(session, "sleep 600", retain=False)
    pane.kill()

    assert pane.wait(timeout=10) == PaneExit(
        str(pane.pane_id), None, None, observed=False
    )


@pytest.mark.skipif(not EVENTS, reason="tmux reports pane exits as events from 3.8")
def test_wait_ignores_another_panes_exit(session: Session) -> None:
    """Only this pane's exit event ends the wait, though tmux prints every one."""
    other = start(session, "sleep 0.2; exit 9", retain=False)
    pane = start(session, "sleep 1; exit 7", retain=False)

    result = pane.wait(timeout=10)

    assert other.pane_id != pane.pane_id
    assert result == PaneExit(str(pane.pane_id), 7, None, observed=True)


def test_wait_uses_events_only_where_tmux_has_them(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Below tmux 3.8 the wait polls and sends no ``wait-for -E``."""
    calls: list[str] = []
    original = Pane._wait_exit_event

    def spy(
        self: Pane, deadline: float | None, timeout: float | None
    ) -> PaneExit | None:
        calls.append(str(self.pane_id))
        return original(self, deadline, timeout)

    monkeypatch.setattr(Pane, "_wait_exit_event", spy)
    pane = start(session, "sleep 0.3; exit 7", retain=True)

    result = pane.wait(timeout=10)

    assert result == PaneExit(str(pane.pane_id), 7, None, observed=True)
    assert calls == ([str(pane.pane_id)] if EVENTS else [])


@pytest.mark.parametrize(
    ("timeout", "error"),
    [(0, ValueError), (-1, ValueError), (float("inf"), ValueError), ("1", TypeError)],
)
def test_wait_rejects_an_invalid_timeout(
    session: Session, timeout: float | str, error: type[Exception]
) -> None:
    """An invalid timeout raises before any tmux command."""
    pane = session.active_pane
    assert pane is not None

    with pytest.raises(error):
        pane.wait(timeout=t.cast("float", timeout))
