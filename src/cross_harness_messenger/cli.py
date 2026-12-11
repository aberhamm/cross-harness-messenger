"""The `chm` console script.

Verbs: enable, list, send, reply, ack, status, inbox, policy, retire, stop, mcp, doctor, sessions, omp.
`chm mcp` serves the native tools; `chm doctor` checks setup; `chm sessions` discovers sessions;
`chm omp install` installs or updates the OMP extension.

Global options come before the verb: --namespace, --cli, --fallback, --codex-bin,
--root. The same settings read CHM_NAMESPACE, CHM_CLI, CHM_FALLBACK,
CHM_CODEX_BIN and CHM_STATE_DIR.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Dict, Optional, Sequence

from . import namespace as ns
from . import native_bridge

_TAKES_VALUE = {"--namespace", "--cli", "--fallback", "--codex-bin", "--root"}


def _find_verb(argv: Sequence[str]) -> Optional[int]:
    """Index of the first word that is a verb, skipping global options and their values."""
    items = list(argv)
    i = 0
    while i < len(items):
        word = items[i]
        if word in _TAKES_VALUE:
            i += 2
            continue
        if word.startswith("-"):
            i += 1
            continue
        return i
    return None


def _global_options(globals_: Sequence[str]) -> Dict[str, str]:
    """The global options (before the verb) as {"--namespace": value, ...}."""
    found: Dict[str, str] = {}
    for i, word in enumerate(globals_):
        if word in _TAKES_VALUE and i + 1 < len(globals_):
            found[word] = globals_[i + 1]
    return found


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    os.umask(0o077)
    index = _find_verb(args)
    verb = args[index] if index is not None else None
    if verb == "mcp":
        from . import mcp
        return mcp.main(args[:index])
    if verb == "doctor":
        from . import doctor
        opts = _global_options(args[:index])
        ns.configure(opts.get("--namespace"), opts.get("--cli"))
        if "--codex-bin" in opts:
            os.environ["CHM_CODEX_BIN"] = opts["--codex-bin"]
        root = Path(opts["--root"]) if "--root" in opts else None
        return doctor.main(args[index + 1:], root)
    if verb == "sessions":
        from . import sessions
        return sessions.main(args[index + 1:])
    if verb == "omp":
        from . import omp_extension
        return omp_extension.main(args[index + 1:])
    return native_bridge.main(args)


if __name__ == "__main__":
    raise SystemExit(main())
