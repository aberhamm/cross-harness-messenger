"""Optional adapter: the cctrl peer mailbox as a FallbackRouter.

Load it with `--fallback cctrl` or `CHM_FALLBACK=cctrl`. It shells out to the
`cctrl` command (CHM_CCTRL_BIN, else `cctrl` on PATH) with the caller's own
environment, so the mailbox sender is the caller. The body goes on stdin.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from typing import Any, Dict, List, Optional

from ..adapters import RouteRefused, UnknownOutcome


class CctrlMailboxFallback:
    outbox_hint = "cctrl peer outbox"
    reply_hint = "use cctrl peer reply ID / cctrl peer ack ID with the mailbox ID"
    _HINT = "The native bridge is the default path; this mailbox fallback needs a live Claude in a registered tmux peer pane."

    def __init__(self, command: Optional[str] = None, timeout: float = 60) -> None:
        self.command = command or os.environ.get("CHM_CCTRL_BIN") or shutil.which("cctrl") or "cctrl"
        self.timeout = timeout

    def _run(self, args: List[str], body: Optional[str] = None) -> "subprocess.CompletedProcess[str]":
        return subprocess.run([self.command, *args], input=body, capture_output=True, text=True, timeout=self.timeout)

    def resolve(self, recipient_session: str) -> str:
        try:
            proc = self._run(["peer", "by-session", "claude:" + recipient_session, "--json"])
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RouteRefused(f"cannot resolve a mailbox peer for claude:{recipient_session} ({exc.__class__.__name__}). {self._HINT}")
        try:
            value = json.loads(proc.stdout)
        except ValueError:
            value = None
        if proc.returncode != 0 or not isinstance(value, dict) or value.get("ok") is False or not value.get("peer"):
            reason = ((value or {}).get("error") or {}).get("message") if isinstance(value, dict) else None
            raise RouteRefused(f"no unambiguous mailbox peer backs claude:{recipient_session} ({reason or 'lookup failed'}). {self._HINT}")
        return value["peer"]

    def send(self, handle: str, body: str) -> Dict[str, Any]:
        try:
            proc = self._run(["peer", "send", handle, "--json", "--body-file", "-"], body)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise UnknownOutcome(f"mailbox send to {handle} did not complete ({exc.__class__.__name__}); it may or may not have been written. Check {self.outbox_hint} before retrying.")
        try:
            value = json.loads(proc.stdout)
        except ValueError:
            value = None
        if proc.returncode != 0 or not isinstance(value, dict) or not value.get("id"):
            reason = ((value or {}).get("error") or {}).get("message") if isinstance(value, dict) else None
            raise RouteRefused(f"mailbox send to {handle} failed ({reason or 'exit ' + str(proc.returncode)}); nothing was delivered. Retry.")
        return value
