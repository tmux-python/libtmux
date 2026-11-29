"""Version checks for ordinary commands on a live or newly created tmux endpoint."""

from __future__ import annotations

import contextlib
import contextvars
import errno
import getopt
import os
import pathlib
import re
import subprocess
import threading
import time
import typing as t
import uuid

from libtmux import exc

if t.TYPE_CHECKING:
    from collections.abc import Generator, Mapping, Sequence

MINIMUM = "3.3a"

_UNUSABLE_TMUX_ERRNOS = frozenset({errno.EACCES, errno.ENOENT, errno.ENOEXEC})
_COMMUNICATE_SLICE_SECONDS = 86_400

_NUMBER = r"(?:0|[1-9][0-9]*)"
_REPORT = re.compile(
    rf"(?P<dev>next-)?(?P<major>{_NUMBER})\.(?P<minor>{_NUMBER})"
    r"(?:(?P<letter>[a-z])|-rc(?P<candidate>[0-9]*))?",
    re.ASCII,
)


class _CommandPolicy(t.NamedTuple):
    minimum: str
    expected_version: str | None
    repaired_break: bool


_ACTIVE_POLICY: contextvars.ContextVar[_CommandPolicy | None] = contextvars.ContextVar(
    "libtmux_active_policy", default=None
)


@contextlib.contextmanager
def policy_scope(
    *,
    minimum: str = MINIMUM,
    expected_version: str | None = None,
    repaired_break: bool = False,
) -> Generator[None]:
    """Bind optional command-level version policy across a Server.cmd call."""
    token = _ACTIVE_POLICY.set(
        _CommandPolicy(minimum, expected_version, repaired_break)
    )
    try:
        yield
    finally:
        _ACTIVE_POLICY.reset(token)


class _ActiveDeadline(t.NamedTuple):
    cmd: tuple[str, ...]
    timeout: float
    deadline: float


_ACTIVE_DEADLINE: contextvars.ContextVar[_ActiveDeadline | None] = (
    contextvars.ContextVar("libtmux_active_deadline", default=None)
)


def active_deadline() -> _ActiveDeadline | None:
    """Return the active command deadline in the current context, if any."""
    return _ACTIVE_DEADLINE.get()


@contextlib.contextmanager
def deadline_scope(
    cmd: Sequence[str],
    timeout: float | None,
    *,
    deadline: float | None = None,
) -> Generator[float | None]:
    """Bind an optional command deadline across version probes and dispatch."""
    if timeout is None:
        token = _ACTIVE_DEADLINE.set(None)
        try:
            yield None
        finally:
            _ACTIVE_DEADLINE.reset(token)
        return
    resolved = time.monotonic() + timeout if deadline is None else deadline
    token = _ACTIVE_DEADLINE.set(_ActiveDeadline(tuple(cmd), timeout, resolved))
    try:
        yield resolved
    finally:
        _ACTIVE_DEADLINE.reset(token)


def raise_if_unusable_tmux(error: OSError) -> None:
    """Translate an unavailable executable while preserving its OS diagnostic."""
    if error.errno in _UNUSABLE_TMUX_ERRNOS:
        raise exc.TmuxCommandNotFound(str(error)) from error


def _rank(report: str) -> tuple[int, int, int, int, str] | None:
    """Order the forms tmux reports, or return None for any other string.

    ``next-X.Y`` precedes ``X.Y-rc``, then ``X.Y-rcN``, then ``X.Y`` and its
    patch letters. A bare ``-rc`` ranks as the first candidate.
    """
    parsed = _REPORT.fullmatch(report)
    if parsed is None:
        return None
    dev = parsed.group("dev") is not None
    major = parsed.group("major")
    minor = parsed.group("minor")
    letter = parsed.group("letter")
    candidate = parsed.group("candidate")
    assert isinstance(major, str)
    assert isinstance(minor, str)
    if dev and (letter or candidate is not None):
        return None
    stage = 0 if dev else 1 if candidate is not None else 2
    return (
        int(major),
        int(minor),
        stage,
        int(candidate or 1) if stage == 1 else 0,
        letter if isinstance(letter, str) else "",
    )


def require_version(version: str, minimum: str = MINIMUM) -> None:
    """Reject unknown or older reports, preserving numeric and patch order."""
    running = _rank(version)
    required = _rank(minimum)
    if running is not None and required is not None and running >= required:
        return
    msg = f"libtmux requires tmux {minimum} or newer; endpoint reports {version!r}"
    raise exc.VersionTooLow(msg)


def is_at_least(version: str, minimum: str) -> bool:
    """Compare a checked version report with a feature's complete release floor."""
    try:
        require_version(version, minimum=minimum)
    except exc.VersionTooLow:
        return False
    return True


