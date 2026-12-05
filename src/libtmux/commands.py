"""Typed command descriptors and native tmux command chains.

libtmux.commands
~~~~~~~~~~~~~~~~

Attach a :class:`CommandSpec` to wrapper methods via :func:`command` so normal
method calls keep their runtime behavior and static types while ``.as_command``
produces structured :class:`CommandCall` vectors for :class:`CommandChain`.
"""

from __future__ import annotations

import functools
import inspect
import typing as t
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from libtmux import exc
from libtmux._internal.invocation import (
    MAX_PACKED_ARGV_BYTES,
    MAX_PACKED_ARGV_COUNT,
    check_packed_argv_limits,
    flatten_commands,
)
from libtmux._internal.protocols import SupportsTmuxVersion
from libtmux._internal.support.capabilities import supports_interval

if t.TYPE_CHECKING:
    from typing import Self

    from libtmux.common import tmux_cmd
    from libtmux.server import Server

__all__ = (
    "BoundCommandMethod",
    "CommandCall",
    "CommandChain",
    "CommandChainResult",
    "CommandDescriptor",
    "CommandErrorPolicy",
    "CommandRefreshPolicy",
    "CommandReturnPolicy",
    "CommandSafety",
    "CommandScope",
    "CommandSpec",
    "command",
    "iter_commands",
)

CommandScope: t.TypeAlias = t.Literal["server", "session", "window", "pane"]
CommandSafety: t.TypeAlias = t.Literal["read", "mutate", "destroy"]
CommandReturnPolicy: t.TypeAlias = t.Literal["none", "self", "stdout"]
CommandRefreshPolicy: t.TypeAlias = t.Literal["none", "after_success"]
CommandErrorPolicy: t.TypeAlias = t.Literal["stderr", "stderr_or_exit"]

_OwnerT = t.TypeVar("_OwnerT")
_OwnerT_co = t.TypeVar("_OwnerT_co", covariant=True)
_P = t.ParamSpec("_P")
_R_co = t.TypeVar("_R_co", covariant=True)


@t.runtime_checkable
class _HasServer(t.Protocol):
    @property
    def server(self) -> Server: ...


@t.runtime_checkable
class _Refreshable(t.Protocol):
    def refresh(self) -> None: ...


def _resolve_server(owner: object) -> Server:
    """Resolve the owning :class:`~libtmux.Server` without circular imports."""
    if isinstance(owner, _HasServer):
        return owner.server
    from libtmux.server import Server

    if isinstance(owner, Server):
        return owner
    msg = f"{type(owner).__name__} is not bound to a libtmux Server"
    raise TypeError(msg)


def _check_command_version(server: Server, spec: CommandSpec) -> None:
    """Verify ``spec.since`` against *server* before dispatching a chain."""
    if spec.since is None:
        return
    cached = getattr(server, "_cached_capabilities", None)
    if cached is not None:
        if not supports_interval(cached.version, since=spec.since):
            msg = f"{spec.name} requires tmux {spec.since}+ (observed {cached.version})"
            raise exc.VersionTooLow(msg)
        return
    engine = server.engine
    if isinstance(engine, SupportsTmuxVersion):
        version = engine.tmux_version()
        if version is not None:
            if not supports_interval(version, since=spec.since):
                msg = f"{spec.name} requires tmux {spec.since}+ (observed {version})"
                raise exc.VersionTooLow(msg)
            return
    from libtmux.common import has_gte_version

    if not has_gte_version(spec.since, tmux_bin=server.tmux_bin):
        msg = f"{spec.name} requires tmux {spec.since}+"
        raise exc.VersionTooLow(msg)


