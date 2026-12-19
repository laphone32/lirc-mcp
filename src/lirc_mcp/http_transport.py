"""Serves the MCP server over Streamable HTTP, for clients on other hosts.

Clients prove who they are with a bearer token from --token-file. Host and
Origin headers are checked as well, so that a web page cannot reach the server
through a browser by pointing its own domain at it (DNS rebinding).
"""

import dataclasses
import hmac
import ipaddress
import os
import re
import socket
import stat

MCP_PATH = "/mcp"
MIN_TOKEN_LENGTH = 16
MAX_SESSIONS = 64
MAX_REQUEST_BYTES = 256 * 1024  # the longest burst needs a few KiB
SHUTDOWN_SECONDS = 2  # then calls still running are cancelled
CLIENT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
TOKEN_RE = re.compile(r"[A-Za-z0-9._~+/-]+=*")  # RFC 6750
HOSTNAME_RE = re.compile(r"[A-Za-z0-9]([A-Za-z0-9._-]*[A-Za-z0-9])?")


class HttpConfigError(Exception):
    """An option of the HTTP server is invalid or unsafe."""


@dataclasses.dataclass(frozen=True)
class Address:
    """Where to listen; host is without the brackets of an IPv6 address."""

    host: str
    port: int

    def __str__(self):
        return f"{_bracketed(self.host)}:{self.port}"

    @property
    def is_loopback(self):
        """Whether only this machine can connect."""
        ip = _ip(self.host)
        return ip.is_loopback if ip else self.host.lower() == "localhost"


def _ip(host):
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def _bracketed(host):
    return f"[{host}]" if ":" in host else host


def _split_host(text):
    """Returns (host without brackets, port or None) of HOST[:PORT]."""
    error = HttpConfigError(
        f"{text!r}: expected a host name or IP address, with an optional port"
        " (IPv6: [ADDRESS]:PORT)"
    )
    if _ip(text):  # includes IPv6 without brackets
        return text, None
    m = re.fullmatch(r"(\[[^\]]+\]|[^:\[\]]+)(?::([0-9]{1,5}))?", text)
    if not m:
        raise error
    host, port = m[1], m[2]
    if host.startswith("["):
        host = host[1:-1]
        if ":" not in host or not _ip(host):
            raise error
    elif not HOSTNAME_RE.fullmatch(host):
        raise error
    if port is not None and not 1 <= int(port) <= 65535:
        raise HttpConfigError(f"{text!r}: the port must be 1..65535")
    return host, None if port is None else int(port)


def parse_address(text):
    """Parses the HOST:PORT of --http."""
    host, port = _split_host(text)
    if port is None:
        raise HttpConfigError(
            f"{text!r}: expected HOST:PORT (IPv6: [ADDRESS]:PORT)"
        )
    return Address(host, port)


def allowed_hosts(address, extra=()):
    """Returns the Host header values to accept ('NAME:*' is any port).

    These are localhost, this machine's hostname, the address listened on if
    it is a specific one, and extra (the --allowed-host values).
    """
    names = ["localhost", "127.0.0.1", "::1", socket.gethostname()]
    ip = _ip(address.host)
    if not (ip and ip.is_unspecified):
        names.append(address.host)
    result = []
    for text in [*names, *extra]:
        if not text:
            continue
        host, port = _split_host(text)
        for name in (_bracketed(host), _bracketed(host).lower()):
            if port is None:
                result += [name, f"{name}:*"]
            else:
                result.append(f"{name}:{port}")
    return list(dict.fromkeys(result))


