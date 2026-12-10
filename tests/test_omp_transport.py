"""Synthetic coverage for the authenticated OMP extension transport."""
import datetime as dt
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import uuid

from cross_harness_messenger import native_bridge as bridge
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
        record_path = self.directory / "7.json"
        record_path.write_text(json.dumps(self.record), encoding="utf-8")
        # The extension writes both files 0600; the transport rejects anything wider on POSIX.
        for path in (self.secret, record_path):
            path.chmod(0o600)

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

    def test_approximate_start_tolerates_slow_runtime_startup(self):
        # Bun's uptime starts after the OS creates the process, so the recorded
        # estimate trails the real start by the load time.
        record = {"process_started_at": "2026-12-10T22:08:06.940Z"}
        windows = omp.sys.platform == "win32"
        def matches(iso):
            moment = dt.datetime.fromisoformat(iso)
            if windows:
                start = str(int(moment.timestamp() * 10_000_000) + 116444736000000000)
            else:
                start = moment.strftime("%a %b %d %H:%M:%S %Y")
            return omp.process_matches(ProcessInfo(7, 1, "omp.exe", start), record)
        self.assertTrue(matches("2026-12-10T22:08:02+00:00"))   # 4.9 s slow start: live
        self.assertTrue(matches("2026-12-10T22:08:07+00:00"))   # within clock skew
        self.assertFalse(matches("2026-12-10T22:08:30+00:00"))  # started after the record: reused PID
        self.assertFalse(matches("2026-12-10T21:58:00+00:00"))  # implausibly early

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


class OmpLedgerTests(OmpTransportTests):
    def setUp(self):
        super().setUp()
        self.store = bridge.Store(self.root)
        self.sender = bridge.Daemon.__new__(bridge.Daemon)
        self.sender.store, self.sender.who = self.store, "codex:sender"
        self.accepted = set()
        self.deliveries = []

    def exchange(self, endpoint, packet):
        request = json.loads(packet)
        duplicate = request["client_id"] in self.accepted
        if not duplicate:
            self.accepted.add(request["client_id"])
            self.deliveries.append(request["text"])
        return json.dumps({"ok": True, "status": "submitted", "duplicate": duplicate}).encode()

    def send(self, mid, exchange=None):
        current = ProcessInfo(7, 1, "omp.exe", "100")
        with mock.patch.object(omp, "process_info", return_value=current), \
                mock.patch.object(omp, "_exchange", exchange or self.exchange):
            return self.sender.send("omp:session-7", "synthetic work", mid=mid)

    def test_omp_duplicate_id_reuses_ledger_and_endpoint_delivery(self):
        mid = str(uuid.uuid4())
        first = self.send(mid)
        again = self.send(mid)
        self.assertEqual(first, again)
        self.assertEqual(1, len(self.deliveries))
        self.assertEqual({mid}, self.accepted)

    def test_omp_ambiguous_retry_is_not_replayed(self):
        mid = str(uuid.uuid4())
        calls = []
        def broken(endpoint, packet):
            calls.append(json.loads(packet)["client_id"])
            raise OSError("reply lost")
        self.assertEqual("ambiguous", self.send(mid, broken)["status"])
        self.assertEqual("ambiguous", self.send(mid, lambda *_: self.fail("ambiguous OMP send replayed"))["status"])
        self.assertEqual([mid], calls)

    def test_omp_unavailable_endpoint_fails_definitively_not_stuck_submitting(self):
        stale = ProcessInfo(7, 1, "omp.exe", "reused")
        with mock.patch.object(omp, "process_info", return_value=stale), \
                mock.patch.object(omp, "_exchange", side_effect=AssertionError("exchanged with a stale endpoint")):
            result = self.sender.send("omp:session-7", "synthetic work", mid=str(uuid.uuid4()))
        self.assertEqual("failed", result["status"])
        self.assertIn("nothing submitted", json.loads(result["detail"])["reason"])

    def test_omp_recipient_ack_is_idempotent(self):
        mid = str(uuid.uuid4())
        original = self.send(mid)
        recipient = bridge.Daemon.__new__(bridge.Daemon)
        recipient.store, recipient.who = self.store, "omp:session-7"
        receipts = []
        recipient.deliver = lambda target, body, rid: (receipts.append((target, body, rid)) or {"status": "queued"})
        result = recipient.handle({"actor": recipient.who, "action": "ack", "id": mid})
        recipient.handle({"actor": recipient.who, "action": "ack", "id": mid})
        self.assertEqual(("submitted", True), (original["status"], result["handled"]))
        self.assertEqual(1, len(receipts))
        self.assertEqual("codex:sender", receipts[0][0])


if __name__ == "__main__":
    unittest.main()
