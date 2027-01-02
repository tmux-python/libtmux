"""Tests for libtmux.neo scope+version gated -F template builder.

These tests exercise :func:`libtmux.neo.get_output_format` and
:func:`libtmux.neo._token_scope` directly — pure-Python unit tests that
don't need a live tmux server. Scope and version classifications were
verified against tmux's ``format.c`` (see commit messages on
``parity-pt-2``).
"""

from __future__ import annotations

import itertools
import logging
import pathlib
import time
import types
import typing as t

import pytest

from libtmux import exc, neo
from libtmux.common import TMUX_MIN_VERSION, has_gte_version
from libtmux.formats import FORMAT_SEPARATOR
from libtmux.neo import (
    _CONTEXT_ONLY_TOKENS,
    _ROW_END,
    _ROW_END_EXPR,
    FIELD_VERSION,
    SCOPES_BY_LIST_CMD,
    Obj,
    _is_target_not_found_error,
    _merge_listings,
    _normalize_tmux_version,
    _parse_framed_listings,
    _row_start,
    _RowState,
    _split_records,
    _token_scope,
    _wrap_filter_for_format,
    fetch_objs,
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
    assert _is_target_not_found_error(stderr_text) is expected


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
    SplitRecordsFixture(
        "adjacent_fields_matching_markers",
        [["foo\n", "r0", "end\nr0", "0end\n", ""]],
    ),
]


def _framed_row(values: list[str], copy: int = 0) -> str:
    """Return a row as tmux prints it for the template ``fetch_objs`` sends."""
    fields = "".join(f"{value}{FORMAT_SEPARATOR}" for value in values)
    return f"{_row_start(copy)}{fields}{_ROW_END}\n"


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
    listing = "".join(_framed_row(record) for record in values)

    records = _split_records(listing, field_count)

    assert records == [
        "".join(f"{value}{FORMAT_SEPARATOR}" for value in record) for record in values
    ]


def test_split_records_reports_a_forged_separator() -> None:
    """A value carrying the separator is named, not a ``zip`` message."""
    with pytest.raises(exc.LibTmuxException, match="could not be parsed"):
        _split_records(_framed_row(["a", "b", "c"]), 2)


def test_split_records_handles_no_objects() -> None:
    """An empty listing yields no records rather than a bogus one."""
    assert _split_records("", 5) == []


BLANK = -1
"""Cut a row before tmux copies even the text ahead of its first field."""

Cut: t.TypeAlias = t.Callable[[int, int], int | None]
"""Map a listing's number and a row's number to the field tmux stops at."""


class FakeTmux:
    """Stand in for ``tmux_cmd``, printing listings with rows cut short.

    Expands each ``-F`` template as tmux 3.7 and later do: text is copied, and a
    cut row stops at a ``#{`` and loses everything after it. Shared server,
    session, and window fields default to consistent single-moment values.
    """

    def __init__(
        self,
        cut: Cut,
        rows: int = 3,
        *,
        hook_set: bool = False,
        value_fn: t.Callable[[int, int, str], str] | None = None,
        row_count_fn: t.Callable[[int], int] | None = None,
        row_match_fn: t.Callable[[int, int], bool] | None = None,
        extra_stdout: str = "",
        returncode: int = 0,
    ) -> None:
        self.cut = cut
        self.rows = rows
        self.hook_set = hook_set
        self.value_fn = value_fn
        self.row_count_fn = row_count_fn
        self.row_match_fn = row_match_fn
        self.extra_stdout = extra_stdout
        self.returncode = returncode
        self.listings = 0
        self.commands: list[tuple[str, ...]] = []
        self.timeouts: list[float | None] = []

    def _default_value(self, listing: int, row: int, name: str) -> str:
        if self.value_fn is not None:
            return self.value_fn(listing, row, name)
        shared = {
            "pid": "1000",
            "start_time": "1700000000",
            "next_session_id": "$1",
            "session_id": "$0",
            "session_name": "main",
            "session_windows": "1",
            "active_window_index": "0",
            "last_window_index": "0",
            "session_stack": "0",
            "session_attached": "0",
            "session_group": "",
            "window_id": "@0",
            "window_index": "0",
            "window_name": "win",
            "window_active": "1",
            "window_panes": str(self.rows),
            "window_layout": "abcd,80x24,0,0,0",
            "window_width": "80",
            "window_height": "24",
            "window_zoomed_flag": "0",
        }
        if name == "pane_id":
            return f"%{row}"
        if name == "pane_active":
            return "1" if row == 0 else "0"
        if name == "client_name":
            return f"client-{row}"
        if name in shared:
            return shared[name]
        return f"{name}-{row}"

    def _expand_fields(
        self,
        body: str,
        listing: int,
        row: int,
        cut: int | None,
    ) -> str:
        text, *fields = body.split("#{")
        for number, field in enumerate(fields):
            if number == cut:
                break
            name, after = field.split("}", 1)
            text += self._default_value(listing, row, name) + after
        return text

    def _row(
        self,
        template: str,
        listing: int,
        row: int,
        cut: int | None,
    ) -> str:
        if cut == BLANK:
            return ""
        # Prefix is always r<copy>#{?after-<list_cmd>,,n}<SEP>.
        prefix_end = template.index(FORMAT_SEPARATOR)
        prefix_raw = template[:prefix_end]
        hook_flag = "" if self.hook_set else "n"
        copy_part = prefix_raw.split("#{", 1)[0]
        prefix = f"{copy_part}{hook_flag}{FORMAT_SEPARATOR}"
        body = template[prefix_end + 1 :]
        if body.startswith("#{?#{&&:1,"):
            matched = self.row_match_fn(listing, row) if self.row_match_fn else True
            # Split the outer conditional on ",1<SEP>" / ",0<SEP>".
            true_marker = f",1{FORMAT_SEPARATOR}"
            false_marker = f",0{FORMAT_SEPARATOR}"
            true_idx = body.index(true_marker)
            false_idx = body.rindex(false_marker)
            if cut == 0:
                return prefix
            if not matched:
                return f"{prefix}0{FORMAT_SEPARATOR}{_ROW_END}"
            inner = body[true_idx + len(true_marker) : false_idx]
            inner_no_end = inner.removesuffix(_ROW_END_EXPR)
            expanded = self._expand_fields(inner_no_end, listing, row, cut)
            if cut is not None:
                return f"{prefix}1{FORMAT_SEPARATOR}{expanded}"
            return f"{prefix}1{FORMAT_SEPARATOR}{expanded}{_ROW_END}"
        body_no_end = body.removesuffix(_ROW_END_EXPR)
        expanded = self._expand_fields(body_no_end, listing, row, cut)
        if cut is not None:
            return f"{prefix}{expanded}"
        return f"{prefix}{expanded}{_ROW_END}"

    def __call__(
        self,
        *args: str,
        tmux_bin: str | None = None,
        timeout: float | None = None,
    ) -> types.SimpleNamespace:
        """Answer every command in *args*, which ``;`` separates."""
        self.commands.append(args)
        self.timeouts.append(timeout)
        raw_lines: list[str] = []
        for separates, command in itertools.groupby(args, lambda arg: arg == ";"):
            if separates:
                continue
            words = list(command)
            template = next((word[2:] for word in words if word[:2] == "-F"), None)
            assert template is not None
            row_count = (
                self.row_count_fn(self.listings)
                if self.row_count_fn is not None
                else self.rows
            )
            raw_lines.extend(
                self._row(template, self.listings, row, self.cut(self.listings, row))
                for row in range(row_count)
            )
            self.listings += 1
        raw_text = ("".join(f"{line}\n" for line in raw_lines)) + self.extra_stdout
        stdout = raw_text.split("\n")
        while stdout and stdout[-1] == "":
            stdout.pop()
        return types.SimpleNamespace(
            cmd=list(args),
            stdout=stdout,
            _stdout_text=raw_text,
            stderr=[],
            returncode=self.returncode,
        )


