"""MCP tools against a fake LIRC device (in-process server)."""

import asyncio
import json
import os
import time

import pytest
from conftest import NEC, Client

from lirc_mcp import lirc_dev, server

# f-strings with nested quotes, see server.py
# pylint: disable=inconsistent-quotes


@pytest.fixture(name="client")
def fixture_client(make_client, lirc):
    """A server with the fake device as 'ir', allowed to send."""
    return make_client(f"ir={lirc.path}:send")


def test_list_devices(client, lirc):
    result = client("list_devices")
    (dev,) = result["devices"]
    assert dev["alias"] == "ir" and dev["present"]
    assert dev["path"] == os.path.realpath(lirc.path)
    assert dev["features"] == [
        "send-pulse",
        "set-send-carrier",
        "receive-mode2",
    ]
    assert dev["resolution_us"] == 21 and dev["timeout_us"] == 40000
    assert dev["allow_send"] and dev["error"] is None
    assert result["limits"]["max_send_values"] == 1023


def test_ir_receive(client, lirc):
    lirc.press(delay=0.2)
    result = client("ir_receive", device="ir", timeout=3)
    assert result["received"] and result["timings_us"] == NEC
    assert result["values"] == 7 and result["duration_us"] == sum(NEC)
    assert result["ir_ctl"] == "+9000 -4500 +560 -560 +560 -1690 +560"
    assert result["carrier_hz"] is None and not result["overflow"]
    assert 0.1 <= result["waited_s"] < 2  # until the burst, not the timeout


def test_ir_receive_timeout(client, lirc):
    del lirc
    result = client("ir_receive", device="ir", timeout=0.3)
    assert not result["received"] and result["timings_us"] == []
    assert 0.3 <= result["waited_s"] < 1


def test_ir_send(client, lirc):
    result = client("ir_send", device="ir", timings_us=NEC, carrier_hz=36000)
    assert result == {
        "device": "ir",
        "values": 7,
        "duration_us": 17430,
        "carrier_hz": 36000,
        "times_sent": 1,
        "repeat_gap_us": 0,
        "notes": [],
    }
    assert lirc.carrier == 36000 and lirc.sent() == NEC


def test_ir_send_default_carrier(client, lirc):
    assert client("ir_send", device="ir", timings_us=[560])["carrier_hz"] == (
        38000
    )
    assert lirc.carrier == 38000


def test_ir_send_ir_ctl_text(client, lirc):
    result = client("ir_send", device="ir", ir_ctl="+9000 -4500 +560 -560 +560")
    assert result["values"] == 5 and lirc.sent() == [9000, 4500, 560, 560, 560]


def test_ir_send_carrier_from_text(client, lirc):
    text = "carrier 36000\npulse 560\nspace 560\npulse 560\n"
    assert client("ir_send", device="ir", ir_ctl=text)["carrier_hz"] == 36000
    assert lirc.carrier == 36000
    client("ir_send", device="ir", ir_ctl=text, carrier_hz=40000)
    assert lirc.carrier == 40000  # an explicit carrier wins


def test_ir_send_repeat(client, lirc):
    result = client(
        "ir_send", device="ir", timings_us=[560], repeat=2, repeat_gap_us=1000
    )
    assert result["times_sent"] == 3 and result["repeat_gap_us"] == 1000
    assert lirc.sent() == [560, 560, 560]


def test_ir_send_duty_cycle_note(client, lirc):
    del lirc
    result = client("ir_send", device="ir", timings_us=[560], duty_cycle=33)
    assert result["notes"] == ["device cannot set the duty cycle; 33% ignored"]


@pytest.mark.parametrize(
    "kwargs, message",
    [
        ({"timings_us": [1] * 1025}, "exceed the limit of 1023"),
        ({"timings_us": [9000, 4500]}, "odd number"),
        ({"timings_us": [300000, 1, 300000]}, "at most 500000 µs at once"),
        ({}, "give either timings_us or ir_ctl"),
        ({"timings_us": [560], "ir_ctl": "+560"}, "give either"),
        ({"ir_ctl": "+560 bogus"}, "cannot read 'bogus'"),
        ({"timings_us": [560], "repeat": 21}, "repeat must be 0..20"),
        ({"timings_us": [560], "repeat_gap_us": -1}, "repeat_gap_us must be"),
    ],
)
def test_ir_send_rejects(client, lirc, kwargs, message):
    assert message in client.error("ir_send", device="ir", **kwargs)
    assert lirc.sent() == []