def load_tokens(path):
    """Reads a token file; returns {client name: token}.

    Each line is 'NAME TOKEN'; empty lines and lines starting with '#' are
    ignored. The file must be private to its owner. Messages never contain a
    token.
    """
    try:
        with open(path, encoding="utf-8") as f:
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode):
                raise HttpConfigError(f"{path} is not a regular file")
            if st.st_mode & 0o077:
                raise HttpConfigError(
                    f"{path} is accessible to other users: chmod 600 it"
                )
            lines = f.read().splitlines()
    except (OSError, UnicodeDecodeError) as e:
        raise HttpConfigError(f"cannot read the token file {path}: {e}") from e
    tokens = {}
    for number, line in enumerate(lines, 1):
        words = line.split()
        if not words or words[0].startswith("#"):
            continue
        where = f"{path}, line {number}"
        if len(words) != 2:
            raise HttpConfigError(f"{where}: expected 'NAME TOKEN'")
        name, token = words
        if not CLIENT_RE.fullmatch(name):
            raise HttpConfigError(
                f"{where}: a name may only contain letters, digits, '-', '_'"
                " and '.'"
            )
        if len(token) < MIN_TOKEN_LENGTH or not TOKEN_RE.fullmatch(token):
            raise HttpConfigError(
                f"{where}: the token must be at least {MIN_TOKEN_LENGTH}"
                " letters, digits or '-._~+/' (e.g. from 'openssl rand -hex"
                " 32')"
            )
        if name in tokens:
            raise HttpConfigError(f"{where}: {name!r} is listed twice")
        if token in tokens.values():
            raise HttpConfigError(f"{where}: another client has this token")
        tokens[name] = token
    if not tokens:
        raise HttpConfigError(f"{path} contains no tokens")
    return tokens


def find_client(tokens, token):
    """Returns the name of the client with token, or None."""
    given, found = token.encode(), None
    for name, expected in tokens.items():  # no early exit: constant time
        if hmac.compare_digest(given, expected.encode()):
            found = name
    return found


def auth_options(tokens):
    """Returns the MCPServer arguments that require one of tokens."""
    # pylint: disable=import-outside-toplevel
    from mcp.server.auth.provider import AccessToken
    from mcp.server.auth.settings import AuthSettings

    class Verifier:
        """Accepts the tokens of the token file."""

        async def verify_token(self, token):
            """Returns the client that token belongs to, or None."""
            name = find_client(tokens, token)
            if name is None:
                return None
            return AccessToken(token=token, client_id=name, scopes=[])

    return {
        "token_verifier": Verifier(),
        # The SDK wants an OAuth issuer, but there is none: without a resource
        # URL this one is never told to clients.
        "auth": AuthSettings(
            issuer_url="http://localhost", resource_server_url=None
        ),
    }


def current_client():
    """Returns the name of the client of the current call, or None."""
    # pylint: disable-next=import-outside-toplevel
    from mcp.server.auth.middleware.auth_context import get_access_token

    token = get_access_token()
    return token.client_id if token else None


def uvicorn_config(mcp, address, hosts):
    """Returns the uvicorn configuration that serves mcp at address."""
    # pylint: disable=import-outside-toplevel
    import uvicorn
    from mcp.server.transport_security import TransportSecuritySettings

    app = mcp.streamable_http_app(
        streamable_http_path=MCP_PATH,
        # Not stateless: clients before protocol 2026-07-28 could then not
        # cancel a call, such as a send that repeats.
        stateless_http=False,
        max_sessions=MAX_SESSIONS,
        max_request_body_size=MAX_REQUEST_BYTES,
        # explicit: the SDK checks nothing by default if not on localhost
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=hosts,
            allowed_origins=[
                f"{scheme}://{host}"
                for host in hosts
                for scheme in ("http", "https")
            ],
        ),
    )
    return uvicorn.Config(
        app,
        host=address.host,
        port=address.port,
        log_level="info",
        # else a client's open stream would keep the server from stopping
        timeout_graceful_shutdown=SHUTDOWN_SECONDS,
    )


def serve(mcp, address, hosts):
    """Serves mcp until the process is told to stop."""
    # pylint: disable-next=import-outside-toplevel
    import uvicorn

    try:
        uvicorn.Server(uvicorn_config(mcp, address, hosts)).run()
    except KeyboardInterrupt:
        pass  # uvicorn has shut down, then passes Ctrl-C on
