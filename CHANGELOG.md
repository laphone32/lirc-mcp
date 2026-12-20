# Changelog

## Unreleased

- `--http HOST:PORT` serves clients on other hosts over Streamable HTTP. Each
  client has a named token in `--token-file`, required unless listening on a
  loopback address; the Host and Origin headers are checked (`--allowed-host`
  adds names).
- The audit log records the client of each call made with a token.
- Fixed: `waited_s` of `ir_receive` is the time it waited, not the timeout.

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
