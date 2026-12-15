"""`chm doctor`: checks of everything the bridge depends on.

Read-only unless `--prune` is given. It never writes to Claude, Codex or OMP
configuration, never starts or stops a daemon and never sends a message. Without
`--prune` the one write is a throwaway probe file inside an already existing
state directory, to prove the directory is writable. With `--prune` it also
deletes OMP extension files left behind by processes that have exited.

Statuses: ok, warn (works, but look at it), fail (the bridge will not work).
The exit code is 1 when any check fails and 0 otherwise.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import namespace as ns
from ._platform import IS_WINDOWS

PYTHON_MIN = (3, 9)
CLAUDE_BASELINE = (2, 1, 325)
# Windows named-pipe protocol: the oldest build verified live fails below it; the
# newest build verified live is the only version that passes without a warning.
CLAUDE_WINDOWS_MINIMUM = (2, 1, 336)
CLAUDE_WINDOWS_VERIFIED = (2, 1, 346)
CODEX_BASELINE = (0, 167, 0)
DEFAULT_TIMEOUT = 5.0

_VERSION = re.compile(r"(?<!\d)(\d+)\.(\d+)\.(\d+)")
_INBOUND_VALUES = ("accept", "hold", "refuse")


def _fmt(version: Sequence[int]) -> str:
    return ".".join(str(part) for part in version)


def _check(check_id: str, status: str, summary: str, fix: Optional[str] = None, **extra: Any) -> Dict[str, Any]:
    item: Dict[str, Any] = {"id": check_id, "status": status, "summary": summary}
    if fix:
        item["fix"] = fix
    item.update(extra)
    return item


def check_python() -> Dict[str, Any]:
    found = sys.version_info[:3]
    if tuple(found[:2]) < PYTHON_MIN:
        return _check("python", "fail", f"Python {_fmt(found)} is older than {_fmt(PYTHON_MIN)}",
                      f"run chm with Python {_fmt(PYTHON_MIN)} or newer", version=_fmt(found))
    return _check("python", "ok", f"Python {_fmt(found)} (needs {_fmt(PYTHON_MIN)} or newer)", version=_fmt(found))


def _probe_version(name: str, executable: str, timeout: float) -> Tuple[Optional[Tuple[int, int, int]], str]:
    """Run `<executable> --version`. Returns (version, problem); exactly one is set."""
    try:
        proc = subprocess.run([executable, "--version"], capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, f"`{name} --version` did not answer within {timeout:g}s"
    except OSError as exc:
        return None, f"`{name} --version` could not run: {exc}"
    match = _VERSION.search(f"{proc.stdout}\n{proc.stderr}")
    if not match:
        return None, f"`{name} --version` printed no version (exit {proc.returncode})"
    return (int(match.group(1)), int(match.group(2)), int(match.group(3))), ""


def check_tool(name: str, baseline: Tuple[int, int, int], override: Optional[str], timeout: float) -> Dict[str, Any]:
    check_id = name
    path = override or shutil.which(name)
    if not path:
        return _check(check_id, "warn", f"{name} not found on PATH (verified against {_fmt(baseline)})",
                      f"install {name} {_fmt(baseline)} or newer, or skip this side of the bridge",
                      baseline=_fmt(baseline))
    version, problem = _probe_version(name, path, timeout)
    if version is None:
        return _check(check_id, "warn", problem,
                      f"run `{name} --version` yourself; raise the probe limit with --timeout SECONDS or CHM_DOCTOR_TIMEOUT",
                      path=path, baseline=_fmt(baseline))
    if version < baseline:
        return _check(check_id, "fail", f"{name} {_fmt(version)} is older than the pinned baseline {_fmt(baseline)}",
                      f"upgrade {name} to {_fmt(baseline)} or newer", path=path, version=_fmt(version),
                      baseline=_fmt(baseline))
    if version == baseline:
        return _check(check_id, "ok", f"{name} {_fmt(version)} matches the pinned baseline", path=path,
                      version=_fmt(version), baseline=_fmt(baseline))
    return _check(check_id, "ok", f"{name} {_fmt(version)} is newer than the verified baseline {_fmt(baseline)}; "
                  "the wire protocol is version-pinned, so re-check after upgrades", path=path,
                  version=_fmt(version), baseline=_fmt(baseline))


def check_claude(timeout: float) -> Dict[str, Any]:
    baseline = CLAUDE_WINDOWS_MINIMUM if IS_WINDOWS else CLAUDE_BASELINE
    item = check_tool("claude", baseline, os.environ.get("CHM_CLAUDE_BIN") or None, timeout)
    verified = _fmt(CLAUDE_WINDOWS_VERIFIED)
    if IS_WINDOWS and item["status"] == "ok" and item.get("version") and item["version"] != verified:
        item["status"] = "warn"
        item["summary"] = (f"claude {item['version']} differs from Windows transport's verified version "
                           f"{verified}; re-verify the named-pipe wire protocol")
        item["verified_version"] = verified
    elif IS_WINDOWS and item.get("version") == verified:
        item["summary"] = f"claude {verified} matches Windows transport's verified version"
        item["verified_version"] = verified
    return item


def check_state_dir(root: Path) -> Dict[str, Any]:
    if root.exists():
        if not root.is_dir():
            return _check("state_dir", "fail", f"{root} exists but is not a directory",
                          "move it away or set CHM_STATE_DIR", path=str(root))
        try:
            with tempfile.NamedTemporaryFile(dir=str(root), prefix=".doctor-"):
                pass
        except OSError as exc:
            return _check("state_dir", "fail", f"{root} is not writable ({exc.strerror or exc})",
                          "fix its permissions, or point CHM_STATE_DIR at a writable directory", path=str(root))
        return _check("state_dir", "ok", f"{root} is writable", path=str(root))
    parent = root
    while not parent.exists() and parent != parent.parent:
        parent = parent.parent
    if os.access(str(parent), os.W_OK | os.X_OK):
        return _check("state_dir", "ok", f"{root} does not exist yet; it will be created", path=str(root))
    return _check("state_dir", "fail", f"{root} cannot be created: {parent} is not writable",
                  "point CHM_STATE_DIR at a writable directory", path=str(root))


def check_daemon(root: Path) -> Dict[str, Any]:
    from . import native_bridge
    ledger = root / "ledger.sqlite3"
    if not ledger.is_file():
        return _check("daemon", "ok", "no bridge daemon is running (no ledger yet); `chm enable` starts one",
                      running=0)
    try:
        db = sqlite3.connect(f"file:{ledger}?mode=ro", uri=True, timeout=2)
        try:
            rows = db.execute("SELECT actor, pid, started FROM endpoints").fetchall()
        finally:
            db.close()
    except sqlite3.Error as exc:
        return _check("daemon", "warn", f"could not read the ledger ({exc})",
                      "check the state directory permissions", running=0)
    live = []
    for actor, pid, started in rows:
        try:
            alive = isinstance(pid, int) and pid > 1 and native_bridge.start_identity(pid) == started
        except (OSError, subprocess.TimeoutExpired):
            alive = False
        if alive:
            live.append(actor)
    if not live:
        return _check("daemon", "ok", "no bridge daemon is running for this user; `chm enable` starts one",
                      running=0)
    return _check("daemon", "ok", f"{len(live)} bridge daemon(s) running for this user", running=len(live),
                  actors=sorted(live))


def _managed_settings_path() -> Path:
    override = os.environ.get("CHM_CLAUDE_MANAGED_SETTINGS")
    if override:
        return Path(override)
    if sys.platform == "darwin":
        return Path("/Library/Application Support/ClaudeCode/managed-settings.json")
    return Path("/etc/claude-code/managed-settings.json")


def _user_settings_path() -> Path:
    base = os.environ.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude")
    return Path(base) / "settings.json"


def _read_setting(path: Path) -> Tuple[Optional[str], str]:
    """The crossSessionInbound value in one settings file, or (None, problem)."""
    if not path.is_file():
        return None, ""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, f"{path} could not be read ({exc})"
    value = data.get("crossSessionInbound") if isinstance(data, dict) else None
    if value is None:
        return None, ""
    if value not in _INBOUND_VALUES:
        return None, f"{path} has crossSessionInbound={value!r}, which is not accept, hold or refuse"
    return value, ""


def check_inbound() -> Dict[str, Any]:
    """Claude's crossSessionInbound: managed settings win over user settings."""
    sources = [("managed", _managed_settings_path()), ("user", _user_settings_path())]
    problems: List[str] = []
    found: List[Tuple[str, Path, str]] = []
    for label, path in sources:
        value, problem = _read_setting(path)
        if problem:
            problems.append(problem)
        if value is not None:
            found.append((label, path, value))
    if not found:
        summary = ("crossSessionInbound is not set; Claude's default admission applies "
                   "(a session in bypass mode holds messages from prompting senders)")
        return _check("claude_inbound", "warn" if problems else "ok",
                      summary + ("; " + "; ".join(problems) if problems else ""),
                      "set crossSessionInbound to accept in your user settings if you want messages admitted without a prompt"
                      if not problems else "fix the settings file named above",
                      value=None, problems=problems)
    label, path, value = found[0]
    extra = {"value": value, "source": label, "path": str(path), "problems": problems}
    if value == "accept":
        return _check("claude_inbound", "ok", f"crossSessionInbound=accept ({label} settings)", **extra)
    if label == "managed":
        fix = (f"managed settings ({path}) override user settings and set {value}; "
               "ask whoever manages this machine to set crossSessionInbound to accept")
    else:
        fix = f'set "crossSessionInbound": "accept" in {path}'
    if value == "hold":
        return _check("claude_inbound", "warn",
                      "crossSessionInbound=hold: incoming bridge messages wait for an approval prompt, "
                      "then are dropped after 5 minutes", fix, **extra)
    return _check("claude_inbound", "fail",
                  "crossSessionInbound=refuse: Claude rejects every incoming bridge message", fix, **extra)


