(compatibility)=

# Compatibility

## Python

- **Minimum**: Python 3.11
- **CI targets**: see the [CI matrix](https://github.com/tmux-python/libtmux/blob/master/.github/workflows/tests.yml)
- **Maximum**: Python < 4.0

## tmux

Core operations require tmux **3.3a or newer**, including the patch letter.
Tmux 3.3 is below the minimum. The CI matrix includes 3.3a and later releases;
`master` is a development lane.

Commands check the connected daemon. When a socket has no daemon, libtmux
checks the selected executable before startup. A release below 3.3a or an
unrecognized report raises {exc}`~libtmux.exc.VersionTooLow` before the
requested command runs. This includes lists, searches, query traversal,
{attr}`~libtmux.Window.linked_sessions` and {meth}`~libtmux.Server.is_alive`.
In 0.72 these reads warned and returned an empty result or `False`.
With a supported client, a missing socket still gives an empty list or
`False`. See {ref}`migration` for handling older daemons after a client
upgrade.

Each {class}`~libtmux.Server` caches the last supported release on its
endpoint. A command checks that release on the daemon before executing.
A change of release refuses the command and clears the cached value. Two
daemons running the same release can pass this check. Object context
cleanup also checks the original PID and start time.

Startup commands and {meth}`~libtmux.Server.kill` check the endpoint
afresh. A version probe takes at most five seconds, subject to the command's
shorter deadline. An absent endpoint makes `kill()` a no-op. If a startup
or standalone `has-session` probe loses its connection, libtmux can repeat
the read once before sending the command. A command already sent to tmux
is never replayed.

The probe uses `-N run-shell -C` with a unique marker. tmux exits with
status 1 and includes the release in the diagnostic without running
`after-*` or `command-error` hooks. If a later command detects a different
release, tmux 3.5 and newer fire `command-error` for that refusal.
For client diagnostics, {func}`~libtmux.common.get_client_version` works
without a daemon. Raw `tmux -V` and `tmux -h` remain available. Use
{meth}`~libtmux.Server.run_shell` for shell commands in place of `tmux -c`.

The version check reads the forms tmux reports: a release with an optional patch
letter (`3.3a`), a candidate (`3.8-rc`, `3.8-rc2`) and a development build
(`next-3.9`). They order as `next-3.9` < `3.9-rc` < `3.9-rc2` < `3.9` < `3.9a`,
and minor numbers compare numerically, so a candidate or development build is
supported only when its release number is above the baseline. Such builds do not
inherit stable feature qualification. Everything else is refused: an undated
`master`, a development suffix on a release (`3.3a-dev`), a patch letter on a
development build (`next-3.3a`), leading zeros and OpenBSD's own numbering. On
OpenBSD, an existing daemon must report a qualified release; an executable
without `-V` cannot start an absent endpoint.
The synthetic values returned by legacy version helpers are diagnostic values
and never authorize a command.

If a checked daemon disappears before dispatch, that command fails without
starting the configured executable. Check the intended socket and any
effects of a failed batch before creating a replacement.

Individual features can require a newer daemon. Their API documentation states
those requirements. Raising the core floor does not qualify control startup,
output synchronization or other optional behavior on every later release.

### Capabilities by tmux release

Core {class}`~libtmux.Server`, {class}`~libtmux.Session`,
{class}`~libtmux.Window`, and {class}`~libtmux.Pane` calls work from tmux 3.3a
up. When libtmux drops an optional flag on an older release it warns.
Features that require a newer release raise {exc}`~libtmux.exc.LibTmuxException`
before sending the requested command.

{meth}`~libtmux.Pane.send_keys` checks the **connected daemon** for client
dispatch and formatted repeat counts. Both need tmux 3.4. A newer client
binary alone cannot enable them. A client request also checks for an
attached client. The daemon probe adds one round trip. Current-client
routing adds a `list-clients` round trip. A named client adds
`list-sessions` and `display-message` round trips so that the preflight
uses the same target rules as tmux's `-c`. The daemon checks the client's
name and process ID at dispatch, including before a separate Enter. Direct
input with an integer count needs none of these checks. See
{ref}`migrate-send-keys`.

A {ref}`copy-mode search <copy-mode-arguments>` beginning with a dash also
checks the daemon. Through 3.5a, tmux expects the term directly. From 3.6
it needs `--` before that term. Both forms preserve the search, so choosing
the older syntax needs no warning.

These checks use the portable tmux release in `#{version}`. If a daemon
reports an operating system version such as `openbsd-8.0` instead, checked
commands — including pane input — raise {exc}`~libtmux.exc.VersionTooLow`.
Use a portable tmux build.

The matrix below is generated from the same capability table that drives those
runtime gates and `capabilities.json`.

```{tmux-capabilities}
```

## Platforms

| Platform | Status |
|----------|--------|
| Linux | Fully supported |
| macOS | Fully supported |
| WSL / WSL2 | Supported (tmux runs inside WSL) |
| Windows (native) | Not supported (tmux does not run natively on Windows) |

## Known Limitations

- Commands targeting existing objects need a running, accessible tmux server.
  {meth}`~libtmux.Server.new_session` starts a server when needed.
- Some operations require the tmux server to have at least one session
- Format string availability depends on tmux version
