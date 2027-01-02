"""Tests for libtmux.neo scope+version gated -F template builder.

These tests exercise :func:`libtmux.neo.get_output_format` and
:func:`libtmux.neo._token_scope` directly — pure-Python unit tests that
don't need a live tmux server. Scope and version classifications were
verified against tmux's ``format.c`` (see commit messages on
``parity-pt-2``).
"""

from __future__ import annotations

import typing as t

import pytest

from libtmux import exc
from libtmux.common import TMUX_MIN_VERSION
from libtmux.formats import FORMAT_SEPARATOR
from libtmux.neo import (
    _CONTEXT_ONLY_TOKENS,
    FIELD_VERSION,
    SCOPES_BY_LIST_CMD,
    Obj,
    _normalize_tmux_version,
    _split_records,
    _token_scope,
    get_output_format,
)
from libtmux.pane import Pane

if t.TYPE_CHECKING:
    from libtmux.server import Server
    from libtmux.session import Session


class TargetNotFoundFixture(t.NamedTuple):
    """One line of tmux stderr, and whether it means "that object is gone"."""

    test_id: str
    stderr_text: str
    expected: bool


TARGET_NOT_FOUND_FIXTURES: list[TargetNotFoundFixture] = [
    TargetNotFoundFixture(
        test_id="missing-pane",
        stderr_text="can't find pane: %99",
        expected=True,
    ),
    TargetNotFoundFixture(
        test_id="missing-window",
        stderr_text="can't find window: @99",
        expected=True,
    ),
    TargetNotFoundFixture(
        test_id="missing-session",
        stderr_text="can't find session: $99",
        expected=True,
    ),
    TargetNotFoundFixture(
        test_id="missing-client",
        stderr_text="can't find client: /dev/pts/1",
        expected=True,
    ),
    TargetNotFoundFixture(
        test_id="daemon-not-running",
        stderr_text="no server running on /tmp/tmux-1000/default",
        expected=False,
    ),
    TargetNotFoundFixture(
        test_id="socket-missing",
        stderr_text=(
            "error connecting to /tmp/tmux-1000/nope (No such file or directory)"
        ),
        expected=False,
    ),
    TargetNotFoundFixture(
        test_id="permission-denied",
        stderr_text="error connecting to /tmp/tmux-1000/other (Permission denied)",
        expected=False,
    ),
]


@pytest.mark.parametrize(
    list(TargetNotFoundFixture._fields),
    TARGET_NOT_FOUND_FIXTURES,
    ids=[test.test_id for test in TARGET_NOT_FOUND_FIXTURES],
)
def test_is_target_not_found_error(
    test_id: str,
    stderr_text: str,
    expected: bool,
) -> None:
    """Only an unknown ``-t`` target means the object is gone.

    Every other tmux failure -- a stopped daemon, a missing socket, a
    permission error -- leaves the object's existence unknown, and must keep
    surfacing as a :exc:`~libtmux.exc.LibTmuxException`.
    """
    assert exc.is_target_not_found_error(stderr_text) is expected


def test_public_error_classifiers_accept_exceptions_and_strip_subcommand() -> None:
    """Public classifiers strip subcommand and reject non-stderr exceptions."""
    timeout_err = exc.TmuxCommandTimeout(
        ["tmux", "display-message", "no server running can't find pane: %9"],
        1.0,
    )
    not_found_bin = exc.TmuxCommandNotFound("no server running")
    too_long = exc.SocketPathTooLong("/tmp/no server running", 10)
    os_err = OSError("error connecting to /tmp/sock (No such file or directory)")
    value_err = ValueError("no server running")

    for err in (timeout_err, not_found_bin, too_long, os_err, value_err):
        assert exc.is_daemon_not_up_error(err) is False
        assert exc.is_target_not_found_error(err) is False
        assert exc.is_target_absent_error(err, "%9") is False

    assert exc.is_transport_error(timeout_err) is True
    assert exc.is_transport_error(exc.TmuxTransportError("lost")) is True
    assert exc.is_transport_error(not_found_bin) is False
    assert exc.is_transport_error(too_long) is False
    assert exc.is_transport_error(os_err) is False
    assert exc.is_transport_error(value_err) is False

    assert exc.is_target_absent_error(exc.LibTmuxException(["no current target"]), "%9")

    no_daemon = exc.LibTmuxException(
        "no server running on /tmp/tmux-1000/default",
        subcommand="list-sessions",
    )
    assert exc.is_daemon_not_up_error(no_daemon) is True
    assert exc.is_transport_error(no_daemon) is True

    no_current = exc.LibTmuxException("no current target", subcommand="list-panes")
    assert exc.is_target_absent_error(no_current, "%9") is True

    wrong_target = exc.LibTmuxException("can't find pane: %99", subcommand="list-panes")
    assert exc.is_target_not_found_error(wrong_target) is True
    assert exc.is_target_absent_error(wrong_target, "%9") is False
    assert exc.is_target_absent_error(wrong_target, "%99") is True

    spoofed_messages = (
        "can't find session: no server running",
        "can't find session: error connecting to /tmp/x (No such file or directory)",
        "can't find session: server exited unexpectedly",
        "error connecting to /tmp/(No such file or directory)/sock (Permission denied)",
    )
    for spoofed in spoofed_messages:
        assert exc.is_daemon_not_up_error(spoofed) is False
        assert exc.is_transport_error(spoofed) is (
            spoofed.startswith("error connecting to ")
        )

    assert exc.is_target_not_found_error("can't find terminfo database") is False
    assert (
        exc.is_target_not_found_error(
            "error connecting to /tmp/can't find pane: %1 (Permission denied)"
        )
        is False
    )
    assert exc.is_target_absent_error("can't find pane: %9\n", "%9") is True
    assert exc.is_target_absent_error("no current target\n", "%9") is True
    assert exc.is_target_absent_error("can't find pane: %1\nfoo: %2", "%2") is False
    assert (
        exc.is_target_absent_error("can't find pane: %1\ncan't find pane: %2", "%2")
        is True
    )
    assert (
        exc.is_daemon_not_up_error(
            exc.LibTmuxException(["warning: note", "no server running on /tmp/s"])
        )
        is True
    )
    assert (
        exc.is_target_not_found_error(
            exc.LibTmuxException(
                "can't find session: worker", subcommand="list-windows"
            )
        )
        is True
    )
    assert exc.is_target_not_found_error(exc.OptionError("can't find pane: %1")) is True
    assert (
        exc.is_target_not_found_error(
            exc.TmuxObjectDoesNotExist(
                list_cmd="list-panes", obj_key="pane_id", obj_id="%1"
            )
        )
        is False
    )
    assert (
        exc.is_target_absent_error("can't find client: /dev/pts/1", "/dev/pts/1")
        is True
    )
    assert exc.is_target_not_found_error("no such session: $9") is False
    assert exc.is_target_absent_error("no such session: $9", "$9") is False
    from_stderr = exc.TmuxObjectDoesNotExist._from_stderr(
        "can't find pane: %9", "kill-pane"
    )
    assert exc.is_target_not_found_error(from_stderr) is True
    assert exc.is_target_absent_error(from_stderr, "%9") is True
    synthetic = exc.TmuxObjectDoesNotExist(
        obj_key="pane_id",
        obj_id="x\nno server running\ny",
        list_cmd="list-panes",
        list_extra_args=("-t", "x"),
    )
    assert exc.is_daemon_not_up_error(synthetic) is False
    assert exc.is_transport_error(synthetic) is False
    assert exc.is_target_not_found_error(synthetic) is False


def test_error_classifiers_reject_non_allowlisted_libtmux_subclasses() -> None:
    """Only raw-stderr exception classes match tmux stderr strings."""
    allowlisted = (
        exc.LibTmuxException,
        exc.TmuxObjectDoesNotExist,
        exc.OptionError,
        exc.UnknownOption,
        exc.InvalidOption,
        exc.AmbiguousOption,
    )
    transport_classes: list[type[BaseException]] = []

    def walk(cls: type[BaseException]) -> list[type[BaseException]]:
        found = [cls]
        for sub in cls.__subclasses__():
            found.extend(walk(sub))
        return found

    for cls in walk(exc.LibTmuxException):
        if issubclass(cls, exc.TmuxTransportError):
            transport_classes.append(cls)
        if cls in allowlisted:
            continue
        instance = cls.__new__(cls)
        BaseException.__init__(instance, "no server running\ncan't find pane: %1")
        assert exc.is_daemon_not_up_error(instance) is False, cls
        assert exc.is_target_not_found_error(instance) is False, cls
        assert exc.is_target_absent_error(instance, "%1") is False, cls
        if not issubclass(cls, exc.TmuxTransportError):
            assert exc.is_transport_error(instance) is False, cls

    assert exc.TmuxTransportError in transport_classes


