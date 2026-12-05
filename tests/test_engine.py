"""Tests for the libtmux.engine raw-byte transport seam."""

from __future__ import annotations

import dataclasses
import os
import pathlib
import shlex
import shutil
import subprocess
import sys
import typing as t
import uuid
import warnings

import pytest

from libtmux import exc
from libtmux._internal.instrumentation import CountingSink, instrument
from libtmux._internal.invocation import (
    MAX_PACKED_ARGV_BYTES,
    MAX_PACKED_ARGV_COUNT,
    flatten_commands,
)
from libtmux._internal.protocols import SupportsTmuxVersion
from libtmux.common import has_gte_version, tmux_cmd
from libtmux.engine import (
    ControlModeEngine,
    DaemonGuard,
    ExecEngine,
    SubprocessEngine,
    TmuxEngine,
    TmuxRequest,
    TmuxResult,
)
from libtmux.neo import get_output_format
from libtmux.server import Server
from libtmux.test import FakeEngine, RecordingEngine

if t.TYPE_CHECKING:
    from collections.abc import Sequence

    from libtmux.session import Session


def test_engine_public_surface_and_zero_eager_imports() -> None:
    """libtmux.engine exports its exact surface and import libtmux stays lean."""
    import libtmux
    import libtmux.engine as engine_mod

    expected = {
        "AsyncTmuxEngine",
        "Continue",
        "ControlClient",
        "ControlEvent",
        "ControlFrame",
        "ControlModeEngine",
        "ControlModeParser",
        "ControlNotification",
        "DaemonGuard",
        "ExecEngine",
        "Exit",
        "LayoutChange",
        "PaneOutput",
        "Pause",
        "SubprocessEngine",
        "SubscriptionChanged",
        "TmuxEngine",
        "TmuxRequest",
        "TmuxResult",
        "unescape_control_output",
    }
    assert set(engine_mod.__all__) == expected

    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys, libtmux; "
                "assert 'asyncio' not in sys.modules; "
                "assert 'libtmux.test' not in sys.modules"
            ),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    assert probe.returncode == 0
    assert hasattr(libtmux, "Server")


