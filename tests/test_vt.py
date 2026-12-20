"""Functional tests for optional ``libtmux[vt]`` integration."""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import shlex
import subprocess
import sys
import typing as t

import pytest

from libtmux import exc
from libtmux.common import has_gte_version
from libtmux.constants import PaneDirection
from libtmux.test.retry import retry_until
from libtmux.vt import (
    VtSessionObserver,
    _require_libvt,
    assert_pane_screen,
    assert_pane_screen_box,
    assert_window_screen,
    assert_window_screen_box,
    capture_window_vt,
)

if t.TYPE_CHECKING:
    from syrupy.assertion import SnapshotAssertion

    from libtmux.pane import Pane
    from libtmux.pytest_plugin import VtObserverFactory
    from libtmux.server import Server
    from libtmux.session import Session


def _spawn_vt_writer(
    session: Session,
    name: str,
    *,
    height: int,
    width: int,
    payload: bytes,
    sentinel: str,
) -> Pane:
    """Create an exact ``(height, width)`` pane and emit *payload* deterministically."""
    hex_data = payload.hex()
    script = (
        "import sys, tty; tty.setraw(0); "
        "sys.stdout.buffer.write(b'BOOT'); sys.stdout.buffer.flush(); "
        "sys.stdin.buffer.read(1); "
        "sys.stdout.buffer.write(b'\\x1b[2J\\x1b[3J\\x1b[H'); "
        f"sys.stdout.buffer.write(bytes.fromhex('{hex_data}')); "
        "sys.stdout.buffer.flush(); sys.stdin.buffer.read(1)"
    )
    win = session.new_window(
        window_name=name,
        window_shell=f"{shlex.quote(sys.executable)} -u -c {shlex.quote(script)}",
    )
    pane = win.active_pane
    assert pane is not None
    retry_until(lambda: "BOOT" in "\n".join(pane.capture_pane()))
    win.resize(height=height, width=width)
    pane.send_keys("g", enter=False, literal=True)
    retry_until(lambda: sentinel in "\n".join(pane.capture_pane()))
    return pane


def test_vt_packaging_lazy_import_and_runtime_guards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Core imports stay lazy; Python 3.11 and missing ``libvt`` raise clear errors."""
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys, libtmux, libtmux.pytest_plugin; "
                "assert 'libvt' not in sys.modules, list(sys.modules); "
                "import libtmux.vt; "
                "assert 'libvt' not in sys.modules"
            ),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    assert probe.returncode == 0

    monkeypatch.setattr(sys, "version_info", (3, 11, 9, "final", 0))
    with pytest.raises(RuntimeError, match=r"Python 3\.12 or later"):
        _require_libvt()

    monkeypatch.undo()
    monkeypatch.setattr(sys, "version_info", (3, 12, 0, "final", 0))
    monkeypatch.setitem(sys.modules, "libvt", None)
    with pytest.raises(ModuleNotFoundError, match=r'pip install "libtmux\[vt\]"'):
        _require_libvt()


def test_pane_capture_vt_cells_styles_history_alt_screen_and_logging(
    session: Session,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``Pane.capture_vt`` reconstructs cells, styles, history, ``?1049``, and logs."""
    pytest.importorskip("libvt")
    from libvt.style import AnsiColor

    pane = _spawn_vt_writer(
        session,
        "vt-cap",
        height=4,
        width=12,
        payload=(
            b"H0\r\nH1\r\nH2\r\n\x1b[1;32mOK\x1b[0m "
            + "日本\r\n".encode()
            + b"\x1b[?1049h\x1b[H\x1b[6 q\x1b[?25lALT_TOP"
        ),
        sentinel="ALT_TOP",
    )

    with caplog.at_level(logging.DEBUG, logger="libtmux.common"):
        caplog.clear()
        res = pane.capture_vt(include_saved_primary=True)

    cap_completed = [
        r
        for r in caplog.records
        if r.message == "tmux command completed"
        and getattr(r, "tmux_subcommand", None) == "display-message"
    ]
    assert len(cap_completed) == 1
    assert getattr(cap_completed[0], "tmux_exit_code", None) == 0

    assert res.metadata.get("alternate_on") == "1"
    assert res.frame.buffer_kind == "alternate"
    assert res.frame.display_lines[0] == "ALT_TOP     "
    assert res.frame.display_lines[3] == "            "
    assert res.frame.cursor is not None
    assert res.frame.cursor.visible is False
    if "cursor_shape" not in res.fidelity.unavailable:
        assert res.frame.cursor.shape == "bar"

    assert res.primary is not None
    prim_lines = [r.text for r in res.primary_history] + list(res.primary.lines)
    joined_primary = "\n".join(prim_lines)
    assert "H0" in joined_primary
    assert "OK 日本" in joined_primary

    pane2 = _spawn_vt_writer(
        session,
        "vt-primary",
        height=2,
        width=10,
        payload=b"S0\r\nS1\r\nS2\r\nS3\r\n\x1b[1;32mREADY\x1b[0m " + "日本".encode(),
        sentinel="READY",
    )

    bounded = pane2.capture_vt(history_lines=2)
    assert len(bounded.frame.history) == 2
    cell = bounded.frame[1, 0]
    assert cell.text == "R"
    assert cell.style.bold is True
    assert cell.style.fg == AnsiColor.GREEN
    assert bounded.frame[1, 6].text == "日"
    assert bounded.frame.viewport(2).lines[0].startswith("S")

    pane2.kill()
    with pytest.raises(exc.LibTmuxException):
        pane2.capture_vt()


