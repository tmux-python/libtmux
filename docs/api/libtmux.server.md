(servers)=

# Servers

- Identified by _socket path_ and _socket name_
- May have >1 servers running of tmux at the same time.
- Contain {ref}`Sessions` (which contain {ref}`Windows`, which contain
  {ref}`Panes`)

tmux initializes a server automatically on first running (e.g. executing `tmux`)

## Confirm that a session is gone

Use {meth}`~libtmux.Server.has_session_strict` before removing saved state
for a tmux session. `False` confirms that the daemon that answered the
query has no session with that exact name. Keep the saved state if the
socket is denied or missing, the query times out, or the reply is malformed.

```python
>>> import pathlib
>>> import tempfile
>>> from libtmux import Server, exc
>>> def remove_if_absent(server, registry, name):
...     try:
...         exists = server.has_session_strict(name)
...     except (exc.LibTmuxException, OSError):
...         return
...     if not exists:
...         registry.pop(name, None)

>>> worker = server.new_session("build-worker")
>>> registry = {"build-worker": "build-42"}
>>> with tempfile.TemporaryDirectory() as directory:
...     missing_socket = pathlib.Path(directory) / "registry.sock"
...     remove_if_absent(Server(socket_path=missing_socket), registry, "build-worker")
>>> registry
{'build-worker': 'build-42'}

>>> worker.kill()
>>> remove_if_absent(server, registry, "build-worker")
>>> registry
{}
```

If the socket now belongs to a different daemon, the answer describes
that daemon. An application that tracks ownership across restarts needs
to verify which daemon answered before removing its saved state.

```{eval-rst}
.. autoclass:: libtmux.Server
    :members:
    :inherited-members:
    :private-members:
    :show-inheritance:
    :member-order: bysource
```
