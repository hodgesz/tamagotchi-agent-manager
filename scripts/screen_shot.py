"""The beaver's screen as a PNG, over USB: sends the console's "shot" and turns the raw frame into an image.

    python3 scripts/screen_shot.py out.png [/dev/cu.usbmodemXXXX]

Stop scripts/serial_log.py first: only one program can read the port. HUPCL is cleared before anything else, as in
beaver_wifi_add.py, so opening and closing the port does not reset the beaver. Lab tool for the test page and the post.
"""
from __future__ import annotations

import glob
import os
import select
import sys
import termios
import time
import tty
from pathlib import Path

from PIL import Image


def open_port(path: str | None = None) -> int:
    ports = [path] if path else sorted(glob.glob("/dev/cu.usbmodem*"))
    if not ports:
        raise SystemExit("No beaver on USB (/dev/cu.usbmodem*).")
    fd = os.open(ports[0], os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    attrs = termios.tcgetattr(fd)
    attrs[2] &= ~termios.HUPCL
    termios.tcsetattr(fd, termios.TCSANOW, attrs)
    tty.setraw(fd)
    attrs = termios.tcgetattr(fd)
    attrs[2] &= ~termios.HUPCL
    attrs[4] = attrs[5] = termios.B115200
    termios.tcsetattr(fd, termios.TCSANOW, attrs)
    return fd


def _read(fd: int, until: float) -> bytes:
    ready, _, _ = select.select([fd], [], [], max(0.0, until - time.monotonic()))
    return os.read(fd, 65536) if ready else b""


def capture(fd: int, timeout: float = 10.0) -> Image.Image:
    """One frame: the header line, exactly its byte count, RGB565 big-endian (the sprite's order)."""
    while _read(fd, time.monotonic() + 0.05):  # whatever the log had in flight
        pass
    os.write(fd, b"shot\n")
    deadline = time.monotonic() + timeout
    buf = b""
    while b"[bb] SHOT " not in buf or not buf.split(b"[bb] SHOT ", 1)[1].count(b"\n"):
        chunk = _read(fd, deadline)
        if not chunk and time.monotonic() >= deadline:
            raise TimeoutError("the beaver did not answer 'shot'")
        buf += chunk
    header, rest = buf.split(b"[bb] SHOT ", 1)[1].split(b"\n", 1)
    width, height, size = (int(v) for v in header.split())
    while len(rest) < size:
        chunk = _read(fd, deadline)
        if not chunk and time.monotonic() >= deadline:
            raise TimeoutError(f"frame cut short: {len(rest)} of {size} bytes")
        rest += chunk
    raw = rest[:size]
    pixels = bytearray(width * height * 3)
    for i in range(width * height):
        v = (raw[2 * i] << 8) | raw[2 * i + 1]
        r, g, b = (v >> 11) & 31, (v >> 5) & 63, v & 31
        pixels[3 * i:3 * i + 3] = bytes(((r * 527 + 23) >> 6, (g * 259 + 33) >> 6, (b * 527 + 23) >> 6))
    return Image.frombytes("RGB", (width, height), bytes(pixels))


def main() -> None:
    out = Path(sys.argv[1] if len(sys.argv) > 1 else "shot.png")
    fd = open_port(sys.argv[2] if len(sys.argv) > 2 else None)
    try:
        capture(fd).save(out, optimize=True)
    finally:
        os.close(fd)
    print(out)


if __name__ == "__main__":
    main()
