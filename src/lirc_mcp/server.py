"""lirc-mcp: MCP server for infrared (LIRC) devices on this host.

The agent may use only the devices given with --device. A /dev/lircN is pinned
at startup to its USB identity, or, if that cannot tell it apart, to where it
is attached, so a renumbered node cannot point the agent at another device.
Receiving is always allowed; sending needs :send.
Stopping the server is what takes the access away.

Usage:
  lirc-mcp --device SPEC [--device SPEC ...] [--capture-dir DIR] [--log FILE]
                                    run as an MCP stdio server
  lirc-mcp --device SPEC ... --http HOST:PORT [--token-file FILE]
           [--allowed-host HOST ...]
                                    serve MCP clients over HTTP instead
  lirc-mcp --resolve --device SPEC ...
                                    check the devices, print pinned SPECs
  lirc-mcp --scan                   list the USB LIRC devices of this host

SPEC is [ALIAS=]TARGET[:send], TARGET either /dev/lircN or usb:VID:PID[:SERIAL]
(e.g. /dev/lirc0:send, tv=usb:04d8:f58b:352). ALIAS defaults to the USB
product name, e.g. usb-infrared-transceiver.
"""

# black and ruff format write strings nested in f-strings with single quotes
# (f"{d['vid']}"), which pylint's quote consistency check misreads.
# pylint: disable=inconsistent-quotes

import argparse
import contextlib
import datetime
import errno
import json
import math
import os
import re
import stat
import sys
import threading
import time

try:  # pydantic (used by mcp) needs this TypedDict before Python 3.12
    from typing_extensions import TypedDict
except ImportError:  # pragma: no cover
    from typing import TypedDict

from lirc_mcp import __version__, http_transport, lirc_dev

SYSFS_CLASS = "/sys/class"
SYSFS_USB_DEVICES = "/sys/bus/usb/devices"
USB_CLASSES = {
    "02": "CDC",
    "03": "HID",
    "08": "storage",
    "09": "hub",
    "0a": "CDC-data",
    "fe": "app",
    "ff": "vendor",
}
KERNEL_NODE_CLASSES = ("lirc", "hidraw", "input", "tty")
# Limits and defaults of the tools (also reported by list_devices)
MAX_SEND_VALUES = 1023  # the kernel accepts up to 1024 values per write
MAX_SEND_REPEAT = 20
DEFAULT_REPEAT_GAP_US = 40_000
MAX_REPEAT_GAP_US = 1_000_000
DEFAULT_CARRIER_HZ = 38000
DEFAULT_RECEIVE_SECONDS = 10.0
MIN_RECEIVE_SECONDS = 0.1
MAX_RECEIVE_SECONDS = 60.0
DEFAULT_GAP_SECONDS = 0.15  # silence that ends a burst without timeout marker
MIN_GAP_SECONDS = 0.01
MAX_GAP_SECONDS = 5.0
MAX_CAPTURE_SECONDS = 60.0
MAX_CAPTURE_SUMMARY = 20  # bursts listed in capture results
ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
SPEC_RE = re.compile(
    r"^(?:(?P<alias>[^=]*)=)?"
    r"(?P<target>/[^:]+"
    r"|usb:(?P<vid>[0-9a-fA-F]{4}):(?P<pid>[0-9a-fA-F]{4})"
    r"(?::(?!send$)(?P<serial>[^:\s]+))?)"
    r"(?::(?P<perm>send))?$"
)
SPEC_FORMAT = "[ALIAS=]/dev/lircN[:send] or [ALIAS=]usb:VID:PID[:SERIAL][:send]"


class SpecError(Exception):
    """A --device SPEC is invalid."""


class DeviceError(Exception):
    """A device operation failed or is not allowed."""


