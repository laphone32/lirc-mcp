"""Tests against a real kernel LIRC device (skipped unless one is given).

The kernel's loopback device receives what it sends, so the real ioctls,
reads and writes are exercised without any IR hardware:
  sudo modprobe rc-loopback          # creates a new /dev/lircN
  ls /sys/class/rc/*/lirc*           # find which; rc-loopback's rc device
  LIRC_MCP_TEST_DEVICE=/dev/lircN uv run --extra dev pytest -m hw
Remove it again with 'sudo modprobe -r rc-loopback'. A real transceiver works
too if it can hear itself (most cannot).
"""

import os
import threading

import pytest
from conftest import NEC, Client

from lirc_mcp import lirc_dev, server

DEVICE = os.environ.get("LIRC_MCP_TEST_DEVICE")
pytestmark = [
    pytest.mark.hw,
    pytest.mark.skipif(not DEVICE, reason="LIRC_MCP_TEST_DEVICE is not set"),
]


def _close_to(got, want):
    """Whether received timings match sent ones within receiver tolerance."""
    return len(got) == len(want) and all(
        abs(g - w) <= max(100, w // 10) for g, w in zip(got, want)
    )


def _send_later(*args, **kwargs):
    threading.Timer(0.2, lirc_dev.send, args, kwargs).start()


class _CarrierLog(lirc_dev.Receiver):
    """A Receiver that keeps every carrier report, not only the last one."""

    def __setattr__(self, name, value):
        if name == "carrier_hz" and value is not None:
            self.__dict__.setdefault("reports", []).append(value)
        super().__setattr__(name, value)


def test_features():
    info = lirc_dev.info(DEVICE, server.sysfs_dev(DEVICE).__eq__)
    assert "send-pulse" in info["feature_names"]
    assert "receive-mode2" in info["feature_names"]


def test_loopback():
    with lirc_dev.Receiver(DEVICE) as rx:
        _send_later(DEVICE, NEC, 38000)
        bursts = list(rx.bursts(3, first_only=True))
    assert bursts and _close_to(bursts[0], NEC), bursts


def test_measure_carrier():
    info = lirc_dev.info(DEVICE)
    if "measure-carrier" not in info["feature_names"]:
        pytest.skip("the device cannot measure the carrier")
    with _CarrierLog(DEVICE, measure_carrier=True) as rx:
        _send_later(DEVICE, NEC, 36000)
        list(rx.bursts(3, first_only=True))
    # Not just the last report: rc-loopback leaves the carrier flag set on the
    # silence it fakes after a burst, so its timeout (125000 µs by default)
    # arrives as a second "carrier" report.
    reports = getattr(rx, "reports", [])
    assert any(abs(r - 36000) < 2000 for r in reports), reports


def test_tools_end_to_end():
    client = Client([f"ir={DEVICE}:send"])
    received = {}
    listener = threading.Thread(
        target=lambda: received.update(
            client("ir_receive", device="ir", timeout=3)
        )
    )
    listener.start()
    threading.Event().wait(0.3)
    sent = client("ir_send", device="ir", ir_ctl=lirc_dev.format_timings(NEC))
    listener.join()
    assert sent["values"] == len(NEC)
    assert received["received"] and _close_to(received["timings_us"], NEC)


def test_capture_reports_the_pause():
    client = Client([f"ir={DEVICE}:send"])
    # longer than the driver's timeout, so it ends the first burst
    _send_later(DEVICE, NEC, 38000, repeat=1, gap_us=300_000)
    first, second = client("capture", device="ir", seconds=2)["bursts"]
    assert first["pause_us"] is None and second["pause_us"] >= 250_000
    for burst in (first, second):
        assert _close_to(lirc_dev.parse_timings(burst["ir_ctl"])[0], NEC)
