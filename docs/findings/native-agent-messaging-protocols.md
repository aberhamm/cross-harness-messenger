> **Provenance.** Imported from `docs/findings/native-agent-messaging-protocols.md` in https://github.com/aberhamm/cctrl at commit 39e5fe5 (MIT),
> where it was written as investigation notes for cctrl's bridge. Edited for this repository: cctrl-specific sections,
> internal paths, private machine names and local thread ids were removed. The notes have since been updated in this repository
> (verification notes, Windows, OMP). They are pinned to Claude Code 2.1.325 and Codex 0.167.0. Re-verify them before relying on them for a newer build.

# Claude Code and Codex messaging protocols

Investigated 2026-11-16. These are version-pinned findings for bridge
design, not a declaration that undocumented provider interfaces are stable.
For how this repository uses them, see [PROTOCOL.md](../PROTOCOL.md) and
[operating.md](../operating.md).

Claude Code exposes a local protocol for independently launched sessions.
Codex's native subagent mailbox belongs to a runtime's agent tree; external
clients use App Server or desktop host tools. Its native queue API is distinct
from the inter-agent mailbox. Completing native request/reply needs more than
writing a prompt to either transport.

## Read only what you need

Baseline: Claude Code `2.1.325` and Codex `0.167.0`.
Protocol implementation findings are static/source-derived. The original phase
verified only the existing Codex daemon handshake live.
A subsequent isolated installed-Claude smoke verified native ingress/turn wakeup;
expired authentication blocked Claude model-driven outbound messages and replies.
A subsequent isolated Codex smoke verified queued input, exact client correlation,
queue consumption and a completed model answer in an owned test thread.
A later live test passed both model-driven directions with correlated replies
and all four explicit ACK receipts; see the
[round-trip record](native-agent-messaging-evidence.md#live-bidirectional-reply-and-receipt-test).
See [verification scope](native-agent-messaging-evidence.md#evidence-and-verification-scope) before relying on a
runtime or compatibility claim.

| Your question | Read next | Enough for this task |
|---|---|---|
| Which provider surface can reach another session? | [Protocol map](#protocol-map) | Compare scope and transport |
| How would a Claude native adapter send and receive? | [Claude protocol](native-agent-messaging-claude.md) | Discovery, framing, authority, and reverse receipts |
| How would a Codex adapter address a thread? | [Codex protocols](native-agent-messaging-codex.md) | Internal collaboration versus external input and desktop tools |
| How does an OMP session receive a message? | [OMP reference](native-agent-messaging-omp.md) | Extension lifecycle, identity, delivery, registry and security |
| How was a claim established or how can I refresh it? | [Verification scope](native-agent-messaging-evidence.md#evidence-and-verification-scope), [refresh procedure](native-agent-messaging-evidence.md#refreshing-the-findings), [sources](native-agent-messaging-evidence.md#source-and-evidence-references) | Version identities, limits, source offsets, and Evidence IDs |

## Protocol map

| Surface | Transport and addressing | Boundary |
|---|---|---|
| Claude independent sessions | UTF-8 JSONL; Unix socket on macOS/Linux, named pipe on Windows; registry-selected endpoint | Local cross-session input, status notifications, and replies |
| Claude teammates | Locked JSON-array inbox files, or a storage-provider path | Team mailbox; separate from the independent-session socket |
| Codex collaboration | Rust calls, operation queues, and an in-memory mailbox; runtime registry IDs/agent paths | Root agent and its subagents, not an external process mailbox |
| Codex App Server | JSON-RPC-style requests over supported stdio/Unix/WebSocket transports; thread IDs | External thread/turn input through the owning server |
| Codex desktop app tools | Length-prefixed JSON-RPC 2.0 over a local pipe; dynamic host tool calls | Desktop cross-chat tools, separate from App Server |
| OMP extension | Extension-published local endpoint (named pipe on Windows, Unix socket elsewhere), secret required on every request; `pi.sendUserMessage` | Local delivery into one OMP session; see [OMP reference](native-agent-messaging-omp.md) |

## Delivery facts that shape the bridge

- A Claude independent-session frame is `{"type":"user","message":{"role":"user","content":"..."}}`. A frame without a permission class
  is why a sender should avoid bypass or unknown recipients; adding the class alone would not establish delivery or sender authority.
- A Codex submission that is lost in flight must not be blindly replayed. Reconcile against user-message history or the queue list by
  client id. The server has no atomic start-only-if-idle operation, so a preflight idle check can race with new app input; strict ordering
  is not guaranteed.
- Native replies need a persistent, verified callback endpoint, and claimed native identity is never treated as authority.
- Keep held, refused, deferred and ambiguous outcomes separate from delivered ones.

Native submitted records completed socket write, not native admission ACK;
queued proves Codex queue acceptance. Neither establishes explicit handling. Ordinary Claude
immediate admission sends no positive delivery receipt; its native delivered
status reports held-message release. Bridge received/replied stages require an
explicit recipient action. Ambiguous native submissions must not be replayed or
sent through fallback. Current implementation and live verification evidence
must be checked separately; the original read-only investigation and ingress
smoke did not establish a complete round trip. A later live test did establish
both model-driven directions, correlated replies, and explicit ACK receipts in
the tested macOS configuration.

The bridge supports sends among Claude, Codex and OMP sessions (actors `claude:`, `codex:` and `omp:`). OMP sessions receive through the chm extension, which
injects the message with `sendUserMessage`; see the [OMP reference](native-agent-messaging-omp.md). Claude→Claude
uses actual native tools to preserve provider admission context; bridge sends
reject it before submission, and Claude actor proxies refuse raw native ingress.
Codex→Claude messages declare conservative prompting provenance, so a bypass
recipient may hold them. No spoofed mode or admission override is used.
