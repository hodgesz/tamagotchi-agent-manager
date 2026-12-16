"""Log the beaver's USB serial output to a file without resetting it (HUPCL off), with timestamps. A restart drops the
USB port; the log notes it and opens the port again when it comes back.

    /usr/bin/python3 scripts/serial_log.py SECONDS OUTFILE
"""
import glob, os, select, sys, termios, time, tty
seconds, out = float(sys.argv[1]), sys.argv[2]


def open_port():
    ports = glob.glob("/dev/cu.usbmodem*")
    if not ports:
        return None
    fd = os.open(ports[0], os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    a = termios.tcgetattr(fd); a[2] &= ~termios.HUPCL; termios.tcsetattr(fd, termios.TCSANOW, a); tty.setraw(fd)
    a = termios.tcgetattr(fd); a[2] &= ~termios.HUPCL; a[4] = a[5] = termios.B115200; termios.tcsetattr(fd, termios.TCSANOW, a)
    return fd


start, buf, fd = time.time(), b"", None
with open(out, "w") as log:
    while time.time() - start < seconds:
        if fd is None:
            try:
                fd = open_port()
            except OSError:
                fd = None
            if fd is None:
                time.sleep(0.5)
                continue
            log.write(f"{time.strftime('%H:%M:%S')}  (port open)\n"); log.flush()
        if not select.select([fd], [], [], 0.5)[0]:
            continue
        try:
            data = os.read(fd, 8192)
            if not data:
                raise OSError("no data")
            buf += data
        except (BlockingIOError, OSError):
            log.write(f"{time.strftime('%H:%M:%S')}  (port closed)\n"); log.flush()
            os.close(fd); fd = None
            continue
        *lines, buf = buf.split(b"\n")
        for line in lines:
            text = line.decode(errors="replace").rstrip()
            if text:
                log.write(f"{time.strftime('%H:%M:%S')}  {text}\n")
        log.flush()
if fd is not None:
    os.close(fd)