class CutListingFixture(t.NamedTuple):
    """Test fixture for listings whose rows tmux cut short."""

    test_id: str
    cut: Cut
    processes: int | None
    """tmux processes needed to list every row, or ``None`` if none suffice."""


CUT_LISTING_FIXTURES: list[CutListingFixture] = [
    CutListingFixture("nothing_cut", lambda listing, row: None, 1),
    CutListingFixture(
        "row_cut_once",
        lambda listing, row: 5 if (listing, row) == (0, 1) else None,
        2,
    ),
    CutListingFixture(
        "last_row_blank_once",
        lambda listing, row: BLANK if (listing, row) == (0, 2) else None,
        2,
    ),
    CutListingFixture(
        "every_listing_cuts_another_row",
        lambda listing, row: 5 if row == listing % 3 else None,
        2,
    ),
    CutListingFixture(
        "same_row_always_cut",
        lambda listing, row: 5 if row == 1 else None,
        None,
    ),
    CutListingFixture(
        "last_row_always_blank",
        lambda listing, row: BLANK if row == 2 else None,
        None,
    ),
    CutListingFixture("every_row_cut_to_nothing", lambda listing, row: 0, None),
]


@pytest.mark.parametrize(
    CutListingFixture._fields,
    CUT_LISTING_FIXTURES,
    ids=[fixture.test_id for fixture in CUT_LISTING_FIXTURES],
)
def test_fetch_objs_never_returns_a_cut_row(
    monkeypatch: pytest.MonkeyPatch,
    server: Server,
    test_id: str,
    cut: Cut,
    processes: int | None,
) -> None:
    """A row tmux cut short is listed again, or reported, never dropped."""
    assert test_id
    tmux = FakeTmux(cut)
    monkeypatch.setattr(neo, "tmux_cmd", tmux)

    if processes is None:
        with pytest.raises(exc.LibTmuxException, match="cut list-panes rows short"):
            fetch_objs(server, "list-panes")
        return

    rows = fetch_objs(server, "list-panes")

    assert [row["pane_id"] for row in rows] == ["%0", "%1", "%2"]
    assert [row["pane_title"] for row in rows] == [f"pane_title-{n}" for n in range(3)]
    assert len(tmux.commands) == processes


def test_fetch_objs_rejects_cut_rows_that_add_up(
    monkeypatch: pytest.MonkeyPatch,
    server: Server,
) -> None:
    """Two cut rows holding one row's worth of values are not one object."""
    version = str(neo.get_version(tmux_bin=server.tmux_bin))
    fields, _ = get_output_format("list-panes", version)
    kept = {1: 5, 2: len(fields) - 5}
    monkeypatch.setattr(neo, "tmux_cmd", FakeTmux(lambda listing, row: kept.get(row)))

    with pytest.raises(exc.LibTmuxException, match="cut list-panes rows short"):
        fetch_objs(server, "list-panes")


def test_fetch_objs_timeout_covers_repeats(
    monkeypatch: pytest.MonkeyPatch,
    server: Server,
) -> None:
    """Repeats share the caller's timeout, and the error names it."""
    tmux = FakeTmux(lambda listing, row: 5)
    clock = itertools.count(step=0.4)
    monkeypatch.setattr(neo, "tmux_cmd", tmux)
    monkeypatch.setattr(
        neo, "time", types.SimpleNamespace(monotonic=lambda: next(clock))
    )

    with pytest.raises(exc.TmuxCommandTimeout) as excinfo:
        fetch_objs(server, "list-panes", timeout=1.0)

    assert tmux.timeouts == pytest.approx([1.0, 0.6, 0.2])
    assert excinfo.value.timeout == 1.0


def test_fetch_objs_repeat_names_the_callers_timeout(
    monkeypatch: pytest.MonkeyPatch,
    server: Server,
) -> None:
    """A repeat that times out reports the caller's bound, not what was left."""
    tmux = FakeTmux(lambda listing, row: 5)

    def expire_on_repeat(
        *args: str,
        tmux_bin: str | None = None,
        timeout: float = 0,
    ) -> types.SimpleNamespace:
        if tmux.commands:
            raise exc.TmuxCommandTimeout(args, timeout)
        return tmux(*args, tmux_bin=tmux_bin, timeout=timeout)

    monkeypatch.setattr(neo, "tmux_cmd", expire_on_repeat)

    with pytest.raises(exc.TmuxCommandTimeout) as excinfo:
        fetch_objs(server, "list-panes", timeout=30)

    assert excinfo.value.timeout == 30


def test_fetch_objs_repeat_fits_tmux_command_limit(
    monkeypatch: pytest.MonkeyPatch,
    server: Server,
) -> None:
    """A long filter lowers the number of copies instead of failing the repeat."""
    tmux = FakeTmux(lambda listing, row: 5 if listing == 0 else None)
    monkeypatch.setattr(neo, "tmux_cmd", tmux)

    fetch_objs(server, "list-panes", filter="1" * 4000)

    repeat = tmux.commands[1]
    assert repeat.count("list-panes") == 2
    assert sum(len(arg.encode("utf-8", "surrogateescape")) + 1 for arg in repeat) < (
        16 * 1024
    )

    one_copy_tmux = FakeTmux(lambda listing, row: 5 if listing == 0 else None)
    monkeypatch.setattr(neo, "tmux_cmd", one_copy_tmux)
    fetch_objs(server, "list-panes", filter="1" * 8000)
    assert one_copy_tmux.commands[1].count("list-panes") == 1

    floor_tmux = FakeTmux(lambda listing, row: 5 if listing == 0 else None)
    monkeypatch.setattr(neo, "tmux_cmd", floor_tmux)
    fetch_objs(server, "list-panes", filter="1" * 16000)
    assert floor_tmux.commands[1].count("list-panes") == 1


def test_fetch_objs_repeat_fits_tmux_arg_limit(
    monkeypatch: pytest.MonkeyPatch,
    server: Server,
) -> None:
    """Large extra argv lowers the copy count below tmux's 1,000-arg cap."""
    tmux = FakeTmux(lambda listing, row: 5 if listing == 0 else None)
    monkeypatch.setattr(neo, "tmux_cmd", tmux)

    fetch_objs(server, "list-panes", list_extra_args=["-a"] * 450)

    repeat = tmux.commands[1]
    assert repeat.count("list-panes") == 2
    assert len(repeat) < 1000

    one_copy_tmux = FakeTmux(lambda listing, row: 5 if listing == 0 else None)
    monkeypatch.setattr(neo, "tmux_cmd", one_copy_tmux)
    fetch_objs(server, "list-panes", list_extra_args=["-a"] * 500)
    assert one_copy_tmux.commands[1].count("list-panes") == 1

    floor_tmux = FakeTmux(lambda listing, row: 5 if listing == 0 else None)
    monkeypatch.setattr(neo, "tmux_cmd", floor_tmux)
    fetch_objs(server, "list-panes", list_extra_args=["-a"] * 1000)
    assert floor_tmux.commands[1].count("list-panes") == 1


