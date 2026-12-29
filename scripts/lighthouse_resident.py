"""One local Lighthouse process can serve sequential stage processes between jobs."""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import subprocess
from tempfile import NamedTemporaryFile
from time import monotonic, sleep
from uuid import uuid4

from filelock import FileLock, Timeout


def _retry_sharing(operation, *args, **kwargs):
    # A Windows reader can briefly deny delete/replace even on our own files.
    deadline = monotonic() + 1
    while True:
        try:
            return operation(*args, **kwargs)
        except PermissionError:
            if monotonic() >= deadline:
                raise
            sleep(0.02)


@contextmanager
def atomic_file(path):
    with NamedTemporaryFile(dir=path.parent, prefix='.writing-', delete=False) as stream:
        temporary = Path(stream.name)
        try:
            yield stream
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            _retry_sharing(os.replace, temporary, path)
        finally:
            stream.close()
            _retry_sharing(temporary.unlink, missing_ok=True)


def _write(path, document):
    with atomic_file(path) as output:
        output.write(json.dumps(document, allow_nan=False).encode())


def _read(path):
    try:
        # An unlink by the other process can transiently deny even an open
        # for reading on Windows. The file may be gone after the retry.
        document = json.loads(_retry_sharing(path.read_bytes))
        return document if isinstance(document, dict) else {}
    except (FileNotFoundError, ValueError):
        return {}


def _held(path):
    lock = FileLock(str(path))
    try:
        lock.acquire(timeout=0)
    except Timeout:
        return True
    lock.release()
    return False


def request(directory, command, data):
    """Serialize publication separately from ownership of a published request."""
    directory.mkdir(parents=True, exist_ok=True)
    identifier = uuid4().hex
    with FileLock(str(directory / 'queue.lock')):
        # An earlier owner may have died leaving a request behind. The server
        # must not see a live client lease until that request is replaced.
        _write(directory / 'request.json', {'id': identifier, 'data': data})
        return _await_response(directory, command, identifier)


def _await_response(directory, command, identifier):
    client, server = directory / 'client.lock', directory / 'server.lock'
    inbox, outbox = directory / 'request.json', directory / 'response.json'
    with FileLock(str(client)):
        starts = 0
        try:
            while True:
                reply = _read(outbox)
                if reply.get('id') == identifier:
                    if 'error' in reply:
                        raise RuntimeError(reply['error'])
                    return reply['result']
                if not _held(server):
                    if starts >= 2:
                        raise RuntimeError('Lighthouse resident process exited before returning a result')
                    starts += 1
                    process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                               stderr=subprocess.DEVNULL, start_new_session=os.name != 'nt',
                                               creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
                    deadline = monotonic() + 20
                    while not _held(server) and process.poll() is None and monotonic() < deadline:
                        sleep(0.05)
                    if monotonic() >= deadline and not _held(server):
                        process.terminate()
                        process.wait(timeout=5)
                        raise RuntimeError('Lighthouse resident process did not become ready')
                sleep(0.1)
        finally:
            _retry_sharing(inbox.unlink, missing_ok=True)
            _retry_sharing(outbox.unlink, missing_ok=True)


def serve(directory, idle_seconds, handle):
    client, server = directory / 'client.lock', directory / 'server.lock'
    inbox, outbox = directory / 'request.json', directory / 'response.json'
    with FileLock(str(server), timeout=5):
        deadline = monotonic() + idle_seconds
        while True:
            # A delayed poll may wake after its nominal deadline with a new
            # request already waiting. Check the mailbox before retiring.
            active = False
            if inbox.is_file() and _held(client):
                envelope = _read(inbox)
                identifier = envelope.get('id')
                active = bool(identifier)
                if identifier and _read(outbox).get('id') != identifier:
                    def verify_client():
                        if not _held(client) or _read(inbox).get('id') != identifier:
                            raise RuntimeError('Lighthouse request owner exited')

                    try:
                        verify_client()
                        result = handle(envelope['data'], verify_client)
                        reply = {'id': identifier, 'result': result}
                    except Exception as exc:
                        reply = {'id': identifier, 'error': f'{type(exc).__name__}: {exc}'}
                    if _read(inbox).get('id') == identifier:
                        _write(outbox, reply)
            # Response consumption is still part of the client lease. An
            # abandoned request file alone must never keep the worker alive.
            if active:
                deadline = None
            elif deadline is None:
                deadline = monotonic() + idle_seconds
            elif monotonic() >= deadline:
                return
            sleep(0.1)
