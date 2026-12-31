"""Tests for user events and event waits."""

from __future__ import annotations

import concurrent.futures
import os
import signal
import subprocess
import typing as t

import pytest

from libtmux import exc
from libtmux._internal.support.capabilities import capability_since
from libtmux.common import has_gte_version
from libtmux.test.retry import retry_until

if t.TYPE_CHECKING:
    from collections.abc import Iterator

    from libtmux.pane import Pane
    from libtmux.server import Server
    from libtmux.session import Session
    from libtmux.window import Window

NATIVE = has_gte_version(capability_since("native-events"))
needs_native = pytest.mark.skipif(
    not NATIVE,
    reason="tmux 3.8 adds user events and event waits",
)
needs_older = pytest.mark.skipif(
    NATIVE,
    reason="tmux 3.8 and later run the call",
)


def _window(session: Session) -> Window:
    return session.active_window


def _pane(session: Session) -> Pane:
    pane = session.active_pane
    assert pane is not None
    return pane


def waiters(server: Server, name: str) -> list[str]:
    """Return the clients tmux lists as waiting for the event *name*."""
    return server.cmd("wait-for", "-E", "-l", name).stdout


@pytest.fixture
def clients(monkeypatch: pytest.MonkeyPatch) -> list[subprocess.Popen[str]]:
    """Record every tmux client the test starts, oldest first."""
    started: list[subprocess.Popen[str]] = []
    spawn = subprocess.Popen

    def record(
        command: list[str],
        *,
        stdout: int | None = None,
        stderr: int | None = None,
        text: bool = True,
        encoding: str = "utf-8",
        errors: str = "backslashreplace",
    ) -> subprocess.Popen[str]:
        process = spawn(
            command,
            stdout=stdout,
            stderr=stderr,
            text=text,
            encoding=encoding,
            errors=errors,
        )
        started.append(process)
        return process

    monkeypatch.setattr(subprocess, "Popen", record)
    return started


def argv(process: subprocess.Popen[str]) -> list[str]:
    """Return the command line of a recorded tmux client."""
    return t.cast("list[str]", process.args)


@pytest.fixture
def background() -> Iterator[concurrent.futures.ThreadPoolExecutor]:
    """Run a blocking wait beside the test that ends it."""
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
        yield executor


@needs_native
def test_fire_event_runs_the_hook_of_that_name(session: Session) -> None:
    """A user event runs its hook before the call returns."""
    session.set_hook("@deployed", "set-option @last-deploy done")

    _pane(session).fire_event("@deployed")

    assert session.show_option("@last-deploy") == "done"


@needs_native
def test_fire_event_rejects_a_name_without_at(session: Session) -> None:
    """A user event needs an ``@`` name, and tmux says so."""
    with pytest.raises(exc.LibTmuxException, match="event name must start with @"):
        session.fire_event("deployed")


@needs_native
def test_wait_for_event_returns_the_matching_event(
    session: Session,
    background: concurrent.futures.ThreadPoolExecutor,
) -> None:
    """A filtered wait outlasts another pane's event and returns its own."""
    server = session.server
    window = _window(session)
    pane = _pane(session)
    other = window.split(attach=False)
    name = "@built-#{pane_id}"

    waiting = background.submit(
        server.wait_for_event,
        name,
        filter=f"#{{==:#{{pane}},{pane.pane_id}}}",
        timeout=30,
    )
    retry_until(lambda: len(waiters(server, name)) == 1, 15)

    other.fire_event(name)

    assert len(waiters(server, name)) == 1
    assert not waiting.done()

    pane.fire_event(name)
    event = waiting.result(timeout=30)

    assert event.pop("client").startswith("client-")
    assert event == {
        "event": name,
        "pane": pane.pane_id,
        "session": session.session_id,
        "window": window.window_id,
        "window_index": window.window_index,
    }
    assert waiters(server, name) == []


@needs_native
def test_wait_for_event_timeout_reaps_its_client(
    server: Server,
    clients: list[subprocess.Popen[str]],
) -> None:
    """An event that never fires raises, and no client or waiter is left."""
    server.new_session(session_name="event-timeout", window_command="cat")
    clients.clear()

    with pytest.raises(exc.TmuxCommandTimeout, match="@never-fired") as caught:
        server.wait_for_event("@never-fired", timeout=0.5)

    assert caught.value.timeout == 0.5
    assert caught.value.argv[-4:] == ("wait-for", "-E", "-v", "@never-fired")
    waits = [process for process in clients if "wait-for" in argv(process)]
    assert len(waits) == 1
    process = waits[0]
    assert process.returncode == -signal.SIGKILL
    with pytest.raises(ChildProcessError):
        os.waitpid(process.pid, os.WNOHANG)
    assert process.stdout is not None and process.stdout.closed
    assert process.stderr is not None and process.stderr.closed
    retry_until(lambda: waiters(server, "@never-fired") == [], 15)
    assert server.cmd("display-message", "-p", "still-alive").stdout == ["still-alive"]


