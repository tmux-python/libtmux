"""Deterministic fail-closed tape recording and replay for :mod:`libtmux.test`."""

from __future__ import annotations

import hashlib
import json
import typing as t
from collections.abc import Iterable, Iterator, Mapping, Sequence

from libtmux import exc
from libtmux.engine import TmuxRequest, TmuxResult

__all__ = (
    "Exchange",
    "ReplayEngine",
    "SerializedExchange",
    "SerializedTape",
    "Tape",
)


class SerializedExchange(t.TypedDict, total=False):
    """JSON-serializable representation of one recorded :class:`Exchange`."""

    commands: t.Required[Sequence[Sequence[str]]]
    request_sha256: str
    argv: Sequence[str]
    stdout: str | bytes | Sequence[int]
    stderr: str | bytes | Sequence[int]
    returncode: int


class SerializedTape(t.TypedDict, total=False):
    """JSON-serializable tape produced by :meth:`RecordingEngine.to_dict`."""

    tmux_version: str | None
    exchanges: Sequence[SerializedExchange]


def _request_digest(request: TmuxRequest) -> str:
    """Identify the explicit inputs, without persisting stdin or environment values."""
    guard = request.daemon_guard
    inputs = (
        request.command_args,
        request.client_args,
        hashlib.sha256(request.stdin).hexdigest()
        if request.stdin is not None
        else None,
        sorted(request.env.items()) if request.env is not None else None,
        request.inherit_env,
        str(request.cwd) if request.cwd is not None else None,
        request.tmux_bin,
        request.timeout,
        (guard.pid, guard.start_time) if guard is not None else None,
    )
    return hashlib.sha256(
        json.dumps(inputs, separators=(",", ":")).encode()
    ).hexdigest()


def _serialize_bytes(data: bytes) -> str | list[int]:
    """Retain readable UTF-8 and encode other byte sequences as JSON integers."""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return list(data)


class Exchange(t.NamedTuple):
    """A recorded command tuple and its raw-byte :class:`~libtmux.engine.TmuxResult`.

    Attributes
    ----------
    commands : tuple[tuple[str, ...], ...]
        Recorded command tuples from :attr:`~libtmux.engine.TmuxRequest.commands`.
    result : TmuxResult
        Recorded raw-byte outcome.
    request_sha256 : str or None
        Digest of the explicit request arguments and execution options. A
        hand-written exchange without a digest uses the request defaults.
    """

    commands: tuple[tuple[str, ...], ...]
    result: TmuxResult
    request_sha256: str | None = None

    @classmethod
    def from_request(cls, request: TmuxRequest, result: TmuxResult) -> Exchange:
        """Script a reply with the request's exact arguments and execution options."""
        return cls(request.commands, result, _request_digest(request))

    def to_dict(self) -> SerializedExchange:
        """Encode this exchange for JSON storage."""
        entry: SerializedExchange = {
            "commands": [list(cmd) for cmd in self.commands],
            "argv": list(self.result.argv),
            "stdout": _serialize_bytes(self.result.stdout),
            "stderr": _serialize_bytes(self.result.stderr),
            "returncode": self.result.returncode,
        }
        if self.request_sha256 is not None:
            entry["request_sha256"] = self.request_sha256
        return entry


Tape: t.TypeAlias = (
    "Sequence[Exchange] | Mapping[tuple[tuple[str, ...], ...], TmuxResult]"
)


