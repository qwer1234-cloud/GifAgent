"""Disable pipeline library ingest during pytest unless a test opts in."""

from __future__ import annotations

import os
import socket

import pytest


@pytest.fixture(scope="session", autouse=True)
def _release_loopback_pairs():
    """Use real IPv6 loopback for Windows release tests' asyncio wakeup sockets."""
    pair = socket.socketpair
    if (os.name != "nt" or not os.environ.get("RELEASE_SMOKE_ROOT") or not socket.has_ipv6
            or pair is not getattr(socket, "_fallback_socketpair", None)):
        yield
        return
    try:
        with socket.socket(socket.AF_INET6) as probe:
            probe.bind(("::1", 0))
    except OSError:
        yield
        return

    # Repeated IPv4 loopback setup on this host can hang inside accept().
    # Explicit families and application/frozen executable processes keep their defaults.
    from tests.loopback_pairs import install_loopback_pair

    with pytest.MonkeyPatch.context() as patched:
        install_loopback_pair(patched, pair)
        yield


@pytest.fixture(autouse=True)
def _disable_pipeline_library_ingest(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIFAGENT_LIBRARY_INGEST", "0")


@pytest.fixture
def qualification_embeddings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Provide repeatable 768-dimensional vectors for qualification fixtures."""
    import hashlib
    from app.services import embedding

    def embed(text: str) -> list[float]:
        digest = hashlib.sha256(text.encode("utf-8")).digest()
        return [value / 255 for value in digest] * 24

    monkeypatch.setattr(embedding, "compute_text_embedding", embed)