@dataclass(frozen=True, slots=True)
class CommandSpec:
    """Declarative metadata describing a wrapper method's tmux command contract.

    Parameters
    ----------
    name : str
        Canonical tmux subcommand name (for example ``"rename-window"``).
    scope : {"server", "session", "window", "pane"}
        Hierarchy level the wrapper operates on.
    chainable : bool, default True
        Whether calls produced from this descriptor may join a
        :class:`CommandChain`.
    safety : {"read", "mutate", "destroy"}, default "mutate"
        Effect classification for callers such as MCP batch routers.
    target : str or None, optional
        Instance attribute holding the tmux target identifier (for example
        ``"window_id"``), or ``None`` when no automatic target flag is added.
    target_flag : str, default "-t"
        Flag preceding the resolved *target* value.
    returns : {"none", "self", "stdout"}, default "none"
        Value projected into :attr:`CommandChainResult.values` after execution.
    refresh : {"none", "after_success"}, default "none"
        Whether :class:`CommandChain` calls ``owner.refresh()`` once all
        batches succeed.
    error_policy : {"stderr", "stderr_or_exit"}, default "stderr_or_exit"
        Failure check applied to batch responses containing this command.
    since : str or None, optional
        Minimum tmux release required by this command, if gated above 3.3a.

    Examples
    --------
    >>> from libtmux.commands import CommandSpec
    >>> spec = CommandSpec(
    ...     name="rename-window",
    ...     scope="window",
    ...     target="window_id",
    ...     returns="self",
    ...     refresh="after_success",
    ... )
    >>> spec.name, spec.chainable
    ('rename-window', True)
    """

    name: str
    scope: CommandScope
    chainable: bool = True
    safety: CommandSafety = "mutate"
    target: str | None = None
    target_flag: str = "-t"
    returns: CommandReturnPolicy = "none"
    refresh: CommandRefreshPolicy = "none"
    error_policy: CommandErrorPolicy = "stderr_or_exit"
    since: str | None = None


@dataclass(frozen=True, slots=True)
class CommandCall(t.Generic[_OwnerT_co, _R_co]):
    r"""Bound, validated tmux command vector ready for :class:`CommandChain`.

    Attributes
    ----------
    spec : CommandSpec
        Descriptor metadata for the originating wrapper method.
    owner : _OwnerT_co
        Bound ``Server``, ``Session``, ``Window``, or ``Pane`` instance.
    server : Server
        Target :class:`~libtmux.Server` that will execute the command.
    argv : tuple[str, ...]
        Structured unescaped tmux command vector starting with ``spec.name``.

    Examples
    --------
    >>> window = session.active_window
    >>> call = window.rename_window.as_command("logs;")
    >>> call.spec.name, call.argv[0], call.argv[-1]
    ('rename-window', 'rename-window', 'logs;')
    >>> call.escaped_argv[-1]
    'logs\\;'
    """

    spec: CommandSpec
    owner: _OwnerT_co
    server: Server
    argv: tuple[str, ...]

    @property
    def escaped_argv(self) -> tuple[str, ...]:
        """Return ``argv`` escaped for a native tmux CLI command vector."""
        return flatten_commands((self.argv,), check_imsg_limits=True)


@dataclass(frozen=True, slots=True)
class CommandChainResult:
    """Completed outcome of :meth:`CommandChain.run`.

    Attributes
    ----------
    calls : tuple[CommandCall[object, object], ...]
        Ordered command calls executed by the chain.
    stdout : tuple[str, ...]
        Aggregated standard-output lines emitted across executed batches.
    batches : int
        Number of bounded tmux client invocations dispatched.
    values : tuple[object, ...]
        Per-call projected return values following each :attr:`CommandSpec.returns`
        policy (``None``, refreshed ``owner``, or ``stdout`` tuple).
    """

    calls: tuple[CommandCall[object, object], ...]
    stdout: tuple[str, ...]
    batches: int
    values: tuple[object, ...]


