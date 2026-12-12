(context_managers)=

# Context managers

When you create tmux objects through libtmux, they normally live until you
explicitly kill them. A context manager hands that cleanup back to Python: you
scope an object to a block, and libtmux kills the underlying tmux object the
moment you leave it — whether you exit cleanly or an exception unwinds the
stack. {class}`~libtmux.Session`, {class}`~libtmux.Window`, and
{class}`~libtmux.Pane` work this way.

{class}`~libtmux.Server` is the exception, and deliberately so: it does not
kill itself on the way out unless you ask it to. A server is shared, and a
handle on one says nothing about who started it.

Most readers never reach for this. If you're building a long-running
application, you typically let objects persist and tear them down yourself. The
context-manager form earns its keep in test fixtures and short-lived scripts,
where you want a tmux object to exist for exactly one block and then vanish.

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

A {class}`~libtmux.Server` is a handle on a socket, not a connection. The same
handle addresses a daemon whether or not your process started it, and a bare
`Server()` addresses the default socket — usually the tmux you have been
working in all day. Scoping one to a block is not grounds to destroy it, so
leaving the block changes nothing:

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

Session, window and pane contexts still destroy their selected object on exit,
including objects retrieved from an existing server. Use those contexts only
when you intend to destroy that object.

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

{meth}`~libtmux.Window.__exit__` kills the window even when
{meth}`~libtmux.Session.new_window` returned an existing window for
`select_existing=True`, so do not wrap a reuse call in `with`.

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

## Reusing existing sessions and windows safely

{meth}`~libtmux.Server.new_session` and {meth}`~libtmux.Session.new_window`
create new objects and set `kill_on_exit=True`. When your script connects to an
existing tmux server and wants a named session or window whether or not it
already exists, reach for {meth}`~libtmux.Server.get_or_create_session` and
{meth}`~libtmux.Session.get_or_create_window`.

Both methods record provenance on {attr}`~libtmux.Session.created` and match
teardown to what happened:

- When the call **creates** the object (`created=True`), `kill_on_exit`
  defaults to `True` so an unhandled exception during setup cleans up the half-
  configured session or window. Call {meth}`~libtmux.Session.preserve` (or
  {meth}`~libtmux.Window.preserve`) once setup succeeds to keep it alive.
- When the call **reuses** an existing object (`created=False`), `kill_on_exit`
  defaults to `False` so leaving `with` never destroys a pre-existing session
  or window.

```python
>>> server = Server()
>>> with server.get_or_create_session('shared-work') as first:
...     print(first.created, first.kill_on_exit)
...     _ = first.preserve()
True True
>>> with server.get_or_create_session('shared-work') as second:
...     print(second.created, second.kill_on_exit)
False False
>>> server.has_session_strict('shared-work')
True
```

{meth}`~libtmux.Server.connect_or_start` applies the same rule at the server
level: it connects to a running daemon (`created=False`, leaving its
`exit-empty` option untouched) or boots a persistent one with `exit-empty off`
(`created=True`, arming `kill_on_exit=True` until
{meth}`~libtmux.Server.preserve` commits it).

## Adopting pre-existing objects

Sometimes a cleanup worker, test harness, or orchestrator needs to take
teardown responsibility for a session, window, pane, or server that another
process created earlier. Calling {meth}`~libtmux.Session.own` (or
{meth}`~libtmux.Window.own`, {meth}`~libtmux.Pane.own`,
{meth}`~libtmux.Server.own`) captures a queue-atomic
{class}`~libtmux.ResourceIdentity` receipt (`pid`, `start_time`,
`@libtmux_owner_generation`, and stable object ID) and sets
`kill_on_exit=True`:

```python
>>> server = Server().connect_or_start().preserve()
>>> external = server.new_session(session_name='external-job').preserve()
>>> borrowed = server.get_session('external-job')
>>> print(borrowed.created, borrowed.kill_on_exit)
False False
>>> with borrowed.own() as adopted:
...     print(adopted.identity is not None, adopted.kill_on_exit)
True True
>>> server.has_session_strict('external-job')
False
```

If the tmux server on that socket restarts before teardown runs, the new daemon
carries a different `(pid, start_time, @libtmux_owner_generation)` tuple.
Teardown refuses to kill `$0` on the replacement server and raises
{exc}`~libtmux.exc.StaleTmuxOwner` instead. When both the `with` body and
teardown raise, libtmux raises {exc}`~libtmux.exc.CreationCleanupError` with
both exceptions attached (`body_error` and `cleanup_error`).

### Stateless receipts across processes

Services that do not keep Python handles in memory across requests (such as
HTTP or MCP tool servers) serialize `identity.to_dict()` to JSON and pass the
reconstructed receipt to {meth}`~libtmux.Server.kill_if_owned`:

```python
>>> import json
>>> from libtmux import ResourceIdentity
>>> server = Server().connect_or_start().preserve()
>>> job = server.new_session(session_name='stateless-job').preserve()
>>> payload = json.dumps(job.identity.to_dict())
>>> restored = ResourceIdentity.from_dict(json.loads(payload))
>>> server.kill_if_owned(restored)
True
>>> server.kill_if_owned(restored)
False
```

## Trade-offs and behavioral boundaries

Putting ownership state directly on {class}`~libtmux.Server`,
{class}`~libtmux.Session`, {class}`~libtmux.Window`, and {class}`~libtmux.Pane`
keeps single-resource code compact — there is no wrapper type to unwrap before
calling `.send_keys()` or `.new_window()`. Know the three costs that come with
handle-owned state:

- **Single-use after destruction.** Once a `with` block destroys an owned
  handle, re-entering `with` on that same Python instance raises
  `RuntimeError`. Fetch or create a fresh handle instead.
- **Shared references.** Mutating `kill_on_exit`, calling `.preserve()`, or
  calling `.own()` mutates that handle instance; two callers sharing the same
  Python reference share its `kill_on_exit` flag.
- **Multi-resource rollback.** Building a multi-window workspace where step 3
  should roll back steps 1 and 2 uses {class}`contextlib.ExitStack` to enter
  each created handle and `.preserve()` all of them before exiting the stack.
- **Looked-up handles without explicit intent.** Entering `with` on a handle
  from `server.sessions` or `Session.from_session_id` (where `created=False`
  and `kill_on_exit is None`) emits {exc}`FutureWarning` during the transition
  release before changing default exit behavior to preserve borrowed objects;
  see {ref}`migration`.

## Benefits

Reaching for a context manager buys you a few things. Sessions, windows and
panes clean themselves up the moment you leave the block, so you never manually
call {meth}`~libtmux.Session.kill`, {meth}`~libtmux.Window.kill`, or
{meth}`~libtmux.Pane.kill` and the code stays uncluttered. Because cleanup runs
on the way out of the block, it fires even when an exception unwinds the stack —
so you don't leak a stray session or pane on the error path. And when you nest
contexts, the objects tear down in hierarchical order, which keeps tmux's own
bookkeeping consistent. A server is the exception: call
{meth}`~libtmux.Server.kill` yourself, or ask for it with `kill_on_exit`.

## When to use

Use context managers when you're writing test fixtures, running short-lived
sessions, or managing several tmux servers that each need to disappear cleanly.
They also pay off in any script that might raise partway through, or when you're
spinning up an isolated environment that has to be cleaned up afterward.

[target]: http://man.openbsd.org/OpenBSD-5.9/man1/tmux.1#COMMANDS
