# usbnet

Use USB devices plugged into a Raspberry Pi from your Mac (or any Linux box) over the network.
First target: **serial devices** such as ESP32 boards and FTDI/CP210x/CH340 adapters: flash them, monitor them and talk to
them as if they were plugged into your laptop.

```
 ESP32 ──USB──▶ Raspberry Pi (gateway) ══ LAN ══▶ Mac
               usbnet-gw +                       usbnet ls / monitor / esptool / tty / reset
               esp_rfc2217_server per device     pyserial, esptool, PlatformIO speak rfc2217:// natively
               RFC2217 on :4001, :4002 …
               device list on :3241
```

## Why not just USB/IP?
macOS has no USB/IP client, and Apple no longer lets third-party software add a virtual USB host controller without kernel
extensions. Apps like Parallels only work in the other direction: they take a device that's *physically* on the Mac and pass it
into a VM. So usbnet bridges each device **class** to what macOS can consume natively:

| Class | Transport | On the Mac | Status |
|---|---|---|---|
| Serial (ESP32, USB-UART, GPS, ...) | RFC2217 via Espressif's `esp_rfc2217_server` | `rfc2217://` URL, serial monitor, local pty, esptool flashing | **working** |
| USB missile launcher (Dream Cheeky/Syntek `2123:1010`) | driven on the gateway, HTTP API | `usbnet launcher left 500`, `usbnet launcher fire` | **working** |
| Storage (USB sticks, SD readers) | SMB share of the mounted volume | Finder / `mount_smbfs` | planned |
| Anything else | USB/IP (Linux clients only) | Linux VM on the Mac | gateway shares them already |

Cameras stay local on the Pi and are streamed over HTTP instead.

## Quick start

### Gateway (the Pi)
Raspberry Pi OS / Debian with Python 3. From this repo:
```bash
make gateway HOST=pi@printpi.local      # rsyncs gateway/ to the Pi and runs install.sh with sudo
```
This installs `usbip`, esptool (for `esp_rfc2217_server`) in `/opt/usbnet-esp`, the `usbnet-gw` daemon and its systemd units, and creates `/etc/usbnet/`.

### Client (your Mac)
```bash
make client                             # = uv tool install --with esptool .
export USBNET_HOST=printpi.local        # default; set if your gateway is called something else
```

### Use it
```bash
usbnet ls
# NAME        KIND      URL                                           USB ID     PRODUCT                 SERIAL
# fuel-esp32  serial    rfc2217://printpi.local:4001?ign_set_control  0403:6001  FT232 Serial (UART) IC  A5069RR4
# launcher    launcher  http://printpi.local:3241/launcher            2123:1010  USB Missile Launcher

usbnet monitor fuel -b 115200          # interactive monitor (Ctrl-] quits); names match by prefix/substring
usbnet reset fuel                      # pulse EN to reboot the board (opening the port no longer resets it)
usbnet esptool fuel -- chip-id         # esptool with --port rfc2217://... filled in
usbnet esptool fuel -- write-flash 0x0 firmware.bin
usbnet url fuel                        # just the URL, for other tools
usbnet tty fuel                        # local pty at /tmp/usbnet/fuel-esp32 for screen/minicom/picocom
usbnet run arduino -- arduino-cli upload -p {port} -b arduino:avr:uno MySketch   # Arduino Uno upload

usbnet launcher left 500               # move for 500 ms (up/down/left/right, max 5000)
usbnet launcher fire                   # one shot (takes ~4 s)
usbnet launcher led on                 # / off
```

Other tools with the URL:
```bash
esptool --port 'rfc2217://printpi.local:4001?ign_set_control' flash-id
pio run -t upload --upload-port 'rfc2217://printpi.local:4001?ign_set_control'
python -c 'import serial; s = serial.serial_for_url("rfc2217://printpi.local:4001?ign_set_control", 115200); print(s.readline())'
```
`idf.py -p 'rfc2217://printpi.local:4001?ign_set_control' flash monitor` works too. Keep `?ign_set_control`: Espressif's
server doesn't acknowledge DTR/RTS changes, and without it pyserial times out on open ("timeout while waiting for option 'control'").

## How the gateway works
- `usbnet-gw` polls `/sys/class/tty` every 2 s for `ttyUSB*`/`ttyACM*` devices and reads their udev properties.
- Each device gets a **stable name** (chip + USB serial number, or chip + USB port path when the chip has no serial) and a **stable
  TCP port** starting at 4001. Both are remembered in `/var/lib/usbnet/state.json`, so a board keeps its port across replugs and reboots.
- It runs one `esp_rfc2217_server` per device on its port (opening the `/dev/serial/by-id` link), restarts it if it dies and stops it
  when the device goes. Espressif's server is used rather than ser2net because it performs the ESP bootloader reset (DTR/RTS timing)
  on the gateway; done across the network, esptool fails with "Wrong boot mode detected (0x8)". That was tested: ser2net failed,
  esp_rfc2217_server flashes fine.
