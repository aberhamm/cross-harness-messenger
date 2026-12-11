"""`chm mcp`: a dependency-free stdio MCP server for the seven native bridge tools.

It speaks newline-delimited JSON-RPC on stdin/stdout and calls the bridge CLI
entry point in this process, so there is no second executable to find. The
session identity always comes from the environment of the process that started
the server (the actual Claude or Codex session); tool arguments cannot carry one.
"""
from __future__ import annotations

import contextlib
import io
import json
import sys
from typing import Any, Callable, Dict, List, Optional, Sequence

from . import native_bridge
from . import __version__ as SERVER_VERSION

SERVER_NAME = "chm"
PROTOCOL_VERSION = "2024-11-05"

_VIEWS = ["actionable", "stranded", "history"]

_SEND_TEXT = (
    "Send through the native cross-provider bridge, recording correlation before submission. "
    "Never replay accepted, held, queued or ambiguous sends through a fallback router. "
    "Use id for idempotent client retry. "
    "From a Codex session to claude:SESSION_ID the default is the NATIVE bridge: the message goes "
    "straight into the Claude's chat like a native message (the result says routed=native, and "
    "held_for_approval when the recipient's approval check holds it). "
    "A fallback router, if one is configured, is used only when native delivery is impossible before "
    "anything is sent (the Claude has no live bridge endpoint, or this session's bridge is unavailable): "
    "the result then says fallback.used=true and fallback.native_reason. "
    "A native send that was accepted, queued, held, timed out or is ambiguous is never resent through "
    "the fallback: reconcile it with native_status and reconcile=true. "
    "If neither path works the failed native result comes back with fallback.refused. "
    "urgent is accepted and is now a no-op in every direction. "
    "Set steer=true ONLY to correct or stop work already in flight on a Codex APP thread (never for "
    "status, an ack or a report): the message is added to the recipient's running turn instead of "
    "queueing behind it. It needs the recipient's own opt-in (it ran the policy command with steer "
    "allow, default off); if the recipient has not opted in, is idle, or cannot be steered, the message "
    "is queued instead and the result's steer_report says which and why. tmux and CLI Codex targets "
    "always queue. steer is refused for claude:* targets and together with urgent. The result says "
    "steered, queued (with the reason), lost or unknown; a lost steer is never requeued, so resend it "
    "yourself if it still matters."
)

_REPLY_TEXT = (
    "Send a correlated native reply to an incoming bridge message. Only the actual recipient session "
    "may reply; successful submission also acknowledges handling and retires the original's "
    "still-pending native Codex queue item (result.original.native_retirement.outcome: retired, absent, "
    "already_consumed, race, identity_mismatch, unknown, unsupported for Claude). Receipts cannot be "
    "replied to. steer=true adds the reply to the original sender's running Codex app-thread turn "
    "instead of queueing it (same rules as native_send steer: recipient opt-in required, queued with a "
    "reason otherwise, never to a Claude, tmux and CLI Codex always queue); a steered reply still "
    "acknowledges the original."
)

_INBOX_TEXT = (
    "Read this actual session's native bridge ledger with cursor paging. Default view actionable lists "
    "ONLY messages native delivery did not accept (status failed): anything queued, submitted, held or "
    "released is owned by native delivery and is never listed as actionable, so it is not exposed twice. "
    "view stranded lists unhandled held, refused, ambiguous or never-dispatched items (inspection only, "
    "not authorized work); view history lists everything this session sent or received, receipts "
    "included. Fallback-router messages have their own receive/ACK lifecycle."
)

