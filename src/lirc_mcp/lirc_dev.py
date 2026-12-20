"""Minimal access to a kernel LIRC device (/dev/lircN) in raw IR mode.

Timings are lists of microseconds, starting with a pulse and alternating
pulse/space: [9000, 4500, 560, 560, ...]. Only the standard library is used,
so this module can be copied into an application as-is.
See https://docs.kernel.org/userspace-api/media/rc/lirc-dev-intro.html
"""

# black and ruff format write strings nested in f-strings with single quotes,
# which pylint's quote consistency check misreads.
# pylint: disable=inconsistent-quotes

import array
import fcntl
import os
import re
import select
import struct
import threading
import time

# ioctls: _IOR/_IOW('i', nr, __u32)
LIRC_GET_FEATURES = 0x80046900
LIRC_GET_REC_RESOLUTION = 0x80046907
LIRC_GET_MIN_TIMEOUT = 0x80046908
LIRC_GET_MAX_TIMEOUT = 0x80046909
LIRC_GET_REC_TIMEOUT = 0x80046924
LIRC_SET_SEND_MODE = 0x40046911
LIRC_SET_REC_MODE = 0x40046912
LIRC_SET_SEND_CARRIER = 0x40046913
LIRC_SET_SEND_DUTY_CYCLE = 0x40046915
LIRC_SET_MEASURE_CARRIER_MODE = 0x4004691D

LIRC_MODE_PULSE = 0x00000002
LIRC_MODE_MODE2 = 0x00000004

FEATURES = {  # LIRC_CAN_* bits
    0x00000001: "send-raw",
    0x00000002: "send-pulse",
    0x00000004: "send-mode2",
    0x00000010: "send-lirccode",
    0x00000100: "set-send-carrier",
    0x00000200: "set-send-duty-cycle",
    0x00000400: "set-transmitter-mask",
    0x00010000: "receive-raw",
    0x00020000: "receive-pulse",
    0x00040000: "receive-mode2",
    0x00080000: "receive-scancode",
    0x00100000: "receive-lirccode",
    0x01000000: "set-receive-carrier",
    0x02000000: "measure-carrier",
    0x04000000: "wideband-receiver",
    0x10000000: "set-receive-timeout",
    0x20000000: "get-receive-resolution",
    0x80000000: "set-receive-carrier-range",
}
CAN_SEND_PULSE = 0x00000002
CAN_SET_SEND_CARRIER = 0x00000100
CAN_SET_SEND_DUTY_CYCLE = 0x00000200
CAN_REC_MODE2 = 0x00040000
CAN_MEASURE_CARRIER = 0x02000000

# mode2 sample = type (top 8 bits) | value (low 24 bits)
MODE2_SPACE = 0x00
MODE2_PULSE = 0x01
MODE2_FREQUENCY = 0x02
MODE2_TIMEOUT = 0x03
MODE2_OVERFLOW = 0x04
VALUE_MASK = 0x00FFFFFF
MAX_CARRIER_HZ = 1_000_000
# The kernel refuses a write whose timings add up to more (IR_MAX_DURATION)
MAX_SEND_DURATION_US = 500_000

ioctl = fcntl.ioctl  # replaced in tests


class LircError(Exception):
    """A LIRC operation failed or is not supported by the device."""


def _get_u32(fd, request):
    buf = array.array("I", [0])
    ioctl(fd, request, buf, True)
    return buf[0]


def _set_u32(fd, request, value):
    ioctl(fd, request, struct.pack("I", value))


def _open(path, flags, check=None):
    """Opens path; check((major, minor)) must accept the node actually opened.

    Checking after the open closes the gap between finding a device (e.g. in
    sysfs) and opening its path, in which /dev/lircN could have become another
    device. Nothing is done with the device unless check returns True.
    """
    try:
        fd = os.open(path, flags | os.O_CLOEXEC)
    except PermissionError as e:
        raise LircError(
            f"no permission to open {path}: add a udev rule or group for it"
            f" ({e})"
        ) from e
    except OSError as e:
        raise LircError(f"cannot open {path}: {e}") from e
    if check is not None:
        accepted = False
        try:
            rdev = os.fstat(fd).st_rdev
            accepted = check((os.major(rdev), os.minor(rdev))) is True
        finally:
            if not accepted:
                os.close(fd)
        if not accepted:
            raise LircError(
                f"{path} is no longer the expected device (re-plugged?)"
            )
    return fd


