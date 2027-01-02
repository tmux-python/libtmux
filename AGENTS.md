# AGENTS.md

libtmux is a typed Python API over [tmux](https://github.com/tmux/tmux):
object-oriented `Server` → `Session` → `Window` → `Pane` wrappers around
tmux's target and formats system. It also ships a pytest plugin that
gives other projects isolated tmux fixtures, and it is the library
[tmuxp](https://github.com/tmux-python/tmuxp) is built on.

Follow the conventions already in the tree, and keep a change scoped to
what was asked for.

## What is here

| Path | What it is |
| ---- | ---------- |
| `src/libtmux/server.py`, `session.py`, `window.py`, `pane.py` | The object hierarchy, one module per level |
| `src/libtmux/common.py` | Shared base classes and command execution |
| `src/libtmux/formats.py` | tmux format-string constants |
| `src/libtmux/neo.py` | Dataclass-based query interface |
| `src/libtmux/options.py`, `hooks.py` | tmux options and hooks abstractions |
| `src/libtmux/pytest_plugin.py` | The pytest plugin; see `src/libtmux/AGENTS.md` |
| `tests/` | Functional tests, one file per module under test |
| `docs/` | Sphinx/MyST site: `topics/` (concepts), `api/` (autodoc), `project/` (contributing, releasing), `compatibility.md` |
| `README.md` | Doctested quickstart — every `>>> ` block is a real test |
| `CHANGES` | The changelog, rendered as a docs page |
| `MIGRATION` | Deprecation and migration notes |
| `conftest.py` | Root fixtures, including `doctest_namespace` seeding |

## Which policy applies

- Documentation, user-facing text, `CHANGES`, release notes, commit
  messages, docstrings, and source comments:
  [.github/WRITING.md](.github/WRITING.md)
- Design, planning, and pull request review decisions:
  [REVIEW.md](REVIEW.md)
- Environment, the gates, tests, documentation builds, releases, and
  pull requests: [.github/CONTRIBUTING.md](.github/CONTRIBUTING.md)

Each of those is the single home for its subject. Where a rule seems to
be stated twice, the file listed above is the one that governs.

## Change discipline

- Make the smallest coherent change that solves the verified problem;
  keep unrelated cleanup out of it.
- Reuse an existing file, helper, API, or test before adding a new one.
- Add a file only for a durable boundary — a distinct responsibility,
  independent reuse, or splitting an oversized module — not for a
  single-use helper or a one-line re-export.
- Keep new APIs private until a caller outside the module needs them.
- Add a test for every user-visible behaviour change, and a `CHANGES`
  entry for every change to the public API, CLI, configuration, or
  output.
- A passing gate is evidence only once it has been shown capable of
  failing. Pair a new test with a deliberate break that proves it bites.
- Before planning code changes, check the owning module and sibling entry
  points against [REVIEW.md](REVIEW.md).

tmux >= 3.3a is the compatibility floor (see `tests.yml`'s build
matrix). `Server.sessions`, `Server.clients`, and
`Server.attached_sessions` return an empty `QueryList` rather than
raising when the underlying tmux list command fails for any reason
except `VersionTooLow` or `TmuxCommandTimeout` — list-shaped accessors
are lenient by default; `Server.is_alive()` and `Server.raise_if_dead()`
are the explicit, loud-failure primitives. See `src/libtmux/AGENTS.md`
for the full contract and this package's logging conventions.

An unsupported tmux version raises `VersionTooLow`, including from lenient
list accessors and query traversal. Version refusals are not empty results.

## Python typing

Give callers the most precise signature that covers supported behavior. Use
`object` for a parameter only when every value is valid or when the function
accepts unknown input for validation. Narrow unknown values before using them.
Reserve `Any` for an inherently dynamic interface where Python cannot express
the input contract. Explain the reason there and keep unchecked values out of
the rest of the API.

Before weakening a type, inspect real callers and try a precise alternative.
A union can describe known alternatives, a protocol can name the operations a
caller must provide, and a type parameter can preserve the relationship between
an input and its result. Try both a supported call and a plausible misuse with
ty. Check what downstream callers infer, whether the error is understandable,
and whether existing valid calls still work. Never widen a type, cast a value,
or suppress a diagnostic solely to make the checker pass.

## References

- Documentation: https://libtmux.git-pull.com/
- API Reference: https://libtmux.git-pull.com/api/
- Architecture: https://libtmux.git-pull.com/topics/architecture/
- tmux man page: http://man.openbsd.org/OpenBSD-current/man1/tmux.1
- tmuxp (workspace manager): https://tmuxp.git-pull.com/