def _run(argv: list[str]) -> subprocess.CompletedProcess[str]:
    active = _ACTIVE_DEADLINE.get()
    probe_deadline = time.monotonic() + 5.0
    deadline = (
        probe_deadline if active is None else min(probe_deadline, active.deadline)
    )
    try:
        process = subprocess.Popen(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="backslashreplace",
        )
    except OSError as error:
        raise_if_unusable_tmux(error)
        raise

    try:
        while True:
            remaining = deadline - time.monotonic()
            interval = min(max(remaining, 0.0), _COMMUNICATE_SLICE_SECONDS)
            try:
                stdout, stderr = process.communicate(timeout=interval)
                break
            except subprocess.TimeoutExpired:
                if time.monotonic() < deadline:
                    continue
                if process.poll() is None:
                    process.kill()
                process.wait()
                if active is not None and active.deadline <= probe_deadline:
                    raise exc.TmuxCommandTimeout(active.cmd, active.timeout) from None
                msg = "tmux version check timed out before command dispatch"
                raise exc.LibTmuxException(msg) from None
    except BaseException as error:
        try:
            if not isinstance(error, (exc.TmuxCommandTimeout, exc.LibTmuxException)):
                if process.poll() is None:
                    process.kill()
                process.wait()
        finally:
            for stream in (process.stdin, process.stdout, process.stderr):
                if stream is not None:
                    stream.close()
        raise
    else:
        returncode = process.returncode
        assert isinstance(returncode, int)
        return subprocess.CompletedProcess(argv, returncode, stdout, stderr)


class VersionCache:
    """The daemon release last checked for one endpoint.

    The in-band version fence catches a replaced daemon, so a cached release
    only needs a new probe after the fence fires or the daemon disappears.
    An absent endpoint is never cached.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entry: tuple[tuple[str, tuple[str, ...], str, str], str] | None = None

    @staticmethod
    def _key(
        binary: str, selectors: list[str]
    ) -> tuple[str, tuple[str, ...], str, str]:
        # The socket directory follows the environment when no path is named.
        env = os.environ
        return (
            binary,
            tuple(selectors),
            env.get("TMUX_TMPDIR", ""),
            env.get("TMUX", ""),
        )

    def get(self, binary: str, selectors: list[str]) -> str | None:
        """Return the checked release for this endpoint, if one is cached."""
        with self._lock:
            entry = self._entry
        if entry is not None and entry[0] == self._key(binary, selectors):
            return entry[1]
        return None

    def put(self, binary: str, selectors: list[str], version: str) -> None:
        """Remember a checked release."""
        with self._lock:
            self._entry = (self._key(binary, selectors), version)

    def clear(self) -> None:
        """Forget the checked release."""
        with self._lock:
            self._entry = None

    def __bool__(self) -> bool:
        return self._entry is not None

    def __getstate__(self) -> dict[str, str]:
        # A pickled or copied Server must check its daemon again: the lock
        # cannot be copied, and a release checked elsewhere proves nothing.
        return {}

    def __setstate__(self, state: Mapping[str, str]) -> None:
        self._lock = threading.Lock()
        self._entry = None


def _absent_endpoint(stderr: str) -> bool:
    for line in stderr.splitlines():
        if line.startswith("no server running on ") or (
            line == "server exited unexpectedly"
        ):
            return True
        if line.startswith("error connecting to ") and any(
            reason in line
            for reason in ("No such file or directory", "Connection refused")
        ):
            return True
    return False


def daemon_gone(stderr: str) -> bool:
    """Report that a command found no daemon to talk to."""
    return _absent_endpoint(stderr)


def _command_items(arguments: list[str]) -> list[list[str]]:
    """Inspect the native argv command boundaries without rewriting them."""
    commands: list[list[str]] = []
    current: list[str] = []
    for argument in arguments:
        if argument.endswith(";"):
            value = argument[:-1]
            if value.endswith("\\"):
                current.append(value[:-1] + ";")
                continue
            if value:
                current.append(value)
            if current:
                commands.append(current)
                current = []
        else:
            current.append(argument)
    if current:
        commands.append(current)
    return commands


def _matches(name: str, full: str, alias: str) -> bool:
    """Report whether *name* is tmux's alias or a long-enough prefix of *full*."""
    return name == alias or (len(name) >= 5 and full.startswith(name))


