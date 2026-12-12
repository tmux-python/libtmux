"""Tests for stateless handles and single-use Scoped RAII guards."""

from __future__ import annotations

import concurrent.futures
import dataclasses
import gc
import json
import os
import pathlib
import stat
import subprocess
import sys
import threading
import typing as t
import warnings

import pytest

import libtmux
from libtmux import (
    Format,
    Pane,
    Scoped,
    ScopedIdentity,
    Server,
    Session,
    Window,
    exc,
)
from libtmux._compat import _UNSET, _UnsetType
from libtmux._internal.control_mode import ControlMode
from libtmux._internal.dispatch import (
    CompatTmuxRequest,
    extract_raw_stdout,
    split_command_chain,
)
from libtmux._internal.env import resolve_socket_path
from libtmux.common import CmdArg, _tmux_needs_utf8_flag, tmux_cmd
from libtmux.formats import FORMAT_SEPARATOR
from libtmux.neo import get_output_format

if t.TYPE_CHECKING:
    from collections.abc import Iterator


@dataclasses.dataclass(frozen=True, slots=True)
class _FakeResult:
    """Typed fake engine result."""

    stdout: bytes
    stderr: bytes
    returncode: int


def _clean_short_socket(name: str) -> Iterator[pathlib.Path]:
    short_dir = pathlib.Path("/tmp") / f"lt_{os.getpid()}_{name}"
    short_dir.mkdir(mode=0o700, exist_ok=True)
    sock = short_dir / "sock"
    try:
        yield sock
    finally:
        srv = Server(socket_path=sock)
        if srv.is_alive():
            srv.kill()
        sock.unlink(missing_ok=True)
        for child in short_dir.iterdir():
            child.unlink(missing_ok=True)
        short_dir.rmdir()


@pytest.fixture
def short_sock(request: pytest.FixtureRequest) -> Iterator[pathlib.Path]:
    """Yield a short isolated socket path guaranteed to be cleaned up."""
    safe = f"{abs(hash(request.node.nodeid)) & 0xFFFFFF:06x}"
    yield from _clean_short_socket(safe)


# ---------------------------------------------------------------------------
# Static typing verification (checked by `ty check`)
# ---------------------------------------------------------------------------


def _static_type_contracts(
    srv: Server,
    sess: Session,
    win: Window,
    pane: Pane,
) -> None:
    """Verify static return types inferred by downstream callers."""
    if srv.socket_name == "__never_run__":
        t.assert_type(srv.connect_or_start(), Server)
        t.assert_type(srv.created, bool | None)
        t.assert_type(srv.has_session_strict("work"), bool)
        t.assert_type(srv.get_session("work"), Session)
        t.assert_type(srv.get_or_create_session("work"), Session)
        t.assert_type(sess.get_window("main"), Window)
        t.assert_type(sess.get_or_create_window("main"), Window)
        t.assert_type(srv.scoped_connect_or_start(), Scoped[Server])
        t.assert_type(srv.scoped_session("work"), Scoped[Session])
        t.assert_type(sess.scoped_window("main"), Scoped[Window])
        t.assert_type(win.scoped_pane(), Scoped[Pane])
        t.assert_type(srv.own(), Scoped[Server])
        t.assert_type(sess.own(), Scoped[Session])
        t.assert_type(win.own(), Scoped[Window])
        t.assert_type(pane.own(), Scoped[Pane])
        t.assert_type(Scoped.adopt(pane), Scoped[Pane])


# ---------------------------------------------------------------------------
# 1. Shared Bedrock & Transport
# ---------------------------------------------------------------------------


def test_no_duplicate_verb_methods_on_server_or_session() -> None:
    """Forbid find_or_create / create_session / reuse_session / Owned duplication."""
    for forbidden in ("find_or_create_session", "create_session", "reuse_session"):
        assert not hasattr(Server, forbidden)
    for forbidden in ("find_or_create_window", "create_window", "reuse_window"):
        assert not hasattr(Session, forbidden)
    assert not hasattr(libtmux, "Owned")


def test_connect_or_start_tracks_created_and_keeps_env_clean(
    short_sock: pathlib.Path,
) -> None:
    """connect_or_start sets created=True on cold boot and cleans startup env."""
    srv1 = Server(socket_path=short_sock)
    assert srv1.created is None

    returned = srv1.connect_or_start()
    assert returned is srv1
    assert srv1.created is True
    assert srv1.is_alive() is True

    global_env = srv1.show_environment()
    assert not any(k.startswith(("_LIBTMUX_", "LIBTMUX_")) for k in global_env)

    srv2 = Server(socket_path=short_sock)
    assert srv2.created is None
    srv2.connect_or_start()
    assert srv2.created is False


