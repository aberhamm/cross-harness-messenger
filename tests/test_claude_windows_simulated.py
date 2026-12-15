"""The Windows paths of the Claude transport, run on any OS against a simulated pipe layer.

test_bridge_claude_windows.py drives real named pipes and only runs on Windows;
these tests replace the private _claude_windows module with a fake so the
endpoint's own logic (what it deletes, how it services connections) is checked
everywhere.
"""
import ctypes
import importlib.util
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
from cross_harness_messenger.transports import claude, omp  # noqa: E402
from cross_harness_messenger._platform import ProcessInfo  # noqa: E402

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

    def server_pid(self, handle):
        return 4242

    def write_all(self, handle, data, timeout=None):
        self.events.append(("write", timeout))
        if self.stalled_peer:
            raise TimeoutError("WriteFile timed out")

    def flush(self, handle, timeout=None):
        self.events.append(("flush", timeout))

    stalled_peer = False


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

    def test_stalled_client_blocks_neither_other_senders_nor_shutdown(self):
        # Regression: reads had no time limit and there was one pipe instance,
        # so a client that connected and sent nothing held the inbox forever
        # and close() failed with CleanupError.
        self.starts[4242] = "peer-start"
        (self.sessions / "4242.json").write_text(json.dumps({
            "pid": 4242, "sessionId": "peer-session", "procStart": "peer-start",
            "messagingSocketPath": PEER_PIPE, "peerProtocol": 1}), encoding="utf-8")
        self.endpoint.open()
        auth = {"type": "auth", "token": self.endpoint._token}
        frame = {"msgV": 1, "msg_id": "after-stall", "type": "user", "from": claude._address(PEER_PIPE),
                 "message": {"role": "user", "content": "hello"}, "session_id": self.endpoint.session_id}
        self.win.clients.put(FakeClient(4243, stalled=True))
        self.win.clients.put(FakeClient(4242, [(json.dumps(auth) + "\n" + json.dumps(frame) + "\n").encode()]))
        try:
            received, _sender = self.received.get(timeout=6)
            self.assertEqual("after-stall", received["msg_id"])
            self.assertIn("TimeoutError", self.endpoint.errors)
            # The next instance exists before the stalled connection is read,
            # so another sender can connect while it is being serviced.
            events = self.win.events
            self.assertLess(events.index(("create", 2)), events.index(("read", 1)))
        finally:
            elapsed = self.close_endpoint()
        self.assertLess(elapsed, 2)
        self.assertEqual([], self.endpoint.owned_resources)

    def add_peer(self):
        self.starts[4242] = "peer-start"
        (self.sessions / "4242.json").write_text(json.dumps({
            "pid": 4242, "sessionId": "peer-session", "procStart": "peer-start",
            "messagingSocketPath": PEER_PIPE, "peerProtocol": 1}), encoding="utf-8")
        (self.sessions / claude.key_filename(4242, PEER_PIPE)).write_text(
            json.dumps({"peerToken": "e" * 32, "procStartFt": "peer-start"}), encoding="utf-8")
        return claude._normalize_record(self.sessions / "4242.json", json.loads(
            (self.sessions / "4242.json").read_text(encoding="utf-8")))

    def test_send_bounds_the_write_and_flush_with_the_posix_budget(self):
        # Regression: WriteFile and FlushFileBuffers had no limit, so a
        # suspended peer wedged the sender (and the bridge's service thread).
        self.endpoint.open()
        try:
            target = self.add_peer()
            self.assertEqual("submitted", self.endpoint.send(target, "hello")["status"])
            limits = [timeout for name, timeout in self.win.events if name in ("write", "flush")]
            self.assertEqual(2, len(limits))
            for limit in limits:
                self.assertIsNotNone(limit)
                self.assertLessEqual(limit, claude.SEND_TIMEOUT)
            self.win.stalled_peer = True
            result = self.endpoint.send(target, "hello again")
            self.assertEqual(("ambiguous", "TimeoutError"), (result["status"], result["reason"]))
        finally:
            self.close_endpoint()


def load_claude_windows(kernel32):
    """Load a private copy of _claude_windows whose kernel32 is *kernel32* (on any OS)."""
    path = SRC / "cross_harness_messenger" / "transports" / "_claude_windows.py"
    spec = importlib.util.spec_from_file_location("chm_simulated_claude_windows", path)
    module = importlib.util.module_from_spec(spec)
    with mock.patch.object(ctypes, "WinDLL", create=True,
                           side_effect=lambda name, **kwargs: kernel32 if name == "kernel32" else mock.MagicMock()):
        spec.loader.exec_module(module)
    return module


