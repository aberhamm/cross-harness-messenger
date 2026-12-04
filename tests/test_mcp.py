"""The stdio MCP server: tool contract, argument mapping and a JSON-RPC round trip."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from cross_harness_messenger.mcp import McpError, NATIVE_TOOLS, Server

EXPECTED = ["native_ack", "native_enable", "native_inbox", "native_list", "native_reply", "native_send",
            "native_status"]

if sys.platform == "win32":
    raise unittest.SkipTest("POSIX-only: needs sh stubs, Unix sockets, file modes or umask (see README, Windows)")


def tool(name):
    return next(t for t in NATIVE_TOOLS if t["name"] == name)


class ToolContractTests(unittest.TestCase):
    def test_exactly_the_seven_native_tools(self):
        self.assertEqual(EXPECTED, sorted(t["name"] for t in NATIVE_TOOLS))
        for item in NATIVE_TOOLS:
            self.assertFalse(item["inputSchema"]["additionalProperties"])
            self.assertTrue(item["description"])

    def test_send_is_native_first_urgent_is_a_no_op_and_reply_has_no_urgent(self):
        send = tool("native_send")
        self.assertIn("urgent", send["inputSchema"]["properties"])
        self.assertIn("default is the native bridge", send["description"].lower())
        self.assertIn("no-op", send["description"].lower())
        self.assertNotIn("urgent", tool("native_reply")["inputSchema"]["properties"])

    def test_steer_flag_is_in_both_schemas_and_descriptions(self):
        for name in ("native_send", "native_reply"):
            item = tool(name)
            self.assertEqual({"type": "boolean"}, item["inputSchema"]["properties"]["steer"])
            self.assertNotIn("steer", item["inputSchema"]["required"])
            self.assertIn("steer", item["description"].lower())
            self.assertIn("queue", item["description"].lower())

    def test_descriptions_do_not_name_cctrl_or_a_mailbox_as_built_in(self):
        for item in NATIVE_TOOLS:
            self.assertNotIn("cctrl", item["description"].lower())


class ArgumentMappingTests(unittest.TestCase):
    def setUp(self):
        self.seen = []
        self.server = Server(["--namespace", "chm"], runner=lambda argv: self.seen.append(argv) or {"fake": True})

    def call(self, name, args):
        return self.server.call_tool(name, args)

    def test_globals_come_first_and_the_body_follows_a_double_dash(self):
        self.call("native_send", {"to": "codex:t", "body": "-leading dash", "id": "abc", "name": "n", "harness": "h"})
        argv = self.seen[0]
        self.assertEqual(["--namespace", "chm", "send", "codex:t", "--json"], argv[:5])
        self.assertEqual(["--", "-leading dash"], argv[-2:])
        self.assertEqual("abc", argv[argv.index("--id") + 1])
        self.assertEqual("n", argv[argv.index("--name") + 1])

    def test_steer_maps_to_the_cli_flag_and_rejects_non_booleans(self):
        self.call("native_send", {"to": "codex:t", "body": "b", "steer": True})
        self.call("native_reply", {"id": "m", "body": "b", "steer": True})
        self.call("native_send", {"to": "codex:t", "body": "b"})
        self.call("native_send", {"to": "codex:t", "body": "b", "steer": False})
        for argv in self.seen[:2]:
            self.assertIn("--steer", argv[:argv.index("--")])
        for argv in self.seen[2:]:
            self.assertNotIn("--steer", argv)
        with self.assertRaises(McpError):
            self.call("native_send", {"to": "codex:t", "body": "b", "steer": "yes"})
        with self.assertRaises(McpError):
            self.call("native_reply", {"id": "m", "body": "b", "steer": 1})

    def test_urgent_must_be_a_boolean_and_true_maps_to_the_flag(self):
        with self.assertRaises(McpError):
            self.call("native_send", {"to": "codex:t", "body": "b", "urgent": "yes"})
        self.call("native_send", {"to": "codex:t", "body": "b", "urgent": True})
        self.assertIn("--urgent", self.seen[0])

    def test_reply_uses_reply_id_for_the_retry_id(self):
        self.call("native_reply", {"id": "orig", "body": "b", "reply_id": "retry"})
        argv = self.seen[0]
        self.assertEqual("orig", argv[argv.index("reply") + 1])
        self.assertEqual("retry", argv[argv.index("--id") + 1])

    def test_status_reconcile_and_inbox_limits(self):
        self.call("native_status", {"id": "m", "reconcile": True})
        self.assertIn("--reconcile", self.seen[-1])
        self.call("native_inbox", {"view": "history", "after": 3, "limit": 100})
        self.assertEqual(["--view", "history", "--after", "3", "--limit", "100"], self.seen[-1][-6:])
        for bad in ({"view": "all"}, {"limit": 0}, {"limit": 101}, {"after": -1}, {"limit": True}, {"limit": "5"}):
            with self.subTest(bad=bad), self.assertRaises(McpError):
                self.call("native_inbox", bad)

    def test_unknown_tool_unknown_argument_and_identity_claims_are_rejected(self):
        with self.assertRaises(McpError) as caught:
            self.call("send_message", {})
        self.assertEqual("unknown-tool", caught.exception.code)
        for args in ({"to": "codex:t", "body": "b", "bogus": 1},
                     {"to": "codex:t", "body": "b", "from": "claude:other"},
                     {"to": "codex:t", "body": "b", "as": "claude:other"},
                     {"to": "", "body": "b"}, {"body": "b"}):
            with self.subTest(args=args), self.assertRaises(McpError):
                self.call("native_send", args)
        self.assertEqual([], self.seen)


class RoundTripTests(unittest.TestCase):
    """A real `chm mcp` process on a temp state dir. No daemon is started and nothing is sent."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.thread = str(uuid.uuid4())
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("CHM_", "CCTRL_", "CODEX_", "CLAUDE")) and k not in ("TMUX", "TMUX_PANE")}
        self.env.update({"HOME": str(root / "home"), "CHM_STATE_DIR": str(root / "state"),
                         "CODEX_THREAD_ID": self.thread, "PYTHONPATH": str(ROOT / "src")})

    def tearDown(self):
        self.temp.cleanup()

    def converse(self, *requests, raw=None):
        lines = [json.dumps(r) for r in requests] + list(raw or [])
        proc = subprocess.run([sys.executable, "-m", "cross_harness_messenger.cli", "mcp"],
                              input="\n".join(lines) + "\n", env=self.env, capture_output=True, text=True,
                              timeout=60, cwd=str(ROOT))
        self.assertEqual(0, proc.returncode, proc.stderr)
        out = [json.loads(line) for line in proc.stdout.splitlines()]
        return out

    def test_handshake_list_and_calls(self):
        out = self.converse(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
             "params": {"name": "native_inbox", "arguments": {"view": "history"}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
             "params": {"name": "native_status", "arguments": {"id": str(uuid.uuid4())}}},
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call",
             "params": {"name": "native_send", "arguments": {"to": "codex:t", "body": "b", "from": "claude:x"}}},
            {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "nope", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 7, "method": "bogus/method"},
            raw=["not json", "[1]"])
        by_id = {m.get("id"): m for m in out}
        self.assertEqual(9, len(out))  # seven requests answered, the notification not, the two bad lines once each
        self.assertEqual("chm", by_id[1]["result"]["serverInfo"]["name"])
        self.assertEqual(EXPECTED, sorted(t["name"] for t in by_id[2]["result"]["tools"]))
        inbox = by_id[3]["result"]
        self.assertFalse(inbox["isError"])
        self.assertTrue(inbox["structuredContent"]["ok"])
        self.assertEqual(inbox["structuredContent"], json.loads(inbox["content"][0]["text"]))
        self.assertIn("codex:" + self.thread, json.dumps(inbox["structuredContent"]))
        missing = by_id[4]["result"]
        self.assertTrue(missing["isError"])
        self.assertFalse(missing["structuredContent"]["ok"])
        self.assertIn("message", missing["structuredContent"]["error"])
        self.assertTrue(by_id[5]["result"]["isError"])
        self.assertIn("as/from", by_id[5]["result"]["structuredContent"]["error"]["message"])
        self.assertEqual("unknown-tool", by_id[6]["result"]["structuredContent"]["error"]["code"])
        self.assertEqual(-32601, by_id[7]["error"]["code"])
        self.assertEqual([-32700, -32600], [m["error"]["code"] for m in out if m.get("id") is None])

    def test_without_a_session_identity_the_tool_reports_an_error_not_a_crash(self):
        del self.env["CODEX_THREAD_ID"]
        out = self.converse({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                             "params": {"name": "native_inbox", "arguments": {}}})
        self.assertTrue(out[0]["result"]["isError"])
        self.assertIn("session", out[0]["result"]["structuredContent"]["error"]["message"])


if __name__ == "__main__":
    unittest.main()