def test_fake_engine_drives_server_without_tmux_on_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FakeEngine satisfies TmuxEngine and drives Server with PATH empty.

    Uses FakeEngine directly to prove offline tests require no installed tmux
    binary.
    """
    monkeypatch.setenv("PATH", "")
    fields, _ = get_output_format("list-sessions", "3.2a")
    row = [""] * len(fields)
    row[fields.index("session_id")] = "$1"
    row[fields.index("session_name")] = "offline"
    line = "\u241e".join(row) + "\u241e\n"

    fake = FakeEngine()
    fake.enqueue(stdout=b"hello\n")
    fake.enqueue(stdout=line.encode("utf-8"))

    srv = Server(socket_name="offline_sock", engine=fake)
    assert isinstance(fake, TmuxEngine)
    assert srv.cmd("display-message", "-p", "hello").stdout == ["hello"]

    sessions = srv.sessions
    assert len(sessions) == 1
    assert sessions[0].session_id == "$1"
    assert sessions[0].session_name == "offline"
    assert len(fake.requests) == 2


def test_recording_and_instrumented_engines_delegate_batch() -> None:
    """Wrappers forward execute_batch to inner.execute_batch instead of looping.

    Uses an in-memory batch-tracking double to assert exact call counts on
    execute versus execute_batch.
    """

    class BatchDouble:
        endpoint = None

        def __init__(self) -> None:
            self.single_calls = 0
            self.batch_calls = 0

        def execute(self, request: TmuxRequest) -> TmuxResult:
            self.single_calls += 1
            return TmuxResult(argv=request.commands[0], stdout=b"single\n")

        def execute_batch(
            self,
            requests: Sequence[TmuxRequest],
        ) -> list[TmuxResult]:
            self.batch_calls += 1
            return [
                TmuxResult(argv=req.commands[0], stdout=b"batched\n")
                for req in requests
            ]

    inner = BatchDouble()
    sink = CountingSink()
    recorded = RecordingEngine(inner)
    wrapped = instrument(recorded, sink)

    reqs = [
        TmuxRequest.from_args("display-message", "-p", "1"),
        TmuxRequest(
            commands=(
                ("set-option", "-g", "@k", "v"),
                ("show-options", "-g", "@k"),
            ),
        ),
    ]
    results = wrapped.execute_batch(reqs)

    assert [r.stdout for r in results] == [b"batched\n", b"batched\n"]
    assert inner.batch_calls == 1
    assert inner.single_calls == 0
    assert len(recorded.batches) == 1
    assert sink.requests == 2
    assert sink.tmux_commands == 3
    assert sink.inlined == 1


def test_invocation_enforces_imsg_byte_and_argv_limits() -> None:
    """flatten_commands rejects oversized payloads and argument vectors early."""
    near_limit = "x" * (MAX_PACKED_ARGV_BYTES - len("set-option") - 4)
    ok_tokens = flatten_commands((("set-option", near_limit),))
    assert ok_tokens[0] == "set-option"

    with pytest.raises(exc.TmuxCommandTooLong, match="command too long"):
        flatten_commands((("set-option", "x" * MAX_PACKED_ARGV_BYTES),))

    many_args = tuple(str(i) for i in range(MAX_PACKED_ARGV_COUNT + 1))
    with pytest.raises(exc.TmuxCommandTooLong, match="command too long"):
        flatten_commands((many_args,))


@pytest.mark.parametrize(
    ("tail", "lines"),
    [
        (("first;", "display-message", "-p", "second"), b"first\nsecond\n"),
        (("first", ";"), b"first\n"),
        ((r"first\;",), b"first;\n"),
    ],
    ids=["attached-separator", "final-separator", "escaped-literal"],
)
def test_native_command_entry_points_preserve_argv(
    session: Session,
    tail: tuple[str, ...],
    lines: bytes,
) -> None:
    """Let native tmux parse terminators and pre-escaped literals."""
    srv = session.server
    connection = srv.connection
    argv = ("display-message", "-p", *tail)
    caps = srv.capabilities()
    guard = DaemonGuard(pid=caps.pid, start_time=caps.start_time)
    for result in (
        srv.cmd(*argv),
        tmux_cmd(*connection.args, *argv, tmux_bin=connection.tmux_bin),
        srv.cmd(*argv, daemon_guard=guard),
    ):
        assert result.returncode == 0, result.stderr
        assert result.raw_stdout == lines
        assert tuple(result.cmd[-len(argv) :]) == argv


def test_native_request_keeps_packed_argv_and_command_inspection() -> None:
    """Record attached and standalone separators without conflating argv."""
    attached = ("display-message", "-p", "first;", "display-message", "-p", "second")
    standalone = (
        "display-message",
        "-p",
        "first",
        ";",
        "display-message",
        "-p",
        "second",
    )
    first = TmuxRequest.from_args(*attached)
    second = TmuxRequest.from_args(*standalone)
    assert (
        first.commands
        == second.commands
        == (
            ("display-message", "-p", "first"),
            ("display-message", "-p", "second"),
        )
    )
    assert first != second
    assert dataclasses.replace(first, timeout=1).command_args == attached
    assert dataclasses.replace(first, commands=(("list-sessions",),)).command_args == (
        "list-sessions",
    )

    fake = FakeEngine()
    sink = CountingSink()
    recorded = RecordingEngine(fake)
    wrapped = instrument(recorded, sink)
    for request, original in ((first, attached), (second, standalone)):
        assert wrapped.command_line(request)[1:] == original
        assert wrapped.execute(request).argv[1:] == original
        assert request.command_args == original
    assert recorded.requests == [first, second]
    assert sink.tmux_commands == 4


def test_native_request_checks_actual_packed_size_before_launch() -> None:
    """Measure the original bytes, including a native terminal separator."""
    available = MAX_PACKED_ARGV_BYTES - len("display-message") - len("-p") - 3
    at_limit = ("display-message", "-p", "x" * (available - 1) + ";")
    engine = ExecEngine(("wrapper",))
    assert engine.command_line(TmuxRequest.from_args(*at_limit)) == (
        "wrapper",
        "tmux",
        *at_limit,
    )
    over_limit = (*at_limit[:-1], at_limit[-1] + "x")
    with pytest.raises(exc.TmuxCommandTooLong):
        engine.execute(TmuxRequest.from_args(*over_limit))


def test_trailing_semicolon_token_stays_data_against_live_tmux(
    session: Session,
) -> None:
    """Data arguments ending in ';' are escaped so tmux never splits commands."""
    srv = session.server
    srv.cmd("set-option", "-g", "@semi_check", r"alpha\;")
    assert srv.cmd("show-options", "-g", "-v", "@semi_check").stdout == ["alpha;"]

    engine = SubprocessEngine.for_server(srv)
    grouped = TmuxRequest(
        commands=(
            ("set-option", "-g", "@semi_group", "beta;"),
            ("show-options", "-g", "-v", "@semi_group"),
        ),
    )
    res = engine.execute(grouped)
    assert res.returncode == 0
    assert res.stdout == b"beta;\n"


@pytest.mark.parametrize("literal", [";", "copy;", r"copy\;", r"copy\\;"])
def test_structured_request_keeps_literal_backslashes(
    session: Session,
    literal: str,
) -> None:
    """Pack one separator escape without consuming literal backslashes."""
    request = TmuxRequest(commands=(("display-message", "-p", literal),))
    engine = SubprocessEngine.for_server(session.server)
    result = engine.execute(request)
    assert result.returncode == 0, result.stderr
    assert result.stdout == literal.encode("utf-8") + b"\n"


@pytest.mark.skipif(
    not has_gte_version("3.7"),
    reason="ControlModeEngine requires tmux >= 3.7",
)
def test_control_mode_routes_unproven_native_argv_without_rewriting(
    session: Session,
) -> None:
    """Pipeline known display requests around an alias and literal escapes."""
    srv = session.server
    alias = srv.cmd(
        "set-option", "-s", "command-alias[90]", "review-display=display-message -p"
    )
    assert alias.returncode == 0, alias.stderr
    argvs = [
        ("display-message", "-p", "first"),
        ("review-display", "alias output"),
        ("display-mess", "-p", "abbreviation output"),
        ("display-message", "-p", r"literal\;"),
        ("display-message", "-p", "last"),
    ]
    with ControlModeEngine.for_server(srv) as engine:
        routed = Server(engine=engine)
        result = routed.cmd(*argvs[3])
        assert result.raw_stdout == b"literal;\n"
        assert result.process.returncode == 0
        batch = engine.execute_batch([TmuxRequest.from_args(*argv) for argv in argvs])

    assert [result.returncode for result in batch] == [0, 0, 0, 0, 0]
    assert [result.stdout for result in batch] == [
        b"first\n",
        b"alias output\n",
        b"abbreviation output\n",
        b"literal;\n",
        b"last\n",
    ]
    assert [result._process is None for result in batch] == [
        True,
        False,
        False,
        False,
        True,
    ]
    assert [
        result.argv[-len(argv) :] for result, argv in zip(batch, argvs, strict=True)
    ] == argvs


def test_raw_bytes_stdin_and_stdout_64kib_round_trip(session: Session) -> None:
    """Non-UTF-8 and NUL-free binary payloads survive stdin/stdout unmodified."""
    srv = session.server
    # Include invalid UTF-8 sequences (0x80..0xff) and trailing newlines;
    # exclude 0x00 only if load-buffer handles all bytes (tmux buffers store
    # arbitrary byte lengths including NUL).
    payload = (bytes(range(256)) * 256) + b"\n\n"
    assert len(payload) == 65_538

    load_proc = srv.cmd("load-buffer", "-b", "raw_64k", "-", stdin=payload)
    assert load_proc.returncode == 0

    save_proc = srv.cmd("save-buffer", "-b", "raw_64k", "-")
    assert save_proc.returncode == 0
    assert save_proc.raw_stdout == payload


def test_subprocess_engine_timeout_reaps_blocking_wait_for(
    session: Session,
) -> None:
    """TmuxCommandTimeout kills and reaps a blocked client process."""
    engine = SubprocessEngine.for_server(session.server)
    channel = f"timeout-{uuid.uuid4().hex[:8]}"

    with pytest.raises(exc.TmuxCommandTimeout):
        engine.execute(TmuxRequest.from_args("wait-for", channel, timeout=0.15))


def test_spawn_client_supports_concurrent_wait_for_signaling(
    session: Session,
) -> None:
    """spawn_client holds a blocking wait-for client open until signaled."""
    import time

    engine = SubprocessEngine.for_server(session.server)
    channel = f"signal-{uuid.uuid4().hex[:8]}"

    waiter = engine.spawn_client(TmuxRequest.from_args("wait-for", channel))
    try:
        for _ in range(50):
            session.server.cmd("wait-for", "-S", channel)
            if waiter.poll() is not None:
                break
            time.sleep(0.02)
        res = waiter.wait(timeout=2.0)
        assert res.returncode == 0
    finally:
        waiter.kill()


def test_daemon_guard_fences_stale_server_generation(
    tmp_path: pathlib.Path,
) -> None:
    """DaemonGuard executes on matching generation and aborts on a restarted daemon."""
    sock = tmp_path / "guard.sock"
    srv = Server(socket_path=str(sock), config_file=os.devnull)
    try:
        srv.new_session(session_name="gen1")
        caps1 = srv.capabilities()
        guard1 = DaemonGuard(pid=caps1.pid, start_time=caps1.start_time)

        ok = srv.cmd(
            "set-option",
            "-g",
            "@gen_marker",
            "v1",
            daemon_guard=guard1,
        )
        assert ok.returncode == 0
        assert srv.cmd("show-options", "-g", "-v", "@gen_marker").stdout == ["v1"]

        srv.kill(wait=True)
        srv.new_session(session_name="gen2")
        caps2 = srv.capabilities(refresh=True)
        assert caps2.pid != caps1.pid or caps2.start_time != caps1.start_time

        with pytest.raises(exc.TmuxServerRestarted):
            srv.cmd(
                "set-option",
                "-g",
                "@gen_marker",
                "stale_write",
                daemon_guard=guard1,
            )

        assert srv._cached_capabilities is None
        check = srv.cmd("show-options", "-g", "-q", "-v", "@gen_marker")
        assert check.stdout == []
    finally:
        if srv.is_alive():
            srv.kill(wait=True)


def test_exec_engine_wraps_prefix_and_scopes_server_equality(
    session: Session,
    tmp_path: pathlib.Path,
) -> None:
    """ExecEngine covers docker, ssh, kubectl, and sandbox wrappers end to end."""
    sock_name = session.server.socket_name
    assert sock_name is not None

    exec_engine = ExecEngine(("/usr/bin/env", "LIBTMUX_EXEC_WRAP=1"))
    wrapped_srv = Server(socket_name=sock_name, engine=exec_engine)
    out = wrapped_srv.cmd("display-message", "-p", "via-exec")
    assert out.stdout == ["via-exec"]
    assert out.cmd[:2] == ["/usr/bin/env", "LIBTMUX_EXEC_WRAP=1"]

    srv_a = Server(socket_name="shared", engine=ExecEngine(("env", "HOST=a")))
    srv_b = Server(socket_name="shared", engine=ExecEngine(("env", "HOST=b")))
    assert srv_a != srv_b

    # Shim docker, ssh (space-joining remote shell), and sandbox wrappers.
    bin_dir = tmp_path / "shims"
    bin_dir.mkdir()
    real_tmux = shutil.which("tmux")
    assert real_tmux is not None
    log_file = tmp_path / "shim_calls.txt"

    docker_shim = bin_dir / "docker"
    docker_shim.write_text(
        f"#!/bin/sh\n"
        f"# args: exec -i [-u user] container cmd...\n"
        f'printf "docker:%s\\n" "$*" >> {shlex.quote(str(log_file))}\n'
        f"shift 2\n"
        f'if [ "$1" = "-u" ]; then shift 2; fi\n'
        f"shift 1\n"
        f'if [ "$1" = "tmux" ]; then shift 1; exec {shlex.quote(real_tmux)} "$@"; fi\n'
        f'exec "$@"\n',
        encoding="utf-8",
    )
    docker_shim.chmod(0o755)

    ssh_shim = bin_dir / "ssh"
    ssh_shim.write_text(
        f"#!/bin/sh\n"
        f'printf "ssh:%s\\n" "$*" >> {shlex.quote(str(log_file))}\n'
        f"while [ $# -gt 0 ]; do\n"
        f'  case "$1" in -p) shift 2 ;; *) host="$1"; shift; break ;; esac\n'
        f"done\n"
        f'remote_cmd="$*"\n'
        f"PATH={shlex.quote(str(pathlib.Path(real_tmux).parent))}:$PATH "
        f'/bin/sh -c "$remote_cmd"\n',
        encoding="utf-8",
    )
    ssh_shim.chmod(0o755)

    sandbox_shim = bin_dir / "sandbox-exec"
    sandbox_shim.write_text(
        f"#!/bin/sh\n"
        f'printf "sandbox:%s\\n" "$*" >> {shlex.quote(str(log_file))}\n'
        f'while [ $# -gt 0 ] && [ "$1" != "--" ]; do shift; done\n'
        f'[ "$1" = "--" ] && shift\n'
        f'if [ "$1" = "tmux" ]; then shift 1; '
        f'TERM=xterm-256color exec {shlex.quote(real_tmux)} "$@"; fi\n'
        f'exec "$@"\n',
        encoding="utf-8",
    )
    sandbox_shim.chmod(0o755)

    # Point prefix[0] directly at the shims so host PATH never interferes.
    docker_eng = ExecEngine(
        (str(docker_shim), "exec", "-i", "-u", "ci", "worker"),
        endpoint=ExecEngine.docker("worker", user="ci").endpoint,
    )
    ssh_quoted = ExecEngine(
        (str(ssh_shim), "-p", "2222", "ci@host"),
        shell=True,
        endpoint=ExecEngine.ssh("ci@host", options=("-p", "2222")).endpoint,
    )
    ssh_unquoted = ExecEngine(
        (str(ssh_shim), "ci@host"),
        shell=False,
    )
    sandbox_eng = ExecEngine.sandbox((str(sandbox_shim), "--ro-bind", "/", "/", "--"))

    assert ExecEngine.kubectl("web-0", namespace="prod", container="app").prefix == (
        "kubectl",
        "exec",
        "-i",
        "-n",
        "prod",
        "-c",
        "app",
        "web-0",
        "--",
    )

    awkward = ("a b", "it's", 'say "hi"', "$HOME", "semi;colon", "back\\slash")
    for label, eng in (
        ("docker", docker_eng),
        ("ssh", ssh_quoted),
        ("sandbox", sandbox_eng),
    ):
        remote_srv = Server(socket_name=sock_name, engine=eng)
        assert isinstance(remote_srv.engine, SupportsTmuxVersion)
        assert remote_srv.engine.tmux_version() is not None
        for idx, val in enumerate(awkward):
            key = f"EXEC_{label.upper()}_{idx}"
            set_res = remote_srv.engine.execute(
                TmuxRequest(commands=(("set-buffer", "-b", key, "--", val),))
            )
            assert set_res.returncode == 0
            stored = session.server.cmd("save-buffer", "-b", key, "-").raw_stdout
            assert stored.decode("utf-8") == val

        # Binary stdin round-trip through transport.
        payload = bytes(range(256))
        res = remote_srv.engine.execute(
            TmuxRequest.from_args(
                "load-buffer",
                "-b",
                f"buf_{label}",
                "-",
                stdin=payload,
            )
        )
        assert res.returncode == 0
        saved = remote_srv.engine.execute(
            TmuxRequest.from_args("save-buffer", "-b", f"buf_{label}", "-")
        )
        assert saved.stdout == payload

    # Without shell=True, space-joining ssh corrupts awkward values.
    unquoted_srv = Server(socket_name=sock_name, engine=ssh_unquoted)
    mismatches = 0
    for idx, val in enumerate(awkward):
        key = f"EXEC_UNQUOTED_{idx}"
        set_res = unquoted_srv.engine.execute(
            TmuxRequest(commands=(("set-buffer", "-b", key, "--", val),))
        )
        saved_unquoted = session.server.cmd("save-buffer", "-b", key, "-")
        if (
            set_res.returncode != 0
            or saved_unquoted.returncode != 0
            or saved_unquoted.raw_stdout.decode("utf-8", errors="replace") != val
        ):
            mismatches += 1
    assert mismatches > 0

    # Reject empty or option-injecting leading-dash targets on transport helpers.
    for bad in ("", "   ", "-oProxyCommand=evil"):
        with pytest.raises(ValueError, match="ExecEngine"):
            ExecEngine.ssh(bad)
        with pytest.raises(ValueError, match="ExecEngine"):
            ExecEngine.docker(bad)
        with pytest.raises(ValueError, match="ExecEngine"):
            ExecEngine.kubectl(bad)

    # spawn_client streams >64 KiB stdin without pipe deadlock.
    large_payload = b"L" * 131_072
    with SubprocessEngine.for_server(session.server).spawn_client(
        TmuxRequest.from_args(
            "load-buffer", "-b", "large_spawn", "-", stdin=large_payload
        )
    ) as spawned:
        assert spawned.wait(timeout=5.0).returncode == 0
    assert (
        session.server.cmd("save-buffer", "-b", "large_spawn", "-").raw_stdout
        == large_payload
    )


def test_server_engine_configuration_mismatch_and_adoption(
    session: Session,
) -> None:
    """Unbound engines adopt Server socket flags; conflicting engines raise."""
    sock_name = session.server.socket_name
    assert sock_name is not None

    adopted_srv = Server(socket_name=sock_name, engine=SubprocessEngine())
    assert adopted_srv.is_alive()

    conflicting = SubprocessEngine.of(server_args=("-L", f"{sock_name}_other"))
    with pytest.raises(exc.EngineConfigurationMismatch):
        Server(socket_name=sock_name, engine=conflicting)


def test_server_equality_uses_the_injected_socket(session: Session) -> None:
    """Engine-declared sockets participate in Server equality."""
    address = session.server.cmd("display-message", "-p", "#{socket_path}").stdout[0]
    direct = Server(socket_path=pathlib.Path(address))
    engine = SubprocessEngine.of(server_args=("-S", address))
    injected = Server(engine=engine)
    grouped = Server(
        engine=SubprocessEngine.of(server_args=(f"-S{address}", "-f", os.devnull))
    )
    elsewhere = Server(
        engine=SubprocessEngine.of(server_args=("-S", f"{address}-other"))
    )

    assert injected.cmd("display-message", "-p", "#{socket_path}").stdout == [address]
    assert injected.connection.args == ()
    assert injected.engine is engine
    assert injected != elsewhere
    assert direct == injected == grouped


@pytest.mark.parametrize("selector", ["injected", "request", "positional", "label"])
def test_server_preflights_the_selected_socket(
    selector: str,
    session: Session,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reach the requested daemon even if the unused socket would be too long."""
    address = session.server.cmd("display-message", "-p", "#{socket_path}").stdout[0]
    root = tmp_path / ("d" * 120)
    root.mkdir()
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setenv("TMUX_TMPDIR", str(root))
    command = ("display-message", "-p", "#{socket_path}")
    if selector == "injected":
        server = Server(engine=SubprocessEngine.of(server_args=("-S", address)))
        result = server.cmd(*command)
        assert server.sessions.get(session_id=session.session_id) is not None
    elif selector == "request":
        result = Server().cmd(*command, client_args=("-S", address, "-L", "x" * 120))
    elif selector == "positional":
        result = Server().cmd("-S", address, *command)
    else:
        socket = pathlib.Path(address)
        result = Server(socket_name="x" * 120).cmd(
            *command,
            client_args=("-L", socket.name),
            env={"TMUX_TMPDIR": str(socket.parent.parent)},
            inherit_env=False,
        )
    assert result.returncode == 0, result.stderr
    assert result.stdout == [address]


