"""Tests for format monitors, user events, listing templates and event waits."""

from __future__ import annotations

import concurrent.futures
import os
import signal
import subprocess
import typing as t
import uuid

import pytest

from libtmux import Format, exc
from libtmux._internal.support.capabilities import capability_since
from libtmux.common import has_gte_version
from libtmux.hooks import FormatMonitor
from libtmux.test.retry import retry_until

if t.TYPE_CHECKING:
    from collections.abc import Iterator

    from libtmux._internal.control_mode import ControlMode
    from libtmux.hooks import HooksMixin
    from libtmux.pane import Pane
    from libtmux.server import Server
    from libtmux.session import Session
    from libtmux.window import Window

NATIVE = has_gte_version(capability_since("native-events"))
needs_native = pytest.mark.skipif(
    not NATIVE,
    reason="tmux 3.8 adds format monitors, user events and event waits",
)
needs_older = pytest.mark.skipif(
    NATIVE,
    reason="tmux 3.8 and later run the call",
)

#: Appends ``value<last,`` to ``@log`` each time a monitor reports a change.
LOG_CHANGE = 'set-option -g -a -F @log "#{hook_value}<#{hook_last},"'


def _window(session: Session) -> Window:
    return session.active_window


def _pane(session: Session) -> Pane:
    pane = session.active_pane
    assert pane is not None
    return pane


def fire_count(session: Session, name: str) -> int:
    """Return how many changes the session's monitor *name* has reported."""
    return next(
        monitor.fire_count
        for monitor in session.show_format_monitors()
        if monitor.name == name
    )


def log(session: Session) -> list[str]:
    """Return the changes ``LOG_CHANGE`` has recorded, oldest first."""
    shown = session.server.cmd("show-options", "-g", "-q", "-v", "@log").stdout
    return "".join(shown).split(",")[:-1]


def pass_samples(session: Session, count: int = 2) -> None:
    """Wait until tmux has sampled every monitor once more.

    tmux samples a monitor once a second and offers no signal for it. The
    ``@clock`` monitor reports each change of ``@tick``, so two of its reports
    are a whole period apart.
    """

    def tick() -> int:
        session.set_option("@tick", uuid.uuid4().hex)
        return fire_count(session, "@clock")

    start = tick()
    retry_until(lambda: tick() >= start + count, 15, interval=0.1)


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
def test_format_monitor_runs_its_hook_until_removed(session: Session) -> None:
    """A monitor is listed, reports a change through its hook, and stops."""
    session.set_option("@probe", "start")
    session.set_format_monitor("@watch", "#{@probe}", LOG_CHANGE)
    session.set_format_monitor("@clock", "#{@tick}")

    assert session.show_format_monitors() == [
        FormatMonitor("@clock", "", "#{@tick}", 0),
        FormatMonitor("@watch", "", "#{@probe}", 0),
    ]
    assert log(session) == []

    # The first sample only records a value, so wait for it before changing.
    pass_samples(session)
    session.set_option("@probe", "changed")
    retry_until(lambda: log(session) == ["changed<start"], 15)

    assert fire_count(session, "@watch") == 1

    session.unset_format_monitor("@watch")
    session.set_option("@probe", "after-removal")
    pass_samples(session)

    assert [monitor.name for monitor in session.show_format_monitors()] == ["@clock"]
    assert log(session) == ["changed<start"]


@needs_native
def test_format_monitor_when_true_skips_a_false_value(session: Session) -> None:
    """``when_true`` reports a change to a true value and no other."""
    session.set_option("@probe", "1")
    session.set_format_monitor("@truthy", "#{@probe}", LOG_CHANGE, when_true=True)
    session.set_format_monitor("@clock", "#{@tick}")
    pass_samples(session)

    session.set_option("@probe", "0")
    pass_samples(session)

    assert fire_count(session, "@truthy") == 0
    assert log(session) == []

    session.set_option("@probe", "2")
    # The previous value is the false one: tmux sampled it and stayed silent.
    retry_until(lambda: log(session) == ["2<0"], 15)

    assert fire_count(session, "@truthy") == 1