# ---------------------------------------------------------------------------
# Device discovery (sysfs)
# ---------------------------------------------------------------------------
def _read_attr(path, name):
    try:
        with open(os.path.join(path, name), encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def scan_usb_nodes(cls):
    """Returns info dicts for the USB-backed /dev nodes of a sysfs class."""
    found = []
    base = os.path.join(SYSFS_CLASS, cls)
    try:
        names = sorted(os.listdir(base))
    except OSError:
        return found
    for name in names:
        iface = os.path.realpath(os.path.join(base, name))
        usb = iface
        while usb != "/" and not os.path.exists(os.path.join(usb, "idVendor")):
            usb = os.path.dirname(usb)
        if usb == "/":
            continue  # not a USB device (e.g. a built-in UART or a virtual tty)
        # The node sits below the interface (usb-serial: below a port of it)
        iface_dir = iface
        while iface_dir != usb and not os.path.exists(
            os.path.join(iface_dir, "bInterfaceNumber")
        ):
            iface_dir = os.path.dirname(iface_dir)
        found.append(
            {
                "dev": f"/dev/{name}",
                "vid": _read_attr(usb, "idVendor").lower(),
                "pid": _read_attr(usb, "idProduct").lower(),
                "serial": _read_attr(usb, "serial"),
                "interface": _read_attr(iface_dir, "bInterfaceNumber").lower(),
                "manufacturer": _read_attr(usb, "manufacturer"),
                "product": _read_attr(usb, "product"),
                "driver": _driver_of(iface_dir),
            }
        )
    return found


def usb_name(info):
    """Returns 'manufacturer product' of a USB info dict."""
    return f"{info['manufacturer']} {info['product']}".strip()


def _driver_of(path):
    link = os.path.join(path, "driver")
    return (
        os.path.basename(os.path.realpath(link)) if os.path.exists(link) else ""
    )


def scan_usb_all():
    """Returns every USB device with its interfaces and drivers (diagnosis)."""
    base = SYSFS_USB_DEVICES
    try:
        names = sorted(os.listdir(base))
    except OSError:
        return []
    devices = []
    for name in names:
        path = os.path.join(base, name)
        if ":" in name or not os.path.exists(os.path.join(path, "idVendor")):
            continue
        ifaces = []
        for sub in sorted(os.listdir(path)):
            ipath = os.path.join(path, sub)
            if not sub.startswith(name + ":") or not os.path.exists(
                os.path.join(ipath, "bInterfaceClass")
            ):
                continue
            cls = _read_attr(ipath, "bInterfaceClass").lower()
            ifaces.append(
                {
                    "number": _read_attr(ipath, "bInterfaceNumber").lower(),
                    "class": cls,
                    "class_name": USB_CLASSES.get(cls, cls),
                    "driver": _driver_of(ipath),
                }
            )
        devices.append(
            {
                "bus": name,
                "sysfs": os.path.realpath(path),
                "vid": _read_attr(path, "idVendor").lower(),
                "pid": _read_attr(path, "idProduct").lower(),
                "serial": _read_attr(path, "serial"),
                "manufacturer": _read_attr(path, "manufacturer"),
                "product": _read_attr(path, "product"),
                "interfaces": ifaces,
            }
        )
    return devices


def kernel_nodes(sysfs_dir):
    """Returns the lirc/hidraw/input /dev nodes kernel drivers made for it."""
    nodes = []
    for cls in KERNEL_NODE_CLASSES:
        try:
            names = sorted(os.listdir(os.path.join(SYSFS_CLASS, cls)))
        except OSError:
            continue
        for name in names:
            if cls == "input" and not name.startswith("event"):
                continue
            if os.path.realpath(
                os.path.join(SYSFS_CLASS, cls, name)
            ).startswith(sysfs_dir + "/"):
                nodes.append(
                    f"/dev/input/{name}" if cls == "input" else f"/dev/{name}"
                )
    return nodes


def _no_lirc_hint(d, nodes):
    """Explains why a USB device has no LIRC node."""
    drivers = sorted({i["driver"] for i in d["interfaces"] if i["driver"]})
    hint = f"{d['bus']}: no LIRC node"
    if "cdc_acm" in drivers:
        hint += (
            " (bound as a serial port: is its IR driver blacklisted or"
            " unloaded? e.g. 'sudo modprobe ir_toy' and re-plug)"
        )
    elif not drivers:
        hint += " (no driver bound to any interface)"
    else:
        hint += f" (drivers: {', '.join(drivers)})"
    if nodes:
        hint += f"; it has {' '.join(nodes)}"
    return hint + "."


def print_usb_diagnosis():
    """Prints all USB devices and hints why none has a usable device node."""
    devices = [
        d
        for d in scan_usb_all()
        if d["interfaces"]
        and not all(i["class"] == "09" for i in d["interfaces"])
    ]
    if not devices:
        print(
            "No USB devices at all (besides hubs) under /sys/bus/usb/devices."
        )
        print("Is it plugged in? Watch 'dmesg -w' while re-plugging it.")
        return
    print("All USB devices:")
    hints = []
    for d in devices:
        ids = f"vid={d['vid']} pid={d['pid']} serial={d['serial'] or '-'}"
        print(f"  {d['bus']:<8} {ids}  {usb_name(d)}".rstrip())
        for i in d["interfaces"]:
            print(
                f"      interface {i['number']}: class {i['class']}"
                f" ({i['class_name']}) driver={i['driver'] or 'NONE'}"
            )
        nodes = kernel_nodes(d["sysfs"])
        if nodes:
            print(f"      kernel device nodes: {' '.join(nodes)}")
        if "/dev/lirc" not in " ".join(nodes):
            hints.append(_no_lirc_hint(d, nodes))
    print()
    for hint in hints:
        print(hint)
    print(
        "lirc-mcp needs a LIRC node (/dev/lircN) made by a kernel IR driver"
        " (e.g. ir_toy, mceusb, streamzap); 'dmesg' shows what happened when"
        " the device was plugged in."
    )


def is_lirc_node(path):
    """Returns whether path is /dev/<name> of a LIRC device (USB or not)."""
    return os.path.dirname(path) == "/dev" and os.path.basename(
        path
    ) in _listdir(os.path.join(SYSFS_CLASS, "lirc"))


def sysfs_dev(path):
    """Returns (major, minor) of a LIRC /dev node as sysfs lists it, or None."""
    if os.path.dirname(path) != "/dev":
        return None
    text = _read_attr(
        os.path.join(SYSFS_CLASS, "lirc", os.path.basename(path)), "dev"
    )
    try:
        major, minor = text.split(":")
        return int(major), int(minor)
    except ValueError:
        return None


def _listdir(path):
    try:
        return os.listdir(path)
    except OSError:
        return []


def sysfs_location(path):
    """Returns where a LIRC /dev node is attached, or None.

    That is the sysfs directory of the parent of its rc device (a USB
    interface, a platform device, ...), which renumbering does not change.
    """
    if not is_lirc_node(path):
        return None
    real = os.path.realpath(
        os.path.join(SYSFS_CLASS, "lirc", os.path.basename(path))
    )
    return re.sub(r"/rc(/rc\d+)?/lirc\d+$", "", real)


def _identity(info):
    """Returns the USB identity of an info dict, or None for non-USB."""
    if info is None:
        return None
    return info["vid"], info["pid"], info["serial"].lower()


def locate(dev):
    """Returns (device path, usb info or None) of a device.

    Raises DeviceError if the device is absent, ambiguous, not LIRC, or if a
    pinned path now leads to another device.
    """
    if dev["path"]:
        real = os.path.realpath(dev["path"])
        if not real.startswith("/dev/"):
            raise DeviceError(
                f"{dev['path']} does not resolve to a path under /dev"
            )
        if not is_lirc_node(real):
            try:
                mode = os.stat(real).st_mode
            except FileNotFoundError as e:
                raise DeviceError(
                    f"{dev['path']} is not present (unplugged?)"
                ) from e
            if not stat.S_ISCHR(mode):
                raise DeviceError(f"{real} is not a character device")
            raise DeviceError(
                f"{dev['path']} is not a LIRC device (see --scan)"
            )
        info = next(
            (u for u in scan_usb_nodes("lirc") if u["dev"] == real), None
        )
        if "expect" in dev and dev["expect"] != (
            sysfs_location(real),
            _identity(info),
        ):
            raise DeviceError(
                f"{dev['path']} is not the device it was at startup (moved or"
                " replaced?); restart the server to accept it"
            )
        return real, info
    want = dev["match"]
    hits = [
        u
        for u in scan_usb_nodes("lirc")
        if all(u.get(k, "").lower() == v for k, v in want.items())
    ]
    if not hits:
        raise DeviceError(f"no LIRC device matches {want} (unplugged?)")
    if len(hits) > 1:
        raise DeviceError(
            f"{len(hits)} devices match {want}: {[h['dev'] for h in hits]};"
            " add the serial number"
        )
    return hits[0]["dev"], hits[0]


# ---------------------------------------------------------------------------
# --device SPECs
# ---------------------------------------------------------------------------
def parse_spec(spec):
    """Parses one SPEC into a device dict (no sysfs access)."""
    m = SPEC_RE.match(spec)
    if not m:
        raise SpecError(f"{spec!r}: expected {SPEC_FORMAT}")
    if m["alias"] is not None and not ALIAS_RE.match(m["alias"]):
        raise SpecError(
            f"{spec!r}: alias may only contain letters, digits, '-' and '_'"
        )
    match = None
    if m["vid"]:
        match = {"vid": m["vid"].lower(), "pid": m["pid"].lower()}
        if m["serial"]:
            match["serial"] = m["serial"].lower()
    return {
        "alias": m["alias"],
        "path": None if match else m["target"],
        "match": match,
        "allow_send": m["perm"] == "send",
    }


def format_spec(alias, dev):
    """Returns the SPEC of a device: alias=target[:send]."""
    if dev["path"]:
        target = dev["path"]
    else:
        match = dev["match"]
        if "serial" in match and not _fits_spec(match):
            match = {"vid": match["vid"], "pid": match["pid"]}
        target = "usb:" + ":".join(
            match[k] for k in ("vid", "pid", "serial") if k in match
        )
    return f"{alias}={target}{':send' if dev['allow_send'] else ''}"


def _fits_spec(match):
    """Whether a USB identity reads back unchanged from its SPEC."""
    # without ':send', the strictest case: a serial 'send' would be taken as it
    spec = "a=usb:" + ":".join(
        match[k] for k in ("vid", "pid", "serial") if k in match
    )
    try:
        return parse_spec(spec)["match"] == match
    except SpecError:
        return False


def pin(dev):
    """Binds a /dev path to the device that is there now.

    A USB device with a unique identity is then found by that identity. Any
    other stays on its path, and must keep its identity and the place where it
    is attached. dev["warning"] says if the SPEC cannot express all of this.

    Returns (device dict, usb info or None); raises DeviceError if absent.
    """
    if not dev["path"]:
        try:
            return dev, locate(dev)[1]
        except DeviceError:
            return dev, None  # may be plugged in later
    path, info = locate(dev)
    if info is not None:
        match = {"vid": info["vid"], "pid": info["pid"]}
        if info["serial"]:
            match["serial"] = info["serial"].lower()
        pinned = {**dev, "path": None, "match": match}
        try:
            unique = locate(pinned)[0] == path
        except DeviceError:
            unique = False  # identical devices, e.g. without serial numbers
        if unique:
            if "serial" in match and not _fits_spec(match):
                pinned["warning"] = (
                    f"the serial {info['serial']!r} cannot be written in a"
                    " SPEC: this server requires it, but the SPEC printed by"
                    " --resolve matches vendor and product only"
                )
            return pinned, info
    location = sysfs_location(path)
    if location is None:
        raise DeviceError(f"{dev['path']} is not present (unplugged?)")
    why = (
        "is not a USB device" if info is None else "has no unique USB identity"
    )
    kept = {
        **dev,
        "expect": (location, _identity(info)),
        "warning": (
            f"{dev['path']} {why}: pinned to where it is attached, for this run"
            " only; its SPEC stays a path"
        ),
    }
    return kept, info


def _slug(text):
    """Returns a lower-case alias made of letters, digits and '-'."""
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:40].strip("-")


