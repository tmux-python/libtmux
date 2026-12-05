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
from dataclasses import asdict, dataclass, field, replace

import pytest

from libtmux import Format, Server, __version__
from libtmux.test.retry import retry_until

from .fire.support import existing_server_client

if t.TYPE_CHECKING:
    from collections.abc import Callable

    from libtmux.pane import Pane
    from libtmux.session import Session

_TIMEOUT = 8
_ROWS, _COLS = 5, 24
_EXIT_FORMAT = "#{pane_dead}|#{pane_dead_status}|#{pane_dead_signal}"
_JOB_SOURCE = pathlib.Path(__file__).with_name("fixtures") / "fire_job.py"
_STATUSES = {"A": 0, "B": 7}
_Value = t.TypeVar("_Value")


def _input_text(label: str, nonce: str) -> str:
    return f"{label} $literal {nonce}"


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
        return _input_text(self.label, self.nonce)

    def title(self, phase: str) -> str:
        return f"fire-{self.nonce}-{phase}"

    def marker(self, phase: str) -> bytes:
        return b"\x1b]2;" + self.title(phase).encode("ascii") + b"\x1b\\"


@dataclass(frozen=True)
class _Expectation:
    boundary: str
    expected: str


@dataclass(frozen=True)
class _Observation:
    actual: str | None = None
    reason: str | None = None
    deadline_exceeded: bool = False

    def outcome(self, expected: str) -> str:
        if self.actual is None or self.deadline_exceeded:
            return "unobservable"
        return "pass" if self.actual == expected else "fail"


@dataclass
class _Evidence:
    plan: dict[str, _Expectation]
    observations: dict[str, _Observation] = field(default_factory=dict)

    def bind(self, name: str, expected: str) -> None:
        self.plan[name] = replace(self.plan[name], expected=expected)

    def record(self, name: str, actual: str | None, reason: str | None = None) -> None:
        self.observations[name] = _Observation(actual, reason)

    def report(self, outcomes: dict[str, str]) -> dict[str, dict[str, object]]:
        missing = _Observation(reason="The observation was not reached.")
        return {
            name: {
                **asdict(rule),
                **asdict(self.observations.get(name, missing)),
                "outcome": outcomes[name],
            }
            for name, rule in self.plan.items()
        }


def _assessment(
    plan: dict[str, _Expectation],
    observations: dict[str, _Observation],
    *,
    interrupted: bool = False,
) -> tuple[str, dict[str, str]]:
    outcomes = {
        name: observations.get(name, _Observation()).outcome(rule.expected)
        for name, rule in plan.items()
    }
    if "fail" in outcomes.values():
        return "nonconformant", outcomes
    if "unobservable" in outcomes.values() or interrupted:
        return "indeterminate", outcomes
    return "conformant", outcomes


def _plan(nonces: dict[str, str]) -> dict[str, _Expectation]:
    plan = {
        "server_identity": _Expectation("native server PID", "owned process PID"),
        "daemon_version": _Expectation(
            "native server version", "selected client version"
        ),
        "identical_native_captures": _Expectation("full native captures", "identical"),
        "surviving_session": _Expectation("native sessions after B cleanup", "fire-A"),
        "server_cleanup": _Expectation(
            "graceful reap of owned tmux daemon", "status 0"
        ),
    }
    for label, nonce in nonces.items():
        status = f"status {_STATUSES[label]}"
        progress = f"progress {label}"
        job = {
            "cols": _Expectation("native pane_width", str(_COLS)),
            "rows": _Expectation("native pane_height", str(_ROWS)),
            "ready": _Expectation("child PTY readiness", "ready"),
            "target": _Expectation("child receipt identity", f"{nonce}:bound pane ID"),
            "input": _Expectation(
                "child PTY bytes before native input delimiter",
                (_input_text(label, nonce).encode("ascii") + b"\r").hex(),
            ),
            "pipe_eof": _Expectation("byte sink EOF after Pane.pipe()", "closed"),
            "native_exit": _Expectation("native pane exit formats", status),
            "job_exit": _Expectation("Pane.display_message", status),
        }
        for phase, row, wire in (
            ("progress", progress, progress.encode("ascii")),
            ("done", "done", b"\r\x1b[Kdone"),
        ):
            job[f"{phase}_bytes"] = _Expectation(
                f"native pipe-pane bytes through {phase} delimiter", wire.hex()
            )
            job[f"{phase}_native"] = _Expectation("native capture-pane first row", row)
            boundary = (
                "Pane.capture_pane at distinct progress checkpoint"
                if phase == "progress"
                else "Pane.capture_pane final first-row value"
            )
            job[f"{phase}_capture"] = _Expectation(boundary, row)
        plan.update({f"{label}.{name}": check for name, check in job.items()})
    return plan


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


