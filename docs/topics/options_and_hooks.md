(options-and-hooks)=

# Options and hooks

You shape how tmux sessions, windows, and panes behave by setting *options* —
values like `automatic-rename` or the status-bar format — and by registering
*hooks*, commands that tmux runs when an event fires, such as `session-renamed`
or `after-split-window`. libtmux gives you one consistent Python API to read,
set, and remove both, and it works the same way on every object in the
hierarchy: {class}`~libtmux.Server`, {class}`~libtmux.Session`,
{class}`~libtmux.Window`, and {class}`~libtmux.Pane`.

Most scripts run happily on tmux's defaults and never open this page — reaching
for options and hooks is entirely optional. Read on only when you need to tweak
how a session behaves or react to something that happens inside it.

## Options

Options are the knobs that control tmux's behavior and appearance, from whether
a window renames itself to how the status line looks. Whatever object you hold,
you read and change its options through the same four methods on
{class}`~libtmux.options.OptionsMixin`.

### Getting options

Use {meth}`~libtmux.options.OptionsMixin.show_options` to get all options:

```python
>>> session.show_options()  # doctest: +ELLIPSIS
{...}
```

Use {meth}`~libtmux.options.OptionsMixin.show_option` to get a single option:

```python
>>> server.show_option('buffer-limit')
50
```

### Setting options

Use {meth}`~libtmux.options.OptionsMixin.set_option` to set an option. The call
returns the object you set it on, so the change is live the moment it returns —
no {meth}`~libtmux.Window.refresh` needed:

```python
>>> window.set_option('automatic-rename', False)  # doctest: +ELLIPSIS
Window(@... ...)

>>> window.show_option('automatic-rename')
False
```

### Unsetting options

Once you've overridden an option, you put it back the way tmux shipped it. Use
{meth}`~libtmux.options.OptionsMixin.unset_option` to revert an option to its
default:

```python
>>> window.unset_option('automatic-rename')  # doctest: +ELLIPSIS
Window(@... ...)
```

### Option scopes

By default a call reads or writes the option for the object you're holding — a
window's `set_option` touches that window. But tmux options live at distinct
scopes (server, session, window, pane), and sometimes you want to reach a
different level than the object in hand. Pass the `scope` parameter, drawn from
{class}`~libtmux.constants.OptionScope`, to say which one:

```python
>>> from libtmux.constants import OptionScope

>>> # Get window-scoped options from a session
>>> session.show_options(scope=OptionScope.Window)  # doctest: +ELLIPSIS
{...}
```

### Global options

Sessions and windows have global defaults. Use `global_=True` to read or set
those defaults. Server options are already shared by the server; panes have
no separate global layer.

```python
>>> server.show_option('buffer-limit', global_=True)
50
```

### User options

Names beginning with `@` are user options. Both
{meth}`~libtmux.options.OptionsMixin.show_option` and
{meth}`~libtmux.options.OptionsMixin.show_options` return their values as
strings, including `"123"`, `"on"`, `"off"`, and `""`:

```python
>>> _ = session.set_option('@count', '123')
>>> session.show_option('@count')
'123'
>>> session.show_options()['@count']
'123'
```

This applies to server, session, window, and pane user options, including
global session and window defaults. To read a global `@` default through a
child session, window, or pane, pass `include_inherited=True` to
{meth}`~libtmux.options.OptionsMixin.show_option` by name (tmux omits
inherited `@` options from bulk `show-options -A`). Built-in options keep
their existing conversions: `buffer-limit` returns an integer and
`automatic-rename` returns a boolean.

(listing-templates)=

### Choosing the fields of a listing

The dict from {meth}`~libtmux.options.OptionsMixin.show_options` suits most
scripts. For the rarer case where you want only some fields, or one the
default line lacks, pass `format_string` on tmux 3.8 and later. tmux expands
the template once for each option and you get its lines back as printed, one
for each item of an array option:

```python
>>> from libtmux.common import has_gte_version
>>> if has_gte_version("3.8"):
...     _ = session.set_option("@owner", "ci")
...     lines = session.show_options(format_string="#{option_name}=#{option_value}")
...     assert "@owner=ci" in lines
```

