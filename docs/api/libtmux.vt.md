(vt)=

# VT Integration (`libtmux.vt`)

{mod}`libtmux.vt` pairs `libtmux` with [libvt](https://libvt.git-pull.com) on
<<<<<<< HEAD
Python 3.12+ to reconstruct pane screens, immutable `Frame` grids, and `SGR`
styles via {meth}`~libtmux.Pane.capture_vt`, stream live `tmux -C` updates via
{meth}`~libtmux.Session.observe_vt`, {meth}`~libtmux.Pane.observe_vt`, and
=======
Python 3.12+ to reconstruct pane and multi-pane window screens, immutable
`Snapshot` grids, and `SGR` styles via {meth}`~libtmux.Pane.capture_vt` and
{meth}`~libtmux.Window.capture_vt`, stream live `tmux -C` updates via
{meth}`~libtmux.Session.observe_vt`, {meth}`~libtmux.Pane.observe_vt`,
{meth}`~libtmux.vt.VtSessionObserver.snapshot_window`, and
>>>>>>> ae8d80be (docs(vt): Document window VT capture)
{fixture}`vt_observer`, encode mode-aware input via
{meth}`~libtmux.Pane.send_vt_input`, and check screens with
{func}`~libtmux.vt.assert_pane_screen`,
{func}`~libtmux.vt.assert_pane_screen_box`,
{func}`~libtmux.vt.assert_window_screen`, and
{func}`~libtmux.vt.assert_window_screen_box`.

Install with the `vt` extra:

```console
$ uv add "libtmux[vt]"
```

```{note}
{mod}`libtmux.vt`, {meth}`~libtmux.Pane.capture_vt`,
{meth}`~libtmux.Pane.observe_vt`, {meth}`~libtmux.Pane.send_vt_input`,
{meth}`~libtmux.Window.capture_vt`, {meth}`~libtmux.Session.observe_vt`, and
{fixture}`vt_observer` are provisional while `libvt` is pre-`0.1` and may
change across minor releases.
```

## Capture a pane and inspect its `Frame` grid

For synchronous inspection without opening a `tmux -C` client, call
{meth}`~libtmux.Pane.capture_vt`, {meth}`~libtmux.Pane.send_vt_input`, and
{func}`~libtmux.vt.assert_pane_screen` directly on a {class}`~libtmux.Pane`.
`captured.frame` is an immutable 2D `libvt.Frame` whose cells, soft-wrap
markers (`│W`), cursor coordinates, and `SGR` spans render directly as boxed
diagrams. Stop here if you only need one-shot captures:

```python
>>> import pytest; _ = pytest.importorskip("libvt")  # doctest: +HIDE
>>> import shlex
>>> import sys
>>> from libvt.testing import format_screen_box, serialize_vt_snapshot
>>> from libtmux.test.retry import retry_until
>>> from libtmux.vt import assert_pane_screen
>>> writer = (
...     "import sys; "
...     "sys.stdout.write("
...     "'\\x1b[2J\\x1b[H\\x1b[1;32mPASS\\x1b[0m suite=core_vt\\r\\n"
...     "\\x1b[7m> rerun\\x1b[0m'"
...     "); "
...     "sys.stdout.flush(); sys.stdin.read(1)"
... )
>>> quick_session = server.new_session(
...     session_name="vt-quick",
...     x=16,
...     y=3,
...     window_command=f"{shlex.quote(sys.executable)} -u -c {shlex.quote(writer)}",
... )
>>> quick_pane = quick_session.active_pane
>>> assert quick_pane is not None
>>> retry_until(lambda: "rerun" in quick_pane.capture_vt(history_lines=0).frame.text)
True
>>> captured = quick_pane.capture_vt(history_lines=0)
>>> frame = captured.frame
>>> print(format_screen_box(frame))
┌────────────────┐
│PASS suite=core_│↪
│vt              │
│> rerun         │
└────────────────┘
>>> print(serialize_vt_snapshot(frame, include_cursor_shape=False))
libvt-frame 2 3x16
┌────────────────┐
│PASS suite=core_│↪
│vt              │
│> rerun         │
└────────────────┘
row 0 used=16 written=16
style 0,0:4 fg=ansi:green bg=default bold
row 1 used=2 written=2
row 2 used=7 written=7
style 2,0:7 reverse
cursor 2,7 visible
>>> frame[0, 0].text, frame[0, 0].style.bold, frame[2, 0].style.reverse
('P', True, True)
>>> print(serialize_vt_snapshot(frame[0:2, 0:4], include_cursor_shape=False))
libvt-frame 2 2x4
┌────┐
│PASS│
│vt  │
└────┘
row 0 used=4 written=4
style 0,0:4 fg=ansi:green bg=default bold
row 1 used=2 written=2
cursor absent
>>> assert_pane_screen(captured, "PASS suite=core_\nvt\n> rerun", cursor=(2, 7))
>>> _ = quick_pane.send_vt_input("enter")
```

One-shot capture reports bracketed paste through
`DecMode.BRACKETED_PASTE in captured.frame.modes` (and raw
`captured.metadata.get("bracketed_paste_flag")`). When tmux omits the state,
`captured.fidelity.unavailable` includes `bracketed_paste_flag` and
`DecMode.BRACKETED_PASTE` is absent from `captured.frame.modes`. On those
servers, attach with {meth}`~libtmux.Pane.observe_vt` before the application
enables `?2004` to observe the mode change.

## Capture a multi-pane window (`Window.capture_vt`)

When a window holds split panes, {meth}`~libtmux.Window.capture_vt` captures
every pane in one `tmux` command batch and composites their cells, box-drawing
dividers and junctions (`│`, `─`, `├`), `pane-border-status` labels, and the
active pane's cursor into a single window `Frame` (alongside each pane's
individual capture in `win_captured.panes`):

