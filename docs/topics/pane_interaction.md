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

The examples use the `server`, `session`, `window` and `pane` objects from
the {ref}`quickstart`. Use a private tmux server. Each example starts
with a fresh pane, and the binding examples change the server's key table.

## Sending commands

{meth}`~libtmux.Pane.send_keys` sends a command string and presses Enter by
default. Pass `enter=False` to type without submitting the line. If tmux
reports a failure, libtmux raises {exc}`~libtmux.exc.LibTmuxException`
and skips Enter.

(basic-command-execution)=

### Run a command and read its output

A successful send means tmux accepted the input. The shell may still be
working. Here `retry_until` polls for a whole output line so the command
echo cannot satisfy the check. For long-running commands, see
{ref}`automation-patterns` for completion signals and timeouts.

```python
>>> from libtmux.test.retry import retry_until
>>> pane = window.split(shell="sh")
>>> _ = retry_until(lambda: pane.capture_pane() == ["$"])
>>> pane.send_keys('echo "Hello from libtmux"')
>>> retry_until(lambda: "Hello from libtmux" in pane.capture_pane())
True
```

### Send without pressing Enter

Use `enter=False` to stage a command at the prompt. This shell has echoed
the input and is still waiting for Enter.

```python
>>> from libtmux.test.retry import retry_until
>>> pane = window.split(shell="sh")
>>> _ = retry_until(lambda: pane.capture_pane() == ["$"])
>>> pane.send_keys('echo "waiting"', enter=False)
>>> retry_until(lambda: pane.capture_pane() == ['$ echo "waiting"'])
True
```

Call {meth}`~libtmux.Pane.enter` to submit a staged line.

```python
>>> from libtmux.test.retry import retry_until
>>> pane = window.split(shell="sh")
>>> _ = retry_until(lambda: pane.capture_pane() == ["$"])
>>> pane.send_keys('echo "execute me"', enter=False)
>>> _ = pane.enter()
>>> retry_until(lambda: "execute me" in pane.capture_pane())
True
```

(literal-mode-for-special-characters)=

### Type text or press a key

By default, tmux treats a key name such as `Enter` as a keypress. To type
the five letters and leave the cursor after them, set both `literal=True`
and `enter=False`.

```python
>>> pane.send_keys("Enter", literal=True, enter=False)
```

| Argument | Effect |
| --- | --- |
| `literal=True` | Skip tmux key-name lookup and type the text. |
| `enter=False` | Omit the Enter keypress that follows the input. |
| `expand_formats=True` | Pass `-F` to tmux. Ordinary input such as `#{pane_id}` stays unchanged with either value of `literal`. |

See {ref}`sending-format-values` to type a value from tmux or use a format
in a copy-mode search.

The shell still interprets the text it receives when you press Enter.

### Send several keys in one command

A string is one argument. The first call types the seven characters
`C-a C-b`. The second sends two control keys, bytes `01 02`.

```python
>>> pane.send_keys("C-a C-b", enter=False)
>>> pane.send_keys(keys=("C-a", "C-b"))
```

Pass a nonempty list or tuple to `keys`. Each element stays one argument,
including spaces, an empty string or a final semicolon. `repeat` repeats
the whole sequence. To press Enter once at the end, ask for it.

```python
>>> pane.send_keys(keys=["a", "b"], repeat=2, enter=True)
```

For hex input, use one byte per element or a single space-separated string.
Both calls type `AB` without Enter.

```python
>>> pane.send_keys(keys=["41", "42"], hex_keys=True)
>>> pane.send_keys("41 42", hex_keys=True)
```

### Send from an asyncio application

`send_keys` waits for the tmux command to return. To keep the event
loop responsive, run the call in a worker thread. Await each send in
order when the next key depends on the previous one.

```python
>>> import asyncio
>>> async def type_word(pane):
...     await asyncio.to_thread(pane.send_keys, "hello", literal=True, enter=False)
>>> asyncio.run(type_word(pane))
```

Cancelling the await can leave a running worker to finish the send.
Check the pane before retrying.

### Send a key through a client

On tmux 3.4 and later, `key_name=True` routes input through a client's
key table (`-K`). If `F12` has a binding there, tmux runs it. Use the
`client_name` of an {ref}`attached client <clients>` to choose one when
several are connected.

