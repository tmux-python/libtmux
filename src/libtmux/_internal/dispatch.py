"""Transport-neutral command dispatch, C-exact quoting, and startup probes."""

from __future__ import annotations

import dataclasses
import functools
import inspect
import pathlib
import re
import secrets
import shutil
import typing as t

from libtmux import common, exc
from libtmux._compat import _UNSET, _UnsetType
from libtmux._internal.env import check_socket_path_length
from libtmux.common import (
    CmdArg,
    _resolve_timeout,
    _validate_cwd,
    _validate_environment_mapping,
    _validate_timeout,
    escape_trailing_separator,
    tmux_cmd,
)

if t.TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from libtmux._internal.types import StrPath
    from libtmux.server import Server

OWNER_GENERATION_OPTION: t.Final[str] = "@libtmux_owner_generation"
_OWNER_GENERATION_RE: t.Final[re.Pattern[str]] = re.compile(r"[0-9a-fA-F]{32}\Z")
_RECEIPT_PROBE_PREFIX: t.Final[str] = "__libtmux_id__:"


def is_valid_owner_generation(token: str) -> bool:
    """Return True when *token* is a 32-hex ``@libtmux_owner_generation`` value."""
    return bool(_OWNER_GENERATION_RE.fullmatch(token))


def quote_tmux_cmd_arg(value: str) -> str:
    r"""Quote *value* as one literal token for tmux's ``cmd-parse.y`` grammar.

    Wraps literal runs in single quotes so ``$``, ``~``, ``\``, ``;``, ``{``,
    ``}``, and ``#`` pass through unexpanded, while emitting ``\'``, ``\n``, and
    ``\r`` outside single quotes so multiline arguments preserve leading spaces
    and ``#`` characters on subsequent lines.

    Examples
    --------
    >>> quote_tmux_cmd_arg("$1")
    "'$1'"
    >>> quote_tmux_cmd_arg("~literal")
    "'~literal'"
    >>> quote_tmux_cmd_arg("a'b")
    "'a'\\''b'"
    >>> quote_tmux_cmd_arg("")
    "''"
    """
    if "\x00" in value:
        msg = "tmux command arguments cannot contain NUL bytes"
        raise exc.TmuxEnvironmentError(msg)
    if not value:
        return "''"
    out: list[str] = []
    literal: list[str] = []
    for ch in value:
        if ch in {"'", "\n", "\r"}:
            if literal:
                out.append(f"'{''.join(literal)}'")
                literal.clear()
            if ch == "'":
                out.append(r"\'")
            elif ch == "\n":
                out.append(r"\n")
            else:
                out.append(r"\r")
        else:
            literal.append(ch)
    if literal:
        out.append(f"'{''.join(literal)}'")
    return "".join(out)


def quote_tmux_cmd(argv: Sequence[str]) -> str:
    """Render *argv* as one ``cmd-parse.y`` command string."""
    return " ".join(quote_tmux_cmd_arg(token) for token in argv)


def split_command_chain(
    command_args: Sequence[str],
) -> tuple[tuple[str, ...], ...]:
    r"""Split CLI *command_args* at unescaped trailing ``;`` command boundaries.

    Examples
    --------
    >>> split_command_chain(("display-message", "-p", "a", ";", "list-sessions"))
    (('display-message', '-p', 'a'), ('list-sessions',))
    >>> split_command_chain(("display-message", "-p", r"a\;", ";"))
    (('display-message', '-p', 'a;'),)
    """
    groups: list[tuple[str, ...]] = []
    current: list[str] = []
    for token in command_args:
        if token.endswith(r"\;"):
            current.append(f"{token[:-2]};")
        elif token.endswith(";"):
            if token != ";":
                current.append(token[:-1])
            if current:
                groups.append(tuple(current))
                current = []
        else:
            current.append(token)
    if current:
        groups.append(tuple(current))
    return tuple(groups)


