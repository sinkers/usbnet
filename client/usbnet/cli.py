"""usbnet: use USB serial devices plugged into a usbnet gateway (a Raspberry Pi) from this machine.

    usbnet ls                       list devices on the gateway
    usbnet url esp32                print the rfc2217:// URL (for pyserial, esptool, PlatformIO, ...)
    usbnet monitor esp32 -b 115200  interactive serial monitor
    usbnet reset esp32              reset the board (pulse RTS/EN), e.g. to see its boot log in a monitor
    usbnet run uno -- arduino-cli upload -p {port} -b arduino:avr:uno Blink   any tool that needs a port path
    usbnet tty esp32                make a local pseudo-terminal (e.g. /tmp/usbnet/esp32) for tools that need a tty
    usbnet esptool esp32 -- flash-id          run esptool against the device
    usbnet launcher left 500        USB missile launcher: up/down/left/right [ms], fire, stop, led on|off
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import urllib.error
import urllib.request

DEFAULT_HOST = "printpi.local"
API_PORT = 3241


class UsbnetError(Exception):
    pass


def gateway_host(arg: str | None) -> str:
    return arg or os.environ.get("USBNET_HOST") or DEFAULT_HOST


def launcher_action(host: str, action: str, ms: int | None = None, on: bool | None = None) -> dict:
    q = []
    if ms is not None:
        q.append(f"ms={ms}")
    if on is not None:
        q.append(f"on={int(on)}")
    url = f"http://{host}:{API_PORT}/launcher/{action}" + ("?" + "&".join(q) if q else "")
    req = urllib.request.Request(url, method="POST", data=b"")
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        try:
            msg = json.load(e).get("error", str(e))
        except ValueError:
            msg = str(e)
        raise UsbnetError(msg) from e
    except (urllib.error.URLError, OSError) as e:
        raise UsbnetError(f"cannot reach usbnet gateway at {url}: {e}") from e


def fetch_devices(host: str, timeout: float = 5.0) -> list[dict]:
    url = f"http://{host}:{API_PORT}/devices"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return json.load(r)["devices"]
    except (urllib.error.URLError, OSError) as e:
        raise UsbnetError(f"cannot reach usbnet gateway at {url}: {e}. Set --host or USBNET_HOST.") from e


def find_device(devices: list[dict], query: str) -> dict:
    """Match by exact name, then unique prefix, then unique substring of name/product/serial."""
    q = query.lower()
    for d in devices:
        if d["name"].lower() == q:
            return d
    for test in (lambda d: d["name"].lower().startswith(q),
                 lambda d: q in " ".join([d["name"], d.get("product", ""), d.get("serial", ""), d.get("key", "")]).lower()):
        hits = [d for d in devices if test(d)]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            raise UsbnetError(f"'{query}' matches several devices: {', '.join(d['name'] for d in hits)}")
    names = ", ".join(d["name"] for d in devices) or "none"
    raise UsbnetError(f"no device matching '{query}' (available: {names})")


def pick(devices: list[dict], query: str | None) -> dict:
    if query:
        return find_device(devices, query)
    if len(devices) == 1:
        return devices[0]
    if not devices:
        raise UsbnetError("no serial devices on the gateway")
    raise UsbnetError("several devices; name one: " + ", ".join(d["name"] for d in devices))


def format_table(devices: list[dict]) -> str:
    if not devices:
        return "no serial devices on the gateway"
    rows = [("NAME", "KIND", "URL", "USB ID", "PRODUCT", "SERIAL")]
    for d in devices:
        rows.append((d["name"], d.get("kind", "serial"), d["url"], f"{d['vid']}:{d['pid']}",
                     d.get("product", "")[:32], d.get("serial", "")))
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    return "\n".join("  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip() for r in rows)


def wants_reset(cmd: list[str]) -> bool:
    """Uploaders that reset the board with DTR on open locally: avrdude, and arduino-cli upload."""
    exe = os.path.basename(cmd[0]) if cmd else ""
    return exe.startswith("avrdude") or (exe == "arduino-cli" and "upload" in cmd[1:])


def esptool_cmd() -> list[str]:
    for exe in ("esptool", "esptool.py"):
        path = shutil.which(exe)
        if path:
            return [path]
    try:
        import esptool  # noqa: F401
        return [sys.executable, "-m", "esptool"]
    except ImportError:
        raise UsbnetError("esptool not found: pipx install esptool (or uv tool install esptool)")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="usbnet", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", help=f"gateway host (default: $USBNET_HOST or {DEFAULT_HOST})")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("ls", help="list devices")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("url", help="print a device's rfc2217:// URL")
    p.add_argument("device", nargs="?")

    p = sub.add_parser("monitor", help="interactive serial monitor (Ctrl-] to quit)")
    p.add_argument("device", nargs="?")
    p.add_argument("-b", "--baud", type=int, default=115200)

    p = sub.add_parser("reset", help="reset an ESP-style board by pulsing RTS (EN)")
    p.add_argument("device", nargs="?")

    p = sub.add_parser("tty", help="bridge a device to a local pseudo-terminal until Ctrl-C")
    p.add_argument("device", nargs="?")
    p.add_argument("-b", "--baud", type=int, default=115200)
    p.add_argument("--link", help="symlink path for the pty (default /tmp/usbnet/<name>)")
    p.add_argument("--reset-on-write", action="store_true",
                   help="reset the board when a tool starts talking after 2 s of quiet (for avrdude/arduino-cli uploads)")

    p = sub.add_parser("run", help="run a command with {port} replaced by a local pty bridged to the device: "
                                   "usbnet run <dev> -- arduino-cli upload -p {port} -b arduino:avr:uno sketch")
    p.add_argument("device", nargs="?")
    p.add_argument("-b", "--baud", type=int, default=115200)
    p.add_argument("--reset-on-write", action="store_true",
                   help="reset the board when the command starts talking after 2 s of quiet "
                        "(on automatically for avrdude and arduino-cli upload)")
    p.add_argument("args", nargs=argparse.REMAINDER)

    p = sub.add_parser("launcher", help="USB missile launcher: up/down/left/right [ms], fire, stop, led on|off")
    p.add_argument("action", choices=["up", "down", "left", "right", "fire", "stop", "led"])
    p.add_argument("value", nargs="?", help="milliseconds for moves (default 300), on/off for led")

    p = sub.add_parser("esptool", help="run esptool against a device: usbnet esptool <dev> -- <esptool args>")
    p.add_argument("device", nargs="?")
    p.add_argument("args", nargs=argparse.REMAINDER)

    a = ap.parse_args(argv)
    host = gateway_host(a.host)
    try:
        if a.cmd == "launcher":
            ms = on = None
            if a.action == "led":
                on = (a.value or "on").lower() not in ("off", "0", "false")
            elif a.value:
                ms = int(a.value)
            print(json.dumps(launcher_action(host, a.action, ms=ms, on=on)))
            return 0
        devices = fetch_devices(host)
        if a.cmd == "ls":
            print(json.dumps(devices, indent=2) if a.json else format_table(devices))
            return 0
        dev = pick([d for d in devices if d.get("kind", "serial") == "serial"], a.device)
        if a.cmd == "url":
            print(dev["url"])
            return 0
        if a.cmd == "monitor":
            print(f"--- {dev['name']} {dev['url']} @ {a.baud} (Ctrl-] quits)", file=sys.stderr)
            return subprocess.call([sys.executable, "-m", "serial.tools.miniterm", "--raw", "--eol", "LF",
                                    dev["url"], str(a.baud)])
        if a.cmd == "reset":
            import time
            import serial
            s = serial.serial_for_url(dev["url"], 115200, timeout=1)
            s.dtr = False
            s.rts = True
            time.sleep(0.2)
            s.rts = False
            s.close()
            print(f"reset {dev['name']}")
            return 0
        if a.cmd == "tty":
            from .bridge import run_bridge
            link = a.link or os.path.join("/tmp/usbnet", dev["name"])
            return run_bridge(dev["url"], a.baud, link, dev["name"], reset_on_write=a.reset_on_write)
        if a.cmd == "run":
            import threading
            from .bridge import run_bridge
            extra = list(a.args)
            # argparse.REMAINDER swallows options given after the device name; take ours back up to "--".
            ours = extra[:extra.index("--")] if "--" in extra else []
            extra = extra[len(ours):]
            for opt in ours:
                if opt == "--reset-on-write":
                    a.reset_on_write = True
                elif opt.startswith("-b") or opt.startswith("--baud"):
                    raise UsbnetError("put -b/--baud before the device name")
                else:
                    raise UsbnetError(f"unknown option {opt}")
            if extra[:1] == ["--"]:
                extra = extra[1:]
            if not extra:
                raise UsbnetError("nothing to run: usbnet run <dev> -- <command with {port}>")
            if wants_reset(extra):
                a.reset_on_write = True
            link = os.path.join("/tmp/usbnet", dev["name"])
            ready, stop = threading.Event(), threading.Event()
            t = threading.Thread(target=run_bridge, args=(dev["url"], a.baud, link, dev["name"]),
                                 kwargs={"reset_on_write": a.reset_on_write, "ready": ready, "stop": stop}, daemon=True)
            t.start()
            if not ready.wait(15):
                raise UsbnetError("bridge did not start")
            cmd = [x.replace("{port}", link) for x in extra]
            print("+ " + " ".join(cmd), file=sys.stderr)
            try:
                return subprocess.call(cmd)
            finally:
                stop.set()
                t.join(3)
        if a.cmd == "esptool":
            extra = a.args[1:] if a.args[:1] == ["--"] else a.args
            cmd = esptool_cmd() + ["--port", dev["url"]] + extra
            print("+ " + " ".join(cmd), file=sys.stderr)
            return subprocess.call(cmd)
    except UsbnetError as e:
        print(f"usbnet: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
