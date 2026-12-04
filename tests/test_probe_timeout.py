"""The `codex --version` validation timeout is configurable (CHM_CODEX_PROBE_TIMEOUT, default 5s)."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from cross_harness_messenger.codex import app_server
from cross_harness_messenger.codex.app_server import AdapterError, discover_runtime, probe_timeout

SLOW = "#!/bin/sh\nsleep 1\necho codex-cli 0.167.0\n"

if sys.platform == "win32":
    raise unittest.SkipTest("POSIX-only: needs sh stubs, Unix sockets, file modes or umask (see README, Windows)")


class ProbeTimeoutTests(unittest.TestCase):
    def test_default_is_five_seconds(self):
        self.assertEqual(5.0, probe_timeout({}))

    def test_env_sets_it(self):
        self.assertEqual(12.5, probe_timeout({"CHM_CODEX_PROBE_TIMEOUT": "12.5"}))

    def test_bad_values_fall_back_to_the_default(self):
        for value in ("", "abc", "0", "-3", "nan", "inf"):
            with self.subTest(value=value):
                self.assertEqual(5.0, probe_timeout({"CHM_CODEX_PROBE_TIMEOUT": value}))

    def test_discovery_passes_the_configured_value_to_the_probe(self):
        seen = []

        def spy(candidate, source, timeout):
            seen.append(timeout)
            return app_server.Runtime(candidate, source, "0.167.0")

        with patch.object(app_server, "_validated_runtime", spy):
            with patch.dict(os.environ, {"CHM_CODEX_PROBE_TIMEOUT": "7"}):
                discover_runtime("/fake/codex")
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("CHM_CODEX_PROBE_TIMEOUT", None)
                discover_runtime("/fake/codex")
            discover_runtime("/fake/codex", validation_timeout=1.5)
        self.assertEqual([7.0, 5.0, 1.5], seen)

    def test_a_slow_codex_fails_a_short_timeout_and_passes_a_long_one(self):
        with tempfile.TemporaryDirectory() as directory:
            executable = Path(directory) / "codex"
            executable.write_text(SLOW)
            executable.chmod(0o700)
            with patch.dict(os.environ, {"CHM_CODEX_PROBE_TIMEOUT": "0.2"}):
                with self.assertRaises(AdapterError):
                    discover_runtime(str(executable))
            with patch.dict(os.environ, {"CHM_CODEX_PROBE_TIMEOUT": "10"}):
                self.assertEqual("0.167.0", discover_runtime(str(executable)).cli_version)


if __name__ == "__main__":
    unittest.main()
