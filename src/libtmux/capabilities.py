"""Feature decisions for an observed tmux daemon."""

from __future__ import annotations

import dataclasses
import typing as t

from libtmux._internal.support import capabilities as _table
from libtmux.common import _tmux_version_key


def _release(raw: str) -> tuple[int, ...] | None:
    try:
        return _tmux_version_key(raw)
    except ValueError:
        return None


@dataclasses.dataclass(frozen=True, slots=True)
class Capability:
    """Explain whether one operation is available on an observed daemon.

    Attributes
    ----------
    name : str
        Stable feature identifier, independent of the client's tmux version.
    since : str
        First qualified tmux release for this library operation.
    status : str
        ``supported``, ``unsupported`` or ``unknown``. Unknown versions never
        authorize an operation.
    reason : str
        Explanation suitable for a caller's feature-selection interface.
    """

    name: str
    since: str
    status: t.Literal["supported", "unsupported", "unknown"]
    reason: str


@dataclasses.dataclass(frozen=True, slots=True)
class ServerCapabilities:
    """Describe features at one observation of a connected daemon.

    This immutable report is informational. Operations recheck their own route
    and identity; retaining a report does not authorize a later mutation.

    Attributes
    ----------
    pid : int
        Observed tmux daemon process identifier.
    start_time : int
        Daemon start time in seconds since the Unix epoch.
    version : str
        Version returned by the daemon, without client-binary substitution.
    """

    pid: int
    start_time: int
    version: str

    @property
    def features(self) -> tuple[Capability, ...]:
        """Return immutable decisions for each capability libtmux publishes."""
        return tuple(self.feature(entry.id) for entry in _table.CAPABILITIES)

    def feature(self, name: str) -> Capability:
        """Return a decision, raising ``KeyError`` for an unregistered feature."""
        since = _table.capability_since(name)
        have, minimum = _release(self.version), _tmux_version_key(since)
        if have is None:
            return Capability(
                name, since, "unknown", f"unrecognized daemon version {self.version!r}"
            )
        if have < minimum:
            return Capability(
                name,
                since,
                "unsupported",
                f"requires tmux {since} or newer (daemon {self.version})",
            )
        return Capability(name, since, "supported", f"available on tmux {self.version}")

    def supports(self, name: str) -> bool:
        """Return false for unsupported or unknown daemon versions."""
        return self.feature(name).status == "supported"
