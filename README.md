# cross-harness-messenger (chm)

Reliable, auditable, admission-gated messaging between Claude Code and Codex sessions.

Status: pre-release (0.x). Local machine only. Not yet published.

## What it guarantees

- **At most once per id.** Every message has a client-supplied or generated UUID. Sending the same id again returns the existing ledger row and delivers nothing new. Reusing an id with different content is refused.
- **Never silently lost.** A message is written to a SQLite ledger before any delivery is attempted. From then on it has a status you can read with `chm status ID` and a per-message event history. A message that did not go through ends as `failed`, `refused`, `denied`, `expired`, `dropped` or `lost`, or is parked as `held` or `ambiguous`. It never just disappears.
- **Ambiguous outcomes reconciled, never resent blind.** If a send may or may not have landed (a crash, a timeout, a lost reply), the row is marked `ambiguous` or stays `submitting`. chm never replays it on its own. `chm status ID --reconcile` looks the message up in the Codex queue by client id, read-only.
- **Admission-gated.** Claude's own approval check can hold a message. A Codex recipient decides whether it can be steered into a running turn (default off), with an allow-list of senders, a rate limit and an age limit.

What these guarantees do not cover: whether the recipient read, understood or acted on a message. Delivery is never treated as handling. Only an explicit `chm ack` or `chm reply` from the recipient marks a message handled.

## How it compares

Confirmed by reading the competitors' source on 2026-11-20 (raysonmeng/agent-bridge at `0244dfa`, EthanSK/agent-bridge at `49726e3`). Neither was run. Both are good projects with features chm does not have (see "Where it is weaker").

