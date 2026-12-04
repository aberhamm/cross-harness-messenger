"""Real in-process Win32 named-pipe tests; never touches the user's Claude directory."""
import hashlib
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

if sys.platform != "win32":
    raise unittest.SkipTest("Windows-only: exercises native Claude named pipes and DACLs")

from cross_harness_messenger._platform import process_info
from cross_harness_messenger.transports import _claude_windows as win
from cross_harness_messenger.transports import claude


class WindowsClaudeTransportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="chm-claude-win-")
        self.config = Path(self.temp.name) / "config"
        self.received = queue.Queue()
        self.endpoint = claude.ClaudeEndpoint(
            "chm-win-test", "chm-bridge-win-test",
            lambda frame, sender: self.received.put((frame, sender)), config_dir=self.config).open()

    def tearDown(self):
        self.endpoint.close()
        self.temp.cleanup()

    def _fake_record(self, pipe, token, pid=None, start=None):
        pid = pid or os.getpid()
        start = start or process_info(pid).start
        sessions = self.config / "sessions"
        record = {"pid": pid, "sessionId": "fake-claude", "procStart": start,
                  "pidDomain": "fixture", "messagingSocketPath": pipe, "peerProtocol": 1}
        (sessions / f"{pid}.json").write_text(json.dumps(record), encoding="utf-8")
        key = sessions / claude.key_filename(pid, pipe)
        win.publish_private(key, json.dumps({"peerToken": token, "procStartFt": start,
                                             "pidDomain": "fixture"}).encode())
        return claude._normalize_record(sessions / f"{pid}.json", record)

    def test_auth_line_is_first_then_user_frame_and_write_is_submitted(self):
        pipe = rf"\\.\pipe\LOCAL\cc-msg-{os.urandom(16).hex()}"
        token = os.urandom(16).hex()
        target = self._fake_record(pipe, token)
        lines = queue.Queue()
        server = win.create_pipe(pipe)

        def receive():
            try:
                win.connect_pipe(server)
                data = bytearray()
                while data.count(b"\n") < 2:
                    data.extend(win.read_chunk(server))
                lines.put(data.splitlines()[:2])
            finally:
                win.disconnect(server)
                win.close(server)

        thread = threading.Thread(target=receive)
        thread.start()
        result = self.endpoint.send(target, "fixture")
        thread.join(3)
        first, second = map(json.loads, lines.get(timeout=1))
        self.assertEqual({"type": "auth", "token": token}, first)
        self.assertEqual("user", second["type"])
        self.assertEqual("submitted", result["status"])

    def test_server_pid_or_creation_mismatch_refuses_before_write(self):
        pipe = rf"\\.\pipe\LOCAL\cc-msg-{os.urandom(16).hex()}"
        target = self._fake_record(pipe, os.urandom(16).hex())
        server = win.create_pipe(pipe)
        with mock.patch.object(claude, "process_start", return_value="different"):
            result = self.endpoint.send(target, "fixture")
        self.assertEqual("failed", result["status"])
        win.close(server)

    def test_reverse_pipe_rejects_forged_process_identity(self):
        auth = {"type": "auth", "token": self.endpoint._token}
        frame = {"msgV": 1, "msg_id": "held-id", "type": "control",
                 "action": "peer_message_status", "status": "held", "orig_msg_id": "original",
                 "from": self.endpoint.address}
        with mock.patch.object(claude, "process_start", return_value="forged-process-start"):
            connection = win.open_pipe(self.endpoint.socket_path)
            try:
                win.write_all(connection, (json.dumps(auth) + "\n" + json.dumps(frame) + "\n").encode())
                win.flush(connection)
            except OSError:
                pass
            finally:
                win.close(connection)
            until = time.monotonic() + 2
            while not self.endpoint.errors and time.monotonic() < until:
                time.sleep(0.01)
            self.assertTrue(self.endpoint.errors)
            self.assertTrue(self.received.empty())

    def test_reverse_key_is_private_and_removed_on_close(self):
        key = self.config / "sessions" / claude.key_filename(os.getpid(), self.endpoint.socket_path)
        self.assertTrue(win.private_acl(key))
        self.endpoint.close()
        self.assertFalse(key.exists())

    def test_broad_key_acl_is_refused(self):
        path = self.config / "sessions" / "broad.key"
        path.write_text("{}", encoding="utf-8")
        subprocess.run(["icacls", str(path), "/grant", "*S-1-1-0:R"], check=True,
                       capture_output=True)
        self.assertFalse(win.private_acl(path))
        with self.assertRaises(claude.ProtocolError):
            claude._json_read(path, private=True)

    def test_windows_key_hash_ascii_lowercases_pipe(self):
        pipe = r"\\.\PIPE\LOCAL\CC-MSG-ABCDEF0123456789ABCDEF0123456789"
        lowered = r"\\.\pipe\local\cc-msg-abcdef0123456789abcdef0123456789"
        self.assertEqual(claude.key_filename(123, pipe),
                         "123." + hashlib.sha256(lowered.encode()).hexdigest() + ".key")


if __name__ == "__main__":
    unittest.main()
