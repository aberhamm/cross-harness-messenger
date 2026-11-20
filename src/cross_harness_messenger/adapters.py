"""Pluggable fallback delivery.

Native delivery is the only built-in path. A FallbackRouter is an optional
second path used only when native delivery was impossible before anything was
sent. The ledger states, the derived fallback id and the no-double-write rule
live in the core, so they do not depend on the router.
"""
from __future__ import annotations

import importlib
import os
from typing import Any, Dict, Optional

try:
    from typing import Protocol, runtime_checkable
except ImportError:  # pragma: no cover
    from typing_extensions import Protocol, runtime_checkable  # type: ignore


class RouteRefused(ValueError):
    """The fallback cannot take this message; nothing was written."""
    code = "mailbox-route-refused"


class UnknownOutcome(RouteRefused):
    """The fallback write may or may not have happened; the ledger row must stay routing."""


@runtime_checkable
class FallbackRouter(Protocol):
    """A second delivery path for a Codex-to-Claude send that native could not make.

    `outbox_hint` names where a human checks whether an unconfirmed write landed.
    `reply_hint` tells a replier how to answer an item that went this way.
    """

    outbox_hint: str
    reply_hint: str

    def resolve(self, recipient_session: str) -> str:
        """Return an opaque handle for the recipient session, or raise RouteRefused."""

    def send(self, handle: str, body: str) -> Dict[str, Any]:
        """Write one item and return {"id": ...}. Raise UnknownOutcome when it may have written."""


class NoFallback:
    """The default: native delivery only."""

    outbox_hint = "no fallback is configured"
    reply_hint = "no fallback is configured"

    def resolve(self, recipient_session: str) -> str:
        raise RouteRefused(f"no fallback router is configured, so native delivery is the only path (claude:{recipient_session})")

    def send(self, handle: str, body: str) -> Dict[str, Any]:  # pragma: no cover - resolve always refuses first
        raise RouteRefused("no fallback router is configured")


_active: Any = NoFallback()


def get_fallback() -> Any:
    return _active


def set_fallback(router: Optional[Any]) -> Any:
    global _active
    _active = router if router is not None else NoFallback()
    return _active


def _check(router: Any, spec: str) -> Any:
    for attr in ("resolve", "send"):
        if not callable(getattr(router, attr, None)):
            raise ValueError(f"fallback {spec!r} is not a FallbackRouter: missing {attr}()")
    for attr in ("outbox_hint", "reply_hint"):
        if not isinstance(getattr(router, attr, None), str):
            raise ValueError(f"fallback {spec!r} is not a FallbackRouter: missing the {attr} string")
    return router


def _entry_point(name: str) -> Any:
    from importlib import metadata
    eps = metadata.entry_points()
    group = eps.select(group="chm.fallback") if hasattr(eps, "select") else eps.get("chm.fallback", [])
    for ep in group:
        if ep.name == name:
            return ep.load()
    return None


def load_fallback(spec: Optional[str]) -> Any:
    """Build a router from `module:Class`, the alias `cctrl`, or a `chm.fallback` entry-point name.

    An empty spec or `none` is NoFallback.
    """
    if not spec or spec == "none":
        return NoFallback()
    if spec == "cctrl":
        spec = "cross_harness_messenger.fallbacks.cctrl:CctrlMailboxFallback"
    if ":" in spec:
        module, _, attr = spec.partition(":")
        try:
            found = importlib.import_module(module)
        except ImportError as exc:
            raise ValueError(f"fallback {spec!r}: cannot import {module} ({exc})") from exc
        factory = getattr(found, attr, None)
        if factory is None:
            raise ValueError(f"fallback {spec!r}: {module} has no {attr}")
    else:
        factory = _entry_point(spec)
        if factory is None:
            raise ValueError(f"unknown fallback {spec!r}: use module:Class or register a chm.fallback entry point")
    return _check(factory() if callable(factory) else factory, spec)


def configure_fallback(spec: Optional[str] = None) -> Any:
    """--fallback wins, then CHM_FALLBACK. With neither, the active router is left alone."""
    chosen = spec if spec is not None else os.environ.get("CHM_FALLBACK")
    if chosen is None:
        return get_fallback()
    return set_fallback(load_fallback(chosen))
