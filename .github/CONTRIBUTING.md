# Contributing

Thanks for looking. Bug reports with a reproduction, and notes on where
the documentation misled you, are the most useful things right now.

How this project writes prose — README, `CHANGES`, release notes,
commit messages, docstrings, and source comments — is set out
separately in [WRITING.md](WRITING.md). Read that before changing
any of it. The constraints every change is held to, and the map of
what is where, are in [AGENTS.md](../AGENTS.md).

## Getting set up

Install [git] and [uv].

```console
$ git clone https://github.com/tmux-python/libtmux.git
```

```console
$ cd libtmux
```

```console
$ uv sync --all-extras --dev
```

This project uses Python 3.11+, [uv] for dependency management, [ruff]
for linting and formatting, [ty] for type checking, and [pytest] for
testing (with [pytest-watcher] for continuous runs).

[git]: https://git-scm.com/
[uv]: https://github.com/astral-sh/uv
[ruff]: https://github.com/astral-sh/ruff
[ty]: https://docs.astral.sh/ty/
[pytest]: https://docs.pytest.org/
[pytest-watcher]: https://github.com/olzhasar/pytest-watcher

## The gates

Format:

```console
$ uv run ruff format .
```

Lint:

```console
$ uv run ruff check . --fix --show-fixes
```

Type-check:

```console
$ uv run ty check
```

The check targets the minimum supported Python and includes the package,
tests, root fixtures, and Sphinx configuration and extensions.
CI also checks the matrix Python version with `--python-version`.

Test:

```console
$ uv run pytest
```

