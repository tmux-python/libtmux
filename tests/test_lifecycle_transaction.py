"""Tests for compensating TmuxTransaction, plain getters, and transport bedrock."""

from __future__ import annotations

import concurrent.futures
import dataclasses
import gc
import json
import os
import pathlib
import subprocess
import threading
import types
import typing as t
import warnings

import pytest

import libtmux
from libtmux import (
    Format,
    Pane,
    ResourceReceipt,
    Server,
    Session,
    TmuxTransaction,
    Window,
    exc,
)
from libtmux._compat import _UNSET
from libtmux._internal.control_mode import ControlMode
from libtmux._internal.dispatch import CompatTmuxRequest, extract_raw_stdout
from libtmux._internal.env import resolve_socket_path
from libtmux._internal.types import StrPath
from libtmux.common import CmdArg, _tmux_needs_utf8_flag, tmux_cmd
from libtmux.formats import FORMAT_SEPARATOR
from libtmux.neo import get_output_format
from libtmux.pytest_plugin import ServerFactory
from libtmux.transaction import OWNER_GENERATION_OPTION

if t.TYPE_CHECKING:
    from libtmux._compat import _UnsetType


# ---------------------------------------------------------------------------
# 1. Shared Transport & Bedrock Tests
# ---------------------------------------------------------------------------


def test_connect_or_start_tracks_daemon_creation_and_reuse(
    TestServer: ServerFactory,
) -> None:
    """connect_or_start() boots an empty server once and marks reuse False."""
    srv1 = TestServer()
    assert srv1.created is None
    assert not srv1.is_alive()

    returned = srv1.connect_or_start()
    assert returned is srv1
    assert srv1.created is True
    assert srv1.is_alive()

    srv2 = TestServer(socket_name=srv1.socket_name)
    assert srv2.created is None
    srv2.connect_or_start()
    assert srv2.created is False
    assert srv2.is_alive()


def test_bare_server_warns_only_on_non_default_inherited_tmux(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """Bare Server() emits FutureWarning when $TMUX names a non-default socket."""
    custom_sock = tmp_path / "custom_inherited.sock"
    with monkeypatch.context() as m:
        m.setenv("TMUX", f"{custom_sock},4242,0")
        with pytest.warns(FutureWarning, match=r"Server\.from_env\(\)"):
            srv = Server()
        assert str(custom_sock) in repr(srv)

        # Explicit socket_name, socket_path, and Server.from_env() never warn.
        with warnings.catch_warnings():
            warnings.simplefilter("error", FutureWarning)
            _ = Server(socket_name="explicit_named")
            _ = Server(socket_path=custom_sock)
            _ = Server.from_env()

    # Inheriting the default socket path does not warn.
    with monkeypatch.context() as m:
        m.delenv("TMUX", raising=False)
        default_sock = resolve_socket_path()
        m.setenv("TMUX", f"{default_sock},4242,0")
        with warnings.catch_warnings():
            warnings.simplefilter("error", FutureWarning)
            _ = Server()


def test_has_session_strict_and_exact_error_predicates(
    TestServer: ServerFactory,
    tmp_path: pathlib.Path,
) -> None:
    """has_session_strict distinguishes hit, miss, stopped daemon, and bad socket."""
    stopped = TestServer()
    with pytest.raises(exc.TmuxSessionLookupError):
        stopped.has_session_strict("worker")
    with pytest.raises(exc.TmuxSessionLookupError):
        stopped.get_session("worker")

    session = stopped.new_session(session_name="worker-main")
    assert stopped.has_session_strict("worker-main") is True
    assert stopped.has_session_strict("worker") is False
    assert stopped.has_session_strict("worker", exact=False) is True

    fetched = stopped.get_session("worker-main")
    assert fetched.session_id == session.session_id
    assert fetched.created is False

    with pytest.raises(exc.TmuxObjectDoesNotExist):
        stopped.get_session("worker")

    # Broken socket (file in place of parent directory -> ENOTDIR) raises lookup error.
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("file", encoding="utf-8")
    broken = Server(socket_path=blocker / "sock")
    with pytest.raises(exc.TmuxSessionLookupError):
        broken.has_session_strict("worker-main")
    with pytest.raises(exc.TmuxSessionLookupError):
        broken.get_session("worker-main")
    with pytest.raises(exc.TmuxSessionLookupError):
        broken.get_or_create_session("worker-main")

    # Exact-prefix target-not-found predicate rejects embedded substrings.
    assert exc.is_target_not_found_error("can't find session: =worker") is True
    assert exc.is_target_not_found_error("can't find window: @9") is True
    assert exc.is_target_not_found_error("can't find pane: %9") is True
    assert exc.is_target_not_found_error("can't find client: /dev/pts/9") is True
    assert exc.is_target_not_found_error("sh: 1: can't find session: fake") is False
    assert (
        exc.is_target_not_found_error(
            "error connecting to /tmp/can't find session: x (Permission denied)"
        )
        is False
    )


def test_environment_validation_raises_tmux_environment_error(
    server: Server,
) -> None:
    """Invalid env variable names or NUL bytes raise TmuxEnvironmentError."""
    bad_envs: list[dict[str, str]] = [
        {"": "val"},
        {"BAD=KEY": "val"},
        {"BAD\x00KEY": "val"},
        {"GOOD_KEY": "bad\x00val"},
    ]
    for bad in bad_envs:
        with pytest.raises(exc.TmuxEnvironmentError) as exc_info:
            server.new_session(session_name="bad-env", environment=bad)
        assert isinstance(exc_info.value, exc.LibTmuxException)
        assert isinstance(exc_info.value, ValueError)

        with pytest.raises(exc.TmuxEnvironmentError):
            tmux_cmd("-V", env=bad)


def test_newline_in_start_directory_round_trips_cleanly(
    server: Server,
    tmp_path: pathlib.Path,
) -> None:
    """start_directory containing literal LF parses multiline -P -F output."""
    lf_dir = tmp_path / "dir_line1\ndir_line2"
    lf_dir.mkdir()

    sess = server.new_session(session_name="lf-session", start_directory=lf_dir)
    assert sess.created is True
    assert sess.session_path == str(lf_dir)

    reused = server.get_or_create_session("lf-session", start_directory=lf_dir)
    assert reused.created is False
    assert reused.session_id == sess.session_id

    win = sess.get_or_create_window("lf-win", start_directory=lf_dir)
    assert win.created is True
    pane = win.split(start_directory=lf_dir)
    assert pane.created is True


def test_c_locale_injects_utf8_flag_and_preserves_raw_streams(
    TestServer: ServerFactory,
    tmp_path: pathlib.Path,
) -> None:
    """Under LC_ALL=C without $TMUX, tmux_cmd passes -u and preserves UTF-8."""
    srv = TestServer()
    sess = srv.new_session(session_name="utf8-café", window_name="αβγ")
    assert sess.session_name == "utf8-café"

    c_env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "LC_ALL": "C",
        "LANG": "C",
    }
    if "TMUX_TMPDIR" in os.environ:
        c_env["TMUX_TMPDIR"] = os.environ["TMUX_TMPDIR"]

    assert _tmux_needs_utf8_flag(c_env) is True
    assert _tmux_needs_utf8_flag({**c_env, "LC_ALL": "en_US.UTF-8"}) is False
    assert _tmux_needs_utf8_flag({**c_env, "TMUX": "/tmp/s,1,0"}) is False

    proc = tmux_cmd(
        *srv._socket_args(env=c_env),
        "list-sessions",
        f"-F#{{session_name}}{FORMAT_SEPARATOR}#{{window_name}}",
        env=c_env,
        cwd=tmp_path,
    )
    assert "-u" in proc.cmd
    assert isinstance(proc._raw_stdout, bytes)
    assert isinstance(proc._raw_stderr, bytes)
    assert proc.stdout == [f"utf8-café{FORMAT_SEPARATOR}αβγ"]


