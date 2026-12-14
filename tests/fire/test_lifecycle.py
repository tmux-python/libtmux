"""Retained status, stale targets and cleanup on an owned tmux server."""

from __future__ import annotations

import signal
import typing as t

import pytest

from libtmux import Format, exc

from .support import active_pane, pane_id, wait_for, worker

if t.TYPE_CHECKING:
    from collections.abc import Callable

    from libtmux import Pane, Window

    from .support import Arena, Child

pytestmark = pytest.mark.flaky(reruns=0)

_EXIT = "#{pane_dead}|#{pane_dead_status}|#{pane_dead_signal}"


def _retained(child: Child) -> str:
    child.wait_title(0)
    child.pane.set_option("remain-on-exit", "on")
    with child.retain_pty():
        child.release("exit")
        wait_for(
            lambda: any(child.arena.display(child.target, _EXIT).split("|")[1:]),
            f"{child.target} did not report a retained exit status or signal",
        )
    wait_for(
        lambda: child.arena.display(child.target, "#{pane_dead}") == "1",
        f"{child.target} did not become a retained dead pane",
    )
    return child.arena.display(child.target, _EXIT)


@pytest.mark.parametrize(
    ("cause", "fields"),
    [
        pytest.param("0", "0|", id="successful-exit"),
        pytest.param("1", "1|", id="ordinary-failure"),
        pytest.param("2", "2|", id="usage-error"),
        pytest.param("7", "7|", id="application-status"),
        pytest.param("126", "126|", id="explicit-exit-126"),
        pytest.param("127", "127|", id="explicit-exit-127"),
        pytest.param("128", "128|", id="explicit-exit-128"),
        pytest.param("130", "130|", id="numeric-exit-130"),
        pytest.param("255", "255|", id="largest-exit-byte"),
        pytest.param("SIGINT", f"|{signal.SIGINT.value}", id="interrupt-signal"),
        pytest.param("SIGHUP", f"|{signal.SIGHUP.value}", id="hangup-signal"),
        pytest.param("SIGKILL", f"|{signal.SIGKILL.value}", id="kill-signal"),
    ],
)
def test_fire_retained_exit(fire: Arena, cause: str, fields: str) -> None:
    """Distinguish real signals and ordinary exits, including zero."""
    child = fire.child("exit", cause)
    assert _retained(child) == f"1|{fields}"
    assert child.pane.display_message(Format(_EXIT), get_text=True) == [f"1|{fields}"]


@pytest.mark.parametrize(
    ("cause", "kill_live"),
    [
        pytest.param("0", False, id="restart-retained-success"),
        pytest.param("7", False, id="restart-retained-error"),
        pytest.param("SIGKILL", False, id="restart-retained-signal"),
        pytest.param(None, True, id="replace-live-process-explicitly"),
    ],
)
def test_fire_respawn_uses_same_pane(
    fire: Arena, cause: str | None, kill_live: bool
) -> None:
    """Replace the process while preserving the pane's native identity."""
    child = fire.program(b"old job") if cause is None else fire.child("exit", cause)
    child.wait_title(0)
    target = child.target
    original_pid = fire.display(target, "#{pane_pid}")
    if cause is not None:
        assert _retained(child).startswith("1|")
    else:
        with pytest.raises(exc.LibTmuxException, match="still active"):
            child.pane.respawn(shell=worker("idle"))
        assert fire.display(target, "#{pane_pid}") == original_pid
        assert child.pane.capture_pane() == ["old job"]

    replacement = child.folder / "replacement"
    replacement.write_bytes(b"new job")
    token = f"{child.token}-replacement"
    child.pane.respawn(
        shell=worker("display", child.folder, token, replacement),
        kill=kill_live,
    )
    wait_for(
        lambda: fire.display(target, "#{pane_title}") == f"fire-{token}-0",
        f"replacement did not reach {target}",
    )
    assert fire.display(target, "#{pane_id}") == target
    assert fire.display(target, "#{pane_pid}") != original_pid
    assert fire.display(target, _EXIT) == "0||"
    assert child.pane.capture_pane() == ["new job"]