```python
>>> def press_f12(pane, client_name):
...     pane.send_keys("F12", key_name=True, target_client=client_name, enter=False)
```

For ordinary input, `target_client` selects client dispatch on its own.
If two clients share a terminal, tmux chooses the first matching client
for `target_client`. Omit the name and use `key_name=True` to use the
current client instead.

Client dispatch omits Enter by default. With `enter=True`, libtmux checks
the selected process ID again before sending Enter. If the client changed,
libtmux raises {exc}`~libtmux.exc.TmuxTransportError` and skips Enter.
A suspended client can still match a terminal name on tmux 3.7 and later
even when `list-clients` hides it. `target_client` follows tmux's `-c`
lookup and selects that hidden client. Resume it or use a distinct terminal
when you meant to reach the visible client. A binding can finish asynchronously,
so check its effect before retrying.

Client names also participate in tmux's session target syntax. libtmux uses
the equivalent full or short tty spelling to avoid an exact session-name
collision. If sessions occupy both spellings, rename one of them before using
that tty as `target_client`.

On tmux 3.3a, older versions of libtmux warned and sent the key directly
to the pane. Now {exc}`~libtmux.exc.VersionTooLow` stops the call before
any input. Ordinary key names such as `C-a` still work without client
dispatch.

Use `pane.send_keys("a", enter=False)` when the application needs the
character. On tmux 3.4 an unbound `a` sent through `-K` can disappear even
when the command succeeds.

(forward-binding-events)=

### Forward the event that triggered a binding

Use {class}`~libtmux.constants.Forward` with {meth}`~libtmux.Server.bind_key`
to let the application receive the original event. These examples replace
two root-table bindings on the server. Try them on a private server.

```python
>>> from libtmux.constants import Forward
>>> server.bind_key("g", Forward.Key, key_table="root")
>>> server.bind_key("MouseDown1Pane", Forward.Mouse, key_table="root")
```

`Forward.Key` runs `send-keys` without arguments. Pressing `g` sends one
`g` to the application. `Forward.Mouse` runs `send-keys -M`. With tmux's
`mouse` option on and an application listening for mouse input, the pane
under the pointer receives the click. Keyboard focus can stay in another
pane. Binding the click leaves the `mouse` option unchanged.

The event belongs to the binding. A standalone `send-keys -M` has no
mouse target, even when a client is attached. Forwarding a click requires
a real event. It does not generate mouse bytes for a chosen pane.

### Suppress shell history

Pass `suppress_history=True` to prepend a space before the command.
Whether the shell records it depends on the shell's history settings.

```python
>>> from libtmux.test.retry import retry_until
>>> pane = window.split(shell="sh")
>>> _ = retry_until(lambda: pane.capture_pane() == ["$"])
>>> pane.send_keys("pwd", suppress_history=True, enter=False)
>>> retry_until(lambda: pane.capture_pane() == ["$  pwd"])
True
```

(flag-only-invocation)=

### Repeat input or set a copy-mode count

Supply the key to repeat it. Only the first call below types anything.
It sends `ww`. A repeat count alone sends no key and no Enter.

```python
>>> pane.send_keys("w", repeat=2, enter=False)
>>> pane.send_keys(repeat=2)
```

From tmux 3.4, wrap a repeat expression in {class}`~libtmux.Format`.
The daemon evaluates it when it processes the command. An integer works on
every supported version. With several clients attached, a count that
uses `#{client_session}` follows tmux's choice of current client. Use
`target_client` only when you want client dispatch for ordinary input.

```python
>>> from libtmux import Format, exc
>>> _ = session.set_option("@reps", "3")
>>> try:
...     pane.send_keys("w", repeat=Format("#{@reps}"), enter=False)
... except exc.VersionTooLow:
...     pane.send_keys("w", repeat=3, enter=False)
```

In copy mode a count alone applies to the next motion. Here the cursor
moves two columns to the right.

```python
>>> from libtmux.test.retry import retry_until
>>> pane = window.split(shell="printf 'abcd'; exec cat")
>>> _ = retry_until(lambda: "abcd" in pane.capture_pane())
>>> pane.copy_mode()
>>> pane.send_keys(copy_mode_cmd="start-of-line")
>>> pane.send_keys(repeat=2)
>>> pane.send_keys(copy_mode_cmd="cursor-right")
>>> pane.display_message("#{copy_cursor_x}", get_text=True)
['2']
>>> pane.send_keys(copy_mode_cmd="cancel")
```