def _require_names(version: str, command: list[str]) -> None:
    """Refuse names that exact tmux 3.7 rejects, before any command runs.

    3.7 rejects ``:`` and ``.`` in session and window names; 3.7a reverted it.
    """
    if version != "3.7":
        return
    name = command[0]
    values: list[str] = []
    if _matches(name, "new-window", "neww"):
        options, _ = getopt.getopt(command[1:], "abdkPSt:F:c:e:n:")
        values = [value for flag, value in options if flag == "-n"]
    elif _matches(name, "new-session", "new"):
        options, _ = getopt.getopt(command[1:], "AdDEPXc:e:f:F:n:s:t:x:y:")
        values = [value for flag, value in options if flag in {"-n", "-s"}]
    elif _matches(name, "rename-window", "renamew") or _matches(
        name, "rename-session", "rename"
    ):
        _, operands = getopt.getopt(command[1:], "t:")
        values = operands[-1:]
    for value in values:
        # tmux checks the expanded name; libtmux writes literal characters as #{a:N}.
        decoded = re.sub(r"#\{a:(\d+)\}", lambda m: chr(int(m.group(1))), value)
        if ":" in decoded or "." in decoded:
            msg = (
                f"invalid window or session name {decoded!r}: tmux 3.7 rejects "
                "':' and '.' in names; choose another name or upgrade to 3.7a"
            )
            raise exc.VersionTooLow(msg)


def _require_commands(
    version: str, arguments: list[str], *, repaired_break: bool
) -> None:
    for command in _command_items(arguments):
        name = command[0]
        _require_names(version, command)
        if not is_at_least(version, "3.4") and (
            name == "selectl" or (len(name) >= 8 and "select-layout".startswith(name))
        ):
            options, operands = getopt.getopt(command[1:], "Enopt:")
            flags = {flag for flag, _ in options}
            if not operands or flags & {"-E", "-n", "-p"}:
                continue
            layout = operands[0]
            # Before 3.4 an invalid header leaves the native error cause unset.
            if re.fullmatch(r"[0-9a-fA-F]{4},[\s\S]+", layout):
                continue
            presets = (
                "even-horizontal",
                "even-vertical",
                "main-horizontal",
                "main-vertical",
                "tiled",
            )
            if (
                "-o" not in flags
                and sum(item.startswith(layout) for item in presets) == 1
            ):
                continue
            msg = (
                "invalid layout refused before dispatch on tmux 3.3a; "
                "use a unique built-in layout name or a serialized layout"
            )
            raise exc.InvalidLayout(msg)
        elif not is_at_least(version, "3.4") and (
            name == "deleteb" or "delete-buffer".startswith(name)
        ):
            options, _ = getopt.getopt(command[1:], "b:")
            if any(flag == "-b" for flag, _ in options):
                msg = "exact named-buffer deletion requires tmux 3.4 or newer"
                raise exc.VersionTooLow(msg)
        elif not is_at_least(version, "3.4") and (
            name == "setb" or (len(name) >= 5 and "set-buffer".startswith(name))
        ):
            options, _ = getopt.getopt(command[1:], "ab:t:n:w")
            flags = {flag for flag, _ in options}
            if {"-b", "-n"} <= flags:
                msg = "exact named-buffer rename requires tmux 3.4 or newer"
                raise exc.VersionTooLow(msg)
        elif version == "3.7" and (name == "breakp" or "break-pane".startswith(name)):
            options, _ = getopt.getopt(command[1:], "abdPF:n:s:t:")
            if not repaired_break or not any(flag == "-n" for flag, _ in options):
                msg = (
                    "raw break-pane is unsafe on tmux 3.7; use Pane.break_pane "
                    "with an explicit window_name or upgrade to 3.7a"
                )
                raise exc.VersionTooLow(msg)
        elif (
            is_at_least(version, "3.4")
            and not is_at_least(version, "3.5")
            and (name == "splitw" or "split-window".startswith(name))
        ):
            options, _ = getopt.getopt(command[1:], "bc:de:fF:hIl:p:Pt:vZ")
            if any(flag == "-p" for flag, _ in options):
                msg = (
                    "split-window -p is broken on tmux 3.4; "
                    "use -l with a percentage or Pane.split"
                )
                raise exc.VersionTooLow(msg)


