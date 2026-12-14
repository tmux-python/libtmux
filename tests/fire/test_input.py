"""Pane input verified against bytes read by a controlled program."""

from __future__ import annotations

import shlex
import typing as t

import pytest

from libtmux import exc
from libtmux.common import has_gte_version

if t.TYPE_CHECKING:
    import pathlib

    from .support import Arena, Child

pytestmark = pytest.mark.flaky(reruns=0)


def _received(child: Child) -> bytes:
    # The native delimiter is queued after the public operation on this pane.
    marker = b"\x1d" + child.token.encode("ascii")
    child.arena.native("send-keys", "-t", child.target, "-H", *marker.hex(" ").split())
    return child.read("receipt")


def _client_wrapper(fire: Arena, commands: str) -> pathlib.Path:
    original = fire.public.tmux_bin
    assert original is not None
    client = fire.folder / "tmux"
    client.write_text(
        f'#!/bin/sh\n{commands}\nexec {shlex.quote(original)} "$@"\n', encoding="utf-8"
    )
    client.chmod(0o700)
    return client


@pytest.mark.parametrize(
    ("text", "enter", "history_prefix"),
    [
        pytest.param("", False, False, id="empty-without-enter"),
        pytest.param("", True, False, id="empty-with-enter"),
        pytest.param("Enter", False, False, id="literal-enter-name"),
        pytest.param("Up", False, False, id="literal-arrow-name"),
        pytest.param("Tab", False, False, id="literal-tab-name"),
        pytest.param("C-c", False, False, id="literal-control-key-name"),
        pytest.param("M-b", False, False, id="literal-meta-key-name"),
        pytest.param("F12", False, False, id="literal-function-key-name"),
        pytest.param("Space", False, False, id="literal-space-key-name"),
        pytest.param("  value  ", False, False, id="leading-and-trailing-spaces"),
        pytest.param("-X", False, False, id="option-shaped-text"),
        pytest.param("final;", False, False, id="trailing-command-separator"),
        pytest.param("two; statements", False, False, id="interior-semicolon"),
        pytest.param("#{pane_id}", False, False, id="unexpanded-pane-format"),
        pytest.param("$(echo x) $HOME", False, False, id="shell-like-text"),
        pytest.param("'single' \"double\" `backtick`", False, False, id="quoted-text"),
        pytest.param("back\\slash", False, False, id="literal-backslash"),
        pytest.param("a\tb", False, False, id="embedded-tab-byte"),
        pytest.param("a\nb", False, False, id="embedded-lf-byte"),
        pytest.param("a\rb", False, False, id="embedded-cr-byte"),
        pytest.param("café", False, False, id="precomposed-accent"),
        pytest.param("cafe\u0301", False, False, id="combining-accent"),
        pytest.param("漢字", True, False, id="wide-text-before-enter"),
        pytest.param("مرحبا", False, False, id="right-to-left-text"),
        pytest.param("👩‍💻", False, False, id="joined-emoji"),
        pytest.param("history", True, True, id="history-suppression-space-and-enter"),
    ],
)
def test_fire_literal_input(
    fire: Arena, text: str, enter: bool, history_prefix: bool
) -> None:
    """Compare a literal input window, including explicit Enter and spaces."""
    child = fire.child("receive", "")
    child.wait_title(0)
    child.pane.send_keys(
        text, literal=True, enter=enter, suppress_history=history_prefix
    )
    expected = (
        (b" " if history_prefix else b"")
        + text.encode("utf-8")
        + (b"\r" if enter else b"")
    )
    assert _received(child) == expected


class _UnexpandedInput(AssertionError):
    """Native send-keys forwarded the requested format unchanged."""


