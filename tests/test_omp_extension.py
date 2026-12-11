"""`chm omp install` and the doctor omp_extension check, against a temp CHM_OMP_DIR."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from cross_harness_messenger import doctor
from cross_harness_messenger import omp_extension as ext
from cross_harness_messenger._platform import ProcessInfo
from cross_harness_messenger.transports import omp


class OmpExtensionCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.omp_dir = self.base / "omp-home"
        self.omp_dir.mkdir()
        self.state = self.base / "state"
        env = mock.patch.dict(os.environ, {"CHM_OMP_DIR": str(self.omp_dir)})
        env.start()
        self.addCleanup(env.stop)
        self.installed = self.omp_dir / "agent" / "extensions" / "chm.ts"
        self.packaged = ext.packaged_path()

    def tearDown(self):
        self.temp.cleanup()


class BuildAndInstallTests(OmpExtensionCase):
    def test_build_id_ignores_line_endings(self):
        lf, crlf = self.base / "lf.ts", self.base / "crlf.ts"
        lf.write_bytes(b"const a = 1;\nconst b = 2;\n")
        crlf.write_bytes(b"const a = 1;\r\nconst b = 2;\r\n")
        self.assertEqual(ext.build_id(lf), ext.build_id(crlf))
        self.assertRegex(ext.build_id(lf), r"^[0-9a-f]{16}$")

    def test_packaged_copy_resolves_in_source_layout(self):
        self.assertIsNotNone(self.packaged)
        self.assertEqual((ROOT / "extensions" / "omp" / "chm.ts").read_bytes(), self.packaged.read_bytes())

    def test_install_then_unchanged_then_updated(self):
        first = ext.install()
        self.assertEqual("installed", first["status"])
        self.assertEqual(self.packaged.read_bytes(), self.installed.read_bytes())
        self.assertEqual("unchanged", ext.install()["status"])
        self.installed.write_text("// an older build\n", encoding="utf-8")
        old = ext.build_id(self.installed)
        updated = ext.install()
        self.assertEqual(("updated", old, first["build"]), (updated["status"], updated["previous_build"], updated["build"]))
        self.assertEqual(self.packaged.read_bytes(), self.installed.read_bytes())
        self.assertEqual([], [p.name for p in self.installed.parent.iterdir() if p.name != "chm.ts"])

    def test_check_never_writes_and_fails_when_missing_or_outdated(self):
        self.assertEqual(1, self.run_main("install", "--check"))
        self.assertFalse(self.installed.exists())
        self.installed.parent.mkdir(parents=True)
        self.installed.write_text("// an older build\n", encoding="utf-8")
        self.assertEqual("outdated", ext.install(check=True)["status"])
        self.assertEqual(1, self.run_main("install", "--check"))
        self.assertEqual("// an older build\n", self.installed.read_text(encoding="utf-8"))
        self.assertEqual(0, self.run_main("install"))
        self.assertEqual(0, self.run_main("install", "--check"))

    def test_unavailable_when_no_packaged_copy(self):
        with mock.patch.object(ext, "packaged_path", return_value=None):
            self.assertEqual("unavailable", ext.install()["status"])
            self.assertEqual(1, self.run_main("install"))
        self.assertFalse(self.installed.exists())

    def test_cli_dispatch_prints_json(self):
        env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
        proc = subprocess.run([sys.executable, "-m", "cross_harness_messenger.cli", "omp", "install", "--check", "--json"],
                              env=env, capture_output=True, text=True, timeout=60, cwd=str(ROOT))
        self.assertEqual(1, proc.returncode, proc.stderr)
        result = json.loads(proc.stdout)
        self.assertEqual(("missing", str(self.installed)), (result["status"], result["path"]))
        self.assertFalse(self.installed.exists())

    def run_main(self, *argv):
        with mock.patch("builtins.print"):
            return ext.main(list(argv))


class DoctorCheckTests(OmpExtensionCase):
    def record(self, pid, session_id, build=None):
        directory = omp.registry_dir(self.state)
        directory.mkdir(parents=True, exist_ok=True)
        value = {"version": 1, "pid": pid, "process_start": str(pid * 100), "session_id": session_id}
        if build is not None:
            value["extension_build"] = build
        path = directory / f"{pid}.json"
        path.write_text(json.dumps(value), encoding="utf-8")
        path.chmod(0o600)

    def check(self, running=()):
        starts = {pid: str(pid * 100) for pid in running}
        lookup = lambda pid: ProcessInfo(pid, 1, "omp", starts[pid]) if pid in starts else None  # noqa: E731
        with mock.patch.object(omp, "process_info", side_effect=lookup):
            return doctor.check_omp_extension(self.state)

    def test_omp_not_found_is_ok(self):
        with mock.patch.dict(os.environ, {"CHM_OMP_DIR": str(self.base / "absent")}):
            item = self.check()
        self.assertEqual(("ok", "OMP not found; extension not needed"), (item["status"], item["summary"]))

    def test_no_packaged_copy_is_ok(self):
        with mock.patch.object(ext, "packaged_path", return_value=None):
            self.assertEqual("ok", self.check()["status"])

    def test_not_installed_warns_with_install_fix(self):
        item = self.check()
        self.assertEqual("warn", item["status"])
        self.assertIn("chm omp install", item["fix"])

    def test_outdated_install_warns(self):
        self.installed.parent.mkdir(parents=True)
        self.installed.write_text("// an older build\n", encoding="utf-8")
        item = self.check()
        self.assertEqual("warn", item["status"])
        self.assertIn("out of date", item["summary"])
        self.assertIn("chm omp install", item["fix"])

    def test_lists_live_sessions_on_older_or_missing_build(self):
        ext.install()
        build = ext.build_id(self.installed)
        self.record(7, "current", build)
        self.record(8, "older", "0123456789abcdef")
        self.record(9, "unknown")
        self.record(10, "dead-and-older", "0123456789abcdef")
        item = self.check(running=(7, 8, 9))
        self.assertEqual("warn", item["status"])
        self.assertEqual(["older", "unknown"], item["stale_sessions"])
        self.assertIn("omp --resume", item["fix"])

    def test_current_install_and_sessions_is_ok(self):
        ext.install()
        self.record(7, "current", ext.build_id(self.installed))
        item = self.check(running=(7,))
        self.assertEqual(("ok", []), (item["status"], item["stale_sessions"]))

    def test_check_never_writes_to_omp_dir(self):
        self.check()
        self.assertEqual([], list(self.omp_dir.iterdir()))


if __name__ == "__main__":
    unittest.main()
