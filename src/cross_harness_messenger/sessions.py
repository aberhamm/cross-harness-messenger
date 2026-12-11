"""Read-only discovery of live Claude Code and OMP sessions."""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import unicodedata
from pathlib import Path
import socket
import subprocess
import sys
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from . import namespace as ns
from ._platform import ProcessInfo, list_processes, process_info
from .transports.omp import process_matches, registry_dir

_MAX_FILE = 1024 * 1024
_ACTIONS = {
    name: {"available": False, "reason": "discovery-only"}
    for name in ("tmux_attach", "app_open", "handoff", "cctrl_restore")
}


def _warning(provider: str, message: str) -> Dict[str, str]:
    return {"provider": provider, "message": message}


def _read_small(path: Path) -> Any:
    if path.is_symlink():
        raise ValueError("refusing symlink")
    if path.stat().st_size > _MAX_FILE:
        raise ValueError("file is too large")
    with path.open(encoding="utf-8") as handle:
        return json.load(handle)


def _text(value: Any) -> Optional[str]:
    return value if isinstance(value, str) and value else None


def _integer(value: Any) -> Optional[int]:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    if isinstance(value, str) and value.isdigit() and int(value) > 0:
        return int(value)
    return None

def _timestamp(value: Any) -> Optional[str]:
    if isinstance(value, int) and not isinstance(value, bool):
        try:
            return dt.datetime.fromtimestamp(value / 1000, dt.timezone.utc).isoformat()
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str) and value:
        try:
            return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(dt.timezone.utc).isoformat()
        except ValueError:
            return None
    return None


def _runtime() -> str:
    return "windows-native" if sys.platform == "win32" else "posix"


def _row(provider: str, session_id: str, *, cwd: Optional[str] = None,
         name: Optional[str] = None, title: Optional[str] = None,
         pid: Optional[int] = None, status: str = "unknown",
         status_source: str = "unknown", waiting_for: Optional[str] = None,
         lifecycle_state: str = "live", confidence: str = "medium",
         transcript: Optional[str] = None, started_at: Optional[str] = None,
         last_activity_at: Optional[float] = None) -> Dict[str, Any]:
    row: Dict[str, Any] = {
        "task_key": f"{provider}:{session_id}",
        "provider": provider,
        "host_id": socket.gethostname(),
        "origin": "external-cli",
        "execution_runtime": _runtime(),
        "control_owner": "external",
        "lifecycle_state": lifecycle_state,
        "provider_task_id": session_id,
        "cwd": cwd,
        "action_capabilities": {key: dict(value) for key, value in _ACTIONS.items()},
        "name": name,
        "title": title,
        "pid": pid,
        "status": status,
        "status_source": status_source,
        "waiting_for": waiting_for,
        "confidence": confidence,
        "transcript": transcript,
    }
    if started_at:
        row["started_at"] = started_at
    if last_activity_at is not None:
        row["last_activity_at"] = dt.datetime.fromtimestamp(last_activity_at, dt.timezone.utc).isoformat()
    return row


