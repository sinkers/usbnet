# usbnet

Use USB devices plugged into a Raspberry Pi from your Mac (or any Linux box) over the network.
First target: **serial devices** such as ESP32 boards and FTDI/CP210x/CH340 adapters: flash them, monitor them and talk to
them as if they were plugged into your laptop.

```
 ESP32 ──USB──▶ Raspberry Pi (gateway) ══ LAN ══▶ Mac
               usbnet-gw + ser2net               usbnet ls / monitor / esptool / tty
               RFC2217 on :4001, :4002 …         pyserial, esptool, PlatformIO speak rfc2217:// natively
               device list on :3241
```

## Why not just USB/IP?
macOS has no USB/IP client, and Apple no longer lets third-party software add a virtual USB host controller without kernel
extensions. Apps like Parallels only work in the other direction: they take a device that's *physically* on the Mac and pass it
into a VM. So usbnet bridges each device **class** to what macOS can consume natively:

| Class | Transport | On the Mac | Status |
|---|---|---|---|
| Serial (ESP32, USB-UART, GPS, ...) | RFC2217 via ser2net | `rfc2217://` URL, serial monitor, local pty | **working** |
| Storage (USB sticks, SD readers) | SMB share of the mounted volume | Finder / `mount_smbfs` | planned |
| Anything else | USB/IP (Linux clients only) | Linux VM on the Mac | gateway shares them already |

Cameras stay local on the Pi and are streamed over HTTP instead.

## Quick start

### Gateway (the Pi)
Raspberry Pi OS / Debian with Python 3. From this repo:
```bash
make gateway HOST=pi@printpi.local      # rsyncs gateway/ to the Pi and runs install.sh with sudo
```
This installs `ser2net`, `usbip`, the `usbnet-gw` daemon and its systemd units, and creates `/etc/usbnet/`.

### Client (your Mac)
```bash
make client                             # = uv tool install --with esptool .
export USBNET_HOST=printpi.local        # default; set if your gateway is called something else
```

### Use it
```bash
usbnet ls
# NAME              URL                           USB ID     PRODUCT                 SERIAL
# ft232r-a5069rr4   rfc2217://printpi.local:4001  0403:6001  FT232R USB UART         A5069RR4

usbnet monitor ft232r -b 115200        # interactive monitor (Ctrl-] quits); names match by prefix/substring
usbnet esptool ft232r -- chip_id       # esptool with --port rfc2217://... filled in
usbnet esptool ft232r -- write_flash 0x0 firmware.bin
usbnet url ft232r                      # just the URL, for other tools
usbnet tty ft232r                      # local pty at /tmp/usbnet/ft232r for screen/minicom/picocom
```

Other tools with the URL:
```bash
esptool.py --port rfc2217://printpi.local:4001 flash_id
pio run -t upload --upload-port rfc2217://printpi.local:4001
python -c 'import serial; s = serial.serial_for_url("rfc2217://printpi.local:4001", 115200); print(s.readline())'
```
`idf.py -p rfc2217://printpi.local:4001 flash monitor` works too (ESP-IDF uses esptool/pyserial underneath).

## How the gateway works
- `usbnet-gw` polls `/sys/class/tty` every 2 s for `ttyUSB*`/`ttyACM*` devices and reads their udev properties.
- Each device gets a **stable name** (chip + USB serial number, or chip + USB port path when the chip has no serial) and a **stable
  TCP port** starting at 4001. Both are remembered in `/var/lib/usbnet/state.json`, so a board keeps its port across replugs and reboots.
- It writes `/etc/usbnet/ser2net.yaml` (one RFC2217 accepter per device, opening the `/dev/serial/by-id` link) and sends ser2net a
  SIGHUP, which keeps existing sessions open.
- `GET http://<gateway>:3241/devices` returns the list as JSON; `/health` for monitoring.
- One client per device at a time; a new connection kicks the old one (`kickolduser`).

### Configuration (`/etc/usbnet/`)
| File | Purpose |
|---|---|
| `names` | friendly names: `<serial-or-by-id-or-default-name> <name>`, e.g. `A5069RR4 fuel-esp32` |
| `exclude` | `vid:pid` per line to keep local: not published on RFC2217 or USB/IP (e.g. a 3D printer used by local OctoPrint) |
| `usbip-force` | `vid:pid` of serial devices to share over USB/IP instead of RFC2217 |
| `ser2net.yaml` | generated; don't edit |

### Services
| Unit | Port | |
|---|---|---|
| `usbnet-gw` | 3241/tcp | device list API; writes ser2net config |
| `ser2net` | 4001+/tcp | RFC2217 per serial device |
| `usbipd` | 3240/tcp | USB/IP for non-serial devices; `usbip-autobind` skips hubs, cameras, serial and excluded devices |

Logs: `journalctl -u usbnet-gw -u ser2net`, `journalctl -t usbip-autobind`.

## ESP32 notes
- Boards with a USB-UART bridge (CP2102, CH340, CH9102, FT232) work best: esptool resets them into the bootloader with DTR/RTS,
  which RFC2217 carries.
- Boards using the chip's **native USB** (ESP32-S2/S3/C3/C6 "USB-Serial/JTAG", `303a:1001`) re-enumerate during reset. The gateway
  keeps the same name/port when it comes back, but esptool may lose the connection mid-reset; use `--before usb_reset` or the
  UART port on dev kits that have both.
- The `tty` bridge can't carry DTR/RTS, so use `usbnet esptool` / the URL for flashing and the pty for monitoring.

## Security
RFC2217, the device API and USB/IP are **unauthenticated and unencrypted**. Run the gateway on a trusted LAN or tailnet only and
never port-forward 3240/3241/4001+. Anyone who can reach a port can reflash the board on it.

## Development
```bash
make test          # pytest via uv (gateway logic + client matching)
```
Layout: `gateway/` (daemon, installer, systemd units, udev rule), `client/usbnet/` (CLI + pty bridge), `tests/`.

## Roadmap
1. Serial over RFC2217 ✅
2. Storage: auto-mount USB drives on the gateway and publish each as an SMB share; `usbnet mount <name>` on the Mac
3. `usbnet reset <name>`: power-cycle a hub port with `uhubctl` to unwedge a board
4. Locks so two agents don't fight over a device; Tailscale-only listening

## Licence
MIT
