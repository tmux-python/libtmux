(compatibility)=

# Compatibility

## Python

- **Minimum**: Python 3.11
- **CI targets**: see the [CI matrix](https://github.com/tmux-python/libtmux/blob/master/.github/workflows/tests.yml)
- **Maximum**: Python < 4.0

## tmux

- **Minimum**: tmux 3.3a
- **CI targets**: the releases and development branch in the matrix above
- libtmux uses tmux's format system and control mode -- older tmux versions
  may lack required format variables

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

{ref}`Format monitors <format-monitors>`, {ref}`user events <user-events>`,
{ref}`event waits <event-waits>` and {ref}`listing templates
<listing-templates>` need tmux 3.8 and check the connected daemon the same
way, at the cost of one round trip for each call. An older daemon raises
{exc}`~libtmux.exc.VersionTooLow` before the command is sent.

These checks use the portable tmux release in `#{version}`. If a daemon
reports an operating system version such as `openbsd-8.0` instead, the
checked calls raise {exc}`~libtmux.exc.VersionTooLow`. Use a portable
tmux build for these calls. Ordinary pane input still works.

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