- A Dream Cheeky/Syntek USB missile launcher is found through `/dev/hidraw*` and driven with HID output reports
  (`POST /launcher/<up|down|left|right|fire|stop|led>?ms=&on=`). Add its `vid:pid` to `exclude` so USB/IP leaves it alone.
- `GET http://<gateway>:3241/devices` returns the list as JSON; `/health` for monitoring.
- One client per device at a time.

### Configuration (`/etc/usbnet/`)
| File | Purpose |
|---|---|
| `names` | friendly names: `<serial-or-by-id-or-default-name> <name>`, e.g. `A5069RR4 fuel-esp32` |
| `exclude` | `vid:pid` per line to keep local: not published on RFC2217 or USB/IP (e.g. a 3D printer used by local OctoPrint) |
| `usbip-force` | `vid:pid` of serial devices to share over USB/IP instead of RFC2217 |

### Services
| Unit | Port | |
|---|---|---|
| `usbnet-gw` | 3241/tcp | device list + launcher API; supervises the RFC2217 servers |
| `esp_rfc2217_server` (children of usbnet-gw) | 4001+/tcp | RFC2217 per serial device |
| `usbipd` | 3240/tcp | USB/IP for non-serial devices; `usbip-autobind` skips hubs, cameras, serial and excluded devices |

Logs: `journalctl -u usbnet-gw`, `journalctl -t usbip-autobind`.

## ESP32 notes
- Boards with a USB-UART bridge (CP2102, CH340, CH9102, FT232) work best: the gateway's Espressif server resets them into the
  bootloader with DTR/RTS locally. Tested: ESP32-S3 behind an FT232R, `chip-id` and the flasher stub over the network.
- Opening the port does not reset the board (DTR/RTS stay put). Use `usbnet reset <name>` to reboot it and catch the boot log.
- Boards using the chip's **native USB** (ESP32-S2/S3/C3/C6 "USB-Serial/JTAG", `303a:1001`) re-enumerate during reset. The gateway
  keeps the same name/port when it comes back, but esptool may lose the connection mid-reset; use `--before usb_reset` or the
  UART port on dev kits that have both.
- The `tty` bridge can't carry DTR/RTS, so use `usbnet esptool` / the URL for flashing and the pty for monitoring.

## Tool compatibility (macOS client, tested 28 Nov 2026)
| Tool | How | Result |
|---|---|---|
| esptool 5.7 | `usbnet esptool` / `rfc2217://` URL | works: `chip-id`, flasher stub, `read-flash` 256 KB at 115200 and 460800 byte-identical |
| esptool at 921600 | `-b 921600` | **unreliable**: "Digest mismatch" on a 1 MB read, "Read more than expected" on a 256 KB read. Use the default 460800 |
| pyserial | `serial_for_url("rfc2217://...?ign_set_control")` | works |
| `arduino-cli upload` to an AVR (Uno R3) | `usbnet run <dev> -- arduino-cli upload -p {port} -b arduino:avr:uno <sketch>` | works: 3/3 uploads of a 2.2 KB sketch in 6.0-7.7 s, sketch confirmed running over serial |
| avrdude 6.3 write + verify | `usbnet run <dev> -- avrdude -c arduino -p atmega328p -P {port} -b 115200 -U flash:w:x.hex:i` | works: 5594 bytes written and verified in 5.4 s; signature read 3/3 |
| `arduino-cli monitor` / Arduino IDE serial monitor | `usbnet run <dev> -- arduino-cli monitor -p {port}` | **doesn't work**: it asks the pty for modem bits (`TIOCMGET`), which a pty doesn't have. Use `usbnet monitor` |
| screen, minicom, picocom | `usbnet tty <dev>` then open `/tmp/usbnet/<dev>` | not tested yet |

Opening an RFC2217 session to the gateway resets the board (pyserial asserts DTR on open and the server runs its reset
sequence), as a local USB port usually does.

## How AVR uploads work over the network
avrdude resets an Uno by toggling DTR when it opens the port, then expects the bootloader within about a second. A pty can't
carry DTR, so `usbnet run` does it for uploaders (avrdude, `arduino-cli upload`; `--reset-on-write` for anything else):

1. When the tool first writes after 2 s of quiet, the bridge holds the write and reconnects the RFC2217 session. Opening a
   session makes the gateway's server run the reset sequence on the Pi.
2. It waits 0.3 s for the bootloader, then forwards only the tool's **latest** write, collapsed to one copy if the pty merged
   several retries (`30 20 30 20` becomes `30 20`). Forwarding every held retry gets one reply per retry; avrdude has already
   drained its input past the early ones, and every later reply is one step out (`expect=0x10, resp=0x04`).
3. After that, bytes pass straight through.

`USBNET_TRACE=1` logs every byte in each direction with timestamps; that trace is how the off-by-one was found.

Restoring a full 32 KB flash dump fails at 0x7E80 because it includes the Optiboot bootloader (0x7E00-0x7FFF), which won't
overwrite itself. Write only the sketch region.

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
