#!/usr/bin/env python3
"""Crash-and-retry demo: a message is never delivered twice.

Everything runs in a private temp directory against a fake Codex App Server
(tests/fake_codex.py) and the daemon's own Claude-style socket. No real Claude
or Codex session, account, network or home directory is touched.

  1. Send a message to a Codex thread (with a fixed message id).
  2. The fake server queues it, then stalls before answering.
  3. Kill -9 the bridge daemon in the middle of the delivery.
  4. Start a fresh daemon and send again with the SAME id.
  5. Assert exactly one delivery, and print the ledger events.

Exit 0 on success, 1 if any assertion fails. Run: python3 demo/crash_retry.py
"""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MESSAGE_ID = "7d1f0c2e-5b7a-4c1e-9a53-2f6e8b9d4a10"
THREAD = "demo-thread"
BODY = "Please review the migration plan."
started = []  # pids this script started (the daemon, the fake proxy); only these are ever killed


def say(text=""):
    print(text, flush=True)


def step(number, text):
    say("")
    say(f"[{number}] {text}")


class Failure(Exception):
    pass


def check(condition, text):
    if not condition:
        raise Failure(text)
    say(f"    ok: {text}")


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def kill_hard(pid):
    if pid and alive(pid):
        os.kill(pid, signal.SIGKILL)
    for _ in range(100):
        if not alive(pid):
            return
        time.sleep(0.05)


def environment(work):
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
           "HOME": str(work / "home"), "TMPDIR": str(work),
           "XDG_STATE_HOME": str(work / "state"),
           "PYTHONPATH": str(ROOT / "src"), "PYTHONDONTWRITEBYTECODE": "1",
           "CLAUDE_CONFIG_DIR": str(work / "claude-config"),
           "CLAUDE_CODE_SESSION_ID": "demo-sender",
           "CHM_STATE_DIR": str(work / "chm-state"),
           "CHM_SOCKET_DIR": str(work / "socks"),
           "CHM_CODEX_BIN": str(ROOT / "tests" / "fake_codex.py"),
           "CHM_CODEX_APP_SERVER_SOCKET": str(work / "fake-app-server.sock"),
           "CHM_CODEX_APP_SERVER_TRANSPORT": "jsonl",
           "FAKE_CODEX_STATE": str(work / "fake-codex")}
    for name in ("home", "state", "claude-config", "socks", "chm-state", "fake-codex"):
        (work / name).mkdir(mode=0o700, exist_ok=True)
    return env


def chm(env, *args, wait=True):
    command = [sys.executable, "-m", "cross_harness_messenger.cli", *args]
    if not wait:
        return subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)
    done = subprocess.run(command, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    try:
        data = json.loads(done.stdout)
    except ValueError:
        raise Failure(f"chm {' '.join(args)} printed no JSON (exit {done.returncode}): {done.stdout} {done.stderr}")
    return done.returncode, data


def delivered(fake_state):
    path = fake_state / "queue.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines() if line] if path.exists() else []


def events(env):
    code, row = chm(env, "status", MESSAGE_ID)
    if code != 0:
        raise Failure("chm status failed: " + json.dumps(row))
    return row, [e["kind"] for e in row["events"]]


def wait_for(predicate, what, seconds=20):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        value = predicate()
        if value:
            return value
        time.sleep(0.1)
    raise Failure("timed out waiting for " + what)


def run(work):
    env = environment(work)
    fake_state = work / "fake-codex"
    pid_file = fake_state / "proxy.pid"

    step(1, "start the sender's bridge daemon")
    code, endpoint = chm(env, "enable")
    check(code == 0 and endpoint.get("pid"), "daemon is up (pid %s)" % endpoint.get("pid"))
    daemon_pid = endpoint["pid"]
    started.append(daemon_pid)

    step(2, f"send {MESSAGE_ID} to codex:{THREAD}; the fake App Server will queue it and then stall")
    (fake_state / "stall").write_text("1")
    sender = chm(env, "send", f"codex:{THREAD}", "--id", MESSAGE_ID, BODY, wait=False)
    wait_for(lambda: len(delivered(fake_state)) == 1, "the fake server to record the queue item")
    wait_for(pid_file.exists, "the fake proxy pid")
    proxy_pid = int(pid_file.read_text())
    started.append(proxy_pid)
    _, kinds = events(env)
    say("    ledger so far: " + " -> ".join(kinds))
    check(kinds[-1] == "submitting", "the ledger says 'submitting'; no receipt has come back")

    step(3, "kill -9 the daemon in the middle of the delivery (and the fake proxy it spawned)")
    kill_hard(daemon_pid)
    kill_hard(proxy_pid)
    check(not alive(daemon_pid), "daemon %d is dead" % daemon_pid)
    try:
        sender.communicate(timeout=30)
    except subprocess.TimeoutExpired:
        sender.kill()
        sender.communicate()
        raise Failure("the first send never returned after the daemon died")
    check(sender.returncode != 0, "the first send failed, so the client does not know the outcome")
    (fake_state / "stall").unlink()

    step(4, "restart the daemon and retry with the same id")
    code, again = chm(env, "send", f"codex:{THREAD}", "--id", MESSAGE_ID, BODY)
    code2, endpoint2 = chm(env, "enable")
    new_pid = endpoint2["pid"]
    started.append(new_pid)
    check(new_pid != daemon_pid, "a new daemon is running (pid %d)" % new_pid)
    check(code == 0 and again.get("id") == MESSAGE_ID, "the retry returns the existing record for that id")
    check(len(delivered(fake_state)) == 1, "the retry did not deliver anything new")

    step(5, "reconcile against the provider (read-only lookup by message id)")
    code, final = chm(env, "status", MESSAGE_ID, "--reconcile")
    reconciliation = final.get("reconciliation") or {}
    say("    reconciliation: " + json.dumps(reconciliation, sort_keys=True))
    check(reconciliation.get("queued_submission_id"), "Codex reports exactly one queue item for this id")

    step(6, "the ledger")
    row, kinds = events(env)
    for number, event in enumerate(row["events"], 1):
        say(f"    {number}. {event['kind']}")
    check("persisted" in kinds and "submitting" in kinds, "the ledger recorded the attempt before the crash")
    check(kinds.count("submitting") == 1, "there is exactly one submitting event (never resent blind)")
    items = delivered(fake_state)
    check(len(items) == 1 and items[0]["clientUserMessageId"] == MESSAGE_ID,
          "the fake App Server holds exactly 1 queued item for the id")

    say("")
    say("PASS: crash, restart, retry: 1 delivery, 0 duplicates.")


def main():
    if sys.platform == "win32":
        say("SKIP: the demo needs the POSIX bridge (Unix sockets); it does not run on Windows.")
        return 0
    work = Path(tempfile.mkdtemp(prefix="chm-demo-", dir="/tmp"))
    try:
        run(work)
        return 0
    except Failure as failure:
        say("")
        say("FAIL: " + str(failure))
        return 1
    finally:
        for pid in reversed(started):
            kill_hard(pid)
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
