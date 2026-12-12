(session-creation)=

# Create or reuse a session

Use {meth}`~libtmux.Server.find_or_create_session` when either an existing session
or a new one is acceptable. The result tells you which happened and holds
cleanup responsibility only for a session it created.

```python
>>> acquired = server.find_or_create_session("build", window_command="cat")
>>> acquired.created
True
>>> reused = server.reuse_session("build")
>>> reused.created, reused.value.session_id == acquired.value.session_id
(False, True)
>>> reused.close()
>>> server.has_session("build")
True
>>> acquired.close()
>>> server.has_session("build")
False
```

{meth}`~libtmux.Server.create_session` requires a new session and raises
{exc}`~libtmux.exc.TmuxSessionExists` if the name already exists.
{meth}`~libtmux.Server.reuse_session` requires an existing session and raises
{exc}`~libtmux.exc.ObjectDoesNotExist` when it is absent. Names match literally;
prefixes, format expansion, and tmux target expressions are not accepted.
Periods, colons, and control characters are invalid in these names.

The optional directory, window name, command, and environment settings apply
only during creation. Reuse leaves the existing session and programs untouched.
These methods require tmux 3.3a or later and the stock native dispatcher; custom
command dispatchers and injected engines are refused before any effects.

## Clean up a creation

The result's context returns an ordinary {class}`~libtmux.Session`. Leaving the
context closes only a session created by that acquisition, including when the
body raises an exception.

```python
>>> with server.create_session("temporary", window_command="cat") as temporary:
...     temporary.session_name
'temporary'
>>> server.has_session("temporary")
False
```

Call {meth}`~libtmux.FoundOrCreated.preserve` to keep a created session after
releasing this result's cleanup responsibility. Its {attr}`~libtmux.FoundOrCreated.created`
flag still records what happened during acquisition.

```python
>>> result = server.create_session("keep", window_command="cat")
>>> kept = result.preserve()
>>> result.close()
>>> server.has_session("keep")
True
>>> kept.kill()
```

{meth}`~libtmux.FoundOrCreated.close` is idempotent after successful cleanup and
does nothing for reused or preserved results. Cleanup preserves other sessions
and their programs. If the removed session was the daemon's last session,
tmux's normal `exit-empty` behavior may stop that daemon.

## Identity and failures

{attr}`~libtmux.FoundOrCreated.identity` records the connected socket path,
daemon version, PID, start time, and session ID. A created result also stores a
random nonce in that session's reserved `LIBTMUX_SESSION_OWNER` environment
entry; reused results leave `creation_token` and `incarnation_verified` as
`None` and never acquire cleanup rights.

{meth}`~libtmux.FoundOrCreated.close` verifies the recorded daemon PID, start
time, session ID, and nonce in one command queue before killing the session. A
missing session on the observed daemon closes cleanly; a replaced daemon,
unreachable socket, or altered nonce raises {exc}`~libtmux.exc.LibTmuxException`
without destroying anything.

On a duplicate-session race, {meth}`~libtmux.Server.find_or_create_session`
runs one reconciliation read bounded to 1.0 s (or {attr}`~libtmux.Server.timeout`
when shorter), preserving {exc}`~libtmux.exc.TmuxSessionExists` as `__cause__`
if that read times out. If a failure occurs after creation, cleanup runs and
{exc}`~libtmux.exc.CreationCleanupError` retains `operation_error`,
`cleanup_error`, and `owner` when both fail.

## Result types

```{eval-rst}
.. autoclass:: libtmux.FoundOrCreated
   :members:

.. autoclass:: libtmux.SessionIdentity
   :members:
```
