"""Bridge an RFC2217 serial port to a local pseudo-terminal.

Tools that insist on a /dev/tty path (screen, minicom, picocom, serial monitors) can open the pty. Baud rate
changes made on the pty are passed through to the remote port. Modem lines (DTR/RTS) cannot be signalled
through a pty, so tools that reset boards with DTR/RTS (esptool) should use the rfc2217:// URL directly.
"""

from __future__ import annotations

import os
import select
import signal
import sys
import termios
import threading
import time
import tty

import serial  # pyserial


def _speed_map() -> dict[int, int]:
    """Map termios speed constants to baud rates (identical on macOS, encoded on Linux)."""
    m = {}
    for name in dir(termios):
        if name.startswith("B") and name[1:].isdigit():
            m[getattr(termios, name)] = int(name[1:])
    return m


SPEEDS = _speed_map()


def pty_baud(fd: int) -> int | None:
    try:
        ospeed = termios.tcgetattr(fd)[5]
    except termios.error:
        return None
    return SPEEDS.get(ospeed, ospeed if ospeed > 50 else None)


def run_bridge(url: str, baud: int, link: str, name: str) -> int:
    ser = serial.serial_for_url(url, baudrate=baud, timeout=0.1)
    master, slave = os.openpty()
    tty.setraw(slave)
    attrs = termios.tcgetattr(slave)
    speed = next((k for k, v in SPEEDS.items() if v == baud), None)
    if speed is not None:
        attrs[4] = attrs[5] = speed
        termios.tcsetattr(slave, termios.TCSANOW, attrs)
    slave_path = os.ttyname(slave)

    os.makedirs(os.path.dirname(link), exist_ok=True)
    try:
        os.unlink(link)
    except FileNotFoundError:
        pass
    os.symlink(slave_path, link)

    stop = threading.Event()
    print(f"{name}: {url} <-> {slave_path} (also {link}) @ {baud}. Ctrl-C to stop.", file=sys.stderr)

    def remote_to_pty():
        while not stop.is_set():
            try:
                data = ser.read(ser.in_waiting or 1)
            except (serial.SerialException, OSError) as e:
                print(f"remote closed: {e}", file=sys.stderr)
                stop.set()
                return
            if data:
                try:
                    os.write(master, data)
                except OSError:
                    pass

    def pty_to_remote():
        current = baud
        last_check = 0.0
        while not stop.is_set():
            r, _, _ = select.select([master], [], [], 0.2)
            if r:
                try:
                    data = os.read(master, 4096)
                except OSError:
                    data = b""
                if data:
                    ser.write(data)
            now = time.monotonic()
            if now - last_check > 0.5:
                last_check = now
                b = pty_baud(slave)
                if b and b != current:
                    ser.baudrate = current = b
                    print(f"baud -> {b}", file=sys.stderr)

    threads = [threading.Thread(target=f, daemon=True) for f in (remote_to_pty, pty_to_remote)]
    for t in threads:
        t.start()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    try:
        while not stop.is_set():
            time.sleep(0.2)
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        try:
            os.unlink(link)
        except OSError:
            pass
        ser.close()
    return 0
