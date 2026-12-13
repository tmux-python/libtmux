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

## Compensating `TmuxTransaction` scopes and plain handles

Multi-step workspace builders and orchestrators rarely create one isolated
object: they boot or connect to a server, reuse or create a session, add
windows, split panes, and register metadata in a database. Wrapping each step in
its own nested `with` block forces per-handle `preserve()` calls and cannot
coalesce child teardowns when their parent session is already rolling back.

{meth}`~libtmux.Server.transaction` opens a {class}`~libtmux.TmuxTransaction`
modeled on {class}`contextlib.ExitStack` and database `BEGIN` / `commit` /
`rollback`:

- Every resource **newly created** through `tx` (`tx.connect_or_start()`,
  `tx.get_or_create_session()`, `tx.get_or_create_window()`, `tx.new_window()`,
  `tx.split()`) pushes an immutable {class}`~libtmux.ResourceReceipt` onto the
  transaction's rollback stack.
- Every **reused** or looked-up resource (`created=False`) returns a plain
  handle and is never pushed onto the rollback stack.
- Leaving `with server.transaction() as tx:` without calling
  {meth}`~libtmux.TmuxTransaction.commit` unwinds all uncommitted creations in
  parent-pruned LIFO order, while a single `tx.commit()` keeps everything
  alive.

```python
>>> server = Server().connect_or_start()
>>> with server.transaction() as tx:
...     sess = tx.get_or_create_session('shared-work')
...     win = tx.get_or_create_window(sess, 'editor')
...     _ = tx.split(win)
...     tx.commit()
>>> server.has_session_strict('shared-work')
True
>>> try:
...     with server.transaction() as tx2:
...         reused = tx2.get_or_create_session('shared-work')
...         extra = tx2.get_or_create_window(reused, 'temp-worker')
...         raise RuntimeError('setup failed')
... except RuntimeError:
...     pass
>>> [w.window_name for w in sess.windows if w.window_name == 'temp-worker']
[]
>>> server.has_session_strict('shared-work')
True
```

When you only want an idempotent lookup without transactional rollback, call
{meth}`~libtmux.Server.get_or_create_session` and
{meth}`~libtmux.Session.get_or_create_window` directly on the server or session.

## Adopting pre-existing objects

To take fenced teardown responsibility for a server, session, window, or pane
that another process created earlier, capture a
{class}`~libtmux.ResourceReceipt` with {meth}`~libtmux.Server.adopt` and
destroy it with {meth}`~libtmux.Server.reap` — or push it onto a transaction
via {meth}`~libtmux.TmuxTransaction.adopt`:

```python
>>> server = Server().connect_or_start()
>>> external = server.new_session(session_name='external-job')
>>> receipt = server.adopt(external)
>>> server.reap(receipt)
True
>>> server.has_session_strict('external-job')
False
```

Each receipt pins `(socket_path, server_pid, server_start_time,
@libtmux_owner_generation, kind, object_id)`. If the tmux server restarts before
{meth}`~libtmux.Server.reap` or {meth}`~libtmux.TmuxTransaction.rollback` runs,
tmux's queue-atomic `if-shell -F` check refuses destruction and raises
{exc}`~libtmux.exc.StaleTmuxOwner`. When rollback encounters errors across
multiple siblings, it finishes unwinding every remaining root before raising
{exc}`~libtmux.exc.TransactionRollbackError` with `rollback_errors` and
remaining uncommitted `receipts` attached.

### Stateless receipts across processes

Services spanning separate requests or processes (such as HTTP or MCP tool
servers) serialize `receipt.to_dict()` to JSON and pass the reconstructed
receipt to {meth}`~libtmux.Server.reap`:

```python
>>> import json
>>> from libtmux import ResourceReceipt
>>> server = Server().connect_or_start()
>>> with server.transaction() as tx:
...     _ = tx.new_session(session_name='stateless-job')
...     tx.commit()
>>> payload = json.dumps(tx.owned[0].to_dict())
>>> server.reap(ResourceReceipt.from_dict(json.loads(payload)))
True
>>> server.has_session_strict('stateless-job')
False
```

## Trade-offs and behavioral boundaries

Putting multi-resource rollback in {class}`~libtmux.TmuxTransaction` while
keeping {class}`~libtmux.Session`, {class}`~libtmux.Window`, and
{class}`~libtmux.Pane` plain handles optimizes multi-step orchestration. Know
the trade-offs that come with a transaction ledger:

- **Routing mutations through `tx`.** Only operations invoked on `tx` (or
  registered via `tx.adopt()`) join the rollback stack; calling
  `sess.new_window()` directly bypasses `tx` unless adopted.
- **Explicit `tx.commit()` by default.** Like SQLAlchemy's `Session` or
  {class}`contextlib.ExitStack`, `commit_on_exit` defaults to `False` so an
  early `return` before setup finishes rolls back cleanly; pass
  `server.transaction(commit_on_exit=True)` when normal block exit should
  commit automatically.
- **Parent-pruned unwind.** When a newly created session and several child
  windows and panes all roll back together, `TmuxTransaction` kills the owning
  session in one tmux command rather than issuing redundant `kill-pane` and
  `kill-window` commands first.
- **Looked-up handles directly in `with`.** Entering `with` directly on an
  unowned looked-up handle emits {exc}`FutureWarning` during the transition
  release; use `server.reap(handle)` or `tx.adopt(handle)` when destroying a
  pre-existing object, and see {ref}`migration`.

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