def test_receive_only_by_default(make_client, lirc):
    client = make_client(f"ir={lirc.path}")
    assert not client("list_devices")["devices"][0]["allow_send"]
    assert "sending is not allowed for 'ir'" in client.error(
        "ir_send", device="ir", timings_us=[560]
    )
    assert lirc.sent() == []


def test_capture(client, lirc):
    lirc.press()
    lirc.press([100, 200, 300], delay=0.3)
    result = client("capture", device="ir", seconds=0.8)
    assert 0.8 <= result.pop("recorded_s") < 2
    first, second = result.pop("bursts")
    assert result == {
        "device": "ir",
        "burst_count": 2,
        "stopped": "time",
        "carrier_hz": None,
        "overflow": False,
        "notes": [],
    }
    assert first == {
        "pause_us": None,
        "ir_ctl": "+9000 -4500 +560 -560 +560 -1690 +560",
        "values": 7,
        "duration_us": 17430,
    }
    assert second == {
        "pause_us": 90000,  # the timeout marker, then the space after it
        "ir_ctl": "+100 -200 +300",
        "values": 3,
        "duration_us": 600,
    }


def test_captured_bursts_can_be_sent_as_one(client, lirc):
    lirc.press()
    lirc.press([100, 200, 300])
    first, second = client("capture", device="ir", seconds=0.3)["bursts"]
    joined = " ".join(
        [first["ir_ctl"], f"-{second['pause_us']}", second["ir_ctl"]]
    )
    client("ir_send", device="ir", ir_ctl=joined)
    assert lirc.sent() == [*NEC, 90000, 100, 200, 300]


@pytest.mark.parametrize("limit", ["MAX_CAPTURE_VALUES", "MAX_CAPTURE_BURSTS"])
def test_capture_stops_at_the_size_limit(client, lirc, monkeypatch, limit):
    monkeypatch.setattr(server, limit, 16 if "VALUES" in limit else 2)
    for _ in range(3):
        lirc.press()
    result = client("capture", device="ir", seconds=10)
    assert result["stopped"] == "size" and result["recorded_s"] < 5
    assert [b["values"] for b in result["bursts"]] == [7, 7]  # only whole ones


def test_capture_tells_if_the_last_burst_was_cut(client, lirc):
    lirc.press(timeout_marker=False)
    result = client("capture", device="ir", seconds=0.05)
    assert result["burst_count"] == 1
    assert "may be incomplete" in result["notes"][0]


def test_unknown_device(client):
    assert "unknown device 'nope'; this server may use: ['ir']" in (
        client.error("ir_receive", device="nope")
    )


def test_absent_usb_device(make_client, fake_sysfs):
    del fake_sysfs
    client = make_client("gone=usb:dead:beef")
    (dev,) = client("list_devices")["devices"]
    assert not dev["present"] and "no LIRC device matches" in dev["error"]
    assert "no LIRC device matches" in client.error("ir_receive", device="gone")


def test_audit_log(lirc, tmp_path):
    log_path = tmp_path / "state" / "lirc-mcp.jsonl"
    client = Client([f"ir={lirc.path}"], str(log_path))
    client("list_devices")  # not logged
    client("ir_receive", device="ir", timeout=0.1)
    client.error("ir_send", device="ir", timings_us=[560])
    entries = [json.loads(line) for line in log_path.read_text().splitlines()]
    assert [(e["event"], e["ok"]) for e in entries] == [
        ("ir_receive", True),
        ("ir_send", False),
    ]
    assert entries[0]["result"]["received"] is False
    assert entries[1]["timings_us"] == [560]
    assert "sending is not allowed" in entries[1]["error"]
    assert "T" in entries[0]["time"]  # ISO timestamp
    assert oct(log_path.stat().st_mode & 0o777) == "0o600"