def test_fetch_objs_logs_a_repeated_listing(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    server: Server,
) -> None:
    """A listing that needed repeating leaves one warning."""
    monkeypatch.setattr(
        neo,
        "tmux_cmd",
        FakeTmux(lambda listing, row: 5 if listing == 0 else None),
    )

    with caplog.at_level(logging.WARNING, logger="libtmux.neo"):
        fetch_objs(server, "list-panes")

    records = [record for record in caplog.records if record.name == "libtmux.neo"]
    assert [record.levelno for record in records] == [logging.WARNING]
    assert getattr(records[0], "tmux_subcommand", None) == "list-panes"


def test_merge_listings_rejects_copies_of_different_objects() -> None:
    """Rows are only combined when every copy lists the same objects."""
    fields = ("pane_id", "pane_title")
    first, second, other = (
        f"%{number}{FORMAT_SEPARATOR}title{FORMAT_SEPARATOR}" for number in range(3)
    )

    assert _merge_listings([[first, None], [None, second]], fields) == [first, second]
    moved = [[first, None, second], [other, second, None]]
    assert _merge_listings(moved, fields) is None
    assert _merge_listings([[first, None], [None, second, other, None]], fields) is None
    assert _merge_listings([[first, None], [None, None]], fields) is None
    assert _merge_listings([[first, None]], fields) is None
    assert _merge_listings([[], []], fields) == []
    assert _merge_listings([[], [first]], fields) == [first]
    assert _merge_listings([[], None], fields) is None


def test_merge_listings_rejects_duplicate_row_keys() -> None:
    """Duplicate identities in the merged rows are rejected."""
    fields = ("session_id", "window_index", "window_id")
    dup = f"$0{FORMAT_SEPARATOR}0{FORMAT_SEPARATOR}@0{FORMAT_SEPARATOR}"
    assert _merge_listings([[dup, None], [None, dup]], fields, "list-windows") is None


def test_merge_listings_allows_linked_windows_with_distinct_indices() -> None:
    """A window linked at two indices in one session has distinct row keys."""
    fields = ("session_id", "window_index", "window_id", "window_active")
    sep = FORMAT_SEPARATOR
    w0 = f"$0{sep}0{sep}@0{sep}1{sep}"
    w1 = f"$0{sep}1{sep}@0{sep}0{sep}"
    assert _merge_listings([[w0, None], [None, w1]], fields, "list-windows") == [w0, w1]


def test_merge_listings_allows_external_field_drift_only() -> None:
    """OS-external fields may differ between copies; internal fields may not."""
    fields = ("pane_id", "pane_current_command", "pane_current_path", "pane_title")
    row_a = (
        f"%0{FORMAT_SEPARATOR}bash{FORMAT_SEPARATOR}"
        f"/tmp{FORMAT_SEPARATOR}same{FORMAT_SEPARATOR}"
    )
    row_b = (
        f"%0{FORMAT_SEPARATOR}sleep{FORMAT_SEPARATOR}"
        f"/var{FORMAT_SEPARATOR}same{FORMAT_SEPARATOR}"
    )
    row_title = (
        f"%0{FORMAT_SEPARATOR}bash{FORMAT_SEPARATOR}"
        f"/tmp{FORMAT_SEPARATOR}changed{FORMAT_SEPARATOR}"
    )
    other = (
        f"%1{FORMAT_SEPARATOR}bash{FORMAT_SEPARATOR}"
        f"/tmp{FORMAT_SEPARATOR}other{FORMAT_SEPARATOR}"
    )
    assert _merge_listings([[row_a, None], [row_b, other]], fields) == [row_b, other]
    assert _merge_listings([[row_a, None], [row_b, None], [None, other]], fields) == [
        row_a,
        other,
    ]
    assert _merge_listings([[row_a, None], [row_title, other]], fields) == [
        row_title,
        other,
    ]
    assert (
        _merge_listings([[row_a, None], [row_title, None], [None, other]], fields)
        is None
    )


def test_merge_listings_enforces_single_moment_consistency_invariants() -> None:
    """Disjoint cuts cannot combine rows from two different server moments."""
    # Server field mismatch
    s_fields = ("pid", "session_id")
    s0 = f"100{FORMAT_SEPARATOR}$0{FORMAT_SEPARATOR}"
    s1 = f"200{FORMAT_SEPARATOR}$1{FORMAT_SEPARATOR}"
    assert _merge_listings([[s0, None], [None, s1]], s_fields, "list-sessions") is None

    # Session field mismatch
    sep = FORMAT_SEPARATOR
    sess_fields = ("session_id", "session_name", "window_id", "window_index")
    sa = f"$0{sep}one{sep}@0{sep}0{sep}"
    sb = f"$0{sep}two{sep}@1{sep}1{sep}"
    assert (
        _merge_listings([[sa, None], [None, sb]], sess_fields, "list-windows") is None
    )

    # Winlink field mismatch across panes
    wl_fields = ("session_id", "window_index", "window_id", "pane_id", "window_name")
    wa = f"$0{sep}0{sep}@0{sep}%0{sep}a{sep}"
    wb = f"$0{sep}0{sep}@0{sep}%1{sep}b{sep}"
    assert _merge_listings([[wa, None], [None, wb]], wl_fields, "list-panes") is None

    # Two active windows in the same session
    w_fields = ("session_id", "window_index", "window_id", "window_active")
    w0 = f"$0{sep}0{sep}@0{sep}1{sep}"
    w1 = f"$0{sep}1{sep}@1{sep}1{sep}"
    assert _merge_listings([[w0, None], [None, w1]], w_fields, "list-windows") is None

    # window_active disagrees with active_window_index
    wi_fields = (
        "session_id",
        "window_index",
        "window_id",
        "window_active",
        "active_window_index",
    )
    wi0 = (
        f"$0{FORMAT_SEPARATOR}0{FORMAT_SEPARATOR}@0{FORMAT_SEPARATOR}"
        f"1{FORMAT_SEPARATOR}1{FORMAT_SEPARATOR}"
    )
    wi1 = (
        f"$0{FORMAT_SEPARATOR}1{FORMAT_SEPARATOR}@1{FORMAT_SEPARATOR}"
        f"0{FORMAT_SEPARATOR}1{FORMAT_SEPARATOR}"
    )
    assert (
        _merge_listings([[wi0, None], [None, wi1]], wi_fields, "list-windows") is None
    )

    # Two active panes in the same winlink
    p_fields = ("session_id", "window_index", "window_id", "pane_id", "pane_active")
    p0 = (
        f"$0{FORMAT_SEPARATOR}0{FORMAT_SEPARATOR}@0{FORMAT_SEPARATOR}"
        f"%0{FORMAT_SEPARATOR}1{FORMAT_SEPARATOR}"
    )
    p1 = (
        f"$0{FORMAT_SEPARATOR}0{FORMAT_SEPARATOR}@0{FORMAT_SEPARATOR}"
        f"%1{FORMAT_SEPARATOR}1{FORMAT_SEPARATOR}"
    )
    assert _merge_listings([[p0, None], [None, p1]], p_fields, "list-panes") is None