def flatten_commands(commands: Sequence[Sequence[str]]) -> tuple[str, ...]:
    """Flatten command tuples back into ``;``-separated CLI tokens."""
    out: list[str] = []
    for index, group in enumerate(commands):
        if index > 0:
            out.append(";")
        out.extend(escape_trailing_separator(tok) for tok in group)
    return tuple(out)


@dataclasses.dataclass(frozen=True, slots=True)
class CompatTmuxRequest:
    """Transport-neutral tmux invocation request matching ``TmuxEngine``.

    Attributes
    ----------
    commands : tuple[tuple[str, ...], ...]
        Sequence of tmux subcommand token tuples split on ``;``.
    client_args : tuple[str, ...]
        Leading tmux client flags (such as ``-S``, ``-L``, ``-f``).
    stdin : bytes | None
        Optional standard input payload.
    timeout : float | None
        Optional wall-clock timeout in seconds.
    env : Mapping[str, str] | None
        Delta environment variables overlaid onto the client process.
    inherit_env : bool
        Whether the client inherits the ambient process environment.
    cwd : pathlib.Path | None
        Optional working directory for the client process.
    daemon_guard : object
        Optional daemon-incarnation guard metadata.
    tmux_bin : str | None
        Optional explicit path to the ``tmux`` executable.
    """

    commands: tuple[tuple[str, ...], ...]
    client_args: tuple[str, ...] = ()
    stdin: bytes | None = None
    timeout: float | None = None
    env: Mapping[str, str] | None = None
    inherit_env: bool = True
    cwd: pathlib.Path | None = None
    daemon_guard: object = None
    tmux_bin: str | None = None
    _check_socket_path: bool = False

    @property
    def command_args(self) -> tuple[str, ...]:
        """Flattened CLI subcommand tokens with ``;`` command separators."""
        return flatten_commands(self.commands)

    @property
    def subcommand(self) -> str:
        """Primary tmux subcommand name, or ``""`` when ``commands`` is empty."""
        return self.commands[0][0] if self.commands and self.commands[0] else ""


class SupportsEngineResult(t.Protocol):
    """Result shape returned by a synchronous ``TmuxEngine``."""

    @property
    def stdout(self) -> bytes | str | Sequence[str]: ...

    @property
    def stderr(self) -> bytes | str | Sequence[str]: ...

    @property
    def returncode(self) -> int: ...


@t.runtime_checkable
class SupportsTmuxEngine(t.Protocol):
    """Runtime-checkable protocol for pluggable ``Server.engine`` transports."""

    def execute(
        self,
        request: CompatTmuxRequest,
    ) -> SupportsEngineResult | tmux_cmd: ...


@t.runtime_checkable
class _ExtendedCmdCallable(t.Protocol):
    def __call__(
        self,
        cmd: str,
        *args: CmdArg,
        **kwargs: object,
    ) -> tmux_cmd: ...


class _CmdSignatureSpec(t.NamedTuple):
    has_var_kw: bool
    accepts_target: bool
    accepts_timeout: bool
    accepts_env: bool
    accepts_cwd: bool
    accepts_client_args: bool


@functools.lru_cache(maxsize=64)
def _inspect_cmd_signature(raw_callable: object) -> _CmdSignatureSpec:
    """Inspect and cache parameter support on an overridden ``Server.cmd``."""
    if not callable(raw_callable):
        return _CmdSignatureSpec(False, False, False, False, False, False)
    try:
        params = inspect.signature(raw_callable).parameters
    except (TypeError, ValueError):
        return _CmdSignatureSpec(False, False, False, False, False, False)

    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())

    def accepts(name: str, *, explicit_only: bool = False) -> bool:
        param = params.get(name)
        if param is not None and param.kind in {
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        }:
            return True
        return False if explicit_only else has_var_kw

    return _CmdSignatureSpec(
        has_var_kw=has_var_kw,
        accepts_target=accepts("target"),
        accepts_timeout=accepts("timeout", explicit_only=True),
        accepts_env=accepts("env"),
        accepts_cwd=accepts("cwd"),
        accepts_client_args=accepts("client_args"),
    )


