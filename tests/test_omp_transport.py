"""Synthetic coverage for the authenticated OMP extension transport."""
import datetime as dt
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import uuid

from cross_harness_messenger import native_bridge as bridge
from cross_harness_messenger import _platform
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
        with mock.patch.object(omp, "find_process", return_value=current), \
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
        with mock.patch.object(omp, "find_process", return_value=ProcessInfo(7, 1, "omp.exe", "reused")), \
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

    def write_record(self, pid, start, session_id="session-7"):
        secret = self.directory / f"{pid}.secret.json"
        secret.write_text(json.dumps({"version": 1, "secret": "s"}), encoding="utf-8")
        path = self.directory / f"{pid}.json"
        path.write_text(json.dumps({**self.record, "pid": pid, "process_start": start,
                                    "session_id": session_id, "secret_file": str(secret)}), encoding="utf-8")
        for item in (secret, path):
            item.chmod(0o600)
        return path, secret

    @staticmethod
    def lookup(starts):
        return lambda pid: ProcessInfo(pid, 1, "omp.exe", starts[pid]) if pid in starts else None

    def test_leftover_record_does_not_block_live_session(self):
        self.write_record(8, "old")  # restarted: pid 8 no longer runs
        with mock.patch.object(omp, "find_process", side_effect=self.lookup({7: "100"})):
            self.assertEqual(7, omp.endpoint_record("session-7", self.root)["pid"])

    def test_two_live_records_are_ambiguous(self):
        self.write_record(8, "200")
        with mock.patch.object(omp, "find_process", side_effect=self.lookup({7: "100", 8: "200"})):
            with self.assertRaisesRegex(ValueError, "ambiguous; nothing submitted"):
                omp.endpoint_record("session-7", self.root)

    def test_prune_removes_only_dead_records_and_their_secrets(self):
        dead, dead_secret = self.write_record(8, "old", "other")
        reused, reused_secret = self.write_record(9, "original", "third")
        outside = self.root / "outside.json"
        outside.write_text("{}", encoding="utf-8")
        forged, _ = self.write_record(10, "old", "forged")
        record = json.loads(forged.read_text(encoding="utf-8"))
        record["secret_file"] = str(outside)
        forged.write_text(json.dumps(record), encoding="utf-8")
        log_dead = self.directory / "11.error.log"
        log_live = self.directory / "7.error.log"
        for log in (log_dead, log_live):
            log.write_text("2026-12-11T00:00:00Z Error: boom\n", encoding="utf-8")
        partial_dead = self.directory / "12.json.12.031314e1ef6a.tmp"
        partial_live = self.directory / "7.json.7.0a0b0c0d0e0f.tmp"
        for partial in (partial_dead, partial_live):
            partial.write_text("{", encoding="utf-8")
        # 9 is alive but its PID now belongs to a different process.
        starts = {7: "100", 9: "reused"}
        with mock.patch.object(omp, "find_process", side_effect=self.lookup(starts)):
            would = omp.prune_records(self.root, dry_run=True)
            self.assertEqual({dead, reused, forged, log_dead, partial_dead}, set(would))
            self.assertTrue(dead.exists())
            self.assertEqual({7: "2026-12-11T00:00:00Z Error: boom"}, omp.endpoint_failures(self.root))
            omp.prune_records(self.root)
        self.assertTrue(partial_live.exists())  # a running process may still be mid-write
        for path in (dead, dead_secret, reused, reused_secret, forged, log_dead, partial_dead):
            self.assertFalse(path.exists(), path.name)
        self.assertTrue((self.directory / "7.json").exists())
        self.assertTrue(self.secret.exists())
        self.assertTrue(log_live.exists())
        self.assertTrue(outside.exists())  # a record cannot point deletion outside the registry

    def test_prune_keeps_records_whose_process_cannot_be_checked(self):
        # Regression: a failed lookup (ps over its time limit, a failed Windows
        # process snapshot) or a process that refuses OpenProcess (start time
        # unreadable) used to count as dead, so `doctor --prune` deleted the
        # endpoint of a live OMP session.
        failed, failed_secret = self.write_record(8, "800", "lookup-failed")
        refused, refused_secret = self.write_record(9, "900", "refused")
        dead, _ = self.write_record(10, "1000", "gone")
        log_unknown = self.directory / "8.error.log"
        log_unknown.write_text("boom\n", encoding="utf-8")
        partial_unknown = self.directory / "8.json.8.0a0b0c0d0e0f.tmp"
        partial_unknown.write_text("{", encoding="utf-8")

        def lookup(pid):
            if pid == 8:
                raise _platform.ProcessLookupFailed("ps timed out")
            if pid == 9:
                return ProcessInfo(9, 1, "omp.exe", None)
            if pid == 7:
                return ProcessInfo(7, 1, "omp.exe", "100")
            return None

        unknown = []
        with mock.patch.object(omp, "find_process", side_effect=lookup):
            self.assertEqual(_platform.UNKNOWN, omp.record_liveness(json.loads(failed.read_text(encoding="utf-8"))))
            removed = omp.prune_records(self.root, unknown=unknown)
            with self.assertRaisesRegex(ValueError, "could not be verified; nothing submitted"):
                omp.endpoint_record("refused", self.root)
        self.assertEqual([dead], removed)
        self.assertEqual({failed, refused}, set(unknown))
        for path in (failed, failed_secret, refused, refused_secret, log_unknown, partial_unknown):
            self.assertTrue(path.exists(), path.name)
        self.assertFalse(dead.exists())

    def test_doctor_reports_records_kept_as_unverifiable(self):
        from cross_harness_messenger import doctor
        self.write_record(8, "800", "lookup-failed")
        with mock.patch.object(omp, "find_process", side_effect=_platform.ProcessLookupFailed("ps timed out")):
            item = doctor.check_omp_registry(self.root, prune=True)
        self.assertEqual("warn", item["status"])
        self.assertEqual(["7.json", "8.json"], item["unknown"])
        self.assertEqual([], item["pruned"])
        self.assertTrue((self.directory / "8.json").exists())

    def test_broken_connection_is_ambiguous(self):
        current = ProcessInfo(7, 1, "omp.exe", "100")
        with mock.patch.object(omp, "find_process", return_value=current), \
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
        with mock.patch.object(omp, "find_process", return_value=current), mock.patch.object(omp, "_exchange", exchange):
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
        with mock.patch.object(omp, "find_process", return_value=current), \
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
        with mock.patch.object(omp, "find_process", return_value=stale), \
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