Documentation is a gate, not a courtesy. Examples in docstrings,
documentation pages, and `README.md` are executed by `pytest`; the
doctest flags live in `pyproject.toml`, so there is no separate doctest
step and a green `pytest` is the proof. Which blocks qualify, and the
one mistake that silently removes a test, are in
[WRITING.md](WRITING.md#documented-examples-that-run).

Before claiming a test or a gate works, show it failing. A gate that
has never been red is an assumption. For bug fixes and behavioral
changes, verify new or updated `pytest` regressions fail inside the real
owner call when modified production files are restored to `<base>` and
newly added production files are removed temporarily:

```console
$ : "${BITE_TEST:?set BITE_TEST to the regression test}" && \
  wt=$(mktemp -d) && \
  git worktree add --quiet --detach "$wt" HEAD && \
  ( cd "$wt" && \
    base=${BITE_BASE:-origin/master} && \
    git diff --name-only --no-renames "$base" HEAD | \
    grep -E '\.py$' | \
    grep -Ev '(^|/)tests?/|(^|/)conftest\.py$|(^|/)test_[^/]*\.py$|_test\.py$' \
      > bite.files && \
    git restore --source="$base" --worktree \
      --pathspec-from-file=bite.files && \
    { uv run pytest -rf "$BITE_TEST" 2>&1 | tee bite.log; \
      grep -E '^FAILED ' bite.log | \
        grep -F -- "$BITE_TEST" | \
        grep -Ev 'ImportError|ModuleNotFoundError'; } ); \
  bite=$?; \
  git worktree remove --force "$wt"; \
  test "$bite" -eq 0
```

This runs in a disposable `git worktree` at `HEAD`, so the checkout and any
uncommitted edit stay untouched; commit the change first. Set `BITE_TEST` to a
pytest node id such as `tests/test_x.py::test_name`. `BITE_BASE` defaults to
`origin/master`; set it to the pre-fix commit when the defect was introduced
earlier in the same pull request. The command succeeds only when the runner
reports that test as failed, and it prints the failure line. A missing runner,
a build error or an import error prints no such line, so it is not a bite.
Check that the printed failure is the assertion that describes the defect.

### Code style

Standard library imports are namespace imports —
`import pathlib`, not `from pathlib import Path` — except
`dataclasses`, which may use `from dataclasses import dataclass, field`
for the decorator syntax. Third-party packages may use `from X import
Y` freely. For `typing`, `import typing as t` and access members via
the namespace (`t.NamedTuple`, `t.Optional`, …). Every file starts with
`from __future__ import annotations`; ruff's isort `required-imports`
enforces it.

Docstring conventions, including the NumPy style all public functions
and methods use, are in
[WRITING.md](WRITING.md#docstrings).

## Tests

The suite needs a real `tmux` binary on `PATH` — there is no mock
backend, and `uv run pytest --reruns=2` (set in `addopts`) absorbs the
occasional flake from timing against a live tmux server.

libtmux's own pytest plugin (`src/libtmux/pytest_plugin.py`) is the
source of truth for the fixtures it registers. Two are ready to use
directly:

- `server`: a tmux server on an isolated, uniquely named socket
- `session`: a tmux session on that server

Both are torn down automatically, including killing the tmux daemon and
unlinking its socket file. Derive windows and panes from the `session`
fixture (`session.new_window(...)`, `window.active_pane`) rather than
asking for `window` or `pane` fixtures — those two names exist only in
the `doctest_namespace` documented in
[WRITING.md](WRITING.md#documented-examples-that-run), not as pytest
fixtures.

Write tests as standalone functions, not `class TestFoo:` groupings —
descriptive function names and file organization carry the structure
instead. Prefer the `server` and `session` fixtures over `monkeypatch`
and `MagicMock` when one covers the case; when you do reach for a mock,
say why in the test's docstring. Elsewhere, prefer `tmp_path`
(`pathlib.Path`) over `tempfile`, and `monkeypatch` over
`unittest.mock`.

Run the suite continuously during development:

```console
$ uv run ptw .
```

Include doctests in the watch loop:

```console
$ uv run ptw . --now --doctest-modules
```

### FIRE conformance tests

FIRE runs public libtmux operations against private foreground tmux
servers. Native format and capture queries check server state, and
controlled Python workers supply exact input and output bytes. Choose
a tmux on `PATH` or set `LIBTMUX_TEST_TMUX` to its executable. The
fixture checks the daemon's PID and version before creating jobs. Both
clients use `tmux -N` so a command cannot start a replacement server.
Automatic reruns are disabled for FIRE cases.

```console
$ uv run pytest --collect-only -q tests/fire tests/test_fire.py
```

```console
$ uv run pytest -v -rx tests/fire tests/test_fire.py
```

| Family | Evidence |
| --- | --- |
| [Targets](../tests/fire/test_targets.py) | Native IDs, exact and relative selection, duplicate names and indexes, and effects on two independent sockets |
| [Input](../tests/fire/test_input.py) | Literal text, exact hex bytes, Enter, paste delimiters and mode, and buffer lifetime |
| [Output](../tests/fire/test_output.py) | Visible and styled captures, inclusive scrollback bounds, pipe windows, and final bytes through EOF |
| [Lifecycle](../tests/fire/test_lifecycle.py) | Retained exit codes and signals, respawn, stale handles, selective cleanup, and wait channels |
| [Two-job reference](../tests/test_fire.py) | Targeted input and output with matching final screens and different native exits |

Strict expected failures pin reproduced baseline behaviors (`strict=True` so a
different failure or an unexpected pass fails the gate until the companion fix
lands):

- A text client that stops silently before Enter ([Issue #946](https://github.com/tmux-python/libtmux/issues/946), addressed in [#948](https://github.com/tmux-python/libtmux/pull/948))
- A directory name with a newline in `Server.new_session()` ([Issue #942](https://github.com/tmux-python/libtmux/issues/942), addressed in [#951](https://github.com/tmux-python/libtmux/pull/951))
- Ordinary `send_keys(expand_formats=True)` delivering the format string
  literally while native `send-keys -F` expands copy-mode arguments

The fixtures are original to this repository and use Python's standard
library and native tmux. Pane captures are text or styled projections.
The tab case checks the same cursor column across versions. Text capture
preserves the tab byte as of tmux 3.6.
The bulk writer flushes 64 KiB to its PTY. Its sink records an unread
byte count while held. A peer then writes and exits, and the test
checks all peer bytes through EOF before releasing the held sink and
the bulk writer. The bulk output must match through its final byte
and EOF.
Reconnect replay and frame latency are outside these observations;
checked pane capture is tracked in [#952](https://github.com/tmux-python/libtmux/pull/952) ([Issue #944](https://github.com/tmux-python/libtmux/issues/944)).

#### Two-job reference case

The case checks each pane's native geometry against 24 columns and
5 rows. Each job records its input through a delimiter that native
tmux queues after both sends. The distinct `progress A` and
`progress B` rows establish public capture routing. After the erase,
the public calls check only the first-row value `done`. Native
captures establish equality of the full final screens. Each phase
uses a title change to mark the boundary in the byte sink and tmux
grid.
The test checks for sink EOF before releasing either job. It holds
the pane's PTY slave open read-only while tmux reports the child
status, then closes the descriptor and checks the retained dead pane.
A missing or malformed status leaves that exit check unresolved.

The case uses public libtmux calls on a foreground tmux server owned
by the test. The test reaps the server before writing its verdict and
records whether cleanup required SIGKILL. Find the input receipts,
raw pane bytes, exit samples and `evidence.json` in pytest's
temporary directory. The report names the expected value and its
observation source even when that observation is unavailable.

The controls change B's reported status to 0 and withhold it in a
separate evaluation. The expected outcomes are a failed exit check
and an indeterminate run, with the screen check passing in both.
This case's stream window ends at the title marker.
[FIRE issue](https://github.com/tmux-python/libtmux/issues/956)

### Native tmux in CI and local version testing

The test workflow installs each matrix `tmux` version with
[libtmux/setup-tmux](https://github.com/libtmux/setup-tmux) (`v0.1.0`),
using verified prebuilt binaries where published (`3.6a`–`3.8`,
excluding `3.7`) and cached static-`libevent` source builds for older
releases and `master`. Restored caches are validated before library tests
run.

For local testing against the same `tmux` version matrix alongside this
repository's `.tool-versions`, install
[libtmux/mise-tmux](https://github.com/libtmux/mise-tmux) (`v0.1.0`):

```console
$ mise plugins install tmux https://github.com/libtmux/mise-tmux
```

Run the suite against a specific release:

```console
$ mise exec tmux@3.8 -- uv run pytest
```

## Debugging

Stuck in a debugging loop: pause and acknowledge it rather than trying
another variation of the same fix. Strip the change back to a minimal
reproduction, removing debugging cruft and experimental code, and write
down what you have ruled out so a fresh attempt does not repeat it. If
that writeup itself contains a fenced code block, wrap the whole thing
in four backticks so the nested fence still renders.

## Documentation

Build once:

```console
$ just build-docs
```

Serve with live reload while editing (default: http://localhost:8023):

```console
$ just start-docs
```

`just build-docs` is also how a broken cross-reference or MyST role
surfaces — the doctests do not catch it. Nothing under `docs/_build/`
is hand-edited; it is the build's own output and is not tracked. The
prose voice, cross-reference conventions, and doctest rules for pages
under `docs/` are in [WRITING.md](WRITING.md).

## Releasing

Never create tags. Never push tags. The owner handles tagging and tag
pushes, because a tag triggers the publish workflow. See
[Release commits](WRITING.md#release-commits).

libtmux is pre-1.0: a minor version bump may include breaking API
changes, so downstream projects should pin `>=0.x,<0.y`.

1. Add the release's entries to `CHANGES`, following
   [The changelog](WRITING.md#the-changelog).
2. Bump the version in both `pyproject.toml` and
   `src/libtmux/__about__.py` — neither is derived from the other.
3. Commit as `Tag v<version>` (see
   [Release commits](WRITING.md#release-commits)).
4. The owner tags (`git tag v<version>`) and pushes the tag. CI then
   builds and publishes to PyPI via OIDC trusted publishing —
   there is no manual upload step.

## Pull requests

Use [REVIEW.md](../REVIEW.md) for design and pull request review.

One subject per pull request. Unrelated cleanup found along the way
belongs in its own commit, and usually in its own pull request.

Discuss a substantial change via an issue before making it.

Update the docs when a change touches the public interface.

A pull request merges once it has the sign-off of one other developer.
If you don't have permission to merge it yourself, ask a maintainer to
merge it for you.

Commit format is in [WRITING.md](WRITING.md#commits).

## Decorum

- Participants will be tolerant of opposing views.
- Participants must ensure that their language and actions are free of
  personal attacks and disparaging personal remarks.
- When interpreting the words and actions of others, participants
  should always assume good intentions.
- Behaviour which can be reasonably considered harassment will not be
  tolerated.

Based on [Ruby's Community Conduct Guideline](https://www.ruby-lang.org/en/conduct/).

## Security

Please do not open a public issue for a vulnerability. Report it
privately via
[GitHub Security Advisories](https://github.com/tmux-python/libtmux/security/advisories/new).