Use `pane.send_keys(reset=True)` to reset the terminal without typing.
Calling `pane.send_keys()` with no input or operation raises `ValueError`.

(copy-mode-arguments)=

### Pass arguments to a copy-mode command

Give the command name and its arguments separately. This example searches
for one term with a leading dash, a space and a final semicolon.

```python
>>> pane.copy_mode()
>>> pane.send_keys(copy_mode_cmd="search-forward", copy_mode_args=["-two words;"])
>>> pane.display_message("#{pane_search_string}", get_text=True)
['-two words;']
>>> pane.send_keys(copy_mode_cmd="cancel")
```

Pass the term as written. Through tmux 3.5a, `search-forward` takes it
directly. From 3.6, libtmux places `--` between the command and a term
beginning with `-`. The same rule applies to backward searches. Options
on other commands, such as `copy-selection -P`, keep their meaning.

An empty string in `copy_mode_args` counts as an argument. `cancel` takes
none. Leave `copy_mode_args` out to exit copy mode.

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

(pane-run)=

### Run a command and get its exit status

{meth}`~libtmux.Pane.run` does that wait for you when the pane sits at a shell
prompt. It types one command into the shell already running in the pane, waits
until the shell has finished it, and returns a
{class}`~libtmux.pane.CommandResult` with the exit status and what the command
printed. The typed line and the markers that frame the output are left out.

```python
>>> pane = window.split(shell="sh")
>>> result = pane.run("echo hello; sh -c 'exit 7'")
>>> result.exit_status
7
>>> result.output
'hello'
```

A nonzero status is a result, not an exception. The command runs in the pane's
own shell, so a `cd`, an exported variable or an activated virtualenv is still
there for the next call:

```python
>>> pane = window.split(shell="sh")
>>> pane.run("cd /; export GREETING=hello").exit_status
0
>>> pane.run('pwd; echo "$GREETING"').output
'/\nhello'
```

Without `timeout`, `run` waits as long as the command takes. With it, `run`
presses `C-c` in the pane when the time is up and raises
{exc}`~libtmux.exc.PaneRunTimeout`, which carries the output so far. The shell
drops the rest of the typed line, so the pane takes the next command:

```python
>>> from libtmux import exc
>>> pane = window.split(shell="sh")
>>> pane.run("echo ready").output
'ready'
>>> try:
...     pane.run("echo before; sleep 30", timeout=1)
... except exc.PaneRunTimeout as error:
...     print(error.output)
before
>>> pane.run("echo after").output
'after'
```

`C-c` reaches whatever is in the pane's foreground, so a timeout on a busy
pane interrupts the program that was already running there. A program that
ignores the interrupt keeps the pane until it ends.

`run` types a POSIX shell line. What happens to it depends on the program in
the pane's foreground:

| Foreground program | What `run` does |
| --- | --- |
| `sh`, `bash`, `zsh` | Runs the command. Tested on real panes. |
| Another POSIX shell, such as `ksh` | Types the same line. Not tested. |
| `fish`, `csh`, `tcsh`, `nu`, `elvish`, `ion`, `pwsh`, `xonsh` | Raises {exc}`~libtmux.exc.UnsupportedShell` and types nothing. |
| Anything else: an editor, a REPL, a command the shell is still running | Types the line. The program may read it as its input; otherwise the shell runs it when the program ends. |

In the last row `run` has no way to know: tmux reports a program's name, not
whether it is waiting at a prompt. Give such a call a `timeout`. The error's
`started` attribute is `False` when the shell never ran the line.

What it costs:

- It is a polling wait. `run` captures the pane on a short interval until the
  end marker appears. In exchange the shell needs only `printf` and `eval`,
  and does not have to reach the tmux server the way a
  {ref}`channel <channel-completion>` does.
- The output is what tmux rendered: rows of text with wrapped rows rejoined,
  standard output and standard error together, without colors. Output that
  outgrew the pane's `history-limit` comes back as what is left of it, with
  `output_complete` set to `False`.
- The typed line and the markers stay on the pane's screen.
- A pane in copy mode, with its input disabled or with `synchronize-panes` on
  raises {exc}`~libtmux.exc.PaneError` before anything is typed, because the
  line would not reach one shell as typed.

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
