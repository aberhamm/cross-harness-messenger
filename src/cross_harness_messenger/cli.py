"""The `chm` console script.

Verbs: enable, list, send, reply, ack, status, inbox, policy, retire, stop.
`mcp` and `doctor` are reserved and report that they are not in this build yet.

Global options come before the verb: --namespace, --cli, --fallback, --codex-bin,
--root. The same settings read CHM_NAMESPACE, CHM_CLI, CHM_FALLBACK,
CHM_CODEX_BIN and CHM_STATE_DIR.
"""
from __future__ import annotations

import json
import os
import sys
from typing import Optional, Sequence

from . import native_bridge

RESERVED = ("mcp", "doctor")


def _skip_globals(argv: Sequence[str]) -> Optional[str]:
    """The first word that is a verb, skipping global options and their values."""
    takes_value = {"--namespace", "--cli", "--fallback", "--codex-bin", "--root"}
    items = list(argv)
    i = 0
    while i < len(items):
        word = items[i]
        if word in takes_value:
            i += 2
            continue
        if word.startswith("-"):
            i += 1
            continue
        return word
    return None


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    os.umask(0o077)
    verb = _skip_globals(args)
    if verb in RESERVED:
        print(json.dumps({"ok": False, "error": {"code": "not-available",
                                                   "message": f"chm {verb} is not available in this build yet"}}))
        return 2
    return native_bridge.main(args)


if __name__ == "__main__":
    raise SystemExit(main())