def test_server_kill_preserves_multiline_stderr_lines(
    server: Server,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``Server.kill`` joins stderr lines with newlines for prefix matching."""
    from libtmux.common import tmux_cmd

    def fake_cmd(cmd: str, *args: object, **kwargs: object) -> tmux_cmd:
        proc = tmux_cmd.__new__(tmux_cmd)
        proc.cmd = ["tmux", cmd]
        proc.returncode = 1
        proc.stdout = []
        proc.stderr = ["prefix: note", "can't find pane: %1"]
        return proc

    monkeypatch.setattr(server, "cmd", fake_cmd)
    with pytest.raises(exc.LibTmuxException):
        server.kill()

    def fake_dead_multiline(cmd: str, *args: object, **kwargs: object) -> tmux_cmd:
        proc = tmux_cmd.__new__(tmux_cmd)
        proc.cmd = ["tmux", cmd]
        proc.returncode = 1
        proc.stdout = []
        proc.stderr = ["prefix: note", "no server running on /tmp/sock"]
        return proc

    monkeypatch.setattr(server, "cmd", fake_dead_multiline)
    server.kill()


def test_exit_tokens_are_listed_at_the_minimum_tmux() -> None:
    """``pane_dead_signal`` and ``pane_dead_time`` need no gate at the minimum.

    Both tokens registered in tmux 3.3, the release before the 3.3a minimum.
    """
    fields, _ = get_output_format("list-panes", TMUX_MIN_VERSION)

    assert "pane_dead_signal" in fields
    assert "pane_dead_time" in fields


def test_gated_tokens_are_newer_than_the_minimum_tmux() -> None:
    """Every gated format token arrived after the minimum tmux."""
    minimum = _normalize_tmux_version(
        TMUX_MIN_VERSION.rstrip("abcdefghijklmnopqrstuvwxyz")
    )

    assert all(
        _normalize_tmux_version(release) > minimum for release in FIELD_VERSION.values()
    )


def test_field_version_keys_are_obj_fields() -> None:
    """Every gated field name must exist on :class:`libtmux.neo.Obj`.

    A typo in ``FIELD_VERSION`` would silently no-op; this catches
    drift between the dataclass and the version-gate table.
    """
    from libtmux.neo import Obj

    obj_fields = set(Obj.__dataclass_fields__)
    for token in FIELD_VERSION:
        assert token in obj_fields, (
            f"{token!r} in FIELD_VERSION but not declared on Obj"
        )


# Format tokens first registered in tmux 3.7 (verified against format.c /
# tmux.1 at the 3.7 tag).
TMUX_3_7_FORMAT_TOKENS = [
    "bracket_paste_flag",
    "pane_flags",
    "pane_floating_flag",
    "pane_pb_progress",
    "pane_pb_state",
    "pane_pipe_pid",
    "pane_x",
    "pane_y",
    "pane_z",
    "pane_zoomed_flag",
    "synchronized_output_flag",
]


@pytest.mark.parametrize("token", TMUX_3_7_FORMAT_TOKENS)
def test_format_token_gated_to_3_7(token: str) -> None:
    """Tmux 3.7 pane format tokens must not leak into older -F templates.

    Each token's format-table entry first appears at the 3.7 tag, so
    emitting it on 3.6 hydrates the field with the literal ``#{...}``
    text instead of an empty value.
    """
    assert FIELD_VERSION[token] == "3.7"
    fields_old, _ = get_output_format("list-panes", "3.6")
    assert token not in fields_old
    fields_new, _ = get_output_format("list-panes", "3.7")
    assert token in fields_new


@pytest.mark.parametrize("token", ["bracket_paste_flag", "synchronized_output_flag"])
def test_unprefixed_3_7_tokens_are_pane_scope(token: str) -> None:
    """The 3.7 pane tokens without a ``pane_`` prefix need scope overrides.

    Their ``format_cb_*`` dereference ``ft->wp`` (the pane), so they
    belong in ``list-panes`` output despite the missing prefix.
    """
    assert _token_scope(token) == "pane"
    fields, _ = get_output_format("list-panes", "3.7")
    assert token in fields


def test_scopes_by_list_cmd_downward_cascade() -> None:
    """Every ``list-*`` admits universal+session+window+pane scopes.

    ``list-clients`` additionally admits ``client`` scope. This pins
    the cascade asymmetry documented at ``neo.py`` SCOPES_BY_LIST_CMD.
    """
    for cmd, scopes in SCOPES_BY_LIST_CMD.items():
        assert {"universal", "session", "window", "pane"} <= scopes, (
            f"{cmd} should admit the downward-cascade core scopes"
        )
    assert "client" in SCOPES_BY_LIST_CMD["list-clients"]
    assert "client" not in SCOPES_BY_LIST_CMD["list-sessions"]
    assert "client" not in SCOPES_BY_LIST_CMD["list-windows"]
    assert "client" not in SCOPES_BY_LIST_CMD["list-panes"]


@pytest.mark.parametrize("token", sorted(_CONTEXT_ONLY_TOKENS))
def test_context_only_token_scope(token: str) -> None:
    """Tokens registered outside ``format.c`` route to the ``context`` scope.

    ``command_list_*`` is only registered by ``cmd-list-commands.c``;
    ``search_match`` by ``window-copy.c``; ``current_file`` by ``cfg.c``.
    None resolve via ``format_defaults`` for any ``list-*``, so they
    should not land in the universal bucket where they'd be emitted
    in every ``-F`` template.
    """
    assert _token_scope(token) == "context"


@pytest.mark.parametrize("list_cmd", sorted(SCOPES_BY_LIST_CMD))
def test_context_scope_excluded_from_every_list_cmd(list_cmd: str) -> None:
    """``"context"`` is excluded from every ``SCOPES_BY_LIST_CMD`` entry.

    The exclusion is the structural guarantee that context-only tokens
    don't drift into any ``-F`` template. If a future change accidentally
    admits ``"context"`` for a list subcommand, this test catches it.
    """
    assert "context" not in SCOPES_BY_LIST_CMD[list_cmd]


@pytest.mark.parametrize("token", sorted(_CONTEXT_ONLY_TOKENS))
def test_context_tokens_absent_from_every_list_cmd_template(token: str) -> None:
    """Context-only tokens never appear in any ``list-*`` ``-F`` template."""
    for list_cmd in SCOPES_BY_LIST_CMD:
        fields, _ = get_output_format(list_cmd, "3.6a")
        assert token not in fields, (
            f"{token!r} (context-only) leaked into {list_cmd} template"
        )


def test_token_scope_unknown_for_unclassified_field() -> None:
    """``_token_scope`` returns ``"unknown"`` for any unrecognized field.

    ``"unknown"`` must be absent from every :data:`SCOPES_BY_LIST_CMD`
    entry, so a future field added without classification is silently
    excluded from every ``-F`` template rather than emitted under a list
    command where it might crash older tmux.
    """
    assert _token_scope("libtmux_test_nonexistent_token") == "unknown"
    for allowed in SCOPES_BY_LIST_CMD.values():
        assert "unknown" not in allowed


def test_every_obj_field_classifies_to_known_scope() -> None:
    """Every declared ``Obj`` field must classify to a known scope.

    Adding a new field without a matching prefix / override /
    known-token table entry would silently exclude it from every
    ``list-*`` template (via the fail-closed default). This test
    surfaces that misclassification as a deterministic failure rather
    than a runtime hydration-as-None.
    """
    unclassified: list[str] = []
    for name in Obj.__dataclass_fields__:
        if name == "server":
            continue
        if _token_scope(name) == "unknown":
            unclassified.append(name)
    assert not unclassified, (
        "Obj fields with no scope classification "
        "(add them to _SCOPE_OVERRIDES, _SCOPE_PREFIXES, "
        f"_UNIVERSAL_TOKENS, or _CONTEXT_ONLY_TOKENS): {unclassified}"
    )


class SplitRecordsFixture(t.NamedTuple):
    """Test fixture for :func:`_split_records`."""

    test_id: str
    values: list[list[str]]


SPLIT_RECORDS_FIXTURES: list[SplitRecordsFixture] = [
    SplitRecordsFixture("single_clean_record", [["a", "b", "c"]]),
    SplitRecordsFixture("two_clean_records", [["a", "b", "c"], ["d", "e", "f"]]),
    SplitRecordsFixture("newline_in_first_field", [["a\nx", "b", "c"]]),
    SplitRecordsFixture("newline_in_middle_field", [["a", "b\nx", "c"]]),
    SplitRecordsFixture("newline_in_last_field", [["a", "b", "c\nx"]]),
    SplitRecordsFixture("consecutive_newlines", [["a", "b\n\n\nx", "c"]]),
    SplitRecordsFixture(
        "poisoned_record_between_clean_ones",
        [["a", "b", "c"], ["d", "e\npath", "f"], ["g", "h", "i"]],
    ),
    SplitRecordsFixture("empty_values", [["", "", ""]]),
]


@pytest.mark.parametrize(
    SplitRecordsFixture._fields,
    SPLIT_RECORDS_FIXTURES,
    ids=[fixture.test_id for fixture in SPLIT_RECORDS_FIXTURES],
)
def test_split_records_round_trips_newlines(
    test_id: str,
    values: list[list[str]],
) -> None:
    """A newline inside a value must not split its record.

    tmux emits one record per line, so a value containing a newline --
    ``pane_current_path`` under a directory whose name has one -- used
    to arrive as two short fragments and fail ``parse_output``'s strict
    ``zip``. Because every pane row carries ``pane_current_path``, that
    broke enumeration for the whole server, not just the one pane.
    """
    assert test_id
    field_count = len(values[0])
    # Rebuild exactly what tmux writes: each record's fields, every one
    # terminated by the separator, and records terminated by newlines.
    stdout_text = "".join(
        "".join(f"{value}{FORMAT_SEPARATOR}" for value in record) + "\n"
        for record in values
    )
    stdout = stdout_text.split("\n")
    while stdout and stdout[-1] == "":
        stdout.pop()

    records = _split_records(stdout, field_count)

    assert len(records) == len(values)
    for record, expected in zip(records, values, strict=True):
        parsed = record.split(FORMAT_SEPARATOR)[:-1]
        assert parsed == expected


def test_split_records_reports_a_forged_separator() -> None:
    """A value carrying the separator is named, not a ``zip`` message."""
    stdout = [f"a{FORMAT_SEPARATOR}b{FORMAT_SEPARATOR}c{FORMAT_SEPARATOR}"]

    with pytest.raises(exc.LibTmuxException, match="could not be parsed"):
        _split_records(stdout, 2)


def test_split_records_handles_no_objects() -> None:
    """An empty listing yields no records rather than a bogus one."""
    assert _split_records([], 5) == []


def test_refresh_clears_a_field_tmux_emptied(session: Session) -> None:
    """A field tmux reports as empty reads ``""`` after a refresh."""
    pane = session.active_window.active_pane
    assert pane is not None

    pane.cmd("select-pane", "-T", "titled")
    pane.refresh()
    assert pane.pane_title == "titled"

    pane.cmd("select-pane", "-T", "")
    pane.refresh()
    assert pane.pane_title == ""


def test_empty_field_is_an_empty_string(session: Session) -> None:
    """A field tmux reports as empty is ``""``; ``None`` means it was not asked."""
    window = session.active_window
    pane = window.active_pane
    assert pane is not None

    pane.set_title("titled")
    pane.set_title("")
    pane.refresh()
    assert pane.pane_title == ""

    fresh = Pane.from_pane_id(server=session.server, pane_id=str(pane.pane_id))
    assert fresh.pane_title == ""
    assert fresh.session_name == session.session_name