def _display(native: Callable[..., bytes], pane_id: str, template: str) -> str:
    raw = native("display-message", "-p", "-t", pane_id, template)
    return raw.decode("ascii", errors="backslashreplace").rstrip("\n")


def _job_command(*args: str | pathlib.Path) -> str:
    return shlex.join(["exec", sys.executable, "-I", str(_JOB_SOURCE), *map(str, args)])


def _launch_job(server: Server, folder: pathlib.Path, label: str, nonce: str) -> _Job:
    folder.mkdir()
    session = server.new_session(
        f"fire-{label}",
        window_command=_job_command("run", folder, label, str(_STATUSES[label]), nonce),
        x=_COLS,
        y=_ROWS,
    )
    pane = session.active_pane
    assert pane is not None and pane.pane_id is not None
    pane.set_option("remain-on-exit", "on")
    return _Job(label, folder, nonce, session, pane, pane.pane_id)


def _observe_geometry(
    job: _Job, native: Callable[..., bytes], evidence: _Evidence
) -> None:
    raw = _display(native, job.pane_id, "#{pane_width}|#{pane_height}")
    cols, separator, rows = raw.partition("|")
    for name, value in (("cols", cols), ("rows", rows)):
        actual = value if separator and value.isascii() and value.isdecimal() else None
        evidence.record(
            f"{job.label}.{name}",
            actual,
            None if actual is not None else f"Unavailable geometry in sample {raw!r}.",
        )


def _observe_input(job: _Job, evidence: _Evidence) -> None:
    read = functools.partial(_file_bytes, job.folder / "input")
    receipt = _wait_for(read, bool)
    identity = received = None
    identity_issue = "No child receipt before the deadline."
    input_issue = identity_issue
    fields = receipt.decode("ascii", errors="backslashreplace").splitlines()
    if len(fields) == 4 and fields[2] in {"0", "1"}:
        nonce, pane_id, complete, data = fields
        identity = f"{nonce}:{pane_id}"
        identity_issue = None
        input_issue = "The input window did not close."
        if complete == "1":
            try:
                received = bytes.fromhex(data).hex()
                input_issue = None
            except ValueError:
                input_issue = "The child receipt contains invalid hexadecimal."
    elif receipt:
        identity_issue = input_issue = "The child receipt has invalid fields."
    evidence.record(f"{job.label}.target", identity, identity_issue)
    evidence.record(f"{job.label}.input", received, input_issue)


def _observe_frame(
    job: _Job,
    phase: str,
    native: Callable[..., bytes],
    evidence: _Evidence,
) -> bytes | None:
    marker = job.marker(phase)
    read_pipe = functools.partial(_file_bytes, job.folder / "pane-output.bin")
    captured = _wait_for(read_pipe, lambda data: marker in data)
    previous = b""
    if phase == "done":
        _, previous, captured = captured.partition(job.marker("progress"))
    prefix, end, _ = captured.partition(marker)
    complete = bool(end) and (phase == "progress" or bool(previous))
    key = f"{job.label}.{phase}"
    evidence.record(
        f"{key}_bytes",
        prefix.hex() if complete else None,
        None if complete else "The byte sink lacks a required title delimiter.",
    )

    title = job.title(phase)
    read_title = functools.partial(_display, native, job.pane_id, "#{pane_title}")
    if _wait_for(read_title, lambda current: current == title) != title:
        for source in ("native", "capture"):
            evidence.record(
                f"{key}_{source}", None, "The title milestone was unavailable."
            )
        return None
    # A title change on tmux and a delimiter in the sink establish separate facts.
    capture = native("capture-pane", "-p", "-t", job.pane_id)
    (job.folder / f"{phase}-capture.bin").write_bytes(capture)
    evidence.record(
        f"{key}_native",
        capture.split(b"\n", 1)[0].decode("ascii", errors="backslashreplace"),
    )
    # The distinct progress rows supply the public capture's target witness.
    rows = job.pane.capture_pane()
    evidence.record(
        f"{key}_capture",
        rows[0] if rows else None,
        None if rows else "The public capture is unavailable.",
    )
    return capture