def prepare(
    argv: list[str],
    *,
    cache: VersionCache | None = None,
    minimum: str = MINIMUM,
    expected_version: str | None = None,
    repaired_break: bool = False,
) -> tuple[list[str], str | None]:
    """Check the daemon's version, then fence dispatch against it."""
    policy = _ACTIVE_POLICY.get()
    if policy is not None:
        if minimum == MINIMUM:
            minimum = policy.minimum
        if expected_version is None:
            expected_version = policy.expected_version
        if not repaired_break:
            repaired_break = policy.repaired_break
    try:
        options, commands = getopt.getopt(argv[1:], "28c:CDdf:hlL:NqS:T:uUvV")
    except getopt.GetoptError as error:
        raise exc.LibTmuxException(str(error)) from error
    if any(flag in {"-V", "-h"} for flag, _ in options):
        return argv, None
    if any(flag == "-c" for flag, _ in options):
        msg = "tmux -c is outside command dispatch; use Server.run_shell instead"
        raise exc.LibTmuxException(msg)
    if any(flag == "-C" for flag, _ in options):
        msg = "raw control startup cannot retain a daemon endpoint; use ControlMode"
        raise exc.LibTmuxException(msg)
    if not commands:
        commands = ["new-session"]
    globals_: list[str] = []
    selectors: list[str] = []
    for flag, value in options:
        globals_.append(flag)
        if flag in {"-f", "-L", "-S", "-T"}:
            globals_.append(value)
        if flag in {"-L", "-S"}:
            selectors.extend((flag, value))
    version = cache.get(argv[0], selectors) if cache is not None else None
    if version is None:
        version = live_version(argv[0], selectors)
        if cache is not None:
            if version is None:
                cache.clear()
            else:
                cache.put(argv[0], selectors, version)
    if version is None:
        version = _binary_version(argv[0])
    elif not any(flag == "-N" for flag, _ in options):
        # A vanished daemon must not restart an older configured executable.
        globals_.append("-N")
    if not is_at_least(version, minimum):
        msg = (
            f"this operation requires tmux {minimum} or newer; "
            f"daemon reports {version!r}"
        )
        raise exc.VersionTooLow(msg)
    if expected_version is not None and version != expected_version:
        msg = "tmux daemon changed while selecting the operation's capabilities"
        raise exc.VersionTooLow(msg)
    try:
        _require_commands(version, commands, repaired_break=repaired_break)
    except getopt.GetoptError as error:
        raise exc.LibTmuxException(str(error)) from error
    marker = "libtmux-version-" + uuid.uuid4().hex
    condition = "#{==:#{version}," + version + "}"
    return [
        argv[0],
        *globals_,
        "if-shell",
        "-F",
        condition,
        "",
        marker,
        ";",
        *commands,
    ], marker


def check_result(
    stderr: str, marker: str | None, *, cache: VersionCache | None = None
) -> None:
    """Reject a replaced daemon before returning an ordinary result."""
    if marker is not None and f"unknown command: {marker}" in stderr.splitlines():
        if cache is not None:
            cache.clear()
        msg = "tmux daemon changed before dispatch; retry the command"
        raise exc.VersionTooLow(msg)


def live_version(binary: str, selectors: list[str]) -> str | None:
    """Check an existing daemon's version, returning None for an absent endpoint."""
    # run-shell has no after-hook and, with -C, fails while parsing its own
    # output, so the probe fires neither after-* nor command-error hooks.
    marker = "libtmux-version-" + uuid.uuid4().hex + "-"
    probe = _run([binary, *selectors, "-N", "run-shell", "-C", marker + "#{version}"])
    prefix = f"unknown command: {marker}"
    reports = [
        line[len(prefix) :]
        for line in probe.stderr.splitlines()
        if line.startswith(prefix)
    ]
    if probe.returncode == 1 and len(reports) == 1:
        require_version(reports[0])
        return reports[0]
    if _absent_endpoint(probe.stderr):
        return None
    msg = probe.stderr.strip() or "tmux did not report a daemon version"
    raise exc.LibTmuxException(msg)


def endpoint_version(
    binary: str, selectors: list[str], *, cache: VersionCache | None = None
) -> str:
    """Read the daemon version, or the executable's for an absent endpoint.

    With a cache, a release checked earlier is returned without a probe.
    """
    if cache is not None:
        cached = cache.get(binary, selectors)
        if cached is not None:
            return cached
    version = live_version(binary, selectors)
    if version is not None:
        if cache is not None:
            cache.put(binary, selectors, version)
        return version
    if cache is not None:
        cache.clear()
    return _binary_version(binary)


def _binary_version(binary: str) -> str:
    result = _run([binary, "-V"])
    # tmux 3.3a prints its executable name, including non-UTF-8 bytes.
    name = os.fsencode(pathlib.Path(binary).name).decode(
        "utf-8", errors="backslashreplace"
    )
    prefix = next(
        (item for item in (name + " ", "tmux ") if result.stdout.startswith(item)),
        None,
    )
    if result.returncode or prefix is None:
        detail = result.stderr.strip() or result.stdout.strip()
        msg = f"cannot establish tmux version before command dispatch: {detail}"
        raise exc.VersionTooLow(msg)
    version = result.stdout[len(prefix) :].strip()
    require_version(version)
    return version