| | cross-harness-messenger | raysonmeng/agent-bridge | EthanSK/agent-bridge |
|---|---|---|---|
| Same-id retry dedupe | Durable (SQLite, keyed by message id) | In memory, 20-minute tombstone; lost on daemon restart | Durable (fsync'd per-id files) |
| Ambiguous send | Recorded as `ambiguous`, reconciled against the Codex queue by client id, never resent blind | Steer failure releases the key for a retry | Dead-lettered, never resent (at-most-once) |
| Audit trail | One SQLite ledger with per-message event history | Logs | JSONL logs and tombstone files |
| Queue overflow | No message queue that drops: messages live in the ledger. One in-memory queue of 256 holds incoming Claude status frames only; when full, the frame is dropped and counted as an endpoint error | Drops oldest past 100 (local) / 1000 (broker) | Not checked |
| Codex `turn/steer` | Yes; the recipient opts in, with a sender allow-list and a rate limit | Yes | Yes, only into bridge-started turns |
| Protocol versioning | Daemon protocol number plus a capability list | Single contract integer | None found |
| Claude delivery | Claude Code's native cross-session socket | MCP channel push | MCP channel push plus 2-second polling |
| Runtime | Python 3.9+, standard library only | Bun | Node 18 plus the MCP SDK |
| Cross-machine | No | Yes (broker rooms) | Yes (SSH) |
| License | MIT | MIT | Apache-2.0 plus Commons Clause (source-available) |

## Where it is weaker

- **Local machine only.** No network transport, no cross-machine messaging.
- **Claude Code and Codex only.** No other agent.
- **Depends on an undocumented Claude socket.** Claude delivery uses Claude Code's cross-session socket protocol, which is not a documented public interface. chm is pinned to the versions it was tested on: Claude Code 2.1.325 and Codex 0.167.0. `chm doctor` fails on an older version and flags a newer one for re-checking. A Claude update can break delivery until chm is updated.
- **Codex steering reaches app threads only.** `--steer` works on a Codex thread loaded in the shared App Server. A tmux or CLI Codex always queues.
- **Control frames can drop.** See the queue overflow row above. A dropped Claude status frame means a row can stay at an older status; the message itself is safe in the ledger.

## Architecture

```mermaid
flowchart LR
    subgraph sender["Sender session"]
        CLI["chm CLI / chm mcp"]
        D1["bridge daemon"]
    end
    L[("SQLite ledger<br/>messages, events,<br/>receipt attempts,<br/>protocol, steer policy")]
    subgraph rcv["Recipient"]
        CL["Claude Code<br/>native cross-session socket"]
        CX["Codex App Server<br/>thread/queue/add, turn/steer"]
    end
    CLI -- "unix socket RPC" --> D1
    D1 -- "write before send" --> L
    D1 -- "send frame" --> CL
    D1 -- "queue or steer" --> CX
    CL -. "held / released / refused status" .-> D1
    D1 -. "receipt on ack" .-> CX
```

One daemon runs per enabled session (`chm enable`). The CLI never sends on the native socket itself: it asks its own daemon, which writes the ledger row first. Details are in [docs/PROTOCOL.md](docs/PROTOCOL.md).

## Install

Pre-release: the repository is not public yet, so this works only once it is.

```sh
pipx install git+https://github.com/aberhamm/cross-harness-messenger
```

PyPI (`pipx install cross-harness-messenger`) comes later. Requires Python 3.9 or newer. There are no runtime dependencies.

## Windows

```powershell
pip install git+https://github.com/aberhamm/cross-harness-messenger
chm --help
chm doctor
```

The package installs and imports on Windows, and CI runs its portable tests on `windows-latest`.

- **Works:** `chm --help`, `chm doctor`, and read-only `chm sessions`; importing the library; the wire format and WebSocket framing; and portable tests.
- **Does not work:** bridge verbs (`enable`, `send`, `reply`, `ack`, `status`, `list`, `inbox`, `policy`, `retire`, `stop`, and `chm mcp` tool calls). They print a one-line `unsupported-platform` JSON error and exit 1. Run the bridge on macOS or Linux. WSL does not bridge native Windows sessions: its Unix sockets cannot reach native `claude.exe` named pipes or validate Windows PIDs.
- **Not run on Windows:** POSIX-only tests and the crash-and-retry demo.
- State directory on Windows: `%LOCALAPPDATA%\chm` (override with `CHM_STATE_DIR`).

## Discover sessions

`chm sessions` gives a read-only overview of Claude Code and OMP sessions on Windows, macOS, or Linux. It never connects to a session or reads peer keys. The default is a compact table; JSON output follows the fleet-v2 row shape so another control plane can consume it.

```sh
chm sessions
chm sessions --json
chm sessions --json --days 30 --claude-bin /path/to/claude --omp-bin /path/to/omp
```

Claude discovery merges `claude agents --json --all` with its PID registry, validating registry rows against process start identity. OMP discovery checks recent transcript and terminal breadcrumbs against `omp session lease`, and uses Collab status where available. The default transcript window is 14 days; `--all` also includes ended OMP candidates. A missing or failed provider is reported in `warnings` while the other provider still returns rows. `CLAUDE_CONFIG_DIR` selects the Claude root; `CHM_OMP_DIR` selects the OMP root.

## Five-minute quick-start

**Not yet validated live.** These steps are written from the code and the findings docs. They have not been run end to end on real Claude and Codex sessions. The demo below is the part that has been run.

Needs macOS, Claude Code 2.1.325 or newer, and Codex 0.167.0 or newer with a thread that runs on the shared App Server (a tmux or CLI Codex target always queues and is never steered).

1. Check your setup: `chm doctor`. Fix any `fail` line.
2. In the Claude session's terminal, register the tools once: `claude mcp add chm -- chm mcp`. In Codex: `codex mcp add chm -- chm mcp`.
3. In each session, ask the agent to run `chm enable` (or call the `native_enable` tool). It must run inside the session, so the daemon inherits the session id (`CLAUDE_CODE_SESSION_ID` or `CODEX_THREAD_ID`).
4. `chm list` shows both actors, for example `claude:<session id>` and `codex:<thread id>`.
5. From Codex, send to Claude: `chm send claude:<session id> --id "$(uuidgen)" -- "hello"`. Claude may hold it for approval, depending on its `crossSessionInbound` setting.
6. Claude replies with `chm reply <message id> -- "hi back"`. `chm status <message id>` shows the event history.
7. Retry step 5 with the same `--id`. It returns the same record and delivers nothing twice.

## Demo: crash, restart, retry

`demo/crash_retry.py` needs no network, accounts or real sessions. It starts the daemon against a fake Codex App Server that accepts the message and then stalls, kills the daemon with `kill -9` mid-delivery, restarts it, retries the same id and reconciles. It exits non-zero on any duplicate or missing message, and CI runs it.

```sh
python3 demo/crash_retry.py
```

Output from a run on macOS:

```text
[1] start the sender's bridge daemon
    ok: daemon is up (pid 76491)

[2] send 7d1f0c2e-5b7a-4c1e-9a53-2f6e8b9d4a10 to codex:demo-thread; the fake App Server will queue it and then stall
    ledger so far: persisted -> submitting
    ok: the ledger says 'submitting'; no receipt has come back

[3] kill -9 the daemon in the middle of the delivery (and the fake proxy it spawned)
    ok: daemon 76491 is dead
    ok: the first send failed, so the client does not know the outcome

[4] restart the daemon and retry with the same id
    ok: a new daemon is running (pid 77031)
    ok: the retry returns the existing record for that id
    ok: the retry did not deliver anything new

[5] reconcile against the provider (read-only lookup by message id)
    reconciliation: {"classification": "accepted", "client_id": "7d1f0c2e-5b7a-4c1e-9a53-2f6e8b9d4a10", "queued_submission_id": "queued-7d1f0c2e-5b7a-4c1e-9a53-2f6e8b9d4a10", "status": "queued", "thread_id": "demo-thread"}
    ok: Codex reports exactly one queue item for this id

[6] the ledger
    1. persisted
    2. submitting
    3. queued
    ok: the ledger recorded the attempt before the crash
    ok: there is exactly one submitting event (never resent blind)
    ok: the fake App Server holds exactly 1 queued item for the id

PASS: crash, restart, retry: 1 delivery, 0 duplicates.
```

## Limitations

- Local machine only; Claude Code and Codex only; macOS is the supported platform.
- **Linux:** the CI matrix includes ubuntu-latest, but it has not run yet, and the Claude transport has only been read for Linux portability, not run. Linux is not yet supported. Process identity uses `ps -o lstart=`, which needs procps `ps` (not BusyBox).
- Windows: the bridge does not run there yet; see [Windows](#windows).
- The Claude transport relies on an undocumented, version-pinned socket protocol. See `chm doctor` and [docs/findings/](docs/findings/).
- Python 3.9 is the floor. Tests have run on 3.9.6 and 3.15.2 locally; CI will add 3.13.
- Messages are limited to 512 KiB of UTF-8 text; a native frame to Claude is limited to 1 MiB.
- No hooks are installed and no config file is read. Setup is the two `mcp add` commands above.

## More

- [docs/PROTOCOL.md](docs/PROTOCOL.md): the daemon protocol, ledger states and retry rules.
- [docs/operating.md](docs/operating.md): state directories, environment variables, doctor, policy, retire and stop.
- [docs/bridge-daemon-migration.md](docs/bridge-daemon-migration.md): upgrading a running daemon.
- [docs/findings/](docs/findings/): the provider findings the transports are built on.
- [PROVENANCE.md](PROVENANCE.md): where the code came from.

## License

MIT. See [LICENSE](LICENSE).
