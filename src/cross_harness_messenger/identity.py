"""Describe the caller's provider session without granting runtime ownership.

Only selected identity variables or an ancestor's Claude PID registry are read.
No transcript, credential, or ambient environment snapshot is persisted.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re

from ._platform import process_info


def session_value(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,159}", value):
        raise ValueError("provider session ID must be 1..160 letters, digits, dots, underscores or hyphens")
    return value


def environment_identity(env: dict[str, str]) -> dict | None:
    codex = env.get("CODEX_THREAD_ID") or env.get("CODEX_SESSION_ID")
    claude = env.get("CLAUDE_CODE_SESSION_ID")
    omp = env.get("CHM_OMP_SESSION_ID")
    if env.get("CODEX_THREAD_ID") and env.get("CODEX_SESSION_ID") and env["CODEX_THREAD_ID"] != env["CODEX_SESSION_ID"]:
        raise ValueError("CODEX_THREAD_ID and CODEX_SESSION_ID disagree")
    present = [("codex", codex), ("claude", claude), ("omp", omp)]
    present = [(provider, value) for provider, value in present if value]
    if len(present) > 1:
        raise ValueError("multiple provider session identities are present; remove stale inherited identity variables")
    if present:
        provider, value = present[0]
        return {"provider": provider, "session_id": session_value(value), "basis": "environment-claimed"}
    return None


def claude_ancestor_identity(directory: Path) -> dict | None:
    # Read only records for actual ancestors, never a cwd/title or latest-file
    # match. A PID registry is evidence of a session, not authenticated authority.
    pid = os.getppid()
    for _ in range(32):
        if pid <= 1:
            break
        process = process_info(pid)
        if process is None:
            break
        executable = process.image or process.name
        name = process.name.lower()
        if name in {"claude", "claude.exe"} or "/claude/versions/" in executable.replace("\\", "/"):
            path = directory / f"{pid}.json"
            if path.is_symlink():
                raise ValueError("Claude ancestor session registry is a symlink")
            try:
                if path.stat().st_size > 65536:
                    raise ValueError("Claude ancestor session registry is too large")
                with path.open(encoding="utf-8") as handle:
                    record = json.load(handle)
            except FileNotFoundError:
                return None
            if not isinstance(record, dict) or record.get("pid") != pid:
                raise ValueError("Claude ancestor session registry has a different PID")
            expected = record.get("procStart")
            if (process.start is None or not isinstance(expected, str) or not expected.strip()
                    or " ".join(process.start.split()) != " ".join(expected.split())):
                raise ValueError("Claude ancestor registry process-start identity is missing or stale")
            value = record.get("sessionId")
            if not isinstance(value, str):
                raise ValueError("Claude ancestor session registry has no sessionId")
            return {"provider": "claude", "session_id": session_value(value), "basis": "ancestor-registry"}
        if process.ppid is None:
            break
        pid = process.ppid
    return None
