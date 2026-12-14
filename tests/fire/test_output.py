"""Native pane views, scrollback ranges, and bounded output capture."""

from __future__ import annotations

import typing as t

import pytest

from libtmux import Format
from libtmux.common import has_gte_version

from .support import wait_for, worker

if t.TYPE_CHECKING:
    from .support import Arena, Child

pytestmark = pytest.mark.flaky(reruns=0)
_HISTORY = tuple(f"line-{n}" for n in range(9))


def _rows(child: Child, *flags: str) -> list[str]:
    data = child.arena.native("capture-pane", "-p", "-t", child.target, *flags)
    return data.decode().rstrip("\n").splitlines()


@pytest.mark.parametrize(
    ("start", "end", "first", "stop"),
    [
        pytest.param(None, None, 5, 9, id="visible-grid"),
        pytest.param(0, 0, 5, 6, id="first-visible-row"),
        pytest.param(3, 3, 8, 9, id="last-visible-row"),
        pytest.param(1, 2, 6, 8, id="interior-visible-range"),
        pytest.param(2, None, 7, 9, id="open-ended-visible-range"),
        pytest.param(None, 1, 5, 7, id="implicit-visible-start"),
        pytest.param(-1, -1, 4, 5, id="nearest-history-row"),
        pytest.param(-5, -5, 0, 1, id="oldest-history-row"),
        pytest.param(-4, -3, 1, 3, id="interior-history-range"),
        pytest.param(-2, -1, 3, 5, id="last-two-history-rows"),
        pytest.param(-1, 0, 4, 6, id="straddles-history-seam"),
        pytest.param(-5, 1, 0, 7, id="history-through-visible-middle"),
        pytest.param(-3, 3, 2, 9, id="recent-history-to-bottom"),
        pytest.param(-3, None, 2, 9, id="open-ended-history-range"),
        pytest.param(-40, 0, 0, 6, id="clamp-before-retained-history"),
        pytest.param(2, 40, 7, 9, id="clamp-after-viewport"),
        pytest.param("-", -1, 0, 5, id="oldest-history-sentinel"),
        pytest.param("-", "-", 0, 9, id="whole-retained-buffer"),
    ],
)
def test_fire_history_range(
    fire: Arena,
    start: t.Literal["-"] | int | None,
    end: t.Literal["-"] | int | None,
    first: int,
    stop: int,
) -> None:
    """Compare a requested range with the sequence written by the child."""
    child = fire.program("\r\n".join(_HISTORY).encode(), rows=4)
    child.wait_title(0)
    flags = []
    if start is not None:
        flags.extend(("-S", str(start)))
    if end is not None:
        flags.extend(("-E", str(end)))
    assert child.pane.capture_pane(start=start, end=end) == list(_HISTORY[first:stop])
    assert _rows(child, *flags) == list(_HISTORY[first:stop])


@pytest.mark.parametrize(
    ("data", "cols", "join", "expected"),
    [
        pytest.param(b"", 12, False, [], id="known-blank-view"),
        pytest.param(b"one row", 12, False, ["one row"], id="single-visible-row"),
        pytest.param(
            b"one\r\n\r\ntwo", 12, False, ["one", "", "two"], id="interior-blank-row"
        ),
        pytest.param(
            b"memory\rnew",
            12,
            False,
            ["newory"],
            id="overwritten-prefix-retains-suffix",
        ),
        pytest.param(
            b"memory\rnew\x1b[K", 12, False, ["new"], id="erase-after-rewrite"
        ),
        pytest.param(b"hello\b!", 12, False, ["hell!"], id="backspace-overwrite"),
        pytest.param(b"a\ab", 12, False, ["ab"], id="bell-is-not-visible-text"),
        pytest.param(
            b"\x1b[2;4Hpoint", 12, False, ["", "   point"], id="addressed-row"
        ),
        pytest.param(b"abcdef", 6, False, ["abcdef"], id="exact-right-edge"),
        pytest.param(b"abcdefG", 6, False, ["abcdef", "G"], id="soft-wrap"),
        pytest.param(b"abcdefG", 6, True, ["abcdefG"], id="join-soft-wrap"),
        pytest.param(
            b"abcdefG\r\nnext",
            6,
            True,
            ["abcdefG", "next"],
            id="join-preserves-hard-line",
        ),
        pytest.param("héllo".encode(), 12, False, ["héllo"], id="utf8-text"),
        pytest.param(
            "cafe\u0301".encode(), 12, False, ["cafe\u0301"], id="combining-text"
        ),
        pytest.param(
            "ab界z".encode(), 4, False, ["ab界", "z"], id="wide-cell-at-right-edge"
        ),
        pytest.param(b"edge   ", 12, False, ["edge"], id="plain-capture-trims-tail"),
        pytest.param(
            b"discard\x1b[2J\x1b[Hkeep", 12, False, ["keep"], id="clear-and-home"
        ),
    ],
)
def test_fire_visible_projection(
    fire: Arena, data: bytes, cols: int, join: bool, expected: list[str]
) -> None:
    """Read visible text after native tmux consumes a fresh title milestone."""
    child = fire.program(data, cols=cols)
    child.wait_title(0)
    flags = ("-J",) if join else ()
    assert child.pane.capture_pane(join_wrapped=join) == expected
    assert _rows(child, *flags) == expected