def _exit_result(line: str, *, require_dead: bool = True) -> str | None:
    fields = line.split("|")
    if len(fields) != 3:
        return None
    dead, status, signal = fields
    if dead not in {"0", "1"} or (require_dead and dead != "1"):
        return None
    if (
        signal
        and not status
        and signal.isascii()
        and signal.isalnum()
        and signal.isupper()
    ):
        return f"signal {signal}"
    if status and not signal and status.isascii() and status.isdecimal():
        return f"status {status}"
    return None


def _observe_exit(
    job: _Job,
    native: Callable[..., bytes],
    evidence: _Evidence,
    samples: dict[str, list[str]],
) -> None:
    def sample(phase: str) -> str:
        observation = _display(native, job.pane_id, _EXIT_FORMAT)
        readings = samples.setdefault(phase, [])
        if not readings or readings[-1] != observation:
            readings.append(observation)
        return observation

    tty = _display(native, job.pane_id, "#{pane_tty}")
    # Keep the slave open during status collection to separate reaping from
    # PTY hangup. The file descriptor supplies neither bytes nor exit status.
    descriptor = os.open(tty, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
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
    evidence.record(
        f"{job.label}.native_exit",
        native_exit,
        None if native_exit else f"No retained status or signal. Last sample {raw!r}.",
    )
    if native_exit:
        samples["public"] = job.pane.display_message(
            Format(_EXIT_FORMAT), get_text=True
        )
    public = samples["public"]
    public_exit = _exit_result(public[0]) if len(public) == 1 else None
    evidence.record(
        f"{job.label}.job_exit",
        public_exit,
        None
        if public_exit
        else f"No usable public exit status or signal in {public!r}.",
    )


def _run_jobs(
    jobs: dict[str, _Job],
    native: Callable[..., bytes],
    evidence: _Evidence,
    exit_samples: dict[str, dict[str, list[str]]],
) -> None:
    active = []
    for job in jobs.values():
        _observe_geometry(job, native, evidence)
        ready = _wait_for((job.folder / "ready").exists, bool)
        evidence.record(
            f"{job.label}.ready",
            "ready" if ready else None,
            None if ready else "The child did not reach the input gate.",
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
        _observe_input(job, evidence)
        _observe_frame(job, "progress", native, evidence)
    for job in active:
        (job.folder / "erase").touch()

    captures = {}
    for job in active:
        captures[job.label] = _observe_frame(job, "done", native, evidence)
        job.pane.pipe()
        eof = _wait_for((job.folder / "pane-output.eof").exists, bool)
        evidence.record(
            f"{job.label}.pipe_eof",
            "closed" if eof else None,
            None if eof else "The sink's EOF receipt was unavailable.",
        )

    capture_a, capture_b = captures.get("A"), captures.get("B")
    if capture_a is not None and capture_b is not None:
        evidence.record(
            "identical_native_captures",
            "identical" if capture_a == capture_b else "different",
        )

    for job in reversed(jobs.values()):
        if job in active:
            samples: dict[str, list[str]] = {"public": []}
            exit_samples[job.label] = samples
            _observe_exit(job, native, evidence, samples)
        job.session.kill()
        if job.label == "B":
            evidence.record(
                "surviving_session",
                native("list-sessions", "-F", "#{session_name}")
                .decode("ascii")
                .strip(),
            )


def _reap_server(daemon: subprocess.Popen[bytes]) -> _Observation:
    if daemon.poll() is not None:
        return _Observation(
            reason=f"The server exited early with status {daemon.returncode}."
        )
    daemon.terminate()
    try:
        code = daemon.wait(timeout=2)
    except subprocess.TimeoutExpired:
        daemon.kill()
        try:
            code = daemon.wait(timeout=2)
        except subprocess.TimeoutExpired:
            return _Observation(
                reason="SIGKILL was sent. Reap unconfirmed.", deadline_exceeded=True
            )
        return _Observation(
            f"status {code}", "The server required SIGKILL.", deadline_exceeded=True
        )
    return _Observation(f"status {code}")


def _controls(
    evidence: _Evidence, outcomes: dict[str, str]
) -> dict[str, dict[str, object]]:
    controls: dict[str, dict[str, object]] = {}
    for name, value, verdict, outcome in (
        ("wrong_exit", "status 0", "nonconformant", "fail"),
        ("missing_exit", None, "indeterminate", "unobservable"),
    ):
        altered = {**evidence.observations, "B.job_exit": _Observation(value)}
        result, statuses = _assessment(evidence.plan, altered)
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
    nonces = {label: secrets.token_hex(8) for label in _STATUSES}
    evidence = _Evidence(_plan(nonces))
    exit_samples: dict[str, dict[str, list[str]]] = {}
    report_path = tmp_path / "evidence.json"
    requested = os.environ.get("LIBTMUX_TEST_TMUX", "").strip() or "tmux"
    endpoint = None
    dispatch_blocked_by: list[str] = []
    tmux = {"selected": requested}
    try:
        found = shutil.which(requested)
        if found is None:
            pytest.fail(f"Cannot execute selected tmux {requested!r}.")
        selected = pathlib.Path(found).absolute()
        tmux.update(path=str(selected), resolved_path=str(selected.resolve()))
        # Keep the socket clear of long TMPDIR and pytest paths.
        with tempfile.TemporaryDirectory(
            prefix="libtmux-fire-", dir="/tmp"
        ) as directory:
            runtime = pathlib.Path(directory)
            executable = selected
            if selected.name != "tmux":
                # tmux 3.3a uses argv[0] as the first word of its version output.
                executable = runtime / "tmux"
                executable.symlink_to(selected)
            version = subprocess.run(
                [executable, "-V"], check=True, capture_output=True, timeout=_TIMEOUT
            )
            cli_version = version.stdout.decode("ascii").strip()
            assert cli_version.startswith("tmux "), cli_version
            tmux["client"] = cli_version
            selected_version = cli_version.removeprefix("tmux ")
            evidence.bind("daemon_version", selected_version)
            socket = runtime / "tmux.sock"
            endpoint = str(socket)
            server = Server(
                socket_path=socket,
                config_file=os.devnull,
                tmux_bin=existing_server_client(runtime, executable),
                timeout=_TIMEOUT,
            )

            def native(*args: str) -> bytes:
                return subprocess.run(
                    [executable, "-N", "-S", str(socket), *args],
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
                owned_pid = str(daemon.pid)
                evidence.bind("server_identity", owned_pid)
                started = _wait_for(
                    lambda: socket.exists() or daemon.poll() is not None, bool
                )
                assert started and socket.exists(), (
                    "The private tmux socket did not open."
                )
                server_sample = native("display-message", "-p", "#{pid}|#{version}")
                pid, separator, daemon_version = (
                    server_sample.decode("ascii", errors="backslashreplace")
                    .strip()
                    .partition("|")
                )
                actual_version = (
                    daemon_version
                    if separator and daemon_version and "|" not in daemon_version
                    else None
                )
                if actual_version is not None:
                    tmux["daemon"] = actual_version
                evidence.record(
                    "daemon_version",
                    actual_version,
                    None
                    if actual_version
                    else f"No version in native sample {server_sample!r}.",
                )
                actual_pid = pid if pid.isascii() and pid.isdecimal() else None
                evidence.record(
                    "server_identity",
                    actual_pid,
                    None
                    if actual_pid
                    else f"No PID in native sample {server_sample!r}.",
                )
                if actual_pid != owned_pid:
                    dispatch_blocked_by.append("server_identity")
                if actual_version != selected_version:
                    dispatch_blocked_by.append("daemon_version")
                if not dispatch_blocked_by:
                    for label, nonce in nonces.items():
                        job = _launch_job(server, tmp_path / label, label, nonce)
                        jobs[label] = job
                        evidence.bind(f"{label}.target", f"{nonce}:{job.pane_id}")
                    _run_jobs(jobs, native, evidence, exit_samples)
            finally:
                evidence.observations["server_cleanup"] = _reap_server(daemon)
    finally:
        error = sys.exception()
        verdict, outcomes = _assessment(
            evidence.plan, evidence.observations, interrupted=error is not None
        )
        controls = {}
        if verdict == "conformant":
            controls = _controls(evidence, outcomes)
            if set(controls) != {"wrong_exit", "missing_exit"} or any(
                not control["passed"] for control in controls.values()
            ):
                verdict = "indeterminate"
        report = {
            "case": "orchestration.output.erased_progress",
            "revision": 4,
            "platform": platform.platform(),
            "python": platform.python_version(),
            "libtmux": __version__,
            "tmux": tmux,
            "configured_geometry": {"rows": _ROWS, "cols": _COLS},
            "locale": locale,
            "socket": endpoint,
            "dispatch_blocked_by": dispatch_blocked_by,
            "jobs": {
                label: {
                    "pane": job.pane_id,
                    "input": job.input_text,
                    "nonce": job.nonce,
                }
                for label, job in jobs.items()
            },
            "exit_samples": exit_samples,
            "checks": evidence.report(outcomes),
            "controls": controls,
            "interrupted": f"{type(error).__name__}: {error}" if error else None,
            "verdict": verdict,
        }
        report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    assert verdict == "conformant", f"{verdict}. Evidence: {report_path}"
