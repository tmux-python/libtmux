# Deprecations

Active deprecations with timeline and migration paths.

## Active Deprecations

<!-- Pull active deprecations from CHANGES when they exist -->

The following {class}`~libtmux.Window` methods emit `DeprecationWarning`:

| Deprecated | Replacement |
|------------|-------------|
| {meth}`~libtmux.Window.set_window_option` | {meth}`~libtmux.Window.set_option` |
| {meth}`~libtmux.Window.show_window_option` | {meth}`~libtmux.Window.show_option` |
| {meth}`~libtmux.Window.show_window_options` | {meth}`~libtmux.Window.show_options` |

The legacy `g` parameter on option methods also emits `DeprecationWarning`;
use `global_` instead. No removal release is scheduled here.

The following default-behavior transitions emit {class}`FutureWarning` in
`0.71.0`:

| Pattern | Replacement |
|---------|-------------|
| Entering `with` on a looked-up or reused {class}`~libtmux.Session`, {class}`~libtmux.Window`, or {class}`~libtmux.Pane` with `kill_on_exit=None` | Pass `kill_on_exit=True` to keep teardown or `kill_on_exit=False` to preserve unowned handles |
| Bare {class}`~libtmux.Server` without `socket_name` or `socket_path` when `$TMUX` names a non-default socket | {meth}`Server.from_env() <libtmux.Server.from_env>` for `$TMUX`, or `Server(socket_name="default")` for the default server |

See [history](../history.md) for past changes and the
[migration guide](../migration.md) for upgrading between versions.

## Deprecation Policy

See [Public API -- Deprecation Process](public-api.md#deprecation-process).
