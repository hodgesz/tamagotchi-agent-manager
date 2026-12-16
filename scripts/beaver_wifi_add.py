#!/usr/bin/env python3
"""Add a Wi-Fi network to the beaver over USB. Run it yourself in Terminal:

    /usr/bin/python3 scripts/beaver_wifi_add.py

It asks for the network name and the password. The password is typed hidden, is sent only to the device on the USB
cable (the firmware's `wifi add` console command) and is never printed or saved anywhere else.
The beaver joins 2.4 GHz networks only.
"""
import argparse
import getpass
import glob
import os
import select
import sys
import termios
import time
import tty
import warnings

FIRMWARE = b"busy-beaver firmware"


def quoted(value: str) -> str:
    # The firmware console reads "..." arguments, with \" and \\ as escapes.
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def choose_port() -> str:
    parser = argparse.ArgumentParser(description="Add a Wi-Fi network to Busy Beaver over USB.", allow_abbrev=False)
    parser.add_argument("--port", help="USB serial port, for example /dev/cu.usbmodem1234")
    args = parser.parse_args()
    ports = sorted(glob.glob("/dev/cu.usbmodem*"))
    if not ports:
        sys.exit("No /dev/cu.usbmodem* ports found. Plug in the beaver with a data cable and try again.")
    if args.port is None and len(ports) > 1:
        parser.error("Choose the beaver with --port. Available ports: " + ", ".join(ports))
    if args.port is not None and args.port not in ports:
        parser.error("Unknown --port. Available ports: " + ", ".join(ports))
    return args.port or ports[0]


def configure(fd: int) -> None:
    # HUPCL off before anything else: with it, opening or closing the port resets the beaver and the command is
    # lost while it boots (Dec 4: a cafe's network was never saved).
    attrs = termios.tcgetattr(fd)
    attrs[2] &= ~termios.HUPCL
    termios.tcsetattr(fd, termios.TCSANOW, attrs)
    tty.setraw(fd)
    attrs = termios.tcgetattr(fd)
    attrs[2] &= ~termios.HUPCL
    attrs[4] = attrs[5] = termios.B115200
    termios.tcsetattr(fd, termios.TCSANOW, attrs)
    time.sleep(1.0)


def command(fd: int, data: bytes):
    # Only complete lines after this command count. A previous monitor may have left a show reply queued (Dec 15).
    termios.tcflush(fd, termios.TCIFLUSH)
    if os.write(fd, data) != len(data):
        sys.exit("Could not write the full command to the USB port.")
    end = time.monotonic() + 2
    pending = b""
    while time.monotonic() < end:
        if not select.select([fd], [], [], max(0, end - time.monotonic()))[0]:
            return
        try:
            chunk = os.read(fd, 4096)
        except BlockingIOError:
            continue
        if not chunk:
            return
        lines = (pending + chunk).split(b"\n")
        pending = lines.pop()
        for line in lines:
            yield line.rstrip(b"\r")
        if len(pending) > 4096:
            return


def main() -> None:
    port = choose_port()
    print(f"Checking {port}")
    fd = os.open(port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    try:
        configure(fd)
        if FIRMWARE not in command(fd, b"show\n"):
            sys.exit(f"{port} did not identify itself as Busy Beaver. No password was sent.")

        ssid = input("Wi-Fi network name (exactly as it appears): ").strip()
        if not ssid:
            sys.exit("No network name given. No password was sent.")
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)  # never fall back to echoed input
            try:
                password = getpass.getpass("Wi-Fi password (hidden): ")
            except getpass.GetPassWarning:
                sys.exit("Cannot hide the password. Run this in Terminal.")

        # Never print arbitrary serial output, even if the port echoes the escaped password (Dec 15).
        for line in command(fd, f"wifi add {quoted(ssid)} {quoted(password)}\n".encode()):
            if line in (b"[bb] Wi-Fi network added", b"[bb] Wi-Fi network updated"):
                print(f"Saved on the beaver: {ssid}")
                return
            if line in (b"[bb] invalid SSID or Wi-Fi password length", b"[bb] Wi-Fi list full", b"[bb] NVS write failed"):
                sys.exit("The beaver refused it: " + line[5:].decode())
        sys.exit("No confirmation from the beaver. Check with 'wifi list'.")
    finally:
        os.close(fd)


if __name__ == "__main__":
    main()
