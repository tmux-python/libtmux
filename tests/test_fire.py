"""FIRE reference case for input delivery, pane output, and job exit."""

from __future__ import annotations

import functools
import json
import os
import pathlib
import platform
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import typing as t
from dataclasses import asdict, dataclass, replace

import pytest

from libtmux import Format, Server, __version__
from libtmux.test.retry import retry_until

if t.TYPE_CHECKING:
    from collections.abc import Callable

    from libtmux.pane import Pane
    from libtmux.session import Session

_TIMEOUT = 8
_EXIT_FORMAT = "#{pane_dead}|#{pane_dead_status}|#{pane_dead_signal}"
_JOB_SOURCE = pathlib.Path(__file__).with_name("fixtures") / "fire_job.py"
_STATUSES = {"A": 0, "B": 7}
_REQUIRED = (
    "server_identity",
    "identical_native_captures",
    "surviving_session",
    "server_cleanup",
    *(
        f"{label}.{check}"
        for label in _STATUSES
        for check in (
            "ready",
            "target",
            "input",
            "progress_bytes",
            "progress_native",
            "progress_capture",
            "done_bytes",
            "done_native",
            "done_capture",
            "pipe_eof",
            "native_exit",
            "job_exit",
        )
    ),
)
_Value = t.TypeVar("_Value")


@dataclass(frozen=True)
class _Job:
    label: str
    folder: pathlib.Path
    nonce: str
    session: Session
    pane: Pane
    pane_id: str

    @property
    def input_text(self) -> str:
        return f"{self.label} $literal {self.nonce}"

    def title(self, phase: str) -> str:
        return f"fire-{self.nonce}-{phase}"

    def marker(self, phase: str) -> bytes:
        return b"\x1b]2;" + self.title(phase).encode("ascii") + b"\x1b\\"


@dataclass(frozen=True)
class _Check:
    boundary: str
    expected: str
    actual: str | None
    reason: str | None = None

    def outcome(self) -> str:
        if self.actual is None:
            return "unobservable"
        return "pass" if self.actual == self.expected else "fail"


def _assessment(
    checks: dict[str, _Check], *, interrupted: bool = False
) -> tuple[str, dict[str, str]]:
    outcomes = {
        name: checks[name].outcome() if name in checks else "unobservable"
        for name in _REQUIRED
    }
    if "fail" in outcomes.values():
        return "nonconformant", outcomes
    if "unobservable" in outcomes.values() or interrupted:
        return "indeterminate", outcomes
    return "conformant", outcomes


def _wait_for(read: Callable[[], _Value], ready: Callable[[_Value], bool]) -> _Value:
    observed = read()

    def probe() -> bool:
        nonlocal observed
        observed = read()
        return ready(observed)

    if not ready(observed):
        retry_until(probe, _TIMEOUT, raises=False)
    return observed


def _file_bytes(path: pathlib.Path) -> bytes:
    return path.read_bytes() if path.exists() else b""


def _job_command(*args: str | pathlib.Path) -> str:
    return shlex.join(["exec", sys.executable, "-I", str(_JOB_SOURCE), *map(str, args)])


def _launch_job(server: Server, folder: pathlib.Path, label: str) -> _Job:
    folder.mkdir()
    nonce = secrets.token_hex(8)
    session = server.new_session(
        f"fire-{label}",
        window_command=_job_command("run", folder, label, str(_STATUSES[label]), nonce),
        x=24,
        y=5,
    )
    pane = session.active_pane
    assert pane is not None and pane.pane_id is not None
    pane.set_option("remain-on-exit", "on")
    return _Job(label, folder, nonce, session, pane, pane.pane_id)


def _observe_input(job: _Job, checks: dict[str, _Check]) -> None:
    read = functools.partial(_file_bytes, job.folder / "input")
    receipt = _wait_for(read, bool)
    identity = received = None
    if receipt:
        nonce, pane_id, complete, data = receipt.decode("ascii").split("\n")[:4]
        identity = f"{nonce}:{pane_id}"
        if complete == "1":
            received = data
    checks[f"{job.label}.target"] = _Check(
        "child receipt identity",
        f"{job.nonce}:{job.pane_id}",
        identity,
        None if receipt else "No child receipt before the deadline.",
    )
    checks[f"{job.label}.input"] = _Check(
        "child PTY bytes before native input delimiter",
        (job.input_text.encode("ascii") + b"\r").hex(),
        received,
        None if received is not None else "The input window did not close.",
    )


