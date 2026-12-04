"""In-memory and recording test engines for :mod:`libtmux.test`."""

from __future__ import annotations

import typing as t

from libtmux._internal.protocols import (
    ClientProcess,
    HasConnection,
    SupportsBatchExecution,
    SupportsCommandLine,
    SupportsConnection,
    SupportsSpawnClient,
    SupportsTmuxVersion,
)
from libtmux.engine import TmuxEngine, TmuxRequest, TmuxResult
from libtmux.test.replay import Exchange, SerializedTape, _request_digest

if t.TYPE_CHECKING:
    from libtmux._internal.connection import ServerConnection

__all__ = ("FakeEngine", "RecordingEngine")


class FakeEngine:
    r"""In-memory :class:`~libtmux.engine.TmuxEngine` double needing no ``tmux``.

    Responses may be queued FIFO via :meth:`enqueue`, keyed by subcommand via
    ``responses``, or computed dynamically via ``responder``.

    Parameters
    ----------
    stdout : bytes or str
        Default standard output returned when no queued or subcommand response
        matches.
    stderr : bytes or str
        Default standard error.
    returncode : int
        Default exit status.
    endpoint : str, optional
        Simulated transport endpoint (defaults to ``None``).
    tmux_version : str, optional
        Simulated tmux release reported to version-gated callers.
    responder : callable, optional
        Custom ``(TmuxRequest) -> TmuxResult`` callback.

    Examples
    --------
    >>> from libtmux.engine import TmuxEngine, TmuxRequest
    >>> from libtmux.test import FakeEngine
    >>> fake = FakeEngine(stdout=b"$1\n")
    >>> isinstance(fake, TmuxEngine)
    True
    >>> fake.execute(TmuxRequest.from_args("list-sessions")).stdout
    b'$1\n'
    >>> len(fake.requests)
    1
    """

    def __init__(
        self,
        *,
        stdout: bytes | str = b"",
        stderr: bytes | str = b"",
        returncode: int = 0,
        endpoint: str | None = None,
        tmux_version: str | None = None,
        responder: t.Callable[[TmuxRequest], TmuxResult] | None = None,
    ) -> None:
        self._default_stdout = (
            stdout.encode("utf-8") if isinstance(stdout, str) else stdout
        )
        self._default_stderr = (
            stderr.encode("utf-8") if isinstance(stderr, str) else stderr
        )
        self._default_returncode = returncode
        self._endpoint = endpoint
        self._tmux_version = tmux_version
        self._responder = responder
        self._queue: list[TmuxResult | BaseException] = []
        self.requests: list[TmuxRequest] = []
        self.batches: list[tuple[TmuxRequest, ...]] = []

    @property
    def endpoint(self) -> str | None:
        """Simulated transport endpoint."""
        return self._endpoint

    def tmux_version(self) -> str | None:
        """Return the simulated tmux version string, or ``None``."""
        return self._tmux_version

    def enqueue(
        self,
        *,
        stdout: bytes | str = b"",
        stderr: bytes | str = b"",
        returncode: int = 0,
        error: BaseException | None = None,
    ) -> None:
        """Append a canned response or exception to the FIFO queue."""
        if error is not None:
            self._queue.append(error)
            return
        out_b = stdout.encode("utf-8") if isinstance(stdout, str) else stdout
        err_b = stderr.encode("utf-8") if isinstance(stderr, str) else stderr
        self._queue.append(
            TmuxResult(
                argv=("fake-tmux",),
                stdout=out_b,
                stderr=err_b,
                returncode=returncode,
            )
        )

    def execute(self, request: TmuxRequest) -> TmuxResult:
        """Record *request* and return the next canned or default result."""
        self.requests.append(request)
        flat = request.command_args
        argv = ("fake-tmux", *request.client_args, *flat)
        if self._queue:
            item = self._queue.pop(0)
            if isinstance(item, BaseException):
                raise item
            return TmuxResult(
                argv=argv,
                stdout=item.stdout,
                stderr=item.stderr,
                returncode=item.returncode,
            )
        if self._responder is not None:
            return self._responder(request)
        return TmuxResult(
            argv=argv,
            stdout=self._default_stdout,
            stderr=self._default_stderr,
            returncode=self._default_returncode,
        )

    def execute_batch(self, requests: t.Sequence[TmuxRequest]) -> list[TmuxResult]:
        """Record batch grouping and execute *requests* in order."""
        self.batches.append(tuple(requests))
        return [self.execute(req) for req in requests]


