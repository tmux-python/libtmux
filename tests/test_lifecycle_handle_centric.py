"""Tests for handle-centric resource ownership, acquisition, and fenced teardown."""

from __future__ import annotations

import concurrent.futures
import contextlib
import dataclasses
import gc
import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import threading
import typing as t

import pytest

from libtmux import Format, Pane, ResourceIdentity, Server, Session, Window, exc
from libtmux._internal.control_mode import ControlMode
from libtmux._internal.dispatch import CompatTmuxRequest, extract_raw_stdout
from libtmux._internal.env import resolve_socket_path
from libtmux._internal.lifecycle import OWNER_GENERATION_OPTION
from libtmux.common import CmdArg, tmux_cmd
from libtmux.neo import get_output_format

if t.TYPE_CHECKING:
    from collections.abc import Generator


@contextlib.contextmanager
def _short_socket_path() -> Generator[pathlib.Path]:
    """Yield an isolated short UNIX socket path and stop any server on exit."""
    with tempfile.TemporaryDirectory(prefix="ltmx_") as raw_dir:
        sock = pathlib.Path(raw_dir) / "s"
        try:
            yield sock
        finally:
            tmux_bin = shutil.which("tmux")
            if tmux_bin and sock.exists():
                subprocess.run(
                    [tmux_bin, f"-S{sock}", "kill-server"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )


def test_connect_or_start_created_flag_identity_and_preserve() -> None:
    """``Server.connect_or_start`` tracks creation, keeps daemons, and fences exit."""
    with _short_socket_path() as sock:
        first = Server(socket_path=sock)
        assert first.created is None
        assert first.identity is None

        with first.connect_or_start() as booted:
            assert booted is first
            assert first.created is True
            assert first.kill_on_exit is True
            assert first.is_alive()
            assert first.identity is not None
            assert first.identity.kind == "server"
            assert first.identity.object_id is None
            assert first.identity.server_pid > 0
            assert first.identity.server_start_time > 0
            assert (
                first.identity.generation_token is not None
                and len(first.identity.generation_token) == 32
            )

            second = Server(socket_path=sock)
            with second.connect_or_start() as attached:
                assert attached is second
                assert second.created is False
                assert second.kill_on_exit is False
                assert second.identity == first.identity
            # Leaving a reused connect_or_start context keeps the daemon alive.
            assert first.is_alive()

            first.preserve()
            assert first.kill_on_exit is False

        assert first.is_alive()
        first.kill()
        assert not first.is_alive()

    with _short_socket_path() as sock:
        ephemeral = Server(socket_path=sock)
        with ephemeral.connect_or_start():
            assert ephemeral.created is True
            assert ephemeral.is_alive()
        assert not ephemeral.is_alive()


def test_bare_server_inherits_non_default_tmux_future_warning(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """Bare ``Server()`` warns only when ``$TMUX`` names a non-default socket."""
    monkeypatch.setenv("TMUX_TMPDIR", str(tmp_path))
    default_sock = resolve_socket_path()

    monkeypatch.setenv("TMUX", f"{default_sock},1234,0")
    srv_default = Server()
    assert repr(srv_default) == f"Server(socket_path={default_sock})"

    custom_sock = tmp_path / "custom.sock"
    monkeypatch.setenv("TMUX", f"{custom_sock},1234,0")
    with pytest.warns(FutureWarning, match=r"Server\.from_env\(\)"):
        srv_inherited = Server()
    assert repr(srv_inherited) == f"Server(socket_path={custom_sock})"

    # Explicit Server.from_env() and named sockets emit no FutureWarning.
    srv_from_env = Server.from_env()
    assert srv_from_env.socket_path == str(custom_sock)
    srv_named = Server(socket_name="isolated_no_warn")
    assert srv_named.socket_name == "isolated_no_warn"


def test_has_session_strict_and_error_classifiers() -> None:
    """``has_session_strict`` separates absent daemons from broken sockets."""
    assert exc.is_daemon_not_running_error("no server running on /tmp/tmux-1000/s")
    assert exc.is_daemon_not_running_error(
        "error connecting to /tmp/tmux-1000/s (No such file or directory)"
    )
    assert not exc.is_daemon_not_running_error(
        "error connecting to /tmp/tmux-1000/s (Permission denied)"
    )

    assert exc.is_target_not_found_error("can't find session: =build")
    assert exc.is_target_not_found_error("kill-pane: can't find pane: %7")
    assert not exc.is_target_not_found_error("can't find terminfo database")
    assert not exc.is_target_not_found_error("switch-client: can't find next session")
    assert not exc.is_target_not_found_error(
        "create window failed: can't find session: x"
    )

    with _short_socket_path() as sock:
        srv = Server(socket_path=sock)
        with pytest.raises(exc.TmuxSessionLookupError):
            srv.has_session_strict("alpha")
        assert not srv.is_alive()

        srv.connect_or_start()
        assert srv.has_session_strict("alpha") is False

        srv.new_session(session_name="alpha")
        assert srv.has_session_strict("alpha") is True
        assert srv.has_session_strict("alph") is False
        assert srv.has_session_strict("alph", exact=False) is True

        with pytest.raises(exc.BadSessionName):
            srv.has_session_strict("bad:name")

    with tempfile.TemporaryDirectory(prefix="ltmx_bad_") as raw_dir:
        regular_file = pathlib.Path(raw_dir) / "file"
        regular_file.write_text("not-a-directory", encoding="utf-8")
        broken_sock = regular_file / "sock"
        broken_srv = Server(socket_path=broken_sock)
        with pytest.raises(exc.TmuxSessionLookupError) as exc_info:
            broken_srv.has_session_strict("alpha")
        assert exc_info.value.session_name == "alpha"

        if os.geteuid() != 0:
            locked_dir = pathlib.Path(raw_dir) / "locked"
            locked_dir.mkdir(mode=0o700)
            locked_sock = locked_dir / "sock"
            locked_srv = Server(socket_path=locked_sock)
            locked_srv.new_session(session_name="secret")
            locked_dir.chmod(0o000)
            try:
                with pytest.raises(exc.TmuxSessionLookupError):
                    locked_srv.has_session_strict("secret")
            finally:
                locked_dir.chmod(0o700)
                locked_srv.kill()


def test_tmux_cmd_env_cwd_raw_streams_and_env_validation(
    server: Server,
    tmp_path: pathlib.Path,
) -> None:
    """``tmux_cmd`` supports ``env``/``cwd``, keeps raw streams, and validates env."""
    work = tmp_path / "cmd_cwd"
    work.mkdir()
    child_env = {**os.environ, "LIBTMUX_CUSTOM_CLIENT": "ok"}
    proc = tmux_cmd(
        *server._socket_args(),
        "run-shell",
        "pwd",
        env=child_env,
        cwd=work,
    )
    # No session yet unless started; start one and inspect run-shell or display-message.
    sess = server.new_session(session_name="raw-check", start_directory=work)
    msg_proc = tmux_cmd(
        *server._socket_args(),
        "display-message",
        "-p",
        "-t",
        str(sess.session_id),
        "#{session_name}",
        env=child_env,
        cwd=work,
    )
    assert proc.returncode is not None
    assert msg_proc.stdout == ["raw-check"]
    assert msg_proc._raw_stdout == b"raw-check\n"
    assert msg_proc._raw_stderr == b""

    for bad_env in (
        {"": "val"},
        {"BAD=KEY": "val"},
        {"BAD\x00KEY": "val"},
        {"KEY": "bad\x00val"},
    ):
        with pytest.raises(exc.TmuxEnvironmentError) as env_err:
            tmux_cmd("-V", env=bad_env)
        assert isinstance(env_err.value, ValueError)
        assert isinstance(env_err.value, exc.LibTmuxException)

        with pytest.raises(exc.TmuxEnvironmentError):
            server.new_session(session_name="never-created", environment=bad_env)

    with pytest.raises(exc.TmuxEnvironmentError):
        tmux_cmd("-V", cwd="/tmp/bad\x00path")

    # Surrogate-escaped bytes in non-UTF-8 locale variables encode cleanly via fsencode.
    surrogate_locale = os.fsdecode(b"C\xff")
    surrogate_env = {
        k: v for k, v in os.environ.items() if k not in {"TMUX", "LC_ALL", "LC_CTYPE"}
    }
    surrogate_env["LANG"] = surrogate_locale
    utf8_proc = tmux_cmd(
        *server._socket_args(),
        "display-message",
        "-p",
        "-t",
        str(sess.session_id),
        "#{session_name}",
        env=surrogate_env,
    )
    assert "-u" in utf8_proc.cmd
    assert utf8_proc.stdout == ["raw-check"]


def test_c_locale_and_newline_start_directory_without_env_pollution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    r"""``C`` locale and ``\n`` paths parse cleanly without env pollution."""
    with (
        _short_socket_path() as sock,
        tempfile.TemporaryDirectory(prefix="ltmx_nl_") as raw_dir,
    ):
        nl_dir = pathlib.Path(raw_dir) / "dir_line1\ndir_line2"
        nl_dir.mkdir()

        monkeypatch.delenv("TMUX", raising=False)
        monkeypatch.setenv("LC_ALL", "C")
        monkeypatch.setenv("LC_CTYPE", "C")
        monkeypatch.setenv("LANG", "C")

        srv = Server(socket_path=sock)
        sess = srv.new_session(
            session_name="nl-c-locale",
            start_directory=nl_dir,
        )
        assert sess.created is True
        assert sess.session_path == str(nl_dir)
        pane = sess.active_pane
        assert pane is not None
        assert pane.pane_start_path == str(nl_dir)

        # Verify zero LIBTMUX_SESSION_OWNER pollution in session or pane environment.
        session_env = sess.show_environment()
        assert "LIBTMUX_SESSION_OWNER" not in session_env
        owner_gen = srv.cmd(
            "show-options",
            "-sv",
            OWNER_GENERATION_OPTION,
        ).stdout
        assert len(owner_gen) == 1 and len(owner_gen[0]) == 32

        win = sess.get_or_create_window("nl-win", start_directory=nl_dir)
        assert win.created is True
        assert win.active_pane is not None
        assert win.active_pane.pane_start_path == str(nl_dir)


def test_dead_pane_and_window_repr_spawn_zero_subprocesses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``Pane.__repr__`` and ``Window.__repr__`` render cached IDs locally."""
    with _short_socket_path() as sock:
        srv = Server(socket_path=sock)
        sess = srv.new_session(session_name="repr-check", window_name="main")
        win = sess.active_window
        split_pane = win.split()
        expected_win_repr = (
            f"Window({win.window_id} {win.window_index}:main, "
            f"Session({sess.session_id} repr-check))"
        )
        expected_pane_repr = f"Pane({split_pane.pane_id} {expected_win_repr})"

        split_pane.kill()
        srv.kill()

        def forbid_popen(*_args: object, **_kwargs: object) -> t.NoReturn:
            msg = "repr() must not spawn any subprocess"
            raise AssertionError(msg)

        with monkeypatch.context() as mp:
            mp.setattr(subprocess, "Popen", forbid_popen)
            assert repr(win) == expected_win_repr
            assert repr(split_pane) == expected_pane_repr
            bare_pane = Pane(server=srv, pane_id="%99")
            assert repr(bare_pane) == "Pane(%99)"


def test_control_mode_closes_streams_without_resource_warning(
    server: Server,
    session: Session,
) -> None:
    """``ControlMode._terminate`` closes stdout and stderr cleanly on exit."""
    with ControlMode(server=server, session=session) as ctl:
        proc = ctl._proc
        assert proc.stdout is not None and not proc.stdout.closed
        assert proc.stderr is not None and not proc.stderr.closed

    assert proc.stdout is not None and proc.stdout.closed
    assert proc.stderr is not None and proc.stderr.closed
    gc.collect()


def test_concurrent_get_or_create_session_race() -> None:
    """Concurrent ``get_or_create_session`` callers reconcile races to one session."""
    worker_count = 8
    barrier = threading.Barrier(worker_count)

    with _short_socket_path() as sock:

        def worker() -> Session:
            local_srv = Server(socket_path=sock)
            barrier.wait(timeout=5.0)
            return local_srv.get_or_create_session("race-target")

        with concurrent.futures.ThreadPoolExecutor(max_workers=worker_count) as pool:
            futures = [pool.submit(worker) for _ in range(worker_count)]
            results = [fut.result(timeout=10.0) for fut in futures]

        session_ids = {s.session_id for s in results}
        assert len(session_ids) == 1
        creators = [s for s in results if s.created]
        reusers = [s for s in results if not s.created]
        assert len(creators) == 1
        assert len(reusers) == worker_count - 1
        assert creators[0].kill_on_exit is True
        assert creators[0].identity is not None
        assert all(r.kill_on_exit is False for r in reusers)

        # Reused handles emit no FutureWarning and keep the session alive.
        for reused in reusers:
            with reused as scoped:
                assert scoped.session_id == creators[0].session_id
        assert Server(socket_path=sock).has_session_strict("race-target") is True


def test_new_session_duplicate_race_raises_tmux_session_exists(
    server: Server,
) -> None:
    """Native ``duplicate session:`` errors map to ``TmuxSessionExists``."""
    server.new_session(session_name="already-here")
    with pytest.raises(exc.TmuxSessionExists):
        server.new_session(session_name="already-here")
    with pytest.raises(exc.TmuxSessionExists):
        server.new_session(session_name=Format("already-here"))


def test_get_or_create_window_and_strict_getters(server: Server) -> None:
    """Window and session acquisition helpers enforce ownership contracts."""
    sess = server.new_session(session_name="win-lifecycle", window_name="initial")

    # Created window rolls back when preserve() is not called.
    with sess.get_or_create_window("ephemeral-win") as temp_win:
        assert temp_win.created is True
        assert temp_win.kill_on_exit is True
        temp_win_id = temp_win.window_id
    assert all(w.window_id != temp_win_id for w in sess.windows)

    # Created window survives when preserve() commits it.
    with sess.get_or_create_window("worker") as committed_win:
        assert committed_win.created is True
        committed_win.preserve()
        assert committed_win.kill_on_exit is False

    # Reused window has created=False, kill_on_exit=False, and survives with-block.
    with sess.get_or_create_window("worker", attach=True) as reused_win:
        assert reused_win.created is False
        assert reused_win.kill_on_exit is False
        assert reused_win.window_id == committed_win.window_id
        assert reused_win.window_active == "1"
    assert sess.get_window("worker").window_id == committed_win.window_id

    # Strict get_session / get_window contracts.
    fetched_sess = server.get_session("win-lifecycle")
    assert fetched_sess.created is False
    assert fetched_sess.kill_on_exit is False
    with fetched_sess:
        pass
    assert server.has_session_strict("win-lifecycle") is True

    with pytest.raises(exc.TmuxObjectDoesNotExist):
        server.get_session("win-lifecycl")  # prefix must not match
    with pytest.raises(exc.TmuxObjectDoesNotExist):
        sess.get_window("missing-win")

    sess.new_window(window_name="ambiguous")
    sess.new_window(window_name="ambiguous")
    with pytest.raises(
        exc.MultipleObjectsReturned, match="multiple windows named ambiguous"
    ):
        sess.get_window("ambiguous")
    with pytest.raises(
        exc.MultipleObjectsReturned, match="multiple windows named ambiguous"
    ):
        sess.get_or_create_window("ambiguous")

    # Format support on get_or_create_session + dead-daemon TmuxSessionLookupError.
    fmt_sess = server.get_or_create_session(Format("fmt-#{pid}"))
    assert fmt_sess.created is True
    fmt_reused = server.get_or_create_session(Format("fmt-#{pid}"))
    assert fmt_reused.created is False
    assert fmt_reused.session_id == fmt_sess.session_id

    with _short_socket_path() as dead_sock:
        dead_srv = Server(socket_path=dead_sock)
        dead_sess = Session(
            server=dead_srv,
            session_id="$0",
            session_name="dead",
            kill_on_exit=False,
        )
        with pytest.raises(exc.TmuxSessionLookupError):
            dead_srv.get_session("dead")
        with pytest.raises(exc.TmuxSessionLookupError):
            dead_sess.get_window("main")


def test_break_pane_sets_created_for_split_vs_sole_pane(server: Server) -> None:
    """``Pane.break_pane`` sets ``created=True`` only when a new window is minted."""
    sess = server.new_session(session_name="break-check", window_name="solo")
    sole_pane = sess.active_pane
    assert sole_pane is not None
    relinked_win = sole_pane.break_pane(window_name="still-solo")
    assert relinked_win.created is False

    extra_pane = relinked_win.split()
    broken_win = extra_pane.break_pane(window_name="minted")
    assert broken_win.created is True
    assert broken_win.kill_on_exit is True
    assert broken_win.identity is not None
    assert broken_win.identity.object_id == broken_win.window_id


def test_legacy_unowned_handles_emit_future_warning_on_with(server: Server) -> None:
    """Looked-up legacy handles warn on ``with`` and honour ``kill_on_exit=False``."""
    created_sess = server.new_session(session_name="legacy-warn")
    created_win = created_sess.new_window(window_name="legacy-w")
    created_pane = created_win.split()

    looked_up_pane = created_win.panes.get(pane_id=created_pane.pane_id)
    assert looked_up_pane is not None
    assert looked_up_pane.created is False
    assert looked_up_pane.kill_on_exit is None
    with pytest.warns(FutureWarning, match="unowned Pane"), looked_up_pane:
        pass
    assert all(p.pane_id != created_pane.pane_id for p in created_win.panes)

    looked_up_win = created_sess.windows.get(window_id=created_win.window_id)
    assert looked_up_win is not None
    looked_up_win.kill_on_exit = False
    with looked_up_win:
        pass
    assert any(w.window_id == created_win.window_id for w in created_sess.windows)

    looked_up_win_default = created_sess.windows.get(window_id=created_win.window_id)
    assert looked_up_win_default is not None
    with pytest.warns(FutureWarning, match="unowned Window"), looked_up_win_default:
        pass
    assert all(w.window_id != created_win.window_id for w in created_sess.windows)

    looked_up_sess = server.sessions.get(session_id=created_sess.session_id)
    assert looked_up_sess is not None
    with pytest.warns(FutureWarning, match="unowned Session"), looked_up_sess:
        pass
    assert not server.is_alive() or not server.has_session_strict("legacy-warn")


def test_adopt_preexisting_resources_via_own_and_refuse_replacement_daemon() -> None:
    """``.own()`` adopts unowned handles across all hierarchy levels safely."""
    tmux_bin = shutil.which("tmux")
    assert tmux_bin is not None

    # 1. Successful adoption & teardown on the matching daemon incarnation.
    with _short_socket_path() as sock:
        subprocess.run(
            [tmux_bin, f"-S{sock}", "-f/dev/null", "new-session", "-d", "-s", "ext"],
            check=True,
        )
        subprocess.run(
            [tmux_bin, f"-S{sock}", "new-window", "-d", "-t", "ext", "-n", "ext-win"],
            check=True,
        )
        subprocess.run(
            [tmux_bin, f"-S{sock}", "split-window", "-d", "-t", "ext:ext-win"],
            check=True,
        )

        srv = Server(socket_path=sock)
        ext_sess = srv.sessions.get(session_name="ext")
        assert ext_sess is not None
        ext_win = ext_sess.windows.get(window_name="ext-win")
        assert ext_win is not None
        ext_pane = ext_win.panes[-1]
        assert ext_pane.pane_id is not None

        with ext_pane.own() as owned_pane:
            assert owned_pane.kill_on_exit is True
            assert owned_pane.identity is not None
            assert owned_pane.identity.kind == "pane"
            assert owned_pane.identity.object_id == ext_pane.pane_id
        assert all(p.pane_id != ext_pane.pane_id for p in ext_win.panes)

        # Adopting an already-dead pane raises TmuxObjectDoesNotExist immediately.
        with pytest.raises(exc.TmuxObjectDoesNotExist):
            ext_pane.own()

        with ext_win.own() as owned_win:
            assert owned_win.identity is not None
            assert owned_win.identity.kind == "window"
        assert all(w.window_id != ext_win.window_id for w in ext_sess.windows)

        # Vanishing on the same daemon before __exit__ closes cleanly.
        extra_sess = srv.new_session(session_name="vanish-same-daemon")
        borrowed_extra = srv.get_session("vanish-same-daemon")
        with borrowed_extra.own():
            extra_sess.kill()

        with ext_sess.own():
            # Keep server alive across last-session teardown for Server.own().
            srv.set_option("exit-empty", "off")
        assert not srv.has_session_strict("ext")
        assert srv.is_alive()

        with srv.own() as owned_srv:
            assert owned_srv.identity is not None
            assert owned_srv.identity.kind == "server"
        assert not srv.is_alive()

        with pytest.raises(exc.TmuxObjectDoesNotExist):
            srv.own()

    # 2. Replacement daemon on the same socket refuses teardown across all 4 levels.
    for level in ("pane", "window", "session", "server"):
        with _short_socket_path() as sock:
            subprocess.run(
                [
                    tmux_bin,
                    f"-S{sock}",
                    "-f/dev/null",
                    "new-session",
                    "-d",
                    "-s",
                    "victim",
                    "-n",
                    "main",
                ],
                check=True,
            )
            srv1 = Server(socket_path=sock)
            s1 = srv1.sessions.get(session_name="victim")
            assert s1 is not None
            w1 = s1.active_window
            p1 = w1.active_pane
            assert p1 is not None

            target_handle: Server | Session | Window | Pane = {
                "server": srv1,
                "session": s1,
                "window": w1,
                "pane": p1,
            }[level]
            target_handle.own()
            old_identity = target_handle.identity
            assert old_identity is not None

            # Replace Daemon 1 with Daemon 2 on the same socket path, reusing $0/@0/%0.
            srv1.kill()
            subprocess.run(
                [
                    tmux_bin,
                    f"-S{sock}",
                    "-f/dev/null",
                    "new-session",
                    "-d",
                    "-s",
                    "victim",
                    "-n",
                    "main",
                ],
                check=True,
            )
            srv2 = Server(socket_path=sock)
            s2 = srv2.get_session("victim")
            assert s2.session_id == s1.session_id  # same $0 on replacement server!

            with pytest.raises(exc.StaleTmuxOwner) as stale_err, target_handle:
                pass
            assert stale_err.value.identity == old_identity

            # Replacement daemon and its $0/@0/%0 objects stay unharmed.
            assert srv2.is_alive()
            assert srv2.has_session_strict("victim")
            assert len(srv2.get_session("victim").windows) == 1
            assert len(srv2.get_session("victim").active_window.panes) == 1

    # 3. Same-second / wrapped-PID simulation: @libtmux_owner_generation fences it.
    with _short_socket_path() as sock:
        srv = Server(socket_path=sock)
        s = srv.new_session(session_name="gen-fence")
        assert s.identity is not None
        srv.cmd("set-option", "-s", OWNER_GENERATION_OPTION, "0" * 32)
        with pytest.raises(exc.StaleTmuxOwner), s:
            pass
        assert srv.has_session_strict("gen-fence")


def test_dual_body_and_teardown_failure_raises_creation_cleanup_error() -> None:
    """When both the ``with`` body and fenced teardown fail, neither error is lost."""
    tmux_bin = shutil.which("tmux")
    assert tmux_bin is not None

    with _short_socket_path() as sock:
        srv = Server(socket_path=sock)
        sess = srv.new_session(session_name="dual-fail")

        with pytest.raises(exc.CreationCleanupError) as caught, sess:
            srv.kill()
            subprocess.run(
                [
                    tmux_bin,
                    f"-S{sock}",
                    "-f/dev/null",
                    "new-session",
                    "-d",
                    "-s",
                    "innocent-bystander",
                ],
                check=True,
            )
            msg = "body step exploded"
            raise RuntimeError(msg)

        err = caught.value
        assert isinstance(err.body_error, RuntimeError)
        assert str(err.body_error) == "body step exploded"
        assert isinstance(err.cleanup_error, exc.StaleTmuxOwner)
        assert err.resource is sess
        assert err.__cause__ is err.body_error
        assert Server(socket_path=sock).has_session_strict("innocent-bystander")


def test_downstream_scenarios_cao_tmuxp_openhands_and_mcp() -> None:
    """Validate CAO, tmuxp, OpenHands, and libtmux-mcp patterns end-to-end."""
    tmux_bin = shutil.which("tmux")
    assert tmux_bin is not None

    # 1. CAO: rollback on provider failure, commit via preserve(), adopted delete.
    with _short_socket_path() as sock:
        srv = Server(socket_path=sock).connect_or_start().preserve()
        with (
            pytest.raises(RuntimeError, match="provider failed"),
            srv.new_session(session_name="cao-rollback", window_name="agent") as s_fail,
        ):
            assert s_fail.created is True
            msg = "provider failed"
            raise RuntimeError(msg)
        assert not srv.has_session_strict("cao-rollback")

        with srv.new_session(session_name="cao-live", window_name="agent") as s_ok:
            _ = s_ok.get_or_create_window("worker-2")
            s_ok.preserve()
        assert srv.has_session_strict("cao-live")

        # Separate request deletes pre-existing CAO session via get_session().own().
        with Server(socket_path=sock).get_session("cao-live").own():
            pass
        assert not srv.has_session_strict("cao-live")

    # 2. tmuxp: x/y dimensions + preserve() on workspace build, safe reuse on reload.
    with _short_socket_path() as sock, tempfile.TemporaryDirectory(prefix="tp_") as d:
        srv = Server(socket_path=sock).connect_or_start().preserve()
        with (
            pytest.raises(RuntimeError, match="plugin abort"),
            srv.get_or_create_session(
                "tmuxp-ws",
                start_directory=d,
                x=132,
                y=43,
            ) as ws_aborted,
        ):
            assert ws_aborted.created is True
            msg = "plugin abort"
            raise RuntimeError(msg)
        assert not srv.has_session_strict("tmuxp-ws")

        with srv.get_or_create_session(
            "tmuxp-ws",
            start_directory=d,
            x=132,
            y=43,
        ) as ws:
            assert ws.created is True
            assert ws.active_window.window_width == "132"
            assert ws.active_window.window_height == "43"
            ed = ws.get_or_create_window("editor", start_directory=d)
            assert ed.created is True
            ws.preserve()
        assert srv.has_session_strict("tmuxp-ws")

        # Second load attaches/appends: an error must not destroy the workspace.
        with (
            pytest.raises(RuntimeError, match="append failed"),
            srv.get_or_create_session("tmuxp-ws", x=132, y=43) as ws_reused,
        ):
            assert ws_reused.created is False
            assert ws_reused.kill_on_exit is False
            msg = "append failed"
            raise RuntimeError(msg)
        assert srv.has_session_strict("tmuxp-ws")

    # 3. OpenHands: LF work_dir + replacing initial window + stale reaper safety!
    with _short_socket_path() as sock, tempfile.TemporaryDirectory(prefix="oh_") as d:
        lf_work_dir = pathlib.Path(d) / "workspace\nfeature"
        lf_work_dir.mkdir()
        srv = Server(socket_path=sock)
        oh_sess = srv.new_session(
            session_name="openhands-user-1",
            start_directory=lf_work_dir,
            kill_session=True,
            x=120,
            y=40,
        )
        initial_win = oh_sess.active_window
        term_win = oh_sess.new_window(
            window_name="terminal",
            start_directory=lf_work_dir,
        )
        initial_win.kill()
        assert term_win.active_pane is not None
        assert term_win.active_pane.pane_start_path == str(lf_work_dir)

        # Simulate daemon restart before stale background reaper runs:
        srv.kill()
        subprocess.run(
            [
                tmux_bin,
                f"-S{sock}",
                "-f/dev/null",
                "new-session",
                "-d",
                "-s",
                "openhands-user-1",
            ],
            check=True,
        )
        with pytest.raises(exc.StaleTmuxOwner), oh_sess:
            pass
        assert Server(socket_path=sock).has_session_strict("openhands-user-1")

    # 4. libtmux-mcp: stateless cross-request create, rename, and receipt-fenced kill!
    with _short_socket_path() as sock:
        mcp_srv1 = Server(socket_path=sock)
        created = mcp_srv1.new_session(session_name="mcp-task")
        created.preserve()
        saved_receipt = created.identity
        assert saved_receipt is not None

        # Request 2 renames the session; another session reuses the old name "mcp-task"!
        mcp_srv2 = Server(socket_path=sock)
        mcp_srv2.get_session("mcp-task").rename_session("mcp-task-renamed")
        bystander = mcp_srv2.new_session(session_name="mcp-task")
        bystander.preserve()

        # Request 3 deserializes JSON receipt and kills only $0 without private state.
        json_payload = json.loads(json.dumps(saved_receipt.to_dict()))
        restored_receipt = ResourceIdentity.from_dict(json_payload)
        assert restored_receipt == saved_receipt
        assert mcp_srv2.kill_if_owned(restored_receipt) is True
        assert mcp_srv2.kill_if_owned(restored_receipt) is False
        assert not mcp_srv2.has_session_strict("mcp-task-renamed")
        assert mcp_srv2.has_session_strict("mcp-task")


def test_custom_server_cmd_and_fake_ssh_engine_seam_zero_not_implemented(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Custom ``Server.cmd`` and ``FakeEngine`` never raise ``NotImplementedError``."""
    fields, _ = get_output_format("list-sessions", "3.3a")

    def make_session_row(
        session_id: str,
        session_name: str,
        *,
        pid: str = "42",
        start_time: str = "1700000000",
    ) -> str:
        vals = [""] * len(fields)
        vals[fields.index("session_id")] = session_id
        vals[fields.index("session_name")] = session_name
        vals[fields.index("pid")] = pid
        vals[fields.index("start_time")] = start_time
        vals[fields.index("socket_path")] = "/remote/tmux-1000/default"
        return "␞".join(vals) + "␞"

    # 1. Legacy 3-arg custom Server.cmd subclass without optional transport params.
    sessions_db: dict[str, tuple[str, str]] = {}
    legacy_gen_token = "a" * 32

    def legacy_cmd(
        _self: Server,
        cmd: str,
        *args: CmdArg,
        target: str | int | None = None,
    ) -> tmux_cmd:
        res = object.__new__(tmux_cmd)
        res.cmd = [cmd, *(str(a) for a in args)]
        res.returncode = 0
        res.stderr = []
        res._raw_stderr = b""
        if cmd == "has-session":
            name = str(target or "").removeprefix("=")
            if name in sessions_db:
                res.stdout = []
                res._raw_stdout = b""
            else:
                res.returncode = 1
                res.stderr = [f"can't find session: {target}"]
                res.stdout = [res.stderr[0]]
                res._raw_stderr = res.stderr[0].encode("utf-8")
            return res
        if cmd == "list-sessions":
            res.stdout = [
                make_session_row(sid, sname) for sname, (sid, _) in sessions_db.items()
            ]
            res._raw_stdout = "\n".join(res.stdout).encode("utf-8")
            return res
        if cmd == "new-session":
            sname = "0"
            for a in args:
                sa = str(a)
                if sa == ";":
                    break
                if sa.startswith("-s"):
                    sname = sa[2:]
            sid = f"${len(sessions_db)}"
            sessions_db[sname] = (sid, sname)
            row = make_session_row(sid, sname)
            res.stdout = [
                row,
                f"__libtmux_id__:42:1700000000:{legacy_gen_token}:/remote/tmux-1000/default",
            ]
            res._raw_stdout = "\n".join(res.stdout).encode("utf-8")
            return res
        if cmd == "set-option":
            res.stdout = [
                f"/remote/tmux-1000/default␞42␞1700000000␞{legacy_gen_token}␞$0␞"
            ]
            res._raw_stdout = res.stdout[0].encode("utf-8")
            return res
        if cmd == "if-shell":
            cond = str(args[1])
            true_branch = str(args[2])
            else_marker = str(args[3])
            if "42" in cond and legacy_gen_token in cond:
                if "kill-session" in true_branch:
                    sessions_db.clear()
                res.stdout = []
                res._raw_stdout = b""
            else:
                res.returncode = 1
                res.stderr = [f"unknown command: {else_marker}"]
                res.stdout = []
                res._raw_stderr = res.stderr[0].encode("utf-8")
            return res
        res.stdout = []
        res._raw_stdout = b""
        return res

    LegacyCmdServer = type("LegacyCmdServer", (Server,), {"cmd": legacy_cmd})
    legacy_srv = LegacyCmdServer(
        socket_name="legacy-seam",
        tmux_bin="/nonexistent-tmux-binary",
    )
    assert legacy_srv.has_session_strict("build") is False
    with legacy_srv.get_or_create_session("build") as s_created:
        assert s_created.created is True
        assert s_created.identity is not None
        assert legacy_srv.has_session_strict("build") is True
        with pytest.raises(
            NotImplementedError, match="explicit timeout keyword argument"
        ):
            s_created.own(timeout=0.05)
    assert legacy_srv.has_session_strict("build") is False

    @dataclasses.dataclass(frozen=True, slots=True)
    class FakeResult:
        returncode: int
        stdout: bytes
        stderr: bytes

    # 2. Simulated remote SSH FakeEngine matching TmuxEngine(request) -> TmuxResult.
    class FakeRemoteSSHEngine:
        endpoint: str | None = "ssh://prod"

        def __init__(self) -> None:
            self.remote_pid = 7
            self.remote_start = 1750000000
            self.gen = ""
            self.alive = False
            self.sessions_by_name: dict[str, str] = {}
            self.requests: list[CompatTmuxRequest] = []

        def tmux_version(self) -> str:
            return "3.6a"

        def execute(self, request: CompatTmuxRequest) -> FakeResult:
            self.requests.append(request)
            cargs = request.command_args
            head = request.subcommand

            if head == "set-option" and not self.alive:
                return FakeResult(1, b"", b"no server running on /remote/sock\n")

            if head == "start-server":
                assert len(request.commands) == 2
                assert request.commands[0] == ("start-server",)
                assert request.commands[1][0] == "if-shell"
                assert "-Lremote-ssh" in request.client_args
                assert request.env is not None
                assert len(request.env) == 1
                assert "PATH" not in request.env
                was_cold = not self.alive
                self.alive = True
                if not self.gen:
                    self.gen = "b" * 32
                marker = "created" if was_cold else "existing"
                out = (
                    f"{marker}|{self.remote_pid}|{self.remote_start}|"
                    f"{self.gen}|/remote/sock\n"
                )
                return FakeResult(0, out.encode("utf-8"), b"")

            if head == "set-option" and self.alive:
                assert len(request.commands) == 2
                idx = cargs.index(OWNER_GENERATION_OPTION)
                if not self.gen:
                    self.gen = cargs[idx + 1]
                base = f"/remote/sock␞{self.remote_pid}␞{self.remote_start}␞{self.gen}"
                if "-t" in cargs:
                    tid = cargs[cargs.index("-t") + 1]
                    out = f"{base}␞{tid}␞\n"
                else:
                    out = f"{base}␞\n"
                return FakeResult(0, out.encode("utf-8"), b"")

            if head == "list-sessions":
                if not self.alive:
                    return FakeResult(1, b"", b"no server running on /remote/sock\n")
                s_fields, _ = get_output_format("list-sessions", "3.6")
                rows: list[str] = []
                for sname, sid in self.sessions_by_name.items():
                    vals = [""] * len(s_fields)
                    vals[s_fields.index("session_id")] = sid
                    vals[s_fields.index("session_name")] = sname
                    vals[s_fields.index("pid")] = str(self.remote_pid)
                    vals[s_fields.index("start_time")] = str(self.remote_start)
                    vals[s_fields.index("socket_path")] = "/remote/sock"
                    rows.append("␞".join(vals) + "␞")
                return FakeResult(
                    0,
                    ("\n".join(rows) + ("\n" if rows else "")).encode("utf-8"),
                    b"",
                )

            if head == "new-session":
                assert len(request.commands) == 3
                assert request.env is None
                self.alive = True
                sname = "0"
                for tok in request.commands[0]:
                    if tok.startswith("-s"):
                        sname = tok[2:]
                if sname in self.sessions_by_name:
                    return FakeResult(1, b"", f"duplicate session: {sname}\n".encode())
                idx = cargs.index(OWNER_GENERATION_OPTION)
                if not self.gen:
                    self.gen = cargs[idx + 1]
                sid = f"${len(self.sessions_by_name)}"
                self.sessions_by_name[sname] = sid
                s_fields, _ = get_output_format("list-sessions", "3.6")
                vals = [""] * len(s_fields)
                vals[s_fields.index("session_id")] = sid
                vals[s_fields.index("session_name")] = sname
                vals[s_fields.index("pid")] = str(self.remote_pid)
                vals[s_fields.index("start_time")] = str(self.remote_start)
                vals[s_fields.index("socket_path")] = "/remote/sock"
                row = "␞".join(vals) + "␞"
                probe = (
                    f"__libtmux_id__:{self.remote_pid}:{self.remote_start}:"
                    f"{self.gen}:/remote/sock"
                )
                return FakeResult(0, f"{row}\n{probe}\n".encode(), b"")

            if head == "if-shell":
                cond = cargs[2]
                true_cmd = cargs[3]
                marker = cargs[4]
                expected_pid = f"#{{==:#{{pid}},{self.remote_pid}}}"
                expected_start = f"#{{==:#{{start_time}},{self.remote_start}}}"
                expected_gen = f"#{{==:#{{{OWNER_GENERATION_OPTION}}},{self.gen}}}"
                if (
                    expected_pid in cond
                    and expected_start in cond
                    and expected_gen in cond
                ):
                    if true_cmd == "kill-server":
                        self.alive = False
                        self.sessions_by_name.clear()
                    elif true_cmd.startswith("kill-session"):
                        self.sessions_by_name.clear()
                    return FakeResult(0, b"", b"")
                return FakeResult(1, b"", f"unknown command: {marker}\n".encode())

            return FakeResult(0, b"", b"")

    monkeypatch.setenv("TMUX", "/tmp/local-pane-sock,999,0")
    ssh_engine = FakeRemoteSSHEngine()
    remote_srv = Server(
        socket_name="remote-ssh",
        tmux_bin="/no-local-tmux",
        engine=ssh_engine,
    )

    remote_srv.connect_or_start().preserve()
    assert remote_srv.created is True
    assert remote_srv.identity == ResourceIdentity(
        socket_path="/remote/sock",
        server_pid=7,
        server_start_time=1750000000,
        kind="server",
        object_id=None,
        generation_token=ssh_engine.gen,
    )

    with remote_srv.get_or_create_session("remote-job") as r_sess:
        assert r_sess.created is True
        r_sess.preserve()

    reused_remote = remote_srv.get_or_create_session("remote-job")
    assert reused_remote.created is False
    assert reused_remote.kill_on_exit is False

    adopted_remote = remote_srv.get_session("remote-job").own()
    # Simulate remote daemon restart on SSH host before teardown:
    ssh_engine.remote_pid = 88
    ssh_engine.gen = "f" * 32
    with pytest.raises(exc.StaleTmuxOwner), adopted_remote:
        pass
    assert "remote-job" in ssh_engine.sessions_by_name

    # Long remote socket_path is not constrained by local kernel sun_path limits.
    long_remote_sock = "/var/run/" + ("remote_segment_" * 10) + "tmux.sock"
    long_remote_srv = Server(
        socket_path=long_remote_sock,
        tmux_bin="/no-local-tmux",
        engine=ssh_engine,
    )
    assert f"-S{long_remote_sock}" in long_remote_srv._socket_args()

    # Verify proc.result.stdout takes precedence over _raw_stdout.
    class FakeResultCarrier:
        result = FakeResult(0, b"from-result-bytes\n", b"")
        _raw_stdout = b"stale-fallback\n"

    assert extract_raw_stdout(FakeResultCarrier()) == b"from-result-bytes\n"


def test_connect_or_start_preserves_cli_exit_empty_and_concurrent_races() -> None:
    """``connect_or_start`` preserves CLI ``exit-empty on`` and reconciles races."""
    tmux_bin = shutil.which("tmux")
    assert tmux_bin is not None

    # 1. Pre-existing CLI server keeps exit-empty == "on" and reports created=False.
    with _short_socket_path() as sock:
        subprocess.run(
            [tmux_bin, f"-S{sock}", "-f/dev/null", "new-session", "-d", "-s", "cli"],
            check=True,
        )
        srv = Server(socket_path=sock)
        with srv.connect_or_start() as connected:
            assert connected.created is False
            assert connected.kill_on_exit is False
            exit_empty = connected.cmd(
                "show-options",
                "-sv",
                "exit-empty",
            ).stdout
            assert exit_empty == ["on"]
        assert srv.has_session_strict("cli")

    # 2. 6 concurrent connect_or_start() callers elect exactly one creator.
    with _short_socket_path() as sock:
        barrier = threading.Barrier(6)

        def boot_worker() -> tuple[bool | None, Server]:
            worker_srv = Server(socket_path=sock)
            barrier.wait(timeout=5.0)
            worker_srv.connect_or_start()
            return worker_srv.created, worker_srv

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            outcomes = list(pool.map(lambda _: boot_worker(), range(6)))

        creators = [srv for created, srv in outcomes if created is True]
        borrowers = [srv for created, srv in outcomes if created is False]
        assert len(creators) == 1
        assert len(borrowers) == 5

        for borrower in borrowers:
            with borrower:
                pass
        assert creators[0].is_alive()

        with creators[0]:
            pass
        assert not creators[0].is_alive()


def test_concurrent_get_or_create_window_and_reentry_guards(
    server: Server,
) -> None:
    """Concurrent ``get_or_create_window`` elects one creator; re-entry raises."""
    sess = server.new_session(session_name="win-race")
    barrier = threading.Barrier(6)

    def win_worker() -> Window:
        worker_sess = server.get_session("win-race")
        barrier.wait(timeout=5.0)
        return worker_sess.get_or_create_window("shared-logs")

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        windows = list(pool.map(lambda _: win_worker(), range(6)))

    created_wins = [w for w in windows if w.created]
    reused_wins = [w for w in windows if not w.created]
    assert len(created_wins) == 1
    assert len(reused_wins) == 5
    assert len({w.window_id for w in windows}) == 1

    for rw in reused_wins:
        assert rw.kill_on_exit is False
        with rw:
            pass
    assert len(sess.windows.filter(window_name="shared-logs")) == 1

    winner = created_wins[0]
    with winner:
        pane = winner.split()
    assert len(sess.windows.filter(window_name="shared-logs")) == 0

    with pytest.raises(RuntimeError, match="Cannot re-enter Window"), winner:
        pass

    with pane:
        pass
    with pytest.raises(RuntimeError, match="Cannot re-enter Pane"), pane:
        pass

    with sess:
        pass
    with pytest.raises(RuntimeError, match="Cannot re-enter Session"), sess:
        pass

    for bad_payload in (
        {"kind": "bogus"},
        {
            "kind": "session",
            "server_pid": True,
            "server_start_time": 1,
            "object_id": "$1",
        },
        {
            "kind": "session",
            "server_pid": 10,
            "server_start_time": 1,
            "object_id": "bad",
            "generation_token": "a" * 32,
        },
        {
            "kind": "session",
            "server_pid": 10,
            "server_start_time": 1,
            "object_id": "$1",
            "generation_token": "not-32-hex",
        },
        {
            "kind": "session",
            "server_pid": 10,
            "server_start_time": 1,
            "object_id": "$1",
            "generation_token": None,
        },
        {
            "kind": "server",
            "server_pid": 10,
            "server_start_time": 1,
            "object_id": "$0",
            "generation_token": "a" * 32,
        },
    ):
        with pytest.raises(
            ValueError, match=r"ResourceIdentity|object_id|kind|generation_token"
        ):
            ResourceIdentity.from_dict(bad_payload)