def _panes(fire: Arena, target: str) -> bytes:
    return fire.native(
        "list-panes", "-t", target, "-F", "#{pane_id}|#{pane_pid}|#{pane_title}"
    )


_PANE_ACTIONS: list[tuple[str, Callable[[Pane], object]]] = [
    ("send-keys", lambda pane: pane.send_keys("stale", literal=True)),
    ("pipe-pane", lambda pane: pane.pipe()),
    ("select-pane", lambda pane: pane.set_title("stale")),
    ("resize-pane", lambda pane: pane.resize(width=10)),
    ("split-window", lambda pane: pane.split(shell=worker("idle"))),
    ("clear-history", lambda pane: pane.clear_history()),
    ("kill-pane", lambda pane: pane.kill()),
    ("respawn-pane", lambda pane: pane.respawn(shell=worker("idle"))),
]


@pytest.mark.parametrize(
    ("subcommand", "operation"),
    [pytest.param(cmd, operation, id=cmd) for cmd, operation in _PANE_ACTIONS],
)
def test_fire_stale_pane_does_not_retarget(
    fire: Arena, subcommand: str, operation: Callable[[Pane], object]
) -> None:
    """Reject a removed pane while leaving its live sibling in place."""
    peer = active_pane(fire.session(rows=12))
    stale = peer.split(shell=worker("idle"), attach=False)
    fire.native("kill-pane", "-t", pane_id(stale))
    current = _panes(fire, pane_id(peer))

    with pytest.raises(exc.LibTmuxException) as failure:
        operation(stale)

    assert f"can't find pane: {pane_id(stale)}" in str(failure.value), subcommand
    assert _panes(fire, pane_id(peer)) == current


_WINDOW_ACTIONS: list[tuple[str, Callable[[Window], object]]] = [
    ("rename-window", lambda window: window.rename_window("stale")),
    ("select-window", lambda window: window.select()),
    ("resize-window", lambda window: window.resize(width=30)),
    ("split-window", lambda window: window.split(shell=worker("idle"))),
    ("kill-window", lambda window: window.kill()),
    ("respawn-window", lambda window: window.respawn(shell=worker("idle"))),
]


@pytest.mark.parametrize(
    ("subcommand", "operation"),
    [pytest.param(cmd, operation, id=cmd) for cmd, operation in _WINDOW_ACTIONS],
)
def test_fire_stale_window_does_not_retarget(
    fire: Arena, subcommand: str, operation: Callable[[Window], object]
) -> None:
    """Reject a removed native window ID even after its index has been reused."""
    session = fire.session()
    stale = session.new_window(
        window_name="old", window_index="6", window_shell=worker("idle")
    )
    assert stale.window_id is not None and session.session_id is not None
    fire.native("kill-window", "-t", stale.window_id)
    replacement = session.new_window(
        window_name="replacement", window_index="6", window_shell=worker("idle")
    )
    assert replacement.window_id is not None
    current = _panes(fire, replacement.window_id)

    with pytest.raises(exc.LibTmuxException) as failure:
        operation(stale)

    assert f"can't find window: {stale.window_id}" in str(failure.value), subcommand
    assert _panes(fire, replacement.window_id) == current
    assert fire.display(replacement.window_id, "#{window_name}") == "replacement"


@pytest.mark.parametrize(
    "selector",
    ["index", "name", "native-id", "object", "current"],
)
def test_fire_kill_window_preserves_peer(fire: Arena, selector: str) -> None:
    """Remove only the requested window when two sessions share its index."""
    subject, peer = fire.session("subject"), fire.session("peer")
    windows = [
        session.new_window(
            window_name="job",
            window_index="6",
            window_shell=worker("idle"),
            attach=True,
        )
        for session in (subject, peer)
    ]
    target, other = windows
    assert target.window_id is not None and other.window_id is not None
    assert subject.session_id is not None and peer.session_id is not None
    peer_before = fire.native(
        "list-windows", "-t", peer.session_id, "-F", "#{window_id}"
    )
    if selector == "object":
        target.kill()
    else:
        argument = {
            "index": 6,
            "name": "job",
            "native-id": target.window_id,
            "current": None,
        }[selector]
        subject.kill_window(argument)

    remaining = fire.native(
        "list-windows", "-t", subject.session_id, "-F", "#{window_id}"
    )
    assert target.window_id.encode() not in remaining.splitlines()
    assert fire.native("list-windows", "-t", peer.session_id, "-F", "#{window_id}") == (
        peer_before
    )


