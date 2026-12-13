(pane-interaction)=

# Pane interaction

A {class}`~libtmux.Pane` is a live terminal you drive from Python: you type into
it, read back what it printed, resize it, and tear it down when you're finished.
That makes the pane the unit you reach for when automating a shell, testing a
CLI, or orchestrating a terminal workflow.

Most of that work is two methods — {meth}`~libtmux.Pane.send_keys` to type and
{meth}`~libtmux.Pane.capture_pane` to read the screen back. If those two cover
you, you can stop after the first two sections; everything below is for the
rarer cases — waiting on output, querying a pane's state, resizing, and cleanup.

To follow along live, open two terminals.

In the first, start tmux:

```console
$ tmux
```

In the second, start `python` (or `ptpython`, if you have it):

```console
$ python
```

## Sending commands

{meth}`~libtmux.Pane.send_keys` types text into the pane exactly as if you had
typed it at the keyboard, and by default presses Enter so the shell runs it.
That default is what you want most of the time: hand it a command string and it
executes. The arguments below come into play only when you need to type without
running, send characters tmux would otherwise interpret, or invoke send-keys
purely for its flags.

### Basic command execution

```python
>>> pane = window.split(shell='sh')

>>> pane.send_keys('echo "Hello from libtmux"')

>>> import time; time.sleep(0.1)  # Allow command to execute

>>> output = pane.capture_pane()
>>> 'Hello from libtmux' in '\\n'.join(output)
True
```

### Send without pressing Enter

Sometimes you want the text sitting at the prompt without running it — to stage
a command, or to feed a keystroke a running program is waiting on. Pass
`enter=False` to type without pressing Enter:

```python
>>> pane.send_keys('echo "waiting"', enter=False)

>>> # Text is typed but not executed
>>> output = pane.capture_pane()
>>> 'waiting' in '\\n'.join(output)
True
```

When you're ready to run it, press Enter on its own with
{meth}`~libtmux.Pane.enter`:

```python
>>> import time

>>> # First type something without pressing Enter
>>> pane.send_keys('echo "execute me"', enter=False)

>>> pane.enter()  # doctest: +ELLIPSIS
Pane(%... Window(@... ..., Session($... ...)))

>>> time.sleep(0.2)

>>> output = pane.capture_pane()
>>> 'execute me' in '\\n'.join(output)
True
```

### Literal mode for special characters

Both tmux and your shell interpret certain characters. Pass `literal=True` to
send them through untouched, so a tab or escape arrives as the literal byte
rather than a key tmux acts on.

Literal mode bypasses tmux's key-name parsing; the shell still interprets
the resulting text.

```python
>>> import time

>>> pane.send_keys('echo "Tab:\\tNewline:\\n"', literal=True)

>>> time.sleep(0.1)
```

### Suppress shell history

Pass `suppress_history=True` to prepend a space before the command. In a shell
configured to ignore space-prefixed lines, that keeps the command out of your
history — useful when the command carries a secret:

```python
>>> import time

>>> pane.send_keys('echo "secret command"', suppress_history=True)

>>> time.sleep(0.1)
```

### Flag-only invocation

Sometimes you want send-keys only for its side effects — resetting the pane or
repeating the last key — and have no text to type. Pass `cmd=None` to invoke it
for the flags alone:

```python
>>> # Repeat the last key 5 times (-N 5)
>>> pane.send_keys(cmd=None, repeat=5)

>>> # Reset the pane to default state (-R)
>>> pane.send_keys(cmd=None, reset=True)
```

`cmd=None` requires at least one of `reset=True`, `repeat=N`, or
`copy_mode_cmd=...`; calling it with no flag raises `ValueError` to
prevent silent no-ops.

## Capturing output

{meth}`~libtmux.Pane.capture_pane` reads the pane's screen back to you as a list
of lines — one string per row, top to bottom. With no arguments you get the
visible screen, which is what most reads want. The parameters below extend that
reach: into scrollback, keeping color, stitching wrapped lines, or preserving
spacing. Reach for them only when a plain capture drops something you need.

### Basic capture

```python
>>> import time

>>> pane.send_keys('echo "Line 1"; echo "Line 2"; echo "Line 3"')

>>> time.sleep(0.1)

>>> output = pane.capture_pane()
>>> isinstance(output, list)
True
>>> any('Line 2' in line for line in output)
True
```