def _encode_engine_stream(stream: object) -> tuple[bytes, str]:
    """Normalize an engine stream to ``(raw_bytes, decoded_text)``."""
    if isinstance(stream, bytes):
        text = (
            stream.decode("utf-8", errors="backslashreplace")
            .replace("\r\n", "\n")
            .replace("\r", "\n")
        )
        return stream, text
    if isinstance(stream, str):
        norm = stream.replace("\r\n", "\n").replace("\r", "\n")
        return norm.encode("utf-8", errors="surrogateescape"), norm
    if isinstance(stream, (list, tuple)):
        joined = "\n".join(str(item) for item in stream)
        return joined.encode("utf-8", errors="surrogateescape"), joined
    return b"", ""


def extract_raw_stdout(proc: object) -> bytes:
    """Extract raw stdout bytes from either ``proc.result`` or ``proc._raw_stdout``."""
    result_obj = getattr(proc, "result", None)
    if result_obj is not None:
        result_stdout = getattr(result_obj, "stdout", None)
        if isinstance(result_stdout, bytes):
            return result_stdout
    raw_attr = getattr(proc, "_raw_stdout", None)
    if isinstance(raw_attr, bytes):
        return raw_attr
    if isinstance(raw_attr, str):
        return raw_attr.encode("utf-8", errors="surrogateescape")
    lines_attr = getattr(proc, "stdout", None)
    if isinstance(lines_attr, (list, tuple)):
        return "\n".join(str(line) for line in lines_attr).encode(
            "utf-8",
            errors="surrogateescape",
        )
    return b""


def _server_client_flags(server: Server, *, remote_endpoint: bool = False) -> list[str]:
    """Build client-level flags (``-2``/``-8``, ``-f``, ``-L``/``-S``) for *server*."""
    flags: list[str] = []
    if server.colors is not None:
        if server.colors == 256:
            flags.append("-2")
        elif server.colors == 88:
            flags.append("-8")
        else:
            raise exc.UnknownColorOption
    if server.config_file:
        flags.append(f"-f{server.config_file}")
    if remote_endpoint:
        if server.socket_path is not None:
            flags.append(f"-S{server.socket_path}")
        elif server.socket_name is not None:
            flags.append(f"-L{server.socket_name}")
    else:
        if server.socket_path is not None:
            check_socket_path_length(server.socket_path)
        flags.extend(server._socket_args())
    return flags


def exec_via_engine(
    server: Server,
    engine: SupportsTmuxEngine,
    cmd: str,
    *args: CmdArg,
    target: str | int | None = None,
    effective_timeout: float | None = None,
    validated_env: Mapping[str, str] | None = None,
    inherit_env: bool = True,
    validated_cwd: StrPath | None = None,
    client_args: Sequence[str] = (),
) -> tmux_cmd:
    """Execute one command chain via ``server.engine.execute(request)``."""
    is_remote = getattr(engine, "endpoint", None) is not None
    server_flags = _server_client_flags(server, remote_endpoint=is_remote)
    has_bound_connection = getattr(engine, "connection", None) is not None
    req_client_args = (
        tuple(str(flag) for flag in client_args)
        if has_bound_connection
        else (*server_flags, *(str(flag) for flag in client_args))
    )
    tail: tuple[str, ...] = (
        (cmd, "-t", str(target), *(str(a) for a in args))
        if target is not None
        else (cmd, *(str(a) for a in args))
    )
    commands = split_command_chain(tail)
    cwd_path = pathlib.Path(validated_cwd) if validated_cwd is not None else None
    request = CompatTmuxRequest(
        commands=commands,
        client_args=req_client_args,
        timeout=effective_timeout,
        env=validated_env,
        inherit_env=inherit_env,
        cwd=cwd_path,
        tmux_bin=server.tmux_bin,
    )
    raw = engine.execute(request)
    if inspect.isawaitable(raw):
        close_coro = getattr(raw, "close", None)
        if callable(close_coro):
            close_coro()
        msg = "Asynchronous engine cannot be used with synchronous Server methods"
        raise exc.TmuxTransportError(msg)
    if isinstance(raw, tmux_cmd):
        return raw

    raw_argv = getattr(raw, "argv", None) or getattr(raw, "cmd", None)
    argv: tuple[str, ...] = (
        tuple(str(tok) for tok in raw_argv)
        if isinstance(raw_argv, (list, tuple))
        else (server.tmux_bin or "tmux", *server_flags, *client_args, *tail)
    )
    returncode = int(getattr(raw, "returncode", 0) or 0)
    raw_out_bytes, _ = _encode_engine_stream(getattr(raw, "stdout", b""))
    raw_err_bytes, _ = _encode_engine_stream(getattr(raw, "stderr", b""))
    return tmux_cmd._from_completed(
        argv=argv,
        raw_stdout=raw_out_bytes,
        raw_stderr=raw_err_bytes,
        returncode=returncode,
    )


