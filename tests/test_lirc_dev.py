"""lirc_dev against a fake LIRC device."""

import os
import struct
import threading
import time

import pytest
from conftest import NEC

from lirc_mcp import lirc_dev


def test_info(lirc):
    info = lirc_dev.info(lirc.path)
    assert info["feature_names"] == [
        "send-pulse",
        "set-send-carrier",
        "receive-mode2",
    ]
    assert info["resolution_us"] == 21 and info["timeout_us"] == 40000


def test_receive_one_burst(lirc):
    with lirc_dev.Receiver(lirc.path) as rx:
        lirc.press(delay=0.1)
        bursts = list(rx.bursts(3, first_only=True))
    assert lirc.rec_mode == lirc_dev.LIRC_MODE_MODE2
    # leading space dropped, split first pulse merged, ends with a pulse
    assert bursts == [NEC]


def test_receive_splits_bursts_on_timeout_marker(lirc):
    with lirc_dev.Receiver(lirc.path) as rx:
        lirc.press()
        lirc.press([100, 200, 300])
        bursts = list(rx.bursts(0.5))
    assert bursts == [NEC, [100, 200, 300]]


def test_receive_splits_bursts_on_silence(lirc):
    with lirc_dev.Receiver(lirc.path) as rx:
        lirc.press(timeout_marker=False)
        lirc.press([100, 200, 300], delay=0.3, timeout_marker=False)
        bursts = list(rx.bursts(0.8, gap=0.1))
    assert bursts == [NEC, [100, 200, 300]]


@pytest.mark.parametrize(
    "between, pause",
    [
        ([("TIMEOUT", 125), ("SPACE", 300)], 425),
        # some drivers report the whole silence again
        ([("TIMEOUT", 125), ("SPACE", 300), ("SPACE", 425)], 425),
        ([("SPACE", 20), ("TIMEOUT", 125), ("SPACE", 300)], 425),
        ([("TIMEOUT", 125)], None),
    ],
)
def test_pause_between_bursts(lirc, between, pause):
    samples = [("PULSE", 1), *between, ("PULSE", 2), ("TIMEOUT", 125)]
    data = b"".join(
        struct.pack("I", getattr(lirc_dev, f"MODE2_{kind}") << 24 | ms * 1000)
        for kind, ms in samples
    )
    with lirc_dev.Receiver(lirc.path) as rx:
        os.write(lirc.master, data)
        got = [(burst, rx.pause_us) for burst in rx.bursts(0.3)]
    assert got == [([1000], None), ([2000], pause and pause * 1000)]


def test_receive_stops_within_an_endless_burst(lirc):
    with lirc_dev.Receiver(lirc.path) as rx:
        lirc.press([50] * 99, timeout_marker=False)
        assert not list(rx.bursts(10, max_values=20))
    assert rx.full


def test_receive_nothing(lirc):
    with lirc_dev.Receiver(lirc.path) as rx:
        assert not list(rx.bursts(0.2, first_only=True))


def test_send(lirc):
    notes = lirc_dev.send(lirc.path, NEC, carrier_hz=38000)
    assert not notes
    assert lirc.carrier == 38000
    assert lirc.sent() == NEC


def test_send_reports_unsupported_duty_cycle(lirc):
    notes = lirc_dev.send(lirc.path, [560], duty_cycle=33)
    assert notes == ["device cannot set the duty cycle; 33% ignored"]


@pytest.mark.parametrize(
    "kwargs, message",
    [
        ({"timings": [9000, 4500]}, "odd number"),
        ({"timings": []}, "odd number"),
        ({"timings": [0]}, "between 1 and"),
        ({"timings": [True]}, "between 1 and"),
        ({"timings": [1 << 24]}, "between 1 and"),
        ({"timings": [560], "carrier_hz": -5}, "carrier"),
        ({"timings": [560], "duty_cycle": 150}, "duty cycle"),
    ],
)
def test_send_rejects_bad_input(lirc, kwargs, message):
    with pytest.raises(lirc_dev.LircError, match=message):
        lirc_dev.send(lirc.path, **kwargs)
    assert lirc.sent() == []


def test_cannot_transmit(lirc, monkeypatch):
    monkeypatch.setattr(lirc, "features", lirc_dev.CAN_REC_MODE2)
    with pytest.raises(lirc_dev.LircError, match="cannot transmit"):
        lirc_dev.send(lirc.path, [560])