@pytest.mark.parametrize(
    ("raw", "field_count", "copies", "filtered", "expected", "expected_hook"),
    [
        ("\n\n", 2, 1, False, [[None, None]], False),
        ("\n\n", 2, 3, False, [None, None, None], False),
        (
            f"\n{_row_start(2)}a{FORMAT_SEPARATOR}b{FORMAT_SEPARATOR}end\n",
            2,
            3,
            False,
            [None, None, None],
            False,
        ),
        (
            f"\n{_row_start(0)}a{FORMAT_SEPARATOR}b{FORMAT_SEPARATOR}end\n",
            2,
            2,
            False,
            [[None, f"a{FORMAT_SEPARATOR}b{FORMAT_SEPARATOR}"], []],
            False,
        ),
        (
            (
                f"{_row_start(0)}a{FORMAT_SEPARATOR}b{FORMAT_SEPARATOR}end\n\n"
                f"{_row_start(0)}a{FORMAT_SEPARATOR}b{FORMAT_SEPARATOR}end\n"
            ),
            2,
            2,
            False,
            [
                [
                    f"a{FORMAT_SEPARATOR}b{FORMAT_SEPARATOR}",
                    None,
                    f"a{FORMAT_SEPARATOR}b{FORMAT_SEPARATOR}",
                ],
                [],
            ],
            False,
        ),
        (
            (
                f"{_row_start(0)}a{FORMAT_SEPARATOR}b{FORMAT_SEPARATOR}end\n\n"
                f"{_row_start(1)}a{FORMAT_SEPARATOR}b{FORMAT_SEPARATOR}end\n"
            ),
            2,
            3,
            False,
            [None, None, []],
            False,
        ),
        (
            f"{_row_start(0)}a{FORMAT_SEPARATOR}b{FORMAT_SEPARATOR}end\n\n",
            2,
            2,
            False,
            [None, None],
            False,
        ),
        (
            (
                f"{_row_start(0)}a{FORMAT_SEPARATOR}b{FORMAT_SEPARATOR}end\n"
                f"{_row_start(1)}a{FORMAT_SEPARATOR}b{FORMAT_SEPARATOR}end\n\n"
            ),
            2,
            2,
            False,
            [
                [f"a{FORMAT_SEPARATOR}b{FORMAT_SEPARATOR}"],
                [f"a{FORMAT_SEPARATOR}b{FORMAT_SEPARATOR}", None],
            ],
            False,
        ),
        (
            (
                f"{_row_start(0)}a{FORMAT_SEPARATOR}b{FORMAT_SEPARATOR}end\n"
                f"r1{FORMAT_SEPARATOR}a{FORMAT_SEPARATOR}b{FORMAT_SEPARATOR}end\n"
            ),
            2,
            2,
            False,
            [
                [f"a{FORMAT_SEPARATOR}b{FORMAT_SEPARATOR}"],
                [f"a{FORMAT_SEPARATOR}b{FORMAT_SEPARATOR}"],
            ],
            True,
        ),
        (f"r0{FORMAT_SEPARATOR}\n", 2, 1, False, [[None]], True),
        (
            (
                f"{_row_start(0)}0{FORMAT_SEPARATOR}end\n"
                f"{_row_start(0)}1{FORMAT_SEPARATOR}a{FORMAT_SEPARATOR}b{FORMAT_SEPARATOR}end\n"
                f"{_row_start(0)}1{FORMAT_SEPARATOR}a{FORMAT_SEPARATOR}\n"
            ),
            2,
            1,
            True,
            [[_RowState.SKIPPED, f"a{FORMAT_SEPARATOR}b{FORMAT_SEPARATOR}", None]],
            False,
        ),
        (f"r0{FORMAT_SEPARATOR}\n", 2, 1, True, [[None]], True),
        ("r0\n", 2, 1, False, [[None]], True),
        ("r0\nr1\n", 2, 2, False, [[None], [None]], True),
        (
            f"r0\n{_row_start(0)}a{FORMAT_SEPARATOR}b{FORMAT_SEPARATOR}end\n",
            2,
            1,
            False,
            [[None, f"a{FORMAT_SEPARATOR}b{FORMAT_SEPARATOR}"]],
            True,
        ),
        (
            f"{_row_start(0)}a{FORMAT_SEPARATOR}b{FORMAT_SEPARATOR}end\nr0\n",
            2,
            1,
            False,
            [[f"a{FORMAT_SEPARATOR}b{FORMAT_SEPARATOR}", None]],
            True,
        ),
        (
            f"{_row_start(0)}1{FORMAT_SEPARATOR}dir\nr0{FORMAT_SEPARATOR}partial\n",
            3,
            1,
            True,
            [[None]],
            False,
        ),
        (f"{_row_start(0)}a{FORMAT_SEPARATOR}", 2, 1, False, [[None]], False),
        (
            (
                f"{_row_start(0)}dir\nsub{FORMAT_SEPARATOR}\n"
                f"{_row_start(1)}foo\n{FORMAT_SEPARATOR}r0{FORMAT_SEPARATOR}end\n"
            ),
            2,
            2,
            False,
            [[None], [f"foo\n{FORMAT_SEPARATOR}r0{FORMAT_SEPARATOR}"]],
            False,
        ),
        (
            (
                f"{_row_start(0)}dir\nr1{FORMAT_SEPARATOR}v0{FORMAT_SEPARATOR}\n"
                f"{_row_start(0)}a{FORMAT_SEPARATOR}b{FORMAT_SEPARATOR}end\n"
                f"{_row_start(1)}dir\nr1{FORMAT_SEPARATOR}v0{FORMAT_SEPARATOR}end\n"
                f"{_row_start(1)}a{FORMAT_SEPARATOR}b{FORMAT_SEPARATOR}end\n"
            ),
            2,
            2,
            False,
            [
                [None, f"a{FORMAT_SEPARATOR}b{FORMAT_SEPARATOR}"],
                [
                    f"dir\nr1{FORMAT_SEPARATOR}v0{FORMAT_SEPARATOR}",
                    f"a{FORMAT_SEPARATOR}b{FORMAT_SEPARATOR}",
                ],
            ],
            False,
        ),
        (
            (
                f"{_row_start(0)}a\n{_row_start(0)}b\n"
                f"{_row_start(1)}x{FORMAT_SEPARATOR}y{FORMAT_SEPARATOR}end\n"
            ),
            2,
            2,
            False,
            [[None, None], [f"x{FORMAT_SEPARATOR}y{FORMAT_SEPARATOR}"]],
            False,
        ),
        (
            (
                f"{_row_start(0)}foo{FORMAT_SEPARATOR}\n"
                f"{_row_start(0)}end\nbar{FORMAT_SEPARATOR}baz{FORMAT_SEPARATOR}end\n"
            ),
            2,
            1,
            False,
            [[None, f"end\nbar{FORMAT_SEPARATOR}baz{FORMAT_SEPARATOR}"]],
            False,
        ),
        (
            f"{_row_start(0)}a\nr0h{FORMAT_SEPARATOR}b{FORMAT_SEPARATOR}end\n",
            2,
            1,
            False,
            [[f"a\nr0h{FORMAT_SEPARATOR}b{FORMAT_SEPARATOR}"]],
            False,
        ),
    ],
    ids=[
        "single-copy-blanks",
        "multi-copy-blanks",
        "leading-blank-copy2",
        "leading-blank-copy0",
        "middle-blank-copy0",
        "blank-between-copies",
        "trailing-blank-before-copy1",
        "trailing-blank-final-copy",
        "hook-flag-on-copy1",
        "hook-flag-on-cut-row",
        "filtered-skip-match-cut",
        "filtered-cut-before-marker",
        "bare-prefix-cut-single",
        "bare-prefix-cut-two-copies",
        "bare-prefix-before-whole",
        "bare-prefix-after-whole",
        "filtered-dir-r0-stays-one-cut",
        "cut-missing-newline-eof",
        "spoofed-r0-in-whole-row",
        "cut-r1-backtracks",
        "consecutive-cuts",
        "end-field-backtracks",
        "r0h-field-stays-whole",
    ],
)
def test_parse_framed_listings_valid_cases(
    raw: str,
    field_count: int,
    copies: int,
    filtered: bool,
    expected: list[list[str | _RowState | None] | None],
    expected_hook: bool,
) -> None:
    """Parse blank rows, hook prefixes, filtered rows, and boundary spoofs."""
    parsed, hook = _parse_framed_listings(
        raw, field_count, copies=copies, filtered=filtered
    )
    assert parsed == expected
    assert hook is expected_hook