def exec_server_cmd(
    server: Server,
    cmd: str,
    *args: CmdArg,
    target: str | int | None = None,
    timeout: float | _UnsetType | None = _UNSET,
    env: Mapping[str, str] | None = None,
    inherit_env: bool = True,
    scrub_tmux_env: bool = False,
    cwd: StrPath | None = None,
    client_args: Sequence[str] = (),
) -> tmux_cmd:
    """Dispatch a server command across custom ``cmd``, ``engine``, or subprocess."""
    from libtmux.server import (
        _ensure_server_cmd_supports_timeout,
        _server_cmd_is_overridden,
    )

    validated_env = _validate_environment_mapping(env)
    validated_cwd = _validate_cwd(cwd)

    if _server_cmd_is_overridden(server):
        if timeout is not _UNSET or server._timeout is not None:
            _ensure_server_cmd_supports_timeout(server)
        effective_timeout = _resolve_timeout(timeout, server._timeout)
        bound_cmd = server.cmd
        cache_key = getattr(bound_cmd, "__func__", bound_cmd)
        spec = _inspect_cmd_signature(cache_key)

        eff_args: list[CmdArg] = list(args)
        eff_target: str | int | None = target
        if target is not None and not spec.accepts_target:
            eff_args = ["-t", str(target), *eff_args]
            eff_target = None

        pass_timeout = timeout is not _UNSET and (
            spec.accepts_timeout or (effective_timeout is not None and spec.has_var_kw)
        )
        pass_env = validated_env is not None and spec.accepts_env
        pass_cwd = validated_cwd is not None and spec.accepts_cwd
        pass_client = bool(client_args) and spec.accepts_client_args

        kw: dict[str, object] = {}
        if eff_target is not None:
            kw["target"] = eff_target
        if pass_timeout:
            kw["timeout"] = effective_timeout
        if pass_env:
            kw["env"] = validated_env
        if pass_cwd:
            kw["cwd"] = validated_cwd
        if pass_client:
            kw["client_args"] = tuple(client_args)
        assert isinstance(bound_cmd, _ExtendedCmdCallable)
        return bound_cmd(cmd, *eff_args, **kw)

    effective_timeout = _resolve_timeout(timeout, server._timeout)
    engine = server.engine
    if engine is not None:
        return exec_via_engine(
            server,
            engine,
            cmd,
            *args,
            target=target,
            effective_timeout=effective_timeout,
            validated_env=validated_env,
            inherit_env=inherit_env,
            validated_cwd=validated_cwd,
            client_args=client_args,
        )

    svr_args: list[StrPath | int] = [*client_args, *server._socket_args(), cmd]
    if server.config_file:
        svr_args.insert(0, f"-f{server.config_file}")
    if server.colors is not None:
        if server.colors == 256:
            svr_args.insert(0, "-2")
        elif server.colors == 88:
            svr_args.insert(0, "-8")
        else:
            raise exc.UnknownColorOption

    cmd_args: list[StrPath | int] = (
        ["-t", str(target), *args] if target is not None else [*args]
    )
    return common.tmux_cmd(
        *svr_args,
        *cmd_args,
        tmux_bin=server.tmux_bin,
        timeout=effective_timeout,
        env=validated_env,
        inherit_env=inherit_env,
        scrub_tmux_env=scrub_tmux_env,
        cwd=validated_cwd,
    )


