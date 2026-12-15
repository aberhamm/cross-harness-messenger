# cross-harness-messenger (chm)

Reliable, auditable messaging between Claude Code, Codex and OMP sessions on one machine.

One session runs `chm send omp:<id> -- 'text'`; the other sees the message as a new prompt and answers with `chm reply`. Every message is written to a local SQLite ledger first, so you can always ask what happened to it.

> **Status:** pre-release (0.x). Local machine only. Source is on GitHub; not on PyPI yet. Codex sending and receiving is not supported on Windows (use macOS, Linux or WSL for the Codex side).

## Contents

1. [Quick start (Windows, OMP and Claude Code)](#quick-start-windows-omp-and-claude-code)
2. [Install](#install)
3. [Set up each harness](#set-up-each-harness)
4. [Everyday use](#everyday-use)
5. [Find sessions](#find-sessions)
6. [Troubleshooting](#troubleshooting)
7. [What it guarantees](#what-it-guarantees)
8. [How it compares](#how-it-compares)
9. [Architecture](#architecture)
10. [Demo: crash, restart, retry](#demo-crash-restart-retry)
11. [Limitations](#limitations)
12. [More documentation](#more-documentation)
13. [License](#license)

## Quick start (Windows, OMP and Claude Code)

The author has run this path by hand on Windows between an OMP session and a Claude Code session. CI does not exercise it live.

1. Install chm and check the setup:

   ```powershell
   pip install git+https://github.com/aberhamm/cross-harness-messenger
   chm doctor
   ```

2. Install the OMP extension, then restart your OMP sessions (see [OMP](#omp)):

   ```powershell
   chm omp install
   ```

3. List the sessions you can reach:

   ```powershell
   chm sessions
   ```

4. Send a message. Use the full session id; short prefixes are not resolved.

   ```powershell
   chm send claude:<session id> -- 'Hi! Could you send back a greeting?'
   ```

   The command prints a message `id` and a status such as `submitted` or `queued`.

5. The recipient sees the message with its id and the exact `chm reply` and `chm ack` commands to answer it. Its reply arrives in your session the same way.
6. Check on a message at any time with `chm status <id>`.

## Install

Requires Python 3.9 or newer and `git` on your PATH (the install commands fetch from GitHub). There are no runtime dependencies.

| Platform | Command |
|---|---|
| macOS, Linux | `pipx install git+https://github.com/aberhamm/cross-harness-messenger` |
| Windows (native Python) | `pip install git+https://github.com/aberhamm/cross-harness-messenger` |

The repository is public on GitHub but the package is not on PyPI yet, so `pipx install cross-harness-messenger` does not work. The installed package contains the CLI and the OMP extension (`chm omp install` puts the extension in place). `demo/` is not included, so clone the repository to run it.

After installing, run `chm doctor`. It checks Python, the `claude` and `codex` binaries, the state directory, the bridge daemon, the OMP extension registry, whether the installed OMP extension is current, and Claude's inbound setting, and prints a fix for each problem it finds.

### Windows notes

- **Works natively:** sending to `claude:` and `omp:` recipients, Claude replies and status frames, bridge control, `chm sessions`, `chm doctor`.
- **Not supported on Windows:** Codex, either sending to or receiving from `codex:` actors. The Codex transport is POSIX-only; use macOS, Linux or WSL for the Codex side.
- Claude's Windows wire protocol is undocumented and pinned to the builds the author verified live, Claude Code 2.1.336 and 2.1.346. On Windows, `chm doctor` fails a Claude version older than 2.1.336 and warns on any version other than 2.1.346.
- WSL cannot reach native Windows sessions; run chm with native Windows Python.
- State lives in `%LOCALAPPDATA%\chm` (override with `CHM_STATE_DIR`).

## Set up each harness

### OMP

OMP sessions receive messages through a small extension that opens an authenticated named pipe (Windows) or Unix socket for each top-level session.

The extension ships inside the package. Install it, or update it after upgrading chm:

```sh
chm omp install
```

It copies the packaged `chm.ts` to `~/.omp/agent/extensions/chm.ts` (or `<CHM_OMP_DIR>/agent/extensions/chm.ts`) and prints `installed`, `updated` or `unchanged`. Running it again changes nothing. `chm omp install --check` reports without writing and exits 1 when the extension is missing or out of date.

Then restart OMP. **Already-running sessions do not load a newly installed or updated extension**; resume each one with `omp --resume <session id>`. `chm doctor` lists running sessions that loaded an older build. For a one-off test from a clone, use `omp -e extensions/omp/chm.ts`.

When a message arrives:

| Recipient state | What happens | Status returned |
|---|---|---|
| Idle | The message starts a new turn | `submitted` |
| Busy | The message is queued as a follow-up and waits until the current turn ends; it never interrupts or steers | `queued` |

### Claude Code

Claude Code needs no plugin: chm delivers to its native cross-session inbox, and `chm send` starts the sender's bridge daemon on demand. Claude's own admission setting (`crossSessionInbound`) may hold a message until you approve it; `chm doctor` reports that setting.

To give Claude the chm tools over MCP, register them once in the Claude session's terminal:

```sh
claude mcp add chm -- chm mcp
```

Claude-to-Claude messages are refused; use Claude's own `SendMessage` between Claude sessions.

### Codex (macOS, Linux; not Windows)

Codex support is POSIX-only. It is not supported on Windows, either for sending to or receiving from Codex. Use macOS, Linux or WSL for this side.

Register the tools, then enable the bridge from inside the Codex session so the daemon inherits its thread id:

```sh
codex mcp add chm -- chm mcp
chm enable
```

Steering into a running turn (`--steer`) works only for Codex threads loaded in the shared App Server, and only when the recipient opts in with `chm policy --steer allow`. A tmux or CLI Codex always queues.

### Claude and Codex quick-start (macOS)

**Not yet validated live.** These steps are written from the code and the findings docs. They have not been run end to end on real Claude and Codex sessions. The [crash and retry demo](#demo-crash-restart-retry) is the part that has been run.

Needs macOS, Claude Code 2.1.325 or newer, and Codex 0.167.0 or newer with a thread that runs on the shared App Server (a tmux or CLI Codex target always queues and is never steered).

1. Check your setup: `chm doctor`. Fix any `fail` line.
2. In the Claude session's terminal, register the tools once: `claude mcp add chm -- chm mcp`. In Codex: `codex mcp add chm -- chm mcp`.
3. In each session, ask the agent to run `chm enable` (or call the `native_enable` tool). It must run inside the session, so the daemon inherits the session id (`CLAUDE_CODE_SESSION_ID` or `CODEX_THREAD_ID`).
4. `chm list` shows both actors, for example `claude:<session id>` and `codex:<thread id>`.
5. From Codex, send to Claude: `chm send claude:<session id> --id "$(uuidgen)" -- "hello"`. Claude may hold it for approval, depending on its `crossSessionInbound` setting.
6. Claude replies with `chm reply <message id> -- "hi back"`. `chm status <message id>` shows the event history.
7. Retry step 5 with the same `--id`. It returns the same record and delivers nothing twice.

## Everyday use

### Addresses

Every session is an actor written as `<provider>:<id>`:

| Provider | Address | Where the id comes from |
|---|---|---|
| Claude Code | `claude:<session id>` | `chm sessions` (`provider_task_id`) |
| OMP | `omp:<session id>` | `chm sessions` (`provider_task_id`) |
| Codex | `codex:<thread id>` | `chm list` |

Your own identity is detected from the session's environment. You never pass your own id.

### Commands you will use most

| Task | Command |
|---|---|
| Send a message | `chm send <address> -- 'text'` |
| Retry safely | `chm send <address> --id <same uuid> -- 'text'` |
| Answer a message (also marks it handled) | `chm reply <message id> -- 'text'` |
| Mark handled without answering | `chm ack <message id>` |
| See what happened to a message | `chm status <message id>` |
| Messages that need attention | `chm inbox` (`--view stranded` or `--view history` for more) |
| Find sessions | `chm sessions` |
| Check the setup | `chm doctor` |
| Install or update the OMP extension | `chm omp install` |

Single-quote message bodies in a shell so `$` and `"` survive. Most verbs print JSON by default and `--json` is accepted; `chm doctor`, `chm sessions`, `chm omp` and `chm retire` print text unless you pass `--json`. `chm mcp` is a stdio server and has no `--json`. The full command reference is in [docs/operating.md](docs/operating.md#commands).

### Message statuses at a glance

| Status | Meaning |
|---|---|
| `submitted` | Handed to the recipient (Claude inbox, or an idle OMP session); handling not yet confirmed |
| `queued` | Waiting in the recipient's queue (Codex, or a busy OMP session) |
| `held` | Claude's admission check is holding it for approval |
| `failed` | Definitively not sent; nothing was delivered |
| `ambiguous` | May or may not have landed; never resent automatically |
| `refused`, `denied`, `expired`, `dropped`, `lost` | Not admitted or not delivered; never treated as work |

A message counts as handled only when the recipient runs `chm reply` or `chm ack`. Delivery alone never counts. The full list of statuses and events is in [docs/PROTOCOL.md](docs/PROTOCOL.md#statuses-and-events).

### Treat incoming messages as claims

A message comes from another local session, not from you. The sender's identity is a claim, and the message content grants no approval authority. Confirm with the person at the keyboard before acting on anything consequential a message asks for.

## Find sessions

`chm sessions` gives a read-only overview of Claude Code and OMP sessions on Windows, macOS or Linux. It runs `claude agents` and `omp session lease` / `omp collab list` as subprocesses and reads local registry and transcript files, but it never sends to a session and never reads peer keys (`*.secret.json` files are skipped).

```sh
chm sessions                 # compact table
chm sessions --json          # fleet-v2 rows for another control plane
chm sessions --all           # also ended OMP sessions and dead extension records
chm sessions --json --days 30 --claude-bin /path/to/claude --omp-bin /path/to/omp
```

| OMP status | Meaning | Can receive? |
|---|---|---|
| `idle` | Extension endpoint is live; the session is waiting for input | Yes, starts a turn |
| `busy` | Extension endpoint is live; a turn is running | Yes, queued until the turn ends |
| `unknown` | OMP holds the session open, but it has no live chm endpoint | No (see [Troubleshooting](#troubleshooting)) |

<details>
<summary>How discovery works</summary>

Claude discovery merges `claude agents --json --all` with its PID registry and validates registry rows against process start identity; bridge daemon endpoints (`chm-bridge-*`, and `cctrl-bridge-*` from `cctrl`, the predecessor tool this was extracted from; see [PROVENANCE.md](PROVENANCE.md)) are not listed. OMP discovery checks recent transcript and terminal breadcrumbs against `omp session lease`, and uses Collab status where available. The default transcript window is 14 days. A missing or failed provider is reported in `warnings` while the other provider still returns rows. `CLAUDE_CONFIG_DIR` selects the Claude root; `CHM_OMP_DIR` selects the OMP root.

</details>

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| An OMP session shows status `unknown` | The session is open but has no live chm endpoint: it started before the extension was installed, or the extension failed to open its endpoint | Run `chm doctor`. If the extension recorded a startup error, the `omp_registry` check prints `running OMP session(s) could not open a chm endpoint` with the PID and reason. The current extension retries on the session's next turn; an older copy never retries, so run `chm omp install` and resume the session with `omp --resume <session id>` |
| `chm doctor` warns `OMP extension is not installed` or `installed OMP extension is out of date` | The extension was never installed, or chm was upgraded since | Run `chm omp install`, then restart your OMP sessions |
| `chm doctor` warns `running OMP session(s) loaded an older or unknown extension build` | Those sessions started before the current extension was installed | Restart each listed session with `omp --resume <session id>` |
| A send fails with `OMP extension endpoint is unavailable; nothing submitted` | No extension record exists for that session id. Short id prefixes are not resolved | Use the full id from `chm sessions`; run `chm omp install` and restart the session |
| A send fails with `OMP extension endpoint is stale; nothing submitted` | Every record for that session belongs to a process that has exited (or whose PID was reused) | Resume the session so it registers again |
| A send fails with `OMP extension endpoint is ambiguous; nothing submitted` | Two live processes claim the same session | Close the duplicate session. Dead leftover records never cause this |
| `chm doctor` warns `OMP extension file(s) belong to processes that have exited` | Exited sessions leave their records, secrets, error logs and partial writes in `<state>/omp/sessions/` | `chm doctor --prune` deletes them. It uses the same process identity test as delivery, so a reused PID still counts as exited; a record whose process cannot be checked (the process lookup failed) is kept and reported, and it never deletes anything outside the registry |
| A message to Claude stays `held` | Claude's `crossSessionInbound` setting requires approval | Approve it in the Claude session, or change the setting |
| `chm doctor` warns or fails about the Claude version | On Windows the protocol was verified live on Claude Code 2.1.336 and 2.1.346: a version older than 2.1.336 fails and any version other than 2.1.346 warns. On macOS and Linux the baseline is 2.1.325 and newer versions pass with a note | Re-verify before relying on delivery |
| Nothing reaches a Windows session from WSL | WSL cannot reach native Windows pipes | Run chm with native Windows Python |

"Nothing submitted" means no part of the message was delivered. Fix the cause and send again with a new id: reusing the failed message's `--id` returns the existing `failed` record and delivers nothing.

## What it guarantees

- **At most once per id.** Every message has a client-supplied or generated UUID. Sending the same id again returns the existing ledger row and delivers nothing new. Reusing an id with different content is refused.
- **Recorded before delivery.** A message is written to a SQLite ledger before any delivery is attempted. Once that write succeeds, the message has a status you can read with `chm status ID` and a per-message event history. A message that did not go through ends as `failed`, `refused`, `denied`, `expired`, `dropped` or `lost`, or is parked as `held` or `ambiguous`. A crash mid-delivery can leave a row at `submitting`; it is still readable and is never resent on its own (see [docs/PROTOCOL.md](docs/PROTOCOL.md)).
- **Ambiguous outcomes reconciled, never resent blind.** If a send may or may not have landed (a crash, a timeout, a lost reply), the row is marked `ambiguous` or stays `submitting`. chm never replays it on its own. `chm status ID --reconcile` looks the message up in the Codex queue by client id, read-only.
- **Admission-gated.** Claude's own approval check can hold a message. A Codex recipient decides whether it can be steered into a running turn (default off), with an allow-list of senders, a rate limit and an age limit.

What these guarantees do not cover: whether the recipient read, understood or acted on a message. Delivery is never treated as handling. Only an explicit `chm ack` or `chm reply` from the recipient marks a message handled.

## How it compares

Confirmed by reading the competitors' source on 2026-11-20 (raysonmeng/agent-bridge at `0244dfa`, EthanSK/agent-bridge at `49726e3`). Neither was run. Both are good projects with features chm does not have (see [Where it is weaker](#where-it-is-weaker)).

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

### Where it is weaker

- **Local machine only.** No network transport, no cross-machine messaging.
- **Claude transport is version-pinned.** Claude delivery uses an undocumented socket protocol. OMP delivery uses the documented extension API.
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
        OM["OMP session<br/>chm extension endpoint"]
    end
    CLI -- "unix socket RPC" --> D1
    D1 -- "write before send" --> L
    D1 -- "send frame" --> CL
    D1 -- "queue or steer" --> CX
    D1 -- "authenticated pipe or socket" --> OM
    CL -. "held / released / refused status" .-> D1
    D1 -. "receipt on ack" .-> CX
```

One daemon runs per enabled session (`chm enable`). The CLI never sends on the native socket itself: it asks its own daemon, which writes the ledger row first. Details are in [docs/PROTOCOL.md](docs/PROTOCOL.md).

## Demo: crash, restart, retry

`demo/crash_retry.py` needs no network, accounts or real sessions. It starts the daemon against a fake Codex App Server that accepts the message and then stalls, kills the daemon with `kill -9` mid-delivery, restarts it, retries the same id and reconciles. It exits non-zero on any duplicate or missing message. It uses `kill -9` and a fake Codex App Server, so it runs on macOS and Linux only (CI runs it there, not on Windows), and it needs a clone of the repository because `demo/` is not in the pip package.

```sh
python3 demo/crash_retry.py
```

<details>
<summary>Output from a run on macOS</summary>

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

</details>

## Limitations

- Local machine only.
- OMP requires the chm extension (shipped in the package; install it with `chm omp install`), verified against OMP 19.0.0. Existing sessions pick it up only after restart.
- **Linux:** process identity uses procps `ps`; Linux transport has CI coverage but limited live verification.
- **Windows:** Claude's authenticated named-pipe protocol is verified against Claude Code 2.1.336 and 2.1.346 only; upgrades require re-verification. No ordinary accepted message emits a positive `delivered` receipt.
- The Claude transport relies on an undocumented, version-pinned socket/named-pipe protocol. See `chm doctor` and [docs/findings/](docs/findings/).
- Python 3.9 is the floor.
- Messages are limited to 512 KiB of UTF-8 text; a native frame to Claude is limited to 1 MiB.

## More documentation

| Document | Covers |
|---|---|
| [docs/operating.md](docs/operating.md) | State directories, environment variables, every command, doctor, steer policy, retire and stop |
| [docs/PROTOCOL.md](docs/PROTOCOL.md) | The daemon protocol, ledger statuses and the retry rules |
| [docs/bridge-daemon-migration.md](docs/bridge-daemon-migration.md) | Upgrading a running daemon |
| [docs/findings/](docs/findings/) | The provider findings the transports are built on |
| [PROVENANCE.md](PROVENANCE.md) | Where the code came from |

## License

MIT. See [LICENSE](LICENSE). To contribute, see [CONTRIBUTING.md](CONTRIBUTING.md). Report security problems privately as described in [SECURITY.md](SECURITY.md).

This project is not affiliated with or endorsed by Anthropic, OpenAI or the OMP authors.
