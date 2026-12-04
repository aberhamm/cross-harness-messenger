"""Namespace, env compatibility, fallback loading, the cctrl adapter and the chm entry point."""
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))
from cross_harness_messenger import adapters, cli
from cross_harness_messenger import namespace as ns
from cross_harness_messenger import native_bridge as bridge
from cross_harness_messenger.codex import app_server
from cross_harness_messenger.fallbacks.cctrl import CctrlMailboxFallback
from fake_router import FakeRouter

if sys.platform == "win32":
    raise unittest.SkipTest("POSIX-only: needs sh stubs, Unix sockets, file modes or umask (see README, Windows)")


class UseNamespace:
    """Restore the process-wide namespace and fallback after each test."""

    def setUp(self):
        self._ns = ns.current()
        self._fb = adapters.get_fallback()
        self.addCleanup(self._restore)

    def _restore(self):
        ns.configure(self._ns.name, self._ns.cli)
        adapters.set_fallback(self._fb)


class NamespaceTests(UseNamespace, unittest.TestCase):
    def test_default_is_chm_and_writes_chm_text(self):
        ns.configure("chm", "chm")
        wire = bridge.wire_text("m1", "codex:a", "claude:b", "hi")
        self.assertTrue(wire.startswith("[chm-bridge message=m1 "))
        self.assertIn("Receipt: chm ack m1 --json", wire)
        self.assertIn('Reply: chm reply m1 --json -- "your reply"', wire)
        self.assertEqual("[chm-bridge receipt ", ns.current().receipt_prefix)
        self.assertEqual("chm-bridge-", ns.current().registry_prefix)
        self.assertEqual("chm-", ns.current().endpoint_prefix)

    def test_cctrl_namespace_keeps_the_old_text_and_cli_hint(self):
        ns.configure("cctrl")
        wire = bridge.wire_text("m1", "codex:a", "claude:b", "hi")
        self.assertTrue(wire.startswith("[cctrl-bridge message=m1 "))
        self.assertIn("Receipt: cctrl bridge ack m1 --json", wire)
        self.assertEqual("cctrl-mailbox-fallback", ns.current().fallback_salt)

    def test_cli_template_is_configurable(self):
        ns.configure("chm", "uvx chm")
        self.assertIn("Receipt: uvx chm ack m1 --json", bridge.wire_text("m1", "codex:a", "claude:b", "hi"))
        row = {"actor": "codex:a", "pid": 1, "protocol": 1}
        with self.assertRaises(bridge.DaemonOutdated) as caught:
            bridge.check_daemon(row, "send")
        self.assertIn("`uvx chm stop`", str(caught.exception))

    def test_both_namespaces_parse_whichever_one_is_active(self):
        for active in ("chm", "cctrl"):
            ns.configure(active)
            for known in ("chm", "cctrl"):
                self.assertTrue(ns.is_receipt(f"[{known}-bridge receipt message=x status=received by=a control=true]"), (active, known))
                self.assertTrue(ns.is_registry_session(f"{known}-bridge-abc"))
                self.assertTrue(ns.is_endpoint_name(f"{known}-codex-abc"))
        self.assertFalse(ns.is_receipt("[other-bridge receipt x"))
        self.assertFalse(ns.is_receipt(None))
        self.assertFalse(ns.is_registry_session("session-1"))

    def test_a_receipt_of_either_namespace_cannot_be_sent_as_a_message(self):
        store = bridge.Store(Path(tempfile.mkdtemp(prefix="ns-")) / "ledger")
        self.addCleanup(lambda: __import__("shutil").rmtree(store.root.parent, ignore_errors=True))
        for known in ("chm", "cctrl"):
            with self.assertRaises(ValueError):
                bridge.route_to_mailbox(store, "codex:a", "claude:" + str(uuid.uuid4()), f"[{known}-bridge receipt message=x]")

    def test_namespace_name_is_validated(self):
        for bad in ("", "Has Space", "1abc", "x" * 17, "a-b"):
            with self.assertRaises(ValueError, msg=bad):
                ns.Namespace(bad)

    def test_a_bridge_endpoint_accepts_either_prefix_and_refuses_others(self):
        from cross_harness_messenger.transports.claude import ClaudeEndpoint
        for name, sid in (("chm-a", "chm-bridge-a"), ("cctrl-a", "cctrl-bridge-a"), ("chm-a", "cctrl-bridge-a")):
            ClaudeEndpoint(name, sid, lambda *_: None)
        for name, sid in (("other-a", "chm-bridge-a"), ("chm-a", "other-bridge-a")):
            with self.assertRaises(ValueError):
                ClaudeEndpoint(name, sid, lambda *_: None)

    def test_the_fallback_id_salt_follows_the_namespace(self):
        base = str(uuid.uuid4())
        ns.configure("chm")
        chm_id = bridge.fallback_id(base)
        ns.configure("cctrl")
        self.assertEqual(str(uuid.uuid5(uuid.UUID(base), "cctrl-mailbox-fallback")), bridge.fallback_id(base))
        self.assertNotEqual(chm_id, bridge.fallback_id(base))


