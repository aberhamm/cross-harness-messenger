"""A file-backed FallbackRouter for tests. Load with CHM_FALLBACK=fake_router:FakeRouter.

State lives in $FAKE_ROUTER_DIR: peers.json maps a Claude session id to the list
of peers that back it, and messages.jsonl records every send.
"""
import json
import os
from pathlib import Path
import uuid

from cross_harness_messenger.adapters import RouteRefused, UnknownOutcome


class FakeRouter:
    outbox_hint = "the fake outbox"
    reply_hint = "reply through the fake outbox"

    def __init__(self, root=None):
        self.root = Path(root) if root else (Path(os.environ["FAKE_ROUTER_DIR"]) if os.environ.get("FAKE_ROUTER_DIR") else None)

    def _path(self, name):
        if self.root is None:
            raise RuntimeError("FakeRouter has no root: set FAKE_ROUTER_DIR")
        return self.root / name

    def register(self, session, peer):
        self.root.mkdir(parents=True, exist_ok=True)
        path = self._path("peers.json")
        peers = json.loads(path.read_text()) if path.exists() else {}
        peers.setdefault(session, []).append(peer)
        path.write_text(json.dumps(peers))

    def messages(self):
        path = self._path("messages.jsonl")
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]

    def resolve(self, recipient_session):
        path = self._path("peers.json")
        peers = json.loads(path.read_text()).get(recipient_session, []) if path.exists() else []
        if not peers:
            raise RouteRefused(f"no live Claude process backs claude:{recipient_session}")
        if len(peers) > 1:
            raise RouteRefused(f"ambiguous: {len(peers)} peers back claude:{recipient_session}")
        return peers[0]

    def send(self, handle, body):
        mode = self._path("mode")
        if mode.exists() and mode.read_text().strip() == "unknown":
            raise UnknownOutcome("the fake write may or may not have landed")
        self.root.mkdir(parents=True, exist_ok=True)
        item = {"id": str(uuid.uuid4()), "to": handle, "body": body}
        with self._path("messages.jsonl").open("a") as handle_file:
            handle_file.write(json.dumps(item) + "\n")
        return {"id": item["id"]}