{meth}`~libtmux.hooks.HooksMixin.show_hooks` takes the same argument. An
older tmux raises {exc}`~libtmux.exc.VersionTooLow` instead of listing.

## Hooks

Hooks let you attach tmux commands to events, so something runs automatically
whenever, say, a session is renamed or a window is split. You manage them
through {class}`~libtmux.hooks.HooksMixin`, which mirrors the options API: set,
show, and unset, on any object.

### Setting and getting hooks

Use {meth}`~libtmux.hooks.HooksMixin.set_hook` to set a hook and
{meth}`~libtmux.hooks.HooksMixin.show_hook` to read it back. The hook is
registered with tmux the instant `set_hook` returns — there's no refresh step
before it starts firing:

```python
>>> session.set_hook('session-renamed', 'display-message "Session renamed"')  # doctest: +ELLIPSIS
Session(...)

>>> session.show_hook('session-renamed')  # doctest: +ELLIPSIS
{0: 'display-message "Session renamed"'}

>>> session.show_hooks()  # doctest: +ELLIPSIS
{...}
```

A single hook reads back as a dict keyed by index rather than a bare string,
because tmux stores hooks as arrays (more on that under indexed hooks,
below). {meth}`show_hook() <libtmux.hooks.HooksMixin.show_hook>` returns a
{class}`~libtmux._internal.sparse_array.SparseArray`, a dict-like type whose
keys are those array indices.

### Removing hooks

Use {meth}`~libtmux.hooks.HooksMixin.unset_hook` to remove a hook:

```python
>>> session.unset_hook('session-renamed')  # doctest: +ELLIPSIS
Session(...)
```

### Indexed hooks

A single event can fire more than one command. tmux models this by indexing
each hook (`session-renamed[0]`, `session-renamed[1]`, …), so you register
several commands against the same event and they all run:

```python
>>> session.set_hook('after-split-window[0]', 'display-message "Split 0"')  # doctest: +ELLIPSIS
Session(...)

>>> session.set_hook('after-split-window[1]', 'display-message "Split 1"')  # doctest: +ELLIPSIS
Session(...)

>>> hooks = session.show_hook('after-split-window')
>>> sorted(hooks.keys())
[0, 1]
```

This is why a hook comes back as a dict-like object: the index *is* part of the
data, and those indices can be sparse. If you set index 0 and index 5 but
nothing in between, tmux keeps the gap, and so does the
{class}`~libtmux._internal.sparse_array.SparseArray` you get back — its keys
stay exactly the indices tmux holds (0 and 5, with no 1–4), rather than
collapsing into a contiguous list.

### Bulk hook operations

When you're setting several indices at once, you don't have to call
{meth}`~libtmux.hooks.HooksMixin.set_hook` per index. Use
{meth}`~libtmux.hooks.HooksMixin.set_hooks` to set multiple indexed hooks in one
call, passing the index-to-command mapping directly:

```python
>>> session.set_hooks('window-linked', {
...     0: 'display-message "Window linked 0"',
...     1: 'display-message "Window linked 1"',
... })  # doctest: +ELLIPSIS
Session(...)

>>> # Clean up
>>> session.unset_hook('after-split-window[0]')  # doctest: +ELLIPSIS
Session(...)
>>> session.unset_hook('after-split-window[1]')  # doctest: +ELLIPSIS
Session(...)
>>> session.unset_hook('window-linked[0]')  # doctest: +ELLIPSIS
Session(...)
>>> session.unset_hook('window-linked[1]')  # doctest: +ELLIPSIS
Session(...)
```

### Hooks added in tmux 3.8

Events such as `pane-created`, `pane-resized`, and `window-zoomed` use the
same indexed values:

```python
>>> from libtmux.common import has_gte_version
>>> if has_gte_version("3.8"):
...     _ = session.set_hook("pane-created[7]", "display-message created")
...     assert session.show_hook("pane-created[7]") == "display-message created"
```