```python
>>> import pytest; _ = pytest.importorskip("libvt")  # doctest: +HIDE
>>> import shlex
>>> import sys
>>> from libvt.testing import serialize_vt_snapshot
>>> from libtmux.constants import PaneDirection
>>> from libtmux.test.retry import retry_until
>>> from libtmux.vt import assert_window_screen_box
>>> py = shlex.quote(sys.executable)
>>> def _pane_cmd(title: str, body: str) -> str:
...     script = (
...         "import sys; "
...         f"sys.stdout.write({title!r} + {body!r}); "
...         "sys.stdout.flush(); sys.stdin.read(1)"
...     )
...     return f"{py} -u -c {shlex.quote(script)}"
>>> win_session = server.new_session(
...     session_name="vt-window",
...     x=21,
...     y=5,
...     window_command=_pane_cmd("\x1b]2;api\x07", "\x1b[1;32m200 OK\x1b[0m\r\nready"),
... )
>>> split_win = win_session.active_window
>>> _ = split_win.set_option("pane-border-style", "default")
>>> _ = split_win.set_option("pane-active-border-style", "fg=green")
>>> right_top = split_win.split(
...     direction=PaneDirection.Right,
...     attach=True,
...     shell=_pane_cmd("\x1b]2;db\x07", "\x1b[36mpg:up\x1b[0m"),
...     size=10,
... )
>>> right_bot = split_win.split(
...     direction=PaneDirection.Below,
...     attach=True,
...     shell=_pane_cmd("\x1b]2;jobs\x07", "q=0"),
...     size=2,
... )
>>> def _win_ready() -> bool:
...     txt = split_win.capture_vt().frame.text
...     return "ready" in txt and "pg:up" in txt and "q=0" in txt
>>> retry_until(_win_ready)
True
>>> win_captured = split_win.capture_vt()
>>> print(serialize_vt_snapshot(win_captured.frame))
size=21x5 cursor=(3,14,vis=True) alt=False modes=[?DECAWM]
┌─────────────────────┐
│200 OK    │pg:up     │
│ready     │          │
│          ├──────────│
│          │q=0       │
│          │          │
└─────────────────────┘
styles:
  r0[0..6]: bold fg=green
  r0[11..16]: fg=cyan
  r2[10..21]: fg=green
  r3[10..11]: fg=green
  r4[10..11]: fg=green
>>> assert_window_screen_box(
...     win_captured,
...     """
...     ┌─────────────────────┐
...     │200 OK    │pg:up     │
...     │ready     │          │
...     │          ├──────────│
...     │          │q=0       │
...     │          │          │
...     └─────────────────────┘
...     """,
...     cursor=(3, 14),
... )
>>> len(win_captured.panes), win_captured.layout.zoomed, win_captured.layout_stable
(3, False, True)
>>> for p in split_win.panes:
...     _ = p.send_vt_input("enter")
```

