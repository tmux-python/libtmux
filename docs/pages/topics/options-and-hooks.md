---
port: py
route: topics/options-and-hooks
title: Options and hooks
description: Read and update tmux options, and register commands for tmux events.
sidebar:
  label: Options and hooks
  group: Topics
  order: 6
tableOfContents: true
---

Use options to change tmux behavior, such as `automatic-rename` or the
status-line format. Use hooks to run commands on events such as
`session-renamed` or `after-split-window`. Choose the scope supported by the
option or hook.

## Reading and writing options

Read, set, or unset an option at its supported scope. Distinguish a local
override from the effective value inherited from a parent scope.

**Read all (this scope):** `pane.show_options()`

**Read effective/inherited:** `pane.show_option(name, include_inherited=True)`

Sessions and windows also have global defaults, read and set with
`global_=True`. Panes have no global layer of their own.

**Set:** `pane.set_option(name, value)`

**Unset:** `pane.unset_option(name)`

### Examples

After a successful write completes, read the option to obtain its updated value.
`automatic-rename` is a window option, so the following examples set, read, and
unset it on the window:

```python
window.set_option("automatic-rename", False)
window.show_option("automatic-rename")
window.unset_option("automatic-rename")
```

## Hooks

**Set:** `pane.set_hook(name, command)`

**Unset:** `pane.unset_hook(name)`

**List:** `pane.show_hook(name)`, `pane.show_hooks()` (all)

**Run now, without the event:** `pane.run_hook(name)`

### Examples

tmux stores hook commands in indexed arrays, such as `after-new-window[0]`.

Include the array index in the hook name.

Set and list a session hook. The next section explains window and pane
scopes:

```python
session.set_hook("session-renamed", "display-message 'renamed'")
session.show_hooks()
```

<a id="window-and-pane-hook-scopes-are-mostly-fiction"></a>

## Supported hook scopes

A tmux hook can be global. Otherwise, the event decides whether it belongs to a
session, a window or a pane:

| Event | Where its hooks live |
| --- | --- |
| `pane-` events, such as `pane-died` | A pane, or a window for all its panes |
| `window-` events, such as `window-renamed`, except the two below | A window |
| `window-linked`, `window-unlinked` and other built-in events, such as `session-renamed` | A session |

[`set-hook`](/tmux/latest/manual/set-hook/) and
[`show-hooks`](/tmux/latest/manual/show-hooks/) accept `-w` or `-p` for every
built-in event, and tmux ignores a flag that does not fit. A session event set
with `-p` is stored in the session, and `show-hooks -p` with that event's name
returns the session's hook. Without a name, `show-hooks -w` and `-p` list one
window's or pane's own hooks. The [hook catalog](/tmux/latest/catalog/hooks/)
lists the events of one tmux release with their scopes.

`set_hook` and `show_hooks` use the hooks of the session, window or pane you
call them on, and global hooks on the server. They do not check the event's
scope. After `pane.set_hook("after-new-window", command)`,
`session.show_hooks()` lists the hook and `pane.show_hooks()` does not, but
`pane.show_hook("after-new-window")` returns it. `server.show_hooks()` lists
global session events. For window and pane events, call
`window.show_hooks(global_=True)`.

Set a hook globally, with `server.set_hook`, when its event ends the pane,
window, session or client it is about, such as `pane-exited`, `after-kill-pane`,
`window-unlinked`, `session-closed` or `client-detached`. tmux can look for the
hook after that object is gone, so a hook on one object can miss its own event
and run for another's. Do the same for `window-layout-changed` before tmux 3.8,
and for `after-swap-window` from tmux 3.8. In a global `pane-exited` hook,
`#{hook_pane}` holds the pane's ID.

A hook for a new object, such as `session-created`, also has to be global,
because that object has no hooks yet. When a server's last session ends, even a
global hook may not run. `pane-died` works on one pane: it runs when
`remain-on-exit` keeps the pane after its program ends.

## tmux version compatibility

The library's
[compatibility notes](https://github.com/tmux-python/libtmux/blob/v0.70.0/docs/topics/options_and_hooks.md#L220-L228)
give tmux 3.3a for everything on this page except the `pane-title-changed`
hook:

| Feature | Minimum tmux |
|---------|-------------|
| All options/hooks features | 3.3a+ |
| `pane-title-changed` hook | 3.5+ |

The library
[lists `pane-title-changed` under tmux 3.5](https://github.com/tmux-python/libtmux/blob/v0.70.0/src/libtmux/hooks.py#L16-L17)
and [skips its test on earlier releases](https://github.com/tmux-python/libtmux/blob/v0.70.0/tests/test_hooks.py#L407-L413).
tmux defines the hook earlier: it is present in both the
[3.3a source](https://github.com/tmux/tmux/blob/0b355ae8114511e1ff6359272b164f1cdf718e80/options-table.c#L1268)
and the
[3.7c source](https://github.com/tmux/tmux/blob/e476c1230b958df0cb12977517d24b3dc931375b/options-table.c#L1700).

Check the library's supported tmux versions before using a version-specific
option or hook.

<details>
<summary>tmux manual and source</summary>

The tmux manual defines [option scopes and inherited reads](https://github.com/tmux/tmux/blob/94796f6b1182507efac8a272fc309a79e22e58a5/tmux.1#L4725).
Unsetting a local value restores inheritance. Hook programs run in tmux when
their event occurs; see the [hook implementation](https://github.com/tmux/tmux/blob/94796f6b1182507efac8a272fc309a79e22e58a5/cmd-set-option.c).

</details>