### Capture with line ranges

By default you read the visible screen. Pass `start` and `end` to widen or
narrow that window — negative numbers count back from the visible region, and
`'-'` reaches the start of history or the current line:

```python
>>> # Capture last 5 lines of visible pane
>>> recent = pane.capture_pane(start=-5, end='-')
>>> isinstance(recent, list)
True

>>> # Capture from start of history to current
>>> full_history = pane.capture_pane(start='-', end='-')
>>> len(full_history) >= 0
True
```

### Capture with ANSI escape sequences

A plain capture strips color and formatting, handing you clean text. When you
need the styling instead — to assert a prompt really printed in red — pass
`escape_sequences=True` to keep the ANSI codes intact:

```python
>>> import time

>>> pane.send_keys('printf "\\033[31mRED\\033[0m \\033[32mGREEN\\033[0m"')
>>> time.sleep(0.1)

>>> # Capture with ANSI codes stripped (default)
>>> output = pane.capture_pane()
>>> 'RED' in '\\n'.join(output)
True

>>> # Capture with ANSI escape sequences preserved
>>> colored_output = pane.capture_pane(escape_sequences=True)
>>> isinstance(colored_output, list)
True
```

### Join wrapped lines

A line longer than the pane wraps onto several rows, and a plain capture returns
it as several strings. Pass `join_wrapped=True` to stitch those rows back into
one logical line:

```python
>>> import time

>>> # Send a very long line that will wrap
>>> pane.send_keys('echo "' + 'x' * 200 + '"')
>>> time.sleep(0.1)

>>> # Capture with wrapped lines joined
>>> output = pane.capture_pane(join_wrapped=True)
>>> isinstance(output, list)
True
```

### Preserve trailing spaces

By default, trailing spaces are trimmed. Use `preserve_trailing=True` to keep them:

```python
>>> import time

>>> pane.send_keys('printf "text   \\n"')  # 3 trailing spaces
>>> time.sleep(0.1)

>>> # Capture with trailing spaces preserved
>>> output = pane.capture_pane(preserve_trailing=True)
>>> isinstance(output, list)
True
```

### Capture flags summary

The full set of capture flags, and the tmux flag each one maps to:

| Parameter | tmux Flag | Description |
|-----------|-----------|-------------|
| `escape_sequences` | `-e` | Include ANSI escape sequences (colors, attributes) |
| `escape_non_printable` | `-C` | Escape non-printable chars as octal `\xxx` |
| `join_wrapped` | `-J` | Join wrapped lines back together |
| `preserve_trailing` | `-N` | Preserve trailing spaces at line ends |
| `trim_trailing` | `-T` | Trim trailing empty positions (tmux 3.4+) |
| `pending` | `-P` | Dump the unprocessed input buffer instead of the screen |

:::{note}
The `trim_trailing` parameter requires tmux 3.4+. If used with an older version,
a warning is issued and the flag is ignored.
:::

### Capturing the pending input buffer

For the rarer case where you need what tmux has read but not yet drawn, pass
`pending=True`. It dumps bytes tmux has buffered in its parser but
not yet committed to the pane's terminal — input the tmux process read
from the pane's PTY but hasn't fed through its escape-sequence parser
into the visible screen. Use it to inspect partial control sequences
mid-write.

```python
>>> pending = pane.capture_pane(pending=True)
>>> isinstance(pending, list)
True
```

`pending=True` is mutually exclusive with the line-range and screen-mode
flags (`start`, `end`, `escape_sequences`, etc.) — tmux ignores them when
`-P` is set.

(capture-since)=

### Capturing only what is new

{meth}`~libtmux.Pane.capture_pane` answers "what is on screen right now?". When
you watch a pane over time — tailing a build, following a long-running command —
the question becomes "what changed since I last looked?", and re-capturing the
whole screen every tick makes you answer it yourself.

{meth}`~libtmux.Pane.capture_since` answers it directly. It returns the rows
written since a {class}`~libtmux.capture.CaptureCursor`, plus a fresh cursor to
resume from:

```python
>>> from libtmux.test.retry import retry_until

>>> first = pane.capture_since()
>>> pane.send_keys('echo watching')

>>> retry_until(
...     lambda: any(
...         'watching' in line
...         for line in pane.capture_since(first.cursor).lines
...     ),
...     2,
... )
True
```

