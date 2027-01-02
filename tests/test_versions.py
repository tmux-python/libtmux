"""tmux version checks before ordinary public dispatch."""

from __future__ import annotations

import copy
import itertools
import os
import pathlib
import pickle
import shutil
import subprocess
import tempfile
import typing as t

import pytest

from libtmux import Server, Window, exc
from libtmux._compat import LooseVersion
from libtmux._internal import support
from libtmux._internal.query_list import QueryList
from libtmux._internal.support import versions
from libtmux.common import tmux_cmd
from libtmux.test.retry import retry_until


def _is_probe(argv: list[str]) -> bool:
    return argv[-3:-1] == ["run-shell", "-C"]


def _reply(argv: list[str], version: str) -> subprocess.CompletedProcess[str]:
    """Answer a version probe the way a live daemon does."""
    return subprocess.CompletedProcess(
        argv, 1, "", f"unknown command: {argv[-1].replace('#{version}', version)}\n"
    )


SUPPORTED = [
    "3.3a",
    "3.3b",
    "3.4",
    "3.7d",
    "3.8",
    "3.10",
    "4.0",
    "3.4-rc",
    "3.8-rc",
    "3.8-rc2",
    "next-3.4",
    "next-3.9",
]
BELOW_FLOOR = ["3.3", "3.2a", "3.3-rc", "3.2-rc5", "next-3.3"]
UNPARSEABLE = [
    "master",
    "openbsd-7.6",
    "",
    "3",
    "garbage",
    "3.3a garbage",
    "3.3a\n3.7",
    "3.3a-master",
    "3.8-rc0",
    "3.8-rc01",
    "3.3a-dev",
    "next-3.3a",
    "next-3.9-master",
    "next-3.9a",
    "3.3a-rc",
    "3.3a-rc1",
    "03.3a",
    "3.03a",
    "3.3A",
    "3.3aa",
    "3.3a ",
    "\u0663.\u0663a",
]


@pytest.mark.parametrize("version", SUPPORTED)
def test_checked_release(version: str) -> None:
    """Every form tmux reports at or above the floor is supported."""
    versions.require_version(version)


@pytest.mark.parametrize("version", [*BELOW_FLOOR, *UNPARSEABLE])
def test_refused_release(version: str) -> None:
    """Older and unparseable reports are never supported."""
    with pytest.raises(exc.VersionTooLow, match=r"3\.3a"):
        versions.require_version(version)


@pytest.mark.parametrize(
    "ascending",
    [
        ["next-3.7", "3.7-rc", "3.7-rc3", "3.7", "3.7a"],
        ["next-3.4", "3.4-rc", "3.4"],
        ["3.9", "3.10"],
        ["3.3", "3.3a", "3.3b"],
    ],
)
def test_release_order(ascending: list[str]) -> None:
    """Development builds precede candidates, which precede the release."""
    for lower, higher in itertools.pairwise(ascending):
        assert versions.is_at_least(higher, lower)
        assert not versions.is_at_least(lower, higher)


@pytest.mark.parametrize(
    ("version", "allowed"),
    [
        ("3.8-rc2", True),
        ("next-3.8", True),
        ("next-3.7", False),
        ("3.7-rc2", False),
        ("3.7", True),
    ],
)
def test_candidates_rank_against_a_feature_floor(version: str, allowed: bool) -> None:
    """A build below a release does not inherit that release's features."""
    assert versions.is_at_least(version, "3.7") is allowed


_READS: dict[str, t.Callable[[Server], object]] = {
    "alive": lambda server: server.is_alive(),
    "sessions": lambda server: server.sessions,
    "attached-sessions": lambda server: server.attached_sessions,
    "windows": lambda server: server.windows,
    "panes": lambda server: server.panes,
    "clients": lambda server: server.clients,
    "search-sessions": lambda server: server.search_sessions(),
    "search-windows": lambda server: server.search_windows(),
    "search-panes": lambda server: server.search_panes(),
    "linked-sessions": lambda server: (
        Window(server=server, window_id="@1").linked_sessions
    ),
    "nested-query": lambda server: QueryList([server]).filter(windows__window_name="x"),
    "nested-linked": lambda server: QueryList(
        [Window(server=server, window_id="@1")]
    ).filter(linked_sessions__noeq=[]),
    "query": lambda server: QueryList([server]).filter(sessions__noeq=[]),
    "get": lambda server: QueryList([server]).get(sessions__noeq=[], default=None),
}