def test_dead_pane_and_window_repr_spawn_zero_subprocesses(
    TestServer: ServerFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pane.__repr__ and Window.__repr__ render cached state with zero Popen calls."""
    srv = TestServer()
    sess = srv.new_session(session_name="repr-sess", window_name="repr-win")
    win = sess.active_window
    pane = win.split()
    pane_id = pane.pane_id
    win_id = win.window_id
    assert pane_id is not None
    assert win_id is not None

    pane.kill()
    sess.kill()
    srv.kill()

    def forbid_popen(*_args: object, **_kwargs: object) -> t.NoReturn:
        msg = "repr() must never spawn a subprocess"
        raise AssertionError(msg)

    monkeypatch.setattr(subprocess, "Popen", forbid_popen)

    rendered_pane = repr(pane)
    rendered_win = repr(win)
    assert pane_id in rendered_pane
    assert win_id in rendered_win
    assert repr(Pane(server=srv, pane_id="%77")) == "Pane(%77)"
    assert repr(Pane(server=srv)) == "Pane()"
    assert repr(Window(server=srv, window_id="@77")) == "Window(@77)"


def test_control_mode_closes_pipes_without_resource_warning(
    server: Server,
    session: Session,
) -> None:
    """ControlMode._terminate closes stdout and stderr cleanly under -W error."""
    with warnings.catch_warnings():
        warnings.simplefilter("error", ResourceWarning)
        with ControlMode(server=server, session=session) as ctl:
            proc = ctl._proc
            assert ctl.client_name != ""
        assert proc.stdout is not None and proc.stdout.closed
        assert proc.stderr is not None and proc.stderr.closed
        del ctl
        del proc
        gc.collect()
        gc.collect()


def test_ownership_flags_unowned_enter_warning_and_break_pane_created(
    server: Server,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Plain handles track .created, warn on unowned with, and check break_pane."""
    for forbidden in ("find_or_create_session", "create_session", "reuse_session"):
        assert not hasattr(Server, forbidden)

    created_sess = server.get_or_create_session("owned-sess", window_name="main")
    assert created_sess.created is True
    assert created_sess.kill_on_exit is None

    reused_sess = server.get_or_create_session("owned-sess")
    assert reused_sess.created is False
    assert reused_sess.kill_on_exit is False
    with warnings.catch_warnings():
        warnings.simplefilter("error", FutureWarning)
        with reused_sess:
            pass
    assert server.has_session_strict("owned-sess") is True

    # Reconcile duplicate session race in get_or_create_session.
    orig_get = server.get_session
    calls = 0

    def racing_get_session(name: str, *, kill_on_exit: bool | None = None) -> Session:
        nonlocal calls
        calls += 1
        if calls == 1:
            server.new_session(session_name=name)
            raise exc.TmuxObjectDoesNotExist(
                obj_key="session_name",
                obj_id=name,
                list_cmd="list-sessions",
                list_extra_args=(),
            )
        return orig_get(name, kill_on_exit=kill_on_exit)

    with monkeypatch.context() as m:
        m.setattr(server, "get_session", racing_get_session)
        raced = server.get_or_create_session("raced-sess")
    assert raced.created is False
    assert raced.kill_on_exit is False
    assert server.has_session_strict("raced-sess") is True

    # Unowned lookup handles emit FutureWarning on __enter__.
    borrowed = server.get_session("raced-sess")
    assert borrowed.created is False
    with pytest.warns(FutureWarning, match="unowned Session"), borrowed:
        pass
    assert server.has_session_strict("raced-sess") is False

    # Format-typed names also work cleanly with get_or_create_window.
    fmt_win = created_sess.get_or_create_window(Format("#{session_name}-fmt"))
    assert fmt_win.created is True
    assert fmt_win.window_name == "owned-sess-fmt"
    fmt_win_reused = created_sess.get_or_create_window(Format("#{session_name}-fmt"))
    assert fmt_win_reused.created is False

    # Window get_or_create_window + break_pane _created check.
    w_reused = created_sess.get_or_create_window("main")
    assert w_reused.created is False
    assert w_reused.kill_on_exit is False
    with warnings.catch_warnings():
        warnings.simplefilter("error", FutureWarning)
        with w_reused:
            pass
    assert created_sess.get_window("main").window_id == w_reused.window_id

    split_pane = w_reused.split()
    assert split_pane.created is True
    broken_new = split_pane.break_pane(window_name="broken-out")
    assert broken_new.created is True

    sole_pane = broken_new.active_pane
    assert sole_pane is not None
    broken_same = sole_pane.break_pane(window_name="relinked-sole")
    assert broken_same.window_id == broken_new.window_id
    assert broken_same.created is False


# ---------------------------------------------------------------------------
# 2. Multi-step server.transaction() Commit, LIFO Rollback & Adoption Fencing
# ---------------------------------------------------------------------------


def test_transaction_lifo_rollback_preserves_borrowed_session_and_reused_window(
    server: Server,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Failure after split rolls back pane -> new window, sparing borrowed objects."""
    existing_sess = server.new_session(
        session_name="borrowed-base", window_name="win-1"
    )
    win1 = existing_sess.active_window

    dispatched_kills: list[str] = []
    real_exec = libtmux.server._exec_server_cmd

    def spy_exec(
        srv: Server,
        cmd: str,
        *args: StrPath | int,
        target: str | int | None = None,
        timeout: float | _UnsetType | None = _UNSET,
        env: t.Mapping[str, str] | None = None,
        inherit_env: bool = True,
        scrub_tmux_env: bool = False,
        cwd: StrPath | None = None,
        client_args: t.Sequence[str] = (),
    ) -> tmux_cmd:
        joined = " ".join([cmd, *(str(a) for a in args)])
        dispatched_kills.extend(
            kind
            for kind in ("kill-pane", "kill-window", "kill-session", "kill-server")
            if kind in joined
        )
        return real_exec(
            srv,
            cmd,
            *args,
            target=target,
            timeout=timeout,
            env=env,
            inherit_env=inherit_env,
            scrub_tmux_env=scrub_tmux_env,
            cwd=cwd,
            client_args=client_args,
        )

    monkeypatch.setattr(libtmux.transaction, "_exec_server_cmd", spy_exec)

    created_win_id: str | None = None
    created_pane_id: str | None = None

    with (
        pytest.raises(RuntimeError, match="db insert failed"),
        server.transaction() as tx,
    ):
        sess = tx.get_or_create_session("borrowed-base")
        assert sess.created is False
        reused_w1 = tx.get_or_create_window(sess, "win-1")
        assert reused_w1.created is False
        assert reused_w1.window_id == win1.window_id

        created_w2 = tx.get_or_create_window(sess, "win-2")
        assert created_w2.created is True
        created_win_id = created_w2.window_id

        split_p = tx.split(reused_w1)
        assert split_p.created is True
        created_pane_id = split_p.pane_id

        assert [r.kind for r in tx.owned] == ["window", "pane"]
        assert tx.committed is False
        msg = "db insert failed"
        raise RuntimeError(msg)

    assert dispatched_kills == ["kill-pane", "kill-window"]
    assert server.has_session_strict("borrowed-base") is True
    remaining_win_ids = [w.window_id for w in existing_sess.windows]
    assert win1.window_id in remaining_win_ids
    assert created_win_id not in remaining_win_ids
    assert created_pane_id not in [p.pane_id for p in existing_sess.panes]


def test_transaction_commit_keeps_all_created_topology_alive(
    TestServer: ServerFactory,
) -> None:
    """A single tx.commit() disarms rollback across server, session, window, pane."""
    srv = TestServer()

    with srv.transaction() as tx:
        tx.connect_or_start()
        sess = tx.new_session(session_name="committed-sess", window_name="w0")
        win = tx.new_window(sess, window_name="w1")
        pane = tx.split(win)
        assert [r.kind for r in tx.owned] == ["server", "session", "window", "pane"]
        tx.commit()
        tx.commit()  # Idempotent.
        assert tx.committed is True
        assert tx.pending == ()

    assert srv.is_alive() is True
    assert srv.has_session_strict("committed-sess") is True
    assert win.window_id in [w.window_id for w in sess.windows]
    assert pane.pane_id in [p.pane_id for p in win.panes]
    assert len(tx.owned) == 4


def test_transaction_connect_or_start_rolls_back_started_daemon(
    TestServer: ServerFactory,
) -> None:
    """If tx.connect_or_start() booted the daemon, rollback stops it cleanly."""
    srv = TestServer()
    with pytest.raises(ValueError, match="abort boot"), srv.transaction() as tx:
        tx.connect_or_start()
        _ = tx.new_session(session_name="ephemeral")
        assert srv.is_alive() is True
        msg = "abort boot"
        raise ValueError(msg)

    assert srv.is_alive() is False


def test_adopt_preexisting_server_session_window_pane_and_stale_owner_refusal(
    TestServer: ServerFactory,
) -> None:
    """Adopting unowned resources reaps on same daemon and refuses after replacement."""
    # 1. Adopting unowned Pane, Window, Session, and Server destroys them on exit.
    srv = TestServer()
    sess = srv.new_session(session_name="unowned-s", window_name="unowned-w0")
    win = sess.new_window(window_name="unowned-w1")
    pane = win.split()

    with srv.transaction() as reap_pane:
        reap_pane.adopt(pane)
    assert pane.pane_id not in [p.pane_id for p in win.panes]

    with srv.transaction() as reap_win:
        reap_win.adopt(win)
    assert win.window_id not in [w.window_id for w in sess.windows]

    with srv.transaction() as reap_sess:
        reap_sess.adopt(sess)
    assert not srv.is_alive()  # Last session exited default exit-empty server.

    srv.connect_or_start()
    with srv.transaction() as reap_srv:
        reap_srv.adopt(srv)
    assert not srv.is_alive()

    # 2. Daemon replacement on the SAME socket refuses stale receipts for all 4 kinds!
    socket_name = f"{srv.socket_name}_reincarnated"
    daemon1 = TestServer(socket_name=socket_name)
    d1_sess = daemon1.new_session(session_name="victim-or-innocent", window_name="w0")
    d1_win = d1_sess.new_window(window_name="w1")
    d1_pane = d1_win.split()

    r_server = daemon1.adopt(daemon1)
    r_sess = daemon1.adopt(d1_sess)
    r_win = daemon1.adopt(d1_win)
    r_pane = daemon1.adopt(d1_pane)

    daemon1.kill()
    assert not daemon1.is_alive()

    daemon2 = TestServer(socket_name=socket_name)
    d2_sess = daemon2.new_session(session_name="innocent-new", window_name="w0")
    d2_win = d2_sess.new_window(window_name="w1")
    d2_pane = d2_win.split()

    for stale_receipt in (r_pane, r_win, r_sess, r_server):
        with pytest.raises(exc.StaleTmuxOwner) as stale_err:
            daemon2.reap(stale_receipt)
        assert stale_err.value.receipt == stale_receipt

    # Same-PID + same-start_time owner_generation rotation also triggers StaleTmuxOwner!
    live_receipt = daemon2.adopt(d2_sess)
    daemon2.cmd("set-option", "-s", OWNER_GENERATION_OPTION, "rotated_generation_token")
    with pytest.raises(exc.StaleTmuxOwner):
        daemon2.reap(live_receipt)

    # Innocent daemon2 topology is 100% intact.
    assert daemon2.is_alive()
    assert daemon2.has_session_strict("innocent-new")
    assert d2_win.window_id in [w.window_id for w in d2_sess.windows]
    assert d2_pane.pane_id in [p.pane_id for p in d2_win.panes]


def test_rollback_continues_across_siblings_and_supports_retry(
    server: Server,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rollback collects all errors across siblings and retains failed receipts."""
    base = server.new_session(session_name="sibling-host", window_name="keep")
    win_early = base.new_window(window_name="sibling-early")
    win_late = base.new_window(window_name="sibling-late")

    stale_receipt = dataclasses.replace(
        server.adopt(base),
        object_id="$999",
        owner_generation="wrong_owner_generation",
    )

    body_boom = RuntimeError("mid-flight failure")
    tx = server.transaction()
    with (
        pytest.raises(exc.TransactionRollbackError) as err_info,
        tx,
    ):
        tx.adopt(win_early)
        tx.adopt_receipt(stale_receipt)
        tx.adopt(win_late)
        raise body_boom

    rb_err = err_info.value
    assert isinstance(rb_err, exc.CreationCleanupError)
    assert rb_err.body_error is body_boom
    assert rb_err.__cause__ is body_boom
    assert len(rb_err.rollback_errors) == 1
    assert isinstance(rb_err.rollback_errors[0], exc.StaleTmuxOwner)
    assert rb_err.receipts == (stale_receipt,)
    assert tx.pending == (stale_receipt,)

    # Both healthy siblings (before AND after stale_receipt) were still cleaned up!
    surviving_ids = [w.window_id for w in base.windows]
    assert win_early.window_id not in surviving_ids
    assert win_late.window_id not in surviving_ids
    assert server.has_session_strict("sibling-host")

    # Retry after transient transport error succeeds on the second rollback() call!
    win_retry = base.new_window(window_name="transient-fail")
    tx_retry = server.transaction()
    tx_retry.adopt(win_retry)
    real_reap = libtmux.transaction.reap_receipt
    flaky_calls = 0

    def flaky_reap(srv: Server, receipt: ResourceReceipt) -> None:
        nonlocal flaky_calls
        flaky_calls += 1
        if flaky_calls == 1:
            msg = "transient ssh socket hiccup"
            raise exc.TmuxTransportError(msg)
        real_reap(srv, receipt)

    with monkeypatch.context() as m:
        m.setattr(libtmux.transaction, "reap_receipt", flaky_reap)
        with pytest.raises(exc.TransactionRollbackError) as retry_err:
            tx_retry.rollback()
        assert len(retry_err.value.receipts) == 1
        assert win_retry.window_id in [w.window_id for w in base.windows]

        tx_retry.rollback()
    assert tx_retry.pending == ()
    assert win_retry.window_id not in [w.window_id for w in base.windows]


# ---------------------------------------------------------------------------
# 3. Four Downstream Integration Scenarios
# ---------------------------------------------------------------------------


def test_downstream_cao_create_terminal_rollback_and_adopted_delete(
    server: Server,
    tmp_path: pathlib.Path,
) -> None:
    """CAO: create_terminal rolls back window on DB failure while sparing session."""
    team_sess = server.new_session(session_name="cao-team", window_name="lead")
    log_path = tmp_path / "term_abc123.log"
    log_path.touch()

    with (
        pytest.raises(RuntimeError, match="sqlite IntegrityError"),
        server.transaction() as tx,
    ):
        sess = tx.get_or_create_session("cao-team", x=120, y=40)
        win = tx.new_window(
            sess,
            window_name="q-worker",
            environment={"CAO_TERMINAL_ID": "abc123"},
        )
        pane = win.active_pane
        assert pane is not None
        pane.pipe(f"cat >> {log_path}")
        msg = "sqlite IntegrityError"
        raise RuntimeError(msg)

    assert server.has_session_strict("cao-team")
    assert [w.window_name for w in team_sess.windows] == ["lead"]

    # Adopted delete of a pre-existing worker window.
    worker_win = team_sess.new_window(window_name="adopted-worker")
    receipt = server.adopt(worker_win)
    server.reap(receipt)
    assert [w.window_name for w in team_sess.windows] == ["lead"]


def test_downstream_tmuxp_workspace_builder_dimensions_rollback_and_commit(
    server: Server,
    tmp_path: pathlib.Path,
) -> None:
    """tmuxp: x/y dimensions + multi-window workspace rolls back on error or commits."""
    with (
        pytest.raises(ValueError, match="bad layout in window 3"),
        server.transaction() as tx,
    ):
        sess = tx.get_or_create_session(
            "tmuxp-app",
            start_directory=tmp_path,
            window_name="editor",
            x=132,
            y=43,
        )
        assert sess.window_width == "132"
        assert sess.window_height == "43"
        w_server = tx.new_window(sess, window_name="web", start_directory=tmp_path)
        _ = tx.split(w_server, start_directory=tmp_path)
        _ = tx.new_window(sess, window_name="logs", start_directory=tmp_path)
        msg = "bad layout in window 3"
        raise ValueError(msg)

    assert not server.has_session("tmuxp-app")

    with server.transaction() as tx:
        sess = tx.get_or_create_session(
            "tmuxp-app",
            start_directory=tmp_path,
            window_name="editor",
            x=132,
            y=43,
        )
        w_server = tx.new_window(sess, window_name="web", start_directory=tmp_path)
        _ = tx.split(w_server, start_directory=tmp_path)
        tx.commit()

    assert server.has_session_strict("tmuxp-app") is True
    assert sorted(w.window_name or "" for w in sess.windows) == ["editor", "web"]
    assert len(w_server.panes) == 2


def test_downstream_openhands_lf_cwd_and_stale_reaper(
    TestServer: ServerFactory,
    tmp_path: pathlib.Path,
) -> None:
    """OpenHands: LF work_dir works and stale reaper refuses replaced daemon."""
    lf_work_dir = tmp_path / "openhands_ws\nissue_42"
    lf_work_dir.mkdir()

    srv = TestServer()
    with srv.transaction() as tx:
        sess = tx.new_session(
            session_name="openhands-root-1",
            start_directory=lf_work_dir,
            x=200,
            y=60,
        )
        term_win = tx.new_window(
            sess,
            window_name="terminal",
            start_directory=lf_work_dir,
        )
        assert term_win.active_pane is not None
        tx.adopt(sess)
        tx.commit()
    reaper_receipt = srv.adopt(sess)

    assert sess.session_path == str(lf_work_dir)

    # Daemon restarts; a new OpenHands session gets $0 on the same socket.
    srv.kill()
    srv2 = TestServer(socket_name=srv.socket_name)
    fresh_sess = srv2.new_session(session_name="openhands-fresh")

    # Both stored ResourceReceipt and stale Session handle refuse to kill $0!
    with pytest.raises(exc.StaleTmuxOwner):
        srv2.reap(reaper_receipt)
    with pytest.raises(exc.StaleTmuxOwner):
        srv2.reap(sess)
    assert srv2.has_session_strict(fresh_sess.session_name or "openhands-fresh")


def test_downstream_libtmux_mcp_cross_request_serialized_fenced_kill(
    TestServer: ServerFactory,
) -> None:
    """libtmux-mcp: JSON-serialized ResourceReceipt reaps across stateless requests."""
    srv_req1 = TestServer()
    with srv_req1.transaction() as tx:
        sess = tx.new_session(session_name="mcp-task", window_name="runner")
        pane = tx.split(sess.active_window)
        tx.commit()

    pane_receipt = next(r for r in tx.owned if r.kind == "pane")
    wire_json = json.dumps(pane_receipt.to_dict())

    # Request 2 reconstructs Server and ResourceReceipt from wire JSON.
    srv_req2 = Server(socket_name=srv_req1.socket_name)
    rehydrated = ResourceReceipt.from_dict(json.loads(wire_json))
    assert srv_req2.reap(rehydrated) is True
    assert srv_req2.reap(rehydrated) is False
    assert pane.pane_id not in [p.pane_id for p in sess.panes]


# ---------------------------------------------------------------------------
# 4. Custom `Server.cmd` & Remote SSH FakeEngine Seam Compatibility
# ---------------------------------------------------------------------------


class RemoteFakeEngine:
    """In-memory simulated SSH tmux engine requiring zero local tmux processes."""

    endpoint: str = "ssh://remote-agent-host"

    def __init__(self) -> None:
        self.pid = 948_210
        self.start_time = 1_765_000_000
        self.socket_path = "/var/run/remote-tmux-999/default"
        self.running = False
        self.owner_gen = ""
        self.sessions: dict[str, tuple[str, str]] = {}  # id -> (name, path)
        self.windows: dict[str, tuple[str, str]] = {}  # id -> (session_id, name)
        self.panes: dict[str, tuple[str, str]] = {}  # id -> (session_id, window_id)
        self._next_s = 0
        self._next_w = 0
        self._next_p = 0
        self.requests: list[tuple[str, ...]] = []

    def tmux_version(self) -> str:
        """Return simulated remote tmux version."""
        return "3.7"

    def restart_remote_daemon(self) -> None:
        """Simulate remote daemon replacement with a new PID and clean tables."""
        self.pid += 777
        self.start_time += 5
        self.owner_gen = ""
        self.sessions.clear()
        self.windows.clear()
        self.panes.clear()
        self._next_s = 0
        self._next_w = 0
        self._next_p = 0
        self.running = True

    def _format_row(
        self,
        list_cmd: str,
        *,
        sid: str,
        sname: str,
        spath: str,
        wid: str,
        wname: str,
        pid_pane: str,
    ) -> str:
        fields, _ = get_output_format(list_cmd, "3.7")
        mapping = {
            "pid": str(self.pid),
            "start_time": str(self.start_time),
            "socket_path": self.socket_path,
            "session_id": sid,
            "session_name": sname,
            "session_path": spath,
            "window_id": wid,
            "window_index": "1",
            "window_name": wname,
            "window_active": "1",
            "pane_id": pid_pane,
            "pane_index": "0",
            "pane_active": "1",
        }
        return (
            FORMAT_SEPARATOR.join(mapping.get(f, "") for f in fields) + FORMAT_SEPARATOR
        )

    def execute(self, request: CompatTmuxRequest) -> types.SimpleNamespace:
        """Interpret simulated tmux commands entirely in memory."""
        self.requests.append(request.command_args)
        cmds: tuple[tuple[str, ...], ...] = request.commands
        first = cmds[0][0]

        if first == "start-server":
            assert len(cmds) == 2
            assert request.env is not None
            assert len(request.env) == 1
            assert "PATH" not in request.env
            was_running = self.running
            self.running = True
            if not self.owner_gen:
                self.owner_gen = "11223344556677889900aabbccddeeff"
            marker = "existing" if was_running else "created"
            out = (
                f"{marker}|{self.pid}|{self.start_time}|"
                f"{self.owner_gen}|{self.socket_path}\n"
            )
            return types.SimpleNamespace(
                argv=("ssh-tmux", *request.command_args),
                stdout=out.encode(),
                stderr=b"",
                returncode=0,
            )

        if not self.running and first != "new-session":
            return types.SimpleNamespace(
                argv=("ssh-tmux", *request.command_args),
                stdout=b"",
                stderr=f"no server running on {self.socket_path}\n".encode(),
                returncode=1,
            )

        if first == "display-message" and len(cmds) == 1:
            return types.SimpleNamespace(
                argv=("ssh-tmux", *request.command_args),
                stdout=f"{self.pid}\t{self.start_time}\t{self.socket_path}\n".encode(),
                stderr=b"",
                returncode=0,
            )

        if first == "has-session":
            target = cmds[0][cmds[0].index("-t") + 1].lstrip("=")
            exists = any(name == target for name, _ in self.sessions.values())
            if exists:
                return types.SimpleNamespace(
                    argv=("ssh-tmux",), stdout=b"", stderr=b"", returncode=0
                )
            return types.SimpleNamespace(
                argv=("ssh-tmux",),
                stdout=b"",
                stderr=f"can't find session: ={target}\n".encode(),
                returncode=1,
            )

        if first == "new-session":
            assert request.env is None
            self.running = True
            sname = f"s{self._next_s}"
            wname = "sh"
            spath = "/remote/work"
            for idx, tok in enumerate(cmds[0]):
                if tok.startswith("-s") and len(tok) > 2:
                    sname = tok[2:]
                elif tok == "-n" and idx + 1 < len(cmds[0]):
                    wname = cmds[0][idx + 1]
                elif tok == "-c" and idx + 1 < len(cmds[0]):
                    spath = cmds[0][idx + 1]
            if any(existing == sname for existing, _ in self.sessions.values()):
                return types.SimpleNamespace(
                    argv=("ssh-tmux",),
                    stdout=b"",
                    stderr=f"duplicate session: {sname}\n".encode(),
                    returncode=1,
                )
            if len(cmds) >= 2 and cmds[1][0] == "set-option" and not self.owner_gen:
                self.owner_gen = cmds[1][3]
            elif not self.owner_gen:
                self.owner_gen = "11223344556677889900aabbccddeeff"
            sid = f"${self._next_s}"
            wid = f"@{self._next_w}"
            pane_id = f"%{self._next_p}"
            self._next_s += 1
            self._next_w += 1
            self._next_p += 1
            self.sessions[sid] = (sname, spath)
            self.windows[wid] = (sid, wname)
            self.panes[pane_id] = (sid, wid)
            row = self._format_row(
                "list-sessions",
                sid=sid,
                sname=sname,
                spath=spath,
                wid=wid,
                wname=wname,
                pid_pane=pane_id,
            )
            probe = (
                f"__libtmux_id__:{self.pid}:{self.start_time}:"
                f"{self.owner_gen}:{self.socket_path}"
            )
            return types.SimpleNamespace(
                argv=("ssh-tmux",),
                stdout=f"{row}\n{probe}\n".encode(),
                stderr=b"",
                returncode=0,
            )

        if first == "new-window":
            wname = "win"
            sid = next(iter(self.sessions))
            for idx, tok in enumerate(cmds[0]):
                if tok == "-n" and idx + 1 < len(cmds[0]):
                    wname = cmds[0][idx + 1]
                elif tok == "-t" and idx + 1 < len(cmds[0]):
                    sid = cmds[0][idx + 1].partition(":")[0]
                elif tok.startswith("-t") and len(tok) > 2:
                    sid = tok[2:].partition(":")[0]
            if "-S" in cmds[0] and any(
                v == (sid, wname) for v in self.windows.values()
            ):
                probe = (
                    f"__libtmux_id__:{self.pid}:{self.start_time}:"
                    f"{self.owner_gen}:{self.socket_path}"
                )
                return types.SimpleNamespace(
                    argv=("ssh-tmux",),
                    stdout=f"{probe}\n".encode(),
                    stderr=b"",
                    returncode=0,
                )
            if len(cmds) >= 2 and cmds[1][0] == "set-option" and not self.owner_gen:
                self.owner_gen = cmds[1][3]
            wid = f"@{self._next_w}"
            pane_id = f"%{self._next_p}"
            self._next_w += 1
            self._next_p += 1
            self.windows[wid] = (sid, wname)
            self.panes[pane_id] = (sid, wid)
            probe = (
                f"__libtmux_id__:{self.pid}:{self.start_time}:"
                f"{self.owner_gen}:{self.socket_path}"
            )
            return types.SimpleNamespace(
                argv=("ssh-tmux",),
                stdout=f"{wid}\n{probe}\n".encode(),
                stderr=b"",
                returncode=0,
            )

        if first == "split-window":
            target_tok = cmds[0][cmds[0].index("-t") + 1]
            if target_tok.startswith("%"):
                sid, wid = self.panes[target_tok]
            else:
                wid = target_tok
                sid = self.windows[wid][0]
            if len(cmds) >= 2 and cmds[1][0] == "set-option" and not self.owner_gen:
                self.owner_gen = cmds[1][3]
            pane_id = f"%{self._next_p}"
            self._next_p += 1
            self.panes[pane_id] = (sid, wid)
            probe = (
                f"__libtmux_id__:{self.pid}:{self.start_time}:"
                f"{self.owner_gen}:{self.socket_path}"
            )
            return types.SimpleNamespace(
                argv=("ssh-tmux",),
                stdout=f"{pane_id}{FORMAT_SEPARATOR}\n{probe}\n".encode(),
                stderr=b"",
                returncode=0,
            )

        if first in {"list-sessions", "list-windows", "list-panes"} and len(cmds) == 1:
            lines: list[str] = []
            if first == "list-sessions":
                for sid, (sname, spath) in self.sessions.items():
                    wid = next(
                        (k for k, v in self.windows.items() if v[0] == sid), "@0"
                    )
                    wname = self.windows.get(wid, (sid, "sh"))[1]
                    pid_p = next(
                        (k for k, v in self.panes.items() if v[1] == wid), "%0"
                    )
                    lines.append(
                        self._format_row(
                            first,
                            sid=sid,
                            sname=sname,
                            spath=spath,
                            wid=wid,
                            wname=wname,
                            pid_pane=pid_p,
                        )
                    )
            elif first == "list-windows":
                for wid, (sid, wname) in self.windows.items():
                    sname, spath = self.sessions[sid]
                    pid_p = next(
                        (k for k, v in self.panes.items() if v[1] == wid), "%0"
                    )
                    lines.append(
                        self._format_row(
                            first,
                            sid=sid,
                            sname=sname,
                            spath=spath,
                            wid=wid,
                            wname=wname,
                            pid_pane=pid_p,
                        )
                    )
            else:
                for pid_p, (sid, wid) in self.panes.items():
                    sname, spath = self.sessions[sid]
                    wname = self.windows[wid][1]
                    lines.append(
                        self._format_row(
                            first,
                            sid=sid,
                            sname=sname,
                            spath=spath,
                            wid=wid,
                            wname=wname,
                            pid_pane=pid_p,
                        )
                    )
            return types.SimpleNamespace(
                argv=("ssh-tmux",),
                stdout=("\n".join(lines) + ("\n" if lines else "")).encode(),
                stderr=b"",
                returncode=0,
            )

        if first == "set-option" and len(cmds) == 2:
            if not self.owner_gen:
                self.owner_gen = cmds[0][3]
            sub = cmds[1][0]
            header = FORMAT_SEPARATOR.join(
                [self.socket_path, str(self.pid), str(self.start_time), self.owner_gen]
            )
            if sub == "display-message":
                out = f"{header}{FORMAT_SEPARATOR}\n"
            elif sub == "list-sessions":
                out = "".join(
                    f"{header}{FORMAT_SEPARATOR}{sid}{FORMAT_SEPARATOR}\n"
                    for sid in self.sessions
                )
            elif sub == "list-windows":
                out = "".join(
                    f"{header}{FORMAT_SEPARATOR}{sid}{FORMAT_SEPARATOR}{wid}{FORMAT_SEPARATOR}\n"
                    for wid, (sid, _) in self.windows.items()
                )
            else:
                out = "".join(
                    f"{header}{FORMAT_SEPARATOR}{sid}{FORMAT_SEPARATOR}{wid}{FORMAT_SEPARATOR}{pid_p}{FORMAT_SEPARATOR}\n"
                    for pid_p, (sid, wid) in self.panes.items()
                )
            return types.SimpleNamespace(
                argv=("ssh-tmux",), stdout=out.encode(), stderr=b"", returncode=0
            )

        if first == "if-shell" and len(cmds) == 1:
            cond = cmds[0][2]
            kill_cmd = cmds[0][3]
            marker = cmds[0][4]
            expected_cond = (
                f"#{{&&:#{{==:#{{pid}},{self.pid}}},"
                f"#{{&&:#{{==:#{{start_time}},{self.start_time}}},"
                f"#{{==:#{{{OWNER_GENERATION_OPTION}}},{self.owner_gen}}}}}}}"
            )
            if cond != expected_cond:
                return types.SimpleNamespace(
                    argv=("ssh-tmux",),
                    stdout=b"",
                    stderr=f"unknown command: {marker}\n".encode(),
                    returncode=1,
                )
            parts = [p.strip("'") for p in kill_cmd.split()]
            if parts[0] == "kill-pane":
                self.panes.pop(parts[2], None)
            elif parts[0] == "kill-window":
                wid = parts[2]
                self.windows.pop(wid, None)
                self.panes = {k: v for k, v in self.panes.items() if v[1] != wid}
            elif parts[0] == "kill-session":
                sid = parts[2]
                self.sessions.pop(sid, None)
                self.windows = {k: v for k, v in self.windows.items() if v[0] != sid}
                self.panes = {k: v for k, v in self.panes.items() if v[0] != sid}
            elif parts[0] == "kill-server":
                self.running = False
                self.sessions.clear()
                self.windows.clear()
                self.panes.clear()
            return types.SimpleNamespace(
                argv=("ssh-tmux",), stdout=b"", stderr=b"", returncode=0
            )

        msg = f"Unhandled fake request: {request.command_args!r}"
        raise AssertionError(msg)


def test_remote_fake_engine_and_custom_server_cmd_zero_not_implemented(
    monkeypatch: pytest.MonkeyPatch,
    TestServer: ServerFactory,
) -> None:
    """FakeEngine + custom Server.cmd subclasses run full transactions cleanly."""
    fake = RemoteFakeEngine()

    def forbid_local_popen(*_a: object, **_kw: object) -> t.NoReturn:
        msg = "Remote FakeEngine must never spawn a local subprocess"
        raise AssertionError(msg)

    with monkeypatch.context() as m:
        m.setattr(subprocess, "Popen", forbid_local_popen)
        remote_srv = Server(
            socket_path="/var/run/remote-tmux-999/" + ("deep_" * 30) + "sock",
            tmux_bin="/nonexistent-remote-tmux-binary",
            engine=fake,
        )
        remote_srv.connect_or_start()
        assert remote_srv.created is True
        assert remote_srv.has_session_strict("remote-work") is False

        with (
            pytest.raises(RuntimeError, match="remote step failed"),
            remote_srv.transaction() as tx,
        ):
            assert isinstance(tx, TmuxTransaction)
            s = tx.get_or_create_session("remote-work", window_name="main")
            w = tx.get_or_create_window(s, "agent")
            _ = tx.split(w)
            assert len(fake.windows) == 2
            assert len(fake.panes) == 3
            msg = "remote step failed"
            raise RuntimeError(msg)

        assert fake.sessions == {}
        assert fake.windows == {}
        assert fake.panes == {}

        # Commit on remote engine, then simulate remote daemon replacement.
        with remote_srv.transaction() as tx:
            s = tx.get_or_create_session("remote-kept")
            tx.commit()
        remote_receipt = tx.owned[0]
        assert remote_receipt.server_pid == 948_210

        fake.restart_remote_daemon()
        _ = remote_srv.new_session(session_name="remote-new-gen")
        with pytest.raises(exc.StaleTmuxOwner):
            remote_srv.reap(remote_receipt)
        assert remote_srv.has_session_strict("remote-new-gen") is True

    # Verify a custom legacy Server.cmd subclass runs transactions cleanly.
    real_srv = TestServer()

    class LegacyCustomCmdServer(Server):
        def cmd(
            self,
            cmd: str,
            *args: CmdArg,
            target: str | int | None = None,
            timeout: float | _UnsetType | None = _UNSET,
        ) -> tmux_cmd:
            return super().cmd(cmd, *args, target=target, timeout=timeout)

    custom_srv = LegacyCustomCmdServer(socket_name=real_srv.socket_name)
    custom_srv.connect_or_start()
    with custom_srv.transaction() as tx:
        s = tx.get_or_create_session("custom-cmd-sess")
        w = tx.get_or_create_window(s, "custom-win")
        _ = tx.split(w)
        tx.commit()
    assert custom_srv.has_session_strict("custom-cmd-sess") is True

    class _Carrier:
        result = types.SimpleNamespace(stdout=b"result-stream\n")
        _raw_stdout = b"legacy-stream\n"

    assert extract_raw_stdout(_Carrier()) == b"result-stream\n"
    assert not hasattr(Server, "reap_scope")


def test_pruned_rollback_cli_exit_empty_and_concurrent_races(
    TestServer: ServerFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ancestor pruning kills 1 session in 1 command; CLI exit-empty and races hold."""
    import shutil

    tmux_bin = shutil.which("tmux")
    assert tmux_bin is not None

    # 1. 1 session + 3 windows + 6 panes rolls back in 1 single kill-session command!
    srv = TestServer()
    srv.connect_or_start()
    dispatched_kills: list[str] = []
    real_exec = libtmux.transaction._exec_server_cmd

    def count_kills(
        s: Server,
        cmd: str,
        *args: StrPath | int,
        target: str | int | None = None,
        timeout: float | _UnsetType | None = _UNSET,
        env: t.Mapping[str, str] | None = None,
        inherit_env: bool = True,
        scrub_tmux_env: bool = False,
        cwd: StrPath | None = None,
        client_args: t.Sequence[str] = (),
    ) -> tmux_cmd:
        joined = " ".join([cmd, *(str(a) for a in args)])
        dispatched_kills.extend(
            k
            for k in ("kill-pane", "kill-window", "kill-session", "kill-server")
            if k in joined
        )
        return real_exec(
            s,
            cmd,
            *args,
            target=target,
            timeout=timeout,
            env=env,
            inherit_env=inherit_env,
            scrub_tmux_env=scrub_tmux_env,
            cwd=cwd,
            client_args=client_args,
        )

    monkeypatch.setattr(libtmux.transaction, "_exec_server_cmd", count_kills)

    with pytest.raises(RuntimeError, match="abort workspace"), srv.transaction() as tx:
        sess = tx.new_session(session_name="big-ws", x=160, y=60)
        for idx in range(3):
            w = tx.new_window(sess, window_name=f"w{idx}")
            _ = tx.split(w)
            _ = tx.split(w)
        assert len(tx.pending) == 10
        msg = "abort workspace"
        raise RuntimeError(msg)

    assert dispatched_kills == ["kill-session"]
    assert srv.has_session_strict("big-ws") is False

    # 2. Pre-existing CLI server preserves exit-empty == "on" and created == False.
    cli_srv = TestServer()
    assert cli_srv.socket_name is not None
    subprocess.run(
        [
            tmux_bin,
            f"-L{cli_srv.socket_name}",
            "-f/dev/null",
            "new-session",
            "-d",
            "-s",
            "cli-work",
        ],
        check=True,
    )
    with cli_srv.transaction() as tx:
        tx.connect_or_start()
        assert cli_srv.created is False
        assert tx.pending == ()
        assert cli_srv.cmd("show-options", "-sv", "exit-empty").stdout == ["on"]
    assert cli_srv.has_session_strict("cli-work") is True

    # 3. 6-worker concurrent tx.connect_or_start(): 1 creator, 5 rollbacks spare it!
    race_srv = TestServer()
    assert race_srv.socket_name is not None
    sock_name = race_srv.socket_name
    barrier = threading.Barrier(6)

    def boot_tx_worker() -> tuple[bool | None, TmuxTransaction]:
        wsrv = Server(socket_name=sock_name)
        wtx = wsrv.transaction()
        barrier.wait(timeout=5.0)
        wtx.connect_or_start()
        return wsrv.created, wtx

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        tx_results = list(pool.map(lambda _: boot_tx_worker(), range(6)))

    creator_txs = [wtx for created, wtx in tx_results if created is True]
    borrower_txs = [wtx for created, wtx in tx_results if created is False]
    assert len(creator_txs) == 1
    assert len(borrower_txs) == 5

    for btx in borrower_txs:
        btx.rollback()
    assert creator_txs[0].server.is_alive() is True

    # 4. 6-worker concurrent tx.get_or_create_window(): 1 creator, 5 rollbacks spare!
    host_sess = creator_txs[0].server.new_session(session_name="win-race")
    win_barrier = threading.Barrier(6)

    def win_tx_worker() -> tuple[Window, TmuxTransaction]:
        wsrv = Server(socket_name=sock_name)
        wsess = wsrv.get_session("win-race")
        wtx = wsrv.transaction()
        win_barrier.wait(timeout=5.0)
        win = wtx.get_or_create_window(wsess, "shared-logs")
        return win, wtx

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        win_results = list(pool.map(lambda _: win_tx_worker(), range(6)))

    win_creators = [(w, wtx) for w, wtx in win_results if w.created]
    win_borrowers = [(w, wtx) for w, wtx in win_results if not w.created]
    assert len(win_creators) == 1
    assert len(win_borrowers) == 5

    for _, btx in win_borrowers:
        btx.rollback()
    assert len(host_sess.windows.filter(window_name="shared-logs")) == 1

    win_creators[0][1].rollback()
    assert len(host_sess.windows.filter(window_name="shared-logs")) == 0

    creator_txs[0].rollback()
    assert creator_txs[0].server.is_alive() is False

    # 5. Single-use TmuxTransaction re-entry raises RuntimeError.
    single_tx = srv.transaction()
    with single_tx:
        single_tx.commit()
    with pytest.raises(RuntimeError, match="single-use"), single_tx:
        pass

    # 6. ResourceReceipt.from_dict rejects fnmatch wildcards and non-32-hex tokens.
    for bad_rcpt in (
        {
            "kind": "session",
            "object_id": "prod*",
            "socket_path": "/tmp/s",
            "server_pid": 1,
            "server_start_time": 1,
            "owner_generation": "a" * 32,
        },
        {
            "kind": "window",
            "object_id": "@1",
            "socket_path": "/tmp/s",
            "server_pid": 1,
            "server_start_time": 1,
            "owner_generation": "not-32-hex",
        },
    ):
        with pytest.raises(ValueError, match=r"ResourceReceipt|object_id"):
            ResourceReceipt.from_dict(bad_rcpt)

    # 7. Subcommand-prefixed and ECONNREFUSED daemon-not-running errors match.
    assert exc.is_daemon_not_running_error("kill-server: no server running on /tmp/s")
    assert exc.is_daemon_not_running_error(
        "error connecting to /tmp/s (Connection refused)"
    )