@pytest.mark.parametrize(
    "selector", ["exact-name", "native-id", "object", "all-except"]
)
def test_fire_kill_session_preserves_requested_peer(fire: Arena, selector: str) -> None:
    """Observe which session survives when both names share a prefix."""
    target, survivor = fire.session("build"), fire.session("build-next")
    assert target.session_id is not None and survivor.session_id is not None
    kept = _panes(fire, pane_id(active_pane(survivor)))
    if selector == "exact-name":
        fire.public.kill_session("build", exact=True)
    elif selector == "native-id":
        fire.public.kill_session(target.session_id)
    elif selector == "object":
        target.kill()
    else:
        survivor.kill(all_except=True)

    assert fire.native("list-sessions", "-F", "#{session_id}").splitlines() == [
        survivor.session_id.encode()
    ]
    assert _panes(fire, pane_id(active_pane(survivor))) == kept


@pytest.mark.parametrize("initiator", ["public", "native", "another-socket"])
def test_fire_wait_channel_survives_prior_signal(
    fire_factory: Callable[[], Arena], initiator: str
) -> None:
    """Use a prior signal and observe which socket owns that rendezvous."""
    fire = fire_factory()
    fire.session()
    if initiator == "another-socket":
        other = fire_factory()
        other.session()
        other.public.wait_for("job-complete", set_flag=True)
        with pytest.raises(exc.TmuxCommandTimeout):
            fire.public.wait_for("job-complete", timeout=0.1)
        other.native("wait-for", "job-complete")
        channel = "next-job"
        fire.native("wait-for", "-S", channel)
    elif initiator == "public":
        channel = "job-complete"
        fire.public.wait_for("job-complete", set_flag=True)
        fire.native("wait-for", "job-complete")
        fire.native("wait-for", "-S", "job-complete")
    else:
        channel = "job-complete"
        fire.native("wait-for", "-S", channel)

    fire.public.wait_for(channel, timeout=2)
    with pytest.raises(exc.TmuxCommandTimeout) as failure:
        fire.public.wait_for(channel, timeout=0.1)
    assert failure.value.argv[-2:] == ("wait-for", channel)
    assert failure.value.timeout == 0.1
    assert fire.native("list-sessions", "-F", "#{session_name}") == b"fire\n"


class _CreatedSessionReplyLost(AssertionError):
    """tmux created the session, but libtmux lost its creation reply."""


@pytest.mark.xfail(
    raises=_CreatedSessionReplyLost,
    strict=True,
    reason="#942: a newline in the cwd splits the creation reply",
)
def test_fire_new_session_returns_its_multiline_path(fire: Arena) -> None:
    """Return an identifiable worker even when the creation reply spans lines."""
    fire.session("anchor")
    directory = fire.folder / "week\nnotes"
    directory.mkdir()
    fire.native("set-hook", "-g", "after-new-session", "display-message -p hook")

    try:
        session = fire.public.new_session(
            "worker", start_directory=directory, window_command=worker("idle")
        )
    except ValueError as failure:
        assert str(failure).startswith("zip() argument")
        identity = fire.display("=worker:", "#{session_id}")
        assert identity.startswith("$")
        assert fire.display(identity + ":", "#{session_path}") == str(directory)
        message = f"Created {identity} in {str(directory)!r} before rejecting its reply"
        raise _CreatedSessionReplyLost(message) from failure

    assert session.session_id == fire.display("=worker:", "#{session_id}")
    assert session.session_path == str(directory)
