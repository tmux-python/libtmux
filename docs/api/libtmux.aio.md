(aio-api)=

# Async I/O (`libtmux.aio`)

{mod}`libtmux.aio` provides an opt-in `asyncio` interface over
{class}`~libtmux.engine.AsyncTmuxEngine` without importing `asyncio` on
synchronous `import libtmux`.

## Replay a recorded request

{class}`~libtmux.test.RecordingEngine` records completed exchanges. A JSON tape
preserves arbitrary output bytes and distinguishes the arguments, standard
input, client flags, and execution options supplied with each request. The
tape stores a digest of the inputs. You can replay it without the original
tmux socket.

```python
>>> import json
>>> from libtmux.engine import TmuxRequest
>>> from libtmux.test import FakeEngine, RecordingEngine, ReplayEngine
>>> record = RecordingEngine(FakeEngine(stdout=b"\xff"))
>>> request = TmuxRequest.from_args("load-buffer", "-", stdin=b"example")
>>> record.execute(request).stdout
b'\xff'
>>> saved = json.loads(json.dumps(record.to_dict()))
>>> ReplayEngine.from_dict(saved).execute(request).stdout
b'\xff'
```

An older tape without an input digest can replay a command with its default
options. Re-record a fixture that needs to distinguish request options or
standard input. For a hand-written reply with explicit inputs, use
{meth}`~libtmux.test.Exchange.from_request`.

```{eval-rst}
.. automodule:: libtmux.aio
   :members:
```
