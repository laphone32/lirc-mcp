"""The HTTP transport: options, authentication, cancelling and shutdown."""

import asyncio
import contextlib
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time

import pytest
from conftest import SRC_DIR

from lirc_mcp import http_transport, server

# f-strings with nested quotes, see server.py
# pylint: disable=inconsistent-quotes

TOKENS = {"laptop": "laptop-token-0123456789", "desk": "desk-token-0123456789"}
MODES = ["legacy", "2026-07-28"]
# 21 bursts in 4 s
SLOW = {"device": "ir", "timings_us": [560], "repeat": 20}
SLOW["repeat_gap_us"] = 200_000

# A client in a process of its own, to be killed in the middle of a call
KILLED_CLIENT = """
import asyncio, json, sys
from test_http import connect
async def main(port, mode, args):
    async with connect(port, "laptop", mode) as client:
        await client.call_tool("ir_send", args)
asyncio.run(main(int(sys.argv[1]), sys.argv[2], json.loads(sys.argv[3])))
"""


@pytest.fixture(autouse=True)
def fixture_no_proxy(monkeypatch):
    """Keeps requests to this machine away from any configured proxy."""
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "127.0.0.1,localhost")


def free_port():
    """Returns a TCP port nobody listens on."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_for(condition, seconds=10):
    """Waits until condition() is true; returns its value."""
    deadline = time.monotonic() + seconds
    while not (value := condition()):
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.02)
    return value


@contextlib.asynccontextmanager
async def connect(port, name="laptop", mode="auto"):
    """An MCP client of the server at port, with the token of name."""
    # pylint: disable=import-outside-toplevel
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client
    from mcp.shared._httpx_utils import create_mcp_http_client

    headers = {"Authorization": f"Bearer {TOKENS[name]}"} if name else {}
    async with create_mcp_http_client(headers=headers) as http:
        transport = streamable_http_client(
            f"http://127.0.0.1:{port}/mcp", http_client=http
        )
        async with Client(transport, mode=mode) as client:
            yield client


class HttpServer:
    """The server for a fake device 'ir', run by a thread."""

    def __init__(self, lirc, log_path, tokens):
        import uvicorn  # pylint: disable=import-outside-toplevel

        self.log_path = log_path
        address = http_transport.Address("127.0.0.1", free_port())
        self.port = address.port
        mcp = server.build_server(
            server.load_devices([f"ir={lirc.path}:send"]),
            log=server.AuditLog(str(log_path)),
            tokens=tokens,
        )
        self.uvicorn = uvicorn.Server(
            http_transport.uvicorn_config(
                mcp, address, http_transport.allowed_hosts(address)
            )
        )
        self.thread = threading.Thread(target=self.uvicorn.run, daemon=True)
        self.thread.start()
        wait_for(lambda: self.uvicorn.started)

    def log(self):
        """Returns the entries of the audit log."""
        return [
            json.loads(line) for line in self.log_path.read_text().splitlines()
        ]

    def stop(self):
        """Shuts down as on a signal."""
        self.uvicorn.should_exit = True
        self.thread.join(10)
        assert not self.thread.is_alive()


@pytest.fixture(name="start_http")
def fixture_start_http(lirc, tmp_path):
    """Returns a factory of running servers."""
    servers = []

    def start(tokens=None):
        servers.append(HttpServer(lirc, tmp_path / "audit.jsonl", tokens))
        return servers[-1]

    yield start
    for s in servers:
        s.stop()


def post(port, headers):
    """Sends a list_tools request; returns the HTTP status."""
    import httpx2  # pylint: disable=import-outside-toplevel

    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    return httpx2.post(
        f"http://127.0.0.1:{port}/mcp", json=body, headers=headers
    ).status_code


# --- options ---------------------------------------------------------------
@pytest.mark.parametrize(
    "text, host, port, loopback",
    [
        ("127.0.0.1:8765", "127.0.0.1", 8765, True),
        ("localhost:1", "localhost", 1, True),
        ("[::1]:8765", "::1", 8765, True),
        ("0.0.0.0:8765", "0.0.0.0", 8765, False),
        ("[::]:8765", "::", 8765, False),
        ("livingroom:65535", "livingroom", 65535, False),
    ],
)
def test_parse_address(text, host, port, loopback):
    address = http_transport.parse_address(text)
    assert (address.host, address.port) == (host, port)
    assert address.is_loopback == loopback
    assert str(address) == text


@pytest.mark.parametrize(
    "text",
    ["", "8765", ":8765", "host", "host:0", "host:65536", "host:x", "::1"]
    + ["[::1]", "[host]:1", "http://host:1", "a b:1", "host:1/mcp", "*:1"],
)
def test_bad_address(text):
    with pytest.raises(http_transport.HttpConfigError):
        http_transport.parse_address(text)


def test_allowed_hosts(monkeypatch):
    monkeypatch.setattr(socket, "gethostname", lambda: "LivingRoom")
    any_address = http_transport.parse_address("0.0.0.0:8765")
    hosts = http_transport.allowed_hosts(
        any_address, ["192.168.1.20", "ir.example:443", "fd00::1"]
    )
    for host in ("localhost:*", "[::1]:*", "LivingRoom:*", "livingroom:*"):
        assert host in hosts
    assert "192.168.1.20" in hosts and "192.168.1.20:*" in hosts
    assert "ir.example:443" in hosts and "ir.example:*" not in hosts
    assert "[fd00::1]:*" in hosts
    assert not any(h.startswith("0.0.0.0") for h in hosts)
    one_address = http_transport.parse_address("10.0.0.5:8765")
    assert "10.0.0.5:*" in http_transport.allowed_hosts(one_address)
    with pytest.raises(http_transport.HttpConfigError):
        http_transport.allowed_hosts(any_address, ["*"])


def write_tokens(path, text, mode=0o600):
    """Writes a token file; returns its path as a string."""
    path.write_text(text)
    path.chmod(mode)
    return str(path)


def test_load_tokens(tmp_path):
    text = "# clients\n\n" + "".join(f"{n}  {t}\n" for n, t in TOKENS.items())
    path = write_tokens(tmp_path / "tokens", text)
    assert http_transport.load_tokens(path) == TOKENS


@pytest.mark.parametrize(
    "text, mode, message",
    [
        ("a 0123456789abcdef", 0o640, "accessible to other users"),
        ("a 0123456789abcdef", 0o604, "accessible to other users"),
        ("# none\n", 0o600, "contains no tokens"),
        ("0123456789abcdef", 0o600, "line 1: expected 'NAME TOKEN'"),
        ("a secret", 0o600, "at least 16"),
        ("a 0123456789abcdef\u00e9", 0o600, "at least 16"),
        ("a/b 0123456789abcdef", 0o600, "a name may only contain"),
        ("a 0123456789abcdef\na 0123456789abcdeg", 0o600, "listed twice"),
        ("a 0123456789abcdef\nb 0123456789abcdef", 0o600, "has this token"),
    ],
)
def test_bad_token_file(tmp_path, text, mode, message):
    path = write_tokens(tmp_path / "tokens", text, mode)
    with pytest.raises(http_transport.HttpConfigError) as info:
        http_transport.load_tokens(path)
    assert message in str(info.value)
    # the directory is named after the test parameters
    assert "0123456789" not in str(info.value).replace(path, "")


@pytest.mark.parametrize(
    "args, code, message",
    [
        (["--http", "0.0.0.0:1"], 1, "give a --token-file"),
        (["--http", "nonsense"], 1, "expected HOST:PORT"),
        (["--http", "127.0.0.1:1", "--allowed-host", "a b"], 1, "'a b'"),
        (["--http", "0.0.0.0:1", "--token-file", "/nope"], 1, "cannot read"),
        (["--token-file", "/nope"], 2, "need --http"),
        (["--allowed-host", "x"], 2, "need --http"),
    ],
)
def test_unsafe_options_stop_startup(monkeypatch, capsys, args, code, message):
    argv = ["lirc-mcp", "--device", "usb:dead:beef", *args]
    monkeypatch.setattr(sys, "argv", argv)
    try:
        result = server.main()
    except SystemExit as e:
        result = e.code
    assert result == code
    assert message in capsys.readouterr().err


# --- requests --------------------------------------------------------------
def test_only_known_tokens_and_hosts(start_http):
    port = start_http(TOKENS).port
    good = {"Authorization": f"Bearer {TOKENS['desk']}"}
    assert post(port, {}) == 401
    assert post(port, {"Authorization": "Bearer wrong"}) == 401
    assert post(port, {"Authorization": f"Basic {TOKENS['desk']}"}) == 401
    assert post(port, {**good, "Host": "evil.example"}) == 421
    assert post(port, {**good, "Host": f"evil.example:{port}"}) == 421
    assert post(port, {**good, "Origin": "http://evil.example"}) == 403


def test_without_tokens_the_host_is_still_checked(start_http):
    port = start_http().port
    assert post(port, {"Host": f"evil.example:{port}"}) == 421

    async def call():
        async with connect(port, name=None) as client:
            return await client.call_tool("list_devices", {})

    assert not asyncio.run(call()).is_error


@pytest.mark.parametrize("mode", MODES)
def test_clients_are_logged_and_share_the_locks(start_http, lirc, mode):
    http = start_http(TOKENS)
    quick = {**SLOW, "repeat": 3}

    async def call():
        async with (
            connect(http.port, "laptop", mode) as laptop,
            connect(http.port, "desk", mode) as desk,
        ):
            first = asyncio.create_task(laptop.call_tool("ir_send", quick))
            await asyncio.sleep(0.3)
            second = await desk.call_tool("ir_send", quick)
            return await first, second

    first, second = asyncio.run(call())
    assert not first.is_error
    assert second.is_error and "'ir' is busy" in second.content[0].text
    assert lirc.sent() == [560] * 4
    assert [(e["client"], e["ok"]) for e in http.log()] == [
        ("desk", False),
        ("laptop", True),
    ]


def assert_send_stopped(http, lirc):
    """Checks that a SLOW send ended early."""
    (entry,) = wait_for(http.log, 2)
    assert entry["client"] == "laptop"
    assert "cancelled after" in entry["error"]
    assert 1 <= len(lirc.sent()) < 21


@pytest.mark.parametrize("mode", MODES)
def test_cancel_stops_a_send(start_http, lirc, mode):
    http = start_http(TOKENS)

    async def call():
        async with connect(http.port, "laptop", mode) as client:
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(client.call_tool("ir_send", SLOW), 0.7)
            # while still connected: it is the cancel that stops the send
            await asyncio.to_thread(assert_send_stopped, http, lirc)

    asyncio.run(call())


@contextlib.contextmanager
def sending_process(http, lirc, mode, args):
    """A client process, once its ir_send has begun."""
    path = os.pathsep.join([SRC_DIR, os.path.dirname(__file__)])
    with subprocess.Popen(
        [sys.executable, "-c", KILLED_CLIENT]
        + [str(http.port), mode, json.dumps(args)],
        env={**os.environ, "PYTHONPATH": path},
        stderr=subprocess.DEVNULL,
    ) as process:
        try:
            wait_for(lambda: lirc.sent(0.02), 20)
            yield process
        finally:
            process.kill()


def test_killed_client_stops_a_send(start_http, lirc):
    http = start_http(TOKENS)
    with sending_process(http, lirc, "2026-07-28", SLOW) as process:
        process.kill()
        (entry,) = wait_for(http.log, 2)
    assert "cancelled after" in entry["error"]


def test_killed_legacy_client_does_not_stop_a_send(start_http, lirc):
    """A known limit (see the README): the send is bounded, and ends."""
    http = start_http(TOKENS)
    args = {**SLOW, "repeat": 5}
    with sending_process(http, lirc, "legacy", args) as process:
        process.kill()
        (entry,) = wait_for(http.log, 5)
    assert entry["ok"] and entry["result"]["times_sent"] == 6


@pytest.mark.parametrize("mode", MODES)
def test_shutdown_stops_a_send(start_http, lirc, mode):
    http = start_http(TOKENS)
    args = {**SLOW, "repeat_gap_us": 1_000_000}  # 20 s
    with sending_process(http, lirc, mode, args):
        start = time.monotonic()
        http.stop()
        assert time.monotonic() - start < 6
        (entry,) = wait_for(http.log, 2)
    assert "cancelled after" in entry["error"]


def test_command_line_server(tmp_path):
    """The real entry point; SIGTERM ends it although a client is connected."""
    tokens = write_tokens(tmp_path / "tokens", f"laptop {TOKENS['laptop']}\n")
    log, port = tmp_path / "audit.jsonl", free_port()
    args = ["--device", "ir=usb:dead:beef", "--http", f"127.0.0.1:{port}"]
    args += ["--token-file", tokens, "--log", str(log)]
    with subprocess.Popen(
        [sys.executable, "-m", "lirc_mcp", *args],
        env={**os.environ, "PYTHONPATH": SRC_DIR},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ) as process:

        def listening():
            with socket.socket() as s:
                return s.connect_ex(("127.0.0.1", port)) == 0

        async def session():
            async with connect(port, "laptop", "legacy") as client:
                tools = {t.name for t in (await client.list_tools()).tools}
                denied = await client.call_tool(
                    "ir_send", {"device": "ir", "timings_us": [560]}
                )
                process.send_signal(signal.SIGTERM)
                await asyncio.to_thread(process.wait, 10)
                return tools, denied

        try:
            wait_for(listening, 20)
            tools, denied = asyncio.run(session())
        finally:
            process.kill()
    assert tools == {"list_devices", "capture", "ir_receive", "ir_send"}
    assert "sending is not allowed for 'ir'" in denied.content[0].text
    start, call = [json.loads(line) for line in log.read_text().splitlines()]
    assert start["listen"] == f"127.0.0.1:{port}"
    assert start["clients"] == ["laptop"]
    assert call["client"] == "laptop"
    assert TOKENS["laptop"] not in log.read_text()