@pytest.mark.parametrize(
    ("raw", "field_count", "copies", "match"),
    [
        (f"{_row_start(0)}a{FORMAT_SEPARATOR}end\n", 2, 1, "could not be parsed"),
        (
            (
                f"{_row_start(1)}a{FORMAT_SEPARATOR}b{FORMAT_SEPARATOR}end\n"
                f"{_row_start(0)}a{FORMAT_SEPARATOR}b{FORMAT_SEPARATOR}end\n"
            ),
            2,
            2,
            "could not be parsed",
        ),
        (
            f"noise\n{_row_start(0)}a{FORMAT_SEPARATOR}b{FORMAT_SEPARATOR}end\n",
            2,
            1,
            "could not be parsed",
        ),
        (
            f"{_row_start(0)}a{FORMAT_SEPARATOR}b{FORMAT_SEPARATOR}end\nnoise\n",
            2,
            1,
            "could not be parsed",
        ),
        (
            f"{_row_start(1)}a{FORMAT_SEPARATOR}b{FORMAT_SEPARATOR}end\nr0\n",
            2,
            2,
            "could not be parsed",
        ),
        (
            f"{_row_start(0)}a{FORMAT_SEPARATOR}b{FORMAT_SEPARATOR}junk\n",
            2,
            1,
            "could not be parsed",
        ),
        (
            f"{_row_start(0)}a{FORMAT_SEPARATOR}b{FORMAT_SEPARATOR}c{FORMAT_SEPARATOR}\n",
            2,
            1,
            "could not be parsed",
        ),
        (
            f"r²{FORMAT_SEPARATOR}a{FORMAT_SEPARATOR}b{FORMAT_SEPARATOR}end\n",
            2,
            2,
            "could not be parsed",
        ),
        (
            f"{_row_start(0)}dir\nr\u0660{FORMAT_SEPARATOR}a{FORMAT_SEPARATOR}b{FORMAT_SEPARATOR}end\n",
            2,
            2,
            "could not be parsed",
        ),
        (
            f"r00{FORMAT_SEPARATOR}a{FORMAT_SEPARATOR}b{FORMAT_SEPARATOR}end\n",
            2,
            2,
            "could not be parsed",
        ),
        (
            f"r01{FORMAT_SEPARATOR}a{FORMAT_SEPARATOR}b{FORMAT_SEPARATOR}end\n",
            2,
            2,
            "could not be parsed",
        ),
        (f"{_row_start(0)}end\n", 0, 1, "expected positive field_count"),
        ("", 2, 0, "expected positive copies"),
        (
            f"{_row_start(0)}a{FORMAT_SEPARATOR}b{FORMAT_SEPARATOR}end\n",
            2,
            -1,
            "expected positive copies",
        ),
    ],
    ids=[
        "wrong-sep-count",
        "non-monotonic-copy",
        "leading-noise",
        "trailing-noise",
        "non-monotonic-bare-prefix",
        "trailing-junk-after-sep",
        "too-many-seps-cut",
        "unicode-superscript-digit",
        "arabic-indic-digit",
        "leading-zero-r00",
        "leading-zero-r01",
        "zero-field-count",
        "zero-copies",
        "negative-copies",
    ],
)
def test_parse_framed_listings_invalid_cases(
    raw: str,
    field_count: int,
    copies: int,
    match: str,
) -> None:
    """Reject malformed copy tags, separator counts, and non-positive bounds."""
    with pytest.raises(exc.LibTmuxException, match=match):
        _parse_framed_listings(raw, field_count, copies=copies)


def test_parse_framed_listings_rejects_bad_filtered_marker() -> None:
    """A single-token filtered cut row with non-empty text before newline fails."""
    with pytest.raises(exc.LibTmuxException, match="could not be parsed"):
        _parse_framed_listings(
            f"{_row_start(0)}badmarker\n",
            2,
            copies=1,
            filtered=True,
        )


@pytest.mark.parametrize("prefix_cut", [f"r0{FORMAT_SEPARATOR}\n", "r0\n"])
def test_run_framed_listing_prefix_cut_disables_copy_amplification(
    prefix_cut: str,
) -> None:
    """A cut inside the hook probe fails closed and keeps one copy per retry."""
    import logging

    calls: list[t.Sequence[str]] = []

    def fake_run(
        command: t.Sequence[str],
        _remaining: float | None,
    ) -> neo.tmux_cmd:
        calls.append(command)
        proc = object.__new__(neo.tmux_cmd)
        proc.cmd = ["tmux", *command]
        proc.returncode = 0
        proc.stderr = []
        if len(calls) == 1:
            proc._stdout_text = prefix_cut
        else:
            proc._stdout_text = f"{_row_start(0)}%0{FORMAT_SEPARATOR}end\n"
        return proc

    records = neo._run_framed_listing(
        list_cmd="list-panes",
        fields=("pane_id",),
        row_body=f"#{{pane_id}}{FORMAT_SEPARATOR}{neo._ROW_END_EXPR}",
        base_args=("-a",),
        filtered=False,
        sep=FORMAT_SEPARATOR,
        row_end=neo._ROW_END,
        effective_timeout=None,
        run_cmd=fake_run,
        warn_logger=logging.getLogger("libtmux.neo"),
    )
    assert records == [f"%0{FORMAT_SEPARATOR}"]
    assert len(calls) == 2
    assert calls[0].count(";") == 0
    assert calls[1].count(";") == 0