def check_omp_registry(root: Path, prune: bool = False) -> Dict[str, Any]:
    """Report (and with prune, remove) OMP extension records whose process is gone."""
    from .transports import omp
    unknown: list = []
    try:
        dead = omp.prune_records(root, dry_run=not prune, unknown=unknown)
        failures = omp.endpoint_failures(root)
    except OSError as exc:
        return _check("omp_registry", "warn", f"could not read the OMP extension registry ({exc})")
    if failures:
        detail = "; ".join(f"pid {pid}: {reason}" for pid, reason in sorted(failures.items()))
        return _check("omp_registry", "warn", f"{len(failures)} running OMP session(s) could not open a chm endpoint "
                      f"({detail})", fix="fix the cause above; the extension retries on the session's next turn",
                      failures={str(pid): reason for pid, reason in failures.items()}, dead=sorted(p.name for p in dead))
    if unknown:
        kept = sorted(path.name for path in unknown)
        verb = "pruned" if prune else "found"
        return _check("omp_registry", "warn", f"kept {len(kept)} OMP extension record(s) whose process could not be "
                      f"checked ({', '.join(kept)}); {verb} {len(dead)} dead file(s)",
                      fix="run `chm doctor` again; a record is only removed once its process is confirmed gone",
                      unknown=kept, **({"pruned": sorted(p.name for p in dead)} if prune
                                       else {"dead": sorted(p.name for p in dead)}))
    if not dead:
        return _check("omp_registry", "ok", "no dead OMP extension records")
    names = sorted(path.name for path in dead)
    if prune:
        return _check("omp_registry", "ok", f"pruned {len(dead)} leftover OMP extension file(s)", pruned=names)
    return _check("omp_registry", "warn", f"{len(dead)} OMP extension file(s) belong to processes that have exited",
                  fix="run `chm doctor --prune` to remove them", dead=names)