@pytest.mark.xfail(
    raises=_UnexpandedInput,
    strict=True,
    reason="tmux send-keys -F leaves ordinary key arguments literal",
)
def test_fire_format_expansion(fire: Arena, monkeypatch: pytest.MonkeyPatch) -> None:
    """Trace the expansion flag and compare public and native byte receipts."""
    subject, reference = fire.child("receive", ""), fire.child("receive", "")
    subject.wait_title(0)
    reference.wait_title(0)
    literal = "id=#{pane_id}"
    invocation = fire.folder / "client-arguments"
    client = _client_wrapper(
        fire, f'printf "%s\\n" "$@" > {shlex.quote(str(invocation))}'
    )

    with monkeypatch.context() as recorder:
        recorder.setattr(subject.pane.server, "tmux_bin", str(client))
        subject.pane.send_keys(literal, literal=True, expand_formats=True, enter=False)

    argv = invocation.read_text(encoding="utf-8").splitlines()
    assert argv[-2:] == ["--", literal]
    assert "send-keys" in argv[:-2] and "-F" in argv[:-2]
    fire.native("send-keys", "-t", reference.target, "-F", "-l", "--", literal)
    actual, native = _received(subject), _received(reference)
    if actual == native == literal.encode():
        message = f"Public and native sends both delivered {actual!r} literally"
        raise _UnexpandedInput(message)
    assert actual == f"id={subject.target}".encode()


@pytest.mark.parametrize(
    "data",
    [
        pytest.param(b"\x00", id="nul"),
        pytest.param(b"\x01", id="soh"),
        pytest.param(b"\x03", id="interrupt-byte-with-raw-tty"),
        pytest.param(b"\x04\x1a", id="eof-and-suspend-in-raw-tty"),
        pytest.param(b"\x08\x09", id="backspace-and-tab-bytes"),
        pytest.param(b"\x0a\x0d", id="lf-then-cr"),
        pytest.param(b"\x11\x13", id="flow-control-bytes-in-raw-tty"),
        pytest.param(b"\x1b[A", id="csi-key-sequence"),
        pytest.param(b"\x1d", id="incomplete-observer-delimiter"),
        pytest.param(b"\x7f\x80", id="ascii-boundary"),
        pytest.param(b"\xff", id="highest-byte"),
        pytest.param(b"\xc0\xaf", id="overlong-utf8"),
        pytest.param(b"\xed\xa0\x80", id="utf8-surrogate-bytes"),
        pytest.param(b"\xe2\x82", id="truncated-utf8"),
        pytest.param(b"left\x00right", id="embedded-nul"),
        pytest.param(b"\xff\x00\r\n\xc3\xa9", id="mixed-high-and-control-bytes"),
    ],
)
def test_fire_hex_input(fire: Arena, data: bytes) -> None:
    """Deliver byte arguments and leave Enter out of the default hex path."""
    child = fire.child("receive", "")
    child.wait_title(0)
    child.pane.send_keys(data.hex(" "), hex_keys=True)
    assert _received(child) == data


@pytest.mark.parametrize(
    ("data", "separator", "lf", "expected"),
    [
        pytest.param("sample", None, False, b"sample", id="single-line"),
        pytest.param("  sample ", None, False, b"  sample ", id="edge-spaces"),
        pytest.param("-flag", None, False, b"-flag", id="option-shaped-buffer"),
        pytest.param('\'"quoted"', None, False, b'\'"quoted"', id="quote-bytes"),
        pytest.param("a\nb", None, False, b"a\rb", id="default-cr-separator"),
        pytest.param("a\nb", None, True, b"a\nb", id="keep-lf-separator"),
        pytest.param("a\n\nb", None, False, b"a\r\rb", id="empty-interior-line"),
        pytest.param("\na", None, False, b"\ra", id="empty-first-line"),
        pytest.param("a\n", None, False, b"a\r", id="trailing-line-ending"),
        pytest.param("a\nb\n", "::", False, b"a::b::", id="custom-multibyte-separator"),
        pytest.param("a\n\nb", "", False, b"ab", id="empty-custom-separator"),
        pytest.param("a\nb", "\r\n", False, b"a\r\nb", id="crlf-custom-separator"),
        pytest.param("a\tb", None, False, b"a\tb", id="tab-preserved-in-raw-paste"),
        pytest.param("Aé漢", None, False, "Aé漢".encode(), id="unicode-buffer"),
    ],
)
def test_fire_paste_separators(
    fire: Arena, data: str, separator: str | None, lf: bool, expected: bytes
) -> None:
    """Compare the wire representation independently of paste-buffer display."""
    child = fire.child("receive", "")
    child.wait_title(0)
    fire.public.set_buffer(data, buffer_name="wanted")
    fire.public.set_buffer("wrong buffer", buffer_name="other")
    child.pane.paste_buffer(
        buffer_name="wanted",
        separator=separator,
        linefeed_separator=lf,
        no_vis=has_gte_version("3.7", tmux_bin=str(fire.executable)),
    )
    assert _received(child) == expected


