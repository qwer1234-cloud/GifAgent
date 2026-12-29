"""Keep disposable listeners off ports that offline verification must reject."""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
import socket

from scripts.offline_test_guard import blocked_reason

_ADDRESS = ("127.0.0.1", 0)
_ATTEMPTS = 8


def _allowed(port: int) -> bool:
    # Windows can assign a desktop or model service port to bind(..., 0).
    return blocked_reason("socket.getaddrinfo", (_ADDRESS[0], port)) is None


def http_stub(handler: type[BaseHTTPRequestHandler]) -> HTTPServer:
    """Return the listening server itself, without a close-and-rebind gap."""
    for _ in range(_ATTEMPTS):
        server = HTTPServer(_ADDRESS, handler)
        if _allowed(server.server_port):
            return server
        server.server_close()
    raise OSError("No available loopback port for the HTTP stub")


@contextmanager
def bound_socket() -> Iterator[socket.socket]:
    """Keep the selected port reserved until the caller releases its socket."""
    for _ in range(_ATTEMPTS):
        with socket.socket() as sock:
            sock.bind(_ADDRESS)
            if _allowed(sock.getsockname()[1]):
                yield sock
                return
    raise OSError("No available loopback port for the workbench fixture")
