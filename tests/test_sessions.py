"""Portable tests for read-only Claude and OMP session discovery."""
import datetime as dt
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from cross_harness_messenger._platform import ProcessInfo
from cross_harness_messenger import sessions


class SessionsCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.claude = self.root / "claude"
        self.omp = self.root / "omp"
        self.state = self.root / "state"
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.now = dt.datetime(2026, 1, 2, 3, 4, tzinfo=dt.timezone.utc)

    def tearDown(self):
        self.temp.cleanup()

    def executable(self, name, responses):
        script = self.bin / f"{name}.py"
        script.write_text(textwrap.dedent(f"""
            import json, sys
            responses = {responses!r}
            key = " ".join(sys.argv[1:])
            value = responses.get(key)
            if value is None:
                print("unexpected: " + key, file=sys.stderr)
                raise SystemExit(7)
            print(json.dumps(value))
        """), encoding="utf-8")
        if os.name == "nt":
            wrapper = self.bin / f"{name}.cmd"
            wrapper.write_text(f'@"{sys.executable}" "{script}" %*\n', encoding="utf-8")
        else:
            wrapper = self.bin / name
            wrapper.write_text(f"#!{sys.executable}\n" + script.read_text(encoding="utf-8"), encoding="utf-8")
            wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR)
        return str(wrapper)

    def registry(self, pid, session_id, start, **extra):
        directory = self.claude / "sessions"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"{pid}.json").write_text(json.dumps({
            "pid": pid, "sessionId": session_id, "procStart": start, **extra
        }), encoding="utf-8")

    def transcript(self, session_id, *, cwd=None, title=None, direct_session=False):
        path = self.omp / "agent" / "sessions" / "synthetic" / f"session_{session_id}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        session = {"type": "session", "version": 3, "id": session_id,
                   "timestamp": "2026-01-02T01:04:00Z", "cwd": cwd}
        records = [session] if direct_session else [
            {"type": "title", "v": 1, "title": title or "Synthetic title", "source": "auto",
             "updatedAt": "2026-01-02T02:04:00Z", "pad": "   "},
            session,
        ]
        path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
        timestamp = self.now.timestamp()
        os.utime(path, (timestamp, timestamp))
        return path

    @staticmethod
    def info(pid, start="100"):
        return ProcessInfo(pid, 1, "claude.exe", start)

    def collect(self, claude_bin, omp_bin, lookup=lambda pid: None, processes=lambda: [], include_all=False):
        with mock.patch.dict(os.environ, {"CHM_STATE_DIR": str(self.state)}):
            return sessions.collect(
                claude_root=self.claude, omp_root=self.omp, claude_bin=claude_bin,
                omp_bin=omp_bin, process_lookup=lookup, process_lister=processes, now=self.now,
                include_all=include_all)

    def omp_registry(self, pid, session_id, start, *, busy=False):
        directory = self.state / "omp" / "sessions"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{pid}.json"
        path.write_text(json.dumps({
            "version": 1, "pid": pid, "process_start": start, "session_id": session_id,
            "session_file": str(self.transcript(session_id)), "cwd": "C:/extension",
            "title": "Extension title", "model": "provider/model", "busy": busy,
            "endpoint": "synthetic", "secret_file": str(directory / f"{pid}.secret.json"),
        }), encoding="utf-8")
        return path

    def test_omp_extension_registry_busy_idle_and_high_confidence(self):
        self.omp_registry(61, "busy-extension", "100", busy=True)
        self.omp_registry(62, "idle-extension", "200", busy=False)
        claude = self.executable("claude", {"agents --json --all": []})
        omp = self.executable("omp", {
            "session lease --json -- busy-extension idle-extension": {"held": [], "unknown": []},
            "collab list --json": {"hosts": []},
        })
        starts = {61: "100", 62: "200"}
        rows = {row["provider_task_id"]: row for row in self.collect(
            claude, omp, lambda pid: ProcessInfo(pid, 1, "omp.exe", starts.get(pid)))["sessions"]}
        self.assertEqual(("extension", "busy", "high"),
                         (rows["busy-extension"]["status_source"], rows["busy-extension"]["status"], rows["busy-extension"]["confidence"]))
        self.assertEqual(("extension", "idle", "high"),
                         (rows["idle-extension"]["status_source"], rows["idle-extension"]["status"], rows["idle-extension"]["confidence"]))

    def test_omp_stale_extension_registry_is_hidden_unless_all_and_retained(self):
        path = self.omp_registry(63, "stale-extension", "old")
        self.omp_registry(65, "restarted", "old")
        claude = self.executable("claude", {"agents --json --all": []})
        omp = self.executable("omp", {
            "session lease --json -- restarted stale-extension": {"held": ["restarted"], "unknown": ["stale-extension"]},
            "collab list --json": {"hosts": []},
        })
        def lookup(pid):
            return ProcessInfo(pid, 1, "omp.exe", "new")

        rows = {row["provider_task_id"]: row for row in self.collect(claude, omp, lookup)["sessions"]}
        # The lease still proves the session is live; the dead record's pid is not reported.
        self.assertEqual(["restarted"], list(rows))
        self.assertEqual(("unknown", "lease", "live", None),
                         (rows["restarted"]["status"], rows["restarted"]["status_source"],
                          rows["restarted"]["lifecycle_state"], rows["restarted"]["pid"]))
        rows = {row["provider_task_id"]: row for row in self.collect(claude, omp, lookup, include_all=True)["sessions"]}
        row = rows["stale-extension"]
        self.assertEqual(("stale-registry", "extension", "dead", "high"),
                         (row["status"], row["status_source"], row["lifecycle_state"], row["confidence"]))
        self.assertTrue(path.exists())

    def test_omp_leftover_record_never_hides_the_live_one(self):
        # A restart leaves the old record behind; whichever file is read last,
        # the live process's record must win.
        self.omp_registry(70, "live-first", "100")
        self.omp_registry(71, "live-first", "gone")
        self.omp_registry(80, "live-last", "gone")
        self.omp_registry(81, "live-last", "200")
        claude = self.executable("claude", {"agents --json --all": []})
        omp = self.executable("omp", {
            "session lease --json -- live-first live-last": {"held": [], "unknown": []},
            "collab list --json": {"hosts": []},
        })
        starts = {70: "100", 81: "200"}
        rows = {row["provider_task_id"]: row for row in self.collect(
            claude, omp, lambda pid: ProcessInfo(pid, 1, "omp.exe", starts.get(pid, "other")))["sessions"]}
        self.assertEqual(("extension", "live", 70),
                         (rows["live-first"]["status_source"], rows["live-first"]["lifecycle_state"], rows["live-first"]["pid"]))
        self.assertEqual(("extension", "live", 81),
                         (rows["live-last"]["status_source"], rows["live-last"]["lifecycle_state"], rows["live-last"]["pid"]))

    def test_omp_extension_and_subagent_transcript_produce_one_row(self):
        self.omp_registry(64, "parent-extension", "100")
        parent = self.transcript("parent-extension")
        child = parent.parent / parent.stem / "Helper.jsonl"
        child.parent.mkdir()
        child.write_text(json.dumps({"type": "session", "id": "child"}) + "\n", encoding="utf-8")
        claude = self.executable("claude", {"agents --json --all": []})
        omp = self.executable("omp", {
            "session lease --json -- parent-extension": {"held": [], "unknown": []},
            "collab list --json": {"hosts": []},
        })
        rows = self.collect(claude, omp, lambda pid: ProcessInfo(pid, 1, "omp.exe", "100"))["sessions"]
        self.assertEqual(["parent-extension"], [row["provider_task_id"] for row in rows])

    def test_omp_without_extension_record_falls_back_to_lease(self):
        self.transcript("lease-only")
        claude = self.executable("claude", {"agents --json --all": []})
        omp = self.executable("omp", {
            "session lease --json -- lease-only": {"held": ["lease-only"], "unknown": []},
            "collab list --json": {"hosts": []},
        })
        row = self.collect(claude, omp)["sessions"][0]
        self.assertEqual(("lease", "unknown", "high"),
                         (row["status_source"], row["status"], row["confidence"]))

    def test_agents_and_registry_merge_without_socket_path(self):
        self.registry(41, "alpha", "100", cwd="C:/registry", status="waiting",
                      startedAt=1767315840000, messagingSocketPath="synthetic-secret-pipe")
        claude = self.executable("claude", {"agents --json --all": [{
            "sessionId": "alpha", "pid": 41, "cwd": "C:/work", "name": "builder",
            "status": "busy", "waitingFor": "input", "startedAt": 1767319440000
        }]})
        omp = self.executable("omp", {"collab list --json": {"version": 1, "hosts": []}})
        report = self.collect(claude, omp, lambda pid: self.info(pid))
        row = report["sessions"][0]
        self.assertEqual(("agents-json", "busy", "C:/work"),
                         (row["status_source"], row["status"], row["cwd"]))
        self.assertEqual("2026-01-02T02:04:00+00:00", row["started_at"])
        self.assertNotIn("messagingSocketPath", json.dumps(report))

    def test_registry_only_live_stale_and_pid_reuse(self):
        self.registry(51, "live", "100", status="idle", startedAt="2026-01-02T01:04:00Z")
        self.registry(52, "gone", "200")
        self.registry(53, "reused", "old")
        claude = self.executable("claude", {"agents --json --all": []})
        omp = self.executable("omp", {"collab list --json": {"hosts": []}})
        def lookup(pid):
            return self.info(pid, "new" if pid == 53 else "100") if pid != 52 else None

        rows = {row["provider_task_id"]: row for row in self.collect(claude, omp, lookup)["sessions"]}
        self.assertEqual(("live", "idle", "registry"),
                         (rows["live"]["lifecycle_state"], rows["live"]["status"], rows["live"]["status_source"]))
        self.assertEqual("2026-01-02T01:04:00+00:00", rows["live"]["started_at"])
        for key in ("gone", "reused"):
            self.assertEqual(("dead", "stale-registry"),
                             (rows[key]["lifecycle_state"], rows[key]["status"]))

    def test_bridge_daemon_endpoints_are_not_listed_as_claude_sessions(self):
        self.registry(54, "user-session", "100")
        self.registry(55, "chm-bridge-0123456789abcdef01234567", "100", name="chm-omp-session", kind="daemon")
        self.registry(56, "cctrl-bridge-0123456789abcdef01234567", "100", kind="daemon")
        claude = self.executable("claude", {"agents --json --all": [
            {"sessionId": "chm-bridge-0123456789abcdef01234567", "status": "idle", "pid": 55}]})
        omp = self.executable("omp", {"collab list --json": {"hosts": []}})
        rows = self.collect(claude, omp, self.info)["sessions"]
        self.assertEqual(["user-session"], [row["provider_task_id"] for row in rows])

    def test_missing_claude_warns_but_omp_remains(self):
        self.transcript("omp-live", cwd="C:/project", title="Useful work")
        omp = self.executable("omp", {
            "session lease --json -- omp-live": {"held": ["omp-live"], "unknown": []},
            "collab list --json": {"hosts": []},
        })
        report = self.collect(str(self.bin / "absent"), omp)
        self.assertEqual(["omp-live"], [row["provider_task_id"] for row in report["sessions"]])
        self.assertTrue(any(warning["provider"] == "claude" for warning in report["warnings"]))

    def test_lease_held_unknown_breadcrumb_and_collab(self):
        one = self.transcript("held-one", cwd="C:/header", title="Header title")
        self.transcript("ended-two", cwd="C:/old")
        breadcrumbs = self.omp / "agent" / "terminal-sessions"
        breadcrumbs.mkdir(parents=True)
        (breadcrumbs / "wt-synthetic").write_text(f"C:/breadcrumb\n{one}\n", encoding="utf-8")
        claude = self.executable("claude", {"agents --json --all": []})
        omp = self.executable("omp", {
            "session lease --json -- ended-two held-one": {"held": ["held-one"], "unknown": ["ended-two"]},
            "collab list --json": {"hosts": [{"sessionId": "held-one", "pid": 71, "busy": False}]},
        })
        report = self.collect(claude, omp)
        self.assertEqual(1, len(report["sessions"]))
        row = report["sessions"][0]
        self.assertEqual(("held-one", "idle", "collab", 71, "C:/header"),
                         (row["provider_task_id"], row["status"], row["status_source"], row["pid"], row["cwd"]))
        self.assertEqual(("Header title", "2026-01-02T01:04:00+00:00", "2026-01-02T03:04:00+00:00"),
                         (row["title"], row["started_at"], row["last_activity_at"]))
        self.assertNotIn("modified_at", row)
        self.assertEqual("2h", sessions._age(row, self.now))

    def test_older_transcript_starts_with_session_header(self):
        self.transcript("older", cwd="C:/older", direct_session=True)
        claude = self.executable("claude", {"agents --json --all": []})
        omp = self.executable("omp", {
            "session lease --json -- older": {"held": ["older"], "unknown": []},
            "collab list --json": {"hosts": []},
        })
        row = self.collect(claude, omp)["sessions"][0]
        self.assertEqual(("older", "C:/older", None),
                         (row["provider_task_id"], row["cwd"], row["title"]))

    def test_subagent_transcripts_are_not_sessions(self):
        parent = self.transcript("parent")
        child = parent.parent / parent.stem / "Helper.jsonl"
        child.parent.mkdir()
        child.write_text(json.dumps({"type": "session", "version": 3, "id": "child",
                                     "timestamp": "2026-01-02T01:05:00Z"}) + "\n", encoding="utf-8")
        claude = self.executable("claude", {"agents --json --all": []})
        omp = self.executable("omp", {
            "session lease --json -- parent": {"held": ["parent"], "unknown": []},
            "collab list --json": {"hosts": []},
        })
        report = self.collect(claude, omp, processes=lambda: [ProcessInfo(9, 1, "omp.exe", "1")])
        self.assertEqual(["parent"], [row["provider_task_id"] for row in report["sessions"]])
        self.assertEqual([], report["warnings"])

    def test_all_includes_ended_and_worker_child_is_excluded_from_count(self):
        self.transcript("held")
        self.transcript("ended")
        claude = self.executable("claude", {"agents --json --all": []})
        omp = self.executable("omp", {
            "session lease --json -- ended held": {"held": ["held"], "unknown": ["ended"]},
            "collab list --json": {"hosts": []},
        })
        def processes():
            return [ProcessInfo(80, 1, "omp.exe", "1"), ProcessInfo(81, 80, "omp.exe", "2")]

        with mock.patch.dict(os.environ, {"CHM_STATE_DIR": str(self.state)}):
            report = sessions.collect(claude_root=self.claude, omp_root=self.omp, claude_bin=claude,
                                      omp_bin=omp, include_all=True, process_lister=processes,
                                      process_lookup=lambda pid: None, now=self.now)
        states = {row["provider_task_id"]: row["lifecycle_state"] for row in report["sessions"]}
        self.assertEqual({"ended": "ended", "held": "live"}, states)
        self.assertFalse(any("does not match" in warning["message"] for warning in report["warnings"]))

    def test_capability_shape_is_discovery_only(self):
        self.transcript("held")
        claude = self.executable("claude", {"agents --json --all": []})
        omp = self.executable("omp", {
            "session lease --json -- held": {"held": ["held"], "unknown": []},
            "collab list --json": {"hosts": []},
        })
        row = self.collect(claude, omp, processes=lambda: [ProcessInfo(80, 1, "omp", "1")])["sessions"][0]
        self.assertEqual({"tmux_attach", "app_open", "handoff", "cctrl_restore"}, set(row["action_capabilities"]))
        for capability in row["action_capabilities"].values():
            self.assertEqual({"available": False, "reason": "discovery-only"}, capability)

    def test_table_truncates_and_pads_wide_title(self):
        document = {
            "generated_at": self.now.isoformat(), "warnings": [],
            "sessions": [{"provider": "omp", "status": "live", "title": "🚀" * 20,
                          "cwd": "C:/work", "pid": None, "started_at": "2026-01-02T01:04:00Z",
                          "last_activity_at": "2026-01-02T02:04:00Z"}],
        }
        table = sessions._table(document)
        self.assertIn("AGE  LAST", table.splitlines()[0])
        self.assertIn("2h   1h", table)
        self.assertEqual(12, table.splitlines()[1].count("🚀"))


class SessionsCliTests(unittest.TestCase):
    def test_usage_error_is_one(self):
        with self.assertRaises(SystemExit) as raised:
            sessions.main(["--days", "-1"])
        self.assertEqual(1, raised.exception.code)

    def test_json_output(self):
        document = {"version": 1, "generated_at": "2026-01-01T00:00:00+00:00", "sessions": [], "warnings": []}
        with mock.patch.object(sessions, "collect", return_value=document), mock.patch("builtins.print") as output:
            self.assertEqual(0, sessions.main(["--json"]))
        self.assertEqual(document, json.loads(output.call_args.args[0]))


class TextOutputTests(unittest.TestCase):
    def test_unencodable_title_is_replaced_not_fatal(self):
        # A Windows console or pipe often uses cp1252, which has no emoji.
        import io
        raw = io.BytesIO()
        stream = io.TextIOWrapper(raw, encoding="cp1252", newline="\n")
        with mock.patch.object(sys, "stdout", stream):
            sessions._print_text("title \U0001f419 ok")
        stream.flush()
        self.assertEqual(b"title ? ok\n", raw.getvalue())


if __name__ == "__main__":
    unittest.main()
