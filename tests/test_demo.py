"""The crash-and-retry demo runs end to end (fake App Server, temp dirs only) and exits 0."""
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]

if sys.platform == "win32":
    raise unittest.SkipTest("POSIX-only: needs sh stubs, Unix sockets, file modes or umask (see README, Windows)")


class DemoTests(unittest.TestCase):
    def test_crash_and_retry_demo_passes(self):
        done = subprocess.run([sys.executable, str(ROOT / "demo" / "crash_retry.py")],
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=240)
        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        self.assertIn("PASS: crash, restart, retry: 1 delivery, 0 duplicates.", done.stdout)
        self.assertIn("persisted", done.stdout)


if __name__ == "__main__":
    unittest.main()
