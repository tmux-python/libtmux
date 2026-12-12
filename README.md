<div align="center">
  <h1>⚙️ libtmux</h1>
  <p><strong>Drive tmux from Python: typed, object-oriented control over servers, sessions, windows, and panes.</strong></p>
  <p>
    <a href="https://libtmux.git-pull.com/">
      <picture>
        <source srcset="assets/logo.svg" type="image/svg+xml">
        <img src="https://raw.githubusercontent.com/tmux-python/libtmux/master/assets/logo.png" alt="libtmux logo" width="128" height="128">
      </picture>
    </a>
  </p>
  <p>
    <a href="https://github.com/tmux-python/libtmux/actions/workflows/tests.yml"><img src="https://github.com/tmux-python/libtmux/actions/workflows/tests.yml/badge.svg" alt="tests"></a>
    <a href="https://pypi.org/project/libtmux/"><img src="https://img.shields.io/pypi/v/libtmux?label=libtmux" alt="libtmux"></a>
    <a href="https://libtmux.org/en/py/"><img src="https://img.shields.io/badge/docs-libtmux.org-0b7285" alt="libtmux.org"></a>
    <a href="https://github.com/tmux-python/libtmux/blob/master/LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue" alt="License"></a>
  </p>
</div>

## 🐍 What is libtmux?

libtmux is a typed Python API over [tmux], the terminal multiplexer. Stop shelling out and parsing `tmux ls`. Instead, interact with real Python objects: `Server`, `Session`, `Window`, and `Pane`. The same API powers [tmuxp], so it stays battle-tested in real-world workflows.

### ✨ Features