_TOOL_SPECS = [
    ("enable", "Enable this actual Claude/Codex session's persistent native bridge endpoint. "
               "Never borrow another session ID.", {}, []),
    ("list", "Discover local native Claude sessions and bridge endpoints. "
             "Address targets as claude:SESSION_ID, codex:THREAD_ID or omp:SESSION_ID.", {}, []),
    ("send", _SEND_TEXT,
     {"to": {"type": "string"}, "body": {"type": "string"}, "id": {"type": "string"},
      "name": {"type": "string"}, "harness": {"type": "string"},
      "urgent": {"type": "boolean"}, "steer": {"type": "boolean"}}, ["to", "body"]),
    ("reply", _REPLY_TEXT,
     {"id": {"type": "string"}, "body": {"type": "string"}, "reply_id": {"type": "string"},
      "name": {"type": "string"}, "harness": {"type": "string"}, "steer": {"type": "boolean"}},
     ["id", "body"]),
    ("ack", "Explicitly acknowledge handling a native bridge message, retire its still-pending native "
            "Codex queue item (native_retirement.outcome) and submit a receipt to its sender. Transport "
            "submission alone is not handling. A receipt is a control fact: never ACK or reply to one.",
     {"id": {"type": "string"}}, ["id"]),
    ("status", "Inspect a bridge message's durable transport, policy, handling and reply receipts. "
               "reconcile performs a read-only Codex queue lookup; absence never authorizes resend.",
     {"id": {"type": "string"}, "reconcile": {"type": "boolean"}}, ["id"]),
    ("inbox", _INBOX_TEXT,
     {"after": {"type": "integer", "minimum": 0},
      "limit": {"type": "integer", "minimum": 1, "maximum": 100},
      "view": {"type": "string", "enum": _VIEWS}}, []),
]

NATIVE_TOOLS: List[Dict[str, Any]] = [
    {"name": "native_" + name, "description": description,
     "inputSchema": {"type": "object", "properties": properties,
                     "required": required, "additionalProperties": False}}
    for name, description, properties, required in _TOOL_SPECS
]
TOOLS = NATIVE_TOOLS


class McpError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def require_object(value: Any) -> Dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise McpError("validation", "Tool arguments must be an object")
    if "as" in value or "from" in value:
        raise McpError("validation", "Identity is fixed at server startup; tool arguments cannot include as/from")
    return value


def require_string(args: Dict[str, Any], key: str) -> str:
    value = args.get(key)
    if not isinstance(value, str) or value == "":
        raise McpError("validation", f"{key} must be a non-empty string")
    return value


def require_bool(args: Dict[str, Any], key: str, default: bool) -> bool:
    if key not in args:
        return default
    if not isinstance(args[key], bool):
        raise McpError("validation", f"{key} must be a boolean")
    return args[key]


def ensure_no_extra(args: Dict[str, Any], allowed: Sequence[str]) -> None:
    extra = sorted(set(args) - set(allowed))
    if extra:
        raise McpError("validation", f"Unexpected argument: {extra[0]}")


def _parse_json(text: str) -> Any:
    try:
        return json.loads(text) if text.strip() else None
    except json.JSONDecodeError:
        return None


