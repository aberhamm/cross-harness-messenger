"""Windows named-pipe bridge control tests."""
import hashlib
from pathlib import Path
import secrets
import sys
import tempfile
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from cross_harness_messenger import native_bridge as bridge


class WindowsControlTests(unittest.TestCase):
    def setUp(self):
        if sys.platform != "win32":
            self.skipTest("Windows named pipes only")
        self.temp = tempfile.TemporaryDirectory()
        self.store = bridge.Store(Path(self.temp.name) / "state")
        self.actor = "codex:synthetic-windows-control"
        self.daemon = bridge.Daemon(self.store, self.actor, "C:/synthetic")
        self.thread = threading.Thread(target=self.daemon.run_windows, daemon=True)
        self.thread.start()
        self.endpoint = self.wait_endpoint()

    def tearDown(self):
        if self.thread.is_alive():
            try:
                bridge.rpc(self.endpoint, {"actor": self.actor, "action": "stop"})
            except (OSError, EOFError, ValueError):
                self.daemon.stopping.set()
        self.thread.join(5)
        self.temp.cleanup()

    def wait_endpoint(self):
        for _ in range(200):
            row = self.store.endpoint(self.actor)
            if row:
                return row
            if not self.thread.is_alive():
                self.fail("Windows daemon exited before registering")
            time.sleep(.01)
        self.fail("Windows daemon did not register")

    def test_round_trip_and_stop_removes_endpoint(self):
        response = bridge.rpc(self.endpoint, {"actor": self.actor, "action": "hello"})
        self.assertTrue(response["ok"])
        self.assertEqual(bridge.DAEMON_PROTOCOL, response["data"]["protocol"])
        stopped = bridge.rpc(self.endpoint, {"actor": self.actor, "action": "stop"})
        self.assertTrue(stopped["data"]["stopping"])
        self.thread.join(5)
        self.assertFalse(self.thread.is_alive())
        self.assertEqual([], self.store.endpoints())
    def test_wrong_auth_key_is_rejected(self):
        from multiprocessing.connection import AuthenticationError, Client
        pipe = self.endpoint["socket"].split("|", 1)[0]
        with self.assertRaises(AuthenticationError):
            Client(pipe, family="AF_PIPE", authkey=secrets.token_bytes(32))
        self.assertTrue(self.thread.is_alive())

    def test_second_daemon_same_actor_loses_lifetime_lock(self):
        other = bridge.Daemon(self.store, self.actor, "C:/other")
        thread = threading.Thread(target=other.run_windows, daemon=True)
        thread.start()
        thread.join(5)
        self.assertFalse(thread.is_alive())
        rows = self.store.endpoints()
        self.assertEqual([(self.actor, self.endpoint["pid"])], [(row["actor"], row["pid"]) for row in rows])
        auth = self.store.root / (hashlib.sha256(self.actor.encode()).hexdigest()[:24] + ".auth")
        self.assertTrue(auth.exists())


if __name__ == "__main__":
    unittest.main()