def test_vt_session_observer_multiplex_resize_resync_and_logging(
    session: Session,
    vt_observer: VtObserverFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``VtSessionObserver`` multiplexes panes, tracks resizes, and resyncs in place."""
    pytest.importorskip("libvt")

    w1 = session.new_window(window_name="obs-1", window_shell="cat")
    p1 = w1.active_pane
    assert p1 is not None
    p2 = w1.split(shell="cat")

    async def _exercise() -> None:
        with caplog.at_level(logging.DEBUG, logger="libtmux.vt"):
            caplog.clear()
            async with vt_observer(history_lines=10) as obs:
                started = [
                    r
                    for r in caplog.records
                    if r.message == "vt control client started"
                ]
                assert len(started) == 1
                assert getattr(started[0], "tmux_session", None) == session.session_id

                h1, h2 = await asyncio.gather(
                    obs.watch_pane(p1),
                    obs.watch_pane(p2),
                )
                rev0 = h1.frame.revision

                p1.send_keys("café 日本\x1b[6n\x1b[c", enter=True)
                p2.send_keys("SECOND_PANE_OK", enter=True)

                frame1 = await h1.wait_until(lambda frame: "café 日本" in frame.text)
                frame2 = await h2.wait_until(
                    lambda frame: "SECOND_PANE_OK" in frame.text
                )
                assert "café 日本" in frame1.text
                assert "SECOND_PANE_OK" in frame2.text

                delta1 = h1.changes_since(rev0)
                assert delta1.spans or delta1.full_repaint

                target_cols = h1.frame.cols + 6
                w1.resize(height=30, width=target_cols)
                await h1.wait_until(lambda frame: frame.cols == target_cols)
                await h2.wait_until(lambda frame: frame.cols == target_cols)

                rev_pre_resync = h1.frame.revision
                resync_frame = await h1.resync()
                assert resync_frame.revision.source == rev_pre_resync.source
                assert resync_frame.revision.epoch > rev_pre_resync.epoch
                delta_resync = h1.changes_since(rev_pre_resync)
                assert delta_resync.full_repaint is True
                assert delta_resync.reason == "epoch changed"

    asyncio.run(_exercise())


def test_send_vt_input_mode_aware_keys_paste_and_mouse(
    session: Session,
) -> None:
    """``Pane.send_vt_input`` and ``VtPaneHandle.send_input`` honor active VT modes."""
    pytest.importorskip("libvt")
    from libvt.errors import UnsafePasteError
    from libvt.frame import CellPixels
    from libvt.input import Focus, Mouse, Paste
    from libvt.modes import DecMode
    from libvt.terminal import Terminal

    reader_script = (
        "import os, sys, tty; "
        "fd = sys.stdin.fileno(); "
        "tty.setraw(fd); "
        "os.write(1, b'BOOT\\r\\n'); "
        "os.read(fd, 1); "
        "os.write(1, b'\\x1b[?1h\\x1b[?2004h\\x1b[?1000h\\x1b[?1006hREADY\\r\\n'); "
        "buf = b''; "
        "\nwhile b'STOP' not in buf:\n"
        "    ch = os.read(fd, 64)\n"
        "    if not ch:\n"
        "        break\n"
        "    buf += ch\n"
        "    os.write(1, b'HEX:' + buf.hex().encode('ascii') + b'\\r\\n')\n"
    )
    reader_cmd = f"{shlex.quote(sys.executable)} -u -c {shlex.quote(reader_script)}"
    win = session.new_window(window_name="vt-input", window_shell=reader_cmd)
    pane = win.active_pane
    assert pane is not None
    retry_until(lambda: "BOOT" in "\n".join(pane.capture_pane()))

    async def _exercise() -> None:
        async with pane.observe_vt(history_lines=0) as handle:
            pane.send_keys("G", enter=False, literal=True)
            await handle.wait_until(
                lambda frame: (
                    "READY" in frame.text and DecMode.APPLICATION_CURSOR in frame.modes
                )
            )
            sent_up = pane.send_vt_input("up", terminal=handle)
            assert sent_up == b"\x1bOA"
            await handle.wait_until(lambda frame: "1b4f41" in frame.text)

            with pytest.raises(UnsafePasteError):
                pane.send_vt_input(
                    Paste("hi\x1b[201~x"),
                    terminal=handle,
                )
            sent_paste = pane.send_vt_input(
                Paste("line1\nline2"),
                terminal=handle,
            )
            assert sent_paste == b"\x1b[200~line1\nline2\x1b[201~"
            await handle.wait_until(
                lambda frame: sent_paste.hex() in frame.text.replace("\n", "")
            )

            sent_mouse = await handle.send_input(
                Mouse(action="press", position=(1, 2), button="left")
            )
            assert sent_mouse == b"\x1b[<0;3;2M"
            await handle.wait_until(
                lambda frame: sent_mouse.hex() in frame.text.replace("\n", "")
            )

            if has_gte_version("3.7", tmux_bin=session.server.tmux_bin):
                oneshot_paste = pane.send_vt_input(Paste("ok"))
                assert oneshot_paste == b"\x1b[200~ok\x1b[201~"
            else:
                with pytest.raises(exc.VersionTooLow, match=r"requires tmux 3\.7"):
                    pane.send_vt_input(Paste("ok"))

            if has_gte_version("3.8", tmux_bin=session.server.tmux_bin):
                assert pane.send_vt_input(Focus(focused=True)) == b""
            else:
                with pytest.raises(exc.VersionTooLow, match=r"requires tmux 3\.8"):
                    pane.send_vt_input(Focus(focused=True))

            px_term = Terminal(
                rows=4,
                cols=10,
                cell_pixels=CellPixels(8, 16),
            )
            px_term.feed(b"\x1b[?1000h\x1b[?1016h")
            px_sent = pane.send_vt_input(
                Mouse(action="press", position=(1, 2), button="left"),
                terminal=px_term,
            )
            assert px_sent == b"\x1b[<0;20;24M"

            pane.send_keys("STOP", enter=False, literal=True)

    asyncio.run(_exercise())


def test_assert_pane_screen_and_box_helpers(
    session: Session,
) -> None:
    """``assert_pane_screen`` and ``assert_pane_screen_box`` validate pane layouts."""
    pytest.importorskip("libvt")
    from libvt.errors import ScreenMismatch

    pane = _spawn_vt_writer(
        session,
        "vt-assert",
        height=3,
        width=8,
        payload="日本 OK\r\nrow-2".encode(),
        sentinel="row-2",
    )

    assert_pane_screen(pane, "日本 OK\nrow-2", cursor=(1, 5))
    assert_pane_screen_box(
        pane,
        """
        ┌────────┐
        │日本 OK │
        │row-2   │
        │        │
        └────────┘
        """,
        cursor=(1, 5),
    )

    with pytest.raises(ScreenMismatch, match=r"cell \(0, 0\)"):
        assert_pane_screen_box(
            pane,
            """
            ┌────────┐
            │WRONG   │
            │row-2   │
            │        │
            └────────┘
            """,
        )


def test_vt_observer_error_attribution_and_cleanup(
    server: Server,
) -> None:
    """Errors route to the failing caller without poisoning sibling panes."""
    pytest.importorskip("libvt")

    isolated = server.new_session(session_name="vt-err-attrib", detach=True)
    live_script = (
        "import sys, tty; tty.setraw(0); "
        "sys.stdout.buffer.write(b'BOOT'); sys.stdout.buffer.flush(); "
        "ch = sys.stdin.buffer.read(1); "
        "sys.stdout.buffer.write(b'\\r\\nAFTER_ERR:' + ch); "
        "sys.stdout.buffer.flush(); "
        "sys.stdin.buffer.read(1); "
        "sys.stdout.buffer.write("
        "b'\\x1b[?2026h\\x1b[2J\\x1b[HCOMMITTED_FRAME\\x1b[?2026l'"
        "b'\\x1b[?2026h\\x1b[2J\\x1b[HTORN_NEXT'"
        "); sys.stdout.buffer.flush(); "
        "sys.stdin.buffer.read(1)"
    )
    live_win = isolated.new_window(
        window_name="vt-live",
        window_shell=f"{shlex.quote(sys.executable)} -u -c {shlex.quote(live_script)}",
    )
    live_pane = live_win.active_pane
    assert live_pane is not None
    retry_until(lambda: "BOOT" in "\n".join(live_pane.capture_pane()))
    doomed_pane = _spawn_vt_writer(
        isolated,
        "vt-doomed",
        height=3,
        width=20,
        payload=b"DOOMED",
        sentinel="DOOMED",
    )

    async def _exercise() -> None:
        async with VtSessionObserver(isolated, history_lines=0) as observer:
            live_handle = await observer.watch_pane(live_pane)
            doomed_handle = await observer.watch_pane(doomed_pane)

            waiter_task = asyncio.create_task(
                live_handle.wait_until("AFTER_ERR", timeout=5.0)
            )
            await asyncio.sleep(0)

            with pytest.raises(exc.LibTmuxException, match="%99999"):
                await observer.watch_pane("%99999", timeout=1.5)
            assert "%99999" not in observer._handles
            assert not waiter_task.done()

            doomed_pane.cmd("kill-pane")
            with pytest.raises(exc.LibTmuxException):
                await doomed_handle.send_input("x")
            assert not waiter_task.done()

            await live_handle.send_input("k")
            frame = await waiter_task
            assert "AFTER_ERR:k" in frame.text
            await live_handle.resync()

            await live_handle.send_input("s")
            tear_free = await live_handle.wait_until(
                lambda f: "COMMITTED_FRAME" in f.text,
                timeout=5.0,
            )
            assert "COMMITTED_FRAME" in tear_free.text
            assert "TORN_NEXT" not in tear_free.text
            expired = await live_handle.wait_until(
                "TORN_NEXT",
                timeout=2.0,
                sync_timeout=0.05,
            )
            assert "TORN_NEXT" in expired.text

            with pytest.raises(TimeoutError, match="recent_bytes"):
                await live_handle.wait_until("UNREACHABLE_TOKEN", timeout=0.02)

            w1 = asyncio.create_task(live_handle.wait_until("NEVER_1", timeout=5.0))
            w2 = asyncio.create_task(live_handle.wait_until("NEVER_2", timeout=5.0))
            await asyncio.sleep(0)
            isolated.kill()
            with pytest.raises(exc.LibTmuxException):
                await w1
            with pytest.raises(exc.LibTmuxException):
                await w2

    asyncio.run(_exercise())


_HAS_VT_SYRUPY = (
    importlib.util.find_spec("libvt") is not None
    and importlib.util.find_spec("syrupy") is not None
)


_PICKER_APP_SCRIPT = """
import os, selectors, signal, sys, termios, tty

fd = sys.stdin.fileno()
old_attrs = termios.tcgetattr(fd)
tty.setraw(fd, termios.TCSANOW)
sys.stdout.buffer.write(b"BOOT_GATE")
sys.stdout.buffer.flush()
os.read(fd, 1)

items = ["api", "worker", "scheduler"]
query = ""
sel = 0
pid = os.getpid()

r_sig, w_sig = os.pipe()
os.set_blocking(r_sig, False)
os.set_blocking(w_sig, False)
signal.set_wakeup_fd(w_sig)
signal.signal(signal.SIGWINCH, lambda *_: None)

def current_items():
    return [it for it in items if query.lower() in it.lower()]

def draw():
    cols, _ = os.get_terminal_size(fd)
    inner = max(10, cols - 4)
    filtered = current_items()
    left_vis = f"Filter: {query}"
    right_vis = f"PID={pid}"
    gap = max(1, inner - len(left_vis) - len(right_vis))
    lines = [
        "┌" + "─" * (cols - 2) + "┐",
        f"│ \\x1b[1;36mFilter:\\x1b[0m {query}{' ' * gap}{right_vis} │",
    ]
    for idx in range(3):
        if idx < len(filtered):
            marker = ">" if idx == sel else " "
            cell = f"{marker} {filtered[idx]:<{inner - 2}}"[:inner]
            if idx == sel:
                lines.append(f"│ \\x1b[1;7m{cell}\\x1b[0m │")
            else:
                lines.append(f"│ {cell} │")
        else:
            lines.append(f"│ {' ' * inner} │")
    lines.append("└" + "─" * (cols - 2) + "┘")
    frame = "\\x1b[?2026h\\x1b[2J\\x1b[H" + "\\r\\n".join(lines) + "\\x1b[?2026l"
    sys.stdout.buffer.write(frame.encode("utf-8"))
    sys.stdout.buffer.flush()

sys.stdout.buffer.write(b"\\x1b[?1049h\\x1b[?2004h\\x1b[?25l")
sys.stdout.buffer.flush()
draw()

mux = selectors.DefaultSelector()
mux.register(fd, selectors.EVENT_READ)
mux.register(r_sig, selectors.EVENT_READ)
buf = bytearray()
running = True
while running:
    for key, _ in mux.select():
        if key.fd == r_sig:
            try:
                os.read(r_sig, 64)
            except BlockingIOError:
                pass
            draw()
            continue
        chunk = os.read(fd, 128)
        if not chunk:
            running = False
            break
        buf.extend(chunk)
        while buf:
            if buf.startswith(b"\\x1b[200~"):
                end = buf.find(b"\\x1b[201~")
                if end == -1:
                    break
                pasted = bytes(buf[6:end]).decode("utf-8", errors="replace")
                del buf[: end + 6]
                query += pasted
                filtered = current_items()
                sel = min(sel, max(0, len(filtered) - 1))
                draw()
            elif buf.startswith((b"\\x1b[", b"\\x1bO")):
                if len(buf) < 3:
                    break
                seq = bytes(buf[:3])
                del buf[:3]
                filtered = current_items()
                if filtered and seq in (b"\\x1b[B", b"\\x1bOB"):
                    sel = (sel + 1) % len(filtered)
                    draw()
                elif filtered and seq in (b"\\x1b[A", b"\\x1bOA"):
                    sel = (sel - 1) % len(filtered)
                    draw()
            elif buf[0] in (10, 13):
                del buf[:1]
                filtered = current_items()
                chosen = filtered[sel] if filtered else "none"
                termios.tcsetattr(fd, termios.TCSADRAIN, old_attrs)
                out = f"\\x1b[?2004l\\x1b[?25h\\x1b[?1049lselected={chosen}\\r\\n"
                sys.stdout.buffer.write(out.encode("utf-8"))
                sys.stdout.buffer.flush()
                os.read(fd, 1)
                running = False
                break
            else:
                ch = chr(buf[0])
                del buf[:1]
                if ch.isprintable():
                    query += ch
                    filtered = current_items()
                    sel = min(sel, max(0, len(filtered) - 1))
                    draw()
"""


@pytest.mark.skipif(
    not _HAS_VT_SYRUPY,
    reason="requires libvt[syrupy] on Python >= 3.12",
)
def test_vt_interactive_picker_lifecycle(
    session: Session,
    vt_observer: VtObserverFactory,
    vt_snapshot: SnapshotAssertion,
) -> None:
    """Interactive TUI lifecycle: attach, navigate, paste, resize, and exit."""
    from libvt.input import Key, Paste
    from libvt.modes import DecMode
    from libvt.testing import vt_screen

    scrubs = [
        (r"(?<=Filter:) +PID=\d+", "        PID=<PID>"),
        (r"(?<=Filter: work) +PID=\d+", "         PID=<PID>"),
    ]
    win = session.new_window(
        window_name="vt-picker",
        window_shell=(
            f"{shlex.quote(sys.executable)} -u -c {shlex.quote(_PICKER_APP_SCRIPT)}"
        ),
    )
    pane = win.active_pane
    assert pane is not None
    retry_until(lambda: "BOOT_GATE" in "\n".join(pane.capture_pane()))
    win.resize(height=6, width=28)
    capture_reports_paste = has_gte_version("3.7", tmux_bin=session.server.tmux_bin)

    async def _exercise() -> None:
        async with vt_observer(history_lines=0) as observer:
            handle = await observer.watch_pane(pane)
            pre_launch = handle.frame
            assert pre_launch.buffer_kind == "primary"

            await handle.send_input("g")
            start_frame = await handle.wait_until(
                lambda frame: (
                    frame.buffer_kind == "alternate" and "scheduler" in frame.text
                )
            )
            assert start_frame.buffer_kind == "alternate"
            assert start_frame.cursor is not None
            assert start_frame.cursor.visible is False
            assert start_frame[2, 2].style.reverse is True
            assert start_frame[3, 2].style.reverse is False
            assert vt_screen(
                start_frame, scrubbers=scrubs, include_cursor_shape=False
            ) == vt_snapshot(name="picker_initial")

            await handle.send_input(Key("down"))
            nav_frame = await handle.wait_until(lambda frame: frame[3, 2].style.reverse)
            assert nav_frame[2, 2].style.reverse is False
            assert nav_frame[3, 2].style.reverse is True
            assert vt_screen(
                nav_frame, scrubbers=scrubs, include_cursor_shape=False
            ) == vt_snapshot(name="picker_navigated")

            await handle.send_input(Paste("work"))
            filtered_frame = await handle.wait_until(
                lambda frame: (
                    "Filter: work" in frame.text and "scheduler" not in frame.text
                )
            )
            assert filtered_frame[2, 2].style.reverse is True
            assert DecMode.BRACKETED_PASTE in filtered_frame.modes
            captured = pane.capture_vt(history_lines=0)
            paste_flag = captured.metadata.get("bracketed_paste_flag")
            assert (paste_flag == "1") is capture_reports_paste
            assert ("bracketed_paste_flag" in captured.fidelity.unavailable) is (
                not capture_reports_paste
            )
            assert (
                DecMode.BRACKETED_PASTE in captured.frame.modes
            ) is capture_reports_paste

            captured_frame = captured.frame
            assert (captured_frame.rows, captured_frame.cols) == (
                filtered_frame.rows,
                filtered_frame.cols,
            )
            assert captured_frame.buffer_kind == filtered_frame.buffer_kind
            assert captured_frame.cursor is not None
            assert filtered_frame.cursor is not None
            assert captured_frame.cursor.row == filtered_frame.cursor.row
            assert captured_frame.cursor.col == filtered_frame.cursor.col
            assert captured_frame.cursor.visible == filtered_frame.cursor.visible
            # tmux 3.8+ exposes pane screen modes via #{pane_private_modes},
            # excluding libvt defaults (AUTO_REPEAT, ALTERNATE_SCROLL,
            # GRAPHEME_CLUSTERING) and ALT_SAVE (reported via #{alternate_on}).
            if "private_modes" not in captured.fidelity.unavailable:
                assert captured_frame.modes <= filtered_frame.modes
                assert filtered_frame.modes - captured_frame.modes <= {
                    DecMode.AUTO_REPEAT,
                    DecMode.ALTERNATE_SCROLL,
                    DecMode.ALT_SAVE,
                    DecMode.GRAPHEME_CLUSTERING,
                }
            assert DecMode.AUTOWRAP in captured_frame.modes
            assert (
                DecMode.BRACKETED_PASTE in captured_frame.modes
            ) is capture_reports_paste
            assert tuple(captured_frame[:]) == tuple(filtered_frame[:])

            win.resize(height=6, width=34)
            resized_frame = await handle.wait_until(
                lambda frame: frame.cols == 34 and frame[0, 33].text == "┐"
            )
            assert resized_frame.cols == 34
            assert resized_frame.buffer_kind == "alternate"
            assert resized_frame.cursor is not None
            assert (
                resized_frame.cursor.row,
                resized_frame.cursor.col,
                resized_frame.cursor.visible,
            ) == (5, 33, False)
            assert resized_frame[2, 2].style.reverse is True
            if capture_reports_paste:
                assert DecMode.BRACKETED_PASTE in resized_frame.modes
            else:
                # Native resize recapture on tmux < 3.7 omits #{bracket_paste_flag}.
                assert DecMode.BRACKETED_PASTE not in resized_frame.modes
            assert vt_screen(
                resized_frame,
                region=(0, 6, 0, 34),
                scrubbers=scrubs,
                include_cursor_shape=False,
            ) == vt_snapshot(name="picker_filtered_resized")

            await handle.send_input(Key("enter"))
            finish_frame = await handle.wait_until(
                lambda frame: (
                    frame.buffer_kind != "alternate" and "selected=worker" in frame.text
                )
            )
            assert finish_frame.buffer_kind == "primary"
            assert finish_frame.cursor is not None
            assert finish_frame.cursor.visible is True
            assert DecMode.BRACKETED_PASTE not in finish_frame.modes
            assert "selected=worker" in finish_frame.text
            restored = pane.capture_vt(history_lines=0)
            assert ("bracketed_paste_flag" in restored.fidelity.unavailable) is (
                not capture_reports_paste
            )
            assert (restored.metadata.get("bracketed_paste_flag") == "0") is (
                capture_reports_paste
            )
            assert DecMode.BRACKETED_PASTE not in restored.frame.modes

    asyncio.run(_exercise())


def test_window_capture_vt_splits_border_status_zoom_and_errors(
    session: Session,
) -> None:
    """``Window.capture_vt`` composites split borders, status labels, and zoom."""
    pytest.importorskip("libvt")
    from libvt.errors import ScreenMismatch
    from libvt.style import AnsiColor

    py = shlex.quote(sys.executable)

    def _hold_cmd(payload: bytes, *, wait_go: bool = False) -> str:
        hex_data = payload.hex()
        pre = (
            "import tty; tty.setraw(0); "
            "sys.stdout.buffer.write(b'BOOT'); sys.stdout.buffer.flush(); "
            "sys.stdin.buffer.read(1); "
            "sys.stdout.buffer.write(b'\\x1b[2J\\x1b[3J\\x1b[H'); "
            if wait_go
            else ""
        )
        script = (
            "import sys; "
            + pre
            + f"sys.stdout.buffer.write(bytes.fromhex('{hex_data}')); "
            "sys.stdout.buffer.flush(); sys.stdin.buffer.read(1)"
        )
        return f"{py} -u -c {shlex.quote(script)}"

    win = session.new_window(
        window_name="vt-win-cap",
        window_shell=_hold_cmd(
            b"\x1b]2;api\x07S0\r\nH0\r\nH1\r\nH2\r\n\x1b[1;32m200 OK\x1b[0m\r\n"
            + "日本".encode(),
            wait_go=True,
        ),
    )
    p_left = win.active_pane
    assert p_left is not None
    retry_until(lambda: "BOOT" in "\n".join(p_left.capture_pane()))
    win.resize(height=6, width=23)
    win.set_option("pane-border-status", "top")
    win.set_option("pane-border-format", " #{pane_index}:#{pane_title} ")
    win.set_option("pane-border-style", "fg=blue")
    win.set_option("pane-active-border-style", "fg=green")
    p_left.send_keys("g", enter=False, literal=True)
    p_top_right = win.split(
        direction=PaneDirection.Right,
        attach=True,
        shell=_hold_cmd(b"\x1b]2;db\x07\x1b[2J\x1b[H\x1b[36mpg:ready\x1b[0m"),
        size=11,
    )
    p_bot_right = win.split(
        direction=PaneDirection.Below,
        attach=True,
        shell=_hold_cmd(b"\x1b]2;job\x07\x1b[2J\x1b[Hq=0"),
        size=2,
    )

    def _all_rendered() -> bool:
        frame = win.capture_vt().frame
        txt = frame.text
        return (
            "0:api" in txt
            and "1:db" in txt
            and "2:job" in txt
            and "日本" in txt
            and "pg:ready" in txt
            and "q=0" in txt
        )

    retry_until(_all_rendered)

    res = win.capture_vt(history_lines=2)
    assert res.layout.zoomed is False
    assert res.layout_stable is True
    assert len(res.panes) == 3
    assert p_left.pane_id is not None
    assert p_top_right.pane_id is not None
    assert p_bot_right.pane_id is not None
    assert len(res.panes[p_left.pane_id].frame.history) >= 1

    frame = res.frame
    assert (frame.rows, frame.cols) == (6, 23)
    assert frame[0, 11].text == "┬"
    assert frame[3, 11].text == "├"
    assert frame[3, 11].style.fg == AnsiColor.GREEN
    assert frame[0, 0].style.fg == AnsiColor.BLUE
    assert frame[1, 12].style.fg == AnsiColor.CYAN
    assert frame.cursor is not None
    assert frame.cursor.visible is True
    assert (frame.cursor.row, frame.cursor.col) == (4, 15)
    assert isinstance(res.panes[p_left.pane_id].metadata.get("version"), str)

    p_left.select()
    switched_res = win.capture_vt()
    assert switched_res.layout_stable is True
    assert switched_res.frame.cursor is not None
    assert (switched_res.frame.cursor.row, switched_res.frame.cursor.col) == (
        5,
        4,
    )
    p_bot_right.select()

    assert_window_screen(win, "\n".join(frame.lines), cursor=(4, 15))
    assert_window_screen_box(
        res,
        """
        ┌───────────────────────┐
        │── 0:api ──┬── 1:db ───│
        │H0         │pg:ready   │
        │H1         │           │
        │H2         ├── 2:job ──│
        │200 OK     │q=0        │
        │日本       │           │
        └───────────────────────┘
        """,
        cursor=(4, 15),
    )

    with pytest.raises(ScreenMismatch, match=r"cell \(0, 3\)"):
        assert_window_screen_box(
            res,
            """
            ┌───────────────────────┐
            │── WRONG ──┬── 1:db ───│
            │H0         │pg:ready   │
            │H1         │           │
            │H2         ├── 2:job ──│
            │200 OK     │q=0        │
            │日本       │           │
            └───────────────────────┘
            """,
        )

    win.cmd("resize-pane", "-Z")
    zoom_res = capture_window_vt(win)
    assert zoom_res.layout.zoomed is True
    assert (zoom_res.frame.rows, zoom_res.frame.cols) == (6, 23)
    assert "q=0" in zoom_res.frame.text
    assert "pg:ready" not in zoom_res.frame.text
    win.cmd("resize-pane", "-Z")

    with pytest.raises(ValueError, match="history_lines must be >= 0"):
        capture_window_vt(win, history_lines=-1)
    with pytest.raises(TypeError, match="history_lines must be int or None"):
        capture_window_vt(win, history_lines=True)

    win.kill()
    with pytest.raises(exc.LibTmuxException):
        win.capture_vt()


def test_vt_observer_snapshot_window_live_parity(
    session: Session,
    vt_observer: VtObserverFactory,
) -> None:
    """``VtSessionObserver.snapshot_window`` matches ``Window.capture_vt``."""
    pytest.importorskip("libvt")
    from libvt.testing import serialize_vt_snapshot

    py = shlex.quote(sys.executable)

    def _hold_cmd(payload: bytes) -> str:
        hex_data = payload.hex()
        script = (
            "import sys; "
            f"sys.stdout.buffer.write(bytes.fromhex('{hex_data}')); "
            "sys.stdout.buffer.flush(); sys.stdin.buffer.read(1)"
        )
        return f"{py} -u -c {shlex.quote(script)}"

    win = session.new_window(
        window_name="vt-obs-win",
        window_shell=_hold_cmd(b"\x1b[1;35mLEFT_OK\x1b[0m\r\nrow2"),
    )
    win.resize(height=3, width=19)
    win.set_option("pane-border-style", "default")
    win.set_option("pane-active-border-style", "fg=green")
    p1 = win.active_pane
    assert p1 is not None
    p2 = win.split(
        direction=PaneDirection.Right,
        attach=True,
        shell=_hold_cmd(b"\x1b[33mRIGHT\x1b[0m\r\n" + "日本".encode()),
        size=9,
    )

    retry_until(
        lambda: (
            "row2" in win.capture_vt().frame.text
            and "日本" in win.capture_vt().frame.text
        )
    )

    async def _exercise() -> None:
        async with vt_observer(history_lines=0) as obs:
            h1 = await obs.watch_pane(p1)
            await h1.wait_until("row2")

            # p2 is attached automatically when watch_missing=True.
            live_frame = await obs.snapshot_window(win)
            assert p2.pane_id in obs._handles
            oneshot_frame = win.capture_vt().frame

            assert live_frame.display_lines == oneshot_frame.display_lines
            assert live_frame.cursor is not None
            assert oneshot_frame.cursor is not None
            assert (live_frame.cursor.row, live_frame.cursor.col) == (
                oneshot_frame.cursor.row,
                oneshot_frame.cursor.col,
            )
            assert serialize_vt_snapshot(
                live_frame, include_cursor_shape=False
            ) == serialize_vt_snapshot(oneshot_frame, include_cursor_shape=False)

            with pytest.raises(ValueError, match="window_id must be"):
                await obs.snapshot_window("not-a-window-id")
            with pytest.raises(exc.LibTmuxException):
                await obs.snapshot_window("@99999", timeout=1.5)

            # Observer stays usable after a failed window query.
            again = await obs.snapshot_window(win)
            assert again.display_lines == oneshot_frame.display_lines

    asyncio.run(_exercise())
    for p in (p1, p2):
        p.send_vt_input("enter")