def load_devices(specs, require_present=False):
    """Parses and pins SPECs; returns {alias: device dict}."""
    parsed = [(spec, parse_spec(spec)) for spec in specs]
    explicit = [d["alias"] for _, d in parsed if d["alias"]]
    for alias in explicit:
        if explicit.count(alias) > 1:
            raise SpecError(f"alias {alias!r} is given to more than one device")
    devices, seen = {}, {}
    for spec, parsed_dev in parsed:
        dev, info = pin(parsed_dev)
        if require_present and info is None and not dev["path"]:
            locate(dev)  # raises: not present
        ident = (dev["path"], tuple(sorted((dev["match"] or {}).items())))
        if ident in seen:
            raise SpecError(f"{spec!r}: same device as {seen[ident]!r}")
        seen[ident] = spec
        alias = dev.pop("alias")
        if not alias:  # a default: number it past the aliases already taken
            base = (
                _slug(info["product"] or usb_name(info)) if info else ""
            ) or "lirc"
            alias, n = base, 2
            while alias in devices or alias in explicit:
                alias, n = f"{base}-{n}", n + 1
        devices[alias] = dev
    return devices


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def clamp(value, low, high):
    """Returns value as a float limited to [low, high]; NaN counts as low."""
    value = float(value)
    if math.isnan(value):
        return low
    return max(low, min(value, high))


