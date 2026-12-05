"""Tests for typed command descriptors and native tmux command chains (#683)."""

from __future__ import annotations

import inspect
import typing as t

import pytest

from libtmux import exc
from libtmux.commands import (
    CommandCall,
    CommandChain,
    CommandChainResult,
    CommandDescriptor,
    CommandSpec,
    command,
    iter_commands,
)
from libtmux.engine import SubprocessEngine, TmuxResult
from libtmux.pane import Pane
from libtmux.server import Server
from libtmux.session import Session
from libtmux.test import FakeEngine, RecordingEngine
from libtmux.window import Window


def test_descriptor_preserves_runtime_signatures_and_static_types(
    session: Session,
) -> None:
    """Decorated methods keep normal execution, signatures, and static types."""
    window = session.active_window
    pane = window.active_pane
    assert pane is not None

    assert isinstance(Window.rename_window, CommandDescriptor)
    assert Window.rename_window.command_spec == CommandSpec(
        name="rename-window",
        scope="window",
        target="window_id",
        returns="self",
        refresh="after_success",
    )
    assert window.rename_window.command_spec == Window.rename_window.command_spec
    assert session.set_environment.command_spec.scope == "session"
    assert session.set_environment.command_spec.target == "session_id"
    assert session.server.set_environment.command_spec.scope == "server"
    assert session.server.set_environment.command_spec.target is None
    assert iter_commands(session)["set_environment"].scope == "session"
    assert iter_commands(session.server)["set_environment"].scope == "server"
    assert iter_commands(pane)["kill"].safety == "destroy"
    assert "select_layout" in iter_commands(window)
    assert list(inspect.signature(window.rename_window).parameters) == ["new_name"]
    assert list(inspect.signature(Window.rename_window).parameters) == [
        "self",
        "new_name",
    ]

    renamed = window.rename_window("direct-call")
    t.assert_type(renamed, Window)
    assert renamed is window
    assert window.window_name == "direct-call"

    call = window.rename_window.as_command("typed-call")
    t.assert_type(call, CommandCall[Window, Window])
    assert call.argv == (
        "rename-window",
        "-t",
        str(window.window_id),
        "--",
        "typed-call",
    )
    # Building a CommandCall must not execute against tmux.
    assert window.window_name == "direct-call"


