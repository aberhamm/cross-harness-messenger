#!/usr/bin/env python3
"""Narrow client for the Codex desktop App Server protocol.

The public CLI in this module only performs read-only capability discovery.
The mutating method wrappers are an internal seam for later work; merely
importing this module or running ``capabilities`` never calls them.
"""

from __future__ import annotations

import json
import os
import queue
import re
import select
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parent))
from .. import namespace as ns
from .._platform import IS_WINDOWS, UNSUPPORTED_MESSAGE
from .websocket import WebSocket, ProtocolError


CAPABILITY_SCHEMA_VERSION = 1
PROTOCOL_VERSION = 2
REQUIRED_METHODS = ("thread/start", "thread/read", "thread/list", "turn/start")

EXIT_USAGE = 64
EXIT_RUNTIME = 65
EXIT_CONNECT = 66
EXIT_HANDSHAKE = 67
EXIT_REQUEST_TIMEOUT = 68
EXIT_INACTIVITY_TIMEOUT = 69
EXIT_EOF = 70
EXIT_PROTOCOL = 71
EXIT_SERVER_ERROR = 72
EXIT_SERVER_REQUEST = 73
EXIT_INTERNAL = 74

EXIT_CODES = {
    0: "capability discovery completed against the connected desktop App Server",
    EXIT_USAGE: "invalid command-line usage",
    EXIT_RUNTIME: "Codex runtime was not found or failed validation",
    EXIT_CONNECT: "desktop App Server connection failed or timed out",
    EXIT_HANDSHAKE: "initialize handshake failed or timed out",
    EXIT_REQUEST_TIMEOUT: "an App Server request exceeded its phase deadline",
    EXIT_INACTIVITY_TIMEOUT: "the App Server connection became inactive",
    EXIT_EOF: "the App Server proxy exited or closed its output",
    EXIT_PROTOCOL: "the server sent malformed or uncorrelated protocol data",
    EXIT_SERVER_ERROR: "the server returned a structured JSON-RPC error",
    EXIT_SERVER_REQUEST: "the server made a request that the caller could not handle",
    EXIT_INTERNAL: "unexpected adapter failure",
}

SUPPORTED_SERVER_REQUESTS = frozenset(
    {
        "item/commandExecution/requestApproval",
        "item/fileChange/requestApproval",
        "item/permissions/requestApproval",
        "item/tool/call",
        "item/tool/requestUserInput",
        "mcpServer/elicitation/request",
        "applyPatchApproval",
        "execCommandApproval",
    }
)

ServerRequestCallback = Callable[[str, Mapping[str, Any]], Any]
NotificationCallback = Callable[[str, Mapping[str, Any]], None]


def caller_umask(environ: Mapping[str, str] | None = None, current: int | None = None) -> int:
    """The caller's umask exported as CHM_CALLER_UMASK, as an int for
    subprocess.Popen(umask=...); -1 (leave it alone) when unset or bad.
    Trusted only while this process runs at the bridge's own 077."""
    if current is None:
        current = os.umask(0o077)
        os.umask(current)
    if current != 0o077:
        return -1
    value = ns.env_get("CALLER_UMASK", "", environ) or ""
    if re.fullmatch(r"0[0-7]{3}", value):
        return int(value, 8)
    return -1


class AdapterError(RuntimeError):
    """Stable, JSON-serializable adapter failure."""

    def __init__(
        self,
        exit_code: int,
        phase: str,
        reason: str,
        *,
        details: Any | None = None,
    ) -> None:
        super().__init__(reason)
        self.exit_code = exit_code
        self.phase = phase
        self.reason = reason
        self.details = details

    def as_dict(self) -> dict[str, Any]:
        value: dict[str, Any] = {
            "code": self.exit_code,
            "phase": self.phase,
            "reason": self.reason,
        }
        if self.details is not None:
            value["details"] = self.details
        return value