class CommandChain:
    """Ordered builder and bounded executor for native tmux command sequences.

    tmux stops executing a command sequence at the first command that errors,
    leaving earlier commands in effect. :class:`CommandChain` packs complete
    commands within tmux's ``MSG_COMMAND`` byte (16,364 B) and argument-count
    (1,000) ceilings, stops at the first failing batch without replaying
    earlier batches, and refreshes ``refresh="after_success"`` owners once
    after all batches succeed.

    Parameters
    ----------
    server : Server
        Target :class:`~libtmux.Server`.
    *calls : CommandCall[object, object]
        Initial bound command calls to append in order.

    Examples
    --------
    >>> window = session.active_window
    >>> pane = window.active_pane
    >>> assert pane is not None
    >>> res = (
    ...     server.chain()
    ...     .add(window.rename_window.as_command("chained;"))
    ...     .add(pane.set_title.as_command("worker;"))
    ...     .run()
    ... )
    >>> window.window_name, pane.pane_title, res.batches
    ('chained;', 'worker;', 1)
    """

    def __init__(
        self,
        server: Server,
        *calls: CommandCall[object, object],
    ) -> None:
        self._server = server
        self._calls: list[CommandCall[object, object]] = []
        if calls:
            self.extend(calls)

    @property
    def server(self) -> Server:
        """Target :class:`~libtmux.Server`."""
        return self._server

    @property
    def calls(self) -> tuple[CommandCall[object, object], ...]:
        """Queued :class:`CommandCall` entries in execution order."""
        return tuple(self._calls)

    def __len__(self) -> int:
        """Return number of queued command calls."""
        return len(self._calls)

    def add(self, call: CommandCall[object, object]) -> Self:
        """Append one bound *call* after validating chainability and server match."""
        if not call.spec.chainable:
            msg = f"{call.spec.name} is not marked chainable"
            raise ValueError(msg)
        if call.server != self._server:
            msg = "Cannot combine CommandCall objects targeting different tmux servers"
            raise ValueError(msg)
        self._calls.append(call)
        return self

    def extend(self, calls: Iterable[CommandCall[object, object]]) -> Self:
        """Append each call in *calls* in order."""
        for call in calls:
            self.add(call)
        return self

    def batches(self) -> list[tuple[str, ...]]:
        """Pack queued calls into bounded native CLI batches."""
        return [batch for batch, _indices in self._pack_indexed_batches()]

    def _pack_indexed_batches(self) -> list[tuple[tuple[str, ...], list[int]]]:
        """Pack calls while isolating ``returns='stdout'`` calls per batch."""
        batches: list[tuple[tuple[str, ...], list[int]]] = []
        batch: list[str] = []
        indices: list[int] = []
        packed_bytes = 0

        for idx, call in enumerate(self._calls):
            tokens = flatten_commands((call.argv,), check_imsg_limits=False)
            size = check_packed_argv_limits(tokens)
            isolate = call.spec.returns == "stdout"
            prev_isolated = bool(indices) and (
                self._calls[indices[-1]].spec.returns == "stdout"
            )
            if batch and (
                isolate
                or prev_isolated
                or packed_bytes + 2 + size > MAX_PACKED_ARGV_BYTES
                or len(batch) + 1 + len(tokens) > MAX_PACKED_ARGV_COUNT
            ):
                batches.append((tuple(batch), indices))
                batch = []
                indices = []
                packed_bytes = 0

            if batch:
                batch.append(";")
                packed_bytes += 2
            batch.extend(tokens)
            indices.append(idx)
            packed_bytes += size

        if batch:
            batches.append((tuple(batch), indices))
        return batches

    def flatten(self) -> tuple[str, ...]:
        """Flatten queued calls into a single CLI argv tail with ``;`` separators.

        Raises
        ------
        :exc:`~libtmux.exc.TmuxCommandTooLong`
            When the combined chain exceeds a single ``MSG_COMMAND`` budget.
        """
        if not self._calls:
            return ()
        return flatten_commands(
            tuple(call.argv for call in self._calls),
            check_imsg_limits=True,
        )

    def run(self) -> CommandChainResult:
        """Execute queued commands in bounded native sequences and apply policies."""
        if not self._calls:
            return CommandChainResult(calls=(), stdout=(), batches=0, values=())

        for call in self._calls:
            _check_command_version(self._server, call.spec)

        indexed_batches = self._pack_indexed_batches()

        stdout_lines: list[str] = []
        per_call_stdout: dict[int, tuple[str, ...]] = {}
        for batch, indices in indexed_batches:
            require_zero_exit = any(
                self._calls[idx].spec.error_policy == "stderr_or_exit"
                for idx in indices
            )
            proc: tmux_cmd = self._server._dispatch_sequence_batch(
                batch,
                require_zero_exit=require_zero_exit,
            )
            batch_out = tuple(proc.stdout)
            stdout_lines.extend(batch_out)
            if len(indices) == 1 and self._calls[indices[0]].spec.returns == "stdout":
                per_call_stdout[indices[0]] = batch_out

        seen_owners: set[int] = set()
        for call in self._calls:
            if call.spec.refresh == "after_success":
                owner_key = id(call.owner)
                if owner_key not in seen_owners and isinstance(
                    call.owner, _Refreshable
                ):
                    seen_owners.add(owner_key)
                    call.owner.refresh()

        stdout_tuple = tuple(stdout_lines)
        values: list[object] = []
        for idx, call in enumerate(self._calls):
            if call.spec.returns == "self":
                values.append(call.owner)
            elif call.spec.returns == "stdout":
                values.append(per_call_stdout.get(idx, ()))
            else:
                values.append(None)

        return CommandChainResult(
            calls=tuple(self._calls),
            stdout=stdout_tuple,
            batches=len(indexed_batches),
            values=tuple(values),
        )