def test_chain_executes_multi_scope_mutations_in_one_launch_with_dedup_refresh(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """server.chain() runs one native sequence, keeps ';', and refreshes once."""
    recorder = RecordingEngine(SubprocessEngine.for_server(session.server))
    observed = Server(socket_name=session.server.socket_name, engine=recorder)
    obs_session = observed.sessions.get(session_id=session.session_id)
    assert obs_session is not None
    second_win = obs_session.new_window(window_name="initial", attach=False)
    pane = second_win.active_pane
    assert pane is not None
    recorder.requests.clear()

    refresh_counts = {"session": 0, "window": 0, "pane": 0}
    orig_sess_refresh = obs_session.refresh
    orig_win_refresh = second_win.refresh
    orig_pane_refresh = pane.refresh

    def count_sess_refresh() -> None:
        refresh_counts["session"] += 1
        orig_sess_refresh()

    def count_win_refresh() -> None:
        refresh_counts["window"] += 1
        orig_win_refresh()

    def count_pane_refresh() -> None:
        refresh_counts["pane"] += 1
        orig_pane_refresh()

    monkeypatch.setattr(obs_session, "refresh", count_sess_refresh)
    monkeypatch.setattr(second_win, "refresh", count_win_refresh)
    monkeypatch.setattr(pane, "refresh", count_pane_refresh)

    chain = (
        observed.chain()
        .add(obs_session.rename_session.as_command("chained_sess"))
        .add(obs_session.set_environment.as_command("SESS_VAR", "sess;"))
        .add(observed.set_environment.as_command("SRV_VAR", "srv;"))
        .add(second_win.rename_window.as_command("logs;"))
        .add(second_win.select.as_command())
        .add(pane.set_title.as_command("worker;"))
        .add(pane.select.as_command(mark=True))
        .add(pane.clear_history.as_command())
    )

    flat = chain.flatten()
    assert ";" in flat
    assert "logs\\;" in flat
    assert "worker\\;" in flat

    result = chain.run()
    assert isinstance(result, CommandChainResult)
    assert result.batches == 1
    # 1 batch request + 3 deduplicated refresh() calls (session, window, pane)
    assert len(recorder.requests) == 4
    assert refresh_counts == {"session": 1, "window": 1, "pane": 1}

    assert obs_session.session_name == "chained_sess"
    assert second_win.window_name == "logs;"
    assert second_win.window_active == "1"
    assert pane.pane_title == "worker;"
    assert obs_session.getenv("SESS_VAR") == "sess;"
    assert observed.getenv("SRV_VAR") == "srv;"
    assert result.values == (
        obs_session,
        None,
        None,
        second_win,
        second_win,
        pane,
        pane,
        None,
    )


def test_chain_stdout_projection_with_bind_list_and_unbind_keys(
    server: Server,
) -> None:
    """Read-returning descriptors isolate per-call stdout lines across batches."""
    server.new_session(session_name="keys-chain")
    res = (
        server.chain()
        .add(
            server.bind_key.as_command(
                "M-F12",
                "display-message bound;",
                key_table="root",
            )
        )
        .add(server.list_keys.as_command(key_table="root"))
        .add(server.unbind_key.as_command("M-F12", key_table="root"))
        .add(server.list_keys.as_command(key_table="root"))
        .run()
    )
    before_lines = res.values[1]
    after_lines = res.values[3]
    assert isinstance(before_lines, tuple)
    assert isinstance(after_lines, tuple)
    assert any("M-F12" in str(line) for line in before_lines)
    assert not any("M-F12" in str(line) for line in after_lines)
    assert res.values[0] is None and res.values[2] is None


def test_chain_stop_on_error_skips_later_batches_replay_and_refresh(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failing batch keeps earlier effects, stops dispatch, and skips refresh."""
    srv = session.server
    win = session.active_window
    refreshed = False

    def fail_if_refreshed() -> None:
        nonlocal refreshed
        refreshed = True

    monkeypatch.setattr(win, "refresh", fail_if_refreshed)

    missing_win = Window(server=srv, window_id="@999999")
    chain = (
        srv.chain()
        .add(srv.set_environment.as_command("CHAIN_BEFORE_ERR", "kept"))
        .add(win.rename_window.as_command("before-err"))
        .add(missing_win.rename_window.as_command("boom"))
        .add(srv.set_environment.as_command("CHAIN_AFTER_ERR", "skipped"))
    )

    with pytest.raises(exc.LibTmuxException):
        chain.run()

    assert srv.getenv("CHAIN_BEFORE_ERR") == "kept"
    assert not srv.getenv("CHAIN_AFTER_ERR")
    assert refreshed is False


def test_chain_batch_splitting_empty_noop_and_oversized_preflight() -> None:
    """Empty chains launch 0 clients; large chains split; oversized calls fail early."""
    fake = FakeEngine(
        responder=lambda req: TmuxResult(argv=("tmux", *req.command_args))
    )
    srv = Server(socket_name="batch_split", engine=fake)

    empty_res = srv.chain().run()
    assert empty_res == CommandChainResult(calls=(), stdout=(), batches=0, values=())
    assert fake.requests == []

    # Exceeds single MSG_COMMAND 16,364-byte ceiling across 40 calls -> splits cleanly.
    big_val = "x" * 500
    many = srv.chain(
        *(srv.set_environment.as_command(f"K_{i}", big_val) for i in range(40))
    )
    with pytest.raises(exc.TmuxCommandTooLong):
        many.flatten()
    split_res = many.run()
    assert split_res.batches == 2
    assert len(fake.requests) == 2

    # Single oversized command fails before launching any batch.
    fake.requests.clear()
    too_big = srv.chain(
        srv.set_environment.as_command("FIRST", "never-sent"),
        srv.set_environment.as_command("HUGE", "z" * 17_000),
    )
    with pytest.raises(exc.TmuxCommandTooLong):
        too_big.run()
    assert fake.requests == []


def test_chain_rejects_cross_server_non_chainable_missing_target_and_low_version() -> (
    None
):
    """Reject cross-server calls, non-chainable specs, None targets, and old tmux."""

    class OldEngine(FakeEngine):
        def tmux_version(self) -> str | None:
            return "3.5"

    srv_a = Server(socket_name="chain_a", engine=OldEngine())
    srv_b = Server(socket_name="chain_b", engine=OldEngine())

    with pytest.raises(ValueError, match="different tmux servers"):
        srv_a.chain().add(srv_b.set_environment.as_command("K", "V"))

    detached_pane = Pane(server=srv_a, pane_id=None)
    with pytest.raises(ValueError, match="pane_id is required"):
        detached_pane.clear_history.as_command()

    class CustomOwner:
        def __init__(self, server: Server) -> None:
            self.server = server

        @command(
            CommandSpec(name="attach-session", scope="session", chainable=False),
            build_argv=lambda _self: (),
        )
        def attach(self) -> None:
            return None

        @command(
            CommandSpec(name="wait-for", scope="server", since="3.8"),
            build_argv=lambda _self: ("-l", "chan"),
        )
        def gated(self) -> None:
            return None

    custom = CustomOwner(srv_a)
    with pytest.raises(ValueError, match="not marked chainable"):
        srv_a.chain().add(custom.attach.as_command())

    gated_chain = CommandChain(srv_a, custom.gated.as_command())
    with pytest.raises(exc.VersionTooLow, match=r"requires tmux 3\.8"):
        gated_chain.run()


def test_bind_dash_key_and_per_batch_error_policy(server: Server) -> None:
    """Dash-prefixed keys use '--', and error_policy='stderr' applies per batch."""
    server.new_session(session_name="dash-key-sess")
    with pytest.raises(exc.LibTmuxException, match="unknown key: -r"):
        server.bind_key("-r", "display-message dash", key_table="root")

    server.bind_key("-", "display-message dash", key_table="root")
    server.unbind_key("-", key_table="root")

    res = (
        server.chain()
        .add(server.bind_key.as_command("-", "display-message dash", key_table="root"))
        .add(server.list_keys.as_command(key_table="root"))
        .add(server.unbind_key.as_command("-", key_table="root"))
        .run()
    )
    assert any(
        "display-message dash" in str(line)
        for line in t.cast("tuple[str, ...]", res.values[1])
    )

    # An isolated returns='stdout', error_policy='stderr' batch must tolerate non-zero
    # exit without stderr even when a subsequent batch uses 'stderr_or_exit'.
    fake = FakeEngine()
    fake.enqueue(stdout=b"", stderr=b"", returncode=1)
    fake.enqueue(stdout=b"", stderr=b"", returncode=0)
    fake_srv = Server(socket_name="policy_srv", engine=fake)

    class ProbeOwner:
        def __init__(self, srv: Server) -> None:
            self.server = srv

        @command(
            CommandSpec(
                name="list-keys",
                scope="server",
                returns="stdout",
                error_policy="stderr",
            ),
            build_argv=lambda _self: (),
        )
        def soft_read(self) -> list[str]:
            return []

        @command(
            CommandSpec(
                name="send-keys",
                scope="server",
                error_policy="stderr_or_exit",
            ),
            build_argv=lambda _self: ("Enter",),
        )
        def strict_write(self) -> None:
            return None

    probe = ProbeOwner(fake_srv)
    mixed = fake_srv.chain(
        probe.soft_read.as_command(),
        probe.strict_write.as_command(),
    ).run()
    assert mixed.batches == 2
    assert mixed.values == ((), None)
