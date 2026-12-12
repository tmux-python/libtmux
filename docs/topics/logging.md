(logging)=

# Logging

libtmux emits structured records through Python's {mod}`logging` module. It
does not install an output handler or choose a level. Configure the `libtmux`
logger in your application; `INFO` reports object lifecycle events, while
`DEBUG` adds tmux subprocess boundaries.

Command records include the complete tmux command. Completion records also
include bounded stdout and stderr snapshots. Applications choose which fields
reach each destination through standard-library handlers and formatters.

## Enable records

The `libtmux` logger is the parent of every package logger. A handler attached
there receives records from `libtmux.common`, `libtmux.server`, and the
object modules.

Use your application's normal logging configuration. For a short script,
`logging.basicConfig(level=logging.INFO)` is enough. To inspect command
metadata without changing other libraries, set only `libtmux.common` to
`DEBUG`.

```python
>>> import logging
>>> command_logger = logging.getLogger("libtmux.common")
>>> previous_level = command_logger.level
>>> command_logger.setLevel(logging.DEBUG)
>>> command_logger.isEnabledFor(logging.DEBUG)
True
>>> command_logger.setLevel(previous_level)
```

## Records by level

| Level | What libtmux records |
| ----- | -------------------- |
| `DEBUG` | tmux command dispatch and completion; internal lookup details |
| `INFO` | successful server, session, window, and pane lifecycle events |
| `WARNING` | recoverable problems libtmux handled |
| `ERROR` | a failure libtmux intentionally converted to a fallback result |

The main emitters are:

| Logger | Records |
| ------ | ------- |
| `libtmux.common` | subprocess dispatch and completion |
| `libtmux.server` | server/session lifecycle and swallowed list failures |
| `libtmux.session` | session/window lifecycle |
| `libtmux.window` | window lifecycle |
| `libtmux.pane` | pane lifecycle |
| `libtmux.options` | aggregated option parsing warnings |
| `libtmux.hooks` | hook parsing warnings |

## Command records

Each tmux subprocess can produce two `DEBUG` records:

- `tmux command dispatched` before execution;
- `tmux command completed` after execution.

Both carry `tmux_cmd`, a one-line rendering of the complete argv. Printable
values use shell quoting; control characters use escaped representations. The
completion record adds the exit code, the first 100 stdout and stderr lines,
and the total line counts.

```python
>>> import logging
>>> marker = "caller-payload"
>>> with caplog.at_level(logging.DEBUG, logger="libtmux.common"):
...     proc = session.server.cmd("list-sessions", "-F", marker)
>>> marker in proc.stdout
True
>>> command_records = [
...     record for record in caplog.records
...     if record.getMessage().startswith("tmux command")
... ]
>>> dispatched, completed = command_records[-2:]
>>> dispatched.tmux_subcommand
'list-sessions'
>>> dispatched.tmux_socket == session.server.socket_name
True
>>> dispatched.tmux_cmd.endswith("list-sessions -F caller-payload")
True
>>> marker in dispatched.tmux_cmd
True
>>> completed.tmux_stdout == proc.stdout
True
>>> completed.tmux_stderr == proc.stderr
True
>>> completed.tmux_stdout_len == len(proc.stdout)
True
```

The result object retains every output line. The completion record snapshots
at most 100 lines from each stream and reports the full lengths separately.
`tmux_subcommand` and `tmux_socket` are best-effort conveniences. An unknown
global option leaves uncertain derived fields absent; `tmux_cmd` remains
complete.

## Failures

libtmux does not log an error and then raise it. Propagated and translated
failures remain exception data, so callers decide whether and where to log
them. Expected probes such as {meth}`Server.is_alive()
<libtmux.Server.is_alive>` also stay quiet.

Missing, non-executable, and malformed tmux executables use
{exc}`~libtmux.exc.TmuxCommandNotFound`. When the operating system attempted
the launch, the exception retains its message and cause. A failed `PATH`
lookup has a factual message without a synthetic cause. Other operating-system
launch errors remain native exceptions at direct APIs.

Five list-shaped accessors intentionally hide tmux execution failures,
including {exc}`~libtmux.exc.LibTmuxException` and operating-system launch
errors (except {exc}`~libtmux.exc.TmuxCommandTimeout`):

- {attr}`Server.sessions <libtmux.Server.sessions>`;
- {attr}`Server.windows <libtmux.Server.windows>`;
- {attr}`Server.panes <libtmux.Server.panes>`;
- {attr}`Server.attached_sessions <libtmux.Server.attached_sessions>`;
- {attr}`Server.clients <libtmux.Server.clients>`.

They return an empty collection and emit one `ERROR` record on
`libtmux.server`. The record carries the subcommand, socket, the first 100 lines
of exception text, and the total line count. Use {meth}`Server.raise_if_dead()
<libtmux.Server.raise_if_dead>` when an unreachable server must be loud.

A non-zero exit code alone does not produce an `ERROR`; tmux also uses
non-zero status to answer probes with “no.”

## Structured fields

Records contain only fields relevant to their event.