def resolve_server_tmux_version(
    server: Server,
    *,
    version_getter: t.Callable[..., object] | None = None,
) -> str:
    """Resolve the format-schema tmux version for *server*."""
    from libtmux.server import _server_cmd_is_overridden

    getter = common.get_version if version_getter is None else version_getter
    engine = server.engine
    if engine is not None:
        version_fn = getattr(engine, "tmux_version", None)
        if callable(version_fn):
            raw = version_fn()
            if isinstance(raw, str) and raw:
                if raw == "master":
                    return f"{common.TMUX_MAX_VERSION}-master"
                cleaned = re.sub(r"[a-z-]", "", raw)
                return cleaned or common.TMUX_MIN_VERSION
        return common.TMUX_MIN_VERSION

    if _server_cmd_is_overridden(server):
        if server.tmux_bin is not None and shutil.which(server.tmux_bin) is None:
            return common.TMUX_MIN_VERSION
        try:
            return str(getter(tmux_bin=server.tmux_bin))
        except (exc.TmuxCommandNotFound, exc.LibTmuxException, OSError):
            return common.TMUX_MIN_VERSION

    return str(getter(tmux_bin=server.tmux_bin))


class ReceiptProbe(t.NamedTuple):
    """Server generation metadata captured atomically alongside creation.

    Attributes
    ----------
    server_pid : int
        PID of the tmux server process.
    server_start_time : int
        Epoch start timestamp of the tmux server process.
    owner_generation : str
        32-hex ``@libtmux_owner_generation`` option value on the server.
    socket_path : str | None
        Socket path reported by ``#{socket_path}``, or ``None``.
    """

    server_pid: int
    server_start_time: int
    owner_generation: str
    socket_path: str | None


def make_receipt_probe_args(candidate_token: str) -> tuple[str, ...]:
    """Return ``;``-chained tmux arguments stamping and reading owner generation."""
    return (
        ";",
        "set-option",
        "-soq",
        OWNER_GENERATION_OPTION,
        candidate_token,
        ";",
        "display-message",
        "-p",
        (
            f"{_RECEIPT_PROBE_PREFIX}#{{pid}}:#{{start_time}}:"
            f"#{{{OWNER_GENERATION_OPTION}}}:#{{socket_path}}"
        ),
    )


def extract_receipt_probe(
    stdout: list[str],
) -> tuple[list[str], ReceiptProbe | None]:
    """Split trailing receipt probe output off *stdout* when present."""
    if not stdout or not stdout[-1].startswith(_RECEIPT_PROBE_PREFIX):
        return stdout, None
    payload = stdout[-1][len(_RECEIPT_PROBE_PREFIX) :]
    remaining = stdout[:-1]
    parts = payload.split(":", 3)
    if (
        len(parts) != 4
        or not parts[0].isascii()
        or not parts[0].isdecimal()
        or int(parts[0]) <= 0
        or not parts[1].isascii()
        or not parts[1].isdecimal()
        or not is_valid_owner_generation(parts[2])
    ):
        return remaining, None
    return (
        remaining,
        ReceiptProbe(
            server_pid=int(parts[0]),
            server_start_time=int(parts[1]),
            owner_generation=parts[2],
            socket_path=parts[3] or None,
        ),
    )


class StartupProbeResult(t.NamedTuple):
    """Atomic result of :func:`connect_or_start_probe`.

    Attributes
    ----------
    created : bool
        ``True`` when this invocation forked the tmux server.
    socket_path : str | None
        Resolved socket path or remote endpoint.
    server_pid : int
        PID of the running tmux server.
    server_start_time : int
        Epoch start timestamp of the running tmux server.
    owner_generation : str | None
        32-hex ``@libtmux_owner_generation`` token, or ``None`` on legacy hooks.
    """

    created: bool
    socket_path: str | None
    server_pid: int
    server_start_time: int
    owner_generation: str | None