def check_omp_extension(root: Path) -> Dict[str, Any]:
    """Compare the installed OMP extension, and the build each live session loaded, with the packaged copy."""
    from . import omp_extension as ext
    from .transports import omp
    if not ext.omp_dir().is_dir():
        return _check("omp_extension", "ok", "OMP not found; extension not needed")
    packaged = ext.packaged_path()
    if packaged is None:
        return _check("omp_extension", "ok", "no packaged OMP extension (source layout?)")
    installed = ext.installed_path()
    try:
        packaged_build = ext.build_id(packaged)
        installed_build = ext.build_id(installed) if installed.is_file() else None
        live = omp.live_records(root)
    except OSError as exc:
        return _check("omp_extension", "warn", f"could not compare OMP extension builds ({exc})")
    if installed_build is None:
        return _check("omp_extension", "warn", f"OMP extension is not installed at {installed}",
                      fix="run `chm omp install`, then restart OMP sessions", path=str(installed),
                      packaged_build=packaged_build)
    stale = sorted(str(r.get("session_id") or f"pid {r.get('pid')}") for r in live
                   if r.get("extension_build") != installed_build)
    extra = {"path": str(installed), "installed_build": installed_build, "packaged_build": packaged_build,
             "stale_sessions": stale}
    if installed_build != packaged_build:
        return _check("omp_extension", "warn", f"installed OMP extension is out of date (build {installed_build}, "
                      f"packaged {packaged_build})",
                      fix="run `chm omp install`, then restart OMP sessions (omp --resume <id>)", **extra)
    if stale:
        return _check("omp_extension", "warn", f"{len(stale)} running OMP session(s) loaded an older or unknown "
                      f"extension build: {', '.join(stale)}",
                      fix="restart these OMP sessions (omp --resume <id>)", **extra)
    return _check("omp_extension", "ok", f"OMP extension is current (build {installed_build})", **extra)


