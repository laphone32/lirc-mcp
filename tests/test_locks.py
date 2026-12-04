"""Calls that would change a device-wide setting under each other."""

import asyncio
import threading

import pytest
from conftest import NEC, Client

from lirc_mcp import lirc_dev, server

SLOW = {"timings_us": [560], "repeat": 2, "repeat_gap_us": 200_000}
MEASURE = {"measure_carrier": True, "timeout": 0.4}


@pytest.fixture(name="client")
def fixture_client(lirc, tmp_path):
    """A server with the fake device as 'ir' and again as 'twin'."""
    lirc.features |= lirc_dev.CAN_MEASURE_CARRIER
    client = Client([f"ir={lirc.path}:send"], str(tmp_path / "captures"))
    devices = server.load_devices([f"ir={lirc.path}:send"])
    devices["twin"] = dict(devices["ir"])  # a second alias of the same node
    client.server = server.build_server(devices, str(tmp_path / "captures"))
    return client


def overlap(client, first, second):
    """Starts call first, then second while it runs; returns both outcomes."""

    async def run():
        task = asyncio.create_task(client.server.call_tool(*first))
        await asyncio.sleep(0.1)
        (late,) = await asyncio.gather(
            client.server.call_tool(*second), return_exceptions=True
        )
        return await task, late

    return asyncio.run(run())


@pytest.mark.parametrize("alias", ["ir", "twin"])
def test_second_send_is_refused(client, lirc, alias):
    first, second = overlap(
        client,
        ("ir_send", {"device": "ir", "carrier_hz": 36000, **SLOW}),
        ("ir_send", {"device": alias, "carrier_hz": 56000, "timings_us": [1]}),
    )
    assert f"'{alias}' is busy: another call is sending" in str(second)
    assert not first.is_error
    assert lirc.carrier == 36000 and lirc.sent() == [560] * 3


@pytest.mark.parametrize(
    "second",
    [
        ("ir_receive", {"device": "ir", **MEASURE}),
        (
            "capture",
            {"device": "twin", "seconds": 0.1, "measure_carrier": True},
        ),
    ],
)
def test_second_measurement_is_refused(client, lirc, second):
    _, late = overlap(
        client, ("ir_receive", {"device": "ir", **MEASURE}), second
    )
    assert "is busy: another call is measuring the carrier" in str(late)
    assert lirc.measure_history == [1, 0]


@pytest.mark.parametrize(
    "first, second",
    [
        (
            ("ir_receive", {"device": "ir", "timeout": 0.4}),
            ("ir_send", {"device": "ir", "timings_us": NEC}),
        ),
        (
            ("ir_receive", {"device": "ir", **MEASURE}),
            ("ir_send", {"device": "ir", "timings_us": NEC}),
        ),
        (
            ("ir_receive", {"device": "ir", **MEASURE}),
            ("ir_receive", {"device": "ir", "timeout": 0.1}),
        ),
        (
            ("ir_send", {"device": "ir", **SLOW}),
            ("ir_receive", {"device": "ir", "timeout": 0.1}),
        ),
    ],
)
def test_other_overlaps_are_allowed(client, first, second):
    early, late = overlap(client, first, second)
    assert not early.is_error and not late.is_error


def test_different_nodes_do_not_share_a_lock():
    locks = server.DeviceLocks()
    with (
        locks.hold("/dev/lirc0", "sending", "a"),
        locks.hold("/dev/lirc1", "sending", "b"),
    ):
        pass


@pytest.mark.parametrize("error", [None, lirc_dev.LircError, RuntimeError])
def test_lock_is_released(error):
    locks = server.DeviceLocks()
    try:
        with locks.hold("/dev/lirc0", "sending", "a"):
            if error:
                raise error("failed")
    except (lirc_dev.LircError, RuntimeError):
        pass
    with locks.hold("/dev/lirc0", "sending", "a"):
        pass


def test_lock_is_released_after_cancel(client, lirc):
    async def cancel_then_send():
        call = client.server.call_tool("ir_send", {"device": "ir", **SLOW})
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(call, 0.1)
        await asyncio.sleep(0.1)  # the worker thread winds down
        await client.server.call_tool(
            "ir_send", {"device": "ir", "timings_us": [1]}
        )

    asyncio.run(cancel_then_send())
    assert lirc.sent() == [560, 1]


def test_cancelled_before_first_send(lirc):
    stop = threading.Event()
    stop.set()
    with pytest.raises(lirc_dev.LircError, match="cancelled after 0 of 1"):
        lirc_dev.send(lirc.path, [560], stop=stop)
    assert lirc.sent() == []