@pytest.mark.parametrize(
    "route",
    [
        "raw-read",
        "raw-write",
        "raw-batch",
        "server",
        "raise-if-dead",
        "kill",
        *_READS,
    ],
)
def test_older_daemon_refused_before_dispatch(
    monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    """Synthetic version reports let the test assert zero requested effects."""
    probes: list[list[str]] = []

    def probe(argv: list[str]) -> subprocess.CompletedProcess[str]:
        probes.append(argv)
        return _reply(argv, "3.3")

    def dispatch(
        command: list[str],
        *,
        stdout: int | None = None,
        stderr: int | None = None,
        text: bool = True,
        encoding: str = "utf-8",
        errors: str = "backslashreplace",
    ) -> t.NoReturn:
        pytest.fail("requested process started below the minimum")

    monkeypatch.setattr(versions, "_run", probe)
    monkeypatch.setattr(subprocess, "Popen", dispatch)
    server = Server(tmux_bin="/test/tmux", socket_path="/private/socket")
    with pytest.raises(exc.VersionTooLow, match=r"3\.3"):
        if route == "raw-read":
            tmux_cmd("-S", "/private/socket", "list-sessions", tmux_bin="/test/tmux")
        elif route == "raw-write":
            tmux_cmd("set-option", "-g", "@probe", "changed", tmux_bin="/test/tmux")
        elif route == "raw-batch":
            tmux_cmd(
                "set-option",
                "-g",
                "@probe",
                "changed",
                ";",
                "list-sessions",
                tmux_bin="/test/tmux",
            )
        elif route == "kill":
            server.kill()
        elif route == "raise-if-dead":
            server.raise_if_dead()
        elif route in _READS:
            _READS[route](server)
        else:
            server.cmd("new-session", "-d")
    assert len(probes) == 1
    assert probes[0][-4:-1] == ["-N", "run-shell", "-C"]
    assert probes[0][-1].endswith("#{version}")


def test_version_check_fires_no_user_hooks(server: Server) -> None:
    """The version probe has no side effects a user's hooks can observe."""
    from libtmux.test.retry import retry_until

    server.new_session("versioned", window_command="sleep 300")
    version = server._get_version()
    has_command_error = True
    try:
        versions.require_version(version, "3.5")
    except exc.VersionTooLow:
        has_command_error = False
    server.cmd(
        "set-hook", "-g", "after-display-message", "set-option -ag @probe-after x"
    )
    if has_command_error:
        server.cmd("set-hook", "-g", "command-error", "set-option -ag @probe-error y")

    binary, selectors = server._version_endpoint()
    assert versions.live_version(binary, selectors) == version
    versions.prepare([binary, *selectors, "list-sessions"])
    server.cmd("list-sessions")

    # Hooks run in order, so a control firing after the probes proves that no
    # earlier probe left a mark: each sentinel holds exactly one letter.
    server.cmd("display-message", "-p", "control")
    if has_command_error:
        assert server.cmd("kill-session", "-t", "=missing").returncode != 0

    def settled() -> bool:
        after = server.cmd("show-option", "-gqv", "@probe-after").stdout
        error = server.cmd("show-option", "-gqv", "@probe-error").stdout
        return after == ["x"] and (error == ["y"] or not has_command_error)

    assert retry_until(settled, seconds=5, raises=False)
    assert server.cmd("show-option", "-gqv", "@probe-after").stdout == ["x"]
    if has_command_error:
        assert server.cmd("show-option", "-gqv", "@probe-error").stdout == ["y"]


def test_feature_flags_follow_the_daemon_not_the_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A newer client executable cannot select flags an older daemon rejects."""
    monkeypatch.setattr(versions, "_run", lambda argv: _reply(argv, "3.3a"))
    monkeypatch.setattr(
        "libtmux._internal.version._get_version",
        lambda *args, **kwargs: LooseVersion("9.9"),
    )
    server = Server(tmux_bin="/test/newer-client")
    assert server._has_gte_version("3.3a")
    assert not server._has_gte_version("3.4")
    assert not server._has_gte_version("3.7")


def test_support_surface(monkeypatch: pytest.MonkeyPatch) -> None:
    """Consumers reach the version check through libtmux._internal.support."""
    assert set(support.__all__) == {
        "MINIMUM",
        "VersionTooLow",
        "server_version",
        "check_fence",
        "is_at_least",
        "require_version",
    }
    monkeypatch.setattr(versions, "_run", lambda argv: _reply(argv, "3.3"))
    with pytest.raises(support.VersionTooLow, match=r"3\.3a"):
        support.server_version(Server(tmux_bin="/test/tmux"))
    monkeypatch.setattr(versions, "_run", lambda argv: _reply(argv, "3.8"))
    assert support.server_version(Server(tmux_bin="/test/tmux")) == "3.8"
    with pytest.raises(support.VersionTooLow, match="changed before dispatch"):
        support.check_fence("unknown command: private-marker\n", "private-marker")
    support.check_fence("unknown command: other\n", "private-marker")


def test_prefix_preserves_native_arguments(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep native argv and batch separators after the version fence."""
    monkeypatch.setattr(versions, "_run", lambda argv: _reply(argv, "3.3a"))
    original = [
        "/tmux",
        "-Lodd;socket",
        "set-option",
        "-g",
        "@value",
        "literal\\;",
        ";",
        "list-sessions",
    ]
    guarded, marker = versions.prepare(original)
    assert guarded[:3] == ["/tmux", "-L", "odd;socket"]
    assert guarded[-6:] == original[-6:]
    assert guarded[3:8] == ["-N", "if-shell", "-F", "#{==:#{version},3.3a}", ""]
    assert guarded[8] == marker


def test_changed_daemon_is_explicit() -> None:
    """The native false branch identifies refusal before requested commands."""
    with pytest.raises(exc.VersionTooLow, match="changed before dispatch"):
        versions.check_result("unknown command: private-marker\n", "private-marker")


@pytest.mark.parametrize("option", ["-L", "-S", "-f"])
def test_no_start_flag_distinguishes_option_values(
    monkeypatch: pytest.MonkeyPatch, option: str
) -> None:
    """A literal option value cannot disable daemon restart protection."""
    monkeypatch.setattr(versions, "_run", lambda argv: _reply(argv, "3.3a"))
    guarded, _ = versions.prepare(["/tmux", option, "-N", "new-session", "-d"])
    assert guarded[:4] == ["/tmux", option, "-N", "-N"]


def test_probe_error_is_not_a_cold_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    """Permission and protocol failures never authorize server creation."""
    calls: list[list[str]] = []

    def probe(argv: list[str]) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 1, "", "permission denied")

    monkeypatch.setattr(versions, "_run", probe)
    with pytest.raises(exc.LibTmuxException, match="permission denied"):
        versions.prepare(["/tmux", "new-session", "-d"])
    assert len(calls) == 1