def run_in_process(argv: List[str]) -> Any:
    """Run one bridge command in this process and return its parsed JSON result."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = native_bridge.main(argv)
        except SystemExit as exc:  # argparse rejects a bad command line
            code = exc.code if isinstance(exc.code, int) else 2
    parsed = _parse_json(out.getvalue())
    if isinstance(parsed, dict) and parsed.get("ok") is False:
        error = parsed.get("error") or {}
        raise McpError(str(error.get("code") or "bridge-error"),
                       str(error.get("message") or err.getvalue().strip() or "bridge command failed"))
    if code != 0 and not isinstance(parsed, dict):
        raise McpError("bridge-error", err.getvalue().strip() or out.getvalue().strip() or f"bridge exited {code}")
    if parsed is None:
        raise McpError("invalid-response", "the bridge returned non-JSON output")
    return parsed


class Server:
    """The seven native tools. `runner` takes the bridge argv; tests replace it."""

    def __init__(self, global_args: Sequence[str] = (),
                 runner: Optional[Callable[[List[str]], Any]] = None) -> None:
        self.global_args = list(global_args)
        self.runner = runner or run_in_process

    def command_for(self, name: str, arguments: Any) -> List[str]:
        args = require_object(arguments)
        contract = next((t for t in NATIVE_TOOLS if t["name"] == name), None)
        if contract is None:
            raise McpError("unknown-tool", f"Unknown tool: {name}")
        ensure_no_extra(args, list(contract["inputSchema"]["properties"]))
        for key in contract["inputSchema"]["required"]:
            require_string(args, key)
        action = name[len("native_"):]
        command = [action]
        if action in ("send", "reply", "ack", "status"):
            command.append(require_string(args, "to" if action == "send" else "id"))
        command.append("--json")
        if action == "status" and require_bool(args, "reconcile", False):
            command.append("--reconcile")
        if action == "inbox":
            if "view" in args:
                if args["view"] not in _VIEWS:
                    raise McpError("validation", "invalid view")
                command.extend(["--view", args["view"]])
            for key, minimum, maximum in (("after", 0, None), ("limit", 1, 100)):
                if key in args:
                    value = args[key]
                    if type(value) is not int or value < minimum or (maximum is not None and value > maximum):
                        raise McpError("validation", f"invalid {key}")
                    command.extend(["--" + key, str(value)])
        if action in ("send", "reply"):
            retry_key = "id" if action == "send" else "reply_id"
            if args.get(retry_key) is not None:
                command.extend(["--id", require_string(args, retry_key)])
            for key in ("name", "harness"):
                if key in args:
                    command.extend(["--" + key, require_string(args, key)])
            if action == "send" and require_bool(args, "urgent", False):
                command.append("--urgent")
            if require_bool(args, "steer", False):
                command.append("--steer")
            command.extend(["--", require_string(args, "body")])
        return self.global_args + command

    def call_tool(self, name: str, arguments: Any) -> Dict[str, Any]:
        return {"ok": True, "data": self.runner(self.command_for(name, arguments))}


def _tool_result(payload: Dict[str, Any], is_error: bool = False) -> Dict[str, Any]:
    return {"content": [{"type": "text", "text": json.dumps(payload, separators=(",", ":"))}],
            "structuredContent": payload, "isError": is_error}


def _response(message_id: Any, result: Any) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": message_id, "result": result}


def _error_response(message_id: Any, code: int, message: str, data: Any = None) -> Dict[str, Any]:
    error: Dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": message_id, "error": error}


def handle_rpc(server: Server, msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    method = msg.get("method")
    message_id = msg.get("id")
    params = msg.get("params") or {}
    if method == "initialize":
        return _response(message_id, {"protocolVersion": PROTOCOL_VERSION,
                                      "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                                      "capabilities": {"tools": {}}})
    if method == "notifications/initialized" or (message_id is None and str(method).startswith("notifications/")):
        return None
    if method == "tools/list":
        return _response(message_id, {"tools": TOOLS})
    if method == "tools/call":
        if not isinstance(params, dict):
            return _error_response(message_id, -32602, "Invalid params")
        name = params.get("name")
        if not isinstance(name, str):
            return _error_response(message_id, -32602, "Tool name is required")
        try:
            return _response(message_id, _tool_result(server.call_tool(name, params.get("arguments") or {})))
        except McpError as exc:
            payload = {"ok": False, "error": {"code": exc.code, "message": exc.message}}
            return _response(message_id, _tool_result(payload, is_error=True))
    return _error_response(message_id, -32601, f"Method not found: {method}")


def _emit(value: Any) -> None:
    sys.stdout.write(json.dumps(value, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def serve(server: Server, stdin=None, emit: Callable[[Any], None] = _emit) -> int:
    for line in (stdin if stdin is not None else sys.stdin):
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            emit(_error_response(None, -32700, "Parse error", str(exc)))
            continue
        if not isinstance(msg, dict):
            emit(_error_response(None, -32600, "Invalid request"))
            continue
        result = handle_rpc(server, msg)
        if result is not None:
            emit(result)
    return 0


def main(global_args: Sequence[str] = ()) -> int:
    """Entry point for `chm mcp`. Global bridge options (before the verb) are forwarded."""
    return serve(Server(global_args))
