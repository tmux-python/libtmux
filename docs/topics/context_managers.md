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

## Single-use `Scoped[T]` guards and plain handles

libtmux separates **referencing** a remote tmux object (plain
{class}`~libtmux.Server`, {class}`~libtmux.Session`, {class}`~libtmux.Window`,
and {class}`~libtmux.Pane` handles returned by
{meth}`~libtmux.Server.get_or_create_session` and
{meth}`~libtmux.Session.get_or_create_window`) from **owning** its teardown
responsibility ({class}`~libtmux.Scoped` guards in {mod}`libtmux.ownership`).

When you want RAII cleanup tied to a lexical scope, acquire a single-use guard
via {meth}`~libtmux.Server.scoped_connect_or_start`,
{meth}`~libtmux.Server.scoped_session`, {meth}`~libtmux.Session.scoped_window`,
or {meth}`~libtmux.Window.scoped_pane`:

- When the guard **creates** the object (`created=True`), `owns_teardown` starts
  `True`. Leaving `with` destroys the object unless you call
  {meth}`~libtmux.Scoped.preserve` (or {meth}`~libtmux.Scoped.preserve_all`)
  after setup succeeds.
- When the guard **reuses** an existing object (`created=False`),
  `owns_teardown` starts `False` so leaving `with` never destroys a
  pre-existing server, session, or window.

```python
>>> server = Server()
>>> guard1 = server.scoped_session('shared-work')
>>> with guard1 as first:
...     print(guard1.created, guard1.owns_teardown)
...     _ = guard1.preserve()
True True
>>> guard2 = server.scoped_session('shared-work')
>>> with guard2 as second:
...     print(guard2.created, guard2.owns_teardown)
False False
>>> server.has_session_strict('shared-work')
True
```

## Adopting pre-existing objects

To accept fenced teardown responsibility for a server, session, window, or pane
that another process created earlier, call `.own()` on the handle (or
{meth}`~libtmux.Scoped.adopt`). That captures an immutable
{class}`~libtmux.ScopedIdentity` receipt (`pid`, `start_time`,
`@libtmux_owner_generation`, and stable sigil ID) and returns a fresh
{class}`~libtmux.Scoped` guard with `adopted=True` and `owns_teardown=True`
without mutating any handle shared elsewhere in your process:

```python
>>> server = Server().connect_or_start()
>>> external = server.get_or_create_session('external-job')
>>> borrowed = server.get_session('external-job')
>>> guard = borrowed.own()
>>> with guard as sess:
...     print(guard.adopted, guard.owns_teardown, borrowed.created)
True True False
>>> server.has_session_strict('external-job')
False
```

If the tmux server on that socket restarts before `guard.close()` runs,
teardown detects the mismatched `(pid, start_time, @libtmux_owner_generation)`
tuple and raises {exc}`~libtmux.exc.StaleTmuxOwner` instead of destroying `$0`
on the replacement server. Dual failures in a `with` body and teardown raise
{exc}`~libtmux.exc.CreationCleanupError` with `owner` retaining the failed
guard for inspection or retry.

### Stateless receipts across processes

Services that span separate requests or processes (such as HTTP or MCP tool
servers) serialize `guard.identity.to_dict()` to JSON and reconstruct the guard
later with {meth}`~libtmux.Scoped.from_identity`:

```python
>>> import json
>>> from libtmux import Scoped, ScopedIdentity
>>> server = Server().connect_or_start()
>>> scope = server.scoped_session('stateless-job', policy='create')
>>> _ = scope.preserve()
>>> payload = json.dumps(scope.identity.to_dict())
>>> restored = ScopedIdentity.from_dict(json.loads(payload))
>>> Scoped.from_identity(server, restored).close()
>>> server.has_session_strict('stateless-job')
False
```

## Trade-offs and behavioral boundaries

Separating {class}`~libtmux.Scoped` from plain handles keeps handles stateless
and shareable across functions without aliasing `kill_on_exit` mutations. Know
the trade-offs that come with an explicit guard type:

- **Explicit guard variable for `preserve()`.**
  `with server.scoped_session(...) as s:` yields the underlying
  {class}`~libtmux.Session`, so committing inside `with` keeps the guard bound
  (`scope = server.scoped_session(...); with scope as s: scope.preserve()`).
- **Strict single-use guards.** Entering a {class}`~libtmux.Scoped` guard twice,
  entering after `preserve()`, or preserving after `close()` raises
  `RuntimeError` immediately. Plain handles remain freely reusable for commands.
- **Multi-guard composition.** Multi-step workspace builders compose several
  guards with {class}`contextlib.ExitStack` and commit them in one call via
  {meth}`~libtmux.Scoped.preserve_all`.
- **Looked-up handles directly in `with`.** Entering `with` directly on an
  unowned looked-up handle from `server.sessions` emits {exc}`FutureWarning`
  during the transition release; wrap `handle.own()` in `with` when teardown is
  intended, or see {ref}`migration`.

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
