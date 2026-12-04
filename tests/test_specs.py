"""--device SPECs: parsing, pinning to USB identity, --resolve."""

import math
import os
import sys

import pytest

from lirc_mcp import server


@pytest.mark.parametrize(
    "spec, expected",
    [
        ("/dev/lirc0", (None, "/dev/lirc0", None, False)),
        ("/dev/lirc0:send", (None, "/dev/lirc0", None, True)),
        ("tv=/dev/lirc0:send", ("tv", "/dev/lirc0", None, True)),
        ("usb:04D8:f58b", (None, None, {"vid": "04d8", "pid": "f58b"}, False)),
        (
            "usb:04d8:f58b:send",
            (None, None, {"vid": "04d8", "pid": "f58b"}, True),
        ),
        (
            "a=usb:04d8:f58b:352:send",
            ("a", None, {"vid": "04d8", "pid": "f58b", "serial": "352"}, True),
        ),
    ],
)
def test_parse_spec(spec, expected):
    dev = server.parse_spec(spec)
    assert (dev["alias"], dev["path"], dev["match"], dev["allow_send"]) == (
        expected
    )


@pytest.mark.parametrize(
    "spec, message",
    [
        ("lirc0", "expected"),
        ("/dev/lirc0:write", "expected"),
        ("usb:04d8", "expected"),
        ("bad alias=/dev/lirc0", "alias may only contain"),
        ("=/dev/lirc0", "alias may only contain"),
    ],
)
def test_parse_spec_rejects(spec, message):
    with pytest.raises(server.SpecError, match=message):
        server.parse_spec(spec)


def test_format_spec_round_trip():
    for spec in ("a=/dev/lirc0", "a=usb:04d8:f58b:352:send"):
        dev = server.parse_spec(spec)
        assert server.format_spec("a", dev) == spec


def test_path_is_pinned_to_usb_identity(fake_sysfs):
    del fake_sysfs
    devices = server.load_devices(["/dev/lirc0:send"])
    # alias from the USB product name; renumbering cannot redirect it
    assert list(devices) == ["usb-infrared-transceiver"]
    dev = devices["usb-infrared-transceiver"]
    assert dev["path"] is None and dev["allow_send"]
    assert dev["match"] == {"vid": "04d8", "pid": "f58b", "serial": "352"}


def test_identical_devices_without_serial_keep_the_path(fake_sysfs):
    usb = fake_sysfs / "devices" / "usb3" / "3-1"
    (usb / "serial").unlink()
    twin = fake_sysfs / "devices" / "usb3" / "3-2"
    twin.mkdir()
    for name in ("idVendor", "idProduct", "manufacturer", "product"):
        (twin / name).write_text((usb / name).read_text())
    (twin / "rc" / "lirc1").mkdir(parents=True)
    (fake_sysfs / "class" / "lirc" / "lirc1").symlink_to(twin / "rc" / "lirc1")
    dev = server.load_devices(["/dev/lirc1"])["usb-infrared-transceiver"]
    assert dev["path"] == "/dev/lirc1" and dev["match"] is None
    assert "no unique USB identity" in dev["warning"]
    assert server.locate(dev)[0] == "/dev/lirc1"


def test_same_device_twice(fake_sysfs):
    del fake_sysfs
    with pytest.raises(server.SpecError, match="same device"):
        server.load_devices(["/dev/lirc0", "x=usb:04d8:f58b:352:send"])


def test_aliases_are_made_unique(fake_sysfs):
    del fake_sysfs
    devices = server.load_devices(["usb:dead:beef", "usb:dead:bee0"])
    assert list(devices) == ["lirc", "lirc-2"]


@pytest.mark.parametrize(
    "specs",
    [
        ["tv=usb:dead:beef", "tv=usb:dead:bee0"],
        ["tv=usb:dead:beef", "usb:dead:bee1", "tv=usb:dead:bee0:send"],
    ],
)
def test_duplicate_alias_is_rejected(specs):
    with pytest.raises(server.SpecError, match="alias 'tv' is given to more"):
        server.load_devices(specs)