_NOFOLLOW_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def _open_capture_parent(capture_dir):
    """Returns (fd of the parent of capture_dir, name of capture_dir in it)."""
    parent, name = os.path.split(os.path.abspath(capture_dir))
    try:
        return os.open(parent, _NOFOLLOW_DIR), name
    except OSError as e:
        raise DeviceError(
            f"the parent of {capture_dir} is missing or not a plain directory:"
            f" {e}"
        ) from e


def _open_capture_dir(capture_dir, parent_fd, name):
    """Returns an fd of capture_dir, refusing a symlink."""
    try:
        return os.open(name, _NOFOLLOW_DIR, dir_fd=parent_fd)
    except OSError as e:
        raise DeviceError(
            f"{capture_dir} is not a plain directory (symlink?): {e}"
        ) from e


def check_capture_dir(capture_dir):
    """Raises DeviceError if captures could not be saved; creates nothing."""
    parent_fd, name = _open_capture_parent(capture_dir)
    try:
        try:
            os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            target = os.path.dirname(os.path.abspath(capture_dir))
        else:
            os.close(_open_capture_dir(capture_dir, parent_fd, name))
            target = capture_dir
    finally:
        os.close(parent_fd)
    if not os.access(target, os.W_OK | os.X_OK):
        raise DeviceError(f"no permission to write in {target}")


def write_capture(capture_dir, stem, ext, data):
    """Creates a new file in capture_dir without following symlinks.

    Others, such as the agent, may be able to write to capture_dir, and could
    plant symlinks (for the directory itself or a predictable file name) to
    make this process overwrite files elsewhere. Opening relative to a
    directory fd with O_NOFOLLOW | O_EXCL rules that out. Returns the path
    written.
    """
    parent_fd, name = _open_capture_parent(capture_dir)
    try:
        try:
            os.mkdir(name, 0o755, dir_fd=parent_fd)
        except FileExistsError:
            pass
        dir_fd = _open_capture_dir(capture_dir, parent_fd, name)
    finally:
        os.close(parent_fd)
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        for n in range(100):
            fname = f"{stem}{f'-{n}' if n else ''}.{ext}"
            try:
                fd = os.open(fname, flags | os.O_CLOEXEC, 0o644, dir_fd=dir_fd)
            except FileExistsError:
                continue
            except OSError as e:
                if e.errno == errno.ELOOP:
                    continue
                raise
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            return os.path.join(capture_dir, fname)
        raise DeviceError(f"no free file name for {stem} in {capture_dir}")
    finally:
        os.close(dir_fd)


def capture_stem(alias, tag):
    """Returns '<alias>-<timestamp>[-<tag>]' for a capture file name."""
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    return f"{alias}-{stamp}{'-' + tag if tag else ''}"


# ---------------------------------------------------------------------------
# Audit log
# ---------------------------------------------------------------------------
def _json_safe(value):
    """Returns value, with NaN or infinity (not valid JSON) as a string."""
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    return value


class AuditLog:
    """Appends one JSON line per event to a file (--log).

    Keep the file where the agent cannot write, so that it cannot rewrite what
    it did. A failed write is reported on stderr and does not stop the tool.
    """

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        if path:
            os.makedirs(os.path.dirname(os.path.abspath(path)), 0o700, True)
            flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_CLOEXEC
            os.close(os.open(path, flags, 0o600))  # fail early if unusable

    def write(self, event, **fields):
        """Logs an event with a timestamp; does nothing without a path."""
        if not self.path:
            return
        entry = {
            "time": datetime.datetime.now()
            .astimezone()
            .isoformat(timespec="milliseconds"),
            "event": event,
            **{k: _json_safe(v) for k, v in fields.items()},
        }
        line = json.dumps(entry, ensure_ascii=False) + "\n"
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_CLOEXEC
        try:
            with self.lock:
                fd = os.open(self.path, flags, 0o600)
                try:
                    os.write(fd, line.encode())
                finally:
                    os.close(fd)
        except OSError as e:
            print(f"lirc-mcp: cannot write {self.path}: {e}", file=sys.stderr)