def test_parse_framed_listings_linear_on_repeated_cut_rows() -> None:
    """Memoized DAG search stays fast on repeated multi-candidate cut rows."""
    sep = FORMAT_SEPARATOR
    field_count = 136
    prefix = f"{_row_start(0)}x\n{_row_start(0)}y\n" * 500
    good = prefix + f"{_row_start(0)}" + sep.join(["z"] * field_count) + f"{sep}end\n"
    bad = (
        prefix
        + f"{_row_start(0)}"
        + sep.join(["z"] * (field_count + 1))
        + f"{sep}end\n"
    )

    started = time.monotonic()
    parsed, hook = _parse_framed_listings(good, field_count, copies=1)
    good_elapsed = time.monotonic() - started
    assert good_elapsed < 0.5
    assert parsed == [[None] * 1000 + [sep.join(["z"] * field_count) + sep]]
    assert hook is False

    started = time.monotonic()
    with pytest.raises(exc.LibTmuxException, match="could not be parsed"):
        _parse_framed_listings(bad, field_count, copies=1)
    bad_elapsed = time.monotonic() - started
    assert bad_elapsed < 0.5

    # Dense 3-copy monotonic input also stays fast in good and failing paths
    c3_fields = 20
    c3_prefix = (
        f"{_row_start(0)}x\n" * 34
        + f"{_row_start(1)}x\n" * 33
        + f"{_row_start(2)}x\n" * 33
    )
    c3_good = (
        c3_prefix + f"{_row_start(2)}" + sep.join(["z"] * c3_fields) + f"{sep}end\n"
    )
    c3_bad = (
        c3_prefix
        + f"{_row_start(2)}"
        + sep.join(["z"] * (c3_fields + 1))
        + f"{sep}end\n"
    )

    started = time.monotonic()
    parsed, hook = _parse_framed_listings(c3_good, c3_fields, copies=3)
    assert time.monotonic() - started < 0.5
    assert parsed == [
        [None] * 34,
        [None] * 33,
        [None] * 33 + [sep.join(["z"] * c3_fields) + sep],
    ]
    assert hook is False

    started = time.monotonic()
    with pytest.raises(exc.LibTmuxException, match="could not be parsed"):
        _parse_framed_listings(c3_bad, c3_fields, copies=3)
    assert time.monotonic() - started < 0.5


def test_fetch_objs_hook_seen_on_attempt_0_drops_to_single_copy(
    monkeypatch: pytest.MonkeyPatch,
    server: Server,
) -> None:
    """An active ``after-list-*`` hook on attempt 0 keeps all retries single-copy."""

    def cut(listing: int, row: int) -> int | None:
        return 0 if listing < 4 else None

    tmux = FakeTmux(cut, hook_set=True)
    monkeypatch.setattr(neo, "tmux_cmd", tmux)

    rows = fetch_objs(server, "list-panes")

    assert [row["pane_id"] for row in rows] == ["%0", "%1", "%2"]
    assert [cmd.count("list-panes") for cmd in tmux.commands] == [1, 1, 1, 1, 1]


def test_fetch_objs_all_rows_cut_with_hook_never_amplifies(
    monkeypatch: pytest.MonkeyPatch,
    server: Server,
) -> None:
    """All-rows-cut listings with an active hook fire at most 5 times total."""
    tmux = FakeTmux(lambda listing, row: 0, rows=2, hook_set=True)
    monkeypatch.setattr(neo, "tmux_cmd", tmux)

    with pytest.raises(exc.LibTmuxException, match="cut list-panes rows short"):
        fetch_objs(server, "list-panes")

    assert [cmd.count("list-panes") for cmd in tmux.commands] == [1, 1, 1, 1, 1]


def test_fetch_objs_raises_on_nonzero_exit_with_empty_stderr(
    monkeypatch: pytest.MonkeyPatch,
    server: Server,
) -> None:
    """A nonzero exit without stderr raises instead of returning an empty list."""
    monkeypatch.setattr(
        neo,
        "tmux_cmd",
        FakeTmux(lambda listing, row: None, rows=0, returncode=1),
    )

    with pytest.raises(exc.LibTmuxException, match="exited with status 1"):
        fetch_objs(server, "list-panes")


def test_fetch_objs_raises_parse_error_for_extraneous_stdout(
    monkeypatch: pytest.MonkeyPatch,
    server: Server,
) -> None:
    """Unexpected stdout fails as a parse error on attempt 1, not a time limit."""
    tmux = FakeTmux(lambda listing, row: None, extra_stdout="hook-noise\n")
    monkeypatch.setattr(neo, "tmux_cmd", tmux)

    with pytest.raises(exc.LibTmuxException, match="could not be parsed"):
        fetch_objs(server, "list-panes")
    assert len(tmux.commands) == 1


def test_tmux_cmd_preserves_trailing_blank_line(session: Session) -> None:
    """``_stdout_text`` keeps trailing blank lines that ``stdout`` strips."""
    session_count = len(session.server.sessions)
    proc = session.server.cmd("list-sessions", "-F", "")
    assert proc.stdout == []
    assert proc._stdout_text == "\n" * session_count


def test_fetch_objs_does_not_fire_after_display_message_hook(
    session: Session,
) -> None:
    """Listing commands never run ``display-message`` or its after hook."""
    server = session.server
    server.cmd("set-hook", "-g", "after-display-message", "set-option -g @adm_fired 1")
    try:
        fetch_objs(server, "list-sessions")
        fetch_objs(server, "list-windows", list_extra_args=("-a",))
        fetch_objs(server, "list-panes", list_extra_args=("-a",))
        fetch_objs(server, "list-clients")
        proc = server.cmd("show-options", "-gv", "@adm_fired")
        assert proc.stdout == []
    finally:
        server.cmd("set-hook", "-gu", "after-display-message")
        server.cmd("set-option", "-gu", "@adm_fired")


def test_fetch_objs_list_clients_uses_only_readonly_commands(
    monkeypatch: pytest.MonkeyPatch,
    server: Server,
) -> None:
    """Both attempt 1 and repeats emit only ``list-clients`` subcommands."""
    tmux = FakeTmux(lambda listing, row: 1 if listing == 0 else None)
    monkeypatch.setattr(neo, "tmux_cmd", tmux)

    fetch_objs(server, "list-clients")

    assert len(tmux.commands) == 2
    for cmd in tmux.commands:
        assert "display-message" not in cmd
        assert "list-clients" in cmd


def test_fetch_objs_preserves_directory_named_like_markers(
    session: Session,
    tmp_path: pathlib.Path,
) -> None:
    """Directory names containing framing tokens round-trip intact."""
    for name in (
        "dir\nr0",
        "dir\nr1",
        "dir\nend",
        "dir\n0end",
        "dir\n1end",
        "dir\n",
    ):
        target = tmp_path / name
        target.mkdir(parents=True, exist_ok=True)
        win = session.new_window(start_directory=target, attach=False)
        panes = fetch_objs(session.server, "list-panes", list_extra_args=("-a",))
        matches = [row for row in panes if row.get("window_id") == str(win.window_id)]
        assert len(matches) == 1
        assert matches[0]["pane_current_path"] == str(target)


