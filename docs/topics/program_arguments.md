(program_arguments)=

# Program arguments

Pass `argv` when a program needs individual arguments without shell expansion:

```python
>>> program = session.new_window(argv=["cat", "-n"])
>>> program.active_pane.pane_dead
'0'
```

`argv` contains the executable followed by its arguments. Spaces, empty
arguments, `$HOME`, `$(...)`, tmux format syntax, Unicode, semicolons, and
leading dashes reach the program literally. libtmux preserves argument
boundaries and escapes tmux's command-separator syntax; callers should not
shell-quote individual arguments.

An empty sequence, a string passed as `argv`, a non-string element, an empty
executable, and embedded NUL characters are rejected before creation or
replacement.

## A program without arguments

tmux gives a single command argument to the default shell, which would split
and expand it. libtmux keeps a one-element `argv` literal by starting it
through `/bin/sh`, which replaces itself with the program:

```python
>>> lone = session.new_window(argv=["cat"])
>>> lone.active_pane.pane_dead
'0'
```

The program is the pane's process and receives no arguments. tmux's
`pane_start_command` shows the `/bin/sh` launcher. A program that cannot be
found exits with status 127.

## Creation and respawn

The same `argv` parameter is available on session creation, window creation,
pane splitting, and pane/window respawn:

```python
>>> created = server.new_session(session_name="argv-example", argv=["cat", "-n"])
>>> first = created.active_window
>>> from libtmux.constants import WindowDirection
>>> adjacent = first.new_window(argv=["cat", "-n"], direction=WindowDirection.After)
>>> tiled = adjacent.split(argv=["cat", "-n"])
>>> another = tiled.split(argv=["cat", "-n"])
>>> another.respawn(kill=True, argv=["cat", "-n"])
>>> first.respawn(kill=True, argv=["cat", "-n"])
>>> another.refresh()
>>> another.pane_dead
'0'
```

Floating-pane creation accepts `argv` on versions that already support
floating panes:

```python
>>> from libtmux.common import has_gte_version
>>> if has_gte_version("3.7"):
...     floating = window.new_pane(argv=["cat", "-n"])
...     other_floating = pane.new_pane(argv=["cat", "-n"])
```

Do not combine `argv` with `window_command`, `window_shell`, or `shell`,
including an explicitly empty shell string. These conflicts raise `ValueError`
before mutation, including when `kill_session`, `kill_existing`, or `kill`
would replace a running program. `argv` also conflicts with `empty=True`.
Omitting `argv` preserves the existing shell-string behavior and native
respawn defaults. Successful submission does not establish program exit.

## Native support

tmux runs two or more program arguments with `execvp` and gives one argument
to the default shell; see the tagged
[3.3a implementation](https://github.com/tmux/tmux/blob/3.3a/spawn.c#L425-L453)
and [3.8 implementation](https://github.com/tmux/tmux/blob/3.8/spawn.c#L546-L574).
The CLI also ends a command at an argument that ends in a semicolon; libtmux
escapes it for the
[3.3a argument parser](https://github.com/tmux/tmux/blob/3.3a/cmd-parse.y#L1077-L1083)
without changing the program's received text. A new pane takes its `PATH`
from the tmux client that asks for it, so a program name resolves against
the calling process's `PATH`.
