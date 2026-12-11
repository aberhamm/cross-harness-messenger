"""`chm omp install`: copy the packaged OMP extension into OMP's extension directory.

OMP loads `<CHM_OMP_DIR or ~/.omp>/agent/extensions/chm.ts` once per session
start, so a session keeps the copy it loaded until it restarts. Running the
command again changes nothing when the installed copy is current; `--check`
reports without writing.

Builds are identified by the first 16 hex characters of the sha256 of the file
with CRLF normalized to LF. The extension computes the same value from its own
source and writes it into each session record as `extension_build`.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import tempfile
from importlib import resources
from pathlib import Path
from typing import Any, Dict, Optional, Sequence

_RELATIVE = ("extensions", "omp", "chm.ts")
_CHANGED = "Restart running OMP sessions to load it."


def packaged_path() -> Optional[Path]:
    """The extension shipped with this package: in the wheel, or in a source checkout."""
    try:
        candidate = resources.files("cross_harness_messenger") / "extensions" / "omp" / "chm.ts"
        if candidate.is_file():
            return Path(str(candidate))
    except (ModuleNotFoundError, OSError, TypeError):
        pass
    # Editable installs and source checkouts: force-include only applies to built wheels.
    checkout = Path(__file__).resolve().parents[2].joinpath(*_RELATIVE)
    return checkout if checkout.is_file() else None


def omp_dir() -> Path:
    return Path(os.environ.get("CHM_OMP_DIR") or Path.home() / ".omp")


def installed_path() -> Path:
    return omp_dir() / "agent" / "extensions" / "chm.ts"


def build_id(path: Path) -> str:
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()[:16]


def _write_atomic(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
        os.replace(temporary, target)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def install(check: bool = False) -> Dict[str, Any]:
    """Install or compare the extension. Status: installed, updated, unchanged, missing, outdated or unavailable."""
    target = installed_path()
    source = packaged_path()
    if source is None:
        return {"status": "unavailable", "path": str(target)}
    build = build_id(source)
    result: Dict[str, Any] = {"path": str(target), "packaged": str(source), "build": build}
    previous = build_id(target) if target.is_file() else None
    if previous is not None:
        result["previous_build"] = previous
    if previous == build:
        result["status"] = "unchanged"
    elif check:
        result["status"] = "missing" if previous is None else "outdated"
    else:
        _write_atomic(target, source.read_bytes())
        result["status"] = "installed" if previous is None else "updated"
    return result


def _render(result: Dict[str, Any]) -> str:
    status, path = result["status"], result["path"]
    if status == "unavailable":
        return "no packaged OMP extension found; reinstall cross-harness-messenger"
    if status == "installed":
        return f"installed {path} (build {result['build']}). {_CHANGED}"
    if status == "updated":
        return f"updated {path} (build {result['previous_build']} -> {result['build']}). {_CHANGED}"
    if status == "missing":
        return f"missing {path}; run `chm omp install`"
    if status == "outdated":
        return f"outdated {path} (build {result['previous_build']}, packaged {result['build']}); run `chm omp install`"
    return f"unchanged {path} (build {result['build']})"


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(prog="chm omp", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True, metavar="{install}")
    command = sub.add_parser("install", help="install or update the OMP extension (honours CHM_OMP_DIR)")
    command.add_argument("--check", action="store_true", help="report only; exit 1 when missing or out of date")
    command.add_argument("--json", action="store_true", help="print the result as JSON")
    args = parser.parse_args(list(argv))
    try:
        result = install(check=args.check)
    except OSError as exc:
        result = {"status": "error", "path": str(installed_path()), "error": str(exc)}
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    elif result["status"] == "error":
        print(f"could not install {result['path']}: {result['error']}")
    else:
        print(_render(result))
    return 0 if result["status"] in ("installed", "updated", "unchanged") else 1