@needs_native
def test_format_monitor_samples_the_object_it_is_set_on(session: Session) -> None:
    """A monitor defaults to its pane, window or session and stays in that scope."""
    server = session.server
    window = _window(session)
    pane = _pane(session)

    pane.set_format_monitor("@in-mode", "#{pane_in_mode}")
    window.set_format_monitor("@zoomed", "#{window_zoomed_flag}")
    session.set_format_monitor("@windows", "#{session_windows}")
    session.set_format_monitor("@any-mode", Format("#{pane_in_mode}"), what="%*")
    server.set_format_monitor("@sessions", "#{server_sessions}")

    assert pane.show_format_monitors() == [
        FormatMonitor("@in-mode", str(pane.pane_id), "#{pane_in_mode}", 0),
    ]
    assert window.show_format_monitors() == [
        FormatMonitor("@zoomed", str(window.window_id), "#{window_zoomed_flag}", 0),
    ]
    assert session.show_format_monitors() == [
        FormatMonitor("@any-mode", "%*", "#{pane_in_mode}", 0),
        FormatMonitor("@windows", "", "#{session_windows}", 0),
    ]
    assert server.show_format_monitors() == [
        FormatMonitor("@sessions", "", "#{server_sessions}", 0),
    ]
    assert session.show_format_monitors(
        format_string="#{option_name} #{hook_monitor_target} #{hook_fire_count};",
    ) == ["@any-mode %* 0;", "@windows  0;"]


@needs_native
def test_unset_format_monitor_keeps_the_hook_command(session: Session) -> None:
    """Removing a monitor keeps its command; setting it again replaces it."""
    pane = _pane(session)
    command = "display-message changed"

    pane.set_format_monitor("@watch", "#{pane_in_mode}", command)
    pane.set_format_monitor("@watch", "#{pane_dead}")

    assert pane.show_format_monitors() == [
        FormatMonitor("@watch", str(pane.pane_id), "#{pane_dead}", 0),
    ]
    assert pane.show_option("@watch") == command

    pane.unset_format_monitor("@watch")
    pane.unset_format_monitor("@watch")

    assert pane.show_format_monitors() == []
    assert pane.show_option("@watch") == command

    pane.set_format_monitor("@watch", "#{pane_dead}")
    pane.unset_hook("@watch")

    assert pane.show_format_monitors() == []
    assert "@watch" not in pane.show_options()


def removed(kind: str, session: Session) -> Pane | Window | Session:
    """Return a pane or window of *session*, or *session* itself, after killing it."""
    if kind == "pane":
        pane = _window(session).split(attach=False)
        pane.kill()
        return pane
    if kind == "window":
        window = session.new_window(attach=False)
        window.kill()
        return window
    session.kill()
    return session


@needs_native
@pytest.mark.parametrize("kind", ["pane", "window", "session"])
def test_monitors_and_listings_raise_for_an_object_that_is_gone(
    kind: str,
    session: Session,
    control_mode: t.Callable[[], ControlMode],
) -> None:
    """A scope tmux cannot find raises, and no live scope is changed or read."""
    server = session.server
    target = removed(kind, server.new_session(session_name="owned"))
    calls: list[t.Callable[[], object]] = [
        lambda: target.set_format_monitor("@watch", "#{pane_id}", "display-message x"),
        lambda: target.unset_format_monitor("@watch"),
        target.show_format_monitors,
        lambda: target.show_hooks(format_string="#{option_name}"),
        lambda: target.show_options(format_string="#{option_name}"),
    ]
    before = [hooks_and_options(live) for live in server.sessions]

    with control_mode():
        for call in calls:
            with pytest.raises(exc.LibTmuxException, match=f"no such {kind}: "):
                call()

    assert [hooks_and_options(live) for live in server.sessions] == before


@pytest.mark.parametrize(
    ("name", "what", "message"),
    [
        ("in-mode", "", "name begins with @"),
        ("@in:mode", "", "name begins with @"),
        ("@in-mode", "pane", "what must be"),
        ("@in-mode", "%1:#{pane_id}", "what must be"),
    ],
)
def test_set_format_monitor_rejects_a_malformed_name_or_target(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    what: str,
    message: str,
) -> None:
    """A name or target tmux would split differently raises before any command."""
    pane = _pane(session)

    def refuse_spawn(*_args: object, **_kwargs: object) -> t.NoReturn:
        msg = "a malformed monitor reached subprocess.Popen"
        raise AssertionError(msg)

    # Undo the patch before teardown: the fixture needs a client to stop the server.
    with monkeypatch.context() as patched:
        patched.setattr(subprocess, "Popen", refuse_spawn)
        with pytest.raises(ValueError, match=message):
            pane.set_format_monitor(name, "#{pane_in_mode}", what=what)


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
@pytest.mark.parametrize("kind", ["pane", "window", "session"])
def test_fire_event_refuses_an_object_that_is_gone(
    kind: str,
    session: Session,
    control_mode: t.Callable[[], ControlMode],
) -> None:
    """A fire on a gone pane, window or session raises and runs no session's hook."""
    server = session.server
    target = removed(kind, server.new_session(session_name="owned"))
    # tmux gives a target it cannot find to its most recently active session.
    for bystander in server.sessions:
        bystander.set_hook("@probe", "set-option -g -a @fired x")

    with (
        control_mode(),
        pytest.raises(exc.TmuxObjectDoesNotExist, match=f"can't find {kind}: "),
    ):
        target.fire_event("@probe")

    assert server.cmd("show-options", "-g", "-q", "-v", "@fired").stdout == []