class ReplayEngine:
    r"""Replay recorded tmux exchanges offline, failing closed on unscripted calls.

    Parameters
    ----------
    tape : Tape
        Sequence of :class:`Exchange` entries or mapping from command tuples to
        :class:`~libtmux.engine.TmuxResult`.
    tmux_version : str, optional
        Tmux version reported to version-gated format builders.
    endpoint : str, optional
        Simulated transport endpoint.

    Examples
    --------
    >>> from libtmux.engine import TmuxResult
    >>> from libtmux.server import Server as TmuxServer
    >>> from libtmux.test import Exchange, ReplayEngine
    >>> tape = [
    ...     Exchange(
    ...         commands=(("display-message", "-p", "hi"),),
    ...         result=TmuxResult(
    ...             argv=("tmux", "display-message", "-p", "hi"),
    ...             stdout=b"hi\n",
    ...         ),
    ...     )
    ... ]
    >>> replay = ReplayEngine(tape, tmux_version="3.8")
    >>> srv = TmuxServer(socket_name="replay", engine=replay)
    >>> srv.cmd("display-message", "-p", "hi").stdout
    ['hi']
    """

    def __init__(
        self,
        tape: Tape,
        *,
        tmux_version: str | None = None,
        endpoint: str | None = None,
    ) -> None:
        exchanges: Iterable[Exchange] = (
            (Exchange(cmds, res) for cmds, res in tape.items())
            if isinstance(tape, Mapping)
            else tape
        )
        self._answers: dict[
            tuple[tuple[str, ...], ...], dict[str, list[TmuxResult]]
        ] = {}
        for exchange in exchanges:
            key = exchange.request_sha256
            if key is None:
                if exchange.commands:
                    default = TmuxRequest(commands=exchange.commands)
                else:
                    # Older JSON tapes stored client-only flags in the result argv.
                    default = TmuxRequest.from_args(*exchange.result.argv[1:])
                key = _request_digest(default)
            answers = self._answers.setdefault(exchange.commands, {})
            answers.setdefault(key, []).append(exchange.result)
        self._served: dict[tuple[tuple[tuple[str, ...], ...], str], int] = {}
        self._tmux_version = tmux_version
        self._endpoint = endpoint
        self.requests: list[TmuxRequest] = []

    @property
    def endpoint(self) -> str | None:
        """Simulated transport endpoint."""
        return self._endpoint

    def tmux_version(self) -> str | None:
        """Return the tmux version the tape was recorded against."""
        return self._tmux_version

    @classmethod
    def from_dict(cls, data: SerializedTape) -> ReplayEngine:
        """Rebuild a :class:`ReplayEngine` from a JSON-compatible dictionary."""
        entries: list[Exchange] = []
        for entry in data.get("exchanges", ()):
            raw_cmds = entry["commands"]
            cmds = tuple(tuple(str(tok) for tok in cmd) for cmd in raw_cmds)
            stdout_raw = entry.get("stdout", "")
            stderr_raw = entry.get("stderr", "")
            stdout_b = (
                stdout_raw.encode("utf-8")
                if isinstance(stdout_raw, str)
                else bytes(stdout_raw)
            )
            stderr_b = (
                stderr_raw.encode("utf-8")
                if isinstance(stderr_raw, str)
                else bytes(stderr_raw)
            )
            entries.append(
                Exchange(
                    commands=cmds,
                    request_sha256=entry.get("request_sha256"),
                    result=TmuxResult(
                        argv=tuple(str(x) for x in entry.get("argv", ("tmux",))),
                        stdout=stdout_b,
                        stderr=stderr_b,
                        returncode=int(entry.get("returncode", 0)),
                    ),
                )
            )
        return cls(entries, tmux_version=data.get("tmux_version"))

    def execute(self, request: TmuxRequest) -> TmuxResult:
        """Return the recorded answer or raise :exc:`~libtmux.exc.UnscriptedCommand`."""
        key = _request_digest(request)
        answers = self._answers.get(request.commands, {}).get(key)
        if not answers:
            hint = (
                f"tape recorded on tmux {self._tmux_version}"
                if self._tmux_version
                else None
            )
            raise exc.UnscriptedCommand(request.commands, hint)

        answer_key = (request.commands, key)
        served = self._served.get(answer_key, 0)
        if served < len(answers):
            self._served[answer_key] = served + 1
            self.requests.append(request)
            return answers[served]

        if len(answers) == 1:
            self.requests.append(request)
            return answers[0]

        hint = (
            f"answered {len(answers)} times while recording, "
            f"asked {served + 1} times now"
        )
        raise exc.UnscriptedCommand(request.commands, hint)

    def execute_batch(self, requests: Sequence[TmuxRequest]) -> list[TmuxResult]:
        """Execute *requests* in order against the recorded tape."""
        return [self.execute(req) for req in requests]

    def __contains__(self, commands: object) -> bool:
        """Return ``True`` when *commands* has at least one recorded answer."""
        return commands in self._answers

    def __len__(self) -> int:
        """Return the count of distinct recorded command keys."""
        return len(self._answers)

    def __iter__(self) -> Iterator[tuple[tuple[str, ...], ...]]:
        """Iterate distinct recorded command keys."""
        return iter(self._answers)