def test_fire_tab_capture(fire: Arena) -> None:
    """Observe the tab stop and the selected tmux release's text projection."""
    child = fire.program(b"a\tz", cols=12)
    child.wait_title(0)
    preserve_tab = has_gte_version("3.6", tmux_bin=str(fire.executable))
    expected = ["a\tz"] if preserve_tab else ["a       z"]
    assert fire.display(child.target, "#{cursor_x}") == "9"
    assert _rows(child) == expected
    assert child.pane.capture_pane() == expected


@pytest.mark.parametrize(
    ("sequence", "styled"),
    [
        pytest.param(b"\x1b[31m", "\x1b[31mword", id="red-foreground"),
        pytest.param(b"\x1b[4m", "\x1b[4mword", id="underline-attribute"),
        pytest.param(b"\x1b[7m", "\x1b[7mword", id="reverse-video-attribute"),
    ],
)
def test_fire_styled_capture(fire: Arena, sequence: bytes, styled: str) -> None:
    """Distinguish tmux's styled capture from text projection of the same row."""
    child = fire.program(sequence + b"word\x1b[0m")
    child.wait_title(0)
    assert child.pane.capture_pane() == ["word"]
    public = child.pane.capture_pane(escape_sequences=True)
    assert public == _rows(child, "-e")
    assert public is not None and public[0].startswith(styled)


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(b"", id="empty-observed-window"),
        pytest.param(b"visible text", id="printable-output"),
        pytest.param(b"left\rright", id="carriage-return"),
        pytest.param(b"first\nsecond", id="line-feed"),
        pytest.param(b"first\r\nsecond", id="crlf"),
        pytest.param(b"tab\tend", id="horizontal-tab"),
        pytest.param(b"typo\b!", id="backspace"),
        pytest.param(b"\x00NUL", id="nul-before-text"),
        pytest.param(b"a\ab", id="bell"),
        pytest.param(b"bare\x7f", id="delete-byte"),
        pytest.param(b"\xff\x80\xfe", id="invalid-utf8"),
        pytest.param("é漢👩‍💻".encode(), id="multibyte-utf8"),
        pytest.param(b"\x1b[31mred\x1b[0m", id="sgr-sequence"),
        pytest.param(b"before\r\x1b[Kafter", id="rewrite-with-erase"),
        pytest.param(b"\x1b]2;inner title\x1b\\tail", id="nested-title-event"),
        pytest.param(b"x" * 9000 + b"last", id="larger-than-one-sink-read"),
    ],
)
def test_fire_pipe_window_and_eof(fire: Arena, payload: bytes) -> None:
    """Capture bytes between pipe setup and EOF with output outside the interval."""
    child = fire.program(b"outside-before", payload, b"outside-after")
    child.wait_title(0)
    path = child.folder / "raw.bin"
    child.pane.pipe(Format.escape(worker("sink", path)), output_only=True)
    child.release("1")
    title = f"\x1b]2;{child.title(1)}\x1b\\".encode()
    wait_for(lambda: path.exists() and title in path.read_bytes(), "middle pipe marker")
    child.pane.pipe()
    wait_for(path.with_suffix(".eof").exists, "byte sink EOF")

    child.release("2")
    child.wait_title(2)
    assert path.read_bytes() == payload + title
    assert fire.display(child.target, "#{pane_pipe}") == "0"


def test_fire_final_write_with_a_held_reader(fire: Arena) -> None:
    """Collect a peer's final write while the bulk pane's sink is held."""
    prefix_bytes = 64 * 1024
    bulk = fire.child("write-tail", str(prefix_bytes))
    peer = fire.child("write-tail", "0")
    bulk_payload = b"0123456789abcdef" * 32768 + b"\x00\xff\r\x1b[Kfinal-bytes"
    peer_payload = "\r\x1b[Kdone-界".encode()
    try:
        for child, data in ((bulk, bulk_payload), (peer, peer_payload)):
            (child.folder / "payload").write_bytes(data)
            sink = worker("sink", child.folder / "output.bin", "hold")
            child.pane.pipe(Format.escape(sink), output_only=True)
            child.read("output.armed")

        bulk.release("write")
        bulk.read("prefix-flushed")
        unread_bytes = int(bulk.read("output.pending"))
        assert unread_bytes > 0
        peer.release("read")
        peer.release("write")
        peer.read("output.eof")
        assert peer.read("output.bin") == peer_payload
        assert bulk.read("output.bin") == b""
        assert not (bulk.folder / "output.eof").exists()
    finally:
        for child in (bulk, peer):
            child.release("read")
            child.release("write")
        bulk.release("finish")

    bulk.read("output.eof")
    assert bulk.read("output.bin") == bulk_payload