def test_fetch_objs_accepts_surrogateescape_filter(session: Session) -> None:
    """Non-UTF-8 surrogateescape paths in ``filter`` do not crash sizing."""
    raw_filter = "#{!=:#{pane_current_path},/tmp/\udcff}"
    rows = fetch_objs(session.server, "list-panes", filter=raw_filter)
    assert len(rows) >= 1


def test_fetch_objs_detects_live_after_list_hook(
    monkeypatch: pytest.MonkeyPatch,
    session: Session,
) -> None:
    """On tmux 3.5+, ``fetch_objs`` sees an active hook and drops to one copy."""
    if not has_gte_version("3.5", tmux_bin=session.server.tmux_bin):
        pytest.skip("tmux < 3.5 does not expand hook names in formats")
    server = session.server
    session.new_window(attach=False)
    real_tmux_cmd = neo.tmux_cmd
    calls: list[tuple[str | int, ...]] = []

    def cut_first(
        *args: str | int,
        tmux_bin: str | None = None,
        timeout: float | None = None,
    ) -> neo.tmux_cmd:
        proc = real_tmux_cmd(*args, tmux_bin=tmux_bin, timeout=timeout)
        calls.append(args)
        if len(calls) == 1:
            # Cut row 0 right after the prefix so only r0<SEP> survives.
            first_sep = proc._stdout_text.index(FORMAT_SEPARATOR)
            proc._stdout_text = proc._stdout_text[: first_sep + 1] + "\n"
        return proc

    monkeypatch.setattr(neo, "tmux_cmd", cut_first)
    server.cmd("set-hook", "-g", "after-list-windows", "set-option -g @alw_seen 1")
    try:
        rows = fetch_objs(
            server,
            "list-windows",
            list_extra_args=("-t", str(session.session_id)),
        )
        assert len(rows) == 2
        assert calls[0].count("list-windows") == 1
        assert calls[1].count("list-windows") == 1
    finally:
        server.cmd("set-hook", "-gu", "after-list-windows")
        server.cmd("set-option", "-gu", "@alw_seen")


def test_fetch_objs_rejects_hook_mutated_copies_without_hook_flag(
    monkeypatch: pytest.MonkeyPatch,
    server: Server,
) -> None:
    """Disjoint cuts with conflicting window_active are rejected by invariants."""

    # Attempt 0 cuts row 0.
    # Attempt 1: copy 0 (listing 1) keeps row 0 active=1 and cuts row 1;
    #            copy 1 (listing 2) cuts row 0 and sets row 1 active=1;
    #            copy 2 (listing 3) cuts both rows.
    # Overlapping rows never disagree, so only the cross-row invariant rejects it.
    def cut(listing: int, row: int) -> int | None:
        if listing == 0:
            return 5 if row == 0 else None
        if listing == 1:
            return 5 if row == 1 else None
        if listing == 2:
            return 5 if row == 0 else None
        if listing == 3:
            return 5
        return None

    def value_fn(listing: int, row: int, name: str) -> str:
        shared = {
            "pid": "1000",
            "start_time": "1700000000",
            "next_session_id": "$1",
            "session_id": "$0",
            "session_name": "main",
            "session_windows": "2",
            "active_window_index": "0",
            "last_window_index": "1",
            "session_stack": "0,1",
            "session_attached": "0",
            "session_group": "",
            "window_id": f"@{row}",
            "window_index": str(row),
            "window_name": f"win-{row}",
            "window_panes": "1",
            "window_layout": "abcd,80x24,0,0,0",
            "window_width": "80",
            "window_height": "24",
            "window_zoomed_flag": "0",
        }
        if name == "window_active":
            if listing == 2:
                return "1" if row == 1 else "0"
            return "1" if row == 0 else "0"
        return shared.get(name, f"{name}-{row}")

    tmux = FakeTmux(cut, rows=2, value_fn=value_fn)
    monkeypatch.setattr(neo, "tmux_cmd", tmux)

    rows = fetch_objs(server, "list-windows")

    assert [row["window_active"] for row in rows] == ["1", "0"]
    assert len(tmux.commands) == 3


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


@pytest.mark.parametrize(
    "raw_filter",
    [
        "",
        "0",
        "1",
        "00",
        "abc",
        "0 ",
        "0#",
        "1#",
        "0##",
        "0###",
        "a,b",
        "a#,b",
        "a}b",
        "a#}b",
        "1;",
        "0;",
        "#{==:0,0}",
        "#{==:0,1}",
        "#{?1,a#,b,c}",
        "#{m:*,#{pane_id}}",
        "#{pane_id}",
        "#[fg=red]x",
        "#(echo hi)",
        "#{unclosed",
        "#{@nl0}",
        "#{@nl1}",
        "#{@nl2}",
        "#{@sep}",
    ],
)
def test_fetch_objs_filter_matches_native_tmux_flag(
    session: Session,
    raw_filter: str,
) -> None:
    """In-format filtering matches ``-f`` truthiness across every tmux version."""
    server = session.server
    server.cmd("set-option", "-g", "@nl0", "0\nfoo")
    server.cmd("set-option", "-g", "@nl1", "\n")
    server.cmd("set-option", "-g", "@nl2", "0\n")
    server.cmd("set-option", "-g", "@sep", f"a{FORMAT_SEPARATOR}b")
    f_arg = f"{raw_filter[:-1]}\\;" if raw_filter.endswith(";") else raw_filter
    expected = server.cmd("list-panes", "-a", "-f", f_arg, "-F", "#{pane_id}").stdout
    rows = fetch_objs(
        server,
        "list-panes",
        list_extra_args=("-a",),
        filter=raw_filter,
    )
    assert [row["pane_id"] for row in rows] == expected


def test_wrap_filter_for_format_handles_trailing_hash_and_fallbacks() -> None:
    """``_wrap_filter_for_format`` handles versioned ``#`` and rejects bad syntax."""
    assert _wrap_filter_for_format("0#", "3.6") == "0##"
    assert _wrap_filter_for_format("0#", "3.7") == "0"
    assert _wrap_filter_for_format("#{unclosed", "3.8") is None
    assert _wrap_filter_for_format("#[fg=red,bold]", "3.8") is None
    assert _wrap_filter_for_format("#(echo a,b)", "3.8") is None
    assert _wrap_filter_for_format("#[unclosed", "3.8") is None
    assert _wrap_filter_for_format("#(unclosed", "3.8") is None
    assert _wrap_filter_for_format("a,b}c", "3.8") == "a#,b#}c"


def test_merge_listings_handles_filtered_rows() -> None:
    """Skipped rows merge cleanly and reject filter-result drift across copies."""
    sep = FORMAT_SEPARATOR
    fields = ("pane_id", "pane_title")
    matched = f"%0{sep}t0{sep}"
    assert _merge_listings(
        [[_RowState.SKIPPED, None], [None, matched]],
        fields,
    ) == [matched]
    assert (
        _merge_listings(
            [[_RowState.SKIPPED, None], [matched, None]],
            fields,
        )
        is None
    )
    assert (
        _merge_listings(
            [[_RowState.SKIPPED, None], [None, _RowState.SKIPPED]],
            fields,
        )
        == []
    )


