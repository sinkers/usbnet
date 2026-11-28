HOST ?= pi@printpi.local

.PHONY: test gateway client

test:
	uv run --with pytest --with pyserial pytest -q

# Copy gateway/ to the Pi and install or update it there.
gateway:
	rsync -a --delete gateway/ $(HOST):/tmp/usbnet-gateway/
	ssh $(HOST) 'sudo /tmp/usbnet-gateway/install.sh'

# Install the usbnet CLI on this machine (with esptool).
client:
	uv tool install --force --with esptool .