@needs_native
def test_wait_for_event_raises_when_woken_without_an_event(
    session: Session,
    background: concurrent.futures.ThreadPoolExecutor,
) -> None:
    """A wait another client ends early has no event to return."""
    server = session.server
    waiting = background.submit(server.wait_for_event, "@woken", timeout=30)
    retry_until(lambda: len(waiters(server, "@woken")) == 1, 15)

    server.cmd("wait-for", "-E", "-w", waiters(server, "@woken")[0], "@woken")

    with pytest.raises(exc.LibTmuxException, match="ended without an event"):
        waiting.result(timeout=30)


@needs_native
def test_wait_for_event_rejects_an_unknown_event(server: Server) -> None:
    """An event is a hook name or an ``@`` name, and tmux rejects the rest."""
    server.new_session(session_name="unknown-event")

    with pytest.raises(exc.LibTmuxException, match="invalid event: no-such-event"):
        server.wait_for_event("no-such-event", timeout=30)


@pytest.mark.parametrize(
    ("timeout", "error"),
    [(0, ValueError), (float("inf"), ValueError), ("1", TypeError), (True, TypeError)],
)
def test_wait_for_event_rejects_an_invalid_timeout(
    monkeypatch: pytest.MonkeyPatch,
    server: Server,
    timeout: object,
    error: type[Exception],
) -> None:
    """An invalid timeout raises before any tmux command, on every release."""

    def refuse_spawn(*_args: object, **_kwargs: object) -> t.NoReturn:
        msg = "an invalid timeout reached subprocess.Popen"
        raise AssertionError(msg)

    monkeypatch.setattr(subprocess, "Popen", refuse_spawn)
    with pytest.raises(error):
        server.wait_for_event("@unused", timeout=t.cast("float", timeout))


class Refusal(t.NamedTuple):
    """One call that needs tmux 3.8."""

    test_id: str
    call: t.Callable[[Session, Window, Pane], object]


REFUSALS: list[Refusal] = [
    Refusal(
        "fire_event",
        lambda session, window, pane: pane.fire_event("@built"),
    ),
    Refusal(
        "wait_for_event",
        lambda session, window, pane: session.server.wait_for_event(
            "@built", timeout=1
        ),
    ),
]


def hooks_and_options(session: Session) -> list[list[str]]:
    """Return every hook and option listing a refused call could have changed."""
    server = session.server
    window = _window(session)
    pane = _pane(session)
    return [
        server.cmd("show-hooks", "-g").stdout,
        session.cmd("show-hooks").stdout,
        window.cmd("show-hooks", "-w").stdout,
        pane.cmd("show-hooks", "-p").stdout,
        server.cmd("show-options", "-s").stdout,
        server.cmd("show-options", "-g").stdout,
        server.cmd("show-options", "-g", "-w").stdout,
        session.cmd("show-options").stdout,
        window.cmd("show-options", "-w").stdout,
        pane.cmd("show-options", "-p").stdout,
    ]


@needs_older
@pytest.mark.parametrize(
    list(Refusal._fields),
    REFUSALS,
    ids=[refusal.test_id for refusal in REFUSALS],
)
def test_old_tmux_refuses_before_the_command(
    test_id: str,
    call: t.Callable[[Session, Window, Pane], object],
    session: Session,
    clients: list[subprocess.Popen[str]],
) -> None:
    """Below tmux 3.8 each call raises, sends only the version probe, changes nothing.

    This runs against the real server of an older tmux. The capability table's
    own test covers the same calls on every release.
    """
    window = _window(session)
    pane = _pane(session)
    before = hooks_and_options(session)
    clients.clear()

    with pytest.raises(exc.VersionTooLow, match=r"requires tmux 3\.8 or newer"):
        call(session, window, pane)

    sent = [argv(process) for process in clients]
    assert [command[-4:-1] for command in sent] == [["-N", "run-shell", "-C"]]
    assert sent[0][-1].startswith("list-commands ")
    assert hooks_and_options(session) == before