class EnvCompatTests(UseNamespace, unittest.TestCase):
    def test_chm_names_win_and_cctrl_names_are_ignored_in_the_chm_namespace(self):
        ns.configure("chm")
        self.assertEqual("a", ns.env_get("CODEX_BIN", environ={"CHM_CODEX_BIN": "a", "CCTRL_CODEX_BIN": "b"}))
        self.assertIsNone(ns.env_get("CODEX_BIN", environ={"CCTRL_CODEX_BIN": "b"}))
        self.assertEqual("d", ns.env_get("CODEX_BIN", "d", environ={}))

    def test_cctrl_names_are_honoured_in_the_cctrl_namespace(self):
        ns.configure("cctrl")
        self.assertEqual("b", ns.env_get("CODEX_BIN", environ={"CCTRL_CODEX_BIN": "b"}))
        self.assertEqual("a", ns.env_get("CODEX_BIN", environ={"CHM_CODEX_BIN": "a", "CCTRL_CODEX_BIN": "b"}))

    def test_envelope_claims_name_the_variable_actually_read(self):
        ns.configure("chm")
        env = {"CHM_SESSION_NAME": "alpha", "CCTRL_HARNESS": "ignored"}
        snap = bridge.sender_envelope("codex:t", "environment-claimed", env=env)
        self.assertEqual({"value": "alpha", "basis": "claimed:CHM_SESSION_NAME"}, snap["display_name"])
        self.assertIsNone(snap["harness"]["value"])
        ns.configure("cctrl")
        snap = bridge.sender_envelope("codex:t", "environment-claimed", env={"CCTRL_HARNESS": "codex-cli"})
        self.assertEqual({"value": "codex-cli", "basis": "claimed:CCTRL_HARNESS"}, snap["harness"])

    def test_old_envelope_bases_stay_readable_in_existing_ledgers(self):
        self.assertIn("claimed:CCTRL_SESSION_NAME", bridge.ENVELOPE_BASES["display_name"])
        self.assertIn("claimed:CCTRL_HARNESS", bridge.ENVELOPE_BASES["harness"])
        self.assertIn("claimed:CHM_SESSION_NAME", bridge.ENVELOPE_BASES["display_name"])

    def test_caller_umask_is_trusted_only_at_077_and_reads_the_active_names(self):
        ns.configure("chm")
        self.assertEqual(0o022, app_server.caller_umask({"CHM_CALLER_UMASK": "0022"}, current=0o077))
        self.assertEqual(-1, app_server.caller_umask({"CHM_CALLER_UMASK": "0022"}, current=0o022))
        self.assertEqual(-1, app_server.caller_umask({"CCTRL_CALLER_UMASK": "0022"}, current=0o077))
        self.assertEqual(-1, app_server.caller_umask({"CHM_CALLER_UMASK": "22"}, current=0o077))
        ns.configure("cctrl")
        self.assertEqual(0o022, app_server.caller_umask({"CCTRL_CALLER_UMASK": "0022"}, current=0o077))


class StatePathTests(UseNamespace, unittest.TestCase):
    def test_default_root_is_under_xdg_state_chm(self):
        ns.configure("chm")
        self.assertEqual(Path("/x/state/chm"), ns.current().state_root({"XDG_STATE_HOME": "/x/state"}))
        self.assertEqual(Path.home() / ".local/state/chm", ns.current().state_root({}))

    def test_chm_state_dir_wins_and_the_old_dir_name_is_ignored_in_chm(self):
        ns.configure("chm")
        self.assertEqual(Path("/p"), ns.current().state_root({"CHM_STATE_DIR": "/p", "CCTRL_NATIVE_BRIDGE_DIR": "/q"}))
        self.assertEqual(Path.home() / ".local/state/chm", ns.current().state_root({"CCTRL_NATIVE_BRIDGE_DIR": "/q"}))

    def test_cctrl_namespace_keeps_its_old_root_and_variable(self):
        ns.configure("cctrl")
        self.assertEqual(Path.home() / ".local/state/cctrl/native-bridge", ns.current().state_root({}))
        self.assertEqual(Path("/q"), ns.current().state_root({"CCTRL_NATIVE_BRIDGE_DIR": "/q"}))


