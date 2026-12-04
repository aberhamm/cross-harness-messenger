"""Synthetic coverage for the authenticated OMP extension transport."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from cross_harness_messenger._platform import ProcessInfo
from cross_harness_messenger.transports import omp


class OmpTransportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.directory = self.root / "omp" / "sessions"
        self.directory.mkdir(parents=True)
        self.secret = self.directory / "7.secret.json"
        self.secret.write_text(json.dumps({"version": 1, "secret": "synthetic-secret"}), encoding="utf-8")
        self.record = {
            "version": 1, "pid": 7, "process_start": "100", "session_id": "session-7",
            "endpoint": "synthetic-endpoint", "secret_file": str(self.secret),
        }
        (self.directory / "7.json").write_text(json.dumps(self.record), encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    def deliver(self, reply):
        current = ProcessInfo(7, 1, "omp.exe", "100")
        with mock.patch.object(omp, "process_info", return_value=current), \
                mock.patch.object(omp, "_exchange", return_value=json.dumps(reply).encode()):
            return omp.deliver("session-7", "synthetic body", "00000000-0000-4000-8000-000000000007", self.root)

    def test_success_and_duplicate_ack(self):
        self.assertEqual("submitted", self.deliver({"ok": True, "status": "submitted"})["status"])
        duplicate = self.deliver({"ok": True, "status": "submitted", "duplicate": True})
        self.assertEqual(("submitted", True), (duplicate["status"], duplicate["duplicate"]))

    def test_auth_rejection_is_definitive_failure(self):
        result = self.deliver({"ok": False, "error": "authentication failed"})
        self.assertEqual(("failed", "authentication failed"), (result["status"], result["reason"]))

    def test_stale_process_refuses_before_exchange(self):
        with mock.patch.object(omp, "process_info", return_value=ProcessInfo(7, 1, "omp.exe", "reused")), \
                mock.patch.object(omp, "_exchange") as exchange:
            with self.assertRaisesRegex(ValueError, "stale; nothing submitted"):
                omp.deliver("session-7", "body", "00000000-0000-4000-8000-000000000008", self.root)
        exchange.assert_not_called()

    def test_broken_connection_is_ambiguous(self):
        current = ProcessInfo(7, 1, "omp.exe", "100")
        with mock.patch.object(omp, "process_info", return_value=current), \
                mock.patch.object(omp, "_exchange", side_effect=OSError("connection lost")):
            result = omp.deliver("session-7", "body", "00000000-0000-4000-8000-000000000009", self.root)
        self.assertEqual("ambiguous", result["status"])

    def test_request_larger_than_stream_chunk_is_sent_whole(self):
        current = ProcessInfo(7, 1, "omp.exe", "100")
        captured = []
        def exchange(endpoint, packet):
            captured.append(packet)
            return b'{"ok":true,"status":"submitted"}'
        body = "x" * 70000
        with mock.patch.object(omp, "process_info", return_value=current), mock.patch.object(omp, "_exchange", exchange):
            self.assertEqual("submitted", omp.deliver("session-7", body, "00000000-0000-4000-8000-000000000010", self.root)["status"])
        self.assertGreater(len(captured[0]), 65536)
        self.assertEqual(body, json.loads(captured[0])["text"])


if __name__ == "__main__":
    unittest.main()