# ---------------------------------------------------------------------------
# MCP server
# ---------------------------------------------------------------------------
class UsbIdentity(TypedDict):
    """USB identity of a device."""

    vid: str
    pid: str
    serial: str
    name: str


class DeviceInfo(TypedDict):
    """One entry of list_devices."""

    alias: str
    present: bool
    path: str | None
    error: str | None
    usb: UsbIdentity | None
    features: list[str]
    resolution_us: int | None
    timeout_us: int | None
    allow_send: bool


class Limits(TypedDict):
    """Limits this server enforces."""

    max_send_values: int
    max_send_duration_us: int
    max_send_repeat: int
    max_repeat_gap_us: int
    max_receive_seconds: float
    max_capture_seconds: float


class DeviceList(TypedDict):
    """Result of list_devices."""

    devices: list[DeviceInfo]
    capture_dir: str | None
    limits: Limits


class Received(TypedDict):
    """Result of ir_receive."""

    device: str
    received: bool
    timings_us: list[int]
    values: int
    duration_us: int
    ir_ctl: str
    carrier_hz: int | None
    overflow: bool
    waited_s: float
    notes: list[str]


class Sent(TypedDict):
    """Result of ir_send."""

    device: str
    values: int
    duration_us: int
    carrier_hz: int | None
    times_sent: int
    repeat_gap_us: int
    notes: list[str]


class BurstSummary(TypedDict):
    """Size of one captured burst."""

    values: int
    duration_us: int


class Captured(TypedDict):
    """Result of capture."""

    device: str
    path: str
    seconds: float
    burst_count: int
    bursts: list[BurstSummary]
    carrier_hz: int | None
    overflow: bool
    notes: list[str]


def _opened_check(dev, path):
    """Returns the check of a node opened as path for dev (see lirc_dev).

    The open node must be what sysfs lists at path, and dev must still resolve
    to path. Anything unknown fails the check.
    """

    def check(numbers):
        try:
            still = locate(dev)[0]
        except DeviceError:
            return False
        return still == path and sysfs_dev(path) == numbers

    return check


def _device_info(alias, dev):
    """Describes a device for list_devices."""
    result = {
        "alias": alias,
        "present": False,
        "path": None,
        "error": None,
        "usb": None,
        "features": [],
        "resolution_us": None,
        "timeout_us": None,
        "allow_send": dev["allow_send"],
    }
    try:
        path, info = locate(dev)
    except DeviceError as e:
        result["error"] = str(e)
        return result
    result.update(present=True, path=path)
    if info:
        result["usb"] = {
            "vid": info["vid"],
            "pid": info["pid"],
            "serial": info["serial"],
            "name": usb_name(info),
        }
    try:
        i = lirc_dev.info(path, _opened_check(dev, path))
        result.update(
            features=i["feature_names"],
            resolution_us=i["resolution_us"],
            timeout_us=i["timeout_us"],
        )
    except lirc_dev.LircError as e:
        result["error"] = f"features unavailable: {e}"
    return result


class DeviceLocks:
    """One lock per (device node, device-wide setting) of this process.

    The carrier, duty cycle and carrier measurement belong to the device, not
    to an open file, so overlapping calls would change them under each other.
    A busy device is refused at once: a queued send would go out at a time
    nobody asked for.
    """

    def __init__(self):
        self._locks = {}

    @contextlib.contextmanager
    def hold(self, path, activity, alias):
        """Holds the lock for activity on path; DeviceError if it is taken."""
        lock = self._locks.setdefault((path, activity), threading.Lock())
        # not 'with': this must not wait
        # pylint: disable-next=consider-using-with
        if not lock.acquire(blocking=False):
            raise DeviceError(
                f"{alias!r} is busy: another call is {activity}; retry when"
                " it has finished"
            )
        try:
            yield
        finally:
            lock.release()


def _receive(target, duration, gap, *, first_only, measure, stop):
    """Returns (bursts, carrier_hz, overflow, notes) received from a device.

    target is (path, check of the opened node).
    """
    try:
        with lirc_dev.Receiver(*target, measure_carrier=measure) as rx:
            bursts = list(
                rx.bursts(duration, gap, first_only=first_only, stop=stop)
            )
            return bursts, rx.carrier_hz, rx.overflow, rx.notes
    except lirc_dev.LircError as e:
        raise DeviceError(str(e)) from e


