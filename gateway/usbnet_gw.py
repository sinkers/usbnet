#!/usr/bin/env python3
"""usbnet gateway daemon.

Runs on the Raspberry Pi the USB devices are plugged into. It:

* watches for USB serial devices (ttyUSB*/ttyACM*: ESP32 boards, FTDI/CP210x/CH340 adapters, ...),
* gives each one a stable name and a stable TCP port (remembered across replugs and reboots),
* writes a ser2net config so every device is served as RFC2217 (serial over telnet, with baud/DTR/RTS control),
* answers ``GET /devices`` on an HTTP port so clients (the ``usbnet`` CLI) can find them.

Standard library only, so it runs on a stock Raspberry Pi OS install.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import subprocess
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
    "ser2net_conf": "/etc/usbnet/ser2net.yaml",
    "base_port": 4001,
    "http_port": 3241,
    "default_baud": 115200,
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
# Names, ports and ser2net config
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


def render_ser2net(devices: list[dict], default_baud: int) -> str:
    lines = [
        "%YAML 1.1",
        "---",
        "# Generated by usbnet-gw. Do not edit: changes are overwritten when devices come and go.",
        "# Names and exclusions live in /etc/usbnet/names and /etc/usbnet/exclude.",
        "define: &usbnet_generated usbnet-gw",  # ser2net rejects a document with no entries
        "",
    ]
    for d in sorted(devices, key=lambda x: x["port"]):
        alias = re.sub(r"[^A-Za-z0-9_-]", "_", d["name"])
        lines += [
            f"connection: &{alias}",
            f"  accepter: telnet(rfc2217),tcp,{d['port']}",
            "  enable: on",
            "  options:",
            "    kickolduser: true",
            "    max-connections: 1",
            f"  connector: serialdev,{d['path']},{default_baud}n81,local",
            "",
        ]
    return "\n".join(lines)


def reload_ser2net() -> None:
    subprocess.run(["systemctl", "reload-or-restart", "ser2net"], check=False)


# --------------------------------------------------------------------------------------------------
# Daemon
# --------------------------------------------------------------------------------------------------

class Gateway:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.conf_dir = Path(cfg["conf_dir"])
        self.state_file = Path(cfg["state_file"])
        self.ser2net_conf = Path(cfg["ser2net_conf"])
        self.lock = threading.Lock()
        self.current: list[dict] = []
        self.state = self._load_state()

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

    def poll_once(self) -> bool:
        names = parse_names(read_text(self.conf_dir / "names"))
        devices = assign(scan_devices(self.exclude()), self.state, names, self.cfg["base_port"])
        conf = render_ser2net(devices, self.cfg["default_baud"])
        changed = read_text(self.ser2net_conf) != conf
        with self.lock:
            before = {d["key"] for d in self.current}
            self.current = devices
        after = {d["key"] for d in devices}
        for k in after - before:
            d = next(x for x in devices if x["key"] == k)
            log.info("device added: %s port %d (%s %s, %s)", d["name"], d["port"], d["vid"], d["pid"], d["product"])
        for k in before - after:
            log.info("device removed: %s", k)
        if changed:
            self.ser2net_conf.parent.mkdir(parents=True, exist_ok=True)
            self.ser2net_conf.write_text(conf)
            self._save_state()
            reload_ser2net()
            log.info("ser2net config updated (%d device(s))", len(devices))
        elif after != before:
            self._save_state()
        return changed

    def snapshot(self) -> list[dict]:
        with self.lock:
            return [dict(d) for d in self.current]

    def run(self) -> None:
        self.poll_once()
        while True:
            time.sleep(self.cfg["poll_seconds"])
            try:
                self.poll_once()
            except Exception:  # keep serving even if one scan fails
                log.exception("scan failed")


def make_handler(gw: Gateway):
    class Handler(BaseHTTPRequestHandler):
        server_version = "usbnet-gw/0.1"

        def log_message(self, fmt, *args):  # quiet
            log.debug("http %s " + fmt, self.client_address[0], *args)

        def _json(self, code: int, body) -> None:
            data = json.dumps(body, indent=2).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            host = (self.headers.get("Host") or "").rsplit(":", 1)[0] or self.server.server_address[0]
            if self.path in ("/devices", "/devices/"):
                devs = gw.snapshot()
                for d in devs:
                    d["kind"] = "serial"
                    d["url"] = f"rfc2217://{host}:{d['port']}"
                self._json(200, {"devices": devs})
            elif self.path == "/health":
                self._json(200, {"ok": True, "devices": len(gw.snapshot())})
            else:
                self._json(404, {"error": "not found", "endpoints": ["/devices", "/health"]})

    return Handler


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--http-port", type=int, default=DEFAULTS["http_port"])
    ap.add_argument("--base-port", type=int, default=DEFAULTS["base_port"])
    ap.add_argument("--baud", type=int, default=DEFAULTS["default_baud"], help="initial baud before a client sets one")
    ap.add_argument("--once", action="store_true", help="scan once, write config, print devices and exit")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO, format="%(levelname)s %(message)s")
    cfg = {**DEFAULTS, "http_port": a.http_port, "base_port": a.base_port, "default_baud": a.baud}
    gw = Gateway(cfg)
    if a.once:
        gw.poll_once()
        print(json.dumps(gw.snapshot(), indent=2))
        return
    srv = ThreadingHTTPServer(("0.0.0.0", cfg["http_port"]), make_handler(gw))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    log.info("listening on :%d, serial ports from %d", cfg["http_port"], cfg["base_port"])
    gw.run()


if __name__ == "__main__":
    main()