def run_checks(timeout: float = DEFAULT_TIMEOUT, root: Optional[Path] = None, prune: bool = False) -> Dict[str, Any]:
    state_root = root or ns.current().state_root()
    checks = [
        check_python(),
        check_claude(timeout),
        check_tool("codex", CODEX_BASELINE, ns.env_get("CODEX_BIN") or None, timeout),
        check_state_dir(state_root),
        check_daemon(state_root),
        check_omp_registry(state_root, prune),
        check_omp_extension(state_root),
        check_inbound(),
    ]
    if IS_WINDOWS:
        checks.insert(1, _check("platform", "ok", "Windows native messaging is enabled; Claude named-pipe transport "
                                f"is verified against {_fmt(CLAUDE_WINDOWS_VERIFIED)}",
                                verified_version=_fmt(CLAUDE_WINDOWS_VERIFIED)))
    tools_missing = all(c["status"] == "warn" and "not found" in c["summary"] for c in checks if c["id"] in ("claude", "codex"))
    report: Dict[str, Any] = {"ok": not any(c["status"] == "fail" for c in checks), "checks": checks}
    if tools_missing:
        report["verdict"] = "warn"  # neither claude nor codex is installed: ok to run, nothing to bridge
    return report


def render(report: Dict[str, Any]) -> str:
    lines = []
    for item in report["checks"]:
        lines.append(f"[{item['status']:<4}] {item['id']}: {item['summary']}")
        if item.get("fix"):
            lines.append(f"       fix: {item['fix']}")
    failed = sum(1 for c in report["checks"] if c["status"] == "fail")
    warned = sum(1 for c in report["checks"] if c["status"] == "warn")
    word = "NOT OK" if not report["ok"] else ("WARN" if report.get("verdict") == "warn" else "OK")
    lines.append(f"{word}: {failed} failed, {warned} warning(s)")
    return "\n".join(lines)


def main(argv: Sequence[str], root: Optional[Path] = None) -> int:
    import argparse
    parser = argparse.ArgumentParser(prog="chm doctor", description=__doc__.split("\n\n")[0])
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    default = os.environ.get("CHM_DOCTOR_TIMEOUT")
    try:
        default_timeout = float(default) if default else DEFAULT_TIMEOUT
    except ValueError:
        default_timeout = DEFAULT_TIMEOUT
    parser.add_argument("--timeout", type=float, default=default_timeout, metavar="SECONDS",
                        help=f"limit for each --version probe (default {DEFAULT_TIMEOUT:g}, or CHM_DOCTOR_TIMEOUT)")
    parser.add_argument("--prune", action="store_true",
                        help="delete OMP extension records, failure logs and partial writes left by processes "
                             "that have exited (or whose PID was reused)")
    args = parser.parse_args(list(argv))
    if args.timeout <= 0:
        parser.error("--timeout must be positive")
    report = run_checks(args.timeout, root, prune=args.prune)
    print(json.dumps(report, ensure_ascii=False) if args.json else render(report))
    return 0 if report["ok"] else 1
