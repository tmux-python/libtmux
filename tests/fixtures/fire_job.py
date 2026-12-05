"""Controlled child and byte sink for the FIRE test."""

from __future__ import annotations

import array
import fcntl
import os
import pathlib
import select
import signal
import sys
import termios
import time
import tty


def _wait_for_gate(directory: pathlib.Path, gate: str) -> None:
    while not (directory / gate).exists():
        time.sleep(0.01)


def _read_input() -> tuple[bytearray, bool]:
    received = bytearray()
    while len(received) < 256:
        key = sys.stdin.buffer.read(1)
        if key == b"\x1d":
            return received, True
        if not key:
            break
        received += key
    return received, False


def _publish(row: bytes, nonce: str, phase: str) -> None:
    title = f"\x1b]2;fire-{nonce}-{phase}\x1b\\".encode("ascii")
    sys.stdout.buffer.write(row + title)
    sys.stdout.buffer.flush()


def _run(directory: pathlib.Path, label: str, status: int, nonce: str) -> int:
    signal.alarm(60)
    tty.setraw(sys.stdin.fileno())
    (directory / "ready").touch()

    received, complete = _read_input()
    receipt = directory / "input.tmp"
    receipt.write_text(
        f"{nonce}\n{os.environ['TMUX_PANE']}\n{int(complete)}\n{received.hex()}\n",
        encoding="ascii",
    )
    receipt.replace(directory / "input")
    _publish(b"progress " + label.encode("ascii"), nonce, "progress")
    _wait_for_gate(directory, "erase")
    _publish(b"\r\x1b[Kdone", nonce, "done")
    _wait_for_gate(directory, "exit")
    return status


def _sink(output: pathlib.Path, *, hold_reader: bool = False) -> None:
    with output.open("wb") as stream:
        if hold_reader:
            signal.alarm(60)
            output.with_suffix(".armed").touch()
            select.select([0], [], [])
            count = array.array("i", [0])
            fcntl.ioctl(0, termios.FIONREAD, count)
            observation = output.with_suffix(".pending.tmp")
            observation.write_text(str(count[0]), encoding="ascii")
            observation.replace(output.with_suffix(".pending"))
            _wait_for_gate(output.parent, "read")
        while chunk := os.read(0, 4096):
            stream.write(chunk)
            stream.flush()
    output.with_suffix(".eof").touch()


if __name__ == "__main__":
    match sys.argv[1:]:
        case ["run", directory, label, status, nonce]:
            raise SystemExit(_run(pathlib.Path(directory), label, int(status), nonce))
        case ["sink", output]:
            _sink(pathlib.Path(output))
        case ["sink", output, "hold"]:
            _sink(pathlib.Path(output), hold_reader=True)
        case _:
            raise SystemExit(2)
