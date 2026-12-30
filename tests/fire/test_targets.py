"""Target routing and isolation across windows, sessions, and sockets."""

from __future__ import annotations

import typing as t

import pytest

from libtmux.constants import PaneDirection

from .support import active_pane, pane_id, worker

if t.TYPE_CHECKING:
    from collections.abc import Callable

    from .support import Arena

pytestmark = pytest.mark.flaky(reruns=0)


@pytest.mark.parametrize(
    "name",
    [
        pytest.param("notes and build", id="spaces"),
        pytest.param("two  spaces", id="repeated-spaces"),
        pytest.param("-l", id="selector-shaped"),
        pytest.param("name:sub", id="colon"),
        pytest.param(".leading", id="period"),
        pytest.param("one;", id="trailing-semicolon"),
        pytest.param("even;;here", id="embedded-semicolons"),
        pytest.param("#{pane_id}", id="literal-tmux-format"),
        pytest.param("%Y", id="literal-time-format"),
        pytest.param("$3", id="session-id-shaped"),
        pytest.param("it's new", id="single-quote"),
        pytest.param('say "hi"', id="double-quote"),
        pytest.param("終端", id="unicode-name"),
        pytest.param("trail  ", id="trailing-spaces"),
    ],
)
def test_fire_rename_resolves_window_under_same_name_in_other_session(
    fire: Arena, name: str
) -> None:
    """Rename a window through its handle while a peer shares its old name."""
    subject, peer = fire.session("target"), fire.session("peer")
    window = subject.active_window
    other = peer.active_window
    assert window is not None and window.window_id is not None
    assert other is not None and other.window_id is not None
    target, peer_id = window.window_id, other.window_id

    window.rename_window(name)

    assert fire.display(target, "#{window_name}") == name
    assert fire.display(peer_id, "#{window_name}") == "main"
    assert fire.display(target, "#{session_name}") == "target"


@pytest.mark.parametrize(
    ("actual_name", "selector", "matches"),
    [
        pytest.param("build-agent", "build", True, id="plain-prefix"),
        pytest.param("test runner", "test r", True, id="prefix-with-space"),
        pytest.param("file-1", "file-*", True, id="star-pattern"),
        pytest.param("job7", "job?", True, id="one-character-pattern"),
        pytest.param("boxa", "box[ab]", True, id="bracket-pattern"),
        pytest.param("app-a", "app-?", True, id="single-suffix"),
        pytest.param("blue", "red", False, id="unrelated-name"),
        pytest.param("A-job", "a-job", False, id="case-sensitive-match"),
        pytest.param("job2", "job[3-9]", False, id="range-excludes-name"),
        pytest.param("runner", "runner-extra", False, id="selector-longer-than-name"),
    ],
)
def test_fire_exact_has_session_refuses_fallback(
    fire: Arena, actual_name: str, selector: str, matches: bool
) -> None:
    """Ask for an exact name even when a prefix or pattern could resolve."""
    fire.session(actual_name)
    fire.session("peer")
    assert fire.public.has_session(actual_name, exact=True) is True
    assert fire.public.has_session(selector, exact=True) is False
    assert fire.public.has_session(selector, exact=False) is matches
    assert set(
        fire.native("list-sessions", "-F", "#{session_name}").decode().splitlines()
    ) == {
        actual_name,
        "peer",
    }


@pytest.mark.parametrize(
    "action",
    [
        "pane-title",
        "pane-select",
        "pane-kill",
        "window-name",
        "session-name",
        "session-environment",
        "buffer",
        "window-option",
    ],
)
def test_fire_native_ids_are_scoped_to_the_selected_server(
    fire_factory: Callable[[], Arena], action: str
) -> None:
    """Operate on one server while a concurrent server has the same native IDs."""
    actor, peer = fire_factory(), fire_factory()
    session = actor.session("specimen")
    other = peer.session("specimen")
    assert session.session_id == other.session_id
    window, other_window = session.active_window, other.active_window
    assert (
        window is not None and window.window_id is not None and other_window is not None
    )
    assert window.window_id == other_window.window_id
    first, other_first = active_pane(window), active_pane(other_window)
    second = first.split(shell=worker("idle"), attach=False)
    other_second = other_first.split(shell=worker("idle"), attach=False)
    assert (pane_id(first), pane_id(second)) == (
        pane_id(other_first),
        pane_id(other_second),
    )

    def panes(arena: Arena) -> bytes:
        return arena.native(
            "list-panes",
            "-a",
            "-F",
            "#{session_id}|#{session_name}|#{window_id}|#{window_name}|#{pane_id}|#{pane_active}|#{pane_title}",
        )

    untouched = panes(peer)
    match action:
        case "pane-title":
            second.set_title("actor")
            assert actor.display(pane_id(second), "#{pane_title}") == "actor"
        case "pane-select":
            second.select()
            assert actor.display(pane_id(second), "#{pane_active}") == "1"
        case "pane-kill":
            second.kill()
            assert (
                actor.native("list-panes", "-a", "-F", "#{pane_id}")
                == f"{pane_id(first)}\n".encode()
            )
        case "window-name":
            window.rename_window("actor")
            assert actor.display(window.window_id, "#{window_name}") == "actor"
        case "session-name":
            session.rename_session("actor")
            assert actor.display(pane_id(first), "#{session_name}") == "actor"
        case "session-environment":
            session.set_environment("FIRE_SENTINEL", "actor")
            assert (
                actor.native("show-environment", "-t", "specimen", "FIRE_SENTINEL")
                == b"FIRE_SENTINEL=actor\n"
            )
            assert (
                peer.run(
                    "show-environment", "-t", "specimen", "FIRE_SENTINEL", check=False
                ).returncode
                != 0
            )
        case "buffer":
            actor.public.set_buffer("actor", buffer_name="owned")
            assert actor.native("show-buffer", "-b", "owned") == b"actor"
            assert peer.run("show-buffer", "-b", "owned", check=False).returncode != 0
        case "window-option":
            window.set_option("automatic-rename", True)
            assert (
                actor.native(
                    "show-options", "-wv", "-t", window.window_id, "automatic-rename"
                )
                == b"on\n"
            )
            assert (
                peer.native(
                    "show-options", "-Awv", "-t", window.window_id, "automatic-rename"
                )
                == b"off\n"
            )
        case _:
            pytest.fail(f"Unknown action {action!r}.")

    assert panes(peer) == untouched