def connect_or_start_probe(
    server: Server,
    *,
    timeout: float | _UnsetType | None = _UNSET,
) -> StartupProbeResult:
    """Connect to an existing tmux server or start one with ``exit-empty off``.

    Passes a single delta variable ``_LIBTMUX_START_<nonce>`` in the starting
    client's environment. In tmux's ``server_start`` (``server.c``), only the
    client that forks the server copies its environment into ``global_environ``;
    later clients populate ``c->environ``, which ``if-shell -F`` does not read.
    Pre-existing CLI servers keep their ``exit-empty`` setting untouched and
    report ``created=False``.
    """
    from libtmux.server import _server_cmd_is_overridden

    if timeout is not _UNSET and timeout is not None:
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
            msg = "timeout must be a float, int, or None"
            raise TypeError(msg)
        _validate_timeout(float(timeout))

    nonce = secrets.token_hex(16)
    proof_key = f"_LIBTMUX_START_{nonce}"
    gen_token = secrets.token_hex(16)

    created_branch = " ; ".join(
        (
            quote_tmux_cmd(("set-environment", "-gu", proof_key)),
            quote_tmux_cmd(("set-option", "-sq", "exit-empty", "off")),
            quote_tmux_cmd(("set-option", "-soq", OWNER_GENERATION_OPTION, gen_token)),
            quote_tmux_cmd(
                (
                    "display-message",
                    "-p",
                    (
                        "created|#{pid}|#{start_time}|"
                        f"#{{{OWNER_GENERATION_OPTION}}}|#{{socket_path}}"
                    ),
                )
            ),
        )
    )
    existing_branch = " ; ".join(
        (
            quote_tmux_cmd(("set-option", "-soq", OWNER_GENERATION_OPTION, gen_token)),
            quote_tmux_cmd(
                (
                    "display-message",
                    "-p",
                    (
                        "existing|#{pid}|#{start_time}|"
                        f"#{{{OWNER_GENERATION_OPTION}}}|#{{socket_path}}"
                    ),
                )
            ),
        )
    )

    proc = exec_server_cmd(
        server,
        "start-server",
        ";",
        "if-shell",
        "-F",
        f"#{{==:#{{{proof_key}}},{nonce}}}",
        created_branch,
        existing_branch,
        timeout=timeout,
        env={proof_key: nonce},
        inherit_env=True,
        scrub_tmux_env=bool(
            server.socket_path is not None or server.socket_name is not None
        ),
    )
    common.raise_if_stderr(proc, "start-server")
    if proc.returncode:
        msg = f"start-server exited with status {proc.returncode}"
        raise exc.LibTmuxException(msg, subcommand="start-server")

    if not proc.stdout and _server_cmd_is_overridden(server):
        return StartupProbeResult(
            created=False,
            socket_path=(
                str(server.socket_path) if server.socket_path is not None else None
            ),
            server_pid=0,
            server_start_time=0,
            owner_generation=None,
        )

    raw_payload = "\n".join(proc.stdout)
    fields = raw_payload.split("|", 4) if raw_payload else []
    if (
        len(fields) != 5
        or fields[0] not in {"created", "existing"}
        or not fields[1].isascii()
        or not fields[1].isdecimal()
        or int(fields[1]) <= 0
        or not fields[2].isascii()
        or not fields[2].isdecimal()
        or not is_valid_owner_generation(fields[3])
    ):
        msg = "start-server returned malformed startup identity"
        raise exc.LibTmuxException(msg, subcommand="start-server")

    engine = server.engine
    endpoint_raw = getattr(engine, "endpoint", None) if engine is not None else None
    endpoint_str = endpoint_raw if isinstance(endpoint_raw, str) else None
    socket_path = fields[4] or (
        str(server.socket_path) if server.socket_path is not None else endpoint_str
    )
    return StartupProbeResult(
        created=(fields[0] == "created"),
        socket_path=socket_path,
        server_pid=int(fields[1]),
        server_start_time=int(fields[2]),
        owner_generation=fields[3],
    )