@needs_native
def test_fire_event_carries_the_object_it_is_fired_on(
    session: Session,
    background: concurrent.futures.ThreadPoolExecutor,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A window, a session and a server each report their session, window and pane."""
    server = session.server
    window = session.new_window(attach=False)
    active = window.active_pane
    assert active is not None
    inactive = window.split(attach=False)
    newest = server.new_session(session_name="newest")

    def carried(target: HooksMixin) -> tuple[str, str, str]:
        waiting = background.submit(server.wait_for_event, "@probe", timeout=30)
        retry_until(lambda: len(waiters(server, "@probe")) == 1, 15)
        target.fire_event("@probe")
        event = waiting.result(timeout=30)
        return event["session"], event["window"], event["pane"]

    def current(live: Session) -> tuple[str | None, str | None, str | None]:
        return live.session_id, _window(live).window_id, _pane(live).pane_id

    # The window is not the session's current one, so the two fires differ.
    assert window.window_id != _window(session).window_id
    assert carried(window) == (session.session_id, window.window_id, active.pane_id)
    assert carried(session) == current(session)

    # A server names no object. tmux reports the session of the pane this
    # process runs in, and without one its most recently active session.
    monkeypatch.delenv("TMUX_PANE", raising=False)
    assert carried(server) == current(newest)
    monkeypatch.setenv("TMUX_PANE", str(inactive.pane_id))
    assert carried(server) == current(session)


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
def test_wait_for_event_reports_a_format_monitor_change(
    session: Session,
    background: concurrent.futures.ThreadPoolExecutor,
) -> None:
    """A monitor without a hook still fires its event, with both values."""
    server = session.server
    session.set_option("@probe", "start")
    session.set_format_monitor("@watch", "#{@probe}")
    session.set_format_monitor("@clock", "#{@tick}")
    pass_samples(session)

    waiting = background.submit(server.wait_for_event, "@watch", timeout=30)
    retry_until(lambda: len(waiters(server, "@watch")) == 1, 15)
    session.set_option("@probe", "changed")
    event = waiting.result(timeout=30)

    assert event == {
        "event": "@watch",
        "last": "start",
        "session": session.session_id,
        "value": "changed",
    }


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


@needs_native
def test_show_options_formats_each_option(session: Session) -> None:
    """A template replaces the default line, one line for each array item."""
    session.set_option("@owner", "ci")

    assert "@owner=ci;" in session.show_options(
        format_string="#{option_name}=#{option_value};",
    )
    assert "command-alias[0]" in session.server.show_options(
        format_string=Format("#{option_name}[#{option_array_key}]"),
    )
    assert isinstance(session.show_options(), dict)


@needs_native
def test_show_hooks_formats_each_hook(session: Session) -> None:
    """A template replaces the default line of each hook."""
    session.set_hook("session-renamed[0]", "display-message renamed")

    assert "session-renamed[0]=display-message renamed;" in session.show_hooks(
        format_string="#{option_name}[#{option_array_key}]=#{option_value};",
    )
    assert isinstance(session.show_hooks(), dict)


class Refusal(t.NamedTuple):
    """One call that needs tmux 3.8."""

    test_id: str
    call: t.Callable[[Session, Window, Pane], object]


REFUSALS: list[Refusal] = [
    Refusal(
        "set_format_monitor",
        lambda session, window, pane: pane.set_format_monitor(
            "@in-mode", "#{pane_in_mode}", "display-message changed"
        ),
    ),
    Refusal(
        "unset_format_monitor",
        lambda session, window, pane: pane.unset_format_monitor("@in-mode"),
    ),
    Refusal(
        "show_format_monitors",
        lambda session, window, pane: window.show_format_monitors(),
    ),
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
    Refusal(
        "show_hooks_format",
        lambda session, window, pane: session.show_hooks(
            format_string="#{option_name}"
        ),
    ),
    Refusal(
        "show_options_format",
        lambda session, window, pane: session.server.show_options(
            format_string="#{option_name}"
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