class BoundCommandMethod(t.Generic[_OwnerT, _P, _R_co]):
    """Instance-bound wrapper method carrying ``command_spec`` and ``as_command``."""

    def __init__(
        self,
        instance: _OwnerT,
        spec: CommandSpec,
        func: Callable[t.Concatenate[_OwnerT, _P], _R_co],
        make_call: Callable[t.Concatenate[_OwnerT, _P], CommandCall[_OwnerT, _R_co]],
    ) -> None:
        self._instance: _OwnerT = instance
        self._func: Callable[t.Concatenate[_OwnerT, _P], _R_co] = func
        self._make_call: Callable[
            t.Concatenate[_OwnerT, _P],
            CommandCall[_OwnerT, _R_co],
        ] = make_call
        self.command_spec: CommandSpec = spec
        functools.update_wrapper(self, func)
        bound_partial = functools.partial(func, instance)
        self.__signature__ = inspect.signature(bound_partial)

    def __call__(self, *args: _P.args, **kwargs: _P.kwargs) -> _R_co:
        """Execute the underlying wrapper method normally."""
        return self._func(self._instance, *args, **kwargs)

    def as_command(
        self,
        *args: _P.args,
        **kwargs: _P.kwargs,
    ) -> CommandCall[_OwnerT, _R_co]:
        """Build a validated :class:`CommandCall` without executing tmux."""
        return self._make_call(self._instance, *args, **kwargs)

    def __repr__(self) -> str:
        """Return debug representation naming the bound command and owner."""
        qualname = getattr(self._func, "__qualname__", repr(self._func))
        return f"<bound command {qualname} of {self._instance!r}>"