@dataclass(frozen=True)
class Timeouts:
    connect: float = 3.0
    handshake: float = 5.0
    request: float = 15.0
    inactivity: float = 10.0
    terminate: float = 0.5

    def validate(self) -> None:
        for name, value in vars(self).items():
            if value <= 0:
                raise AdapterError(EXIT_USAGE, "usage", f"{name} timeout must be positive")


@dataclass(frozen=True)
class Runtime:
    executable: str
    discovery_source: str
    cli_version: str


def _extract_version(value: str) -> str | None:
    match = re.search(r"(?<!\d)(\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?)", value)
    return match.group(1) if match else None


def _validated_runtime(candidate: str, source: str, timeout: float) -> Runtime | None:
    path = os.path.realpath(os.path.expanduser(candidate))
    if not os.path.isfile(path) or not os.access(path, os.X_OK):
        return None
    try:
        proc = subprocess.run(
            [path, "--version"],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    version = _extract_version(f"{proc.stdout}\n{proc.stderr}")
    if version is None:
        return None
    return Runtime(path, source, version)


def _platform_candidates(extra: Sequence[str] = ()) -> list[str]:
    candidates = list(extra)
    if sys.platform == "darwin":
        candidates.extend(
            [
                "/Applications/ChatGPT.app/Contents/Resources/codex",
                "/Applications/Codex.app/Contents/Resources/codex",
                "/System/Applications/ChatGPT.app/Contents/Resources/codex",
            ]
        )
    else:
        candidates.extend(["/usr/local/bin/codex", "/opt/codex/bin/codex"])
    return candidates


DEFAULT_PROBE_TIMEOUT = 5.0


def probe_timeout(environ: Mapping[str, str] | None = None) -> float:
    """Seconds to wait for `codex --version`: CHM_CODEX_PROBE_TIMEOUT, else 5.

    A missing, unparseable or non-positive value falls back to the default
    (a bad setting must not break discovery).
    """
    raw = ns.env_get("CODEX_PROBE_TIMEOUT", None, environ)
    try:
        value = float(raw) if raw else DEFAULT_PROBE_TIMEOUT
    except ValueError:
        return DEFAULT_PROBE_TIMEOUT
    return value if value > 0 and value == value and value != float("inf") else DEFAULT_PROBE_TIMEOUT


def discover_runtime(
    override: str | None = None,
    *,
    validation_timeout: float | None = None,
    platform_candidates: Sequence[str] = (),
) -> Runtime:
    """Discover override -> validated managed desktop current -> PATH -> platform.

    The `codex --version` probe waits validation_timeout seconds, else
    CHM_CODEX_PROBE_TIMEOUT, else 5.
    """

    if validation_timeout is None:
        validation_timeout = probe_timeout()

    if override:
        runtime = _validated_runtime(override, "configured-override", validation_timeout)
        if runtime is None:
            raise AdapterError(
                EXIT_RUNTIME,
                "runtime-discovery",
                f"configured Codex executable is not runnable: {override}",
            )
        return runtime

    # The managed current pointer is authoritative; never choose a newest release.
    package_root = Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))) / "packages" / "app-server-daemon"
    current = package_root / "current"
    if current.exists():
        try:
            release = current.resolve(strict=True)
            release.relative_to((package_root / "releases").resolve())
            metadata = json.loads((release / "codex-package.json").read_text(encoding="utf-8"))
            entry = metadata["entrypoint"]
            if metadata.get("layoutVersion") != 1 or metadata.get("variant") != "codex" or not isinstance(entry, str):
                raise ValueError("unsupported managed package metadata")
            executable = (release / entry).resolve(strict=True)
            executable.relative_to(release)
            runtime = _validated_runtime(str(executable), "managed-desktop-package", validation_timeout)
            if runtime is None or runtime.cli_version != metadata.get("version"):
                raise ValueError("managed package version mismatch")
            return runtime
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise AdapterError(EXIT_RUNTIME, "runtime-discovery", f"invalid managed desktop package: {exc}") from exc

    path_candidate = shutil.which("codex")
    if path_candidate:
        runtime = _validated_runtime(path_candidate, "path", validation_timeout)
        if runtime is not None:
            return runtime

    env_candidates = [
        value
        for value in ns.env_get("CODEX_PLATFORM_CANDIDATES", "").split(os.pathsep)
        if value
    ]
    seen: set[str] = set()
    for candidate in _platform_candidates((*platform_candidates, *env_candidates)):
        real = os.path.realpath(os.path.expanduser(candidate))
        if real in seen:
            continue
        seen.add(real)
        runtime = _validated_runtime(candidate, "platform-installation", validation_timeout)
        if runtime is not None:
            return runtime

    raise AdapterError(
        EXIT_RUNTIME,
        "runtime-discovery",
        "Codex was not found; set CHM_CODEX_BIN or pass --codex-bin",
    )