def test_server_preflights_the_last_explicit_socket(
    session: Session, tmp_path: pathlib.Path
) -> None:
    """A later explicit socket overrides the shorter socket on the engine."""
    address = session.server.cmd("display-message", "-p", "#{socket_path}").stdout[0]
    engine = SubprocessEngine.of(server_args=("-S", address))
    direct = Server(engine=engine)
    oversized = str(tmp_path / ("d" * 120) / "sock")
    with pytest.raises(exc.SocketPathTooLong) as error:
        direct.cmd("list-sessions", client_args=("-S", oversized))
    assert str(error.value.socket_path) == oversized
    assert engine.execute(TmuxRequest.from_args("list-sessions")).returncode == 0
    invalid = TmuxRequest.from_args("-S", oversized, "list-sessions")
    assert engine.execute(invalid).returncode != 0
    simulated = Server(socket_name="d" * 120, engine=FakeEngine(stdout=b"memory\n"))
    assert simulated.cmd("list-sessions").stdout == ["memory"]


@pytest.mark.skipif(
    not has_gte_version("3.7"),
    reason="ControlModeEngine requires tmux >= 3.7",
)
@pytest.mark.parametrize("wrap", [False, True], ids=["direct", "recorded"])
def test_control_engine_server_attachment_has_caller_owner(
    session: Session, wrap: bool
) -> None:
    """The caller's control context owns the native attachment."""
    address = session.server.cmd("display-message", "-p", "#{socket_path}").stdout[0]
    direct = Server(socket_path=address)
    clients = ("list-clients", "-F", "#{client_control_mode}")
    assert direct.cmd(*clients).stdout == []
    with (
        ControlModeEngine() as unbound,
        pytest.raises(
            exc.EngineConfigurationMismatch, match=r"ControlModeEngine\.for_server"
        ),
    ):
        Server(
            socket_path=address,
            engine=RecordingEngine(unbound) if wrap else unbound,
        )
    assert direct.cmd(*clients).stdout == []

    with ControlModeEngine.for_server(direct) as owned:
        engine = RecordingEngine(owned) if wrap else owned
        routed = Server(socket_path=address, engine=engine)
        assert routed.engine is engine
        assert routed.cmd("set-option", "-g", "@ownership", "present").returncode == 0
        assert direct.cmd(*clients).stdout == ["1"]
    assert direct.cmd(*clients).stdout == []


