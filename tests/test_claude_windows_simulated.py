"""The Windows paths of the Claude transport, run on any OS against a simulated pipe layer.

test_bridge_claude_windows.py drives real named pipes and only runs on Windows;
these tests replace the private _claude_windows module with a fake so the
endpoint's own logic (what it deletes, how it services connections) is checked
everywhere.
"""
import json
import os
from pathlib import Path
import queue
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from cross_harness_messenger import transports  # noqa: E402
from cross_harness_messenger.transports import claude  # noqa: E402

OWN_PIPE_PREFIX = "\\\\.\\pipe\\LOCAL\\cc-msg-"
PEER_PIPE = OWN_PIPE_PREFIX + "ab" * 16


class FakeClient:
    def __init__(self, pid, chunks=(), stalled=False):
        self.pid, self.chunks, self.stalled = pid, list(chunks), stalled


class FakeWin(types.ModuleType):
    """Just enough of _claude_windows for ClaudeEndpoint, recording what it is asked to do."""

    def __init__(self):
        super().__init__("cross_harness_messenger.transports._claude_windows")
        self.clients = queue.Queue()
        self.events = []
        self.release = threading.Event()  # unblocks a stalled read that was given no time limit
        self.woken = threading.Event()
        self.handles = 0

    # paths
    def pipe_path(self, value):
        value = os.fspath(value)
        if not value.lower().startswith(OWN_PIPE_PREFIX.lower()):
            raise ValueError("Expected a local Claude cc-msg named pipe")
        return value

    def ascii_lower(self, value):
        return value.lower()

    # files
    def publish_private(self, path, data):
        with open(path, "xb") as stream:
            stream.write(data)

    def private_acl(self, path):
        return True

    # server side
    def create_pipe(self, path, first=True):
        self.handles += 1
        handle = types.SimpleNamespace(number=self.handles, client=None)
        self.events.append(("create", handle.number))
        return handle

    def connect_pipe(self, handle, stop=None):
        while True:
            if stop is not None and stop.is_set():
                return False
            if self.woken.is_set():  # the pre-fix close() opened a client to wake this call
                handle.client = FakeClient(0)
                return True
            try:
                handle.client = self.clients.get(timeout=0.01)
            except queue.Empty:
                continue
            self.events.append(("connect", handle.number))
            return True

    def client_pid(self, handle):
        return handle.client.pid

    def read_chunk(self, handle, size=65536, timeout=None, stop=None):
        self.events.append(("read", handle.number))
        client = handle.client
        if client.stalled:
            if timeout is None:
                self.release.wait(30)
                return b""
            time.sleep(max(0.0, timeout))
            raise TimeoutError("ReadFile timed out")
        return client.chunks.pop(0) if client.chunks else b""

    def disconnect(self, handle):
        self.events.append(("disconnect", handle.number))

    def close(self, handle):
        self.events.append(("close", getattr(handle, "number", handle)))

    # client side (the pre-fix close() also opened one, to wake connect_pipe)
    def open_pipe(self, path, *args, **kwargs):
        if self.pipe_path(path) != PEER_PIPE:
            self.woken.set()
            return "waker"
        self.events.append(("open", path))
        return "client"


class SimulatedWindowsEndpointTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="chm-claude-sim-")
        self.config = Path(self.temp.name) / "config"
        self.sessions = self.config / "sessions"
        self.sessions.mkdir(parents=True)
        self.win = FakeWin()
        self.starts = {os.getpid(): "own-start"}
        self.received = queue.Queue()
        patches = [
            mock.patch.object(claude, "IS_WINDOWS", True),
            mock.patch.object(transports, "_claude_windows", self.win, create=True),
            mock.patch.dict(sys.modules, {self.win.__name__: self.win}),
            mock.patch.object(claude, "process_start", side_effect=lambda pid: self.starts.get(pid)),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self.win.release.set)
        self.endpoint = claude.ClaudeEndpoint(
            "chm-win-sim", "chm-bridge-win-sim",
            lambda frame, sender: self.received.put((frame, sender)), config_dir=self.config)

    def close_endpoint(self):
        started = time.monotonic()
        self.endpoint.close()
        return time.monotonic() - started

    def test_open_never_deletes_claude_code_peer_keys(self):
        # Regression: open() removed every `<pid>.*.key` whose process lookup
        # returned None. On Windows that happens for live sessions when the
        # process snapshot fails or OpenProcess is refused, so Claude Code's
        # own keys were deleted and its peers could no longer reach it.
        foreign = self.sessions / f"4242.{'c' * 64}.key"
        foreign.write_text('{"peerToken":"' + "d" * 32 + '","procStartFt":"1"}', encoding="utf-8")
        self.endpoint.open()
        try:
            self.assertTrue(foreign.exists(), "chm deleted a peer key it does not own")
        finally:
            self.close_endpoint()
        self.assertTrue(foreign.exists())



if __name__ == "__main__":
    unittest.main()