class AppServerClient:
    """Synchronous JSON-RPC client for one App Server control-socket proxy."""

    def __init__(
        self,
        runtime: Runtime,
        *,
        socket_path: str | None = None,
        timeouts: Timeouts | None = None,
        server_request_callback: ServerRequestCallback | None = None,
        notification_callback: NotificationCallback | None = None,
    ) -> None:
        self.runtime = runtime
        self.socket_path = socket_path
        self.timeouts = timeouts or Timeouts()
        self.timeouts.validate()
        self.server_request_callback = server_request_callback
        self.notification_callback = notification_callback
        self.transport = ns.env_get("CODEX_APP_SERVER_TRANSPORT", "websocket")
        if self.transport not in {"websocket", "jsonl"}:
            raise AdapterError(EXIT_USAGE, "usage", "App Server transport must be websocket or jsonl")
        self._write_lock = threading.Lock()
        self._write_context = threading.local()
        self._websocket = WebSocket(self._read_exact, self._write_transport)
        self.process: subprocess.Popen[bytes] | None = None
        self._events: queue.Queue[tuple[str, Any]] = queue.Queue()
        self._stderr: list[str] = []
        self._reader: threading.Thread | None = None
        self._stderr_reader: threading.Thread | None = None
        self._next_id = 1
        self.initialized = False
        self.runtime_facts: dict[str, Any] = {}
        self.daemon_version: dict[str, Any] | None = None
        self.notifications: list[dict[str, Any]] = []

    @property
    def transport_endpoint(self) -> str:
        return self.socket_path or "managed-control-socket"

    def __enter__(self) -> "AppServerClient":
        self.connect()
        return self

    def __exit__(self, _type: Any, _value: Any, _traceback: Any) -> None:
        self.close()

    def _run_daemon_version(self) -> None:
        command = [self.runtime.executable, "app-server", "daemon", "version"]
        try:
            proc = subprocess.run(
                command,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=self.timeouts.connect,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise AdapterError(
                EXIT_CONNECT,
                "connect",
                "timed out checking the desktop App Server control socket",
            ) from exc
        except OSError as exc:
            raise AdapterError(EXIT_CONNECT, "connect", f"could not execute Codex: {exc}") from exc
        if proc.returncode != 0:
            reason = (proc.stderr or proc.stdout).strip()
            raise AdapterError(
                EXIT_CONNECT,
                "connect",
                "desktop App Server daemon is unavailable"
                + (f": {reason}" if reason else ""),
            )
        try:
            parsed = json.loads(proc.stdout)
            self.daemon_version = parsed if isinstance(parsed, dict) else None
        except json.JSONDecodeError:
            self.daemon_version = None

    def connect(self) -> None:
        if self.process is not None:
            return
        # ``daemon version`` only probes the managed default control socket and
        # has no --sock option. An explicit socket must therefore be tested by
        # the proxy itself rather than rejected by an unrelated preflight.
        if self.socket_path is None:
            self._run_daemon_version()
        command = [self.runtime.executable, "app-server", "proxy"]
        if self.socket_path:
            command.extend(["--sock", self.socket_path])
        if IS_WINDOWS:
            raise AdapterError(EXIT_CONNECT, "connect", UNSUPPORTED_MESSAGE)
        try:
            self.process = subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
                start_new_session=True,
                # the bridge runs at umask 077; the proxy (and any daemon it may
                # start) gets the caller's umask.
                umask=caller_umask(),
            )
        except OSError as exc:
            raise AdapterError(EXIT_CONNECT, "connect", f"failed to start App Server proxy: {exc}") from exc
        assert self.process.stdin is not None
        os.set_blocking(self.process.stdin.fileno(), False)
        self._reader = threading.Thread(target=self._read_stdout, name="codex-app-server-stdout", daemon=True)
        self._stderr_reader = threading.Thread(
            target=self._read_stderr, name="codex-app-server-stderr", daemon=True
        )
        self._stderr_reader.start()

    def _read_exact(self, size: int, deadline: float) -> bytes:
        assert self.process is not None and self.process.stdout is not None
        fd = self.process.stdout.fileno()
        result = bytearray()
        while len(result) < size:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("WebSocket read deadline expired")
            readable, _, _ = select.select([fd], [], [], None if remaining == float("inf") else remaining)
            if not readable:
                raise TimeoutError("WebSocket read deadline expired")
            chunk = os.read(fd, size - len(result))
            if not chunk:
                raise EOFError("App Server proxy closed its output")
            result.extend(chunk)
        return bytes(result)

    def _write_transport(self, payload: bytes, deadline: float) -> None:
        self._write_bytes(payload, deadline=min(deadline, time.monotonic() + self.timeouts.request),
                          phase=getattr(self._write_context, "phase", "transport"),
                          timeout_exit=getattr(self._write_context, "code", EXIT_REQUEST_TIMEOUT))

    def _read_stdout(self) -> None:
        assert self.process is not None and self.process.stdout is not None
        try:
            if self.transport == "websocket":
                self._websocket.handshake(self._handshake_deadline)
                self._events.put(("ready", None))
                messages = iter(lambda: self._websocket.receive_text(float("inf")), None)
            else:
                self._events.put(("ready", None))
                messages = self.process.stdout
            for line in messages:
                if not line.strip():
                    continue
                value = json.loads(line)
                if not isinstance(value, dict):
                    raise ProtocolError("JSON-RPC message is not an object")
                self._events.put(("message", value))
        except AdapterError as exc:
            self._events.put(("error", exc))
        except TimeoutError:
            self._events.put(("error", AdapterError(EXIT_HANDSHAKE, "handshake", "transport handshake timeout expired")))
        except (ProtocolError, ValueError, UnicodeError) as exc:
            self._events.put(("malformed", {"error": str(exc)}))
        except (EOFError, OSError):
            pass
        finally:
            self._events.put(("eof", None))

    def _read_stderr(self) -> None:
        assert self.process is not None and self.process.stderr is not None
        for line in self.process.stderr:
            if sum(map(len, self._stderr)) < 16_384:
                self._stderr.append(line.decode("utf-8", errors="replace"))

    def _stderr_text(self) -> str:
        return "".join(self._stderr).strip()

    @staticmethod
    def _id_key(value: Any) -> tuple[str, Any]:
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            raise AdapterError(EXIT_PROTOCOL, "protocol", "request id must be an integer or string")
        return ("int" if isinstance(value, int) else "str", value)

    def _send(
        self,
        message: Mapping[str, Any],
        *,
        deadline: float,
        phase: str,
        timeout_exit: int,
    ) -> None:
        text = json.dumps(message, separators=(",", ":"))
        if self.transport == "websocket":
            self._write_context.phase, self._write_context.code = phase, timeout_exit
            try:
                self._websocket.send_text(text, deadline)
            except TimeoutError as exc:
                raise AdapterError(timeout_exit, phase, f"{phase} timeout expired while framing") from exc
            except ProtocolError as exc:
                raise AdapterError(EXIT_PROTOCOL, phase, str(exc)) from exc
            except EOFError as exc:
                raise AdapterError(EXIT_EOF, "transport", str(exc)) from exc
            finally:
                del self._write_context.phase, self._write_context.code
        else:
            self._write_bytes((text + "\n").encode("utf-8"), deadline=deadline,
                              phase=phase, timeout_exit=timeout_exit)

    def _write_bytes(self, payload: bytes, *, deadline: float, phase: str, timeout_exit: int) -> None:
        if self.process is None or self.process.stdin is None:
            raise AdapterError(EXIT_CONNECT, "connect", "App Server proxy is not connected")
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not self._write_lock.acquire(timeout=remaining):
            raise AdapterError(timeout_exit, phase, f"{phase} timeout expired while writing")
        try:
            fd = self.process.stdin.fileno()
            offset = 0
            while offset < len(payload):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AdapterError(timeout_exit, phase, f"{phase} timeout expired while writing")
                _, writable, _ = select.select([], [fd], [], remaining)
                if not writable:
                    raise AdapterError(timeout_exit, phase, f"{phase} timeout expired while writing")
                try:
                    offset += os.write(fd, payload[offset:])
                except BlockingIOError:
                    continue
                except OSError as exc:
                    raise AdapterError(EXIT_EOF, "transport", "App Server proxy closed its input") from exc
        finally:
            self._write_lock.release()

    def notify(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> None:
        duration = self.timeouts.request if timeout is None else timeout
        self._send(
            {"method": method, "params": dict(params or {})},
            deadline=time.monotonic() + duration,
            phase="request",
            timeout_exit=EXIT_REQUEST_TIMEOUT,
        )

    @staticmethod
    def _invoke_callback(
        callback: Callable[..., Any],
        args: tuple[Any, ...],
        *,
        timeout: float,
        phase: str,
        timeout_exit: int,
    ) -> Any:
        completed: queue.Queue[tuple[str, Any]] = queue.Queue(maxsize=1)

        def run() -> None:
            try:
                completed.put(("result", callback(*args)))
            except BaseException as exc:
                completed.put(("error", exc))

        threading.Thread(target=run, name="codex-app-server-callback", daemon=True).start()
        try:
            kind, value = completed.get(timeout=max(0.0, timeout))
        except queue.Empty as exc:
            raise AdapterError(timeout_exit, phase, f"{phase} timeout expired in caller callback") from exc
        if kind == "error":
            raise value
        return value

    def _reply_to_server_request(
        self,
        message: Mapping[str, Any],
        *,
        deadline: float,
        phase: str,
        timeout_exit: int,
    ) -> None:
        request_id = message["id"]
        self._id_key(request_id)
        method = message.get("method")
        params = message.get("params", {})
        if not isinstance(method, str) or not isinstance(params, dict):
            raise AdapterError(EXIT_PROTOCOL, "protocol", "malformed server request")
        if method not in SUPPORTED_SERVER_REQUESTS or self.server_request_callback is None:
            self._send(
                {
                    "id": request_id,
                    "error": {
                        "code": -32601,
                        "message": f"client has no handler for server request: {method}",
                    },
                },
                deadline=deadline,
                phase=phase,
                timeout_exit=timeout_exit,
            )
            raise AdapterError(
                EXIT_SERVER_REQUEST,
                "server-request",
                f"server request requires an explicit caller callback: {method}",
            )
        try:
            result = self._invoke_callback(
                self.server_request_callback,
                (method, params),
                timeout=deadline - time.monotonic(),
                phase=phase,
                timeout_exit=timeout_exit,
            )
        except AdapterError:
            raise
        except Exception as exc:
            self._send(
                {
                    "id": request_id,
                    "error": {"code": -32603, "message": f"caller callback failed: {exc}"},
                },
                deadline=deadline,
                phase=phase,
                timeout_exit=timeout_exit,
            )
            raise AdapterError(
                EXIT_SERVER_REQUEST,
                "server-request",
                f"caller callback failed for {method}: {exc}",
            ) from exc
        self._send(
            {"id": request_id, "result": result},
            deadline=deadline,
            phase=phase,
            timeout_exit=timeout_exit,
        )

    def _wait_for_response(
        self,
        request_id: int | str,
        *,
        phase: str,
        deadline: float,
        timeout_exit: int,
    ) -> Any:
        expected = self._id_key(request_id)
        last_activity = time.monotonic()
        while True:
            now = time.monotonic()
            hard_remaining = deadline - now
            idle_remaining = self.timeouts.inactivity - (now - last_activity)
            if hard_remaining <= 0:
                raise AdapterError(timeout_exit, phase, f"{phase} timeout expired")
            if idle_remaining <= 0:
                raise AdapterError(
                    EXIT_INACTIVITY_TIMEOUT,
                    "inactivity",
                    f"no App Server activity while waiting for {phase}",
                )
            try:
                event, value = self._events.get(timeout=min(hard_remaining, idle_remaining))
            except queue.Empty:
                continue
            if event == "error":
                raise value
            if event == "malformed":
                raise AdapterError(EXIT_PROTOCOL, "protocol", "malformed JSON from App Server", details=value)
            if event == "eof":
                reason = self._stderr_text()
                raise AdapterError(
                    EXIT_EOF,
                    "transport",
                    "App Server proxy exited before replying" + (f": {reason}" if reason else ""),
                )
            last_activity = time.monotonic()
            message = value
            if "method" in message:
                if "id" in message:
                    callback_deadline = min(deadline, last_activity + self.timeouts.inactivity)
                    callback_exit = (
                        timeout_exit
                        if deadline <= last_activity + self.timeouts.inactivity
                        else EXIT_INACTIVITY_TIMEOUT
                    )
                    self._reply_to_server_request(
                        message,
                        deadline=callback_deadline,
                        phase=phase if callback_exit == timeout_exit else "inactivity",
                        timeout_exit=callback_exit,
                    )
                else:
                    method = message.get("method")
                    params = message.get("params", {})
                    if not isinstance(method, str) or not isinstance(params, dict):
                        raise AdapterError(EXIT_PROTOCOL, "protocol", "malformed server notification")
                    self.notifications.append(dict(message))
                    if self.notification_callback is not None:
                        callback_deadline = min(deadline, last_activity + self.timeouts.inactivity)
                        callback_exit = (
                            timeout_exit
                            if deadline <= last_activity + self.timeouts.inactivity
                            else EXIT_INACTIVITY_TIMEOUT
                        )
                        try:
                            self._invoke_callback(
                                self.notification_callback,
                                (method, params),
                                timeout=callback_deadline - time.monotonic(),
                                phase=phase if callback_exit == timeout_exit else "inactivity",
                                timeout_exit=callback_exit,
                            )
                        except AdapterError:
                            raise
                        except Exception as exc:
                            raise AdapterError(
                                EXIT_SERVER_REQUEST,
                                "notification-callback",
                                f"caller notification callback failed for {method}: {exc}",
                            ) from exc
                continue
            if "id" not in message or not ({"result", "error"} & message.keys()):
                raise AdapterError(EXIT_PROTOCOL, "protocol", "unrecognized App Server message")
            actual = self._id_key(message["id"])
            if actual != expected:
                raise AdapterError(
                    EXIT_PROTOCOL,
                    "protocol",
                    f"mismatched response id: expected {request_id!r}, received {message['id']!r}",
                )
            if "error" in message:
                error = message["error"]
                raise AdapterError(
                    EXIT_SERVER_ERROR,
                    phase,
                    "App Server returned a JSON-RPC error",
                    details=error,
                )
            return message.get("result")

    def request(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        request_id: int | str | None = None,
        timeout: float | None = None,
    ) -> Any:
        if method != "initialize" and not self.initialized:
            raise AdapterError(EXIT_HANDSHAKE, "handshake", "client is not initialized")
        if request_id is None:
            request_id = self._next_id
            self._next_id += 1
        self._id_key(request_id)
        duration = self.timeouts.request if timeout is None else timeout
        if duration <= 0:
            raise AdapterError(EXIT_USAGE, "usage", "request timeout must be positive")
        deadline = time.monotonic() + duration
        self._send(
            {"id": request_id, "method": method, "params": dict(params or {})},
            deadline=deadline,
            phase="request",
            timeout_exit=EXIT_REQUEST_TIMEOUT,
        )
        return self._wait_for_response(
            request_id,
            phase="request",
            deadline=deadline,
            timeout_exit=EXIT_REQUEST_TIMEOUT,
        )

    def initialize(self, *, experimental: bool = False) -> dict[str, Any]:
        if self.process is None:
            self.connect()
        request_id = self._next_id
        self._next_id += 1
        deadline = time.monotonic() + self.timeouts.handshake
        self._handshake_deadline = deadline
        assert self._reader is not None
        self._reader.start()
        try:
            event, value = self._events.get(timeout=max(0, deadline - time.monotonic()))
        except queue.Empty:
            raise AdapterError(EXIT_HANDSHAKE, "handshake", "transport handshake timeout expired")
        if event == "error":
            raise value
        if event == "malformed":
            raise AdapterError(EXIT_PROTOCOL, "handshake", "invalid WebSocket upgrade", details=value)
        if event != "ready":
            raise AdapterError(EXIT_EOF, "handshake", "App Server transport did not become ready")
        self._send(
            {
                "id": request_id,
                "method": "initialize",
                "params": {
                    "clientInfo": {"name": ns.current().client_name, "version": "1"},
                    "capabilities": {"experimentalApi": True} if experimental else {},
                },
            },
            deadline=deadline,
            phase="handshake",
            timeout_exit=EXIT_HANDSHAKE,
        )
        result = self._wait_for_response(
            request_id,
            phase="handshake",
            deadline=deadline,
            timeout_exit=EXIT_HANDSHAKE,
        )
        if not isinstance(result, dict):
            raise AdapterError(EXIT_PROTOCOL, "handshake", "initialize result must be an object")
        advertised_protocol = result.get("protocolVersion")
        if advertised_protocol is not None and advertised_protocol != PROTOCOL_VERSION:
            raise AdapterError(
                EXIT_PROTOCOL,
                "handshake",
                f"protocol version mismatch: client={PROTOCOL_VERSION}, server={advertised_protocol}",
            )
        missing = [key for key in ("userAgent", "codexHome", "platformFamily", "platformOs") if key not in result]
        if missing:
            raise AdapterError(
                EXIT_PROTOCOL,
                "handshake",
                f"initialize result is missing runtime facts: {', '.join(missing)}",
            )
        self.runtime_facts = {
            "userAgent": result["userAgent"],
            "codexHome": result["codexHome"],
            "platform": {"family": result["platformFamily"], "os": result["platformOs"]},
            "transportEndpoint": self.transport_endpoint,
        }
        self._send(
            {"method": "initialized", "params": {}},
            deadline=deadline,
            phase="handshake",
            timeout_exit=EXIT_HANDSHAKE,
        )
        self.initialized = True
        return dict(result)

    def thread_start(self, params: Mapping[str, Any] | None = None) -> Any:
        return self.request("thread/start", params)

    def thread_read(self, thread_id: str, *, include_turns: bool = False) -> Any:
        return self.request("thread/read", {"threadId": thread_id, "includeTurns": include_turns})

    def thread_list(self, params: Mapping[str, Any] | None = None) -> Any:
        return self.request("thread/list", params)

    def turn_start(self, thread_id: str, input_items: Sequence[Mapping[str, Any]], **options: Any) -> Any:
        params = {"threadId": thread_id, "input": list(input_items), **options}
        return self.request("turn/start", params)

    def close(self) -> None:
        process = self.process
        if process is None:
            return
        if process.stdin is not None:
            try:
                process.stdin.close()
            except OSError:
                pass
        try:
            process.wait(timeout=self.timeouts.terminate)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=self.timeouts.terminate)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait(timeout=self.timeouts.terminate)
        finally:
            for reader in (self._reader, self._stderr_reader):
                if reader is not None and reader.ident is not None:
                    reader.join(timeout=self.timeouts.terminate)
            for stream in (process.stdout, process.stderr):
                if stream is not None:
                    stream.close()
            self.process = None

