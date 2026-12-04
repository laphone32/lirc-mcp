# Changelog

## 0.1.0 (2026-12-04)

First release.

- Tools `list_devices`, `ir_receive`, `ir_send`, `capture` with structured
  results and tool annotations.
- Devices given as `--device [ALIAS=]/dev/lircN|usb:VID:PID[:SERIAL][:send]`,
  pinned to their USB identity or place of attachment; every opened device is
  verified against sysfs.
- `ir_send` accepts `ir-ctl` text and repeats; optional carrier measurement;
  cancellable calls.
- One send or carrier measurement per device at a time; the capture directory
  is checked at startup.
- `--log` audit log, `--resolve`, `--scan` with USB diagnosis, `--version`.
