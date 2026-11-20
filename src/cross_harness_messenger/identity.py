"""Describe the caller's provider session without granting runtime ownership.

Only selected identity variables or an ancestor's Claude PID registry are read.
No transcript, credential, or ambient environment snapshot is persisted.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess


def session_value(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,159}", value):
        raise ValueError("provider session ID must be 1..160 letters, digits, dots, underscores or hyphens")
    return value


def environment_identity(env: dict[str, str]) -> dict | None:
    codex = env.get("CODEX_THREAD_ID") or env.get("CODEX_SESSION_ID")
    claude = env.get("CLAUDE_CODE_SESSION_ID")
    if env.get("CODEX_THREAD_ID") and env.get("CODEX_SESSION_ID") and env["CODEX_THREAD_ID"] != env["CODEX_SESSION_ID"]:
        raise ValueError("CODEX_THREAD_ID and CODEX_SESSION_ID disagree")
    if codex and claude:
        raise ValueError("both Claude and Codex session identities are present; remove stale inherited identity variables")
    if codex or claude:
        return {"provider": "codex" if codex else "claude", "session_id": session_value(codex or claude),
                "basis": "environment-claimed"}
    return None


def claude_ancestor_identity(directory: Path) -> dict | None:
    # Read only records for actual ancestors, never a cwd/title or latest-file
    # match. A PID registry is evidence of a session, not authenticated authority.
    pid = os.getppid()
    for _ in range(32):
        if pid <= 1:
            break
        row = subprocess.run(["ps", "-p", str(pid), "-o", "ppid=", "-o", "comm="],
                             capture_output=True, text=True, timeout=1)
        fields = row.stdout.strip().split(None, 1)
        if row.returncode or len(fields) != 2 or not fields[0].isdigit():
            break
        executable = fields[1]
        name = Path(executable).name
        if name in {"claude", "claude.exe"} or "/claude/versions/" in executable:
            path = directory / f"{pid}.json"
            if path.is_symlink():
                raise ValueError("Claude ancestor session registry is a symlink")
            try:
                if path.stat().st_size > 65536:
                    raise ValueError("Claude ancestor session registry is too large")
                with path.open() as handle:
                    record = json.load(handle)
            except FileNotFoundError:
                return None
            if not isinstance(record, dict) or record.get("pid") != pid:
                raise ValueError("Claude ancestor session registry has a different PID")
            started = subprocess.run(["ps", "-p", str(pid), "-o", "lstart="],
                                     env={**os.environ, "LC_ALL": "C", "TZ": "UTC"},
                                     capture_output=True, text=True, timeout=1)
            expected = record.get("procStart")
            if started.returncode or not isinstance(expected, str) or not expected.strip() or " ".join(started.stdout.split()) != " ".join(expected.split()):
                raise ValueError("Claude ancestor registry process-start identity is missing or stale")
            value = record.get("sessionId")
            if not isinstance(value, str):
                raise ValueError("Claude ancestor session registry has no sessionId")
            return {"provider": "claude", "session_id": session_value(value), "basis": "ancestor-registry"}
        pid = int(fields[0])
    return None