@pytest.mark.skipif(
    not has_gte_version("3.7"),
    reason="ControlModeEngine requires tmux >= 3.7",
)
def test_control_factory_uses_the_server_engines_socket(session: Session) -> None:
    """Bind control mode to a socket declared only by the injected local client."""
    display = ("display-message", "-p", "#{socket_path}")
    address = session.server.cmd(*display).stdout[0]
    subprocess_engine = SubprocessEngine.of(server_args=("-S", address))
    upstream = Server(engine=subprocess_engine)
    clients = ("list-clients", "-F", "#{client_control_mode}")
    assert upstream.cmd(*clients).stdout == []
    with ControlModeEngine.for_server(upstream) as control:
        assert control.connection.args == ("-S", address)
        routed = Server(engine=control)
        assert routed.cmd(*display).stdout == [address]
        assert upstream.cmd(*clients).stdout == ["1"]
    assert upstream.cmd(*clients).stdout == []


def test_async_engine_mismatch_closes_coroutine_without_warning() -> None:
    """Passing an async engine to synchronous Server raises cleanly with zero warnings.

    Uses a minimal async double to exercise the synchronous mismatch guard.
    """

    class AsyncDouble:
        endpoint = None

        async def execute(self, request: TmuxRequest) -> TmuxResult:
            return TmuxResult(argv=request.commands[0])

    mismatched: list[object] = [AsyncDouble()]
    srv = Server(
        socket_name="async_guard",
        engine=t.cast("TmuxEngine", mismatched[0]),
    )
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        with pytest.raises(exc.AsyncEngineMismatch):
            srv.cmd("list-sessions")
        with pytest.raises(exc.AsyncEngineMismatch):
            _ = srv.sessions

    runtime_warnings = [w for w in caught if issubclass(w.category, RuntimeWarning)]
    assert runtime_warnings == []


