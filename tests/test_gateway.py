import usbnet_gw as g

CP2102 = """ID_VENDOR_ID=10c4
ID_MODEL_ID=ea60
ID_MODEL=CP2102_USB_to_UART_Bridge_Controller
ID_SERIAL_SHORT=0001
ID_USB_INTERFACE_NUM=00
ID_PATH=platform-fd500000.pcie-pci-0000:01:00.0-usb-0:1.4:1.0
"""
CH340_NO_SERIAL = """ID_VENDOR_ID=1a86
ID_MODEL_ID=7523
ID_MODEL=USB_Serial
ID_PATH=platform-fd500000.pcie-pci-0000:01:00.0-usb-0:1.2.3:1.0
"""


def dev(key, name, serial="", product="x"):
    return {"key": key, "default_name": name, "serial": serial, "product": product,
            "path": f"/dev/serial/by-id/{key}", "vid": "10c4", "pid": "ea60"}


def test_default_name_uses_serial():
    assert g.default_name(g.parse_udev_props(CP2102)) == "cp210x-0001"


def test_default_name_falls_back_to_usb_port():
    assert g.default_name(g.parse_udev_props(CH340_NO_SERIAL)) == "ch340-p1-2-3"


def test_default_name_unknown_chip_and_second_interface():
    p = {"ID_VENDOR_ID": "abcd", "ID_MODEL_ID": "0001", "ID_MODEL": "Fancy Board", "ID_SERIAL_SHORT": "XYZ12345678",
         "ID_USB_INTERFACE_NUM": "01"}
    assert g.default_name(p) == "fancy-board-12345678-if01"


def test_espressif_wildcard():
    assert g.chip_name("303a", "4001", "") == "esp32"
    assert g.chip_name("303a", "1001", "") == "esp32-usb"


def test_parse_id_list_ignores_comments_and_junk():
    text = "# header\n1A86:7523  # printer\n\nnot-an-id\n258a:0131\n"
    assert g.parse_id_list(text) == {"1a86:7523", "258a:0131"}


def test_assign_ports_are_stable_and_unique():
    state = {}
    a = g.assign([dev("a", "cp210x-0001"), dev("b", "ft232r-abc")], state, {}, 4001)
    assert [(d["name"], d["port"]) for d in a] == [("cp210x-0001", 4001), ("ft232r-abc", 4002)]
    # "a" unplugged, new device "c" must not take 4001; "a" returns to 4001.
    c = g.assign([dev("c", "ch340-p1")], state, {}, 4001)
    assert c[0]["port"] == 4003
    again = g.assign([dev("a", "cp210x-0001")], state, {}, 4001)
    assert again[0]["port"] == 4001


def test_assign_name_collision_gets_suffix():
    state = {}
    out = g.assign([dev("a", "esp32-x"), dev("b", "esp32-x")], state, {}, 4001)
    assert [d["name"] for d in out] == ["esp32-x", "esp32-x-2"]


def test_names_file_aliases_by_serial():
    names = g.parse_names("# c\nA5069RR4  Fuel ESP32\n")
    out = g.assign([dev("k", "ft232r-a5069rr4", serial="A5069RR4")], {}, names, 4001)
    assert out[0]["name"] == "fuel-esp32"


def test_server_cmd():
    assert g.server_cmd("/opt/x/esp_rfc2217_server", 4001, "/dev/serial/by-id/a") == \
        ["/opt/x/esp_rfc2217_server", "-p", "4001", "/dev/serial/by-id/a"]


def test_launcher_report_is_report0_plus_8_bytes():
    assert g.launcher_report(0x02, 0x10) == bytes([0, 0x02, 0x10, 0, 0, 0, 0, 0, 0])


def test_find_launcher(tmp_path):
    for n, hid in (("hidraw0", "0003:0000046D:0000C52B"), ("hidraw1", "0003:00002123:00001010")):
        (tmp_path / n / "device").mkdir(parents=True)
        (tmp_path / n / "device" / "uevent").write_text(f"DRIVER=hid-generic\nHID_ID={hid}\n")
    assert g.find_launcher(tmp_path) == "/dev/hidraw1"


def test_launcher_rejects_unknown_action(monkeypatch):
    l = g.Launcher()
    monkeypatch.setattr(l, "path", lambda: "/dev/null")
    monkeypatch.setattr(l, "_send", lambda *a: None)
    import pytest
    with pytest.raises(ValueError):
        l.run("dance")


def test_launcher_move_is_clamped(monkeypatch):
    l = g.Launcher()
    sent = []
    monkeypatch.setattr(l, "path", lambda: "/dev/null")
    monkeypatch.setattr(l, "_send", lambda p, *d: sent.append(d))
    monkeypatch.setattr(g.time, "sleep", lambda s: None)
    assert l.run("left", ms=99999) == {"action": "left", "ms": g.MAX_MOVE_MS}
    assert sent == [(0x02, 0x04), (0x02, 0x20)]
