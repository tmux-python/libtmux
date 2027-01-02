(context_managers)=

# Context managers

A `with` block cleans up a {class}`~libtmux.Session`,
{class}`~libtmux.Window` or {class}`~libtmux.Pane` created by that handle.
The original creation handle closes its object on exit, including when the
block raises. Looking up the same object or reusing a window returns a
borrowed handle. The default leaves a borrowed object running.

A {class}`~libtmux.Server` keeps its daemon running unless you pass
`kill_on_exit=True`. See {ref}`migration` for the change in 0.72.

Open two terminals:

Terminal one: start tmux in a separate terminal:

```console
$ tmux
```

Terminal two, `python` or `ptpython` if you have it:

```console
$ python
```

Import `libtmux`:

```python
>>> import libtmux
```

## Server context manager

A {class}`~libtmux.Server` is a handle on a socket. Use
{meth}`~libtmux.Server.from_env` to address the enclosing pane's server or
`Server(socket_name="default")` to choose the default server. Leaving the
block keeps the server running.

```python
>>> already_running = Server()
>>> session = already_running.new_session(session_name='important-work')
>>> with Server(socket_name=already_running.socket_name) as scoped:
...     print(scoped.is_alive())
True
>>> print([session.session_name for session in already_running.sessions])
['important-work']
```

Here `Server` is this repository's isolated {fixture}`TestServer` factory;
each call gets a unique socket and registered cleanup. In application code,
use `libtmux.Server(socket_path=..., kill_on_exit=True)` with a socket inside
a `tempfile.TemporaryDirectory`. Nest the server context inside the directory
context so the server stops before its socket is removed.

When you intend to destroy the server and all its sessions, set
{attr}`~libtmux.Server.kill_on_exit`:

```python
>>> with Server(socket_name='libtmux_doctest_ctx', kill_on_exit=True) as disposable:
...     _ = disposable.new_session()
>>> print(disposable.is_alive())
False
```

The default also preserves a server started during the block, including one
started by another client, and an exception from the block propagates without
destroying the server. Constructing a handle does not establish ownership.

Session, window and pane handles record whether your call created the tmux
object ({attr}`~libtmux.Session.created`, {attr}`~libtmux.Window.created`,
{attr}`~libtmux.Pane.created`). Leaving a `with` block kills the object only
when `created` is `True` or `kill_on_exit=True`; looked-up and
`select_existing=True` reused handles stay running unless you opt into
`kill_on_exit=True`.

For handles returned by tmux, cleanup checks the original server PID, start
time and native object ID on the original socket. Refreshing the handle
does not transfer cleanup to another daemon. For a manually constructed
handle, pass `kill_on_exit=True` to check its native ID on entry. For a
session identified by name, the name must match exactly. If the block and
cleanup both fail, the block's exception carries a note about cleanup.

## Session context manager

You create a temporary session that will be killed when you're done:

```python
>>> server = Server()
>>> with server.new_session() as session:
...     print(session in server.sessions)
...     window = session.new_window()
True
>>> print(session in server.sessions)  # Session is killed after exiting context
False
```

## Window context manager

You create a temporary window that will be killed when you're done:

```python
>>> server = Server()
>>> session = server.new_session()
>>> with session.new_window() as window:
...     print(window in session.windows)
...     pane = window.split()
True
>>> print(window in session.windows)  # Window is killed after exiting context
False
```

When {meth}`~libtmux.Session.new_window` returns an existing window for
`select_existing=True`, `window.created` is `False`, so leaving `with` leaves
the reused window running unless `kill_on_exit=True`.

## Pane context manager

You create a temporary pane that will be killed when you're done:

```python
>>> server = Server()
>>> session = server.new_session()
>>> window = session.new_window()
>>> with window.split() as pane:
...     print(pane in window.panes)
...     pane.send_keys('echo "Hello"')
True
>>> print(pane in window.panes)  # Pane is killed after exiting context
False
```

## Nested context managers

For an isolated setup, pass `kill_on_exit=True` on the outer server to build a
whole tmux hierarchy at once and tear every layer down on exit:

```python
>>> with Server(socket_name='libtmux_doctest_nested', kill_on_exit=True) as disposable:
...     with disposable.new_session() as nested_session:
...         with nested_session.new_window() as nested_window:
...             with nested_window.split() as nested_pane:
...                 nested_pane.send_keys('echo "Hello"')
>>> disposable.is_alive()
False
```

This tears down each layer in reverse order (pane → window → session → server):

1. The pane is killed when exiting its context
2. The window is killed when exiting its context
3. The session is killed when exiting its context
4. The server is killed when exiting its context because `kill_on_exit=True` (without it, the server context sends no kill command)

When `kill_on_exit` is left `False`, tmux may still exit after its last session
ends according to its [`exit-empty` option](https://man.openbsd.org/tmux.1#exit-empty).

## Cleanup order

When you nest creation handles, Python closes the innermost context first,
even if the block raises. A new pane closes before its window, then the
window closes before its session. Use `kill_on_exit=False` to keep work
running after the block. Use `kill_on_exit=True` on a server only when
every session on that socket can be discarded.

## When to use

Use context managers when you're writing test fixtures, running short-lived
sessions, or managing several tmux servers that each need to disappear cleanly.
They also pay off in any script that might raise partway through, or when you're
spinning up an isolated environment that has to be cleaned up afterward.

[target]: http://man.openbsd.org/OpenBSD-5.9/man1/tmux.1#COMMANDS
