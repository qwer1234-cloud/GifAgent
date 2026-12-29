"""Audit accidental outbound connections and model startup during local pytest.

This runs in the disposable test interpreter and Python children that inherit
its site configuration. Native processes and custom network stacks are outside
the guard. Loopback servers and the tests' asyncio socket pairs remain usable.
"""
from __future__ import annotations

import ipaddress
import os
import shlex
from pathlib import Path, PureWindowsPath
import sys
from typing import Any

_MODEL_PORTS = {"11434", "11435"}
_DESKTOP_PORTS = {"8000", "7860", "7861"}


class UnexpectedServiceAccess(BaseException):
    """Escape application retry loops. The parent also checks the audit log."""


def _local(host: Any) -> bool:
    if isinstance(host, bytes):
        host = host.decode("ascii", errors="replace")
    if host is None or str(host).lower() in ("localhost", "localhost.", "127.0.0.1", "::1", ""):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _program(args: tuple[Any, ...]) -> str:
    executable = args[0]
    if not executable and len(args) > 1:
        # On Windows CreateProcess often receives no explicit executable.
        # CPython then audits the full command line, including any quotes.
        command = args[1]
        if isinstance(command, (tuple, list)):
            executable = command[0] if command else ""
        elif isinstance(command, (str, bytes)):
            line = os.fsdecode(command).lstrip()
            if line.startswith('"'):
                executable = line[1:].partition('"')[0]
            elif line:
                executable = line.split(None, 1)[0]
    if not executable:
        return ""
    return PureWindowsPath(os.fsdecode(executable).strip('"')).stem.lower()


_WORKERS = {
    "lighthouse_worker.py", "lighthouse_resident.py", "qwen_rank_worker.py",
    "qwen_search_worker.py", "extract_curve_source_features.py",
}


def _model_worker(args: tuple[Any, ...], scripts: Path) -> bool:
    # CPython on Windows audits a command string. Test doubles using a bundled
    # script of the same name in a temporary directory must remain usable.
    if len(args) < 2:
        return False
    command = args[1]
    if isinstance(command, (str, bytes)):
        line = os.fsdecode(command)
        if not any(name[:-3] in line.lower() for name in _WORKERS):
            return False
        try:
            command = shlex.split(line, posix=False)
        except ValueError:
            return True
    if not isinstance(command, (list, tuple)):
        return False
    for value in command[1:]:
        arg = os.fsdecode(value).strip('"')
        if arg == "-c":
            return False
        if arg in {"-m", "-B", "-I", "-u", "-s", "-E", "-O"}:
            continue
        if arg.startswith("scripts.") and arg[8:] + ".py" in _WORKERS:
            return True
        path = Path(arg)
        if path.name.lower() in _WORKERS:
            cwd = args[2] if len(args) > 2 else None
            if cwd:
                path = Path(os.fsdecode(cwd)) / path
            return path.resolve().parent == scripts
    return False


def blocked_reason(
    event: str, args: tuple[Any, ...], scripts: Path = Path(__file__).resolve().parent,
) -> str | None:
    if event == "socket.getaddrinfo":
        host, port = args[:2]
    elif event in ("socket.connect", "socket.sendto"):
        address = args[1]
        if not isinstance(address, tuple):
            return None  # local Unix socket
        host, port = address[:2]
    elif event == "subprocess.Popen":
        if _program(args) in {"ollama", "wsl"} or _model_worker(args, scripts):
            return "model runtime launch"
        return None
    else:
        return None
    if str(port) in _MODEL_PORTS:
        return "model service port"
    if str(port) in _DESKTOP_PORTS:
        return "desktop service port"
    if not _local(host):
        return "nonlocal address"
    return None


def install(log: Path, scripts: Path = Path(__file__).resolve().parent) -> None:
    def audit(event: str, args: tuple[Any, ...]) -> None:
        reason = blocked_reason(event, args, scripts)
        if reason is None:
            return
        # Never include service addresses, command lines or test parameters.
        test = os.getenv("PYTEST_CURRENT_TEST", "collection").split("[", 1)[0]
        with log.open("a", encoding="utf-8") as stream:
            print(test, event, reason, file=stream)
        raise UnexpectedServiceAccess(f"Offline regression: {reason}")

    sys.addaudithook(audit)
