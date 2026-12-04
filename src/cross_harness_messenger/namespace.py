"""Wire and identity naming, environment names and state paths.

The namespace is the text that appears on the wire (message header, receipt
prefix), in endpoint and registry names, and in the UUID salt of fallback ids.
chm writes its own namespace and parses every known one, so a mixed fleet
interoperates.
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from typing import Mapping, Optional

DEFAULT = "chm"
LEGACY = "cctrl"
KNOWN = (DEFAULT, LEGACY)
_NAME = re.compile(r"[a-z][a-z0-9]{0,15}")


class Namespace:
    """Naming for one deployment. `cli` is the command shown in hints."""

    def __init__(self, name: str = DEFAULT, cli: Optional[str] = None) -> None:
        if not _NAME.fullmatch(name or ""):
            raise ValueError("namespace must be 1..16 lowercase letters or digits, starting with a letter")
        self.name = name
        self.cli = cli or ("cctrl bridge" if name == LEGACY else name)

    @property
    def receipt_prefix(self) -> str:
        return f"[{self.name}-bridge receipt "

    @property
    def header_prefix(self) -> str:
        return f"[{self.name}-bridge message="

    @property
    def registry_prefix(self) -> str:
        return f"{self.name}-bridge-"

    @property
    def endpoint_prefix(self) -> str:
        return f"{self.name}-"

    @property
    def fallback_salt(self) -> str:
        return f"{self.name}-mailbox-fallback"

    @property
    def client_name(self) -> str:
        return self.name

    @property
    def legacy_env(self) -> bool:
        """Only a cctrl-namespace deployment reads CCTRL_* variables."""
        return self.name == LEGACY

    def state_root(self, environ: Optional[Mapping[str, str]] = None) -> Path:
        env = os.environ if environ is None else environ
        explicit = env.get("CHM_STATE_DIR") or (env.get("CCTRL_NATIVE_BRIDGE_DIR") if self.legacy_env else None)
        if explicit:
            return Path(explicit)
        if self.legacy_env:
            return Path.home() / ".local/state/cctrl/native-bridge"
        base = env.get("XDG_STATE_HOME")
        if not base and sys.platform == "win32":
            base = env.get("LOCALAPPDATA")
        base = base or str(Path.home() / ".local/state")
        return Path(base) / "chm"


_current = Namespace(os.environ.get("CHM_NAMESPACE") or DEFAULT, os.environ.get("CHM_CLI") or None)


def current() -> Namespace:
    return _current


def configure(name: Optional[str] = None, cli: Optional[str] = None) -> Namespace:
    """Set the process-wide namespace. None keeps the current value."""
    global _current
    same = name is None or name == _current.name
    _current = Namespace(name or _current.name, cli or (_current.cli if same else None))
    return _current


def env_get(name: str, default: Optional[str] = None, environ: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """CHM_<name>, then CCTRL_<name> when the namespace is cctrl."""
    env = os.environ if environ is None else environ
    value = env.get("CHM_" + name)
    if value is None and _current.legacy_env:
        value = env.get("CCTRL_" + name)
    return default if value is None else value


def known_receipt_prefixes() -> tuple:
    return tuple(f"[{n}-bridge receipt " for n in KNOWN)


def is_receipt(text: object) -> bool:
    return isinstance(text, str) and text.startswith(known_receipt_prefixes())


def is_registry_session(session_id: object) -> bool:
    return isinstance(session_id, str) and session_id.startswith(tuple(f"{n}-bridge-" for n in KNOWN))


def is_endpoint_name(name: object) -> bool:
    return isinstance(name, str) and name.startswith(tuple(f"{n}-" for n in KNOWN))