The cursor is immutable and the call never advances it, so replaying one is
always safe. Assign the returned cursor to move forward:

```python
>>> latest = pane.capture_since()
>>> pane.capture_since(latest.cursor).lines
[]
```

#### When output is genuinely gone

tmux keeps a bounded scrollback. If `clear-history` runs, or output floods past
`history-limit`, the rows a cursor pointed at stop existing. Rather than return
a delta that quietly omits them, `capture_since` falls back to the current
visible screen and sets `lines_missed`:

```python
>>> from libtmux.test.retry import retry_until

>>> pane.send_keys('printf "scroll %s\\n" $(seq 1 60)')
>>> retry_until(lambda: pane.capture_since().cursor.history_size > 0, 3)
True

>>> before_clear = pane.capture_since()
>>> pane.cmd('clear-history')
<libtmux...>

>>> pane.send_keys('echo after')
>>> retry_until(
...     lambda: pane.capture_since(before_clear.cursor).lines_missed is True, 3
... )
True
```

Treat `lines_missed=True` as "some output was lost" — the returned rows are
still real, they are just not the complete delta.

Two conditions raise instead of degrading, because continuing would mean reading
a different program's output through a cursor that looks valid:
{exc}`~libtmux.exc.PaneLifecycleChanged` when the pane died or was respawned,
and {exc}`~libtmux.exc.InvalidCaptureCursor` when a cursor is replayed against
another pane. Both derive from {exc}`~libtmux.exc.CaptureCursorError`, so one
`except` clause covers every way a cursor stops being usable.

Cursors serialize for callers that hand them across a process or wire boundary:

```python
>>> from libtmux.capture import CaptureCursor

>>> cursor = pane.capture_since().cursor
>>> CaptureCursor.from_str(str(cursor)) == cursor
True
```

## Waiting for output

tmux runs commands asynchronously: {meth}`~libtmux.Pane.send_keys` returns the
moment the keystrokes are sent, not when the command finishes. So when a later
step depends on a command completing, you wait for proof in the output rather
than guessing at a fixed delay.

The honest cost is that this means polling — capturing the pane on a short
interval until a marker you control appears. It's a busy wait, not an event, but
it's reliable across shells and commands because you're checking the one thing
that matters: what actually printed.

Match complete output lines so the echoed command cannot satisfy its own
marker. Use a fresh pane or a marker unique to the invocation, since old
markers remain in scrollback. A completion marker does not report exit status.

### Polling for completion marker

```python
>>> import time

>>> pane.send_keys('echo; sleep 0.2; echo "TASK_COMPLETE"')

>>> # Poll for completion
>>> for _ in range(30):
...     output = pane.capture_pane()
...     if 'TASK_COMPLETE' in [line.strip() for line in output]:
...         break
...     time.sleep(0.1)

>>> 'TASK_COMPLETE' in [line.strip() for line in output]
True
```

### Helper function for waiting

Wrapping that loop in a helper keeps the pattern out of the way of your actual
logic:

```python
>>> import time

>>> def wait_for_text(pane, text, timeout=5.0):
...     """Wait for text to appear in pane output."""
...     start = time.monotonic()
...     while time.monotonic() - start < timeout:
...         output = pane.capture_pane()
...         if text in [line.strip() for line in output]:
...             return True
...         time.sleep(0.1)
...     return False

>>> pane.send_keys('echo; echo "READY"')
>>> wait_for_text(pane, 'READY', timeout=2.0)
True
```

(channel-completion)=

### Cooperative completion through a channel

For commands you control, a unique `tmux wait-for` channel signals an explicit
completion point without polling. {meth}`~libtmux.Server.wait_for` accepts a
positive finite `timeout` in seconds on an ordinary wait and raises
{exc}`~libtmux.exc.TmuxCommandTimeout` if the signal does not arrive in time.
Omitting `timeout` keeps the wait unbounded even when
{attr}`~libtmux.Server.timeout` is configured on the server.

This example runs a noninteractive producer on the waiter's server and signals
the channel after its work finishes:

```python
>>> import shlex, uuid
>>> channel = "job-" + uuid.uuid4().hex
>>> endpoint = server.cmd("display-message", "-p", "#{socket_path}").stdout[0]
>>> signal = shlex.join(
...     [server.tmux_bin or "tmux", "-S", endpoint, "wait-for", "-S", channel]
... )
>>> job = session.new_window(
...     window_name="channel-job",
...     window_shell=shlex.join(["/bin/sh", "-c", signal + "; exec cat"]),
... )
>>> server.wait_for(channel, timeout=2.0)
>>> job.kill()
```

