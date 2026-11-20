#!/usr/bin/env python3
"""A fake `codex` executable: just enough App Server for the native queue.

Used by the crash-and-retry demo and its test. It answers `--version` and
`app-server proxy` (newline-delimited JSON on stdin/stdout, the "jsonl"
transport). State lives in the directory named by FAKE_CODEX_STATE, so it
survives the proxy process being killed:

  queue.jsonl   one line per accepted thread/queue/add (the delivery counter)
  proxy.pid     pid of the newest proxy process
  stall         if this file exists, thread/queue/add records the item and
                then never answers (the receipt is lost; the item is queued)

It never opens a socket or reads any Codex or Claude state.
"""
import json
import os
import sys
import time
from pathlib import Path

VERSION = "0.167.0"


def main(argv):
    if argv[:1] == ["--version"]:
        print("codex-cli " + VERSION)
        return 0
    if argv[:2] != ["app-server", "proxy"]:
        print("fake codex: unsupported arguments", file=sys.stderr)
        return 2
    state = Path(os.environ["FAKE_CODEX_STATE"])
    (state / "proxy.pid").write_text(str(os.getpid()))
    queue_file = state / "queue.jsonl"
    for line in sys.stdin:
        message = json.loads(line)
        method = message.get("method")
        if method == "initialized":
            continue
        if method == "initialize":
            result = {"userAgent": "codex/" + VERSION, "codexHome": "/fake-codex-home",
                      "platformFamily": "unix", "platformOs": "macos"}
        elif method == "thread/queue/add":
            params = message["params"]
            item = {"id": "queued-" + params["clientUserMessageId"],
                    "clientUserMessageId": params["clientUserMessageId"],
                    "threadId": params["threadId"], "input": params["input"]}
            with queue_file.open("a") as handle:
                handle.write(json.dumps(item) + "\n")
            if (state / "stall").exists():
                time.sleep(3600)
            result = {"queuedSubmission": item}
        elif method == "thread/queue/list":
            items = []
            if queue_file.exists():
                items = [json.loads(x) for x in queue_file.read_text().splitlines() if x]
            thread = message["params"].get("threadId")
            result = {"data": [i for i in items if i["threadId"] == thread], "nextCursor": None}
        else:
            print(json.dumps({"id": message["id"], "error": {"code": -32601, "message": "unsupported: " + str(method)}}),
                  flush=True)
            continue
        print(json.dumps({"id": message["id"], "result": result}), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