def test_missing_device(tmp_path):
    with pytest.raises(lirc_dev.LircError, match="cannot open"):
        lirc_dev.Receiver(str(tmp_path / "lirc9"))


def test_format_timings():
    assert lirc_dev.format_timings([9000, 4500, 560]) == "+9000 -4500 +560"


@pytest.mark.parametrize(
    "text, expected",
    [
        ("+9000 -4500 +560", ([9000, 4500, 560], None)),
        ("pulse 9000\nspace 4500\npulse 560\n", ([9000, 4500, 560], None)),
        (
            "carrier 38000\nspace 99000\npulse 560\ntimeout 40000  # x",
            ([560], 38000),
        ),
        ("+9000 +10 -4500 +560 -30000", ([9010, 4500, 560], None)),
        ("-100 +560", ([560], None)),
        ("", ([], None)),
    ],
)
def test_parse_timings(text, expected):
    assert lirc_dev.parse_timings(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "+9000 -4500\n+560 -560\n+560",  # wrapped, alternation kept
        "# one capture\n\n+9000 -4500 +560 -560 +560\n# end\n",
    ],
)
def test_parse_timings_wrapped_lines(text):
    assert lirc_dev.parse_timings(text) == ([9000, 4500, 560, 560, 560], None)


@pytest.mark.parametrize(
    "text",
    [
        "+100 -200 +300\n+400 -500 +600",  # two capture lines
        "+100 -200 +300\n\n# next\n+400",
        "+100 -200\n-500 +600",
    ],
)
def test_parse_timings_rejects_separate_bursts(text):
    with pytest.raises(lirc_dev.LircError, match="one burst at a time"):
        lirc_dev.parse_timings(text)


@pytest.mark.parametrize(
    "text",
    [
        "9000",
        "+9000 x",
        "pulse",
        "carrier abc",
        "+\u00b2",  # a digit to str.isdigit(), not to int()
        "pulse \u00b2",
        "+\u0661\u0662",  # non-ASCII decimal digits
        "+" + "9" * 5000,  # beyond int()'s own limit
    ],
)
def test_parse_timings_rejects(text):
    with pytest.raises(lirc_dev.LircError):
        lirc_dev.parse_timings(text)


def test_send_repeats(lirc):
    lirc_dev.send(lirc.path, [560, 560, 560], repeat=1, gap_us=1000)
    assert lirc.sent() == [560, 560, 560] * 2


def test_open_checks_expected_device(lirc):
    rdev = os.stat(lirc.path).st_rdev
    right = (os.major(rdev), os.minor(rdev))
    assert lirc_dev.info(lirc.path, right.__eq__)["features"] == lirc.features
    for check in (lambda n: False, lambda n: None):  # only True passes
        with pytest.raises(lirc_dev.LircError, match="no longer the expected"):
            lirc_dev.info(lirc.path, check)
        with pytest.raises(lirc_dev.LircError, match="no longer the expected"):
            lirc_dev.Receiver(lirc.path, check)
        with pytest.raises(lirc_dev.LircError, match="no longer the expected"):
            lirc_dev.send(lirc.path, [560], check=check)
    assert lirc.sent() == []


def test_measure_carrier(lirc):
    lirc.features |= lirc_dev.CAN_MEASURE_CARRIER
    with lirc_dev.Receiver(lirc.path, measure_carrier=True) as rx:
        lirc.press(carrier=38000)
        assert list(rx.bursts(1, first_only=True)) == [NEC]
    assert rx.carrier_hz == 38000 and not rx.notes
    assert lirc.measure_history == [1, 0]  # switched off again


def test_measure_carrier_unsupported(lirc):
    with lirc_dev.Receiver(lirc.path, measure_carrier=True) as rx:
        assert rx.notes == ["device cannot measure the carrier"]
    assert lirc.measure_history == []


def test_stop_cancels_receiving(lirc):
    stop = threading.Event()
    threading.Timer(0.1, stop.set).start()
    started = time.monotonic()
    with (
        lirc_dev.Receiver(lirc.path) as rx,
        pytest.raises(lirc_dev.LircError, match="cancelled"),
    ):
        list(rx.bursts(10, stop=stop))
    assert time.monotonic() - started < 1


def test_stop_cancels_repeats(lirc):
    stop = threading.Event()
    threading.Timer(0.1, stop.set).start()
    with pytest.raises(lirc_dev.LircError, match="cancelled after 1 of 6"):
        lirc_dev.send(lirc.path, [560], repeat=5, gap_us=500_000, stop=stop)
    assert lirc.sent() == [560]