def _observe_frame(
    job: _Job,
    phase: str,
    native: Callable[..., bytes],
    checks: dict[str, _Check],
) -> bytes | None:
    progress = f"progress {job.label}"
    row, wire = (
        (progress, progress.encode("ascii"))
        if phase == "progress"
        else ("done", b"\r\x1b[Kdone")
    )
    marker = job.marker(phase)
    read_pipe = functools.partial(_file_bytes, job.folder / "pane-output.bin")
    captured = _wait_for(read_pipe, lambda data: marker in data)
    previous = b""
    if phase == "done":
        _, previous, captured = captured.partition(job.marker("progress"))
    prefix, end, _ = captured.partition(marker)
    complete = bool(end) and (phase == "progress" or bool(previous))
    key = f"{job.label}.{phase}"
    checks[f"{key}_bytes"] = _Check(
        f"native pipe-pane bytes through {phase} delimiter",
        wire.hex(),
        prefix.hex() if complete else None,
        None if complete else "The byte sink lacks a required title delimiter.",
    )

    title = job.title(phase).encode("ascii") + b"\n"
    read_title = functools.partial(
        native, "display-message", "-p", "-t", job.pane_id, "#{pane_title}"
    )
    if _wait_for(read_title, lambda current: current == title) != title:
        return None
    # A title change on tmux and a delimiter in the sink establish separate facts.
    capture = native("capture-pane", "-p", "-t", job.pane_id)
    (job.folder / f"{phase}-capture.bin").write_bytes(capture)
    checks[f"{key}_native"] = _Check(
        "native capture-pane",
        row,
        capture.split(b"\n", 1)[0].decode("ascii", errors="backslashreplace"),
    )
    rows = job.pane.capture_pane()
    checks[f"{key}_capture"] = _Check(
        "Pane.capture_pane",
        row,
        rows[0] if rows else None,
        None if rows else "The public capture is unavailable.",
    )
    return capture


def _exit_result(line: str, *, require_dead: bool = True) -> str | None:
    dead, status, signal = line.split("|")
    if require_dead and dead != "1":
        return None
    if signal:
        return f"signal {signal}"
    if status:
        return f"status {status}"
    return None


