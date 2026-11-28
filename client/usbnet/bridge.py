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
TRACE = bool(os.environ.get("USBNET_TRACE"))
T0 = time.monotonic()


def trace(direction: str, data: bytes) -> None:
    if TRACE:
        print(f"{time.monotonic() - T0:8.3f} {direction} {data.hex(' ')}", file=sys.stderr)


def collapse_repeats(data: bytes) -> bytes:
    """If ``data`` is one short unit repeated (a tool's retries merged by the pty), return a single unit."""
    n = len(data)
    for size in range(1, n // 2 + 1):
        if n % size == 0 and data[:size] * (n // size) == data:
            return data[:size]
    return data


def pty_baud(fd: int) -> int | None:
    try:
        ospeed = termios.tcgetattr(fd)[5]
    except termios.error:
        return None
    return SPEEDS.get(ospeed, ospeed if ospeed > 50 else None)


def run_bridge(url: str, baud: int, link: str, name: str, reset_on_write: bool = False, ready=None, stop=None) -> int:
    holder = [serial.serial_for_url(url, baudrate=baud, timeout=0.1)]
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

    stop = stop or threading.Event()
    print(f"{name}: {url} <-> {slave_path} (also {link}) @ {baud}. Ctrl-C to stop.", file=sys.stderr)

    reconnecting = threading.Event()

    def remote_to_pty():
        while not stop.is_set():
            if reconnecting.is_set():
                time.sleep(0.02)
                continue
            ser = holder[0]
            try:
                data = ser.read(ser.in_waiting or 1)
            except (serial.SerialException, OSError, AttributeError, TypeError) as e:
                if reconnecting.is_set() or not ser.is_open:
                    continue
                print(f"remote closed: {e}", file=sys.stderr)
                stop.set()
                return
            if data:
                trace("<-", data)
                try:
                    os.write(master, data)
                except OSError:
                    pass

    def pty_to_remote():
        current = baud
        last_check = 0.0
        last_write = 0.0
        while not stop.is_set():
            r, _, _ = select.select([master], [], [], 0.2)
            if r:
                try:
                    data = os.read(master, 4096)
                except OSError:
                    data = b""
                if data:
                    trace("pty", data)
                    now = time.monotonic()
                    if reset_on_write and now - last_write > 2.0:
                        # A tool has started talking after a quiet spell: reset the board first, the way a local
                        # port's DTR toggle on open would (Arduino bootloaders, ESP boards). Opening an RFC2217
                        # session makes the gateway's server run the reset sequence locally, so reconnect.
                        reconnecting.set()
                        try:
                            holder[0].close()
                            holder[0] = serial.serial_for_url(url, baudrate=current, timeout=0.1)
                            # Let the reset finish and the bootloader start.
                            time.sleep(0.3)
                            holder[0].reset_input_buffer()
                            # While we held the line the tool kept retrying (avrdude: sync, drain 250 ms, sync,
                            # drain, sync and wait). Forward only its latest write: forwarding every retry gets
                            # one reply per retry, the tool has already drained past the early ones, and every
                            # later reply arrives one step out ("expect=0x10, resp=0x04").
                            while select.select([master], [], [], 0)[0]:
                                try:
                                    newer = os.read(master, 4096)
                                except OSError:
                                    break
                                if not newer:
                                    break
                                data = newer
                            # The pty merges back-to-back writes, so the latest read can hold several retries.
                            data = collapse_repeats(data)
                        finally:
                            reconnecting.clear()
                        print("reset board (tool started talking)", file=sys.stderr)
                        now = time.monotonic()
                    last_write = now
                    trace("->", data)
                    holder[0].write(data)
            now = time.monotonic()
            if now - last_check > 0.5:
                last_check = now
                b = pty_baud(slave)
                if b and b != current:
                    holder[0].baudrate = current = b
                    print(f"baud -> {b}", file=sys.stderr)

    threads = [threading.Thread(target=f, daemon=True) for f in (remote_to_pty, pty_to_remote)]
    for t in threads:
        t.start()
    if ready is not None:
        ready.set()
    if threading.current_thread() is threading.main_thread():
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
        holder[0].close()
    return 0