@pytest.mark.skipif(
    not has_gte_version("3.7"),
    reason="ControlModeEngine requires tmux >= 3.7",
)
def test_control_mode_engine_ignores_hook_blocks_and_literal_guards(
    session: Session,
) -> None:
    """ControlModeEngine filters flags==0 hook frames and nested %begin text."""
    srv = session.server
    srv.cmd(
        "set-hook",
        "-g",
        "after-set-option",
        "display-message -p hook-fired-noise",
    )
    try:
        with ControlModeEngine.for_server(srv) as ctl_engine:
            literal = ctl_engine.execute(
                TmuxRequest.from_args("display-message", "-p", "-l", "%begin 1 2 1"),
            )
            assert literal.stdout == b"%begin 1 2 1\n"

            batch = ctl_engine.execute_batch(
                [
                    TmuxRequest.from_args("set-option", "-g", "@ctl_k", "42"),
                    TmuxRequest.from_args(
                        "show-options",
                        "-g",
                        "-v",
                        "@ctl_k",
                    ),
                    TmuxRequest.from_args("display-message", "-p", "tail-ok"),
                ]
            )
            assert batch[0].returncode == 0
            assert batch[1].stdout == b"42\n"
            assert batch[2].stdout == b"tail-ok\n"
    finally:
        srv.cmd("set-hook", "-gu", "after-set-option")


