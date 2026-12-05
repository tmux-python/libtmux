"""Small first-party stimuli used by the FIRE corpus."""

from __future__ import annotations

import os
import pathlib
import signal
import sys
import time
import tty


def _wait(folder: pathlib.Path, name: str) -> None:
    while not (folder / name).exists():
        time.sleep(0.01)


def _publish(payload: bytes, token: str, index: int) -> None:
    title = f"\x1b]2;fire-{token}-{index}\x1b\\".encode()
    sys.stdout.buffer.write(payload + title)
    sys.stdout.buffer.flush()


def _display(folder: pathlib.Path, token: str, chunks: list[str]) -> None:
    for index, chunk in enumerate(chunks):
        if index:
            _wait(folder, str(index))
        _publish(pathlib.Path(chunk).read_bytes(), token, index)
    signal.pause()


def _receive(folder: pathlib.Path, token: str, setup: str) -> None:
    _publish(bytes.fromhex(setup), token, 0)
    end = b"\x1d" + token.encode()
    data = bytearray()
    while len(data) < 2048 and (key := sys.stdin.buffer.read(1)):
        data += key
        if data.endswith(end):
            pending = folder / "pending"
            pending.write_bytes(data[: -len(end)])
            pending.replace(folder / "receipt")
            break
    signal.pause()


def _exit_worker(folder: pathlib.Path, token: str, status: str) -> int:
    _publish(b"ready", token, 0)
    _wait(folder, "exit")
    if status.startswith("SIG"):
        os.kill(os.getpid(), getattr(signal, status))
    return int(status)


def _write_tail(folder: pathlib.Path) -> None:
    _wait(folder, "write")
    payload = (folder / "payload").read_bytes()
    sys.stdout.buffer.write(payload[:1])
    sys.stdout.buffer.flush()
    (folder / "writing").touch()
    sys.stdout.buffer.write(payload[1:])
    sys.stdout.buffer.flush()


def _main() -> int:
    signal.alarm(60)
    mode = sys.argv[1]
    if mode == "idle":
        signal.pause()
        return 0
    tty.setraw(sys.stdin.fileno())
    folder, token = pathlib.Path(sys.argv[2]), sys.argv[3]
    match mode:
        case "display":
            _display(folder, token, sys.argv[4:])
        case "receive":
            _receive(folder, token, sys.argv[4])
        case "exit":
            return _exit_worker(folder, token, sys.argv[4])
        case "write-tail":
            _write_tail(folder)
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
