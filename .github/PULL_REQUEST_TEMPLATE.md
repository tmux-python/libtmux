<!--
Open an issue before sending behavioral or API pull requests. Read REVIEW.md,
.github/CONTRIBUTING.md, .github/CONTRIBUTING/BREAKING_CHANGES.md, and:
- https://github.com/tmux-python/.github/blob/HEAD/AI_POLICY.md
- https://github.com/tmux-python/.github/blob/HEAD/WRITING.md
Use N/A where a prompt does not apply (docs-only, lockfile bump, pure refactor).
-->

Closes # <!-- or N/A for docs, lockfile bump, or pure refactor -->

### 1. Owner and boundary

- Rule changed and module that owns it:
- Sibling entry points checked (`sync`/`async`, CLI/API, single/batch, or `N/A`):
- Why this belongs here (owner fix, boundary adapter, or single-PR ownership transfer):

### 2. Behavioral comparison (`N/A` for docs, lockfile bumps, or pure refactors)

<!-- Follow .github/CONTRIBUTING/BREAKING_CHANGES.md for graduation rules and a worked example. -->

#### What trunk (`<base>` / latest release) actually does

- Baseline (`<base>` commit and latest release tag, or `<pre_fix_head>` SHA if fixing a defect introduced in this PR):
- Failing input or code path and observed runtime behavior (including accidental or de facto behavior):

#### What this PR does

| Dimension | Trunk | This PR |
| --- | --- | --- |
| Missing or unreachable server | | |
| Primary and boundary inputs | | |
| Runtime return value or exception | | |
| Static type annotation | | |
| Subprocess, state, or timeout side effects | | |

#### How to get the old behavior and graduation path

- Stage (`bug fix on unreachable/dead path`, `warning release`, `default flip with escape hatch`, or `hard break`):
- Warning, keyword parameter (`raises=False`, `kill_on_exit=True`), constructor, environment variable (`LIBTMUX_*`), or code snippet that reproduces the prior behavior:

### 3. Verification and tool disclosure

- Gates run (plus production-only revert check for behavioral fixes, or `N/A`):
- `.github/workarounds.toml` updates (`None` if none):
- `MIGRATION` and `CHANGES` updates (`None` if none):
- Tool use:
