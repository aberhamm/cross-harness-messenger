"""Portable checks (they run on Windows too): imports, locks, unsupported-platform errors, state paths."""
import io
import contextlib
import json
import os
from pathlib import Path
import sys
import tempfile
import subprocess
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from cross_harness_messenger import _platform, cli, doctor, namespace as ns
from cross_harness_messenger import native_bridge


class ImportTests(unittest.TestCase):
    def test_every_module_imports(self):
        import importlib
        for name in ("adapters", "cli", "doctor", "identity", "mcp", "namespace", "native_bridge",
                     "codex.app_server", "codex.websocket", "transports.claude", "transports.codex",
                     "fallbacks.cctrl"):
            importlib.import_module("cross_harness_messenger." + name)

    def test_single_version_source(self):
        import cross_harness_messenger as pkg
        from cross_harness_messenger import mcp
        self.assertEqual("0.1.0", pkg.__version__)
        self.assertEqual(pkg.__version__, mcp.SERVER_VERSION)


class LockTests(unittest.TestCase):
    def test_second_holder_is_refused_until_the_first_closes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "lock"
            first = path.open("a+")
            second = path.open("a+")
            try:
                self.assertTrue(_platform.try_lock(first))
                self.assertFalse(_platform.try_lock(second))
                first.close()
                self.assertTrue(_platform.try_lock(second))
            finally:
                first.close()
                second.close()

    def test_pid_alive(self):
        self.assertTrue(_platform.pid_alive(os.getpid()))


class ProcessInfoTests(unittest.TestCase):
    def test_child_process_identity_and_listing(self):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            first = _platform.process_info(child.pid)
            second = _platform.process_info(child.pid)
            self.assertIsNotNone(first)
            self.assertEqual(child.pid, first.pid)
            self.assertEqual(os.getpid(), first.ppid)
            self.assertTrue(first.name)
            self.assertTrue(first.start)
            self.assertEqual(first.start, second.start)
            self.assertIn(child.pid, {process.pid for process in _platform.list_processes()})
            if sys.platform == "win32":
                filetime = int(first.start)
                now_filetime = int((time.time() + 11644473600) * 10_000_000)
                self.assertLess(abs(filetime - now_filetime), 10 * 10_000_000)
        finally:
            child.terminate()
            child.wait(timeout=10)

    def test_dead_pid_returns_none(self):
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        child.wait(timeout=10)
        self.assertIsNone(_platform.process_info(child.pid))

    def test_posix_parser_preserves_start_spacing_and_spaced_command(self):
        output = "  123   45 Thu Dec  4 10:11:12 2026 /Applications/Visual Studio Code.app/Contents/MacOS/Electron\n"
        self.assertEqual(
            [_platform.ProcessInfo(
                pid=123,
                ppid=45,
                name="Electron",
                start="Thu Dec  4 10:11:12 2026",
                image="/Applications/Visual Studio Code.app/Contents/MacOS/Electron",
            )],
            _platform._parse_posix_processes(output),
        )


class UnsupportedPlatformTests(unittest.TestCase):
    def test_require_posix_raises_a_clear_error_on_windows(self):
        with mock.patch.object(_platform, "IS_WINDOWS", True):
            with self.assertRaises(_platform.UnsupportedPlatform) as caught:
                _platform.require_posix()
        self.assertEqual("unsupported-platform", caught.exception.code)
        self.assertIn("not supported on Windows", str(caught.exception))

    def test_bridge_verbs_print_json_error_not_a_traceback_on_windows(self):
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(_platform, "IS_WINDOWS", True), \
                contextlib.redirect_stdout(out):
            code = native_bridge.main(["--root", tmp, "list"])
        self.assertEqual(1, code)
        error = json.loads(out.getvalue())["error"]
        self.assertEqual("unsupported-platform", error["code"])

    def test_help_and_doctor_work_everywhere(self):
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as caught:
            cli.main(["--help"])
        self.assertEqual(0, caught.exception.code)
        report = doctor.run_checks(timeout=5)
        self.assertIn("python", [c["id"] for c in report["checks"]])

    def test_doctor_reports_native_windows_transport_version(self):
        with mock.patch.object(doctor, "IS_WINDOWS", True):
            report = doctor.run_checks(timeout=5)
        platform = [c for c in report["checks"] if c["id"] == "platform"]
        self.assertEqual("ok", platform[0]["status"])
        self.assertEqual("2.1.336", platform[0]["verified_version"])


class StatePathTests(unittest.TestCase):
    def test_state_root_prefers_explicit_then_xdg(self):
        space = ns.Namespace("chm")
        self.assertEqual(Path("/x"), space.state_root({"CHM_STATE_DIR": "/x"}))
        self.assertEqual(Path("/s") / "chm", space.state_root({"XDG_STATE_HOME": "/s"}))

    def test_state_root_uses_localappdata_on_windows(self):
        with mock.patch.object(sys, "platform", "win32"):
            root = ns.Namespace("chm").state_root({"LOCALAPPDATA": "C:/LocalState"})
        self.assertEqual(Path("C:/LocalState") / "chm", root)


if __name__ == "__main__":
    unittest.main()