def test_annotations(client):
    tools = {t.name: t for t in asyncio.run(client.server.list_tools())}
    assert tools["list_devices"].annotations.read_only_hint
    assert tools["ir_receive"].annotations.read_only_hint
    send = tools["ir_send"].annotations
    assert not send.read_only_hint and send.open_world_hint
    assert tools["capture"].annotations.read_only_hint
    # structured results come with a schema
    assert "timings_us" in json.dumps(tools["ir_receive"].output_schema)


def test_measure_carrier(client, lirc):
    lirc.features |= lirc_dev.CAN_MEASURE_CARRIER
    lirc.press(carrier=36000, delay=0.2)
    result = client("ir_receive", device="ir", timeout=3, measure_carrier=True)
    assert result["carrier_hz"] == 36000 and result["notes"] == []
    assert lirc.measure_history == [1, 0]


def test_measure_carrier_unsupported(client, lirc):
    del lirc
    result = client(
        "ir_receive", device="ir", timeout=0.1, measure_carrier=True
    )
    assert result["notes"] == ["device cannot measure the carrier"]


def test_cancelled_receive_stops(lirc, tmp_path):
    log_path = tmp_path / "audit.jsonl"
    client = Client([f"ir={lirc.path}"], str(log_path))

    async def give_up():
        call = client.server.call_tool("ir_receive", {"device": "ir"})
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(call, 0.2)

    started = time.monotonic()
    asyncio.run(give_up())
    assert time.monotonic() - started < 1  # not the 10 s receive timeout
    for _ in range(50):  # the worker notices the cancel within ~20 ms
        if log_path.read_text():
            break
        time.sleep(0.02)
    (entry,) = [json.loads(x) for x in log_path.read_text().splitlines()]
    assert (entry["event"], entry["ok"], entry["error"]) == (
        "ir_receive",
        False,
        "cancelled",
    )


def read_log(path):
    """Returns the entries of an audit log, refusing non-standard JSON."""

    def refuse(name):
        raise ValueError(f"not JSON: {name}")

    return [
        json.loads(line, parse_constant=refuse)
        for line in path.read_text().splitlines()
    ]


def test_audit_log_records_all_arguments(lirc, tmp_path):
    log_path = tmp_path / "audit.jsonl"
    client = Client([f"ir={lirc.path}:send"], str(log_path))
    client("ir_receive", device="ir", timeout=0.1, gap=0.2)
    client("ir_send", device="ir", timings_us=[560], duty_cycle=33)
    client("capture", device="ir", seconds=0.1, measure_carrier=True)
    receive, send, capture = read_log(log_path)
    assert (receive["timeout"], receive["gap"]) == (0.1, 0.2)
    assert receive["measure_carrier"] is False
    assert send["duty_cycle"] == 33
    assert capture["seconds"] == 0.1 and capture["measure_carrier"] is True


def test_audit_log_stays_json_with_nan(lirc, tmp_path):
    log_path = tmp_path / "audit.jsonl"
    client = Client([f"ir={lirc.path}"], str(log_path))
    client("ir_receive", device="ir", timeout="nan")
    (entry,) = read_log(log_path)
    assert entry["timeout"] == "nan"


@pytest.mark.parametrize(
    "error, raised",
    [
        (OSError(28, "No space left on device"), "ToolError"),
        (ValueError("bad value"), "ToolError"),
        (RuntimeError("boom"), "UnexpectedToolError"),
    ],
)
def test_unforeseen_errors_are_logged(
    lirc, tmp_path, monkeypatch, error, raised
):
    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(server, "_receive", fail)
    log_path = tmp_path / "audit.jsonl"
    client = Client([f"ir={lirc.path}"], str(log_path))
    with pytest.raises(Exception) as info:
        asyncio.run(
            client.server.call_tool("capture", {"device": "ir", "seconds": 0.1})
        )
    assert type(info.value).__name__ == raised
    (entry,) = read_log(log_path)
    assert not entry["ok"] and str(error.args[-1]) in entry["error"]