def build_server(devices, capture_dir=None, log=None, tokens=None):
    """Returns the MCP server for {alias: device} (tests call its tools).

    tokens, {client name: token}, are required of HTTP clients if given.
    """
    # pylint: disable=import-outside-toplevel,too-many-statements
    import anyio.to_thread
    from mcp.server import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError
    from mcp.types import ToolAnnotations

    log = log or AuditLog(None)
    locks = DeviceLocks()
    mcp = MCPServer(
        "lirc-mcp",
        instructions=(
            "Access to infrared (LIRC) devices attached to the user's host."
            " Start with list_devices. ir_receive/ir_send use timings in"
            " microseconds (pulse, space, pulse, ..., pulse); ir_send also"
            " takes ir-ctl text such as a line of a capture file. capture"
            " records many bursts to a file."
        ),
        **(http_transport.auth_options(tokens) if tokens else {}),
    )

    def measuring(target, alias, measure):
        """Holds the measurement lock of target if measure is asked for."""
        if not measure:
            return contextlib.nullcontext()
        return locks.hold(target[0], "measuring the carrier", alias)

    def guard(tool, args, fn):
        """Runs a tool: logs it, turns failures into tool errors."""
        client = http_transport.current_client()
        if client:
            args = {"client": client, **args}
        try:
            result = fn()
        except (DeviceError, lirc_dev.LircError, OSError, ValueError) as e:
            log.write(tool, **args, ok=False, error=str(e))
            raise ToolError(str(e)) from e
        except Exception as e:  # a bug: record it, then let it surface
            log.write(tool, **args, ok=False, error=repr(e))
            raise
        if tool != "list_devices":
            log.write(tool, **args, ok=True, result=result)
        return result

    async def run_tool(tool, args, fn):
        """Runs fn(stop) in a worker thread; cancelling the call sets stop.

        A cancelled call (e.g. the client gave up) returns at once, and the
        worker stops using the device within about 20 ms.
        """
        stop = threading.Event()
        try:
            return await anyio.to_thread.run_sync(
                guard, tool, args, lambda: fn(stop), abandon_on_cancel=True
            )
        finally:
            stop.set()

    def lirc_device(alias, send=False):
        """Returns (/dev path, check of the opened node) of alias."""
        if alias not in devices:
            raise DeviceError(
                f"unknown device {alias!r}; this server may use:"
                f" {sorted(devices) or 'none'}"
            )
        dev = devices[alias]
        if send and not dev["allow_send"]:
            raise DeviceError(f"sending is not allowed for {alias!r}")
        path = locate(dev)[0]
        return path, _opened_check(dev, path)

    @mcp.tool(
        title="List IR devices",
        annotations=ToolAnnotations(
            title="List IR devices", read_only_hint=True, open_world_hint=False
        ),
    )
    def list_devices() -> DeviceList:
        """Lists the devices this server may use.

        Shows presence, USB identity, device features, whether sending is
        allowed, the limits, and where captures are saved.
        """

        def body():
            return {
                "devices": [
                    _device_info(alias, dev) for alias, dev in devices.items()
                ],
                "capture_dir": capture_dir,
                "limits": {
                    "max_send_values": MAX_SEND_VALUES,
                    "max_send_duration_us": lirc_dev.MAX_SEND_DURATION_US,
                    "max_send_repeat": MAX_SEND_REPEAT,
                    "max_repeat_gap_us": MAX_REPEAT_GAP_US,
                    "max_receive_seconds": MAX_RECEIVE_SECONDS,
                    "max_capture_seconds": MAX_CAPTURE_SECONDS,
                },
            }

        return guard("list_devices", {}, body)

    @mcp.tool(
        title="Receive one IR burst",
        annotations=ToolAnnotations(
            title="Receive one IR burst",
            read_only_hint=True,
            open_world_hint=False,
        ),
    )
    async def ir_receive(
        device: str,
        timeout: float = DEFAULT_RECEIVE_SECONDS,
        gap: float = DEFAULT_GAP_SECONDS,
        measure_carrier: bool = False,
    ) -> Received:
        """Waits for one IR burst (e.g. a remote button); returns its timings.

        Press the button after calling. timings_us starts and ends with a
        pulse; ir_ctl is the same burst as text ('+9000 -4500 ...').
        received is false if nothing arrived in time.

        Args:
            device: alias from list_devices.
            timeout: how long to wait for a burst, in seconds (max 60).
            gap: seconds of silence that end a burst if the driver sends no
                timeout marker.
            measure_carrier: ask the device to measure the carrier (if it
                can; often a short-range receiver, so hold the remote close).
                Only one call per device can measure at a time.
        """

        def body(stop):
            target = lirc_device(device)
            wait = clamp(timeout, MIN_RECEIVE_SECONDS, MAX_RECEIVE_SECONDS)
            with measuring(target, device, measure_carrier):
                started = time.monotonic()
                bursts, carrier, overflow, notes = _receive(
                    target,
                    wait,
                    clamp(gap, MIN_GAP_SECONDS, MAX_GAP_SECONDS),
                    first_only=True,
                    measure=measure_carrier,
                    stop=stop,
                )
                waited = time.monotonic() - started
            burst = bursts[0] if bursts else []
            return {
                "device": device,
                "received": bool(burst),
                "timings_us": burst,
                "values": len(burst),
                "duration_us": sum(burst),
                "ir_ctl": lirc_dev.format_timings(burst),
                "carrier_hz": carrier,
                "overflow": overflow,
                "waited_s": round(waited, 2),
                "notes": notes,
            }

        args = {
            "device": device,
            "timeout": timeout,
            "gap": gap,
            "measure_carrier": measure_carrier,
        }
        return await run_tool("ir_receive", args, body)

    @mcp.tool(
        title="Send an IR burst",
        annotations=ToolAnnotations(
            title="Send an IR burst",
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=False,
            open_world_hint=True,
        ),
    )
    async def ir_send(  # pylint: disable=too-many-arguments
        device: str,
        timings_us: list[int] | None = None,
        ir_ctl: str = "",
        carrier_hz: int | None = None,
        duty_cycle: int = 0,
        repeat: int = 0,
        repeat_gap_us: int = DEFAULT_REPEAT_GAP_US,
    ) -> Sent:
        """Transmits an IR burst, if sending is allowed (see list_devices).

        Give the burst either as timings_us or as ir_ctl text, e.g. the
        ir_ctl of ir_receive or one line of a capture file. Fails at once if
        another call is sending on the device.

        Args:
            device: alias from list_devices.
            timings_us: pulse, space, ..., pulse in microseconds (odd count).
            ir_ctl: the burst as text: '+9000 -4500 +560 ...', or
                'pulse N' / 'space N' lines; a 'carrier N' line is used
                unless carrier_hz is given.
            carrier_hz: modulation frequency; default 38000 (36000-40000
                suits most remotes); 0 keeps the device's setting.
            duty_cycle: carrier duty cycle in percent; 0 keeps the setting.
            repeat: how many more times to send the burst (max 20), e.g. to
                act like a held button.
            repeat_gap_us: silence between repeats in microseconds
                (max 1000000).
        """
        args = {
            "device": device,
            "timings_us": timings_us,
            "ir_ctl": ir_ctl or None,
            "carrier_hz": carrier_hz,
            "duty_cycle": duty_cycle,
            "repeat": repeat,
            "repeat_gap_us": repeat_gap_us,
        }

        def body(stop):
            path, check = lirc_device(device, send=True)
            if (timings_us is None) == (not ir_ctl):
                raise DeviceError("give either timings_us or ir_ctl")
            timings, carrier = (
                (list(timings_us), None)
                if timings_us is not None
                else lirc_dev.parse_timings(ir_ctl)
            )
            if len(timings) > MAX_SEND_VALUES:
                raise DeviceError(
                    f"{len(timings)} values exceed the limit of"
                    f" {MAX_SEND_VALUES}"
                )
            if not 0 <= repeat <= MAX_SEND_REPEAT:
                raise DeviceError(f"repeat must be 0..{MAX_SEND_REPEAT}")
            if not 0 <= repeat_gap_us <= MAX_REPEAT_GAP_US:
                raise DeviceError(
                    f"repeat_gap_us must be 0..{MAX_REPEAT_GAP_US}"
                )
            if carrier_hz is not None:
                carrier = carrier_hz
            elif carrier is None:
                carrier = DEFAULT_CARRIER_HZ
            with locks.hold(path, "sending", device):
                notes = lirc_dev.send(
                    path,
                    timings,
                    carrier or None,
                    duty_cycle or None,
                    repeat,
                    repeat_gap_us,
                    check=check,
                    stop=stop,
                )
            carrier_note = any("carrier" in n for n in notes)
            return {
                "device": device,
                "values": len(timings),
                "duration_us": sum(timings),
                "carrier_hz": None if carrier_note else carrier or None,
                "times_sent": repeat + 1,
                "repeat_gap_us": repeat_gap_us if repeat else 0,
                "notes": notes,
            }

        return await run_tool("ir_send", args, body)

    @mcp.tool(
        title="Record IR to a file",
        annotations=ToolAnnotations(
            title="Record IR to a file",
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=False,
            open_world_hint=False,
        ),
    )
    async def capture(
        device: str,
        seconds: float,
        label: str = "",
        measure_carrier: bool = False,
    ) -> Captured:
        """Records IR bursts for a while into a new file in the capture_dir.

        One burst per line in ir-ctl format ('+9000 -4500 ...'); a line can
        be passed to ir_send as ir_ctl, or replayed with `ir-ctl -s`.

        Args:
            device: alias from list_devices.
            seconds: how long to record (max 60).
            label: short name added to the file name (letters, digits, -, _).
            measure_carrier: ask the device to measure the carrier (see
                ir_receive).
        """

        def body(stop):
            if not capture_dir:
                raise DeviceError(
                    "capture is disabled: the server was started without"
                    " --capture-dir"
                )
            tag = re.sub(r"[^A-Za-z0-9_-]", "", label)[:40]
            target = lirc_device(device)
            duration = clamp(seconds, 0.0, MAX_CAPTURE_SECONDS)
            with measuring(target, device, measure_carrier):
                bursts, carrier, overflow, notes = _receive(
                    target,
                    duration,
                    DEFAULT_GAP_SECONDS,
                    first_only=False,
                    measure=measure_carrier,
                    stop=stop,
                )
            text = (
                f"# {device}: {len(bursts)} IR bursts in {duration:.1f}s;"
                " one burst per line, µs, ir-ctl format\n"
            )
            if carrier:
                text += f"# carrier {carrier} Hz\n"
            text += "".join(lirc_dev.format_timings(b) + "\n" for b in bursts)
            out_path = write_capture(
                capture_dir, capture_stem(device, tag), "txt", text.encode()
            )
            return {
                "device": device,
                "path": out_path,
                "seconds": duration,
                "burst_count": len(bursts),
                "bursts": [
                    {"values": len(b), "duration_us": sum(b)}
                    for b in bursts[:MAX_CAPTURE_SUMMARY]
                ],
                "carrier_hz": carrier,
                "overflow": overflow,
                "notes": notes,
            }

        args = {
            "device": device,
            "seconds": seconds,
            "label": label,
            "measure_carrier": measure_carrier,
        }
        return await run_tool("capture", args, body)

    return mcp


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def describe(alias, dev):
    """One line for --resolve: SPEC, a tab, and a human summary."""
    try:
        path, info = locate(dev)
        what = usb_name(info) if info else path
    except DeviceError:
        what = "not present"
    send = "receive+send" if dev["allow_send"] else "receive only"
    return f"{format_spec(alias, dev)}\t{alias}: {what} [{send}]"