- Typed, object-oriented control of tmux state
- Query and [traverse](https://libtmux.git-pull.com/topics/traversal/) live sessions, windows, and panes
- [Locate yourself](https://libtmux.git-pull.com/topics/self_location/) from inside a pane with `from_env()`
- Raw escape hatch via `.cmd(...)` on any object
- Works with multiple tmux sockets and servers
- [Context managers](https://libtmux.git-pull.com/topics/context_managers/) for automatic cleanup
- [pytest plugin](https://libtmux.git-pull.com/api/pytest-plugin/) for isolated tmux fixtures
- Proven in production via tmuxp and other tooling

## Requirements & support

- tmux: >= 3.3a
- Python: >= 3.11, < 4.0 (CPython and PyPy)

Maintenance-only backports (no new fixes):

- Python 2.x: [`v0.8.x`](https://github.com/tmux-python/libtmux/tree/v0.8.x)
- tmux 1.8-3.1c: [`v0.48.x`](https://github.com/tmux-python/libtmux/tree/v0.48.x)

## 📦 Installation

Install libtmux into the Python environment that will import it:

```console
$ python -m pip install libtmux
```

With uv in a project:

```console
$ uv add libtmux
```

For an ad hoc Python REPL:

```console
$ uv run \
    --with libtmux \
    python
```

From the main branch (bleeding edge):

```console
$ python -m pip install 'git+https://github.com/tmux-python/libtmux.git'
```

Tip: libtmux is pre-1.0, and a minor release can change the API. Pin the
minor series your project tests against. Print the installed version:

```console
$ python -c 'import libtmux; print(libtmux.__version__)'
```

Then pin its series, writing `0.N` for that version's first two numbers:

requirements.txt:

```ini
libtmux==0.N.*
```

pyproject.toml:

```toml
[project]
dependencies = ["libtmux==0.N.*"]
```

## 🚀 Quickstart

Create or reuse a session and window at your configured tmux endpoint. The same
program works whether tmux is already running or this is your first session.
Save it as `workspace.py`, or run
[`examples/workspace.py`](examples/workspace.py):

```python
"""Create or reuse a session and window at the ordinary configured endpoint."""

from __future__ import annotations

import libtmux

server = libtmux.Server().ensure_running()
session = server.find_or_create_session("libtmux-example").value
window = session.find_or_create_window("work").value
pane = window.panes[0]
print(session.session_name, window.window_name, pane.pane_id, flush=True)
```

`ensure_running()` returns the same `Server` handle. It starts the daemon when
needed without adding a bootstrap session and preserves an existing daemon's
sessions and configuration.
The program leaves `libtmux-example` and its `work` window available. Repeating
it reuses those names. A find-or-create result's `.value` gives you the ordinary
session or window; entering the result as a context manager instead requests
cleanup of an object it creates.

`Server()` captures its endpoint at construction: explicit `socket_path` or
`socket_name`, then `LIBTMUX_SOCKET_PATH`, `LIBTMUX_SOCKET_NAME`, `TMUX`, or the
default socket. For named/default sockets, `TMUX_TMPDIR` selects the root.
Empty selector variables count as absent. Later environment changes do not
redirect an existing handle. The [external harness](tests/test_example_harness.py)
runs this file unchanged with both private path and name defaults, starting
with an absent or an existing daemon. The harness owns test cleanup.

### Clean up a session at scope exit

Use a session context when you want to remove a session after your work finishes.
Save this program as `session_scope.py`, or run
[`examples/session_scope.py`](examples/session_scope.py):

```python
"""Create and clean up a session at the ordinary configured endpoint."""

from __future__ import annotations

import uuid

import libtmux

server = libtmux.Server()
with server.new_session(session_name=f"libtmux-example-{uuid.uuid4().hex}") as session:
    print(session.session_id, flush=True)
```

The harness also runs this cleanup demonstration unchanged with both endpoint
defaults, including a body failure that must still remove the session.

### Run an isolated server on a temporary socket

Create a server on a temporary socket. The context managers stop the server
and remove the temporary directory when the block exits:

```python
>>> import tempfile
>>> import libtmux
>>> with tempfile.TemporaryDirectory() as directory:
...     with libtmux.Server(socket_path=f"{directory}/tmux.sock", kill_on_exit=True) as server:
...         session = server.new_session(session_name="demo")
...         window = session.active_window
...         pane = window.active_pane
...         pane.send_keys("echo hello")
...         print(session.session_name)
demo
```

The shorter reference examples below use `server`, `session`, `window`,
`pane`, and imported classes supplied by this repository's doctest setup.
In your own code, create those objects as above or select them from an
existing server. `monkeypatch` in the environment example is a pytest fixture.

### Open a tmux session

First, start a tmux session to connect to:

```console
$ tmux new-session -s foo -n bar
```

### Pilot your tmux session via Python

Use [ptpython], [ipython], etc. for a nice REPL with autocompletions:

```console
$ pip install --user ptpython
```

```console
$ ptpython
```

Connect to a live tmux session:

```python
>>> import libtmux
>>> svr = libtmux.Server()
>>> svr
Server(socket_path=.../default)
```

**Tip:** You can also use [tmuxp]'s [`tmuxp shell`] to drop straight into your
current tmux server / session / window / pane.

[ptpython]: https://github.com/prompt-toolkit/ptpython
[ipython]: https://ipython.org/
[`tmuxp shell`]: https://tmuxp.git-pull.com/cli/shell/

### Run any tmux command

Every object has a `.cmd()` escape hatch that honors socket name and path:

```python
>>> server = Server(socket_name='libtmux_doctest')
>>> server.cmd('display-message', 'hello world')
<libtmux...>
```

Create a new session:

```python
>>> server.cmd('new-session', '-d', '-P', '-F#{session_id}').stdout[0]
'$...'
```

### List and filter sessions

[**Learn more about Filtering**](https://libtmux.git-pull.com/topics/filtering/)

```python
>>> server.sessions
[Session($... ...), ...]
```

Filter by attribute:

```python
>>> server.sessions.filter(history_limit='2000')
[Session($... ...), ...]
```

Direct lookup:

```python
>>> server.sessions.get(session_id=session.session_id)
Session($... ...)
```

### Control sessions and windows

[**Learn more about Workspace Setup**](https://libtmux.git-pull.com/topics/workspace_setup/)

```python
>>> session.rename_session('my-session')
Session($... my-session)
```

Create new window in the background (don't switch to it):

```python
>>> bg_window = session.new_window(attach=False, window_name="bg-work")
>>> bg_window
Window(@... ...:bg-work, Session($... ...))

>>> session.windows.filter(window_name__startswith="bg")
[Window(@... ...:bg-work, Session($... ...))]

>>> session.windows.get(window_name__startswith="bg")
Window(@... ...:bg-work, Session($... ...))

>>> bg_window.kill()
```

### Split windows and send keys

[**Learn more about Pane Interaction**](https://libtmux.git-pull.com/topics/pane_interaction/)

```python
>>> pane = window.split(attach=False)
>>> pane
Pane(%... Window(@... ...:..., Session($... ...)))
```

Type inside the pane (send keystrokes):

```python
>>> pane.send_keys('echo hello')
>>> pane.send_keys('echo hey', enter=False)
>>> pane.enter()
Pane(%... ...)
```

### Capture pane output

```python
>>> pane.clear()
Pane(%... ...)
>>> pane.send_keys("echo 'hello world'", enter=True)
>>> pane.cmd('capture-pane', '-p').stdout  # doctest: +SKIP
["$ echo 'hello world'", 'hello world', '$']
```

### Traverse the hierarchy

[**Learn more about Traversal**](https://libtmux.git-pull.com/topics/traversal/)

Navigate from pane up to window to session:

```python
>>> pane.window
Window(@... ...:..., Session($... ...))
>>> pane.window.session
Session($... ...)
```

### Know where you're running

[**Learn more about Locating yourself**](https://libtmux.git-pull.com/topics/self_location/)

Code *running inside* a pane — a script in a split, a tmux hook, an agent — can ask where it is. tmux writes `TMUX` and `TMUX_PANE` into every pane it spawns, and `Server`, `Session`, `Window`, and `Pane` each read them back:

```python
>>> socket_path = server.cmd(
...     "display-message", "-p", "-t", session.session_id, "#{socket_path}"
... ).stdout[0]
>>> monkeypatch.setenv("TMUX", f"{socket_path},1,{session.session_id}")
>>> monkeypatch.setenv("TMUX_PANE", pane.pane_id)

>>> Pane.from_env()
Pane(%... ...)
>>> Session.from_env().session_name == session.session_name
True
```

In a real pane tmux has already set those two variables, so `from_env()` takes no arguments and there is nothing to arrange — this README is not running in a pane, so the example sets them first. Outside tmux there is no pane to return, and `from_env()` raises `NotInsideTmux`.

## Core concepts

| libtmux object | tmux concept                | Notes                          |
|----------------|-----------------------------|--------------------------------|
| [`Server`](https://libtmux.git-pull.com/api/libtmux.server/) | tmux server / socket | Entry point; owns sessions |
| [`Session`](https://libtmux.git-pull.com/api/libtmux.session/) | tmux session (`$0`, `$1`,...) | Owns windows |
| [`Window`](https://libtmux.git-pull.com/api/libtmux.window/) | tmux window (`@1`, `@2`,...) | Owns panes |
| [`Pane`](https://libtmux.git-pull.com/api/libtmux.pane/) | tmux pane (`%1`, `%2`,...) | Where commands run |

Also available: [`Options`](https://libtmux.git-pull.com/api/libtmux.options/) and [`Hooks`](https://libtmux.git-pull.com/api/libtmux.hooks/) abstractions for tmux configuration.

Collections are live and queryable:

```python
server = libtmux.Server()
session = server.sessions.get(session_name="demo")
api_windows = session.windows.filter(window_name__startswith="api")
pane = session.active_window.active_pane
pane.send_keys("echo 'hello from libtmux'", enter=True)
```

## tmux vs libtmux vs tmuxp

| Tool    | Layer                      | Typical use case                                   |
|---------|----------------------------|----------------------------------------------------|
| tmux    | CLI / terminal multiplexer | Everyday terminal usage, manual control            |
| libtmux | Python API over tmux       | Programmatic control, automation, testing          |
| tmuxp   | App on top of libtmux      | Declarative tmux workspaces from YAML / TOML       |

## Testing & fixtures

[**Learn more about the pytest plugin**](https://libtmux.git-pull.com/api/pytest-plugin/)

Writing a tool that interacts with tmux? Use our fixtures to keep your tests clean and isolated.

```python
def test_my_tmux_tool(session):
    # session is a real tmux session in an isolated server
    window = session.new_window(window_name="test")
    pane = window.active_pane
    pane.send_keys("echo 'hello from test'", enter=True)

    assert window.window_name == "test"
    # Fixtures handle cleanup automatically
```

- Fresh `server` and `session` fixtures per test, each on an isolated
  tmux socket; derive windows and panes from `session`
- Temporary HOME and tmux config fixtures keep indices stable
- `TestServer` helper spins up multiple isolated tmux servers

## When you might not need libtmux

- Layouts are static and live entirely in tmux config files
- You do not need to introspect or control running tmux from other tools
- Python is unavailable where tmux is running

## Project links

**Topics:**
[Traversal](https://libtmux.git-pull.com/topics/traversal/) ·
[Filtering](https://libtmux.git-pull.com/topics/filtering/) ·
[Pane Interaction](https://libtmux.git-pull.com/topics/pane_interaction/) ·
[Workspace Setup](https://libtmux.git-pull.com/topics/workspace_setup/) ·
[Automation Patterns](https://libtmux.git-pull.com/topics/automation_patterns/) ·
[Context Managers](https://libtmux.git-pull.com/topics/context_managers/) ·
[Options & Hooks](https://libtmux.git-pull.com/topics/options_and_hooks/)

**Reference:**
[Docs][docs] ·
[API][api] ·
[pytest plugin](https://libtmux.git-pull.com/api/pytest-plugin/) ·
[Architecture][architecture] ·
[Changelog][history] ·
[Migration][migration]

**Project:**
[Issues][issues] ·
[Coverage][coverage] ·
[Releases][releases] ·
[License][license] ·
[Support][support]

**[The Tao of tmux][tao]** — deep-dive book on tmux fundamentals

## AI policy

Use these packages with AI tools as you like. When contributing, check what you
submit and wait for a maintainer's invitation before preparing a pull request.
See the [AI policy](https://libtmux.org/en/meta/ai-policy/), also kept as
[AI_POLICY.md](https://github.com/libtmux/.github/blob/HEAD/AI_POLICY.md).

## Attribution

Please use the following BibTeX template to cite libtmux in scientific discourse:

```bibtex
@misc{libtmux,
   author = {Tony Narlock},
   year = {2016},
   note = {https://libtmux.git-pull.com},
   title = {libtmux: python wrapper for tmux}
}
```

## Contributing & support

Contributions are welcome. Please open an issue or PR if you find a bug or want to improve the API or docs. If libtmux helps you ship, consider sponsoring development via [support].

[docs]: https://libtmux.git-pull.com
[api]: https://libtmux.git-pull.com/api/
[architecture]: https://libtmux.git-pull.com/topics/architecture/
[history]: https://libtmux.git-pull.com/history/
[migration]: https://libtmux.git-pull.com/migration/
[issues]: https://github.com/tmux-python/libtmux/issues
[coverage]: https://codecov.io/gh/tmux-python/libtmux
[releases]: https://pypi.org/project/libtmux/
[license]: https://github.com/tmux-python/libtmux/blob/master/LICENSE
[support]: https://tony.sh/support.html
[tao]: https://leanpub.com/the-tao-of-tmux
[tmuxp]: https://tmuxp.git-pull.com
[tmux]: https://github.com/tmux/tmux