tmux 3.8 removes `after-queue`; setting it raises
{exc}`~libtmux.exc.InvalidOption`. Earlier versions retain that hook.

(format-monitors)=

### Reacting when a value changes

A hook runs when tmux does something. A *format monitor* runs one when a
value changes: you name a format, such as `#{pane_in_mode}` or
`#{window_zoomed_flag}`, and tmux watches it for you. No Python process has
to stay alive and poll. Monitors need tmux 3.8.

{meth}`~libtmux.hooks.HooksMixin.set_format_monitor` takes a name beginning
with `@`, the format, and the tmux command to run. A monitor set on a pane
watches that pane, one set on a window watches that window, and one set on a
session watches the session:

```python
>>> from libtmux.common import has_gte_version
>>> if has_gte_version("3.8"):
...     _ = pane.set_format_monitor(
...         "@in-mode",
...         "#{pane_in_mode}",
...         "display-message 'copy mode: #{hook_value}'",
...     )
...     monitor = pane.show_format_monitors()[0]
...     assert (monitor.name, monitor.what) == ("@in-mode", pane.pane_id)
...     assert monitor.fire_count == 0
```

This is sampling, not an event. tmux reads the format once a second and
compares it with the previous reading, so a report can trail the change by up
to a second, and a value that changes and changes back between two readings
is never seen. The first reading only records the value.

A few arguments cover the rarer cases:

- `when_true=True` reports a change only when the new value is true, meaning
  neither empty nor `0`. The monitor above would then run when the pane
  enters copy mode and stay quiet when it leaves.
- `what="%*"` on a session watches every pane in it, and `what="@*"` every
  window. A pane or window ID picks one.
- Leave the command out to get the event alone. Each report also fires an
  event of the monitor's name, which
  {meth}`Server.wait_for_event() <libtmux.Server.wait_for_event>` can wait for
  (see {ref}`event-waits`).

{meth}`~libtmux.hooks.HooksMixin.show_format_monitors` lists the monitors of
one scope with how often each has reported.
{meth}`~libtmux.hooks.HooksMixin.unset_format_monitor` stops the sampling and
keeps the command, and {meth}`~libtmux.hooks.HooksMixin.unset_hook` removes
both:

```python
>>> from libtmux.common import has_gte_version
>>> if has_gte_version("3.8"):
...     _ = window.set_format_monitor("@zoomed", "#{window_zoomed_flag}")
...     _ = window.unset_hook("@zoomed")
...     assert window.show_format_monitors() == []
```

(user-events)=

### Firing an event of your own

{meth}`~libtmux.hooks.HooksMixin.fire_event` fires an event you name, at
once. tmux runs the hook of that name and wakes every
{ref}`wait for it <event-waits>`. The name begins with `@`, and the event
carries the pane, window and session it was fired on. This needs tmux 3.8:

```python
>>> from libtmux.common import has_gte_version
>>> if has_gte_version("3.8"):
...     _ = session.set_hook("@deployed", "set-option @last-deploy done")
...     _ = pane.fire_event("@deployed")
...     assert session.show_option("@last-deploy") == "done"
```

Firing on a pane, window or session that no longer exists raises
{exc}`~libtmux.exc.TmuxObjectDoesNotExist`, and nothing fires. A
{class}`~libtmux.Server` names no object, so an event fired on one goes to
the session tmux treats as current.

## tmux version compatibility

Options and hooks need a reasonably recent tmux, and a few specific hooks
arrived later still. The floor for everything on this page is tmux 3.3a:

| Feature | Minimum tmux |
|---------|-------------|
| All options/hooks features | 3.3a+ |
| `pane-title-changed` hook | 3.5+ |
| Listing templates (`format_string`) | 3.8+ |
| Format monitors and user events | 3.8+ |

:::{seealso}
- {ref}`api` for the full API reference
- {class}`~libtmux.options.OptionsMixin` for options methods
- {class}`~libtmux.hooks.HooksMixin` for hooks methods
- {class}`~libtmux._internal.sparse_array.SparseArray` for sparse array handling
:::
