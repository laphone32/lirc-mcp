"""Fixtures: a fake LIRC device, a fake sysfs tree and an in-process server.

Run from the repository root:
  uv run --extra dev pytest
Tests marked "hw" run only against a real device, see test_hw.py.
"""

import asyncio
import os
import pty
import select
import struct
import threading
import tty

import pytest

from lirc_mcp import lirc_dev, server

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.join(os.path.dirname(HERE), "src")

NEC = [9000, 4500, 560, 560, 560, 1690, 560]


def _open_pty():
    master, slave = pty.openpty()
    tty.setraw(master)
    tty.setraw(slave)
    return master, slave, os.ttyname(slave)


class FakeLirc:
    """A PTY standing in for /dev/lircN; the ioctls are answered in Python."""

    def __init__(self, monkeypatch):
        self.master, self._slave, self.path = _open_pty()
        self.features = (
            lirc_dev.CAN_SEND_PULSE
            | lirc_dev.CAN_SET_SEND_CARRIER
            | lirc_dev.CAN_REC_MODE2
        )
        self.carrier = None
        self.rec_mode = None
        self.measure_history = []
        monkeypatch.setattr(lirc_dev, "ioctl", self._ioctl)
        # the PTY is not in sysfs: answer for it there too
        node = os.path.realpath(self.path)
        rdev = os.stat(node).st_rdev
        self.numbers = (os.major(rdev), os.minor(rdev))
        self.location = "/sys/devices/fake"
        self._fake_sysfs(monkeypatch, node, "is_lirc_node", lambda: True)
        self._fake_sysfs(monkeypatch, node, "sysfs_dev", lambda: self.numbers)
        self._fake_sysfs(
            monkeypatch, node, "sysfs_location", lambda: self.location
        )

    @staticmethod
    def _fake_sysfs(monkeypatch, node, name, answer):
        real = getattr(server, name)
        monkeypatch.setattr(
            server, name, lambda p: answer() if p == node else real(p)
        )

    def _ioctl(self, fd, request, arg, mutate=False):
        del fd, mutate
        if request == lirc_dev.LIRC_GET_FEATURES:
            arg[0] = self.features
        elif request == lirc_dev.LIRC_GET_REC_RESOLUTION:
            arg[0] = 21
        elif request == lirc_dev.LIRC_GET_REC_TIMEOUT:
            arg[0] = 40000
        elif request in (
            lirc_dev.LIRC_GET_MIN_TIMEOUT,
            lirc_dev.LIRC_GET_MAX_TIMEOUT,
        ):
            arg[0] = 1
        elif request == lirc_dev.LIRC_SET_REC_MODE:
            self.rec_mode = struct.unpack("I", arg)[0]
        elif request == lirc_dev.LIRC_SET_SEND_MODE:
            pass
        elif request == lirc_dev.LIRC_SET_SEND_CARRIER:
            self.carrier = struct.unpack("I", arg)[0]
        elif request == lirc_dev.LIRC_SET_MEASURE_CARRIER_MODE:
            self.measure_history.append(struct.unpack("I", arg)[0])
        else:
            raise OSError(25, "Inappropriate ioctl for device")
        return 0

    @staticmethod
    def samples(
        burst, timeout_marker=True, split_first_pulse=True, carrier=None
    ):
        """Encodes a burst like the kernel: leading space, ..., timeout."""
        out = [lirc_dev.MODE2_SPACE << 24 | 50000]  # must be dropped
        for i, value in enumerate(burst):
            kind = lirc_dev.MODE2_PULSE if i % 2 == 0 else lirc_dev.MODE2_SPACE
            out.append(kind << 24 | value)
        if split_first_pulse:  # 9000 arrives as 9000 + 0: must be merged
            out.insert(2, lirc_dev.MODE2_PULSE << 24 | 0)
        if carrier:
            out.append(lirc_dev.MODE2_FREQUENCY << 24 | carrier)
        if timeout_marker:
            out.append(lirc_dev.MODE2_TIMEOUT << 24 | 40000)
        return b"".join(struct.pack("I", s) for s in out)

    def press(self, burst=None, delay=0.0, **kwargs):
        """Emits a burst now, or after delay seconds (from a timer thread)."""
        data = self.samples(burst or NEC, **kwargs)
        if delay:
            threading.Timer(delay, os.write, (self.master, data)).start()
        else:
            os.write(self.master, data)

    def sent(self, quiet=0.1):
        """Returns the u32 values transmitted so far.

        A PTY passes data on asynchronously, so one read may miss the latest
        writes: reads until nothing more arrives for quiet seconds.
        """
        data = b""
        while select.select([self.master], [], [], quiet)[0]:
            data += os.read(self.master, 65536)
        return [v for (v,) in struct.iter_unpack("I", data)]

    def close(self):
        """Closes both PTY ends."""
        for fd in (self.master, self._slave):
            os.close(fd)