@pytest.mark.parametrize(
    ("selector", "start", "end"),
    [
        pytest.param("integer", "top-left", "bottom-left", id="integer-index"),
        pytest.param("digits", "top-left", "top-right", id="string-index"),
        pytest.param("pane-id", "top-left", "bottom-right", id="native-pane-id"),
        pytest.param("-L", "top-right", "top-left", id="left-neighbor"),
        pytest.param("-R", "top-left", "top-right", id="right-neighbor"),
        pytest.param("-U", "bottom-left", "top-left", id="above-neighbor"),
        pytest.param("-D", "top-right", "bottom-right", id="below-neighbor"),
        pytest.param("-l", "bottom-left", "top-left", id="previous-pane"),
    ],
)
def test_fire_select_pane_uses_its_window(
    fire: Arena, selector: str, start: str, end: str
) -> None:
    """Select a pane in a background window with a competing current pane."""
    session = fire.session(cols=50, rows=18)
    window = session.active_window
    assert window is not None
    top_left = active_pane(window)
    top_right = top_left.split(
        shell=worker("idle"),
        direction=PaneDirection.Right,
        attach=False,
    )
    bottom_left = top_left.split(shell=worker("idle"), attach=False)
    bottom_right = top_right.split(shell=worker("idle"), attach=False)
    panes = {
        "top-left": top_left,
        "top-right": top_right,
        "bottom-left": bottom_left,
        "bottom-right": bottom_right,
    }
    top_left.select()
    panes[start].select()

    rival = session.new_window(
        window_name="current", window_shell=worker("idle"), attach=True
    )
    rival_pane = active_pane(rival)
    rival_pane.split(shell=worker("idle"), attach=False)
    assert session.session_id is not None and rival.window_id is not None
    session_target = f"{session.session_id}:"
    assert fire.display(session_target, "#{window_id}") == rival.window_id
    target = pane_id(panes[end])
    index = fire.display(target, "#{pane_index}")
    argument: str | int = selector
    if selector == "integer":
        argument = int(index)
    elif selector == "digits":
        argument = index
    elif selector == "pane-id":
        argument = target

    selected = window.select_pane(argument)

    assert selected is not None and pane_id(selected) == target
    assert fire.display(target, "#{pane_active}") == "1"
    assert fire.display(pane_id(rival_pane), "#{pane_active}") == "1"
    assert fire.display(session_target, "#{window_id}") == rival.window_id


@pytest.mark.parametrize("selector", ["int", "digits", "window-id", "window-handle"])
def test_fire_select_window_is_bound_to_its_session(fire: Arena, selector: str) -> None:
    """Select index 7 on one session while a peer owns the same index."""
    subject, peer = fire.session("subject"), fire.session("peer")
    subject_win = subject.new_window(
        window_name="same",
        window_index="7",
        window_shell=worker("idle"),
        attach=False,
    )
    peer_win = peer.new_window(
        window_name="same",
        window_index="7",
        window_shell=worker("idle"),
        attach=False,
    )
    assert subject_win.window_id is not None and peer_win.window_id is not None

    if selector == "window-handle":
        subject_win.select()
    else:
        argument: str | int = {
            "int": 7,
            "digits": "7",
            "window-id": subject_win.window_id,
        }[selector]
        assert subject.select_window(argument).window_id == subject_win.window_id

    assert fire.display(subject_win.window_id, "#{window_active}") == "1"
    assert fire.display(peer_win.window_id, "#{window_active}") == "0"