class FakeKernel32:
    """Overlapped I/O on one pipe handle: chosen operations never complete until cancelled."""

    ERROR_IO_PENDING, ERROR_OPERATION_ABORTED = 997, 995

    def __init__(self, stalled=(), reply=b""):
        self.stalled, self.reply = set(stalled), reply
        self.last_error = 0
        self.cancelled, self.settled, self.closed_events, self.waits = [], [], [], []
        self.pending = None
        self.dll = mock.MagicMock()
        for name in ("CreateEventW", "WaitForSingleObject", "CancelIoEx", "GetOverlappedResult",
                     "WriteFile", "ReadFile", "ConnectNamedPipe", "CloseHandle", "CreateFileW"):
            getattr(self.dll, name).side_effect = getattr(self, name)

    def get_last_error(self):
        return self.last_error

    def CreateEventW(self, *args):
        return 41

    def CreateFileW(self, *args):
        self.open_flags = args[5]
        return 300

    def CloseHandle(self, handle):
        if handle == 41:
            self.closed_events.append(handle)
        return True

    def _start(self, name, count):
        self.pending = (name, count)
        self.last_error = self.ERROR_IO_PENDING
        return False

    def WriteFile(self, handle, data, size, written, overlapped):
        return self._start("WriteFile", size)

    def ReadFile(self, handle, buffer, size, read, overlapped):
        if self.reply and "ReadFile" not in self.stalled:
            ctypes.memmove(buffer, self.reply, len(self.reply))
        return self._start("ReadFile", len(self.reply))

    def ConnectNamedPipe(self, handle, overlapped):
        return self._start("ConnectNamedPipe", 0)

    def WaitForSingleObject(self, event, milliseconds):
        self.waits.append(milliseconds)
        if self.pending[0] in self.stalled:
            time.sleep(milliseconds / 1000)
            return 0x102  # WAIT_TIMEOUT
        return 0  # WAIT_OBJECT_0

    def CancelIoEx(self, handle, overlapped):
        self.cancelled.append(self.pending[0] if overlapped is not None else "all")
        return True

    def GetOverlappedResult(self, handle, overlapped, count, wait):
        self.settled.append((self.pending[0], bool(wait)))
        if self.cancelled and self.cancelled[-1] == self.pending[0]:
            self.last_error = self.ERROR_OPERATION_ABORTED
            return False
        count._obj.value = self.pending[1]
        return True


class SimulatedPipeIoTests(unittest.TestCase):
    """The overlapped helpers in _claude_windows, against a scripted kernel32."""

    def load(self, kernel):
        patch = mock.patch.object(ctypes, "get_last_error", kernel.get_last_error, create=True)
        patch.start()
        self.addCleanup(patch.stop)
        return load_claude_windows(kernel.dll)

    def test_stalled_read_is_cancelled_at_its_time_limit(self):
        kernel = FakeKernel32(stalled={"ReadFile"})
        win = self.load(kernel)
        started = time.monotonic()
        with self.assertRaises(TimeoutError):
            win.read_chunk(300, timeout=0.3)
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertEqual(["ReadFile"], kernel.cancelled)
        self.assertEqual([("ReadFile", True)], kernel.settled)  # waited for the cancel to land
        self.assertEqual([41], kernel.closed_events)

    def test_waiting_connect_returns_false_once_stopped(self):
        kernel = FakeKernel32(stalled={"ConnectNamedPipe"})
        win = self.load(kernel)
        stop = threading.Event()
        threading.Timer(0.2, stop.set).start()
        started = time.monotonic()
        self.assertFalse(win.connect_pipe(200, stop=stop))
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertEqual(["ConnectNamedPipe"], kernel.cancelled)

    def test_completed_read_returns_its_bytes(self):
        kernel = FakeKernel32(reply=b"hello\n")
        win = self.load(kernel)
        self.assertEqual(b"hello\n", win.read_chunk(300, timeout=1))
        self.assertEqual([], kernel.cancelled)

    def test_stalled_write_raises_timeout_after_cancelling(self):
        # Regression: a write to a suspended peer blocked forever.
        kernel = FakeKernel32(stalled={"WriteFile"})
        win = self.load(kernel)
        started = time.monotonic()
        with self.assertRaises(TimeoutError):
            win.write_all(300, b"x" * 10, timeout=0.3)
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertEqual(["WriteFile"], kernel.cancelled)

    def test_stalled_flush_is_cancelled_at_its_time_limit(self):
        kernel = FakeKernel32()
        released = threading.Event()
        kernel.dll.FlushFileBuffers.side_effect = lambda handle: released.wait(10)
        kernel.dll.OpenThread.return_value = 55
        kernel.dll.CancelSynchronousIo.side_effect = lambda thread: released.set() or True
        win = self.load(kernel)
        started = time.monotonic()
        with self.assertRaises(TimeoutError):
            win.flush(300, timeout=0.3)
        self.assertLess(time.monotonic() - started, 1.5)
        kernel.dll.CancelSynchronousIo.assert_called_once_with(55)

    def test_omp_exchange_with_a_stalled_peer_is_ambiguous_within_its_budget(self):
        # Regression: the OMP Windows exchange blocked forever on ReadFile.
        kernel = FakeKernel32(stalled={"ReadFile"})
        win = self.load(kernel)
        finished = queue.Queue()
        record = {"version": 1, "pid": 7, "process_start": "100", "session_id": "s7",
                  "endpoint": "\\\\.\\pipe\\omp-synthetic", "secret_file": "secret"}
        patches = [
            mock.patch.object(omp.sys, "platform", "win32"),
            mock.patch.object(omp, "_EXCHANGE_TIMEOUT", 0.3, create=True),
            mock.patch.object(transports, "_claude_windows", win, create=True),
            mock.patch.object(ctypes, "WinDLL", create=True, side_effect=lambda name, **kwargs: kernel.dll),
            mock.patch.object(omp, "endpoint_record", return_value=record),
            mock.patch.object(omp, "_read_private", return_value={"secret": "synthetic"}),
            mock.patch.object(omp, "find_process", return_value=ProcessInfo(7, 1, "omp.exe", "100")),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        worker = threading.Thread(target=lambda: finished.put(omp.deliver("s7", "body", "client-1")), daemon=True)
        worker.start()
        result = finished.get(timeout=5)
        self.assertEqual("ambiguous", result["status"])
        self.assertEqual(["ReadFile"], kernel.cancelled)
        self.assertTrue(kernel.open_flags & 0x40000000)  # FILE_FLAG_OVERLAPPED


if __name__ == "__main__":
    unittest.main()