def info(path, check=None):
    """Returns a dict describing the device's features and receive settings."""
    fd = _open(path, os.O_RDONLY | os.O_NONBLOCK, check)
    try:
        features = _get_u32(fd, LIRC_GET_FEATURES)
        result = {
            "features": features,
            "feature_names": [
                n for bit, n in FEATURES.items() if features & bit
            ],
        }
        for key, request in (
            ("resolution_us", LIRC_GET_REC_RESOLUTION),
            ("timeout_us", LIRC_GET_REC_TIMEOUT),
            ("min_timeout_us", LIRC_GET_MIN_TIMEOUT),
            ("max_timeout_us", LIRC_GET_MAX_TIMEOUT),
        ):
            try:
                result[key] = _get_u32(fd, request)
            except OSError:
                result[key] = None
        return result
    except OSError as e:
        raise LircError(f"{path} does not answer LIRC ioctls: {e}") from e
    finally:
        os.close(fd)


class _Silence:
    """Works out the silence between bursts from what the kernel reports.

    After a timeout marker, whose value is the silence so far, the kernel
    first reports the time from the marker to the next signal. Some drivers
    then report the whole silence once more, so the values are not added up.
    """

    def __init__(self):
        self.so_far = 0
        self.marked = False
        self.longest = 0

    def marker(self, value):
        """Takes a timeout marker."""
        self.so_far = max(self.so_far, value)
        self.marked = True

    def space(self, value):
        """Takes a space that is not part of a burst."""
        if self.marked:
            value += self.so_far
            self.marked = False
        self.longest = max(self.longest, value)


class Receiver:
    """Reads mode2 samples and splits them into bursts (one IR message each)."""

    def __init__(self, path, check=None, measure_carrier=False):
        """Opens the device for mode2.

        measure_carrier asks the device to report the carrier frequency; it is
        a device-wide setting (often using a short-range learning receiver), so
        it is switched off again on close. self.notes says if unsupported.
        """
        self.fd = _open(path, os.O_RDONLY | os.O_NONBLOCK, check)
        self.carrier_hz = None
        self.overflow = False
        self.pause_us = None  # silence before the burst last yielded, if known
        self.cut = False  # time was up before the last burst had ended
        self.full = False  # max_values was reached
        self.notes = []
        self.measuring = False
        try:
            _set_u32(self.fd, LIRC_SET_REC_MODE, LIRC_MODE_MODE2)
            if measure_carrier:
                if _get_u32(self.fd, LIRC_GET_FEATURES) & CAN_MEASURE_CARRIER:
                    _set_u32(self.fd, LIRC_SET_MEASURE_CARRIER_MODE, 1)
                    self.measuring = True
                else:
                    self.notes.append("device cannot measure the carrier")
        except OSError as e:
            os.close(self.fd)
            raise LircError(f"{path} cannot receive raw IR (mode2): {e}") from e

    def close(self):
        """Switches carrier measurement off again and closes the device."""
        try:
            if self.measuring:
                _set_u32(self.fd, LIRC_SET_MEASURE_CARRIER_MODE, 0)
        except OSError:
            pass
        finally:
            os.close(self.fd)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def bursts(  # pylint: disable=too-many-arguments
        self,
        duration,
        gap=0.15,
        first_only=False,
        stop=None,
        *,
        max_values=None,
    ):
        """Yields bursts received within duration seconds.

        A burst ends with a kernel timeout sample or `gap` seconds of silence.
        stop is an optional threading.Event: once set, LircError("cancelled")
        is raised within about 20 ms. Receiving ends early, without the burst
        in progress, when the bursts would exceed max_values in total.

        As each burst is yielded, self.pause_us is the silence before it as
        reported by the kernel (approximate; None for the first burst).
        """
        deadline = time.monotonic() + duration
        burst, last, pending = [], 0.0, b""
        total, silence, pause = 0, None, None

        def finish():
            nonlocal burst, total, silence
            done = _finish(burst)
            silence = _Silence()
            silence.so_far = sum(burst[len(done) :])  # the space dropped
            silence.longest = silence.so_far
            burst = []
            total += len(done)
            self.pause_us = pause
            return done

        while True:
            if stop is not None and stop.is_set():
                raise LircError("cancelled")
            now = time.monotonic()
            if burst and now - last >= gap:
                yield finish()
                if first_only:
                    return
            if now >= deadline:
                break
            ready, _, _ = select.select(
                [self.fd], [], [], min(0.02, deadline - now)
            )
            if not ready:
                continue
            try:
                chunk = os.read(self.fd, 4 * 512)
            except BlockingIOError:
                continue
            if not chunk:
                raise LircError("device disappeared (unplugged?)")
            pending += chunk
            usable = len(pending) - len(pending) % 4
            samples, pending = pending[:usable], pending[usable:]
            last = time.monotonic()
            for (sample,) in struct.iter_unpack("I", samples):
                kind, value = sample >> 24, sample & VALUE_MASK
                if kind == MODE2_PULSE:
                    if not burst:
                        pause = (silence and silence.longest) or None
                    _append(burst, value, pulse=True)
                elif kind == MODE2_SPACE:
                    if burst:  # else it is the silence before a burst
                        _append(burst, value, pulse=False)
                    elif silence:
                        silence.space(value)
                elif kind == MODE2_FREQUENCY:
                    self.carrier_hz = value
                elif kind == MODE2_OVERFLOW:
                    self.overflow = True
                elif kind == MODE2_TIMEOUT:
                    if burst:
                        yield finish()
                        if first_only:
                            return
                    if silence:
                        silence.marker(value)
                if max_values is not None and total + len(burst) > max_values:
                    self.full = True
                    return
        if burst:
            self.cut = True
            yield finish()