@pytest.mark.parametrize(
    "floor_report", ["3.3a", "3.3a-master", "3.3a-dev", "next-3.3b"]
)
def test_format_version_uses_tmux_release_order(floor_report: str) -> None:
    """Patch letters qualify the core but keep the release's format tokens."""
    from libtmux.neo import get_output_format

    fields, _ = get_output_format("list-panes", "3.7d")
    assert "pane_floating_flag" in fields
    fields, _ = get_output_format("list-panes", floor_report)
    assert "pane_dead_signal" in fields
    assert "pane_floating_flag" not in fields


def test_native_prefix_refuses_a_changed_report(
    server: Server,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A native mismatch aborts every requested command in the same batch."""
    server.new_session("versioned")
    server._version_cache.clear()
    run = versions._run

    def changed(argv: list[str]) -> subprocess.CompletedProcess[str]:
        result = run(argv)
        if _is_probe(argv) and result.returncode == 1:
            return _reply(argv, "3.99")
        return result

    with monkeypatch.context() as scoped:
        scoped.setattr(versions, "_run", changed)
        with pytest.raises(exc.VersionTooLow, match="changed before dispatch"):
            server.cmd(
                "set-option",
                "-g",
                "@version-first",
                "changed",
                ";",
                "set-option",
                "-g",
                "@version-second",
                "changed",
            )
    assert server.cmd("show-option", "-gqv", "@version-first").stdout == []
    assert server.cmd("show-option", "-gqv", "@version-second").stdout == []


def _count_probes(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    probes: list[list[str]] = []
    run = versions._run

    def counted(argv: list[str]) -> subprocess.CompletedProcess[str]:
        if _is_probe(argv):
            probes.append(argv)
        return run(argv)

    monkeypatch.setattr(versions, "_run", counted)
    return probes


def test_checked_release_is_probed_once_per_endpoint(
    server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Later commands and flag decisions reuse the release the fence guards."""
    server.new_session("versioned", window_command="sleep 300")
    server._version_cache.clear()
    probes = _count_probes(monkeypatch)
    for _ in range(3):
        assert server.cmd("list-sessions").returncode == 0
    _ = server.sessions
    assert server._has_gte_version("3.3a")
    assert len(probes) == 1


def test_stale_cached_release_is_refused_and_forgotten(
    server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A daemon that no longer matches the cached release fails the fence."""
    server.new_session("versioned", window_command="sleep 300")
    server.cmd("list-sessions")
    binary, selectors = server._version_endpoint()
    server._version_cache.put(binary, selectors, "3.99")
    with pytest.raises(exc.VersionTooLow, match="changed before dispatch"):
        server.cmd("set-option", "-g", "@stale-effect", "ran")
    assert not server._version_cache
    probes = _count_probes(monkeypatch)
    assert server.cmd("show-option", "-gqv", "@stale-effect").stdout == []
    assert server.cmd("list-sessions").returncode == 0
    assert len(probes) == 1


def test_cached_release_survives_daemon_loss_without_a_stale_refusal(
    server: Server,
) -> None:
    """A vanished daemon is detected, and the next command checks again."""
    server.new_session("versioned", window_command="sleep 300")
    server.cmd("list-sessions")
    assert server._version_cache
    binary, selectors = server._version_endpoint()
    stop = subprocess.run(
        [binary, "-N", *selectors, "kill-server"], capture_output=True, check=False
    )
    assert stop.returncode == 0
    assert not server.is_alive()
    assert not server._version_cache
    created = server.new_session("returned", window_command="sleep 300")
    assert created.session_name == "returned"
    assert server.is_alive()


@pytest.mark.parametrize("command", ["new-session", "new", None])
def test_creation_after_a_cached_daemon_exits(
    server: Server, command: str | None
) -> None:
    """A completed shutdown must not require the caller to repeat creation."""
    server.new_session("first", window_command="sleep 300")
    server.cmd("list-sessions")
    assert server._version_cache
    binary, selectors = server._version_endpoint()
    subprocess.run([binary, *selectors, "kill-server"], check=True, timeout=5)
    assert retry_until(
        lambda: versions.daemon_gone(
            versions._run([binary, *selectors, "-N", "list-sessions"]).stderr
        ),
        seconds=3,
    )
    if command is None:
        assert server.new_session(window_command="sleep 300").session_id
    else:
        reply = server.cmd(command, "-d", "-s", "second", "sleep 300")
        assert reply.returncode == 0, reply.stderr
    assert len(server.sessions) == 1


def test_client_report_without_a_daemon(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Diagnostics work before startup and see a replaced executable immediately."""
    from libtmux import common

    binary = tmp_path / "tmux helper"
    for version in ("3.3", "3.3a", "next-3.9"):
        binary.write_text(
            f'#!/bin/sh\n[ "$*" = "-V" ] || exit 7\necho "tmux helper {version}"\n'
        )
        binary.chmod(0o700)
        monkeypatch.setenv("TMUX", f"{tmp_path}/missing,1,0")
        assert common.get_client_version(binary) == version


def test_client_path_uses_the_child_environment(tmp_path: pathlib.Path) -> None:
    """An explicit PATH selects the same client for diagnostics and dispatch."""
    binary = tmp_path / "tmux"
    binary.write_text("#!/bin/sh\necho 'tmux 9.9'\n")
    binary.chmod(0o700)
    result = tmux_cmd("-V", env={"PATH": str(tmp_path)})
    assert result.stdout == ["tmux 9.9"]
    assert result.cmd[0] == str(binary)


def test_named_socket_selection_obeys_timeout(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Selecting an invalid socket directory checks the client within timeout."""
    binary = tmp_path / "tmux"
    binary.write_text("#!/bin/sh\nexec sleep 1\n")
    binary.chmod(0o700)
    monkeypatch.setenv("TMUX_TMPDIR", str(tmp_path / "missing"))
    server = Server(socket_name="bounded", tmux_bin=binary, timeout=0.10)
    with pytest.raises(exc.TmuxCommandTimeout) as error:
        server.new_session("job")
    assert error.value.argv[-1] == "-V"


def test_named_socket_valid_tmpdir_skips_client_version_probe(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A valid TMUX_TMPDIR does not invoke ``-V`` before talking to a daemon."""
    root = tmp_path / "valid"
    root.mkdir()
    real_bin = shutil.which("tmux")
    assert real_bin is not None
    wrapper = tmp_path / "tmux-no-v"
    wrapper.write_text(
        f'#!/bin/sh\nif [ "$1" = "-V" ]; then exit 99; fi\nexec {real_bin} "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o700)
    monkeypatch.setenv("TMUX_TMPDIR", str(root))
    real_server = Server(socket_name="valid_env", config_file=os.devnull)
    real_server.new_session("seed")
    try:
        wrapped = Server(
            socket_name="valid_env",
            config_file=os.devnull,
            tmux_bin=str(wrapper),
        )
        created = wrapped.new_session("second")
        assert created.session_name == "second"
    finally:
        real_server.kill()


def test_control_mode_refuses_before_attaching(
    server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A control client must not fire hooks on a known unsupported server."""
    from libtmux._internal.control_mode import ControlMode

    session = server.new_session("control", window_command="sleep 300")
    server.cmd("set-hook", "-g", "client-attached", "set-option -g @attached yes")
    server.cmd("list-sessions")
    with monkeypatch.context() as scoped:
        scoped.setattr(versions, "_run", lambda argv: _reply(argv, "3.3"))
        with pytest.raises(exc.VersionTooLow), ControlMode(server, session):
            pytest.fail("control mode attached to an unsupported daemon")
    assert server.cmd("show-option", "-gqv", "@attached").stdout == []


def test_control_mode_checks_fence_marker_on_early_exit(
    server: Server,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A real ``tmux -C`` fence refusal raises VersionTooLow and clears caches."""
    from libtmux._internal.control_mode import ControlMode

    session = server.new_session("control_swap", window_command="sleep 300")
    server.cmd("list-sessions")
    session.cmd("list-sessions")
    assert bool(server._version_cache)
    assert bool(session.server._version_cache)

    real_live_version = versions.live_version
    swapped = False

    def swapping_live_version(
        binary: str,
        selectors: list[str],
        *,
        retry_disconnect: bool = False,
    ) -> str | None:
        nonlocal swapped
        if not swapped:
            swapped = True
            return "3.99"
        return real_live_version(binary, selectors, retry_disconnect=retry_disconnect)

    with monkeypatch.context() as scoped:
        scoped.setattr(versions, "live_version", swapping_live_version)
        with pytest.raises(exc.VersionTooLow), ControlMode(session.server, session):
            pytest.fail("control mode did not detect the fired fence marker")

    assert swapped
    assert not bool(session.server._version_cache)
    assert not bool(server._version_cache)


def test_failed_batch_does_not_replay_completed_commands(server: Server) -> None:
    """A target name can put a connection diagnostic in an ordinary error."""
    server.new_session("held", window_command="sleep 300")
    server.cmd("list-sessions")
    result = server.cmd(
        "set-option",
        "-ga",
        "@effect",
        "x",
        ";",
        "has-session",
        "-t",
        "=no server running",
    )
    assert result.returncode == 1
    assert "no server running" in result.stderr[0]
    assert server.cmd("show-option", "-gqv", "@effect").stdout == ["x"]


def test_kill_does_not_retry_a_vanished_daemon(
    server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second kill after a real disconnect could hit the replacement."""
    server.new_session("old", window_command="sleep 300")
    binary, selectors = server._version_endpoint()
    dispatch = tmux_cmd._dispatch
    attempts = 0

    def replace(
        client: tmux_cmd,
        argv: list[str],
        *,
        deadline: float | None,
        validated_timeout: float | None,
        env: t.Mapping[str, str] | None,
    ) -> tuple[bytes, bytes, int | None]:
        nonlocal attempts
        attempts += 1
        subprocess.run([binary, *selectors, "kill-server"], check=True, timeout=5)
        assert retry_until(
            lambda: versions.daemon_gone(
                versions._run([binary, *selectors, "-N", "list-sessions"]).stderr
            ),
            seconds=3,
        )
        result = dispatch(
            client,
            argv,
            deadline=deadline,
            validated_timeout=validated_timeout,
            env=env,
        )
        assert result[2] == 1
        subprocess.run(
            [binary, *selectors, "new-session", "-d", "-s", "replacement", "sleep 300"],
            check=True,
            timeout=5,
        )
        return result

    with monkeypatch.context() as scoped:
        scoped.setattr(tmux_cmd, "_dispatch", replace)
        server.kill()
    assert attempts == 1
    assert server.has_session_strict("replacement")


@pytest.mark.parametrize("persistent", [False, True])
def test_has_session_checks_a_disconnected_probe_once(
    server: Server, monkeypatch: pytest.MonkeyPatch, persistent: bool
) -> None:
    """The last session can exit while the next lookup probes the daemon."""
    run = versions._run
    probes = 0

    def disconnect(argv: list[str]) -> subprocess.CompletedProcess[str]:
        nonlocal probes
        if _is_probe(argv):
            probes += 1
            if persistent or probes == 1:
                return subprocess.CompletedProcess(
                    argv, 1, "", "server exited unexpectedly\n"
                )
        return run(argv)

    monkeypatch.setattr(versions, "_run", disconnect)
    if persistent:
        with pytest.raises(exc.LibTmuxException, match="server exited unexpectedly"):
            server.has_session("gone")
    else:
        assert not server.has_session("gone")
    assert probes == 2


@pytest.mark.parametrize("warm", [False, True])
@pytest.mark.parametrize("persistent", [False, True])
def test_startup_rechecks_a_disconnected_probe(
    monkeypatch: pytest.MonkeyPatch, server: Server, persistent: bool, warm: bool
) -> None:
    """A lost preflight may be checked once more before the first dispatch."""
    if warm:
        server._version_cache.put(*server._version_endpoint(), versions.MINIMUM)
    run = versions._run
    probes = 0

    def disconnect(argv: list[str]) -> subprocess.CompletedProcess[str]:
        nonlocal probes
        if _is_probe(argv):
            probes += 1
            if persistent or probes == 1:
                return subprocess.CompletedProcess(
                    argv, 1, "", "server exited unexpectedly\n"
                )
        return run(argv)

    args = (
        "start-server",
        ";",
        "set-option",
        "-s",
        "exit-empty",
        "off",
        ";",
        "set-option",
        "-ga",
        "@effect",
        "x",
    )
    with monkeypatch.context() as scoped:
        scoped.setattr(versions, "_run", disconnect)
        if persistent:
            with pytest.raises(
                exc.LibTmuxException, match="server exited unexpectedly"
            ):
                server.cmd(*args)
        else:
            assert server.cmd(*args).returncode == 0
    assert probes == 2
    assert server.cmd("show-option", "-gqv", "@effect").stdout == (
        [] if persistent else ["x"]
    )


def test_kill_limits_the_probe_to_the_command_deadline(
    hanging_tmux: tuple[str, pathlib.Path],
) -> None:
    """The initial liveness read belongs to the same timeout as kill-server."""
    executable, _ = hanging_tmux
    server = Server(tmux_bin=executable, socket_name="timeout", timeout=0.25)
    with pytest.raises(exc.TmuxCommandTimeout) as error:
        server.kill()
    assert error.value.argv[-1] == "kill-server"
    assert error.value.timeout == server.timeout
    assert not server._version_cache


def test_probe_uses_the_client_socket_directory(
    rejection_socket: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A named socket in the child's environment can have a different daemon."""
    env = dict(os.environ, TMUX_TMPDIR=str(rejection_socket.parent))
    binary = shutil.which("tmux")
    assert binary is not None
    args = [binary, "-L", "child", "-f", "/dev/null"]
    subprocess.run(
        [*args, "new-session", "-d", "-s", "child", "sleep 300"],
        env=env,
        check=True,
        timeout=5,
    )

    def absent(binary: str) -> t.NoReturn:
        pytest.fail("probe missed the daemon in the child socket directory")

    try:
        monkeypatch.setattr(versions, "_binary_version", absent)
        result = tmux_cmd("-L", "child", "list-sessions", "-F", "#S", env=env)
        assert result.stdout == ["child"]
    finally:
        subprocess.run([*args, "kill-server"], env=env, check=False, timeout=5)


def test_kill_reads_liveness_afresh(
    server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Server.kill() probes even with a cached release, then forgets it."""
    server.new_session("versioned", window_command="sleep 300")
    server.cmd("list-sessions")
    assert server._version_cache
    probes = _count_probes(monkeypatch)
    server.kill()
    assert len(probes) == 1
    assert not server._version_cache
    assert not server.is_alive()


def test_absent_cleanup_never_dispatches(monkeypatch: pytest.MonkeyPatch) -> None:
    """An absent endpoint stays untouched even when its binary is too old."""
    calls: list[list[str]] = []

    def absent(argv: list[str]) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(
            argv, 1, "", "no server running on /tmp/absent\n"
        )

    def dispatch(
        command: list[str],
        *,
        stdout: int | None = None,
        stderr: int | None = None,
        text: bool = True,
        encoding: str = "utf-8",
        errors: str = "backslashreplace",
    ) -> t.NoReturn:
        pytest.fail("absent cleanup dispatched a process")

    monkeypatch.setattr(versions, "_run", absent)
    monkeypatch.setattr(subprocess, "Popen", dispatch)
    Server(socket_name="absent", tmux_bin="/test/old-tmux").kill()
    assert len(calls) == 1
    assert _is_probe(calls[0])


def test_checked_daemon_disappearance_never_restarts(
    server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Losing a checked daemon cannot start the configured executable."""
    server.new_session("versioned", window_command="sleep 300")
    server._version_cache.clear()
    run = versions._run

    def disappear(argv: list[str]) -> subprocess.CompletedProcess[str]:
        result = run(argv)
        if _is_probe(argv) and result.returncode == 1:
            assert run([*argv[:-4], "kill-server"]).returncode == 0
        return result

    with monkeypatch.context() as scoped:
        scoped.setattr(versions, "_run", disappear)
        result = server.cmd(
            "new-session", "-d", "-s", "unexpected-restart", "sleep 300"
        )
    assert result.returncode != 0, "dispatch restarted the checked daemon"
    binary, selectors = server._version_endpoint()
    assert versions.live_version(binary, selectors) is None


@pytest.mark.parametrize("name", ["renamed-tmux", "tmux with spaces", "tmux\udcff"])
@pytest.mark.parametrize("named", [True, False])
def test_named_33a_executable_can_create(
    tmp_path: pathlib.Path, name: str, named: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The native 3.3a banner includes the configured executable basename."""
    binary = shutil.which("tmux")
    assert binary is not None
    report = subprocess.run(
        [binary, "-V"], capture_output=True, check=True, timeout=5
    ).stdout
    if report != b"tmux 3.3a\n":
        pytest.skip("requires native tmux 3.3a")
    renamed = tmp_path / name
    renamed.symlink_to(binary)
    monkeypatch.setenv("TMUX_TMPDIR", str(tmp_path))
    socket = tmp_path / "s"
    server = Server(
        tmux_bin=str(renamed),
        socket_path=None if named else str(socket),
        socket_name="custom" if named else None,
        config_file="/dev/null",
    )
    try:
        session = server.new_session(
            "named-executable", window_command="exec sleep 123"
        )
        assert session.session_id is not None
        assert server._get_version() == "3.3a"
    finally:
        subprocess.run(
            [binary, "-N", *server._socket_args(), "kill-server"],
            capture_output=True,
            check=False,
            timeout=5,
        )


@pytest.mark.parametrize(
    ("banner", "accepted"),
    [
        ("tmux 3.3a\n", True),
        ("custom tmux 3.3a\n", True),
        ("unrelated 3.3a\n", False),
        ("custom tmux-suffix 3.3a\n", False),
        ("custom tmux 3.3a extra\n", False),
        ("custom tmux 3.3\n", False),
    ],
)
def test_executable_report_uses_its_exact_name(
    monkeypatch: pytest.MonkeyPatch, banner: str, accepted: bool
) -> None:
    """An executable's native name cannot relax the complete release token."""
    monkeypatch.setattr(
        versions,
        "_run",
        lambda argv: subprocess.CompletedProcess(argv, 0, banner, ""),
    )
    if accepted:
        assert versions._binary_version("/test/custom tmux") == "3.3a"
    else:
        with pytest.raises(exc.VersionTooLow):
            versions._binary_version("/test/custom tmux")


def _native_binary(variable: str, expected: str) -> str:
    value = os.environ.get(variable)
    if value is None:
        pytest.skip(f"set {variable} to native tmux {expected}")
    report = subprocess.run([value, "-V"], capture_output=True, timeout=5, check=True)
    assert report.stdout == f"tmux {expected}\n".encode()
    return value


def _native(
    binary: str, socket: pathlib.Path, *argv: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [binary, "-N", "-S", str(socket), *argv],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )


@pytest.fixture
def rejection_socket() -> t.Iterator[pathlib.Path]:
    """Return a short private socket path for a real older daemon."""
    folder = tempfile.mkdtemp(prefix="lt-")
    try:
        yield pathlib.Path(folder) / "s"
    finally:
        shutil.rmtree(folder, ignore_errors=True)


REJECTED_RELEASES = [
    ("LIBTMUX_TEST_UNSUPPORTED_TMUX", "3.2a"),
    ("LIBTMUX_TEST_UNPATCHED_TMUX", "3.3"),
]


@pytest.mark.parametrize(("variable", "release"), REJECTED_RELEASES)
def test_native_older_daemon_refuses_every_route_without_effects(
    rejection_socket: pathlib.Path, variable: str, release: str
) -> None:
    """A supported client refuses a real 3.2a or 3.3 daemon."""
    supported = _native_binary("LIBTMUX_TEST_MINIMUM_TMUX", "3.3a")
    older = _native_binary(variable, release)
    started = subprocess.run(
        [
            older,
            "-f",
            "/dev/null",
            "-S",
            str(rejection_socket),
            "new-session",
            "-d",
            "-s",
            "kept",
            "exec sleep 120",
        ],
        capture_output=True,
        timeout=5,
        check=False,
    )
    assert started.returncode == 0, started.stderr
    server = Server(tmux_bin=supported, socket_path=str(rejection_socket))
    try:
        with pytest.raises(exc.VersionTooLow, match=r"3\.3a"):
            server.cmd("set-option", "-g", "@forbidden", "changed")
        with pytest.raises(exc.VersionTooLow):
            server.new_session("forbidden", window_command="exec sleep 120")
        with pytest.raises(exc.VersionTooLow):
            tmux_cmd(
                "-S",
                str(rejection_socket),
                "kill-server",
                tmux_bin=supported,
            )
        for read in _READS.values():
            with pytest.raises(exc.VersionTooLow, match=r"3\.3a"):
                read(server)
        assert (
            _native(
                older, rejection_socket, "show-options", "-gqv", "@forbidden"
            ).stdout
            == ""
        )
        names = _native(older, rejection_socket, "list-sessions", "-F", "#S")
        assert names.stdout.split() == ["kept"]
    finally:
        _native(older, rejection_socket, "kill-server")


@pytest.mark.parametrize(("variable", "release"), REJECTED_RELEASES)
def test_native_older_executable_does_not_start_an_endpoint(
    rejection_socket: pathlib.Path, variable: str, release: str
) -> None:
    """Cold creation validates the executable before new-session can run."""
    older = _native_binary(variable, release)
    server = Server(tmux_bin=older, socket_path=str(rejection_socket))
    with pytest.raises(exc.VersionTooLow):
        server.new_session("forbidden", window_command="exec sleep 120")
    assert not rejection_socket.exists()


def test_native_supported_daemon_passes(rejection_socket: pathlib.Path) -> None:
    """Control: the same client accepts and serves a real 3.3a daemon."""
    supported = _native_binary("LIBTMUX_TEST_MINIMUM_TMUX", "3.3a")
    server = Server(
        tmux_bin=supported, socket_path=str(rejection_socket), config_file="/dev/null"
    )
    try:
        session = server.new_session("supported", window_command="exec sleep 120")
        assert server._get_version() == "3.3a"
        assert [item.session_name for item in server.sessions] == ["supported"]
        assert session.session_id is not None
    finally:
        server.kill()


def test_server_pickles_and_copies_without_its_version_cache() -> None:
    """A copied or unpickled Server checks its daemon again."""
    server = Server(tmux_bin="/test/tmux", socket_name="copied")
    server._version_cache.put(*server._version_endpoint(), "3.8")
    clones: list[Server] = [copy.deepcopy(server), pickle.loads(pickle.dumps(server))]
    for clone in clones:
        assert clone.socket_name == "copied"
        assert not clone._version_cache
        binary, selectors = clone._version_endpoint()
        clone._version_cache.put(binary, selectors, "3.4")
        assert clone._version_cache.get(binary, selectors) == "3.4"
    assert server._version_cache.get(*server._version_endpoint()) == "3.8"


def test_native_server_version_reads_a_replaced_daemon(
    rejection_socket: pathlib.Path,
) -> None:
    """server_version reports the daemon now on the socket, not a cached one."""
    supported = _native_binary("LIBTMUX_TEST_MINIMUM_TMUX", "3.3a")
    older = _native_binary("LIBTMUX_TEST_UNSUPPORTED_TMUX", "3.2a")

    def start(binary: str) -> None:
        started = subprocess.run(
            [
                binary,
                *("-f", "/dev/null", "-S", str(rejection_socket)),
                *("new-session", "-d", "-s", "kept", "exec sleep 120"),
            ],
            capture_output=True,
            timeout=5,
            check=False,
        )
        assert started.returncode == 0, started.stderr

    start(supported)
    server = Server(tmux_bin=supported, socket_path=str(rejection_socket))
    try:
        assert support.server_version(server) == "3.3a"
        _native(supported, rejection_socket, "kill-server")
        assert retry_until(
            lambda: versions._absent_endpoint(
                _native(supported, rejection_socket, "list-sessions").stderr
            ),
            seconds=3,
        )
        start(older)
        with pytest.raises(exc.VersionTooLow, match=r"3\.3a"):
            support.server_version(server)
        assert not server._version_cache
    finally:
        _native(older, rejection_socket, "kill-server")
        _native(supported, rejection_socket, "kill-server")


def test_check_fence_forgets_the_checked_release() -> None:
    """A fired fence makes the server read its daemon's release afresh."""
    server = Server(tmux_bin="/test/tmux", socket_name="fenced")
    server._version_cache.put(*server._version_endpoint(), "3.8")
    support.check_fence("unknown command: other\n", "marker", server)
    assert server._version_cache
    with pytest.raises(support.VersionTooLow):
        support.check_fence("unknown command: marker\n", "marker", server)
    assert not server._version_cache


def test_server_exit_kill_on_exit_version_too_low_and_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``Server.__exit__`` preserves body errors and handles absent sockets."""
    # Absent socket exits quietly.
    absent = Server(socket_path="/private/missing", kill_on_exit=True)
    with absent:
        pass

    # Unsupported daemon raises VersionTooLow on clean exit.
    server = Server(
        socket_path="/private/old",
        tmux_bin="/test/tmux",
        kill_on_exit=True,
    )
    with monkeypatch.context() as scoped:
        scoped.setattr(versions, "_run", lambda argv: _reply(argv, "3.2a"))
        with pytest.raises(exc.VersionTooLow), server:
            pass

        # Body exception survives with cleanup error attached as a note.
        body = RuntimeError("work failed")
        with pytest.raises(RuntimeError, match="work failed") as caught, server:
            raise body
        assert caught.value is body
        assert any("cleanup failed" in note for note in body.__notes__)


def test_reads_absent_socket_older_binary_and_no_error_logs(
    tmp_path: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Unsupported older binaries on absent sockets stay quiet on ERROR logs."""
    import logging

    sock = "/private/nope"
    binary = tmp_path / "tmux-old"
    binary.write_text(
        f'#!/bin/sh\nif [ "$1" = "-V" ]; then echo "tmux 3.2a"; exit 0; fi\n'
        f'echo "no server running on {sock}" >&2\nexit 1\n',
        encoding="utf-8",
    )
    binary.chmod(0o700)
    server = Server(socket_path=sock, tmux_bin=str(binary))
    with caplog.at_level(logging.ERROR, logger="libtmux.server"):
        for read in _READS.values():
            with pytest.raises(exc.VersionTooLow):
                read(server)
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []


def test_sessions_and_clients_version_too_low_emit_no_error_log(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``VersionTooLow`` propagates without emitting an ``ERROR`` log record."""
    import logging

    server = Server(socket_path="/private/old-sock", tmux_bin="/test/tmux")
    monkeypatch.setattr(versions, "_run", lambda argv: _reply(argv, "3.2a"))
    with caplog.at_level(logging.ERROR, logger="libtmux.server"):
        for read in _READS.values():
            with pytest.raises(exc.VersionTooLow):
                read(server)
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []


def test_absent_endpoint_ignores_session_name_text(tmp_path: pathlib.Path) -> None:
    """A missing-target error containing 'no server running' does not retry."""
    sock = tmp_path / "s"
    binary = shutil.which("tmux")
    assert binary is not None
    started = subprocess.run(
        [
            binary,
            "-S",
            str(sock),
            "-f",
            "/dev/null",
            "new-session",
            "-d",
            "-s",
            "held",
            "exec sleep 30",
        ],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert started.returncode == 0, started.stderr
    try:
        server = Server(socket_path=str(sock), config_file="/dev/null", tmux_bin=binary)
        server.cmd("list-sessions")
        result = server.cmd(
            "set-option",
            "-ga",
            "@effect",
            "x",
            ";",
            "has-session",
            "-t",
            "=no server running",
        )
        assert result.returncode == 1
        assert result.stderr == ["can't find session: no server running"]
        shown = _native(binary, sock, "show-option", "-gqv", "@effect")
        assert shown.stdout.strip() == "x"
    finally:
        _native(binary, sock, "kill-server")