@pytest.mark.parametrize(
    ("mode", "bracket", "expected"),
    [
        pytest.param(
            "on", True, b"\x1b[200~data\rnext\x1b[201~", id="negotiated-envelope"
        ),
        pytest.param(
            "off", True, b"data\rnext", id="requested-without-terminal-negotiation"
        ),
        pytest.param("on", False, b"data\rnext", id="negotiated-without-request"),
        pytest.param(
            "reset", True, b"data\rnext", id="terminal-mode-reset-before-paste"
        ),
    ],
)
def test_fire_bracketed_paste(
    fire: Arena, mode: str, bracket: bool, expected: bytes
) -> None:
    """Exercise separate application mode and paste-call controls."""
    setup = {"on": b"\x1b[?2004h", "off": b"", "reset": b"\x1b[?2004h\x1b[?2004l"}[mode]
    child = fire.child("receive", setup.hex())
    child.wait_title(0)
    fire.public.set_buffer("data\nnext", buffer_name="wanted")
    child.pane.paste_buffer(buffer_name="wanted", bracket=bracket)
    assert _received(child) == expected


@pytest.mark.parametrize(
    "delete", [pytest.param(False, id="keep"), pytest.param(True, id="delete")]
)
def test_fire_named_paste_buffer_lifetime(fire: Arena, delete: bool) -> None:
    """Paste the requested buffer and observe which named buffers survived."""
    child = fire.child("receive", "")
    child.wait_title(0)
    fire.public.set_buffer("wanted data", buffer_name="wanted")
    fire.public.set_buffer("peer data", buffer_name="peer")
    child.pane.paste_buffer(buffer_name="wanted", delete_after=delete)
    assert _received(child) == b"wanted data"
    assert fire.native("show-buffer", "-b", "peer") == b"peer data"
    observed = fire.run("show-buffer", "-b", "wanted", check=False)
    if delete:
        assert observed.returncode != 0
    else:
        assert (observed.returncode, observed.stdout) == (0, b"wanted data")


class _SubmittedAfterFailedInput(AssertionError):
    """The failed text send submitted a pre-existing input line."""


@pytest.mark.xfail(
    raises=_SubmittedAfterFailedInput,
    strict=True,
    reason="#946: an unsuccessful client with no stderr still dispatches Enter",
)
def test_fire_silent_client_failure_does_not_submit(
    fire: Arena, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Require a failed text send to preserve the worker's existing input."""
    child = fire.child("receive", "")
    child.wait_title(0)
    child.pane.send_keys("already entered", literal=True, enter=False)
    attempted = fire.folder / "client-arguments"
    client = _client_wrapper(
        fire,
        "for argument do\n"
        '  if [ "$argument" = "discarded" ]; then\n'
        f'    printf "%s\\n" "$@" > {shlex.quote(str(attempted))}\n'
        '    kill -s TERM "$$"\n'
        "  fi\n"
        "done",
    )

    error = None
    with monkeypatch.context() as fault:
        fault.setattr(child.pane.server, "tmux_bin", str(client))
        try:
            child.pane.send_keys("discarded", literal=True, enter=True)
        except exc.LibTmuxException as failure:
            error = failure

    args = attempted.read_text(encoding="utf-8").splitlines()
    assert "send-keys" in args and "discarded" in args
    actual = _received(child)
    if error is None and actual == b"already entered\r":
        message = f"Enter reached the job after the text client stopped: {actual!r}"
        raise _SubmittedAfterFailedInput(message)
    assert error is not None and error.subcommand == "send-keys"
    assert actual == b"already entered"
