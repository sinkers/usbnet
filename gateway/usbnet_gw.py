#!/usr/bin/env python3
"""usbnet gateway daemon.

Runs on the Raspberry Pi the USB devices are plugged into. It:

* watches for USB serial devices (ttyUSB*/ttyACM*: ESP32 boards, FTDI/CP210x/CH340 adapters, ...),
* gives each one a stable name and a stable TCP port (remembered across replugs and reboots),
* runs Espressif's RFC2217 server (esp_rfc2217_server) for each one, so it is reachable as ``rfc2217://`` with
  baud/DTR/RTS control and ESP bootloader resets that work over the network,
* drives a USB missile launcher, if one is plugged in, from ``POST /launcher/<action>``,
* answers ``GET /devices`` on an HTTP port so clients (the ``usbnet`` CLI) can find them.

Standard library only, so it runs on a stock Raspberry Pi OS install.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

log = logging.getLogger("usbnet-gw")

# Friendly chip names for common USB-serial bridges and boards, keyed by "vid:pid" or "vid:*".
KNOWN_CHIPS = {
    "10c4:ea60": "cp210x",
    "10c4:ea70": "cp2105",
    "0403:6001": "ft232r",
    "0403:6010": "ft2232",
    "0403:6011": "ft4232",
    "0403:6014": "ft232h",
    "0403:6015": "ft231x",
    "1a86:7523": "ch340",
    "1a86:5523": "ch341",
    "1a86:55d4": "ch9102",
    "1a86:55d3": "ch343",
    "303a:1001": "esp32-usb",
    "303a:*": "esp32",
    "2e8a:*": "rp2040",
    "2341:*": "arduino",
    "239a:*": "adafruit",
    "1366:*": "jlink",
    "0483:374b": "stlink",
}

DEFAULTS = {
    "conf_dir": "/etc/usbnet",
    "state_file": "/var/lib/usbnet/state.json",
    "rfc2217_server": "/opt/usbnet-esp/bin/esp_rfc2217_server",
    "base_port": 4001,
    "http_port": 3241,
    "poll_seconds": 2.0,
}


# --------------------------------------------------------------------------------------------------
# Config files
# --------------------------------------------------------------------------------------------------

def parse_id_list(text: str) -> set[str]:
    """Parse a file of ``vid:pid`` entries (one per line, ``#`` comments) into a lowercase set."""
    ids = set()
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        token = line.split()[0].lower()
        if re.fullmatch(r"[0-9a-f]{4}:[0-9a-f]{4}", token):
            ids.add(token)
    return ids


def parse_names(text: str) -> dict[str, str]:
    """Parse the names file: ``<match> <name>`` per line.

    ``<match>`` is compared against a device's serial number, its stable key (by-id/by-path link name)
    or its default name; the first line that matches wins.
    """
    names = {}
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) >= 2:
            names[parts[0]] = slug(" ".join(parts[1:]))
    return names


def read_text(path: Path) -> str:
    try:
        return path.read_text()
    except OSError:
        return ""


# --------------------------------------------------------------------------------------------------
# Device discovery
# --------------------------------------------------------------------------------------------------

def slug(text: str, limit: int = 24) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s[:limit].strip("-") or "dev"


def parse_udev_props(text: str) -> dict[str, str]:
    props = {}
    for line in text.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            props[k.strip()] = v.strip()
    return props