@pytest.fixture(name="lirc")
def fixture_lirc(monkeypatch):
    """A fake LIRC device."""
    dev = FakeLirc(monkeypatch)
    yield dev
    dev.close()


@pytest.fixture(name="capture_dir")
def fixture_capture_dir(tmp_path):
    """The capture directory."""
    return str(tmp_path / "work" / "captures")


class Client:
    """Calls the server's tools in-process."""

    def __init__(self, specs, capture_dir, log_path=None):
        self.server = server.build_server(
            server.load_devices(specs), capture_dir, server.AuditLog(log_path)
        )

    def __call__(self, tool, **arguments):
        """Calls a tool; returns its structured result."""
        result = asyncio.run(self.server.call_tool(tool, arguments))
        assert not result.is_error
        return result.structured_content

    def error(self, tool, **arguments):
        """Calls a tool that must fail; returns the error message."""
        # pylint: disable-next=import-outside-toplevel
        from mcp.server.mcpserver.exceptions import ToolError

        with pytest.raises(ToolError) as info:
            asyncio.run(self.server.call_tool(tool, arguments))
        return str(info.value)


@pytest.fixture(name="make_client")
def fixture_make_client(capture_dir):
    """Returns a factory: make_client(*specs) -> in-process server client."""
    # its parent must exist; the directory itself may not
    os.makedirs(os.path.dirname(capture_dir), exist_ok=True)
    return lambda *specs: Client(specs, capture_dir)


@pytest.fixture(name="fake_sysfs")
def fixture_fake_sysfs(tmp_path, monkeypatch):
    """A sysfs tree with the Irdroid bound to the kernel ir_toy driver."""
    root = tmp_path / "sys"
    usb = root / "devices" / "usb3" / "3-1"
    files = {
        usb / "idVendor": "04d8",
        usb / "idProduct": "f58b",
        usb / "serial": "352",
        usb / "manufacturer": "Hardware Group LTD",
        usb / "product": "USB Infrared Transceiver",
        usb / "3-1:1.0" / "bInterfaceClass": "02",
        usb / "3-1:1.0" / "bInterfaceNumber": "00",
        usb / "3-1:1.1" / "bInterfaceClass": "0a",
        usb / "3-1:1.1" / "bInterfaceNumber": "01",
    }
    for path, text in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text + "\n")
    rc = usb / "3-1:1.1" / "rc" / "rc1"
    (rc / "lirc0").mkdir(parents=True)
    (rc / "lirc0" / "dev").write_text("237:0\n")
    (rc / "input66" / "event5").mkdir(parents=True)
    (root / "drivers" / "ir_toy").mkdir(parents=True)
    (usb / "3-1:1.1" / "driver").symlink_to(root / "drivers" / "ir_toy")
    links = {
        root / "class" / "lirc" / "lirc0": rc / "lirc0",
        root / "class" / "input" / "event5": rc / "input66" / "event5",
        root / "bus" / "usb" / "devices" / "3-1": usb,
    }
    for link, target in links.items():
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(target)
    (root / "class" / "tty").mkdir()
    monkeypatch.setattr(server, "SYSFS_CLASS", str(root / "class"))
    monkeypatch.setattr(
        server, "SYSFS_USB_DEVICES", str(root / "bus" / "usb" / "devices")
    )
    return root