class FallbackLoadingTests(UseNamespace, unittest.TestCase):
    def test_no_spec_is_no_fallback_and_refuses_everything(self):
        for spec in (None, "", "none"):
            router = adapters.load_fallback(spec)
            self.assertIsInstance(router, adapters.NoFallback)
        with self.assertRaises(adapters.RouteRefused) as caught:
            router.resolve("abc")
        self.assertIn("no fallback router is configured", str(caught.exception))
        self.assertIsInstance(router, adapters.FallbackRouter)

    def test_module_class_spec_loads_a_router(self):
        self.assertIsInstance(adapters.load_fallback("fake_router:FakeRouter"), FakeRouter)

    def test_cctrl_alias_loads_the_mailbox_adapter(self):
        self.assertIsInstance(adapters.load_fallback("cctrl"), CctrlMailboxFallback)

    def test_bad_specs_fail_loudly(self):
        for spec in ("fake_router:Missing", "no_such_module_xyz:Thing", "unregistered-name"):
            with self.assertRaises(ValueError, msg=spec):
                adapters.load_fallback(spec)
        with self.assertRaises(ValueError):
            adapters.load_fallback("os:getcwd")  # callable, but not a router

    def test_configure_keeps_the_active_router_when_nothing_is_asked(self):
        marker = FakeRouter()
        adapters.set_fallback(marker)
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CHM_FALLBACK", None)
            self.assertIs(marker, adapters.configure_fallback(None))
        self.assertIs(marker, adapters.get_fallback())

    def test_env_selects_the_router_and_the_flag_overrides_it(self):
        with patch.dict(os.environ, {"CHM_FALLBACK": "fake_router:FakeRouter"}):
            self.assertIsInstance(adapters.configure_fallback(None), FakeRouter)
            self.assertIsInstance(adapters.configure_fallback("none"), adapters.NoFallback)

    def test_no_fallback_leaves_the_native_row_and_the_refusal(self):
        adapters.set_fallback(None)
        with self.assertRaises(adapters.RouteRefused):
            bridge.fallback_to_mailbox(bridge.Store(Path(tempfile.mkdtemp(prefix="nf-")) / "l"), "codex:a",
                                       "claude:" + str(uuid.uuid4()), "x", str(uuid.uuid4()), "no endpoint")


class CctrlAdapterTests(unittest.TestCase):
    """The optional adapter, against a stub command; no real cctrl is touched."""

    def stub(self, script):
        directory = tempfile.TemporaryDirectory(prefix="stub-")
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "cctrl"
        path.write_text("#!/bin/sh\n" + script)
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        return CctrlMailboxFallback(command=str(path))

    def test_resolve_returns_the_one_peer(self):
        adapter = self.stub('echo \'{"ok": true, "peer": "peer-1"}\'\n')
        self.assertEqual("peer-1", adapter.resolve("sid"))

    def test_resolve_refuses_on_failure_and_names_the_reason(self):
        adapter = self.stub('echo \'{"ok": false, "error": {"message": "two panes"}}\'; exit 1\n')
        with self.assertRaises(adapters.RouteRefused) as caught:
            adapter.resolve("sid")
        self.assertIn("two panes", str(caught.exception))

    def test_resolve_refuses_when_the_command_is_missing(self):
        with self.assertRaises(adapters.RouteRefused):
            CctrlMailboxFallback(command="/nonexistent/cctrl").resolve("sid")

    def test_send_passes_the_body_on_stdin_and_returns_the_id(self):
        adapter = self.stub('cat > "$0.body"; echo \'{"id": "mbx-1"}\'\n')
        self.assertEqual({"id": "mbx-1"}, adapter.send("peer-1", "hello body"))
        self.assertEqual("hello body", Path(adapter.command + ".body").read_text())

    def test_send_failure_is_a_refusal_and_a_missing_command_is_unknown_outcome(self):
        adapter = self.stub("echo '{}'; exit 3\n")
        with self.assertRaises(adapters.RouteRefused) as caught:
            adapter.send("peer-1", "x")
        self.assertNotIsInstance(caught.exception, adapters.UnknownOutcome)
        with self.assertRaises(adapters.UnknownOutcome) as caught:
            CctrlMailboxFallback(command="/nonexistent/cctrl").send("peer-1", "x")
        self.assertIn("cctrl peer outbox", str(caught.exception))

    def test_hints_name_the_cctrl_commands(self):
        adapter = CctrlMailboxFallback(command="x")
        self.assertIn("cctrl peer outbox", adapter.outbox_hint)
        self.assertIn("cctrl peer reply", adapter.reply_hint)
        self.assertIsInstance(adapter, adapters.FallbackRouter)