def _run_json(command: Sequence[str], provider: str) -> Tuple[Optional[Any], Optional[Dict[str, str]]]:
    try:
        proc = subprocess.run(list(command), stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, _warning(provider, f"could not run {' '.join(command[:2])}: {exc}")
    if proc.returncode:
        detail = proc.stderr.strip() or f"exit {proc.returncode}"
        return None, _warning(provider, f"{' '.join(command[:2])} failed: {detail}")
    try:
        return json.loads(proc.stdout), None
    except (json.JSONDecodeError, TypeError) as exc:
        return None, _warning(provider, f"{' '.join(command[:2])} returned invalid JSON: {exc}")


def _agent_items(value: Any) -> List[Dict[str, Any]]:
    if isinstance(value, list):
        return [item for item in value if isinstance(item, dict)]
    if isinstance(value, dict):
        for key in ("agents", "sessions", "results"):
            items = value.get(key)
            if isinstance(items, list):
                return [item for item in items if isinstance(item, dict)]
    return []


def collect_claude(root: Path, binary: str,
                   info: Callable[[int], Optional[ProcessInfo]]) -> Tuple[List[Dict[str, Any]], List[Dict[str, str]]]:
    rows: Dict[str, Dict[str, Any]] = {}
    warnings: List[Dict[str, str]] = []
    agents, problem = _run_json([binary, "agents", "--json", "--all"], "claude")
    if problem:
        warnings.append(problem)
    else:
        for item in _agent_items(agents):
            session_id = _text(item.get("sessionId") or item.get("session_id") or item.get("id"))
            if not session_id or ns.is_registry_session(session_id):
                continue
            status = _text(item.get("status")) or "unknown"
            rows[session_id] = _row(
                "claude", session_id, cwd=_text(item.get("cwd")),
                name=_text(item.get("name")), title=_text(item.get("title")),
                pid=_integer(item.get("pid")), status=status,
                status_source="agents-json", waiting_for=_text(item.get("waitingFor")),
                confidence="high", started_at=_timestamp(item.get("startedAt")))

    registry = root / "sessions"
    try:
        paths = list(registry.glob("*.json")) if registry.is_dir() else []
    except OSError as exc:
        warnings.append(_warning("claude", f"could not list session registry: {exc}"))
        paths = []
    for path in paths:
        try:
            record = _read_small(path)
            if not isinstance(record, dict):
                raise ValueError("record is not an object")
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            warnings.append(_warning("claude", f"ignored registry {path.name}: {exc}"))
            continue
        session_id = _text(record.get("sessionId"))
        pid = _integer(record.get("pid"))
        expected = record.get("procStart")
        if not session_id or pid is None:
            warnings.append(_warning("claude", f"ignored registry {path.name}: missing sessionId or pid"))
            continue
        if ns.is_registry_session(session_id):
            # A chm/cctrl bridge daemon's own Claude endpoint, not a user session.
            continue
        current = info(pid)
        valid = (current is not None and isinstance(current.start, str) and isinstance(expected, str)
                 and " ".join(current.start.split()) == " ".join(expected.split()))
        if session_id in rows:
            existing = rows[session_id]
            if valid:
                if existing.get("cwd") is None:
                    existing["cwd"] = _text(record.get("cwd"))
                if existing.get("pid") is None:
                    existing["pid"] = pid
                if existing.get("started_at") is None:
                    started_at = _timestamp(record.get("startedAt"))
                    if started_at:
                        existing["started_at"] = started_at
            continue
        if valid:
            status = _text(record.get("status")) or "unknown"
            rows[session_id] = _row(
                "claude", session_id, cwd=_text(record.get("cwd")),
                name=_text(record.get("name")), title=_text(record.get("title")), pid=pid,
                status=status, status_source="registry", confidence="medium",
                started_at=_timestamp(record.get("startedAt")))
        else:
            rows[session_id] = _row(
                "claude", session_id, cwd=_text(record.get("cwd")), pid=pid,
                status="stale-registry", status_source="registry", lifecycle_state="dead",
                confidence="high", started_at=_timestamp(record.get("startedAt")))
    return list(rows.values()), warnings


def _session_id_from_path(path: Path) -> Optional[str]:
    stem = path.stem
    candidate = stem.rsplit("_", 1)[-1]
    return candidate if candidate else None


def _headers(path: Path) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    if path.is_symlink():
        raise ValueError("refusing symlink")
    records: List[Dict[str, Any]] = []
    with path.open(encoding="utf-8") as handle:
        for _ in range(2):
            line = handle.readline(_MAX_FILE + 1)
            if not line:
                break
            if len(line) > _MAX_FILE:
                raise ValueError("header line is too large")
            value = json.loads(line)
            if isinstance(value, dict):
                records.append(value)
    title = next((record for record in records if record.get("type") == "title"), None)
    session = next((record for record in records if record.get("type") == "session"), None)
    return title, session


def _omp_candidates(root: Path, days: int, now: dt.datetime,
                    warnings: List[Dict[str, str]]) -> Dict[str, Dict[str, Any]]:
    candidates: Dict[str, Dict[str, Any]] = {}
    breadcrumbs = root / "agent" / "terminal-sessions"
    if breadcrumbs.is_dir():
        for path in breadcrumbs.iterdir():
            try:
                if path.is_symlink() or path.stat().st_size > _MAX_FILE:
                    raise ValueError("refusing symlink or oversized file")
                lines = path.read_text(encoding="utf-8").splitlines()
                if len(lines) < 2:
                    raise ValueError("expected cwd and transcript lines")
                transcript = Path(lines[1])
                session_id = _session_id_from_path(transcript)
                if not session_id:
                    raise ValueError("transcript has no session id")
                candidates[session_id] = {"cwd": lines[0] or None, "transcript": str(transcript)}
            except (OSError, UnicodeError, ValueError) as exc:
                warnings.append(_warning("omp", f"ignored breadcrumb {path.name}: {exc}"))
    cutoff = now.timestamp() - days * 86400
    sessions_dir = root / "agent" / "sessions"
    if sessions_dir.is_dir():
        # Top-level sessions only: `<encoded-cwd>/<stem>.jsonl`. Subagent transcripts live one level
        # deeper (`<encoded-cwd>/<stem>/<Agent>.jsonl`), hold their own leases, and share the parent's process.
        for path in sessions_dir.glob("*/*.jsonl"):
            try:
                stat = path.stat()
                if stat.st_mtime < cutoff:
                    continue
                title_record, session_record = _headers(path)
                session_id = (_text(session_record.get("id")) if session_record else None) or _session_id_from_path(path)
                if not session_id:
                    continue
                current = candidates.setdefault(session_id, {})
                current["transcript"] = str(path)
                current["last_activity_at"] = stat.st_mtime
                if session_record:
                    current["cwd"] = _text(session_record.get("cwd")) or current.get("cwd")
                    current["started_at"] = _timestamp(session_record.get("timestamp"))
                if title_record:
                    current["title"] = _text(title_record.get("title"))
            except (OSError, ValueError, json.JSONDecodeError, UnicodeError) as exc:
                warnings.append(_warning("omp", f"ignored transcript {path.name}: {exc}"))
    return candidates


def _top_level_omp(processes: Iterable[ProcessInfo]) -> int:
    all_processes = list(processes)
    by_pid = {process.pid: process for process in all_processes}
    names = {"omp", "omp.exe"}
    return sum(1 for process in all_processes
               if process.name.lower() in names
               and (process.ppid is None or by_pid.get(process.ppid) is None
                    or by_pid[process.ppid].name.lower() not in names))


def collect_omp(root: Path, binary: str, days: int, include_all: bool,
                processes: Callable[[], List[ProcessInfo]], now: dt.datetime,
                info: Callable[[int], Optional[ProcessInfo]] = process_info) -> Tuple[List[Dict[str, Any]], List[Dict[str, str]]]:
    warnings: List[Dict[str, str]] = []
    candidates = _omp_candidates(root, days, now, warnings)
    extension: Dict[str, Dict[str, Any]] = {}
    directory = registry_dir()
    try:
        paths = list(directory.glob("*.json")) if directory.is_dir() else []
    except OSError as exc:
        warnings.append(_warning("omp", f"could not list extension registry: {exc}"))
        paths = []
    for path in paths:
        if path.name.endswith(".secret.json"):
            continue
        try:
            record = _read_small(path)
            if not isinstance(record, dict):
                raise ValueError("record is not an object")
            session_id, pid = _text(record.get("session_id")), _integer(record.get("pid"))
            if not session_id or pid is None:
                raise ValueError("missing session_id or pid")
            entry = {**record, "valid": process_matches(info(pid), record)}
            # A restarted or resumed session leaves its old record behind;
            # never let a dead leftover replace the record of the live process.
            previous = extension.get(session_id)
            if previous and previous["valid"] and not entry["valid"]:
                continue
            extension[session_id] = entry
            candidate = candidates.setdefault(session_id, {})
            candidate["cwd"] = _text(record.get("cwd")) or candidate.get("cwd")
            candidate["transcript"] = _text(record.get("session_file")) or candidate.get("transcript")
            candidate["title"] = _text(record.get("title")) or candidate.get("title")
            candidate["started_at"] = _timestamp(record.get("started_at")) or candidate.get("started_at")
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            warnings.append(_warning("omp", f"ignored extension registry {path.name}: {exc}"))
    ids = sorted(candidates)
    held: set[str] = set()
    if ids:
        leases, problem = _run_json([binary, "session", "lease", "--json", "--", *ids], "omp")
        if problem:
            warnings.append(problem)
        elif isinstance(leases, dict):
            held = {str(value) for value in leases.get("held", []) if isinstance(value, str)}
        else:
            warnings.append(_warning("omp", "omp session lease returned an unexpected document"))
    collab, problem = _run_json([binary, "collab", "list", "--json"], "omp")
    if problem:
        warnings.append(problem)
    hosts: Dict[str, Dict[str, Any]] = {}
    if isinstance(collab, dict):
        for host in collab.get("hosts", []):
            if isinstance(host, dict):
                session_id = _text(host.get("sessionId") or host.get("session_id") or host.get("id"))
                if session_id:
                    hosts[session_id] = host
    rows: List[Dict[str, Any]] = []
    for session_id, candidate in candidates.items():
        record = extension.get(session_id)
        valid = bool(record and record["valid"])
        live = valid or session_id in held
        # A record whose process is gone is a leftover, not a session: shown
        # only with --all, like any other ended candidate.
        if not live and not include_all:
            continue
        current = record if valid else None
        host = hosts.get(session_id, {})
        busy = host.get("busy")
        if current:
            status = "busy" if current.get("busy") else "idle"
            source, lifecycle, confidence = "extension", "live", "high"
        elif live and isinstance(busy, bool):
            status, source, lifecycle, confidence = ("busy" if busy else "idle"), "collab", "live", "high"
        elif live:
            status, source, lifecycle, confidence = "unknown", "lease", "live", "high"
        elif record:
            status, source, lifecycle, confidence = "stale-registry", "extension", "dead", "high"
        else:
            status, source, lifecycle, confidence = "ended", "lease", "ended", "medium"
        rows.append(_row(
            "omp", session_id, cwd=_text(current.get("cwd")) if current else (_text(host.get("cwd")) or candidate.get("cwd")),
            name=_text(current.get("model")) if current else _text(host.get("name") or host.get("model")), title=candidate.get("title"),
            pid=_integer(current.get("pid")) if current else _integer(host.get("pid")), status=status, status_source=source,
            lifecycle_state=lifecycle, confidence=confidence,
            transcript=candidate.get("transcript"), started_at=candidate.get("started_at"),
            last_activity_at=candidate.get("last_activity_at")))
    try:
        process_count = _top_level_omp(processes())
        if len(held) != process_count:
            warnings.append(_warning("omp", f"held lease count {len(held)} does not match top-level OMP process count {process_count}"))
    except OSError as exc:
        warnings.append(_warning("omp", f"could not inspect process table: {exc}"))
    return rows, warnings


def collect(*, claude_root: Optional[Path] = None, omp_root: Optional[Path] = None,
            claude_bin: str = "claude", omp_bin: str = "omp", days: int = 14,
            include_all: bool = False,
            process_lister: Callable[[], List[ProcessInfo]] = list_processes,
            process_lookup: Callable[[int], Optional[ProcessInfo]] = process_info,
            now: Optional[dt.datetime] = None) -> Dict[str, Any]:
    instant = now or dt.datetime.now(dt.timezone.utc)
    home = Path.home()
    claude_dir = claude_root or Path(os.environ.get("CLAUDE_CONFIG_DIR", home / ".claude"))
    omp_dir = omp_root or Path(os.environ.get("CHM_OMP_DIR", home / ".omp"))
    rows: List[Dict[str, Any]] = []
    warnings: List[Dict[str, str]] = []
    claude_rows, claude_warnings = collect_claude(claude_dir, claude_bin, process_lookup)
    omp_rows, omp_warnings = collect_omp(omp_dir, omp_bin, days, include_all, process_lister, instant, process_lookup)
    rows.extend(claude_rows)
    rows.extend(omp_rows)
    warnings.extend(claude_warnings)
    warnings.extend(omp_warnings)
    rows.sort(key=lambda item: (item["provider"], item["provider_task_id"]))
    return {"version": 1, "generated_at": instant.isoformat(), "sessions": rows, "warnings": warnings}


def _age(row: Dict[str, Any], now: dt.datetime) -> str:
    value = row.get("started_at")
    if not isinstance(value, str):
        return "-"
    try:
        stamp = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        seconds = max(0, int((now - stamp.astimezone(dt.timezone.utc)).total_seconds()))
    except ValueError:
        return "-"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"

def _fit(value: str, width: int) -> str:
    result = ""
    used = 0
    for character in value:
        size = 2 if unicodedata.east_asian_width(character) in {"W", "F"} else 1
        if used + size > width:
            break
        result += character
        used += size
    return result + " " * (width - used)


def _elapsed(value: Any, now: dt.datetime) -> str:
    return _age({"started_at": value}, now)


def _table(document: Dict[str, Any]) -> str:
    now = dt.datetime.fromisoformat(document["generated_at"])
    headings = ("PROVIDER", "STATUS", "NAME/TITLE", "CWD", "PID", "AGE", "LAST")
    body = []
    for row in document["sessions"]:
        body.append((row["provider"], row["status"], row.get("name") or row.get("title") or "-",
                     row.get("cwd") or "-", str(row.get("pid") or "-"), _age(row, now),
                     _elapsed(row.get("last_activity_at"), now)))
    widths = [max(len(headings[i]), *(len(item[i]) for item in body)) if body else len(headings[i]) for i in range(7)]
    widths[2] = 24
    lines = ["  ".join(_fit(headings[i], widths[i]) for i in range(7))]
    lines.extend("  ".join(_fit(item[i], widths[i]) for i in range(7)) for item in body)
    for warning in document["warnings"]:
        lines.append(f"warning [{warning['provider']}]: {warning['message']}")
    return "\n".join(lines)


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        self.print_usage(sys.stderr)
        self.exit(1, f"{self.prog}: error: {message}\n")


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _Parser(prog="chm sessions", description="Discover Claude Code and OMP sessions read-only.")
    parser.add_argument("--json", action="store_true", dest="json_output")
    parser.add_argument("--all", action="store_true", help="include ended OMP sessions and stale extension records")
    parser.add_argument("--claude-bin", default=os.environ.get("CHM_CLAUDE_BIN", "claude"))
    parser.add_argument("--omp-bin", default=os.environ.get("CHM_OMP_BIN", "omp"))
    parser.add_argument("--days", type=int, default=14)
    parser.add_argument("--omp-dir", type=Path, default=None, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.days < 0:
        parser.error("--days must be zero or greater")
    document = collect(omp_root=args.omp_dir, claude_bin=args.claude_bin, omp_bin=args.omp_bin,
                       days=args.days, include_all=args.all)
    if args.json_output:
        print(json.dumps(document, sort_keys=True))
    else:
        _print_text(_table(document))
    return 0


def _print_text(text: str) -> None:
    """Print text the console encoding can't represent (emoji in a session
    title on a Windows cp1252 pipe) with replacement characters, not a crash."""
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    print(text.encode(encoding, errors="replace").decode(encoding, errors="replace"))