def test_control_mode_engine_timeout_does_not_replay_on_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ControlModeEngine propagates TmuxCommandTimeout instead of replaying."""
    ctl_engine = ControlModeEngine()
    fallback_calls: list[TmuxRequest] = []

    def fail_if_replayed(req: TmuxRequest) -> TmuxResult:
        fallback_calls.append(req)
        return TmuxResult(argv=("tmux", "set-option"))

    def raise_timeout(**_kwargs: object) -> None:
        raise exc.TmuxCommandTimeout(("tmux", "set-option", "-g", "@x", "1"), 0.05)

    monkeypatch.setattr(ctl_engine._fallback, "execute", fail_if_replayed)
    monkeypatch.setattr(ctl_engine, "_ensure_connected_locked", raise_timeout)

    with pytest.raises(exc.TmuxCommandTimeout) as exc_info:
        ctl_engine.execute(
            TmuxRequest.from_args("set-option", "-g", "@x", "1", timeout=0.05),
        )
    assert exc_info.value.timeout == 0.05
    assert fallback_calls == []

    with pytest.raises(exc.TmuxCommandTimeout):
        ctl_engine.execute_batch(
            [TmuxRequest.from_args("set-option", "-g", "@x", "1", timeout=0.05)],
        )
    assert fallback_calls == []


@pytest.mark.skipif(
    not has_gte_version("3.7"),
    reason="ControlModeEngine requires tmux >= 3.7",
)
@pytest.mark.parametrize("updates", ["a", "ab"], ids=["server-cmd", "batch"])
def test_control_mode_engine_preserves_failure_after_dispatch(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
    updates: str,
) -> None:
    """Drop replies after a live server acknowledges each counted mutation."""
    server = session.server
    assert server.cmd("set-option", "-g", "@delivery", "initial").returncode == 0
    failure = exc.TmuxTransportError("control client lost its replies")
    reported: exc.TmuxTransportError | None = None

    with ControlModeEngine.for_server(server) as control:
        routed = Server(engine=control)
        assert routed.cmd("display-message", "-p", "ready").stdout == ["ready"]
        collect = control._send_and_collect_locked

        def lose_replies(
            wire_lines: list[bytes],
            *,
            timeout: float,
            timeout_argv: Sequence[str],
        ) -> t.NoReturn:
            frames = collect(wire_lines, timeout=timeout, timeout_argv=timeout_argv)
            assert len(frames) == len(wire_lines)
            assert all(frame.ok for frame in frames)
            raise failure

        monkeypatch.setattr(control, "_send_and_collect_locked", lose_replies)
        try:
            if len(updates) == 1:
                routed.cmd("set-option", "-ag", "@delivery", updates)
            else:
                control.execute_batch(
                    [
                        TmuxRequest.from_args("set-option", "-ag", "@delivery", update)
                        for update in updates
                    ],
                )
        except exc.TmuxTransportError as error:
            reported = error

    assert server.cmd("show-options", "-gv", "@delivery").stdout == [
        f"initial{updates}"
    ]
    assert reported is failure


@pytest.mark.skipif(
    not has_gte_version("3.7"),
    reason="ControlModeEngine requires tmux >= 3.7",
)
@pytest.mark.parametrize("failure_type", [KeyboardInterrupt, OSError])
@pytest.mark.parametrize("batch", [False, True], ids=["server-cmd", "batch"])
def test_control_mode_reconnects_after_reply_collection_is_interrupted(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
    failure_type: type[BaseException],
    batch: bool,
) -> None:
    """Interrupt a real read after dispatch and keep the next reply distinct."""
    failure = failure_type("control read interrupted")

    def interrupt_read(_fd: int, _size: int) -> t.NoReturn:
        raise failure

    with ControlModeEngine.for_server(session.server) as control:
        server = Server(engine=control)
        assert server.cmd("display-message", "-p", "warm").raw_stdout == b"warm\n"
        old_client = control._proc
        assert old_client is not None

        with monkeypatch.context() as patch:
            patch.setattr(os, "read", interrupt_read)
            with pytest.raises(failure_type) as caught:
                if batch:
                    control.execute_batch(
                        [TmuxRequest.from_args("display-message", "-p", "interrupted")],
                    )
                else:
                    server.cmd("display-message", "-p", "interrupted")

        assert caught.value is failure
        assert server.cmd("display-message", "-p", "fresh").raw_stdout == b"fresh\n"
        assert control._proc is not old_client
        assert old_client.returncode is not None


@pytest.mark.skipif(
    not has_gte_version("3.7"),
    reason="ControlModeEngine requires tmux >= 3.7",
)
@pytest.mark.parametrize("batch", [False, True], ids=["server-cmd", "batch"])
def test_control_mode_engine_falls_back_before_dispatch(
    server: Server,
    batch: bool,
) -> None:
    """Return the native command status when control mode cannot attach."""
    display = ("display-message", "-p", "unattached")
    assert not server.is_alive()
    expected = server.cmd(*display)
    assert expected.returncode != 0
    with ControlModeEngine.for_server(server) as control:
        if batch:
            results = control.execute_batch([TmuxRequest.from_args(*display)] * 2)
            assert [result.returncode for result in results] == [
                expected.returncode
            ] * 2
            assert [result.stderr for result in results] == [expected.raw_stderr] * 2
        else:
            result = Server(engine=control).cmd(*display)
            assert result.returncode == expected.returncode
            assert result.raw_stderr == expected.raw_stderr
            assert result.process.returncode == expected.returncode


def test_fetch_objs_and_new_session_survive_c_locale(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FORMAT_SEPARATOR survives LC_ALL=C on the tmux daemon and client."""
    monkeypatch.setenv("LC_ALL", "C")
    monkeypatch.setenv("LANG", "C")
    sock = tmp_path / "clocale.sock"
    srv = Server(socket_path=str(sock), config_file=os.devnull)
    try:
        created = srv.new_session(session_name="c_locale_sess")
        assert created.session_name == "c_locale_sess"
        listed = srv.sessions
        assert [s.session_name for s in listed] == ["c_locale_sess"]
    finally:
        if srv.is_alive():
            srv.kill(wait=True)