## Page through captured scrollback (`frame.viewport()`)

When `history_lines` retains primary scrollback (`None` for full history or a
positive row count), `frame.viewport(offset=...)` returns a rectangular view
shifted upward into scrollback without mutating the pane or terminal:

```python
>>> import pytest; _ = pytest.importorskip("libvt")  # doctest: +HIDE
>>> import shlex
>>> import sys
>>> from libvt.testing import serialize_vt_snapshot
>>> from libtmux.test.retry import retry_until
>>> log_writer = (
...     "import sys; "
...     "sys.stdout.write('step 1\\r\\nstep 2\\r\\nstep 3\\r\\nstep 4'); "
...     "sys.stdout.flush(); sys.stdin.read(1)"
... )
>>> hist_session = server.new_session(
...     session_name="vt-history",
...     x=12,
...     y=2,
...     window_command=f"{shlex.quote(sys.executable)} -u -c {shlex.quote(log_writer)}",
... )
>>> hist_pane = hist_session.active_pane
>>> assert hist_pane is not None
>>> retry_until(lambda: "step 4" in hist_pane.capture_vt().frame.text)
True
>>> hist_frame = hist_pane.capture_vt().frame
>>> print(serialize_vt_snapshot(hist_frame.viewport(offset=0), include_cursor_shape=False))
libvt-frame 2 2x12
┌────────────┐
│step 3      │
│step 4      │
└────────────┘
row 0 used=6 written=6
row 1 used=6 written=6
cursor 1,6 visible
>>> print(serialize_vt_snapshot(hist_frame.viewport(offset=2), include_cursor_shape=False))
libvt-frame 2 2x12
┌────────────┐
│step 1      │
│step 2      │
└────────────┘
row 0 used=6 written=6
row 1 used=6 written=6
cursor absent
>>> _ = hist_pane.send_vt_input("enter")
```

## Test an interactive terminal application running in tmux

For interactive TUIs that switch into the alternate screen (`?1049`), repaint on
key presses, or emit synchronized frames (`?2026`), attach a
{class}`~libtmux.vt.VtSessionObserver`, await tear-free `Frame` checkpoints
from {meth}`~libtmux.vt.VtPaneHandle.wait_until`, send structured input with
{meth}`~libtmux.vt.VtPaneHandle.send_input`, diff consecutive frames with
`vt_screen(..., diff=...)`, inspect timeout diagnostics, and verify
primary-screen restoration before closing the observer:

```python
>>> import pytest; _ = pytest.importorskip("libvt")  # doctest: +HIDE
>>> import asyncio
>>> import shlex
>>> import sys
>>> from libvt.input import Key
>>> from libvt.testing import format_screen_box, serialize_vt_snapshot, vt_screen
>>> from libtmux.vt import assert_pane_screen_box
>>> menu_app = (
...     "import sys, termios, tty; "
...     "fd = sys.stdin.fileno(); old = termios.tcgetattr(fd); tty.setraw(fd); "
...     "items = ['api', 'worker']; idx = 0\n"
...     "def draw():\n"
...     "    rows = ['Select service:'] + [\n"
...     "        f'\\x1b[7m> {it}\\x1b[0m' if i == idx else f'  {it}'\n"
...     "        for i, it in enumerate(items)\n"
...     "    ]\n"
...     "    sys.stdout.write("
...     "'\\x1b[?1049h\\x1b[?25l\\x1b[2J\\x1b[H' + '\\r\\n'.join(rows)"
...     ")\n"
...     "    sys.stdout.flush()\n"
...     "draw()\n"
...     "while True:\n"
...     "    b = sys.stdin.buffer.read(1)\n"
...     "    if b == b'\\x1b':\n"
...     "        seq = sys.stdin.buffer.read(2)\n"
...     "        if seq in (b'[B', b'OB'):\n"
...     "            idx = (idx + 1) % len(items); draw()\n"
...     "    elif b in (b'\\r', b'\\n'):\n"
...     "        termios.tcsetattr(fd, termios.TCSADRAIN, old)\n"
...     "        sys.stdout.write("
...     "f'\\x1b[?25h\\x1b[?1049lselected={items[idx]}\\r\\n'"
...     ")\n"
...     "        sys.stdout.flush()\n"
...     "        sys.stdin.buffer.read(1)\n"
...     "        break\n"
... )
>>> tui_session = server.new_session(
...     session_name="tui-recipe",
...     x=20,
...     y=4,
...     window_command=f"{shlex.quote(sys.executable)} -u -c {shlex.quote(menu_app)}",
... )
>>> tui_pane = tui_session.active_pane
>>> assert tui_pane is not None
>>> async def exercise_menu() -> None:
...     async with tui_session.observe_vt(history_lines=0) as observer:
...         handle = await observer.watch_pane(tui_pane)
...         initial = await handle.wait_until(
...             lambda frame: frame.buffer_kind == "alternate" and "worker" in frame.text
...         )
...         print(serialize_vt_snapshot(initial, include_cursor_shape=False))
...
...         await handle.send_input(Key("down"))
...         moved = await handle.wait_until(lambda frame: frame[2, 0].style.reverse)
...         assert_pane_screen_box(
...             moved,
...             """
...             ┌────────────────────┐
...             │Select service:     │
...             │  api               │
...             │> worker            │
...             │                    │
...             └────────────────────┘
...             """,
...         )
...         print(serialize_vt_snapshot(vt_screen(moved, diff=initial, include_cursor_shape=False)))
...
...         try:
...             await handle.wait_until("unreachable", timeout=0.05)
...         except TimeoutError as err:
...             assert "> worker" in str(err)
...             assert "recent_bytes" in str(err)
...
...         await handle.send_input(Key("enter"))
...         done = await handle.wait_until(
...             lambda frame: frame.buffer_kind != "alternate" and "selected=worker" in frame.text
...         )
...         assert done.cursor is not None and done.cursor.visible is True
...         print(format_screen_box(done))
>>> asyncio.run(exercise_menu())
libvt-frame 2 4x20
┌────────────────────┐
│Select service:     │
│> api               │
│  worker            │
│                    │
└────────────────────┘
row 0 used=15 written=15
row 1 used=5 written=5
style 1,0:5 reverse
row 2 used=8 written=8
cursor 2,8 hidden
row 1 cols 0..1: '>' -> ' '
row 2 cols 0..1: ' ' -> '>'
styles: r1[0..5]: reverse -> r2[0..8]: reverse
  ┌────────────────────┐
  │Select service:     │
- │> api               │
+ │  api               │
  │^                   │
- │  worker            │
+ │> worker            │
  │^                   │
  │                    │
  └────────────────────┘
  row 0 used=15 written=15
  row 1 used=5 written=5
- style 1,0:5 reverse
  row 2 used=8 written=8
+ style 2,0:8 reverse
  cursor 2,8 hidden
┌────────────────────┐
│selected=worker     │
│                    │
│                    │
│                    │
└────────────────────┘
```

## API Reference

```{eval-rst}
.. automodule:: libtmux.vt
   :members:
```
