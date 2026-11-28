import pytest
from usbnet import cli

DEVS = [
    {"name": "cp210x-0001", "product": "CP2102 USB to UART", "serial": "0001", "key": "k1",
     "url": "rfc2217://printpi.local:4001", "vid": "10c4", "pid": "ea60"},
    {"name": "fuel-esp32", "product": "FT232R USB UART", "serial": "A5069RR4", "key": "k2",
     "url": "rfc2217://printpi.local:4002", "vid": "0403", "pid": "6001"},
]


def test_exact_prefix_and_substring_match():
    assert cli.find_device(DEVS, "fuel-esp32")["serial"] == "A5069RR4"
    assert cli.find_device(DEVS, "cp")["name"] == "cp210x-0001"
    assert cli.find_device(DEVS, "a5069")["name"] == "fuel-esp32"


def test_ambiguous_and_missing():
    with pytest.raises(cli.UsbnetError, match="several"):
        cli.find_device(DEVS, "usb")
    with pytest.raises(cli.UsbnetError, match="no device"):
        cli.find_device(DEVS, "nope")


def test_pick_single_device_without_name():
    assert cli.pick(DEVS[:1], None)["name"] == "cp210x-0001"
    with pytest.raises(cli.UsbnetError):
        cli.pick(DEVS, None)


def test_table_lists_urls():
    t = cli.format_table(DEVS)
    assert "rfc2217://printpi.local:4002" in t and t.splitlines()[0].startswith("NAME")
    assert "KIND" in t.splitlines()[0]