def test_default_alias_yields_to_an_explicit_one():
    devices = server.load_devices(["usb:dead:beef", "lirc=usb:dead:bee0"])
    assert list(devices) == ["lirc-2", "lirc"]
    assert devices["lirc"]["match"]["pid"] == "bee0"


@pytest.mark.parametrize("serial", ["AB CD", "a:b", "send", "SEND"])
@pytest.mark.parametrize("suffix", ["", ":send"])
def test_unwritable_serial_is_not_pinned(fake_sysfs, serial, suffix):
    (fake_sysfs / "devices" / "usb3" / "3-1" / "serial").write_text(serial)
    dev = server.load_devices([f"ir=/dev/lirc0{suffix}"])["ir"]
    # the server still requires the serial; only the SPEC has to leave it out
    assert dev["match"]["serial"] == serial.lower()
    assert "cannot be written in a SPEC" in dev["warning"]
    again = server.parse_spec(server.format_spec("ir", dev))
    assert again["match"] == {"vid": "04d8", "pid": "f58b"}
    assert again["allow_send"] == bool(suffix)
    (fake_sysfs / "devices" / "usb3" / "3-1" / "serial").write_text("other")
    with pytest.raises(server.DeviceError, match="no LIRC device matches"):
        server.locate(dev)


def run_main(monkeypatch, *args):
    """Runs server.main() with args; returns its exit code."""
    monkeypatch.setattr(sys, "argv", ["lirc-mcp", *args])
    return server.main()


def test_resolve(monkeypatch, capsys, fake_sysfs):
    del fake_sysfs
    assert run_main(monkeypatch, "--resolve", "--device", "/dev/lirc0") == 0
    assert capsys.readouterr().out == (
        "usb-infrared-transceiver=usb:04d8:f58b:352\t"
        "usb-infrared-transceiver: Hardware Group LTD USB Infrared"
        " Transceiver [receive only]\n"
    )


@pytest.mark.parametrize(
    "spec, message",
    [
        ("/dev/lirc9", "/dev/lirc9 is not present"),
        ("/dev/null", "/dev/null is not a LIRC device"),
        ("usb:dead:beef", "no LIRC device matches"),
    ],
)
def test_resolve_rejects(monkeypatch, capsys, fake_sysfs, spec, message):
    del fake_sysfs
    assert run_main(monkeypatch, "--resolve", "--device", spec) == 1
    err = capsys.readouterr().err
    assert err.startswith("lirc-mcp: ") and message in err


def test_server_start_rejects_absent_path(monkeypatch, capsys, fake_sysfs):
    del fake_sysfs
    assert run_main(monkeypatch, "--device", "/dev/lirc9") == 1
    assert "not present" in capsys.readouterr().err


def test_device_is_required(monkeypatch):
    with pytest.raises(SystemExit):
        run_main(monkeypatch)


def test_clamp():
    assert server.clamp(5, 0, 1) == 1
    assert server.clamp(-5, 0, 1) == 0
    assert server.clamp("0.5", 0, 1) == 0.5
    assert server.clamp(math.nan, 0.1, 60) == 0.1
    assert server.clamp(math.inf, 0, 60) == 60


def test_resolve_path_must_be_a_char_device_under_dev(tmp_path):
    dev = {"path": str(tmp_path / "x"), "match": None}
    with pytest.raises(server.DeviceError, match="under /dev"):
        server.locate(dev)
    dev["path"] = "/dev/pts"  # a directory
    with pytest.raises(server.DeviceError, match="not a character device"):
        server.locate(dev)
    assert os.path.isdir("/dev/pts")


def test_sysfs_dev(fake_sysfs):
    del fake_sysfs
    assert server.sysfs_dev("/dev/lirc0") == (237, 0)
    assert server.sysfs_dev("/dev/lirc9") is None
    assert server.sysfs_dev("/tmp/lirc0") is None


