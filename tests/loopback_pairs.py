"""Loopback pairs for isolated Windows tests. Keep the network guard unchanged."""

from contextvars import ContextVar
import socket

from scripts import offline_test_guard


class _ReservedPort(Exception):
    pass


def install_loopback_pair(patched, pair):
    # On Windows the stdlib implements socketpair using bind(loopback, 0)
    # followed by connect. The system's dynamic range can include service
    # ports. Abort before connect and let the stdlib close its own listener.
    creating_pair = ContextVar("creating_loopback_pair", default=False)
    bind = socket.socket.bind

    def bind_listener(sock, address, /):
        bind(sock, address)
        if creating_pair.get() and address[:2] in (("::1", 0), ("127.0.0.1", 0)):
            if offline_test_guard.blocked_reason("socket.connect", (sock, sock.getsockname())):
                raise _ReservedPort

    def loopback_pair(family=socket.AF_INET6, type=socket.SOCK_STREAM, proto=0):
        token = creating_pair.set(True)
        try:
            for _ in range(8):
                try:
                    return pair(family, type, proto)
                except _ReservedPort:
                    continue
            raise OSError("No available loopback port for the test socket pair")
        finally:
            creating_pair.reset(token)

    patched.setattr(socket.socket, "bind", bind_listener)
    patched.setattr(socket, "socketpair", loopback_pair)