class EntryPointTests(unittest.TestCase):
    def run_cli(self, *args, extra=None):
        temp = tempfile.TemporaryDirectory(prefix="cli-")
        self.addCleanup(temp.cleanup)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("CHM_", "CCTRL_"))}
        env.update({"HOME": temp.name, "CLAUDE_CONFIG_DIR": str(Path(temp.name) / "claude"),
                    "CHM_STATE_DIR": str(Path(temp.name) / "state"),
                    "PYTHONPATH": str(ROOT / "src"), **(extra or {})})
        for key in ("CODEX_THREAD_ID", "CLAUDE_CODE_SESSION_ID", "CLAUDECODE", "TMUX", "TMUX_PANE"):
            env.pop(key, None)
        return subprocess.run([sys.executable, "-m", "cross_harness_messenger.cli", *args], env=env,
                              capture_output=True, text=True, timeout=30, cwd=temp.name)

    def test_pyproject_points_the_chm_script_at_cli_main(self):
        text = (ROOT / "pyproject.toml").read_text()
        self.assertIn('chm = "cross_harness_messenger.cli:main"', text)
        self.assertTrue(callable(cli.main))

    def test_list_runs_through_the_console_entry_with_global_options(self):
        proc = self.run_cli("--namespace", "chm", "--fallback", "none", "list", "--json")
        self.assertEqual(0, proc.returncode, proc.stdout + proc.stderr)
        self.assertEqual([], json.loads(proc.stdout)["endpoints"])

    def test_mcp_and_doctor_are_real_verbs_not_reserved(self):
        self.assertFalse(hasattr(cli, "RESERVED"))
        with tempfile.TemporaryDirectory() as home:
            env = {**os.environ, "HOME": home, "CHM_STATE_DIR": home + "/state", "PYTHONPATH": str(ROOT / "src"),
                   "CHM_CLAUDE_MANAGED_SETTINGS": home + "/none.json", "PATH": home + ":/usr/bin:/bin"}
            env.pop("CLAUDE_CONFIG_DIR", None)
            proc = subprocess.run([sys.executable, "-m", "cross_harness_messenger.cli", "doctor", "--json"],
                                  env=env, capture_output=True, text=True, timeout=30)
            self.assertIn("checks", json.loads(proc.stdout))
            proc = subprocess.run([sys.executable, "-m", "cross_harness_messenger.cli", "mcp"], input="",
                                  env=env, capture_output=True, text=True, timeout=30)
            self.assertEqual((0, ""), (proc.returncode, proc.stdout))

    def test_the_cli_sets_umask_077_before_doing_anything(self):
        code = "import os,sys;from cross_harness_messenger import cli;os.umask(0);cli.main(['doctor']);print(oct(os.umask(0o077)))"
        with tempfile.TemporaryDirectory() as home:
            env = {**os.environ, "HOME": home, "CHM_STATE_DIR": home + "/state", "PYTHONPATH": str(ROOT / "src"),
                   "CHM_CLAUDE_MANAGED_SETTINGS": home + "/none.json", "PATH": home + ":/usr/bin:/bin"}
            env.pop("CLAUDE_CONFIG_DIR", None)
            proc = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual("0o77", proc.stdout.strip().splitlines()[-1], proc.stdout + proc.stderr)

    def test_a_bad_fallback_or_namespace_is_a_json_error_not_a_traceback(self):
        for flags in (("--fallback", "no_such_module_xyz:Thing"), ("--namespace", "Bad Name")):
            proc = self.run_cli(*flags, "list", "--json")
            self.assertEqual(1, proc.returncode, proc.stdout + proc.stderr)
            self.assertNotIn("Traceback", proc.stderr)
            self.assertFalse(json.loads(proc.stdout)["ok"])

    def test_unknown_verb_is_a_usage_error(self):
        self.assertEqual(2, self.run_cli("frobnicate").returncode)


if __name__ == "__main__":
    unittest.main()