An existing pane requires its shell to execute the submitted line and its
`tmux` command to address the same server socket. Reaching the signal means
that point in the command ran; it does not report the producer's exit status.
Expiry kills and reaps only the waiting tmux client — the producer and server
keep running.

Three details of tmux's channel table (`cmd-wait-for.c`) shape how you name
and reuse channels:

- **Post-timeout waiter cleanup.** On tmux 3.8+, disconnecting a timed-out
  client withdraws its queued wait (`cmd_wait_for_client_lost`). On tmux 3.7c
  and earlier, the abandoned wait entry stays queued, so the next `wait-for -S`
  on that channel wakes the dead entry rather than recording a remembered
  signal. Give each operation a fresh channel name (such as a UUID) to avoid
  stale entries across tmux versions.
- **Double `-S` clears a remembered signal.** Sending `wait-for -S` when no
  client is waiting marks the channel woken; sending a second `wait-for -S`
  before any waiter arrives removes the channel and clears that remembered
  state. Signal once per fresh channel.
- **Server shutdown flushes waiters with exit status `0`.** When the tmux
  server exits (`cmd_wait_for_flush`), tmux releases every waiting client with
  return code `0` and empty stderr. Check {meth}`~libtmux.Server.is_alive` or
  read an explicit result marker when distinguishing a normal signal from
  server shutdown matters.

Bounds apply only to ordinary signal waits. `lock=True`, `unlock=True`, and
`set_flag=True` refuse an explicit `timeout` with `ValueError` because
killing a queued `wait-for -L` client cannot safely release a lock tmux grants
later. When {attr}`~libtmux.Server.timeout` is set on the server, immediate
`set_flag=True` and `unlock=True` calls inherit that bound while ordinary waits
and `lock=True` remain unbounded. See {ref}`automation-patterns` for combining
channels with status capture and multi-pane workflows.

## Querying pane state

{meth}`~libtmux.Pane.display_message` asks tmux to evaluate a format string
against the pane and hand back the result — its size, working directory, process
id, and the rest of tmux's `#{pane_*}` variables. Pass `get_text=True` to get
the answer as a list of strings.

Each call is a round-trip to tmux, which is exactly what you want for state that
moves as you watch it — dimensions during a resize, the working directory after
a `cd` — since you get a fresh reading rather than a value cached when the object
was built.

To show text from users exactly, without tmux expanding a `#` or `%` in it,
see {ref}`formats`.

### Get pane dimensions

```python
>>> width = pane.display_message('#{pane_width}', get_text=True)
>>> isinstance(width, list) and len(width) > 0
True

>>> height = pane.display_message('#{pane_height}', get_text=True)
>>> isinstance(height, list) and len(height) > 0
True
```

### Get pane information

```python
>>> # Current working directory
>>> cwd = pane.display_message('#{pane_current_path}', get_text=True)
>>> isinstance(cwd, list)
True

>>> # Pane ID
>>> pane_id = pane.display_message('#{pane_id}', get_text=True)
>>> pane_id[0].startswith('%')
True
```

### Common format variables

A few of the format variables you'll reach for most often:

| Variable | Description |
|----------|-------------|
| `#{pane_width}` | Pane width in characters |
| `#{pane_height}` | Pane height in characters |
| `#{pane_current_path}` | Current working directory |
| `#{pane_pid}` | PID of the pane's shell |
| `#{pane_id}` | Unique pane ID (e.g., `%0`) |
| `#{pane_index}` | Pane index in window |

## Resizing panes

{meth}`~libtmux.Pane.resize` changes how much of the window a pane occupies. It
covers three needs through one method: set an exact size, nudge a dimension by a
relative amount, or toggle zoom to make the pane fill the window and back. The
result is bounded by the window and the pane's neighbors — tmux grants the space
it can, so treat a resize as a request, not a guarantee.

### Resize by specific dimensions

```python
>>> # Make pane larger
>>> pane.resize(height=20, width=80)  # doctest: +ELLIPSIS
Pane(%... Window(@... ..., Session($... ...)))
```

### Resize by adjustment

To grow or shrink a pane relative to its current size, name a direction from
{class}`~libtmux.constants.ResizeAdjustmentDirection` and how far to move:

```python
>>> from libtmux.constants import ResizeAdjustmentDirection

>>> # Increase height by 5 rows
>>> pane.resize(adjustment_direction=ResizeAdjustmentDirection.Up, adjustment=5)  # doctest: +ELLIPSIS
Pane(%... Window(@... ..., Session($... ...)))

>>> # Decrease width by 10 columns
>>> pane.resize(adjustment_direction=ResizeAdjustmentDirection.Left, adjustment=10)  # doctest: +ELLIPSIS
Pane(%... Window(@... ..., Session($... ...)))
```

### Zoom toggle

Zoom blows a pane up to fill the whole window so you can focus on it, then
restores the layout on the next call. It's a toggle, so the same call both
zooms and unzooms:

```python
>>> # Zoom pane to fill window
>>> pane.resize(zoom=True)  # doctest: +ELLIPSIS
Pane(%... Window(@... ..., Session($... ...)))

>>> # Unzoom
>>> pane.resize(zoom=True)  # doctest: +ELLIPSIS
Pane(%... Window(@... ..., Session($... ...)))
```

## Clearing the pane

{meth}`~libtmux.Pane.clear` wipes the pane's visible screen, leaving a clean
prompt — it runs `reset` in the pane, so it restores terminal state, not just
the screen:

```python
>>> pane.clear()  # doctest: +ELLIPSIS
Pane(%... Window(@... ..., Session($... ...)))
```

## Killing panes

{meth}`~libtmux.Pane.kill` destroys a pane and the process running inside it.
Once killed, the pane is gone from its window, and any {class}`~libtmux.Pane`
object still pointing at it is stale — drop the reference rather than reusing it.

```python
>>> # Create a temporary pane
>>> temp_pane = pane.split()
>>> temp_pane in window.panes
True

>>> # Kill it
>>> temp_pane.kill()
>>> temp_pane not in window.panes
True
```

### Kill all except current

Pass `all_except=True` to invert the target — kill every other pane in the
window and keep this one. It's the quick way to collapse a window back to a
single pane:

```python
>>> # Setup: create multiple panes
>>> pane.window.resize(height=60, width=120)  # doctest: +ELLIPSIS
Window(@... ...)

>>> keep_pane = pane.split()
>>> extra1 = pane.split()
>>> extra2 = pane.split()

>>> # Kill all except keep_pane
>>> keep_pane.kill(all_except=True)

>>> keep_pane in window.panes
True
>>> extra1 not in window.panes
True
>>> extra2 not in window.panes
True

>>> # Cleanup
>>> keep_pane.kill()
```

## Practical recipes

These tie the pieces together into the patterns you'll actually reach for:
running a command and collecting its output, and scanning output for trouble.
Lift them as-is or adapt them — both lean only on the
{meth}`~libtmux.Pane.send_keys` and {meth}`~libtmux.Pane.capture_pane` methods
you've already met.

### Recipe: run command and capture output

```python
>>> import time

>>> def run_and_capture(pane, command, marker='__DONE__', timeout=5.0):
...     """Run a command and return its output."""
...     pane.send_keys(f'{command}; echo; echo {marker}')
...     start = time.monotonic()
...     while time.monotonic() - start < timeout:
...         output = pane.capture_pane()
...         if marker in [line.strip() for line in output]:
...             return output  # Return all captured output
...         time.sleep(0.1)
...     raise TimeoutError(f'Command did not complete within {timeout}s')

>>> result = run_and_capture(pane, 'echo "captured text"', timeout=2.0)
>>> 'captured text' in '\\n'.join(result)
True
```

### Recipe: check for error patterns

```python
>>> import time

>>> def check_for_errors(pane, error_patterns=None):
...     """Check pane output for error patterns."""
...     if error_patterns is None:
...         error_patterns = ['error:', 'Error:', 'ERROR', 'failed', 'FAILED']
...     output = '\\n'.join(pane.capture_pane())
...     for pattern in error_patterns:
...         if pattern in output:
...             return True
...     return False

>>> pane.send_keys('echo "All good"')
>>> time.sleep(0.1)
>>> check_for_errors(pane)
False
```

:::{seealso}
- {ref}`api` for the full API reference
- {class}`~libtmux.Pane` for all pane methods
- {ref}`automation-patterns` for advanced orchestration patterns
:::
