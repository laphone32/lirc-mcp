"""Command line: --scan, and the stdio server end to end."""

import asyncio
import json
import os
import sys

import pytest
from conftest import SRC_DIR

from lirc_mcp import server


def run_main(monkeypatch, *args):
    """Runs server.main() with args; returns its exit code."""
    monkeypatch.setattr(sys, "argv", ["lirc-mcp", *args])
    return server.main()


def test_scan_finds_lirc_device(monkeypatch, capsys, fake_sysfs):
    del fake_sysfs
    assert run_main(monkeypatch, "--scan") == 0
    out = capsys.readouterr().out
    assert "/dev/lirc0" in out
    assert "vid=04d8 pid=f58b serial=352 driver=ir_toy" in out


def test_scan_diagnoses_missing_lirc_node(monkeypatch, capsys, fake_sysfs):
    (fake_sysfs / "class" / "lirc" / "lirc0").unlink()
    assert run_main(monkeypatch, "--scan") == 0
    out = capsys.readouterr().out
    assert "No USB LIRC devices found" in out
    assert "interface 01: class 0a (CDC-data) driver=ir_toy" in out
    assert "3-1: no LIRC node (drivers: ir_toy)" in out
    assert "/dev/input/event5" in out


def test_scan_hints_at_blacklisted_ir_driver(monkeypatch, capsys, fake_sysfs):
    (fake_sysfs / "class" / "lirc" / "lirc0").unlink()
    iface = fake_sysfs / "devices" / "usb3" / "3-1" / "3-1:1.1"
    (fake_sysfs / "drivers" / "cdc_acm").mkdir()
    (iface / "driver").unlink()
    (iface / "driver").symlink_to(fake_sysfs / "drivers" / "cdc_acm")
    assert run_main(monkeypatch, "--scan") == 0
    assert "is its IR driver blacklisted" in capsys.readouterr().out


def test_stdio_server(capture_dir, tmp_path):
    """The real entry point, spoken to by an MCP client over stdio."""
    os.makedirs(os.path.dirname(capture_dir))
    # pylint: disable=import-outside-toplevel
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    params = StdioServerParameters(
        command=sys.executable,
        env={"PYTHONPATH": SRC_DIR},
        args=[
            "-m",
            "lirc_mcp",
            "--device",
            "ir=usb:dead:beef",  # absent devices are fine at startup
            "--capture-dir",
            capture_dir,
            "--log",
            str(tmp_path / "audit.jsonl"),
        ],
    )

    async def session():
        async with (
            stdio_client(params) as (read, write),
            ClientSession(read, write) as s,
        ):
            await s.initialize()
            tools = {t.name for t in (await s.list_tools()).tools}
            denied = await s.call_tool(
                "ir_send", {"device": "ir", "timings_us": [560]}
            )
            return tools, denied

    tools, denied = asyncio.run(session())
    assert tools == {"list_devices", "capture", "ir_receive", "ir_send"}
    # permissions are checked before the device is looked up
    assert denied.is_error
    assert "sending is not allowed for 'ir'" in denied.content[0].text
    events = [
        json.loads(line)
        for line in (tmp_path / "audit.jsonl").read_text().splitlines()
    ]
    assert events[0]["event"] == "start"
    assert events[0]["devices"] == ["ir=usb:dead:beef"]
    assert (events[1]["event"], events[1]["ok"]) == ("ir_send", False)


def test_unusable_log_stops_startup(monkeypatch, capsys, tmp_path):
    (tmp_path / "file").write_text("")
    log = str(tmp_path / "file" / "audit.jsonl")  # parent is not a directory
    assert run_main(monkeypatch, "--device", "usb:dead:beef", "--log", log) == 1
    assert "cannot write the log" in capsys.readouterr().err


@pytest.mark.parametrize(
    "setup, message",
    [
        ("no parent", "missing or not a plain directory"),
        ("file", "not a plain directory"),
        ("symlink", "not a plain directory"),
    ],
)
def test_unusable_capture_dir_stops_startup(
    monkeypatch, capsys, tmp_path, setup, message
):
    cap = tmp_path / "work" / "caps"
    if setup != "no parent":
        cap.parent.mkdir()
    if setup == "file":
        cap.write_text("")
    elif setup == "symlink":
        cap.symlink_to(tmp_path)
    args = ("--device", "usb:dead:beef", "--capture-dir", str(cap))
    assert run_main(monkeypatch, *args) == 1
    err = capsys.readouterr().err
    assert "cannot save captures" in err and message in err


def test_check_capture_dir_creates_nothing(tmp_path):
    cap = tmp_path / "caps"
    server.check_capture_dir(str(cap))
    assert not cap.exists()
    cap.mkdir()
    server.check_capture_dir(str(cap))
    assert not list(cap.iterdir())


def test_version(monkeypatch, capsys):
    with pytest.raises(SystemExit) as info:
        run_main(monkeypatch, "--version")
    assert info.value.code == 0
    assert capsys.readouterr().out.startswith("lirc-mcp 0.")