class RecordingEngine:
    """Pass-through wrapper recording requests and results around a live engine.

    Preserves ``inner.execute_batch`` so pipelined batching behavior can be
    asserted without serializing requests.
    """

    def __init__(self, inner: TmuxEngine) -> None:
        self._inner = inner
        self.requests: list[TmuxRequest] = []
        self.results: list[TmuxResult] = []
        self._exchanges: list[Exchange] = []
        self.batches: list[tuple[TmuxRequest, ...]] = []

    @property
    def inner(self) -> TmuxEngine:
        """Wrapped engine."""
        return self._inner

    @property
    def endpoint(self) -> str | None:
        """Wrapped engine endpoint."""
        return self._inner.endpoint

    @property
    def connection(self) -> ServerConnection:
        """Wrapped engine connection when supported."""
        if isinstance(self._inner, HasConnection):
            return self._inner.connection
        msg = f"{type(self._inner).__name__} has no connection attribute"
        raise AttributeError(msg)

    def with_connection(self, connection: ServerConnection) -> RecordingEngine:
        """Rebind the wrapped engine while keeping this recorder's log lists."""
        if not isinstance(self._inner, SupportsConnection):
            msg = f"{type(self._inner).__name__} does not support with_connection()"
            raise TypeError(msg)
        rebound = self._inner.with_connection(connection)
        clone = RecordingEngine(rebound)
        clone.requests = self.requests
        clone.results = self.results
        clone._exchanges = self._exchanges
        clone.batches = self.batches
        return clone

    def command_line(self, request: TmuxRequest) -> tuple[str, ...]:
        """Forward argv rendering when the inner engine supports it."""
        if isinstance(self._inner, SupportsCommandLine):
            return self._inner.command_line(request)
        return (
            "tmux",
            *request.client_args,
            *request.command_args,
        )

    def tmux_version(self) -> str | None:
        """Forward tmux version query when the inner engine supports it."""
        if isinstance(self._inner, SupportsTmuxVersion):
            return self._inner.tmux_version()
        return None

    def spawn_client(self, request: TmuxRequest) -> ClientProcess:
        """Forward non-blocking client spawn when the inner engine supports it."""
        if not isinstance(self._inner, SupportsSpawnClient):
            msg = f"{type(self._inner).__name__} does not support spawn_client()"
            raise TypeError(msg)
        return self._inner.spawn_client(request)

    def _record(self, request: TmuxRequest, key: str, result: TmuxResult) -> None:
        self.results.append(result)
        self._exchanges.append(
            Exchange(
                request.commands,
                TmuxResult(
                    argv=result.argv,
                    stdout=result.stdout,
                    stderr=result.stderr,
                    returncode=result.returncode,
                ),
                key,
            )
        )

    def execute(self, request: TmuxRequest) -> TmuxResult:
        """Record the request and pair the returned result with that call."""
        key = _request_digest(request)
        self.requests.append(request)
        result = self._inner.execute(request)
        self._record(request, key, result)
        return result

    def execute_batch(self, requests: t.Sequence[TmuxRequest]) -> list[TmuxResult]:
        """Record completed exchanges from a batch in result order."""
        batch = tuple(requests)
        self.batches.append(batch)
        if isinstance(self._inner, SupportsBatchExecution):
            keys = [_request_digest(request) for request in batch]
            self.requests.extend(batch)
            results = self._inner.execute_batch(batch)
            if len(results) != len(batch):
                msg = "engine returned a different number of results than requests"
                raise ValueError(msg)
            for request, key, result in zip(batch, keys, results, strict=True):
                self._record(request, key, result)
            return results
        return [self.execute(req) for req in batch]

    @property
    def tape(self) -> tuple[Exchange, ...]:
        """Completed exchanges, in the order their replies were recorded."""
        return tuple(self._exchanges)

    def to_dict(self) -> SerializedTape:
        """Serialize recorded exchanges into a JSON-compatible dictionary."""
        tmux_ver = (
            self._inner.tmux_version()
            if isinstance(self._inner, SupportsTmuxVersion)
            else None
        )
        return {
            "tmux_version": tmux_ver,
            "exchanges": [exchange.to_dict() for exchange in self.tape],
        }