def _append(burst, value, pulse):
    """Appends a sample, merged into the previous one if of the same kind."""
    is_pulse_slot = len(burst) % 2 == 0
    if burst and is_pulse_slot != pulse:
        burst[-1] += value
    else:
        burst.append(value)


def _finish(burst):
    """Drops a trailing space so that a burst always ends with a pulse."""
    return burst[:-1] if len(burst) % 2 == 0 else list(burst)


def _bad_int(value, low, high):
    return (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not low <= value <= high
    )


def check_timings(timings):
    """Raises LircError unless timings can be sent in one write."""
    if not timings or len(timings) % 2 == 0:
        raise LircError(
            "timings must be pulse, space, ..., pulse (an odd number of values)"
        )
    if any(_bad_int(t, 1, VALUE_MASK) for t in timings):
        raise LircError(
            f"each timing must be an integer between 1 and {VALUE_MASK} µs"
        )
    if sum(timings) > MAX_SEND_DURATION_US:
        raise LircError(
            f"the burst lasts {sum(timings)} µs; the kernel sends at most"
            f" {MAX_SEND_DURATION_US} µs at once (use repeat for more)"
        )


def send(  # pylint: disable=too-many-arguments
    path,
    timings,
    carrier_hz=None,
    duty_cycle=None,
    repeat=0,
    gap_us=0,
    *,
    check=None,
    stop=None,
):
    """Transmits one burst, plus `repeat` copies `gap_us` apart.

    Returns notes about settings not applied. The kernel's write returns
    once the burst has been transmitted, so the gap is silence. stop is an
    optional threading.Event: once set, nothing more is transmitted.
    """
    check_timings(timings)
    if carrier_hz and _bad_int(carrier_hz, 1, MAX_CARRIER_HZ):
        raise LircError(
            f"carrier must be an integer between 1 and {MAX_CARRIER_HZ} Hz"
        )
    if duty_cycle and _bad_int(duty_cycle, 1, 99):
        raise LircError(
            "duty cycle must be an integer percentage between 1 and 99"
        )
    if _bad_int(repeat, 0, 1000) or _bad_int(gap_us, 0, 10_000_000):
        raise LircError("repeat or gap out of range")
    notes = []
    fd = _open(path, os.O_RDWR, check)
    try:
        features = _get_u32(fd, LIRC_GET_FEATURES)
        if not features & CAN_SEND_PULSE:
            raise LircError(f"{path} cannot transmit")
        try:
            _set_u32(fd, LIRC_SET_SEND_MODE, LIRC_MODE_PULSE)
        except OSError:
            pass  # pulse is the default send mode
        if carrier_hz:
            if features & CAN_SET_SEND_CARRIER:
                _set_u32(fd, LIRC_SET_SEND_CARRIER, int(carrier_hz))
            else:
                notes.append(
                    f"device cannot set the carrier; {carrier_hz} Hz ignored"
                )
        if duty_cycle:
            if features & CAN_SET_SEND_DUTY_CYCLE:
                _set_u32(fd, LIRC_SET_SEND_DUTY_CYCLE, int(duty_cycle))
            else:
                notes.append(
                    f"device cannot set the duty cycle; {duty_cycle}% ignored"
                )
        data = array.array("I", timings).tobytes()
        stop = stop or threading.Event()
        for n in range(repeat + 1):
            if stop.wait(gap_us / 1e6) if n else stop.is_set():
                raise LircError(f"cancelled after {n} of {repeat + 1} sends")
            written = os.write(fd, data)
            if written != len(data):
                raise LircError(
                    f"only {written // 4} of {len(timings)} values were sent"
                )
        return notes
    except OSError as e:
        raise LircError(f"transmit failed: {e}") from e
    finally:
        os.close(fd)


