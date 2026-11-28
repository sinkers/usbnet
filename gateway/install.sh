#!/bin/bash
# Install or update the usbnet gateway on a Raspberry Pi / Debian box. Run as root from the gateway/ directory:
#   sudo ./install.sh
# Or from your machine:  make gateway HOST=pi@printpi.local
set -euo pipefail
cd "$(dirname "$0")"
[[ $EUID -eq 0 ]] || { echo "run as root (sudo)"; exit 1; }

DEBIAN_FRONTEND=noninteractive apt-get install -y -qq usbip python3-venv >/dev/null
# Espressif's RFC2217 server (part of esptool) serves each serial device.
[[ -x /opt/usbnet-esp/bin/esp_rfc2217_server ]] || python3 -m venv /opt/usbnet-esp
/opt/usbnet-esp/bin/pip install -q --upgrade esptool

install -d /etc/usbnet /var/lib/usbnet
install -m 755 usbnet_gw.py /usr/local/sbin/usbnet-gw
install -m 755 usbip-autobind /usr/local/sbin/usbip-autobind

# Config files: create if missing, never overwrite the user's edits.
if [[ ! -f /etc/usbnet/exclude ]]; then
  if [[ -f /etc/usbip-share/exclude ]]; then cp /etc/usbip-share/exclude /etc/usbnet/exclude
  else cat > /etc/usbnet/exclude <<'E'
# vid:pid of USB devices to keep local on this machine: not shared over USB/IP or RFC2217.
# Hubs and cameras are always kept local automatically.
E
  fi
fi
[[ -f /etc/usbnet/names ]] || cat > /etc/usbnet/names <<'E'
# Friendly names for serial devices: <match> <name>
# <match> is the USB serial number, the /dev/serial/by-id link name, or the default name shown by `usbnet ls`.
# Example:
#   A5069RR4   fuel-esp32
E
[[ -f /etc/usbnet/usbip-force ]] || cat > /etc/usbnet/usbip-force <<'E'
# vid:pid of serial devices to share over USB/IP instead of RFC2217 (rarely needed).
E
# Old usbip-share location now points at the shared list.
if [[ -f /etc/usbip-share/exclude && ! -L /etc/usbip-share/exclude ]]; then
  mv /etc/usbip-share/exclude /etc/usbip-share/exclude.migrated
  ln -s /etc/usbnet/exclude /etc/usbip-share/exclude
fi

# Earlier versions used ser2net; it is no longer needed. Stop the old daemon first so it can't restart it.
systemctl stop usbnet-gw 2>/dev/null || true
if systemctl is-enabled -q ser2net 2>/dev/null; then systemctl disable -q --now ser2net; fi
rm -rf /etc/systemd/system/ser2net.service.d /etc/usbnet/ser2net.yaml

echo usbip_host > /etc/modules-load.d/usbip.conf
install -m 644 systemd/usbnet-gw.service systemd/usbipd.service systemd/usbip-bind@.service /etc/systemd/system/
install -m 644 udev/90-usbip-autobind.rules /etc/udev/rules.d/

systemctl daemon-reload
udevadm control --reload
systemctl enable -q usbipd usbnet-gw
systemctl restart usbipd usbnet-gw
sleep 2
systemctl --no-pager --lines=0 status usbipd usbnet-gw | grep -E '●|Active:'
curl -s localhost:3241/health; echo