def test_fetch_objs_detects_scoped_hook_on_filtered_out_pane(
    monkeypatch: pytest.MonkeyPatch,
    session: Session,
) -> None:
    """A session-scoped ``after-list-panes`` hook is seen on excluded rows."""
    if not has_gte_version("3.5", tmux_bin=session.server.tmux_bin):
        pytest.skip("tmux < 3.5 does not expand hook names in formats")
    server = session.server
    other_session = server.new_session(session_name="scoped_hook_other")
    assert session.session_id is not None and other_session.session_id is not None
    pane = session.active_window.active_pane
    assert pane is not None and pane.pane_id is not None
    real_tmux_cmd = neo.tmux_cmd
    calls: list[tuple[str | int, ...]] = []

    def cut_first(
        *args: str | int,
        tmux_bin: str | None = None,
        timeout: float | None = None,
    ) -> neo.tmux_cmd:
        proc = real_tmux_cmd(*args, tmux_bin=tmux_bin, timeout=timeout)
        calls.append(args)
        if len(calls) == 1:
            proc._stdout_text = proc._stdout_text.replace(f"{_ROW_END}\n", "\n", 1)
        return proc

    monkeypatch.setattr(neo, "tmux_cmd", cut_first)
    server.cmd(
        "set-hook",
        "-t",
        other_session.session_id,
        "after-list-panes",
        "set -g @p 1",
    )
    try:
        rows = fetch_objs(
            server,
            "list-panes",
            list_extra_args=("-a",),
            filter=f"#{{==:#{{session_id}},{session.session_id}}}",
        )
        assert [row["pane_id"] for row in rows] == [pane.pane_id]
        assert calls[0].count("list-panes") == 1
        assert calls[1].count("list-panes") == 1
    finally:
        server.cmd(
            "set-hook",
            "-u",
            "-t",
            other_session.session_id,
            "after-list-panes",
        )
        server.cmd("set-option", "-gu", "@p")


def test_fetch_objs_c_locale_non_ascii_and_surrogateescape(
    session: Session,
) -> None:
    """``search_panes`` handles non-ASCII UTF-8 and raw bytes under ``LC_ALL=C``."""
    import os
    import subprocess
    import sys

    pane = session.active_window.active_pane
    assert pane is not None
    pane.set_title("caf\u00e9")
    other = session.new_window(attach=False).active_pane
    assert other is not None
    other.set_title("plain")
    session.server.set_buffer("caf\u00e9", buffer_name="caf\u00e9_buf")

    env = {
        **os.environ,
        "PYTHONUTF8": "0",
        "PYTHONCOERCECLOCALE": "0",
        "LC_ALL": "C",
    }
    code = (
        "from libtmux.server import Server\n"
        f"s = Server(socket_name={session.server.socket_name!r}, "
        f"tmux_bin={session.server.tmux_bin!r})\n"
        "r1 = s.search_panes(filter='#{==:#{pane_title},caf\\u00e9}')\n"
        "assert len(r1) == 1 and r1[0].pane_title == 'caf\\u00e9', r1\n"
        "r2 = s.search_panes(filter='#{!=:#{pane_current_path},/tmp/\\udcff}')\n"
        "assert len(r2) >= 2, r2\n"
        "r3 = s.search_panes(filter='1;')\n"
        "assert len(r3) >= 2 and any(p.pane_title == 'caf\\u00e9' for p in r3), r3\n"
        "b1 = s.list_buffers(\n"
        "    format_string='#{buffer_name},#{buffer_sample}',\n"
        "    filter='#{==:#{buffer_name},caf\\u00e9_buf}',\n"
        ")\n"
        "assert b1 == ['caf\\u00e9_buf,caf\\u00e9'], b1\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_fetch_objs_malformed_trailing_semicolon_fallback(session: Session) -> None:
    """Malformed filters ending in ``;`` escape ``;`` on the ``-f`` fallback."""
    rows = fetch_objs(session.server, "list-panes", filter="#{1;")
    assert rows == []


def test_fetch_objs_sigstop_never_silently_drops_filtered_panes(
    session: Session,
) -> None:
    """Under tmux 3.7+ 100 ms timeouts, ``search_panes`` never omits matching panes."""
    import os
    import random
    import signal
    import threading

    if not has_gte_version("3.7", tmux_bin=session.server.tmux_bin):
        pytest.skip("tmux < 3.7 has no 100 ms format time limit")
    server = session.server
    for _ in range(19):
        session.new_window(window_shell="sleep 60", attach=False)
    expected_count = len(server.panes)
    # Long valid filter that always evaluates true.
    true_filter = "#{&&:" + ",".join(["#{!=:#{pane_id},%9999}"] * 60 + ["1"]) + "}"
    pid = int(server.cmd("display-message", "-p", "#{pid}").stdout[0])
    done = threading.Event()
    rng = random.Random(0)

    def pause_server() -> None:
        while not done.is_set():
            time.sleep(rng.uniform(0.002, 0.02))
            try:
                os.kill(pid, signal.SIGSTOP)
                time.sleep(0.12)
            finally:
                os.kill(pid, signal.SIGCONT)

    thread = threading.Thread(target=pause_server)
    thread.start()
    completed = 0
    try:
        for _ in range(15):
            try:
                panes = server.search_panes(filter=true_filter)
            except exc.LibTmuxException as err:
                assert "cut list-panes rows short" in str(err)
                continue
            assert len(panes) == expected_count
            completed += 1
    finally:
        done.set()
        thread.join()
    assert completed > 0


@pytest.mark.parametrize(
    ("expr", "version", "expected"),
    [
        ("#(echo #{foo)", "3.8", None),
        ("#[#{foo]", "3.8", None),
        ("#[a[b]#{x]", "3.8", None),
        ("#{buffer_name}#[#{foo]", "3.8", None),
        ("0#", "3.7a", "0"),
        ("0#", "3.7c", "0"),
        ("0#", "next-3.9", "0"),
        ("0#", "3.6", "0##"),
    ],
)
def test_wrap_filter_for_format_handles_nested_braces_and_point_releases(
    expr: str,
    version: str,
    expected: str | None,
) -> None:
    """Reject ``#{`` inside ``#(...)``/``#[...]`` and handle patch/next releases."""
    assert _wrap_filter_for_format(expr, version) == expected


@pytest.mark.parametrize(
    "raw",
    [
        f"{_row_start(0)}badmarker{FORMAT_SEPARATOR}\n",
        f"{_row_start(0)}0{FORMAT_SEPARATOR}junk\n",
    ],
)
def test_parse_framed_listings_rejects_corrupt_single_field_filtered_row(
    raw: str,
) -> None:
    """Reject corrupt filtered rows even when only one field precedes the cut."""
    with pytest.raises(exc.LibTmuxException, match="could not be parsed"):
        _parse_framed_listings(raw, 2, copies=1, filtered=True)


def test_parse_framed_listings_accepts_cut_filtered_zero_row() -> None:
    """Accept a filtered row cut right after the ``0`` flag separator."""
    parsed, hook = _parse_framed_listings(
        f"{_row_start(0)}0{FORMAT_SEPARATOR}\n",
        2,
        copies=1,
        filtered=True,
    )
    assert parsed == [[None]]
    assert hook is False