def _is_number(word):
    """Whether word is a decimal number (ASCII digits, of a sane length)."""
    return re.fullmatch(r"[0-9]{1,10}", word) is not None


def parse_timings(text):
    """Parses ir-ctl text into (timings, carrier_hz or None).

    Accepts '+9000 -4500 +560' (as format_timings writes it) and the
    'pulse 9000' / 'space 4500' / 'carrier 38000' lines of `ir-ctl -r` and
    mode2. '#' starts a comment; 'timeout N' is ignored.
    Leading and trailing spaces are dropped, so the result starts and ends
    with a pulse.

    A '+'/'-' burst may wrap over lines, but a line must not begin with the
    same kind (pulse or space) that ended the one before: those are separate
    bursts, such as two bursts of a capture, and are refused.
    """
    burst, carrier, words = [], None, []
    line_starts = set()  # indexes in words of the first word of each line
    for line in text.splitlines():
        line_starts.add(len(words))
        words += line.split("#", 1)[0].replace(",", " ").split()
    i = 0
    while i < len(words):
        word = words[i].lower()
        if word in ("pulse", "space", "carrier", "timeout"):
            if i + 1 >= len(words) or not _is_number(words[i + 1]):
                raise LircError(f"{word!r} must be followed by a number")
            value, i = int(words[i + 1]), i + 2
            if word == "carrier":
                carrier = value
            elif word != "timeout" and (burst or word == "pulse"):
                _append(burst, value, pulse=word == "pulse")
            continue
        if word[:1] not in ("+", "-") or not _is_number(word[1:]):
            raise LircError(
                f"cannot read {words[i]!r}: expected +PULSE, -SPACE,"
                " or 'pulse N' / 'space N' / 'carrier N'"
            )
        pulse = word[0] == "+"
        if burst and i in line_starts and pulse == (len(burst) % 2 == 1):
            raise LircError(
                f"a line starting with {words[i]!r} does not continue the one"
                " before: give one burst at a time, or the pause between them"
            )
        if burst or pulse:
            _append(burst, int(word[1:]), pulse=pulse)
        i += 1
    return _finish(burst), carrier


def format_timings(timings):
    """Formats timings the way `ir-ctl -s` reads them: '+9000 -4500 +560'."""
    return " ".join(
        f"{'+' if i % 2 == 0 else '-'}{t}" for i, t in enumerate(timings)
    )