def _twins(fake_sysfs):
    """Adds /dev/lirc1, identical to lirc0, both without a serial."""
    usb = fake_sysfs / "devices" / "usb3" / "3-1"
    (usb / "serial").unlink()
    twin = fake_sysfs / "devices" / "usb3" / "3-2"
    twin.mkdir()
    for name in ("idVendor", "idProduct", "manufacturer", "product"):
        (twin / name).write_text((usb / name).read_text())
    (twin / "rc" / "rc2" / "lirc1").mkdir(parents=True)
    link = fake_sysfs / "class" / "lirc" / "lirc1"
    link.symlink_to(twin / "rc" / "rc2" / "lirc1")
    return usb, twin, link


def test_location_ignores_rc_numbers(fake_sysfs):
    _, twin, _ = _twins(fake_sysfs)
    assert server.sysfs_location("/dev/lirc1") == os.path.realpath(twin)
    assert server.sysfs_location("/dev/lirc9") is None


def test_kept_path_refuses_a_twin_from_elsewhere(fake_sysfs):
    usb, _, link = _twins(fake_sysfs)
    dev = server.load_devices(["/dev/lirc1"])["usb-infrared-transceiver"]
    link.unlink()  # renumbered: the other twin is now /dev/lirc1
    link.symlink_to(usb / "3-1:1.1" / "rc" / "rc1" / "lirc0")
    with pytest.raises(server.DeviceError, match="not the device it was"):
        server.locate(dev)


def test_kept_path_refuses_another_model_in_the_same_place(fake_sysfs):
    _, twin, _ = _twins(fake_sysfs)
    dev = server.load_devices(["/dev/lirc1"])["usb-infrared-transceiver"]
    (twin / "idProduct").write_text("0001")
    with pytest.raises(server.DeviceError, match="not the device it was"):
        server.locate(dev)


def test_non_usb_path_is_pinned_to_its_location(lirc):
    dev = server.load_devices([lirc.path])["lirc"]
    assert "is not a USB device" in dev["warning"]
    server.locate(dev)
    lirc.location = "/sys/devices/elsewhere"
    with pytest.raises(server.DeviceError, match="not the device it was"):
        server.locate(dev)


@pytest.mark.parametrize("numbers", [None, (1, 3)])
def test_unverifiable_node_is_refused(make_client, lirc, numbers):
    client = make_client(f"ir={lirc.path}:send")
    lirc.numbers = numbers  # sysfs no longer vouches for the open node
    assert "no longer the expected device" in client.error(
        "ir_send", device="ir", timings_us=[560]
    )
    assert "no longer the expected device" in client.error(
        "ir_receive", device="ir", timeout=0.1
    )
    (listed,) = client("list_devices")["devices"]
    assert "no longer the expected device" in listed["error"]
    assert lirc.sent() == []


def test_device_swapped_during_open_is_refused(make_client, lirc, monkeypatch):
    client = make_client(f"ir={lirc.path}:send")
    real_open = os.open

    def swap_then_open(path, *args, **kwargs):
        if path == os.path.realpath(lirc.path):
            lirc.location = "/sys/devices/elsewhere"
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", swap_then_open)
    assert "no longer the expected device" in client.error(
        "ir_send", device="ir", timings_us=[560]
    )
    assert lirc.sent() == []


@pytest.mark.parametrize("resolve", [True, False])
def test_warnings_are_printed(monkeypatch, capsys, lirc, resolve):
    built = []

    class Server:
        """Stands in for the MCP server."""

        def run(self):
            """Does not serve."""

    monkeypatch.setattr(
        server, "build_server", lambda *a: built.append(a) or Server()
    )
    args = ["--device", lirc.path] + (["--resolve"] if resolve else [])
    assert run_main(monkeypatch, *args) == 0
    assert "warning: lirc: " in capsys.readouterr().err
    assert bool(built) != resolve
