"""The regression runner must not hide attempts to call a real service."""
from contextlib import contextmanager
import os
from pathlib import Path
import socket
import subprocess
import sys
from types import SimpleNamespace

import pytest

from scripts.check_offline import configure_guard
from scripts.offline_test_guard import UnexpectedServiceAccess, blocked_reason
from scripts.verify import loopback
from tests.loopback_pairs import install_loopback_pair


def test_workbench_skips_reserved_ports_and_closes_every_socket(monkeypatch):
    ports = iter([8000, 7860, 7861, 11434, 11435, 49201])
    closed = []

    class Listener:
        def bind(self, address):
            assert address == ("127.0.0.1", 0)
            self.address = (address[0], next(ports))

        def getsockname(self):
            return self.address

    @contextmanager
    def listener():
        sock = Listener()
        try:
            yield sock
        finally:
            closed.append(sock.getsockname()[1])

    monkeypatch.setattr(loopback, "socket", SimpleNamespace(socket=listener))
    with loopback.bound_socket() as sock:
        assert sock.getsockname() == ("127.0.0.1", 49201)
        assert closed == [8000, 7860, 7861, 11434, 11435]
    assert closed[-1] == 49201


def test_http_stub_stops_after_reserved_ports_without_using_a_real_service(monkeypatch):
    closed = []

    class Stub:
        def __init__(self, address, handler):
            assert address == ("127.0.0.1", 0)
            self.server_port = 11434

        def server_close(self):
            closed.append(self)

    monkeypatch.setattr(loopback, "HTTPServer", Stub)
    with pytest.raises(OSError, match="No available loopback port"):
        loopback.http_stub(object)
    assert len(set(closed)) == 8


def test_internal_pair_retries_reserved_ports_before_connect(monkeypatch):
    # Emulate the Windows fallback listener without binding a service port.
    assigned = iter([7860, 11435, 49201, 8000])
    connected = []

    class Listener:
        def getsockname(self):
            return ("::1", self.port, 0, 0)

    def bind(listener, address):
        listener.port = next(assigned)

    def pair(family, kind, proto):
        listener = Listener()
        socket.socket.bind(listener, ("::1", 0))
        connected.append(listener.port)
        return family, kind, proto

    monkeypatch.setattr(socket.socket, "bind", bind)
    install_loopback_pair(monkeypatch, pair)
    assert socket.socketpair() == (socket.AF_INET6, socket.SOCK_STREAM, 0)
    assert connected == [49201]
    outside = Listener()
    socket.socket.bind(outside, ("::1", 0))
    assert outside.port == 8000
    assert blocked_reason("socket.connect", (outside, outside.getsockname())) == "desktop service port"


def test_internal_pair_retries_are_bounded_and_never_swallow_guard_errors(monkeypatch):
    calls = []

    class Listener:
        def getsockname(self):
            return ("127.0.0.1", 11434)

    def pair(family, kind, proto):
        if family == socket.AF_INET6:
            raise UnexpectedServiceAccess("independent failure")
        calls.append(family)
        socket.socket.bind(Listener(), ("127.0.0.1", 0))

    monkeypatch.setattr(socket.socket, "bind", lambda listener, address: None)
    install_loopback_pair(monkeypatch, pair)
    with pytest.raises(OSError, match="No available loopback port"):
        socket.socketpair(socket.AF_INET)
    assert calls == [socket.AF_INET] * 8
    with pytest.raises(UnexpectedServiceAccess, match="independent failure"):
        socket.socketpair()


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost", b"localhost"])
def test_allow_loopback_fixtures_but_not_model_runtime(host):
    assert blocked_reason("socket.connect", (None, (host, 49201))) is None
    assert blocked_reason("socket.getaddrinfo", (host, 11434)) == "model service port"
    assert blocked_reason("socket.connect", (None, (host, 11435))) == "model service port"
    for port in (8000, 7860, 7861):
        assert blocked_reason("socket.connect", (None, (host, port))) == "desktop service port"


def test_guard_recognizes_network_and_startup_without_opening_sockets():
    for host in ("192.0.2.50", "2001:db8::5", "any.invalid"):
        assert blocked_reason("socket.sendto", (None, (host, 123))) == "nonlocal address"
        assert blocked_reason("socket.getaddrinfo", (host, 443)) == "nonlocal address"
    for program in ("wsl", "ollama.exe", "OLLAMA", str(Path("bin") / "wsl.exe")):
        assert blocked_reason("subprocess.Popen", (program,)) == "model runtime launch"
    assert blocked_reason("subprocess.Popen", ("ffmpeg",)) is None


@pytest.mark.parametrize("command", [
    "ollama serve", "wsl.exe --help", r'"C:\Program Files\Ollama\ollama.exe" list',
    [r"C:\Windows\System32\wsl.exe", "--status"],
])
def test_windows_audit_without_explicit_executable(command):
    assert blocked_reason("subprocess.Popen", (None, command, None, None)) == "model runtime launch"
    assert blocked_reason("subprocess.Popen", (None, "ffmpeg -i wsl.exe", None, None)) is None


@pytest.mark.parametrize("worker", [
    "lighthouse_worker.py", "lighthouse_resident.py", "qwen_rank_worker.py",
    "qwen_search_worker.py", "extract_curve_source_features.py",
])
def test_offline_guard_blocks_repository_model_workers_not_test_doubles(worker, tmp_path):
    script = Path(__file__).resolve().parents[1] / "scripts" / worker
    for command in ([sys.executable, str(script)], f'"{sys.executable}" -B "{script}" --video fixture.mp4'):
        assert blocked_reason("subprocess.Popen", (None, command)) == "model runtime launch"
    assert blocked_reason("subprocess.Popen", (None, [sys.executable, str(tmp_path / worker)])) is None


def test_child_guard_is_active_and_audits_even_if_caught(tmp_path):
    env = os.environ.copy()
    env["PYTEST_CURRENT_TEST"] = "tests/synthetic.py::test_fixture[private-data] (call)"
    log = configure_guard(tmp_path, env)
    env["FIXTURE_WORKER"] = str(Path(__file__).resolve().parents[1] / "scripts/lighthouse_worker.py")
    # Simulate Python audit events. There are no DNS lookups or real connections.
    probe = """
import os, sys, sitecustomize, subprocess
from pathlib import Path
assert sitecustomize.OFFLINE_REGRESSION
try:
    sys.audit("socket.getaddrinfo", "unreachable.invalid", 443)
except sitecustomize.UnexpectedServiceAccess:
    pass
else:
    raise AssertionError("offline hook missing")
try:
    subprocess.run([str(Path.cwd() / "nonexistent fixture" / "ollama.exe"), "list"], check=True)
except sitecustomize.UnexpectedServiceAccess:
    pass
else:
    raise AssertionError("process guard missing")
try:
    sys.audit("subprocess.Popen", None, [sys.executable, os.environ["FIXTURE_WORKER"]], None, None)
except sitecustomize.UnexpectedServiceAccess:
    pass
else:
    raise AssertionError("model script guard missing")
"""
    subprocess.run([sys.executable, "-c", probe], env=env, cwd=tmp_path, check=True, timeout=15)
    assert log.read_text(encoding="utf-8").splitlines() == [
        "tests/synthetic.py::test_fixture socket.getaddrinfo nonlocal address",
        "tests/synthetic.py::test_fixture subprocess.Popen model runtime launch",
        "tests/synthetic.py::test_fixture subprocess.Popen model runtime launch",
    ]