class CommandDescriptor(t.Generic[_OwnerT, _P, _R_co]):
    """Non-data method descriptor attaching :class:`CommandSpec` and ``as_command``."""

    command_spec: CommandSpec
    _func: Callable[t.Concatenate[_OwnerT, _P], _R_co]
    _build_argv: Callable[t.Concatenate[_OwnerT, _P], tuple[str, ...]]
    _resolve_spec: Callable[[_OwnerT, CommandSpec], CommandSpec] | None

    def __init__(
        self,
        spec: CommandSpec,
        func: Callable[t.Concatenate[_OwnerT, _P], _R_co],
        build_argv: Callable[t.Concatenate[_OwnerT, _P], tuple[str, ...]],
        resolve_spec: Callable[[_OwnerT, CommandSpec], CommandSpec] | None = None,
    ) -> None:
        self.command_spec = spec
        self._func = func
        self._build_argv = build_argv
        self._resolve_spec = resolve_spec
        functools.update_wrapper(self, func)
        self.__signature__ = inspect.signature(func)

    def _effective_spec(self, instance: _OwnerT) -> CommandSpec:
        if self._resolve_spec is not None:
            return self._resolve_spec(instance, self.command_spec)
        return self.command_spec

    @t.overload
    def __get__(
        self,
        instance: None,
        owner: type[_OwnerT] | None = None,
    ) -> CommandDescriptor[_OwnerT, _P, _R_co]: ...

    @t.overload
    def __get__(
        self,
        instance: _OwnerT,
        owner: type[_OwnerT] | None = None,
    ) -> BoundCommandMethod[_OwnerT, _P, _R_co]: ...

    def __get__(
        self,
        instance: _OwnerT | None,
        owner: type[_OwnerT] | None = None,
    ) -> CommandDescriptor[_OwnerT, _P, _R_co] | BoundCommandMethod[_OwnerT, _P, _R_co]:
        """Return *self* on a class or :class:`BoundCommandMethod` on an instance."""
        if instance is None:
            return self
        return BoundCommandMethod(
            instance, self._effective_spec(instance), self._func, self.as_command
        )

    def __call__(
        self,
        instance: _OwnerT,
        /,
        *args: _P.args,
        **kwargs: _P.kwargs,
    ) -> _R_co:
        """Invoke the underlying method directly with an explicit *instance*."""
        return self._func(instance, *args, **kwargs)

    def as_command(
        self,
        instance: _OwnerT,
        /,
        *args: _P.args,
        **kwargs: _P.kwargs,
    ) -> CommandCall[_OwnerT, _R_co]:
        """Build a :class:`CommandCall` bound to *instance*."""
        spec = self._effective_spec(instance)
        server = _resolve_server(instance)
        tail = self._build_argv(instance, *args, **kwargs)
        target_tokens: tuple[str, ...] = ()
        if spec.target is not None:
            raw_target = getattr(instance, spec.target, None)
            if raw_target is None:
                msg = (
                    f"{type(instance).__name__}.{spec.target} is required "
                    f"to target {spec.name}"
                )
                raise ValueError(msg)
            target_tokens = (spec.target_flag, str(raw_target))

        argv = (spec.name, *target_tokens, *(str(tok) for tok in tail))
        if any("\x00" in tok for tok in argv):
            msg = "tmux command arguments cannot contain NUL"
            raise ValueError(msg)
        return CommandCall(
            spec=spec,
            owner=instance,
            server=server,
            argv=argv,
        )


def command(
    spec: CommandSpec,
    *,
    build_argv: Callable[t.Concatenate[_OwnerT, _P], tuple[str, ...]],
    resolve_spec: Callable[[_OwnerT, CommandSpec], CommandSpec] | None = None,
) -> Callable[
    [Callable[t.Concatenate[_OwnerT, _P], _R_co]],
    CommandDescriptor[_OwnerT, _P, _R_co],
]:
    """Attach *spec* and *build_argv* to a method via :class:`CommandDescriptor`.

    Examples
    --------
    >>> from libtmux.commands import CommandSpec
    >>> session.rename_session.command_spec.name
    'rename-session'
    """

    def decorator(
        func: Callable[t.Concatenate[_OwnerT, _P], _R_co],
    ) -> CommandDescriptor[_OwnerT, _P, _R_co]:
        return CommandDescriptor(
            spec=spec,
            func=func,
            build_argv=build_argv,
            resolve_spec=resolve_spec,
        )

    return decorator


def iter_commands(target: object) -> dict[str, CommandSpec]:
    """Return ``{method_name: CommandSpec}`` for every command descriptor on *target*.

    Inspects *target*'s MRO when *target* is a class, or resolves instance-bound
    specs when *target* is an instance (for example distinguishing ``server`` vs
    ``session`` scope on :class:`~libtmux.common.EnvironmentMixin`).

    Examples
    --------
    >>> from libtmux.commands import iter_commands
    >>> "rename_window" in iter_commands(session.active_window)
    True
    """
    cls = target if isinstance(target, type) else type(target)
    is_instance = not isinstance(target, type)
    found: dict[str, CommandSpec] = {}
    for base in reversed(cls.__mro__):
        for attr_name, raw_attr in base.__dict__.items():
            if isinstance(raw_attr, CommandDescriptor):
                found[attr_name] = (
                    raw_attr._effective_spec(target)
                    if is_instance
                    else raw_attr.command_spec
                )
    return found
