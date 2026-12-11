"""chm doctor against stub claude/codex executables on PATH and a temp HOME."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from cross_harness_messenger import doctor
from cross_harness_messenger import native_bridge as bridge

if sys.platform == "win32":
    raise unittest.SkipTest("POSIX-only: needs sh stubs, Unix sockets, file modes or umask (see README, Windows)")


class DoctorCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.home = self.root / "home"
        self.home.mkdir()
        self.state = self.root / "state"
        self.managed = self.root / "managed-settings.json"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("CHM_", "CCTRL_", "CLAUDE", "CODEX"))
                    and k not in ("TMUX", "TMUX_PANE")}
        self.env.update({"HOME": str(self.home), "PATH": f"{self.bin}:/usr/bin:/bin", "PYTHONPATH": str(ROOT / "src"),
                         "CHM_STATE_DIR": str(self.state), "CHM_CLAUDE_MANAGED_SETTINGS": str(self.managed)})

    def tearDown(self):
        self.temp.cleanup()

    def stub(self, name, text, delay=0):
        path = self.bin / name
        path.write_text(f"#!/bin/sh\n{'sleep %s' % delay if delay else ':'}\necho '{text}'\n")
        path.chmod(0o755)

    def settings(self, value, where="user"):
        path = self.home / ".claude" / "settings.json" if where == "user" else self.managed
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"crossSessionInbound": value} if value else {}))

    def run_doctor(self, *args):
        proc = subprocess.run([sys.executable, "-m", "cross_harness_messenger.cli", "doctor", *args],
                              env=self.env, capture_output=True, text=True, timeout=60, cwd=str(ROOT))
        return proc

    def report(self, *args):
        proc = self.run_doctor("--json", *args)
        return proc.returncode, json.loads(proc.stdout)

    @staticmethod
    def get(report, check_id):
        return next(c for c in report["checks"] if c["id"] == check_id)


class VersionTests(DoctorCase):
    def test_baseline_newer_older_missing(self):
        self.stub("claude", "2.1.325 (Claude Code)")
        self.stub("codex", "codex-cli 0.200.1")
        code, report = self.report()
        self.assertEqual((0, True), (code, report["ok"]))
        self.assertEqual("ok", self.get(report, "claude")["status"])
        self.assertIn("matches the pinned baseline", self.get(report, "claude")["summary"])
        self.assertIn("newer than the verified baseline", self.get(report, "codex")["summary"])

        self.stub("claude", "2.0.9 (Claude Code)")
        code, report = self.report()
        self.assertEqual((1, False), (code, report["ok"]))
        self.assertEqual("fail", self.get(report, "claude")["status"])
        self.assertIn("upgrade claude", self.get(report, "claude")["fix"])

        (self.bin / "claude").unlink()
        code, report = self.report()
        self.assertEqual(0, code)
        self.assertEqual("warn", self.get(report, "claude")["status"])

    def test_unparseable_output_is_a_warning_with_a_fix(self):
        self.stub("claude", "no digits here")
        item = self.get(self.report()[1], "claude")
        self.assertEqual("warn", item["status"])
        self.assertIn("printed no version", item["summary"])

    def test_probe_timeout_is_configurable_and_defaults_to_five_seconds(self):
        self.stub("claude", "2.1.325", delay=1.5)
        self.assertEqual(5.0, doctor.DEFAULT_TIMEOUT)
        self.assertEqual("ok", self.get(self.report()[1], "claude")["status"])
        item = self.get(self.report("--timeout", "0.3")[1], "claude")
        self.assertEqual("warn", item["status"])
        self.assertIn("did not answer within 0.3s", item["summary"])
        self.env["CHM_DOCTOR_TIMEOUT"] = "0.3"
        self.assertEqual("warn", self.get(self.report()[1], "claude")["status"])
        self.env["CHM_DOCTOR_TIMEOUT"] = "10"
        self.assertEqual("ok", self.get(self.report()[1], "claude")["status"])

    def test_codex_bin_override_is_used(self):
        other = self.root / "elsewhere"
        other.write_text("#!/bin/sh\necho 0.167.0\n")
        other.chmod(0o755)
        self.env["CHM_CODEX_BIN"] = str(other)
        item = self.get(self.report()[1], "codex")
        self.assertEqual(("ok", str(other)), (item["status"], item["path"]))

    def test_bad_timeout_is_rejected(self):
        self.assertEqual(2, self.run_doctor("--timeout", "0").returncode)


class StateAndDaemonTests(DoctorCase):
    def test_missing_state_dir_will_be_created_and_nothing_is_written(self):
        item = self.get(self.report()[1], "state_dir")
        self.assertEqual("ok", item["status"])
        self.assertIn("will be created", item["summary"])
        self.assertFalse(self.state.exists())

    def test_writable_and_unwritable_state_dir(self):
        self.state.mkdir()
        self.assertEqual("ok", self.get(self.report()[1], "state_dir")["status"])
        self.assertEqual([], list(self.state.iterdir()))
        if os.geteuid() == 0:
            self.skipTest("root ignores directory permissions")
        self.state.chmod(0o500)
        try:
            code, report = self.report()
        finally:
            self.state.chmod(0o700)
        self.assertEqual("fail", self.get(report, "state_dir")["status"])
        self.assertEqual(1, code)

    def test_state_path_that_is_a_file_fails(self):
        self.state.write_text("x")
        self.assertEqual("fail", self.get(self.report()[1], "state_dir")["status"])

    def test_daemon_counts_only_live_endpoints(self):
        self.assertEqual(0, self.get(self.report()[1], "daemon")["running"])
        store = bridge.Store(self.state)
        me = os.getpid()
        with store.db() as db:
            db.execute("INSERT INTO endpoints VALUES (?,?,?,?,?,?,?)",
                       ("codex:live", me, bridge.start_identity(me), "s", "n", "chm-x", "/"))
            db.execute("INSERT INTO endpoints VALUES (?,?,?,?,?,?,?)",
                       ("codex:stale", me, "Thu Jan  1 00:00:00 1970", "s", "n", "chm-y", "/"))
        item = self.get(self.report()[1], "daemon")
        self.assertEqual((1, ["codex:live"]), (item["running"], item["actors"]))

    def test_unreadable_ledger_warns(self):
        self.state.mkdir()
        (self.state / "ledger.sqlite3").write_text("this is not sqlite")
        self.assertEqual("warn", self.get(self.report()[1], "daemon")["status"])


class InboundTests(DoctorCase):
    def test_unset_is_ok_with_the_default_explained(self):
        item = self.get(self.report()[1], "claude_inbound")
        self.assertEqual(("ok", None), (item["status"], item["value"]))
        self.assertIn("default admission", item["summary"])

    def test_accept_hold_and_refuse_in_user_settings(self):
        expected = {"accept": "ok", "hold": "warn", "refuse": "fail"}
        for value, status in expected.items():
            with self.subTest(value=value):
                self.settings(value)
                code, report = self.report()
                item = self.get(report, "claude_inbound")
                self.assertEqual((status, value, "user"), (item["status"], item["value"], item["source"]))
                self.assertEqual(1 if status == "fail" else 0, code)
                if status != "ok":
                    self.assertIn('"crossSessionInbound": "accept"', item["fix"])
                    self.assertIn(str(self.home / ".claude" / "settings.json"), item["fix"])

    def test_managed_settings_override_user_settings_and_the_fix_names_the_admin(self):
        self.settings("accept", "user")
        self.settings("refuse", "managed")
        item = self.get(self.report()[1], "claude_inbound")
        self.assertEqual(("fail", "refuse", "managed"), (item["status"], item["value"], item["source"]))
        self.assertIn("managed settings", item["fix"])
        self.assertIn("ask whoever manages", item["fix"])

    def test_config_dir_is_honoured_and_bad_files_are_reported_not_fatal(self):
        cfg = self.root / "claude-config"
        cfg.mkdir()
        (cfg / "settings.json").write_text("{not json")
        self.env["CLAUDE_CONFIG_DIR"] = str(cfg)
        item = self.get(self.report()[1], "claude_inbound")
        self.assertEqual("warn", item["status"])
        self.assertTrue(item["problems"])
        (cfg / "settings.json").write_text(json.dumps({"crossSessionInbound": "maybe"}))
        self.assertEqual("warn", self.get(self.report()[1], "claude_inbound")["status"])

    def test_settings_files_are_never_modified(self):
        self.settings("refuse")
        before = (self.home / ".claude" / "settings.json").read_bytes()
        self.report()
        self.assertEqual(before, (self.home / ".claude" / "settings.json").read_bytes())


class OutputTests(DoctorCase):
    def test_human_output_lists_every_check_with_fixes_and_a_verdict(self):
        self.stub("claude", "2.0.0")
        self.settings("hold")
        proc = self.run_doctor()
        self.assertEqual(1, proc.returncode)
        for name in ("python", "claude", "codex", "state_dir", "daemon", "omp_registry", "omp_extension", "claude_inbound"):
            self.assertIn(f"{name}:", proc.stdout)
        self.assertIn("[fail] claude:", proc.stdout)
        self.assertIn("[warn] claude_inbound:", proc.stdout)
        self.assertIn("fix:", proc.stdout)
        self.assertTrue(proc.stdout.strip().endswith("1 failed, 2 warning(s)"), proc.stdout)

    def test_neither_tool_found_reports_warn_not_ok(self):
        proc = self.run_doctor()
        self.assertEqual(0, proc.returncode)
        self.assertTrue(proc.stdout.strip().startswith("[ok") or "WARN:" in proc.stdout, proc.stdout)
        self.assertIn("WARN: 0 failed", proc.stdout)
        self.assertNotIn("\nOK:", proc.stdout)

    def test_json_report_shape(self):
        code, report = self.report()
        self.assertEqual(["python", "claude", "codex", "state_dir", "daemon", "omp_registry", "omp_extension",
                          "claude_inbound"],
                         [c["id"] for c in report["checks"]])
        self.assertTrue(all(c["status"] in ("ok", "warn", "fail") and c["summary"] for c in report["checks"]))

    def test_global_root_option_and_namespace_are_honoured(self):
        other = self.root / "other-state"
        proc = subprocess.run([sys.executable, "-m", "cross_harness_messenger.cli", "--root", str(other), "doctor", "--json"],
                              env=self.env, capture_output=True, text=True, timeout=60, cwd=str(ROOT))
        report = json.loads(proc.stdout)
        self.assertEqual(str(other), self.get(report, "state_dir")["path"])


if __name__ == "__main__":
    unittest.main()