| Field | Type | Meaning |
| ----- | ---- | ------- |
| `tmux_cmd` | `str` | quoted, one-line complete command |
| `tmux_subcommand` | `str` | tmux subcommand |
| `tmux_socket` | `str` | socket name or path |
| `tmux_target` | `str` | target specifier |
| `tmux_session` | `str` | session name |
| `tmux_window` | `str` | window name or index |
| `tmux_pane` | `str` | pane identifier |
| `tmux_exit_code` | `int` | subprocess exit status |
| `tmux_stdout` | `list[str]` | first 100 stdout lines |
| `tmux_stderr` | `list[str]` | first 100 stderr lines |
| `tmux_stdout_len` | `int` | stdout line count |
| `tmux_stderr_len` | `int` | stderr or swallowed-error line count |
| `tmux_option_key` | `str` | option whose entries could not be parsed |
| `tmux_option_skipped` | `int` | entries skipped for that option |

All identity fields are strings. Unknown identities are omitted rather than
set to `None`.

## Format records

Not every record carries every field. A formatter that requires
`%(tmux_cmd)s` drops lifecycle records unless it supplies a default. Supply
`defaults` directly:

```python
>>> import logging
>>> formatter = logging.Formatter(
...     "%(levelname)s %(message)s subcommand=%(tmux_subcommand)s exit=%(tmux_exit_code)s",
...     defaults={"tmux_subcommand": "-", "tmux_exit_code": "-"},
... )
>>> record = logging.LogRecord(
...     "libtmux.server", logging.INFO, "server.py", 1,
...     "session created", (), None,
... )
>>> formatter.format(record)
'INFO session created subcommand=- exit=-'
```

Use the same defaulting rule in JSON formatters and telemetry exporters.

### Select fields at the handler

A handler's filter chooses its records, and its formatter chooses the fields
written to that destination. This example retains the payload fields on each
record while writing only event names and bounded metadata:

```python
>>> import io
>>> import logging
>>> stream = io.StringIO()
>>> handler = logging.StreamHandler(stream)
>>> handler.addFilter(
...     lambda record: getattr(record, "tmux_subcommand", None) == "display-message"
... )
>>> handler.setFormatter(logging.Formatter(
...     "%(levelname)s %(message)s subcommand=%(tmux_subcommand)s "
...     "stdout_lines=%(tmux_stdout_len)s",
...     defaults={"tmux_subcommand": "-", "tmux_stdout_len": "-"},
... ))
>>> package_logger = logging.getLogger("libtmux")
>>> command_logger = logging.getLogger("libtmux.common")
>>> previous_level = command_logger.level
>>> command_logger.setLevel(logging.DEBUG)
>>> package_logger.addHandler(handler)
>>> proc = session.server.cmd("display-message", "-p", "payload-marker")
>>> _ = session.server.cmd("list-sessions")  # filtered from this handler
>>> package_logger.removeHandler(handler)
>>> command_logger.setLevel(previous_level)
>>> handler.close()
>>> "payload-marker" in proc.stdout
True
>>> "payload-marker" in stream.getvalue()
False
>>> "list-sessions" in stream.getvalue()
False
>>> stream.getvalue().count("tmux command")
2
```