def test_server_kill_wait_polls_until_daemon_exits(
    tmp_path: pathlib.Path,
) -> None:
    """Server.kill(wait=True) waits until the tmux server PID is gone."""
    sock = tmp_path / "killwait.sock"
    srv = Server(socket_path=str(sock), config_file=os.devnull)
    srv.new_session(session_name="doomed")
    pid = srv.capabilities().pid

    srv.kill(wait=True)
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_control_mode_parser_events_and_guard_isolation() -> None:
    """ControlModeParser decodes notifications, split UTF-8, and nested %begin."""
    from libtmux.engine import (
        Continue,
        ControlFrame,
        ControlModeParser,
        Exit,
        LayoutChange,
        PaneOutput,
        Pause,
        SubscriptionChanged,
    )

    parser = ControlModeParser()
    wire = (
        b"%begin 1700 1 0\nhook-line\n%end 1700 1 0\n"
        b"%begin 1700 2 1\n%begin 9999 99 1\npayload\n%end 1700 2 1\n"
        b"%subscription-changed prog $1 @2 0 %3 : build-ok\n"
        b"%output %3 hi\\012\\134\n"
        b"%extended-output %3 42 : ext\\012\n"
        b"%layout-change @2 abcd,80x24,0,0,1 abcd,80x24,0,0,1 *\n"
        b"%pause %3\n"
        b"%continue %3\n"
        b"%exit client detached\n"
    )
    # Feed byte-by-byte to exercise chunk-boundary reassembly.
    events = [
        ev for idx in range(len(wire)) for ev in parser.feed_bytes(wire[idx : idx + 1])
    ]
    assert events == [
        ControlFrame(timestamp=1700, number=1, flags=0, ok=True, lines=(b"hook-line",)),
        ControlFrame(
            timestamp=1700,
            number=2,
            flags=1,
            ok=True,
            lines=(b"%begin 9999 99 1", b"payload"),
        ),
        SubscriptionChanged(
            name="prog",
            session_id="$1",
            window_id="@2",
            window_index=0,
            pane_id="%3",
            value=b"build-ok",
        ),
        PaneOutput(pane_id="%3", data=b"hi\n\\"),
        PaneOutput(pane_id="%3", data=b"ext\n", age_ms=42),
        LayoutChange(
            window_id="@2",
            layout="abcd,80x24,0,0,1",
            visible_layout="abcd,80x24,0,0,1",
            raw_flags="*",
        ),
        Pause(pane_id="%3"),
        Continue(pane_id="%3"),
        Exit(reason="client detached"),
    ]