def _observe_exit(
    job: _Job,
    native: Callable[..., bytes],
    checks: dict[str, _Check],
    samples: dict[str, list[str]],
) -> None:
    def sample(phase: str) -> str:
        value = native("display-message", "-p", "-t", job.pane_id, _EXIT_FORMAT)
        observation = value.decode("ascii").strip()
        readings = samples.setdefault(phase, [])
        if not readings or readings[-1] != observation:
            readings.append(observation)
        return observation

    tty = native("display-message", "-p", "-t", job.pane_id, "#{pane_tty}")
    # Keep the slave open during status collection to separate reaping from
    # PTY hangup. The file descriptor supplies neither bytes nor exit status.
    descriptor = os.open(tty.strip(), os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
    try:
        (job.folder / "exit").touch()
        _wait_for(
            functools.partial(sample, "while_slave_open"),
            lambda value: _exit_result(value, require_dead=False) is not None,
        )
    finally:
        os.close(descriptor)
    raw = _wait_for(
        functools.partial(sample, "native"),
        lambda value: _exit_result(value) is not None,
    )
    native_exit = _exit_result(raw)
    expected = f"status {_STATUSES[job.label]}"
    checks[f"{job.label}.native_exit"] = _Check(
        "native pane exit formats",
        expected,
        native_exit,
        None if native_exit else f"No retained status or signal. Last sample {raw!r}.",
    )
    if native_exit:
        samples["public"] = job.pane.display_message(
            Format(_EXIT_FORMAT), get_text=True
        )
    public = samples["public"]
    public_exit = _exit_result(public[0]) if public else None
    checks[f"{job.label}.job_exit"] = _Check(
        "Pane.display_message",
        expected,
        public_exit,
        None if public_exit else "The public read did not establish a job outcome.",
    )


def _run_jobs(
    jobs: dict[str, _Job],
    native: Callable[..., bytes],
    checks: dict[str, _Check],
    exit_samples: dict[str, dict[str, list[str]]],
) -> None:
    active = []
    for job in jobs.values():
        ready = _wait_for((job.folder / "ready").exists, bool)
        checks[f"{job.label}.ready"] = _Check(
            "child PTY readiness", "ready", "ready" if ready else None
        )
        if ready:
            sink = _job_command("sink", job.folder / "pane-output.bin")
            job.pane.pipe(Format.escape(sink), output_only=True)
            active.append(job)

    for job in active:
        job.pane.send_keys(job.input_text, literal=True, enter=True)
    # Queue every boundary after both public sends, on the exact native targets.
    for job in active:
        native("send-keys", "-t", job.pane_id, "-H", "1d")
    for job in active:
        _observe_input(job, checks)
        _observe_frame(job, "progress", native, checks)
    for job in active:
        (job.folder / "erase").touch()

    captures = {}
    for job in active:
        captures[job.label] = _observe_frame(job, "done", native, checks)
        job.pane.pipe()
        eof = _wait_for((job.folder / "pane-output.eof").exists, bool)
        checks[f"{job.label}.pipe_eof"] = _Check(
            "byte sink EOF after Pane.pipe()", "closed", "closed" if eof else None
        )

    capture_a, capture_b = captures.get("A"), captures.get("B")
    if capture_a is not None and capture_b is not None:
        checks["identical_native_captures"] = _Check(
            "full native capture-pane", capture_a.hex(), capture_b.hex()
        )

    for job in reversed(jobs.values()):
        if job in active:
            samples: dict[str, list[str]] = {"public": []}
            exit_samples[job.label] = samples
            _observe_exit(job, native, checks, samples)
        job.session.kill()
        if job.label == "B":
            checks["surviving_session"] = _Check(
                "native list-sessions after B cleanup",
                "fire-A",
                native("list-sessions", "-F", "#{session_name}")
                .decode("ascii")
                .strip(),
            )


def _reap_server(daemon: subprocess.Popen[bytes]) -> _Check:
    boundary, expected = "owned foreground tmux process", "status 0"
    if daemon.poll() is not None:
        return _Check(
            boundary, expected, None, f"Early server exit {daemon.returncode}."
        )
    daemon.terminate()
    try:
        code = daemon.wait(timeout=2)
    except subprocess.TimeoutExpired:
        daemon.kill()
        try:
            daemon.wait(timeout=2)
        except subprocess.TimeoutExpired:
            return _Check(boundary, expected, None, "The server could not be reaped.")
        return _Check(boundary, expected, None, "The server required SIGKILL.")
    return _Check(boundary, expected, f"status {code}")


def _controls(
    checks: dict[str, _Check], outcomes: dict[str, str]
) -> dict[str, dict[str, object]]:
    controls: dict[str, dict[str, object]] = {}
    for name, value, verdict, outcome in (
        ("wrong_exit", "status 0", "nonconformant", "fail"),
        ("missing_exit", None, "indeterminate", "unobservable"),
    ):
        altered = {**checks, "B.job_exit": replace(checks["B.job_exit"], actual=value)}
        result, statuses = _assessment(altered)
        controls[name] = {
            "reported_exit": value,
            "verdict": result,
            "outcomes": statuses,
            "passed": (result, statuses)
            == (verdict, {**outcomes, "B.job_exit": outcome}),
        }
    return controls


@pytest.mark.flaky(reruns=0)
def test_fire_distinguishes_pane_output_and_job_exit(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Route two jobs independently through targeting, piping, and exit."""
    for name in (
        "TMUX",
        "TMUX_PANE",
        "TMUX_TMPDIR",
        "LIBTMUX_SOCKET",
        "LIBTMUX_SOCKET_NAME",
        "LIBTMUX_SOCKET_PATH",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SHELL", "/bin/sh")
    locale = "en_US.UTF-8" if sys.platform == "darwin" else "C.UTF-8"
    monkeypatch.setenv("LC_ALL", locale)

    jobs: dict[str, _Job] = {}
    checks: dict[str, _Check] = {}
    exit_samples: dict[str, dict[str, list[str]]] = {}
    report_path = tmp_path / "evidence.json"
    requested = os.environ.get("LIBTMUX_TEST_TMUX", "").strip() or "tmux"
    executable = cli_version = daemon_version = endpoint = None
    try:
        found = shutil.which(requested)
        if found is None:
            pytest.fail(f"Cannot execute selected tmux {requested!r}.")
        selected = str(pathlib.Path(found).absolute())
        executable = selected
        version = subprocess.run(
            [executable, "-V"], check=True, capture_output=True, timeout=_TIMEOUT
        )
        cli_version = version.stdout.decode("ascii").strip()
        assert cli_version.startswith("tmux "), cli_version
        # Keep the UNIX socket independent of the depth of pytest's --basetemp.
        with tempfile.TemporaryDirectory(prefix="libtmux-fire-") as directory:
            socket = pathlib.Path(directory) / "tmux.sock"
            endpoint = str(socket)
            server = Server(
                socket_path=socket,
                config_file=os.devnull,
                tmux_bin=executable,
                timeout=_TIMEOUT,
            )

            def native(*args: str) -> bytes:
                return subprocess.run(
                    [selected, "-S", str(socket), *args],
                    check=True,
                    capture_output=True,
                    timeout=_TIMEOUT,
                ).stdout

            with (tmp_path / "tmux.log").open("wb") as log:
                daemon = subprocess.Popen(
                    [executable, "-D", "-f", os.devnull, "-S", endpoint],
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=log,
                )
            try:
                started = _wait_for(
                    lambda: socket.exists() or daemon.poll() is not None, bool
                )
                assert started and socket.exists(), (
                    "The private tmux socket did not open."
                )
                for label in _STATUSES:
                    jobs[label] = _launch_job(server, tmp_path / label, label)
                pid, daemon_version = (
                    native("display-message", "-p", "#{pid}|#{version}")
                    .decode("ascii")
                    .strip()
                    .split("|")
                )
                checks["server_identity"] = _Check(
                    "native server PID", str(daemon.pid), pid
                )
                _run_jobs(jobs, native, checks, exit_samples)
            finally:
                checks["server_cleanup"] = _reap_server(daemon)
    finally:
        error = sys.exception()
        verdict, outcomes = _assessment(checks, interrupted=error is not None)
        controls = {}
        if verdict == "conformant":
            controls = _controls(checks, outcomes)
            if set(controls) != {"wrong_exit", "missing_exit"} or any(
                not control["passed"] for control in controls.values()
            ):
                verdict = "indeterminate"
        report = {
            "case": "orchestration.output.erased_progress",
            "revision": 2,
            "platform": platform.platform(),
            "python": platform.python_version(),
            "libtmux": __version__,
            "tmux": {
                "selected": requested,
                "path": executable,
                "client": cli_version,
                "daemon": daemon_version,
            },
            "geometry": {"rows": 5, "cols": 24},
            "locale": locale,
            "socket": endpoint,
            "jobs": {
                label: {
                    "pane": job.pane_id,
                    "input": job.input_text,
                    "nonce": job.nonce,
                }
                for label, job in jobs.items()
            },
            "exit_samples": exit_samples,
            "checks": {
                name: {
                    **(
                        asdict(checks[name])
                        if name in checks
                        else {"reason": "No observation for this required check."}
                    ),
                    "outcome": result,
                }
                for name, result in outcomes.items()
            },
            "controls": controls,
            "interrupted": f"{type(error).__name__}: {error}" if error else None,
            "verdict": verdict,
        }
        report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    assert verdict == "conformant", f"{verdict}. Evidence: {report_path}"