The standard library documents handler-level
[filters](https://docs.python.org/3/library/logging.html#filter-objects).
Its [Logging Cookbook](https://docs.python.org/3/howto/logging-cookbook.html)
covers contextual fields, routing, handlers, and custom formatting.

## Assert on records in tests

Use pytest's `caplog.records` so assertions read structured fields instead of
rendered text:

```python
>>> import logging
>>> with caplog.at_level(logging.INFO, logger="libtmux.session"):
...     logged_window = session.new_window(window_name="logged")
>>> records = [
...     record for record in caplog.records
...     if getattr(record, "tmux_subcommand", None) == "new-window"
... ]
>>> len(records) >= 1
True
>>> records[-1].tmux_socket == session.server.socket_name
True
>>> logged_window.kill()
```

Scope capture to the logger under test and filter by message or subcommand;
fixture setup may have emitted earlier records.

## Warnings are separate

Deprecations, ignored arguments, and version advisories use
{mod}`warnings`, not logging. Applications that need one stream can route
them through the `py.warnings` logger:

```python
>>> import logging
>>> logging.captureWarnings(True)
>>> logging.captureWarnings(False)
```

libtmux does not duplicate a warning as a log record.

## Environment masking and payload policy

libtmux masks environment variable values to `***` in `DEBUG` records while
keeping variable names readable and returning full values to Python callers:

- `-e NAME=value` on {meth}`Server.new_session() <libtmux.Server.new_session>`,
  {meth}`Server.create_session() <libtmux.Server.create_session>`,
  {meth}`Server.find_or_create_session() <libtmux.Server.find_or_create_session>`,
  {meth}`Server.get_or_create_session() <libtmux.Server.get_or_create_session>`,
  {meth}`Session.new_window() <libtmux.Session.new_window>`,
  {meth}`Session.get_or_create_window() <libtmux.Session.get_or_create_window>`,
  {meth}`Window.new_pane() <libtmux.Window.new_pane>`,
  {meth}`Pane.new_pane() <libtmux.Pane.new_pane>`,
  {meth}`Window.split() <libtmux.Window.split>`,
  {meth}`Pane.split() <libtmux.Pane.split>`,
  {meth}`Pane.display_popup() <libtmux.Pane.display_popup>`,
  {meth}`Pane.respawn() <libtmux.Pane.respawn>` (`respawn-pane`), and
  {meth}`Window.respawn() <libtmux.Window.respawn>` (`respawn-window`);
- {meth}`set_environment() <libtmux.common.EnvironmentMixin.set_environment>`
  (`set-environment`);
- `tmux_stdout` lines from `show-environment`, including
  {meth}`show_environment() <libtmux.common.EnvironmentMixin.show_environment>`
  and {meth}`getenv() <libtmux.common.EnvironmentMixin.getenv>`. Unscoped
  `show-environment` output uses tmux's sorted environment order to mask
  multiline continuations; pass `-s` or query one variable name when a
  multiline value could contain an `=`-bearing line that sorts after its
  variable name with no later entries after it.

```python
>>> import logging
>>> caplog.clear()
>>> server = session.server
>>> with caplog.at_level(logging.DEBUG, logger="libtmux.common"):
...     server.set_environment("DEPLOY_KEY", "hunter2")
...     server.getenv("DEPLOY_KEY")
'hunter2'
>>> any("hunter2" in getattr(r, "tmux_cmd", "") for r in caplog.records)
False
>>> any(
...     "hunter2" in line
...     for r in caplog.records
...     for line in getattr(r, "tmux_stdout", ())
... )
False
```

All other wire payloads remain unredacted at `DEBUG`: typed keys from
{meth}`Pane.send_keys() <libtmux.Pane.send_keys>`, buffer contents from
{meth}`Server.set_buffer() <libtmux.Server.set_buffer>`, shell commands, format
strings such as `display-message -p`, and pane or buffer output lines from
{meth}`Pane.capture_pane() <libtmux.Pane.capture_pane>`. Command arguments also
reach the operating-system process table, where local `ps` inspection sees them
regardless of logging.

### Redact custom payloads on a handler

Application-specific redaction belongs on a {class}`~logging.Handler`, not on
`logging.getLogger("libtmux")`. {meth}`Logger.callHandlers()
<logging.Logger.callHandlers>` walks ancestor loggers for their handlers and
never runs ancestor logger filters; because records originate on child loggers
such as `libtmux.common`, a {class}`~logging.Filter` attached to the parent
`libtmux` logger never fires:

```python
>>> import logging
>>> import re
>>> class RedactFilter(logging.Filter):
...     def __init__(self, pattern: str) -> None:
...         super().__init__()
...         self.pattern = re.compile(pattern)
...
...     def filter(self, record: logging.LogRecord) -> bool:
...         tmux_cmd = getattr(record, "tmux_cmd", None)
...         if isinstance(tmux_cmd, str):
...             record.tmux_cmd = self.pattern.sub("***", tmux_cmd)
...         return True
>>> captured: list[logging.LogRecord] = []
>>> class ListHandler(logging.Handler):
...     def emit(self, record: logging.LogRecord) -> None:
...         captured.append(record)
>>> handler = ListHandler()
>>> package_logger = logging.getLogger("libtmux")
>>> command_logger = logging.getLogger("libtmux.common")
>>> previous_level = command_logger.level
>>> command_logger.setLevel(logging.DEBUG)
>>> package_logger.addHandler(handler)
>>> logger_filter = RedactFilter("hunter2")
>>> package_logger.addFilter(logger_filter)
>>> _ = pane.send_keys("login hunter2", enter=False)
>>> any("hunter2" in getattr(r, "tmux_cmd", "") for r in captured)
True
>>> package_logger.removeFilter(logger_filter)
>>> handler.addFilter(logger_filter)
>>> captured.clear()
>>> _ = pane.send_keys("login hunter2", enter=False)
>>> any("hunter2" in getattr(r, "tmux_cmd", "") for r in captured)
False
>>> package_logger.removeHandler(handler)
>>> command_logger.setLevel(previous_level)
>>> handler.close()
```

Mutating `record` in place inside `Filter.filter()` alters the shared
{class}`~logging.LogRecord` seen by later handlers. On Python 3.11, omit or
select fields per destination in that handler's {class}`~logging.Formatter` (as
in [Select fields at the handler](#select-fields-at-the-handler)) so sibling
handlers still receive the unmodified record. On Python 3.12 and later,
`Filter.filter()` can instead return a copied `LogRecord` with the rewritten
attribute, keeping the replacement local to that handler.

### Payload cost and concurrency

When `DEBUG` is disabled, command-context construction is skipped. With it
enabled, `tmux_cmd` grows with argv, and each completion record retains up to
100 lines from each stream. Individual lines are not truncated. libtmux keeps
no shared logging state, so threads and async callers rely on the standard
library's logging guarantees.