def scan():
    """Prints the USB LIRC devices, or why there are none."""
    rows = scan_usb_nodes("lirc")
    for r in rows:
        print(
            f"{r['dev']:<12} vid={r['vid']} pid={r['pid']}"
            f" serial={r['serial'] or '-'} driver={r['driver'] or '-'} "
            f" {usb_name(r)}".rstrip()
        )
    if not rows:
        print("No USB LIRC devices found.\n")
        print_usb_diagnosis()


def _http_options(args):
    """Checks the HTTP options; returns address, hosts and tokens."""
    address = http_transport.parse_address(args.http)
    if not args.token_file and not address.is_loopback:
        raise http_transport.HttpConfigError(
            f"--http {args.http} can be reached from other hosts: give a"
            " --token-file, or listen on 127.0.0.1"
        )
    return {
        "address": address,
        "hosts": http_transport.allowed_hosts(address, args.allowed_host),
        "tokens": (
            http_transport.load_tokens(args.token_file)
            if args.token_file
            else {}
        ),
    }


def main():
    """Command line entry point."""
    parser = argparse.ArgumentParser(
        prog="lirc-mcp",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--device",
        action="append",
        default=[],
        metavar="SPEC",
        help="a device the agent may use (repeatable)",
    )
    parser.add_argument(
        "--capture-dir", help="where capture() writes files (off if unset)"
    )
    parser.add_argument(
        "--log",
        metavar="FILE",
        help="append one JSON line per tool call to FILE (audit log)",
    )
    parser.add_argument(
        "--resolve",
        action="store_true",
        help="check the --device SPECs, print them pinned, and exit",
    )
    parser.add_argument(
        "--scan", action="store_true", help="list USB LIRC devices and exit"
    )
    parser.add_argument(
        "--version", action="version", version=f"lirc-mcp {__version__}"
    )
    parser.add_argument(
        "--http",
        metavar="HOST:PORT",
        help="serve over HTTP on this address instead of stdio"
        " (0.0.0.0: all IPv4 interfaces)",
    )
    parser.add_argument(
        "--token-file",
        metavar="FILE",
        help="the HTTP clients allowed to connect, one 'NAME TOKEN' per line;"
        " required unless --http is a loopback address",
    )
    parser.add_argument(
        "--allowed-host",
        action="append",
        default=[],
        metavar="HOST",
        help="another name or address by which HTTP clients reach this server"
        " (repeatable); this is not a list of clients",
    )
    args = parser.parse_args()

    if args.scan:
        scan()
        return 0
    if not args.device:
        parser.error("at least one --device is required (or use --scan)")
    if not args.http and (args.token_file or args.allowed_host):
        parser.error("--token-file and --allowed-host need --http")
    try:
        http = _http_options(args) if args.http else None
    except http_transport.HttpConfigError as e:
        print(f"lirc-mcp: {e}", file=sys.stderr)
        return 1
    try:
        devices = load_devices(args.device, require_present=args.resolve)
    except (SpecError, DeviceError) as e:
        print(f"lirc-mcp: {e}", file=sys.stderr)
        return 1
    warnings = [
        f"{alias}: {dev['warning']}"
        for alias, dev in devices.items()
        if "warning" in dev
    ]
    for warning in warnings:
        print(f"lirc-mcp: warning: {warning}", file=sys.stderr)
    if args.resolve:
        for alias, dev in devices.items():
            print(describe(alias, dev))
        return 0
    if args.capture_dir:
        try:
            check_capture_dir(args.capture_dir)
        except (DeviceError, OSError) as e:
            print(f"lirc-mcp: cannot save captures: {e}", file=sys.stderr)
            return 1
    try:
        log = AuditLog(args.log)
    except OSError as e:
        print(
            f"lirc-mcp: cannot write the log {args.log}: {e}", file=sys.stderr
        )
        return 1
    log.write(
        "start",
        pid=os.getpid(),
        devices=[format_spec(a, d) for a, d in devices.items()],
        warnings=warnings,
        **(
            {"listen": str(http["address"]), "clients": sorted(http["tokens"])}
            if http
            else {}
        ),
    )
    if http:
        http_transport.serve(
            build_server(devices, args.capture_dir, log, http["tokens"]),
            http["address"],
            http["hosts"],
        )
    else:
        build_server(devices, args.capture_dir, log).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