def udev_props(devnode: str) -> dict[str, str]:
    try:
        out = subprocess.run(["udevadm", "info", "-q", "property", "-n", devnode],
                             capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    return parse_udev_props(out)


def chip_name(vid: str, pid: str, model: str) -> str:
    key = f"{vid}:{pid}".lower()
    if key in KNOWN_CHIPS:
        return KNOWN_CHIPS[key]
    wild = f"{vid.lower()}:*"
    if wild in KNOWN_CHIPS:
        return KNOWN_CHIPS[wild]
    return slug(model or f"usb-{vid}-{pid}", 16)


def default_name(props: dict[str, str]) -> str:
    """A short readable name like ``cp210x-0001`` or ``ch340-p1-1-4``.

    Uses the USB serial number when there is one (follows the device to any port), otherwise the
    physical USB port path (follows the port).
    """
    base = chip_name(props.get("ID_VENDOR_ID", "0000"), props.get("ID_MODEL_ID", "0000"),
                     props.get("ID_MODEL", ""))
    serial = re.sub(r"[^A-Za-z0-9]", "", props.get("ID_SERIAL_SHORT", "")).lower()
    if serial:
        suffix = serial[-8:]
    else:
        path = props.get("ID_PATH", "")
        m = re.search(r"usb-0:([0-9.]+)", path)
        suffix = "p" + (m.group(1) if m else slug(path or "x", 10))
    name = f"{base}-{suffix}"
    iface = props.get("ID_USB_INTERFACE_NUM", "00")
    if iface not in ("", "00"):
        name += f"-if{iface}"
    return slug(name, 32)


def stable_link(devnode: str, dev_dir: Path = Path("/dev/serial")) -> str:
    """Return a /dev/serial/by-id (preferred) or by-path symlink that points at ``devnode``."""
    real = os.path.realpath(devnode)
    for sub in ("by-id", "by-path"):
        d = dev_dir / sub
        try:
            entries = sorted(d.iterdir())
        except OSError:
            continue
        for link in entries:
            if os.path.realpath(link) == real:
                return str(link)
    return devnode


def scan_devices(exclude: set[str]) -> list[dict]:
    """Find USB serial devices that should be published."""
    found = []
    for tty in sorted(Path("/sys/class/tty").glob("tty[UA][SC][BM]*")):  # ttyUSB*, ttyACM*
        devnode = f"/dev/{tty.name}"
        if not os.path.exists(devnode):
            continue
        p = udev_props(devnode)
        vid, pid = p.get("ID_VENDOR_ID", ""), p.get("ID_MODEL_ID", "")
        if not vid:
            continue
        vidpid = f"{vid}:{pid}".lower()
        if vidpid in exclude:
            log.debug("skip %s (%s): excluded", devnode, vidpid)
            continue
        link = stable_link(devnode)
        found.append({
            "tty": devnode,
            "path": link,
            "key": os.path.basename(link),
            "vid": vid.lower(),
            "pid": pid.lower(),
            "vendor": p.get("ID_VENDOR_FROM_DATABASE") or p.get("ID_VENDOR", ""),
            "product": p.get("ID_MODEL_FROM_DATABASE") or p.get("ID_MODEL", ""),
            "serial": p.get("ID_SERIAL_SHORT", ""),
            "usb_path": p.get("ID_PATH", ""),
            "default_name": default_name(p),
        })
    return found


# --------------------------------------------------------------------------------------------------
# Names and ports
# --------------------------------------------------------------------------------------------------

def assign(devices: list[dict], state: dict, names: dict[str, str], base_port: int) -> list[dict]:
    """Give each device a stable name and port, recording new ones in ``state`` (mutated)."""
    known = state.setdefault("devices", {})
    used_ports = {v["port"] for v in known.values()}
    used_names = {v["name"]: k for k, v in known.items()}
    out = []
    for d in devices:
        alias = None
        for match, name in names.items():
            if match in (d["serial"], d["key"], d["default_name"]):
                alias = name
                break
        rec = known.get(d["key"])
        if rec is None:
            port = base_port
            while port in used_ports:
                port += 1
            name = alias or d["default_name"]
            n, i = name, 2
            while n in used_names and used_names[n] != d["key"]:
                n, i = f"{name}-{i}", i + 1
            rec = {"name": n, "port": port, "first_seen": int(time.time())}
            known[d["key"]] = rec
            used_ports.add(port)
            used_names[n] = d["key"]
        elif alias and rec["name"] != alias:
            rec["name"] = alias
        rec["last_seen"] = int(time.time())
        rec["product"] = d["product"]
        out.append({**d, "name": rec["name"], "port": rec["port"]})
    return out


# --------------------------------------------------------------------------------------------------
# Serial servers: one esp_rfc2217_server process per device
# --------------------------------------------------------------------------------------------------
# Espressif's RFC2217 server (ships with esptool) is used instead of ser2net because it runs the ESP
# bootloader reset sequence (DTR/RTS timing) locally on the gateway. Over a network round trip that
# timing is too loose and esptool fails with "Wrong boot mode detected". For everything else it is a
# plain pyserial RFC2217 server, so monitors and other tools work the same.

def server_cmd(server: str, port: int, path: str) -> list[str]:
    return [server, "-p", str(port), path]


class SerialServers:
    def __init__(self, server: str):
        self.server = server
        self.procs: dict[str, subprocess.Popen] = {}
        self.retry_at: dict[str, float] = {}

    def sync(self, devices: list[dict]) -> None:
        want = {d["key"]: d for d in devices}
        for key in list(self.procs):
            if key not in want:
                self._stop(key)
        now = time.monotonic()
        for key, d in want.items():
            p = self.procs.get(key)
            if p is not None and p.poll() is None:
                continue
            if p is not None:
                log.warning("server for %s exited (%s), restarting", d["name"], p.returncode)
                self.procs.pop(key)
                self.retry_at[key] = now + 3
            if now < self.retry_at.get(key, 0):
                continue
            self.procs[key] = subprocess.Popen(server_cmd(self.server, d["port"], d["path"]),
                                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            log.info("serving %s on rfc2217 port %d", d["name"], d["port"])

    def _stop(self, key: str) -> None:
        p = self.procs.pop(key)
        if p.poll() is None:
            p.terminate()
            try:
                p.wait(5)
            except subprocess.TimeoutExpired:
                p.kill()

    def stop_all(self) -> None:
        for key in list(self.procs):
            self._stop(key)


# --------------------------------------------------------------------------------------------------
# USB missile launcher (Dream Cheeky / Syntek 2123:1010), driven through hidraw
# --------------------------------------------------------------------------------------------------

LAUNCHER_IDS = {("2123", "1010")}
LAUNCHER_MOVES = {"down": 0x01, "up": 0x02, "left": 0x04, "right": 0x08}
LAUNCHER_FIRE, LAUNCHER_STOP = 0x10, 0x20
MAX_MOVE_MS = 5000
FIRE_MS = 4000  # one shot: the spring winds, fires and resets in about 3-4 s


def launcher_report(*data: int) -> bytes:
    """hidraw output report: report number 0 then 8 data bytes."""
    return bytes([0]) + bytes(data) + bytes(8 - len(data))


def find_launcher(root: Path = Path("/sys/class/hidraw")) -> str | None:
    for dev in sorted(root.glob("hidraw*")):
        m = re.search(r"HID_ID=\w+:0000([0-9A-Fa-f]{4}):0000([0-9A-Fa-f]{4})", read_text(dev / "device" / "uevent"))
        if m and (m.group(1).lower(), m.group(2).lower()) in LAUNCHER_IDS:
            return f"/dev/{dev.name}"
    return None


class Launcher:
    def __init__(self):
        self.lock = threading.Lock()

    def path(self) -> str | None:
        return find_launcher()

    def _send(self, path: str, *data: int) -> None:
        fd = os.open(path, os.O_WRONLY)
        try:
            os.write(fd, launcher_report(*data))
        finally:
            os.close(fd)

    def run(self, action: str, ms: int | None = None, on: bool | None = None) -> dict:
        path = self.path()
        if not path:
            raise LookupError("no launcher plugged in")
        if not self.lock.acquire(timeout=0.5):
            raise RuntimeError("launcher busy")
        try:
            if action in LAUNCHER_MOVES:
                ms = max(10, min(int(ms or 300), MAX_MOVE_MS))
                self._send(path, 0x02, LAUNCHER_MOVES[action])
                time.sleep(ms / 1000)
                self._send(path, 0x02, LAUNCHER_STOP)
                return {"action": action, "ms": ms}
            if action == "fire":
                self._send(path, 0x02, LAUNCHER_FIRE)
                time.sleep(FIRE_MS / 1000)
                self._send(path, 0x02, LAUNCHER_STOP)
                return {"action": "fire"}
            if action == "stop":
                self._send(path, 0x02, LAUNCHER_STOP)
                return {"action": "stop"}
            if action == "led":
                self._send(path, 0x03, 1 if on else 0)
                return {"action": "led", "on": bool(on)}
            raise ValueError(f"unknown action {action!r}; use {', '.join([*LAUNCHER_MOVES, 'fire', 'stop', 'led'])}")
        finally:
            self.lock.release()


# --------------------------------------------------------------------------------------------------
# Daemon
# --------------------------------------------------------------------------------------------------

class Gateway:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.conf_dir = Path(cfg["conf_dir"])
        self.state_file = Path(cfg["state_file"])
        self.lock = threading.Lock()
        self.current: list[dict] = []
        self.state = self._load_state()
        self.servers = SerialServers(cfg["rfc2217_server"])
        self.launcher = Launcher()

    def _load_state(self) -> dict:
        try:
            return json.loads(self.state_file.read_text())
        except (OSError, ValueError):
            return {"devices": {}}

    def _save_state(self) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=2, sort_keys=True))
        tmp.replace(self.state_file)

    def exclude(self) -> set[str]:
        ids = parse_id_list(read_text(self.conf_dir / "exclude"))
        ids |= parse_id_list(read_text(Path("/etc/usbip-share/exclude")))  # legacy location
        return ids

    def poll_once(self) -> None:
        names = parse_names(read_text(self.conf_dir / "names"))
        devices = assign(scan_devices(self.exclude()), self.state, names, self.cfg["base_port"])
        with self.lock:
            before = {d["key"] for d in self.current}
            self.current = devices
        after = {d["key"] for d in devices}
        for k in after - before:
            d = next(x for x in devices if x["key"] == k)
            log.info("device added: %s port %d (%s:%s, %s)", d["name"], d["port"], d["vid"], d["pid"], d["product"])
        for k in before - after:
            log.info("device removed: %s", k)
        if after != before:
            self._save_state()
        self.servers.sync(devices)

    def snapshot(self, host: str) -> list[dict]:
        with self.lock:
            devs = [dict(d) for d in self.current]
        for d in devs:
            d["kind"] = "serial"
            d["url"] = f"rfc2217://{host}:{d['port']}?ign_set_control"
        lp = self.launcher.path()
        if lp:
            devs.append({"kind": "launcher", "name": "launcher", "path": lp, "vid": "2123", "pid": "1010",
                         "product": "USB Missile Launcher", "serial": "", "key": "launcher",
                         "url": f"http://{host}:{self.cfg['http_port']}/launcher"})
        return devs

    def run(self) -> None:
        try:
            while True:
                try:
                    self.poll_once()
                except Exception:  # keep serving even if one scan fails
                    log.exception("scan failed")
                time.sleep(self.cfg["poll_seconds"])
        finally:
            self.servers.stop_all()