def test_bare_server_warns_only_on_non_default_inherited_tmux(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bare Server() emits FutureWarning when $TMUX names a non-default socket."""
    with monkeypatch.context() as m:
        m.setenv("TMUX", "/tmp/tmux-custom-nondefault/sock,4242,0")
        with pytest.warns(FutureWarning, match=r"Server\.from_env\(\)"):
            _ = Server()
        _ = Server(socket_name="explicit_sock")
        _ = Server(socket_path="/tmp/explicit_path")

    default_sock = resolve_socket_path()
    with monkeypatch.context() as m:
        m.setenv("TMUX", f"{default_sock},4242,0")
        _ = Server()

    with monkeypatch.context() as m:
        m.delenv("TMUX", raising=False)
        _ = Server()


def test_has_session_strict_distinguishes_miss_from_dead_or_broken_socket(
    short_sock: pathlib.Path,
) -> None:
    """has_session_strict answers bool on live server and raises when dead."""
    srv = Server(socket_path=short_sock)

    with pytest.raises(exc.TmuxSessionLookupError):
        srv.has_session_strict("alpha")

    srv.connect_or_start()
    assert srv.has_session_strict("alpha") is False

    srv.new_session(session_name="alpha-extended")
    assert srv.has_session_strict("alpha") is False
    assert srv.has_session_strict("alpha", exact=False) is True
    assert srv.has_session_strict("alpha-extended") is True

    with pytest.raises(exc.BadSessionName):
        srv.has_session_strict("bad:name")

    srv.kill()
    blocked_dir = short_sock.parent / "blocked"
    blocked_dir.mkdir(mode=0o000)
    try:
        if os.geteuid() != 0:
            broken = Server(socket_path=blocked_dir / "s")
            with pytest.raises(exc.TmuxSessionLookupError):
                broken.has_session_strict("alpha")
    finally:
        blocked_dir.chmod(stat.S_IRWXU)
        blocked_dir.rmdir()

    missing_bin_srv = Server(socket_name="missing-bin", tmux_bin="/nonexistent-tmux")
    with pytest.raises(exc.TmuxCommandNotFound):
        missing_bin_srv.has_session_strict("alpha")
    with pytest.raises(exc.TmuxCommandNotFound):
        missing_bin_srv.get_session("alpha")
    with pytest.raises(exc.TmuxCommandNotFound):
        missing_bin_srv.get_or_create_session("alpha")


def test_get_session_and_get_window_strict_exact_lookup(
    short_sock: pathlib.Path,
) -> None:
    """get_session and get_window match exact names and classify errors strictly."""
    srv = Server(socket_path=short_sock)

    with pytest.raises(exc.TmuxSessionLookupError):
        srv.get_session("work")

    srv.connect_or_start()
    with pytest.raises(exc.TmuxObjectDoesNotExist):
        srv.get_session("work")

    created = srv.new_session(session_name="work-2", window_name="editor-2")
    assert created.created is True

    with pytest.raises(exc.TmuxObjectDoesNotExist):
        srv.get_session("work")
    with pytest.raises(exc.TmuxObjectDoesNotExist):
        created.get_window("editor")

    exact_sess = srv.get_session("work-2")
    assert exact_sess.session_id == created.session_id
    assert exact_sess.created is False

    exact_win = exact_sess.get_window("editor-2")
    assert exact_win.window_name == "editor-2"
    assert exact_win.created is False

    srv.kill()
    with pytest.raises(exc.TmuxSessionLookupError):
        exact_sess.get_window("editor-2")


def test_is_target_not_found_and_daemon_not_running_predicates() -> None:
    """Verify exact-prefix target-miss and daemon-not-running classifiers."""
    assert exc.is_target_not_found_error("can't find session: $3") is True
    assert exc.is_target_not_found_error("kill-pane: can't find pane: %9") is True
    assert exc.is_target_not_found_error("can't find terminfo database") is False
    assert exc.is_target_not_found_error("echo can't find pane: %1") is False

    assert exc.is_daemon_not_running_error("no server running on /tmp/s") is True
    assert (
        exc.is_daemon_not_running_error(
            "error connecting to /tmp/s (No such file or directory)"
        )
        is True
    )
    assert (
        exc.is_daemon_not_running_error(
            "error connecting to /tmp/s (Permission denied)"
        )
        is False
    )


def test_environment_validation_raises_tmux_environment_error(
    server: Server,
) -> None:
    """Invalid environment keys or NUL bytes raise TmuxEnvironmentError."""
    for bad_env in ({"": "v"}, {"A=B": "v"}, {"A\x00": "v"}, {"A": "v\x00"}):
        with pytest.raises(exc.TmuxEnvironmentError):
            server.new_session(session_name="badenv", environment=bad_env)
        with pytest.raises(ValueError, match=r"environment|NUL"):
            tmux_cmd("-V", env=bad_env)


def test_newline_in_start_directory_and_dead_pane_repr_zero_subprocesses(
    server: Server,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """new_session handles LF paths and repr(pane) spawns zero subprocesses."""
    lf_dir = tmp_path / "dir_line1\ndir_line2"
    lf_dir.mkdir()

    sess = server.new_session(
        session_name="lf-session",
        start_directory=lf_dir,
        window_name="lf-win",
    )
    assert sess.session_path == str(lf_dir)
    pane = sess.active_pane
    assert pane is not None
    win = sess.active_window

    server.kill()

    def forbid_cmd(*_args: object, **_kwargs: object) -> t.NoReturn:
        msg = "repr must not invoke server.cmd or spawn subprocesses"
        raise AssertionError(msg)

    monkeypatch.setattr(server, "cmd", forbid_cmd)
    monkeypatch.setattr(subprocess, "Popen", forbid_cmd)

    rendered_pane = repr(pane)
    rendered_win = repr(win)
    assert pane.pane_id is not None and pane.pane_id in rendered_pane
    assert "lf-session" in rendered_pane
    assert "lf-win" in rendered_win

    saved_id = pane.pane_id
    pane.pane_id = None
    assert saved_id in repr(pane)


def test_c_locale_utf8_flag_raw_bytes_and_ascii_fsencode_subprocess(
    short_sock: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """tmux_cmd passes -u under C locale, keeps _raw_stdout, and survives utf8=0."""
    assert _tmux_needs_utf8_flag({"LC_ALL": "C"}) is True
    assert _tmux_needs_utf8_flag({"LC_ALL": "en_US.UTF-8"}) is False

    c_env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"LC_ALL", "LC_CTYPE", "LANG", "TMUX"}
    }
    c_env["LC_ALL"] = "C"

    with monkeypatch.context() as m:
        m.setenv("LC_ALL", "C")
        srv = Server(socket_path=short_sock)
        sess = srv.new_session(session_name="café-λ", window_name="win-ω")
        assert sess.session_name == "café-λ"
        assert sess.active_window.window_name == "win-ω"

    proc = tmux_cmd(
        f"-S{short_sock}",
        "display-message",
        "-p",
        "café",
        env=c_env,
    )
    assert "-u" in proc.cmd
    assert isinstance(proc._raw_stdout, bytes)
    assert isinstance(proc._raw_stderr, bytes)
    assert b"caf\xc3\xa9" in proc._raw_stdout

    repo_src = str(pathlib.Path(libtmux.__file__).resolve().parents[1])
    code = (
        "import sys; "
        f"sys.path.insert(0, {repo_src!r}); "
        "from libtmux import Server; "
        f"srv = Server(socket_path={str(short_sock)!r}); "
        r"expected = 'caf\xe9-\u03bb'; "
        "s = srv.get_session(expected); "
        "assert s.session_name == expected, s.session_name"
    )
    child = subprocess.run(
        [sys.executable, "-X", "utf8=0", "-c", code],
        env={**c_env, "PYTHONCOERCECLOCALE": "0"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert child.returncode == 0, child.stderr


def test_control_mode_closes_streams_without_resource_warning(
    server: Server,
) -> None:
    """ControlMode._terminate closes streams cleanly under ResourceWarning."""
    sess = server.new_session(session_name="ctl-clean")
    with warnings.catch_warnings():
        warnings.simplefilter("error", ResourceWarning)
        with ControlMode(server=server, session=sess) as ctl:
            proc = ctl._proc
            assert ctl.client_name != ""
        assert proc.stdout is not None and proc.stdout.closed
        assert proc.stderr is not None and proc.stderr.closed
        del ctl
        gc.collect()


def test_created_flag_unowned_enter_warning_and_break_pane_created_check(
    server: Server,
) -> None:
    """Unowned handles warn on `with` and break_pane sets _created accurately."""
    sess = server.new_session(session_name="own-flags")
    assert sess.created is True
    assert sess.kill_on_exit is None

    win = sess.new_window(window_name="multi")
    assert win.created is True

    split_pane = win.split()
    assert split_pane.created is True

    broken_new = split_pane.break_pane(window_name="broken-new")
    assert broken_new.created is True

    # Breaking the sole pane in `broken_new` moves the existing window.
    sole_pane = broken_new.active_pane
    assert sole_pane is not None
    broken_same = sole_pane.break_pane(window_name="broken-same")
    assert broken_same.window_id == broken_new.window_id
    assert broken_same.created is False

    borrowed_sess = server.get_session("own-flags")
    borrowed_win = borrowed_sess.get_window("multi")
    borrowed_pane = borrowed_win.panes[0]
    assert borrowed_sess.created is False
    assert borrowed_win.created is False
    assert borrowed_pane.created is False

    borrowed_pane.kill_on_exit = False
    with borrowed_pane:
        pass
    assert borrowed_pane in borrowed_win.panes

    borrowed_pane.kill_on_exit = None
    split_extra = borrowed_win.split()
    unowned_extra = Pane.from_pane_id(server=server, pane_id=str(split_extra.pane_id))
    with pytest.warns(FutureWarning, match="unowned Pane"), unowned_extra:
        pass
    assert split_extra not in borrowed_win.panes


def test_get_or_create_session_and_window_reuse_vs_create_and_race(
    short_sock: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """get_or_create_* preserves reused objects in `with` and reconciles races."""
    srv = Server(socket_path=short_sock)

    s1 = srv.get_or_create_session(
        "shared",
        window_name=Format("init-#{pid}"),
        x=120,
        y=40,
        environment={"APP_ENV": "dev"},
    )
    assert s1.created is True
    assert s1.kill_on_exit is True
    expected_pid = srv.cmd("display-message", "-p", "#{pid}").stdout[0]
    assert s1.active_window.window_name == f"init-{expected_pid}"

    with srv.get_or_create_session("shared") as s2:
        assert s2.session_id == s1.session_id
        assert s2.created is False
        assert s2.kill_on_exit is False
    assert srv.has_session_strict("shared") is True

    w1 = s1.get_or_create_window("logs", environment={"LOG_LEVEL": "info"})
    assert w1.created is True
    assert w1.kill_on_exit is True

    with s1.get_or_create_window("logs") as w2:
        assert w2.window_id == w1.window_id
        assert w2.created is False
        assert w2.kill_on_exit is False
    assert s1.get_window("logs").window_id == w1.window_id

    # Inject a concurrent session creation right before new-session runs.
    orig_create = Server._create_session_direct
    injected = False

    def racing_create(
        self_srv: Server,
        *,
        session_name: str | Format | None = None,
        attach: bool = False,
        start_directory: str | os.PathLike[str] | Format | None = None,
        window_name: str | Format | None = None,
        window_command: str | None = None,
        x: int | t.Literal["-"] | None = None,
        y: int | t.Literal["-"] | None = None,
        environment: t.Mapping[str, str] | None = None,
        detach_others: bool | None = None,
        no_size: bool | None = None,
        client_flags: str | None = None,
        kill_on_exit: bool | None = None,
    ) -> Session:
        nonlocal injected
        if not injected and session_name == "raced-sess":
            injected = True
            orig_create(self_srv, session_name="raced-sess", attach=False)
        return orig_create(
            self_srv,
            session_name=session_name,
            attach=attach,
            start_directory=start_directory,
            window_name=window_name,
            window_command=window_command,
            x=x,
            y=y,
            environment=environment,
            detach_others=detach_others,
            no_size=no_size,
            client_flags=client_flags,
            kill_on_exit=kill_on_exit,
        )

    monkeypatch.setattr(Server, "_create_session_direct", racing_create)
    loser = srv.get_or_create_session("raced-sess")
    assert injected is True
    assert loser.created is False
    assert loser.kill_on_exit is False
    assert loser.session_name == "raced-sess"


# ---------------------------------------------------------------------------
# 2. Single-Use `Scoped[T]` Guards
# ---------------------------------------------------------------------------


def test_scoped_session_policies_and_concurrent_race(
    short_sock: pathlib.Path,
) -> None:
    """scoped_session enforces get_or_create, create, reuse, and thread races."""
    srv = Server(socket_path=short_sock)

    with pytest.raises((exc.TmuxSessionLookupError, exc.TmuxObjectDoesNotExist)):
        srv.scoped_session("missing", policy="reuse")

    guard_create = srv.scoped_session("ephemeral", policy="create")
    assert isinstance(guard_create, Scoped)
    assert guard_create.created is True
    assert guard_create.adopted is False
    assert guard_create.owns_teardown is True
    with guard_create as sess:
        assert sess.session_name == "ephemeral"
        pane = sess.active_pane
        assert pane is not None
        env_out = srv.cmd("show-environment", "-t", str(sess.session_id)).stdout
        assert not any("libtmux_owner" in line.lower() for line in env_out)
    assert guard_create.closed is True
    assert guard_create.owns_teardown is False
    assert not srv.is_alive() or not srv.has_session_strict("ephemeral")

    srv.connect_or_start()
    barrier = threading.Barrier(6)

    def contender() -> Scoped[Session]:
        local_srv = Server(socket_path=short_sock)
        barrier.wait(timeout=5.0)
        return local_srv.scoped_session("contended", policy="get_or_create")

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        guards = [f.result() for f in [pool.submit(contender) for _ in range(6)]]

    creators = [g for g in guards if g.created]
    reusers = [g for g in guards if not g.created]
    assert len(creators) == 1
    assert len(reusers) == 5
    assert creators[0].owns_teardown is True
    assert all(not r.owns_teardown for r in reusers)

    for r in reusers:
        with r as s:
            assert s.session_id == creators[0].value.session_id
    assert srv.has_session_strict("contended") is True

    with pytest.raises(exc.TmuxSessionExists):
        srv.scoped_session("contended", policy="create")

    reuse_guard = srv.scoped_session("contended", policy="reuse")
    assert reuse_guard.created is False
    assert reuse_guard.owns_teardown is False
    with reuse_guard:
        pass
    assert srv.has_session_strict("contended") is True

    creators[0].close()
    assert srv.has_session_strict("contended") is False


def test_scoped_session_format_reuse_never_starts_a_server(server: Server) -> None:
    """A format cannot resolve against a missing daemon under the reuse policy."""
    with pytest.raises(exc.TmuxSessionLookupError):
        server.scoped_session(Format("work-#{pid}"), policy="reuse")
    assert not server.is_alive()


@pytest.mark.parametrize("policy", ["reuse", "get_or_create"])
def test_scoped_session_borrows_expanded_name(
    server: Server, policy: t.Literal["reuse", "get_or_create"]
) -> None:
    """An expanded session name selects an existing session without owning it."""
    original = server.new_session(session_name=Format("work-#{pid}"))
    name = f"work-{original.pid}"
    assert original.session_name == name
    guard = server.scoped_session(Format("work-#{pid}"), policy=policy)
    with guard as borrowed:
        assert not guard.owns_teardown
        assert borrowed.session_id == original.session_id
    assert server.get_session(name).session_id == original.session_id


@pytest.mark.parametrize("policy", ["reuse", "get_or_create"])
def test_scoped_window_selects_borrowed_window(
    session: Session, policy: t.Literal["reuse", "get_or_create"]
) -> None:
    """Selecting a borrowed window leaves it alive when the scope closes."""
    target = session.new_window(window_name="logs", attach=False)
    assert session.active_window.window_id != target.window_id
    guard = session.scoped_window("logs", policy=policy, attach=True)
    with guard as borrowed:
        assert not guard.owns_teardown
        assert borrowed.window_id == target.window_id
        assert session.active_window.window_id == target.window_id
    assert session.get_window("logs").window_id == target.window_id


def test_invalid_generation_rolls_back_only_the_new_session(server: Server) -> None:
    """If tmux returns an unusable receipt, clean up only the attempted creation."""
    keeper = server.new_session(session_name="keeper")
    result = server.cmd("set-option", "-s", "@libtmux_owner_generation", "invalid")
    assert result.returncode == 0
    with pytest.raises(exc.LibTmuxException, match="invalid ownership identity"):
        server.scoped_session("unverified", policy="create")
    assert not server.has_session_strict("unverified")
    assert server.get_session("keeper").session_id == keeper.session_id


def test_adopt_rejects_a_session_from_a_replaced_daemon(server: Server) -> None:
    """A stale handle cannot take ownership of a reused session ID."""
    old = server.new_session(session_name="old")
    server.kill()
    replacement = server.new_session(session_name="new")
    assert old.session_id == replacement.session_id
    with pytest.raises(exc.StaleTmuxOwner):
        old.own()
    assert server.get_session("new").session_id == replacement.session_id


def test_scoped_window_and_scoped_pane_lifecycle(server: Server) -> None:
    """scoped_window and scoped_pane fence teardown to exact @id and %id."""
    sess = server.new_session(session_name="scoped-children")

    with pytest.raises(exc.TmuxObjectDoesNotExist):
        sess.scoped_window("absent", policy="reuse")

    win_guard = sess.scoped_window("workers", policy="get_or_create")
    assert win_guard.created is True
    assert win_guard.owns_teardown is True
    with win_guard as win:
        win_id = win.window_id
        pane_guard = win.scoped_pane(environment={"WORKER": "1"})
        assert pane_guard.created is True
        assert pane_guard.owns_teardown is True
        with pane_guard as sub_pane:
            sub_id = sub_pane.pane_id
            assert len(win.panes) == 2
        assert all(p.pane_id != sub_id for p in win.panes)
        assert len(win.panes) == 1
        win_guard.preserve()

    assert win_guard.preserved is True
    assert win_guard.owns_teardown is False
    assert sess.get_window("workers").window_id == win_id

    with sess.scoped_window("workers-ephemeral", policy="create") as w_temp:
        temp_id = w_temp.window_id
        assert temp_id != win_id
    assert all(w.window_id != temp_id for w in sess.windows)
    assert sess.get_window("workers").window_id == win_id


def test_single_use_reentry_preserve_and_idempotent_close(server: Server) -> None:
    """Scoped rejects re-entry, entry after close(), and entry after preserve()."""
    guard1 = server.scoped_session("single-1", policy="create")
    with guard1, pytest.raises(RuntimeError, match="single-use"):
        guard1.__enter__()
    with pytest.raises(RuntimeError, match="closed"):
        guard1.__enter__()
    with pytest.raises(RuntimeError, match="closed"):
        guard1.preserve()
    guard1.close()
    guard1.close()

    guard2 = server.scoped_session("single-2", policy="create")
    preserved_sess = guard2.preserve()
    assert preserved_sess.session_name == "single-2"
    with pytest.raises(RuntimeError, match="preserved"):
        guard2.__enter__()
    guard2.close()
    assert server.has_session_strict("single-2") is True


def test_missing_object_on_same_daemon_closes_cleanly(short_sock: pathlib.Path) -> None:
    """An owned object already deleted on the same daemon closes cleanly."""
    srv = Server(socket_path=short_sock).connect_or_start()
    guard = srv.scoped_session("already-gone", policy="create")
    guard.value.kill()
    # Daemon stays alive with 0 sessions (exit-empty off).
    assert srv.is_alive() is True
    guard.close()
    assert guard.closed is True
    assert guard.cleanup_error is None


def test_retryable_cleanup_error_and_creation_cleanup_error_dual_failure(
    server: Server,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Failed close retains cleanup_error; dual failure raises CreationCleanupError."""
    server.connect_or_start()
    guard = server.scoped_session("retry-me", policy="create")
    real_cmd = server.cmd
    fail_kill = True

    def flaky_cmd(
        cmd: str,
        *args: CmdArg,
        target: str | int | None = None,
        timeout: float | _UnsetType | None = _UNSET,
    ) -> tmux_cmd:
        if fail_kill and cmd == "if-shell":
            return tmux_cmd._from_completed(
                argv=("tmux", "if-shell"),
                raw_stdout=b"",
                raw_stderr=b"simulated transient transport error\n",
                returncode=1,
            )
        return real_cmd(cmd, *args, target=target, timeout=timeout)

    monkeypatch.setattr(server, "cmd", flaky_cmd)
    with pytest.raises(
        exc.LibTmuxException, match="simulated transient transport error"
    ):
        guard.close()
    assert isinstance(guard.cleanup_error, exc.LibTmuxException)
    assert guard.owns_teardown is True
    assert guard.closed is False

    fail_kill = False
    guard.close()
    assert guard.closed is True
    assert guard.owns_teardown is False
    assert guard.cleanup_error is None
    assert server.has_session_strict("retry-me") is False

    fail_kill = True
    dual_guard = server.scoped_session("dual-fail", policy="create")
    with pytest.raises(exc.CreationCleanupError) as exc_info, dual_guard:
        msg = "boom in body"
        raise ValueError(msg)

    dual_err = exc_info.value
    assert isinstance(dual_err.body_error, ValueError)
    assert isinstance(dual_err.cleanup_error, exc.LibTmuxException)
    assert dual_err.owner is dual_guard
    assert dual_guard.owns_teardown is True

    fail_kill = False
    assert isinstance(dual_err.owner, Scoped)
    dual_err.owner.close()
    assert dual_guard.closed is True
    assert dual_guard.cleanup_error is None
    assert server.has_session_strict("dual-fail") is False


# ---------------------------------------------------------------------------
# 3. Adopting Pre-Existing Objects Across All 4 Levels
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("level", ["server", "session", "window", "pane"])
def test_adopt_preexisting_all_4_levels_destroys_same_daemon_and_refuses_replacement(
    level: t.Literal["server", "session", "window", "pane"],
) -> None:
    """`.own()` / `Scoped.adopt` destroys live targets and refuses replaced daemons."""
    for sock in _clean_short_socket(f"own_destroy_{level}"):
        srv = Server(socket_path=sock).connect_or_start()
        keep_sess = srv.new_session(session_name="bystander")
        target_sess = srv.new_session(
            session_name="adopted-sess", window_name="adopted-win"
        )
        target_win = target_sess.new_window(window_name="extra-win")
        target_pane = target_win.split()

        guard: Scoped[Server | Session | Window | Pane]
        if level == "server":
            guard = srv.own()
            expected_kind = "server"
        elif level == "session":
            unowned_sess = srv.get_session("adopted-sess")
            guard = unowned_sess.own()
            expected_kind = "session"
        elif level == "window":
            unowned_win = target_sess.get_window("extra-win")
            guard = Scoped.adopt(unowned_win)
            expected_kind = "window"
        else:
            unowned_pane = Pane.from_pane_id(
                server=srv, pane_id=str(target_pane.pane_id)
            )
            guard = unowned_pane.own()
            expected_kind = "pane"

        assert guard.created is False
        assert guard.adopted is True
        assert guard.owns_teardown is True
        assert guard.identity.kind == expected_kind

        with guard as val:
            assert val is not None

        if level == "server":
            assert srv.is_alive() is False
        elif level == "session":
            assert srv.has_session_strict("adopted-sess") is False
            assert srv.has_session_strict("bystander") is True
        elif level == "window":
            assert all(w.window_id != target_win.window_id for w in target_sess.windows)
            assert srv.has_session_strict("adopted-sess") is True
        else:
            assert all(p.pane_id != target_pane.pane_id for p in target_win.panes)
            assert len(target_win.panes) == 1
        assert keep_sess is not None

    for sock in _clean_short_socket(f"own_stale_{level}"):
        srv = Server(socket_path=sock)
        first_sess = srv.new_session(session_name="incarnation-1", window_name="w1")
        first_win = first_sess.active_window
        first_pane = first_win.active_pane
        assert first_pane is not None

        target_obj: Server | Session | Window | Pane = {
            "server": srv,
            "session": first_sess,
            "window": first_win,
            "pane": first_pane,
        }[level]
        stale_guard = target_obj.own()
        old_pid = stale_guard.identity.server_pid
        old_token = stale_guard.identity.generation_token

        # Replace the daemon on the same socket; new daemon reuses $0, @0, %0.
        srv.kill()
        replacement_sess = srv.new_session(
            session_name="incarnation-2", window_name="w2"
        )
        assert replacement_sess.session_id == first_sess.session_id == "$0"
        assert replacement_sess.active_window.window_id == first_win.window_id
        assert replacement_sess.active_pane is not None
        assert replacement_sess.active_pane.pane_id == first_pane.pane_id

        with pytest.raises(exc.StaleTmuxOwner):
            stale_guard.close()

        # Replacement daemon and its $0/@0/%0 objects remain untouched.
        assert srv.is_alive() is True
        assert srv.has_session_strict("incarnation-2") is True
        new_guard = replacement_sess.own()
        assert (new_guard.identity.server_pid, new_guard.identity.generation_token) != (
            old_pid,
            old_token,
        )


# ---------------------------------------------------------------------------
# 4. All 4 Downstream Scenarios (CAO, tmuxp, OpenHands, libtmux-mcp)
# ---------------------------------------------------------------------------


def test_downstream_cao_create_terminal_rollback_and_adopted_delete(
    short_sock: pathlib.Path,
) -> None:
    """CAO: roll back created terminal on error and delete adopted terminal."""
    srv = Server(socket_path=short_sock).connect_or_start()
    srv.new_session(session_name="cao-existing-supervisor")

    def cao_create_terminal(session_name: str, *, fail_init: bool) -> Session:
        scope = srv.scoped_session(
            session_name,
            policy="create",
            window_name="agent",
            environment={"CAO_TERMINAL_ID": "term-42"},
        )
        with scope:
            if fail_init:
                msg = "provider bootstrap failed"
                raise RuntimeError(msg)
            return scope.preserve()

    with pytest.raises(RuntimeError, match="provider bootstrap failed"):
        cao_create_terminal("cao-failed", fail_init=True)
    assert srv.has_session_strict("cao-failed") is False
    assert srv.has_session_strict("cao-existing-supervisor") is True

    live_term = cao_create_terminal("cao-live", fail_init=False)
    assert srv.has_session_strict("cao-live") is True
    assert live_term.session_name == "cao-live"

    # Adopt pre-existing terminal in a later call and delete it safely.
    srv.get_session("cao-live").own().close()
    assert srv.has_session_strict("cao-live") is False
    assert srv.has_session_strict("cao-existing-supervisor") is True


def test_downstream_tmuxp_xy_geometry_and_preserve(
    short_sock: pathlib.Path,
) -> None:
    """tmuxp: x/y geometry, rollback on build error, and preserve() on success."""
    srv = Server(socket_path=short_sock)

    with (
        pytest.raises(ValueError, match="invalid pane config"),
        srv.scoped_session("tmuxp-ws", x=132, y=43, window_name="editor") as ws,
    ):
        ws.new_window(window_name="logs")
        msg = "invalid pane config"
        raise ValueError(msg)
    assert not srv.is_alive() or not srv.has_session_strict("tmuxp-ws")

    scope = srv.scoped_session("tmuxp-ws", x=132, y=43, window_name="editor")
    with scope as ws:
        assert ws.active_window.window_width == "132"
        assert ws.active_window.window_height == "43"
        ws.get_or_create_window("logs")
        scope.preserve()

    assert srv.has_session_strict("tmuxp-ws") is True
    rebuilt = srv.get_session("tmuxp-ws")
    assert sorted(w.window_name or "" for w in rebuilt.windows) == ["editor", "logs"]


def test_downstream_openhands_lf_cwd_and_stale_reaper(
    short_sock: pathlib.Path,
    tmp_path: pathlib.Path,
) -> None:
    """OpenHands: LF work_dir succeeds and stale reaper refuses restarted daemon."""
    lf_workdir = tmp_path / "openhands_work\nsubdir"
    lf_workdir.mkdir()

    srv = Server(socket_path=short_sock)
    srv.new_session(session_name="openhands-agent")
    scope = srv.scoped_session(
        "openhands-agent",
        policy="create",
        kill_session=True,
        start_directory=lf_workdir,
        x=100,
        y=50,
    )
    with scope as sess:
        initial_win = sess.active_window
        term_win = sess.new_window(window_name="terminal", start_directory=lf_workdir)
        pane = term_win.active_pane
        assert pane is not None
        initial_win.kill()
        assert pane.pane_id is not None and pane.pane_id in repr(pane)
        saved_identity = scope.identity
        scope.preserve()

    srv.kill()
    innocent = srv.new_session(session_name="innocent-new-user")
    assert innocent.session_id == saved_identity.object_id == "$0"

    # Stale OpenHands reaper tries to reap saved_identity -> StaleTmuxOwner!
    reaper = Scoped.from_identity(srv, saved_identity)
    with pytest.raises(exc.StaleTmuxOwner):
        reaper.close()
    assert srv.has_session_strict("innocent-new-user") is True


def test_downstream_libtmux_mcp_cross_request_create_and_fenced_kill(
    short_sock: pathlib.Path,
) -> None:
    """libtmux-mcp: Request 1 serializes ScopedIdentity; Request 2 kills safely."""
    srv_req1 = Server(socket_path=short_sock)
    scope = srv_req1.scoped_session("mcp-task", policy="create")
    scope.preserve()
    serialized = json.dumps(scope.identity.to_dict())

    payload = json.loads(serialized)
    identity = ScopedIdentity.from_dict(payload)
    assert identity == scope.identity
    srv_req2 = Server(socket_path=short_sock)
    Scoped.from_identity(srv_req2, identity).close()
    assert not srv_req2.is_alive() or not srv_req2.has_session_strict("mcp-task")

    # Replay stale token after another daemon starts on same socket -> StaleTmuxOwner.
    srv_req3 = Server(socket_path=short_sock)
    srv_req3.new_session(session_name="mcp-next-generation")
    with pytest.raises(exc.StaleTmuxOwner):
        Scoped.from_identity(srv_req3, identity).close()
    assert srv_req3.has_session_strict("mcp-next-generation") is True


# ---------------------------------------------------------------------------
# 5. Custom `Server.cmd` & Simulated Remote SSH `FakeEngine` Seam
# ---------------------------------------------------------------------------


def _format_row(
    list_cmd: str,
    overrides: dict[str, str],
    *,
    fmt_flag: str | None = None,
) -> str:
    if fmt_flag is not None and fmt_flag.startswith("-F"):
        parts = fmt_flag[2:].split(FORMAT_SEPARATOR)
        if parts and parts[-1] == "":
            parts.pop()
        values = [
            overrides.get(p.removeprefix("#{").removesuffix("}"), "") for p in parts
        ]
        return FORMAT_SEPARATOR.join(values) + FORMAT_SEPARATOR
    fields, _ = get_output_format(list_cmd, "3.7")
    values = [overrides.get(f, "") for f in fields]
    return FORMAT_SEPARATOR.join(values) + FORMAT_SEPARATOR


class SimulatedRemoteSSHEngine:
    """In-memory remote SSH engine matching TmuxEngine(request) -> TmuxResult."""

    endpoint = "ssh://prod-box.example/tmp/tmux-1000/default"

    def __init__(self) -> None:
        self.running = False
        self.pid = 888_777_666
        self.start_time = 1_750_000_000
        self.gen_token = ""
        self.sessions: dict[str, str] = {}
        self._next_sid = 0
        self.requests: list[CompatTmuxRequest] = []

    def tmux_version(self) -> str:
        """Report simulated remote tmux version."""
        return "3.7a"

    def restart_remote_daemon(self) -> None:
        """Simulate remote tmux server restart with new PID/token and $0 reuse."""
        self.pid += 111
        self.start_time += 5
        self.gen_token = ""
        self.sessions = {"$0": "replacement-remote-session"}
        self._next_sid = 1

    def execute(self, request: CompatTmuxRequest) -> _FakeResult:
        """Simulate remote tmux command queue execution."""
        self.requests.append(request)
        cmds = request.commands
        first = cmds[0][0] if cmds and cmds[0] else ""

        if first == "start-server":
            assert len(cmds) == 2
            if request.env is not None:
                assert len(request.env) == 1
                assert "PATH" not in request.env
            was_running = self.running
            self.running = True
            if not self.gen_token:
                self.gen_token = "1234567890abcdef1234567890abcdef"
            tag = "existing" if was_running else "created"
            out = (
                f"{tag}|{self.pid}|{self.start_time}|"
                f"{self.gen_token}|/tmp/tmux-1000/default\n"
            )
            return _FakeResult(out.encode(), b"", 0)

        if not self.running and first != "new-session":
            return _FakeResult(b"", b"no server running on /tmp/tmux-1000/default\n", 1)

        if first == "has-session":
            target = cmds[0][2] if len(cmds[0]) >= 3 and cmds[0][1] == "-t" else ""
            name = target.removeprefix("=")
            if name in self.sessions.values():
                return _FakeResult(b"", b"", 0)
            return _FakeResult(b"", f"can't find session: {name}\n".encode(), 1)

        if first == "list-sessions":
            fmt_arg = next((tok for tok in cmds[0] if tok.startswith("-F")), None)
            lines = [
                _format_row(
                    "list-sessions",
                    {
                        "session_id": sid,
                        "session_name": sname,
                        "pid": str(self.pid),
                        "start_time": str(self.start_time),
                        "socket_path": "/tmp/tmux-1000/default",
                    },
                    fmt_flag=fmt_arg,
                )
                for sid, sname in self.sessions.items()
            ]
            body = "\n".join(lines) + ("\n" if lines else "")
            return _FakeResult(body.encode(), b"", 0)

        if first == "new-session":
            assert request.env is None
            self.running = True
            sname = f"s{self._next_sid}"
            for tok in cmds[0]:
                if tok.startswith("-s"):
                    sname = tok[2:]
            if sname in self.sessions.values():
                return _FakeResult(b"", f"duplicate session: {sname}\n".encode(), 1)
            if len(cmds) >= 2 and cmds[1][0] == "set-option" and not self.gen_token:
                self.gen_token = cmds[1][3]
            elif not self.gen_token:
                self.gen_token = "1234567890abcdef1234567890abcdef"
            sid = f"${self._next_sid}"
            self._next_sid += 1
            self.sessions[sid] = sname
            fmt_arg = next((tok for tok in cmds[0] if tok.startswith("-F")), None)
            row = _format_row(
                "list-sessions",
                {
                    "session_id": sid,
                    "session_name": sname,
                    "pid": str(self.pid),
                    "start_time": str(self.start_time),
                    "socket_path": "/tmp/tmux-1000/default",
                },
                fmt_flag=fmt_arg,
            )
            probe = (
                f"__libtmux_id__:{self.pid}:{self.start_time}:"
                f"{self.gen_token}:/tmp/tmux-1000/default"
            )
            return _FakeResult(f"{row}\n{probe}\n".encode(), b"", 0)

        if first == "set-option" and len(cmds) >= 2 and cmds[1][0] == "display-message":
            if not self.gen_token:
                self.gen_token = cmds[0][3]
            disp = cmds[1]
            target_id = disp[3] if "-t" in disp else ""
            reported = target_id if target_id in self.sessions else ""
            out = (
                f"{self.pid}|{self.start_time}|{self.gen_token}|"
                f"{reported}|/tmp/tmux-1000/default\n"
            )
            return _FakeResult(out.encode(), b"", 0)

        if first == "if-shell":
            cond = cmds[0][2]
            true_branch = cmds[0][3]
            false_branch = cmds[0][4]
            expected = (
                f"#{{&&:#{{&&:#{{==:#{{pid}},{self.pid}}},"
                f"#{{==:#{{start_time}},{self.start_time}}}}},"
                f"#{{==:#{{@libtmux_owner_generation}},{self.gen_token}}}}}"
            )
            if cond != expected:
                return _FakeResult(
                    b"", f"unknown command: {false_branch}\n".encode(), 1
                )
            if true_branch.startswith(("'kill-server'", "kill-server")):
                self.running = False
                self.sessions.clear()
                return _FakeResult(b"", b"", 0)
            for sid in list(self.sessions):
                if sid in true_branch:
                    del self.sessions[sid]
                    return _FakeResult(b"", b"", 0)
            return _FakeResult(b"", b"can't find session: $99\n", 1)

        msg = f"unexpected command in SimulatedRemoteSSHEngine: {cmds!r}"
        raise AssertionError(msg)


def test_simulated_remote_ssh_fake_engine_and_legacy_custom_cmd_zero_not_implemented(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FakeEngine and custom Server.cmd raise zero NotImplementedError."""

    def forbid_popen(*_args: object, **_kwargs: object) -> t.NoReturn:
        msg = "engine/custom-cmd tests must never spawn local subprocesses"
        raise AssertionError(msg)

    monkeypatch.setattr(subprocess, "Popen", forbid_popen)
    monkeypatch.setenv("TMUX", "/tmp/local-pane-sock,123,0")

    # A. Simulated remote SSH FakeEngine
    engine = SimulatedRemoteSSHEngine()
    remote_srv = Server(
        socket_name="remote-ssh",
        tmux_bin="/no/local/tmux",
        engine=engine,
    )

    with remote_srv.scoped_connect_or_start() as connected:
        assert connected.created is True
        assert "-Lremote-ssh" in engine.requests[0].client_args
        remote_srv.scoped_connect_or_start().close()
        assert remote_srv.has_session_strict("remote-work") is False
        # Preserve server for session tests below
    # Restart via connect_or_start after scoped_connect_or_start tore it down:
    assert engine.running is False
    srv_guard = remote_srv.scoped_connect_or_start()
    assert srv_guard.owns_teardown is True
    srv_guard.preserve()

    req_before_create = len(engine.requests)
    scope = remote_srv.scoped_session("remote-work", policy="create")
    # Single-queue creation receipt: 1 request ("new-session ; set-option ; display")!
    assert len(engine.requests) - req_before_create == 1
    assert scope.created is True
    assert scope.identity.server_pid == 888_777_666
    with scope as sess:
        assert sess.session_name == "remote-work"
        Scoped.preserve_all(scope)

    reused = remote_srv.get_or_create_session("remote-work")
    assert reused.created is False
    assert reused.kill_on_exit is False

    # Adopt pre-existing remote session, then simulate remote daemon restart.
    adopted_remote = reused.own()
    engine.restart_remote_daemon()
    with pytest.raises(exc.StaleTmuxOwner):
        adopted_remote.close()
    assert remote_srv.has_session_strict("replacement-remote-session") is True

    remote_srv.get_session("replacement-remote-session").own().close()
    assert remote_srv.has_session_strict("replacement-remote-session") is False

    class _Carrier:
        result = _FakeResult(b"engine-bytes\n", b"", 0)
        _raw_stdout = b"fallback\n"

    assert extract_raw_stdout(_Carrier()) == b"engine-bytes\n"

    # B. Legacy subclass `def cmd(self, cmd, *args, target=None)` (no timeout/env)
    engine2 = SimulatedRemoteSSHEngine()

    class LegacySubclassedServer(Server):
        def cmd(
            self,
            cmd: str,
            *args: CmdArg,
            target: str | int | None = None,
            timeout: float | _UnsetType | None = _UNSET,
        ) -> tmux_cmd:
            assert timeout is _UNSET or timeout is None
            tail = (
                (cmd, "-t", str(target), *(str(a) for a in args))
                if target is not None
                else (cmd, *(str(a) for a in args))
            )
            req = CompatTmuxRequest(commands=split_command_chain(tail))
            res = engine2.execute(req)
            return tmux_cmd._from_completed(
                argv=("tmux", *tail),
                raw_stdout=res.stdout,
                raw_stderr=res.stderr,
                returncode=res.returncode,
            )

    legacy = LegacySubclassedServer(socket_name="legacy-ssh", tmux_bin="/no/local/tmux")
    legacy.connect_or_start()
    with legacy.scoped_session("legacy-sess") as lsess:
        assert lsess.session_name == "legacy-sess"
    assert legacy.has_session_strict("legacy-sess") is False

    # Also verify a monkeypatched `server.cmd` omitting `timeout` altogether!
    engine3 = SimulatedRemoteSSHEngine()
    mp_srv = Server(socket_name="mp-ssh", tmux_bin="/no/local/tmux")

    def bare_legacy_cmd(
        cmd: str,
        *args: CmdArg,
        target: str | int | None = None,
    ) -> tmux_cmd:
        tail = (
            (cmd, "-t", str(target), *(str(a) for a in args))
            if target is not None
            else (cmd, *(str(a) for a in args))
        )
        req = CompatTmuxRequest(commands=split_command_chain(tail))
        res = engine3.execute(req)
        return tmux_cmd._from_completed(
            argv=("tmux", *tail),
            raw_stdout=res.stdout,
            raw_stderr=res.stderr,
            returncode=res.returncode,
        )

    monkeypatch.setattr(mp_srv, "cmd", bare_legacy_cmd)
    mp_srv.connect_or_start()
    with mp_srv.scoped_session("mp-sess") as msess:
        assert msess.session_name == "mp-sess"
        with pytest.raises(
            NotImplementedError, match="explicit timeout keyword argument"
        ):
            msess.own(timeout=0.05)
    assert mp_srv.has_session_strict("mp-sess") is False

    # Long remote socket_path is not constrained by local kernel sun_path limits.
    long_remote_sock = "/var/run/" + ("remote_segment_" * 10) + "tmux.sock"
    long_remote_srv = Server(
        socket_path=long_remote_sock,
        tmux_bin="/no/local/tmux",
        engine=engine3,
    )
    assert f"-S{long_remote_sock}" in long_remote_srv._socket_args()

    # KeyboardInterrupt inside Scoped.__exit__ propagates directly without wrapping.
    with pytest.raises(KeyboardInterrupt), mp_srv.scoped_session("kb-sess"):
        raise KeyboardInterrupt


def test_scoped_connect_or_start_cli_exit_empty_and_window_races(
    short_sock: pathlib.Path,
) -> None:
    """CLI exit-empty survives; concurrent server and window guards elect one owner."""
    import shutil

    tmux_bin = shutil.which("tmux")
    assert tmux_bin is not None

    # 1. Pre-existing CLI server keeps exit-empty == "on" and owns_teardown is False.
    subprocess.run(
        [tmux_bin, f"-S{short_sock}", "-f/dev/null", "new-session", "-d", "-s", "cli"],
        check=True,
    )
    srv = Server(socket_path=short_sock)
    with srv.scoped_connect_or_start() as borrowed_srv:
        assert borrowed_srv.created is False
        assert borrowed_srv.cmd("show-options", "-sv", "exit-empty").stdout == ["on"]
    assert srv.has_session_strict("cli") is True
    srv.kill()

    # 2. 6-worker concurrent scoped_connect_or_start() elects 1 owner, 5 borrowers.
    barrier = threading.Barrier(6)

    def boot_worker() -> Scoped[Server]:
        worker_srv = Server(socket_path=short_sock)
        barrier.wait(timeout=5.0)
        return worker_srv.scoped_connect_or_start()

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        guards = list(pool.map(lambda _: boot_worker(), range(6)))

    owners = [g for g in guards if g.owns_teardown]
    borrowers = [g for g in guards if not g.owns_teardown]
    assert len(owners) == 1
    assert len(borrowers) == 5

    for b in borrowers:
        with b:
            pass
    assert owners[0].value.is_alive() is True

    # 3. 6-worker concurrent scoped_window("shared-logs") elects 1 owner, 5 borrowers.
    sess = owners[0].value.new_session(session_name="win-race")
    win_barrier = threading.Barrier(6)

    def win_worker() -> Scoped[Window]:
        ws = Server(socket_path=short_sock).get_session("win-race")
        win_barrier.wait(timeout=5.0)
        return ws.scoped_window("shared-logs")

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        win_guards = list(pool.map(lambda _: win_worker(), range(6)))

    win_owners = [g for g in win_guards if g.owns_teardown]
    win_borrowers = [g for g in win_guards if not g.owns_teardown]
    assert len(win_owners) == 1
    assert len(win_borrowers) == 5
    assert len({g.value.window_id for g in win_guards}) == 1

    for wb in win_borrowers:
        with wb:
            pass
    assert len(sess.windows.filter(window_name="shared-logs")) == 1

    with win_owners[0]:
        pass
    assert len(sess.windows.filter(window_name="shared-logs")) == 0

    with owners[0]:
        pass
    assert owners[0].value.is_alive() is False

    for bad in (
        {"kind": "bogus"},
        {
            "kind": "session",
            "server_pid": True,
            "server_start_time": 1,
            "generation_token": "a" * 32,
            "object_id": "$1",
        },
        {
            "kind": "server",
            "server_pid": 1,
            "server_start_time": 1,
            "generation_token": "a" * 32,
            "object_id": "$0",
        },
        {
            "kind": "window",
            "server_pid": 1,
            "server_start_time": 1,
            "generation_token": "not-hex",
            "object_id": "@0",
        },
        {
            "kind": "pane",
            "server_pid": 1,
            "server_start_time": 1,
            "generation_token": "a" * 32,
            "object_id": "$0",
        },
    ):
        with pytest.raises(ValueError, match=r"ScopedIdentity|ID|kind|generation"):
            ScopedIdentity.from_dict(bad)

    # Exercise Scoped.from_identity across server, window, and pane receipts + repr.
    srv_rcpt = ScopedIdentity(
        socket_path=str(short_sock),
        server_pid=1,
        server_start_time=100,
        generation_token="b" * 32,
        kind="server",
    )
    assert srv_rcpt.start_time == 100
    win_rcpt = ScopedIdentity(
        socket_path=str(short_sock),
        server_pid=1,
        server_start_time=100,
        generation_token="b" * 32,
        kind="window",
        object_id="@9",
    )
    pane_rcpt = ScopedIdentity(
        socket_path=str(short_sock),
        server_pid=1,
        server_start_time=100,
        generation_token="b" * 32,
        kind="pane",
        object_id="%9",
    )
    dummy_srv = Server(socket_path=short_sock)
    for rcpt in (srv_rcpt, win_rcpt, pane_rcpt):
        rebuilt = Scoped.from_identity(dummy_srv, rcpt)
        assert "Scoped(" in repr(rebuilt)
        assert rebuilt.adopted is True
        assert rebuilt.owns_teardown is True
        rebuilt.preserve()
        assert rebuilt.preserved is True
        assert rebuilt.owns_teardown is False
        rebuilt.close()
        assert rebuilt.closed is True