def test_control_client_subscriptions_and_hook_safe_guards(
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ControlClient isolates after-* hooks, streams subscriptions, and guards <3.7."""
    from libtmux.engine import ControlClient, LayoutChange

    server = session.server
    if not has_gte_version("3.7", tmux_bin=server.tmux_bin):
        with pytest.raises(exc.VersionTooLow, match="ControlClient requires"):
            ControlClient(server, session).open()
        return

    monkeypatch.setenv("LC_ALL", "C")
    win = session.new_window(window_name="ctl-init")
    pane = win.active_pane
    assert pane is not None and pane.pane_id is not None

    # Install an after-set-option hook that prints output asynchronously (flags == 0).
    server.cmd(
        "set-hook",
        "-g",
        "after-set-option",
        'display-message -p "HOOK_NOISE"',
    )
    try:
        with ControlClient(server, session) as ctl:
            with pytest.raises(ValueError, match="cannot be empty"):
                ctl.run_command()
            with pytest.raises(ValueError, match="cannot be empty"):
                ctl.run_command("   ")

            # Literal %begin inside output + UTF-8 under LC_ALL=C + hook noise.
            reply = ctl.run_command(
                "display-message",
                "-p",
                "-l",
                "%begin 1 1 1 — café",
            )
            assert reply.ok and reply.is_command_reply
            assert reply.lines == ("%begin 1 1 1 — café".encode(),)

            opt_reply = ctl.run_command("set-option", "-g", "@ctl_hook_probe", "val")
            assert opt_reply.ok
            assert opt_reply.lines == ()

            # Subscribe to pane user option / window name transitions.
            assert win.window_id is not None
            sub_reply = ctl.subscribe(
                "win_title",
                win.window_id,
                "#{window_name}",
            )
            assert sub_reply.ok

            win.rename_window("ctl-updated-✓")
            changed = ctl.wait_for_subscription(
                "win_title",
                predicate=lambda ev: ev.value == "ctl-updated-✓".encode(),
                timeout=5.0,
            )
            assert changed.window_id == win.window_id
            assert changed.session_id == session.session_id

            assert ctl.unsubscribe("win_title").ok
            assert ctl.set_client_flags("pause-after=5").ok
            assert ctl.set_pane_output(pane.pane_id, "pause").ok
            assert ctl.set_pane_output(pane.pane_id, "continue").ok

            assert ctl.run_command(
                "split-window",
                "-d",
                "-t",
                win.window_id,
                "exec /bin/cat",
            ).ok
            events = ctl.poll_events(timeout=0.5)
            assert any(isinstance(ev, LayoutChange) for ev in events)

            # Hook blocks were isolated into unsolicited_frames, never into replies.
            assert any(not frame.is_command_reply for frame in ctl.unsolicited_frames)

        with pytest.raises(ValueError, match="max_events"):
            ControlClient(server, session, max_events=0)

        with ControlClient(server, session, max_events=8) as bounded_ctl:
            for idx in range(20):
                pane.send_keys(f"echo burst-{idx}", enter=True)
            # Trigger pipe read without draining poll_events() first.
            assert bounded_ctl.run_command("display-message", "-p", "sync").ok
            drained = bounded_ctl.poll_events(timeout=0.2)
            assert len(drained) <= 8
    finally:
        server.cmd("set-hook", "-gu", "after-set-option")
        win.kill()