def make_handler(gw: Gateway):
    class Handler(BaseHTTPRequestHandler):
        server_version = "usbnet-gw/0.2"

        def log_message(self, fmt, *args):  # quiet
            log.debug("http %s " + fmt, self.client_address[0], *args)

        def _json(self, code: int, body) -> None:
            data = json.dumps(body, indent=2).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _host(self) -> str:
            return (self.headers.get("Host") or "").rsplit(":", 1)[0] or self.server.server_address[0]

        def do_GET(self):
            path = self.path.split("?", 1)[0].rstrip("/")
            if path == "/devices":
                self._json(200, {"devices": gw.snapshot(self._host())})
            elif path == "/health":
                self._json(200, {"ok": True, "devices": len(gw.snapshot(self._host()))})
            else:
                self._json(404, {"error": "not found", "endpoints": ["GET /devices", "GET /health",
                                                                     "POST /launcher/<up|down|left|right|fire|stop|led>"]})

        def do_POST(self):
            from urllib.parse import parse_qs, urlsplit
            u = urlsplit(self.path)
            parts = [p for p in u.path.split("/") if p]
            if len(parts) != 2 or parts[0] != "launcher":
                self._json(404, {"error": "not found"})
                return
            q = {k: v[-1] for k, v in parse_qs(u.query).items()}
            try:
                ms = int(q["ms"]) if "ms" in q else None
                on = q.get("on", "1") not in ("0", "false", "off")
                self._json(200, gw.launcher.run(parts[1], ms=ms, on=on))
            except LookupError as e:
                self._json(404, {"error": str(e)})
            except RuntimeError as e:
                self._json(409, {"error": str(e)})
            except ValueError as e:
                self._json(400, {"error": str(e)})

    return Handler


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--http-port", type=int, default=DEFAULTS["http_port"])
    ap.add_argument("--base-port", type=int, default=DEFAULTS["base_port"])
    ap.add_argument("--server", default=DEFAULTS["rfc2217_server"], help="esp_rfc2217_server executable")
    ap.add_argument("--once", action="store_true", help="scan once, print devices and exit (no servers started)")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO, format="%(levelname)s %(message)s")
    cfg = {**DEFAULTS, "http_port": a.http_port, "base_port": a.base_port, "rfc2217_server": a.server}
    gw = Gateway(cfg)
    if a.once:
        names = parse_names(read_text(gw.conf_dir / "names"))
        print(json.dumps(assign(scan_devices(gw.exclude()), gw.state, names, cfg["base_port"]), indent=2))
        return
    srv = ThreadingHTTPServer(("0.0.0.0", cfg["http_port"]), make_handler(gw))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    log.info("listening on :%d, serial ports from %d", cfg["http_port"], cfg["base_port"])
    gw.run()


if __name__ == "__main__":
    main()
