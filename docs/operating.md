# Operating chm

For the guarantees and the retry rules, read [PROTOCOL.md](PROTOCOL.md). This page covers where state lives, the settings, and the day-to-day commands. `cctrl` is the predecessor project (see [PROVENANCE.md](../PROVENANCE.md)). Module paths are under `src/cross_harness_messenger/`.

## State directories

| What | Where | Notes |
|---|---|---|
| State root | `$CHM_STATE_DIR`, else `${XDG_STATE_HOME:-~/.local/state}/chm`; on Windows `%LOCALAPPDATA%\chm` (`namespace.py`, `state_root`) | `--root DIR` overrides both. Created private to the user |
| Ledger | `<root>/ledger.sqlite3` | mode 0600 on POSIX. The source of truth for messages and events |
| Per-actor daemon files | `<root>/<key>.sock` (Unix socket, POSIX), `<key>.lock`, `<key>.log`; on Windows the control channel is an authenticated named pipe (recorded as `<key>.pipe`) with its key in `<key>.auth` | `key` is the first 24 hex characters of SHA-256(actor) |
| OMP registry | `<root>/omp/sessions/` | Public session metadata and separate private endpoint secrets |
| Claude callback sockets | `$CHM_SOCKET_DIR`, else `/tmp/cc-socks-<uid>`; on Windows a `\\.\pipe\LOCAL\cc-msg-<32 hex>` pipe plus a private `~/.claude/sessions/<pid>.<sha256>.key` file | The Windows pipe name and key file follow Claude Code's own layout (verified against 2.1.336 and 2.1.346) |

The CLI sets umask 077 on entry. There is no config file.

## Environment variables

Read as `CHM_<NAME>` (`namespace.py`, `env_get`). In the `cctrl` namespace only, `CCTRL_<NAME>` is read as a fallback, so standalone installs never depend on cctrl names.

| Variable | Meaning | Default |
|---|---|---|
| `CHM_STATE_DIR` | state root. The OMP extension (`extensions/omp/chm.ts`) reads this variable itself, so the extension and the CLI must agree on it | see above |
| `CHM_NAMESPACE` | wire and identity naming (`--namespace`) | `chm` |
| `CHM_CLI` | command shown in hints (`--cli`) | the namespace name |
| `CHM_FALLBACK` | optional fallback router, `module:Class`, `cctrl`, an entry-point name, or `none` (`--fallback`) | none |
| `CHM_SOCKET_DIR` | directory for the daemon's Claude callback socket (POSIX only; Windows uses a named pipe) | `/tmp/cc-socks-<uid>` |
| `CHM_CODEX_BIN` | Codex executable (`--codex-bin`) | discovery |
| `CHM_CODEX_APP_SERVER_SOCKET` | App Server socket to use | discovery |
| `CHM_CODEX_APP_SERVER_TRANSPORT` | `websocket` or `jsonl` | `websocket` |
| `CHM_CODEX_PLATFORM_CANDIDATES` | extra Codex paths, separated by the platform path separator (`os.pathsep`: `:` on POSIX, `;` on Windows) | none |
| `CHM_CODEX_PROBE_TIMEOUT` | seconds for the `codex --version` probe | 5 |
| `CHM_CALLER_UMASK` | caller's umask, trusted only while chm itself runs at 077 | unset |
| `CHM_SESSION_NAME`, `CHM_HARNESS` | display-name and harness claims in the sender envelope, recorded as `claimed:` | unset |
| `CHM_DOCTOR_TIMEOUT` | seconds for each `doctor` version probe (`--timeout`) | 5 |
| `CHM_CLAUDE_BIN` | Claude executable for `doctor` | `claude` on PATH |
| `CHM_CLAUDE_MANAGED_SETTINGS` | path of Claude's managed settings file for `doctor` | the platform path |
| `CHM_OMP_DIR` | OMP root used by `chm sessions`, `chm omp install` and the doctor `omp_extension` check; the extension goes to `<CHM_OMP_DIR>/agent/extensions/chm.ts` | `~/.omp` |
| `CHM_OMP_BIN` | OMP executable used by `chm sessions` (`--omp-bin`) | `omp` |
| `CHM_CCTRL_BIN` | the `cctrl` command used by the `cctrl` fallback router | `cctrl` on PATH |

Provider variables chm reads and does not rename: `CLAUDE_CODE_SESSION_ID`, `CODEX_THREAD_ID` (`CODEX_SESSION_ID` as an alias), `CLAUDE_CONFIG_DIR`. The OMP extension publishes `CHM_OMP_SESSION_ID` for child commands. chm never copies the environment into the ledger.

## Commands

Global options go before the verb: `--namespace`, `--cli`, `--fallback`, `--codex-bin`, `--root`. `chm doctor`, `chm sessions`, `chm omp` and `chm retire` print text unless you pass `--json`; `chm mcp` is a stdio server; the other verbs print one JSON object on stdout. An error prints `{"ok": false, "error": {"code", "message"}}` and exits 1. `chm doctor` also exits 1 when a check fails.

| Command | Does |
|---|---|
| `chm enable [--accept-steer]` | starts this session's daemon (or returns the running one). Must run inside the session so it inherits the session id |
| `chm list` | endpoints with protocol, capabilities, `daemon_outdated` and steer policy, plus live local Claude sessions |
| `chm send TARGET [--id UUID] [--steer] [--name N] [--harness H] [--urgent] -- BODY` | send to `claude:ID`, `codex:ID` or `omp:ID`. Re-use `--id` to retry safely. `--urgent` is accepted for compatibility and does nothing |
| `chm reply ID [--id UUID] [--steer] -- BODY` | correlated reply; also marks the original handled |
| `chm ack ID` | mark handled, retire the Codex queue copy, send the receipt |
| `chm status ID [--reconcile]` | the row and its full event history. `--reconcile` is a read-only Codex queue lookup |
| `chm inbox [--view actionable\|stranded\|history] [--after N] [--limit 1..100]` | read this session's ledger |
| `chm policy [--steer allow\|off] [--steer-from ACTOR ...]` | show or set your own steer policy |
| `chm sessions [--json] [--all] [--days N] [--claude-bin P] [--omp-bin P]` | discover local Claude Code and OMP sessions, read-only. `--all` includes ended OMP sessions and stale extension records |
| `chm retire --handled [--dry-run]` | retire Codex queue copies of messages you already handled |
| `chm stop` | stop this session's daemon |
| `chm mcp` | serve the seven tools over stdio (below) |
| `chm doctor [--json] [--timeout S] [--prune]` | check the setup; `--prune` removes dead OMP records |
| `chm omp install [--check] [--json]` | copy the OMP extension shipped in the package to `<CHM_OMP_DIR>/agent/extensions/chm.ts`. Reports `installed`, `updated` or `unchanged`; running it again changes nothing. `--check` writes nothing and exits 1 when the extension is `missing` or `outdated`. Exits 1 when the package has no extension (`unavailable`). Running OMP sessions keep the copy they loaded until they restart |

## doctor

`chm doctor` is read-only unless you pass `--prune`. It prints one line per check and exits 1 if any check fails (`doctor.py`).

| Check | Fails when |
|---|---|
| `python` | older than 3.9 |
| `claude`, `codex` | Codex: older than 0.167.0 (a newer version passes with a note to re-check). Claude on POSIX: older than 2.1.325 (a newer version passes with a note to re-check). Claude on Windows: older than 2.1.336 fails and any version other than 2.1.346 warns, because the named-pipe protocol was verified live on 2.1.336 and 2.1.346. Missing, unparseable or timed-out is a warning |
| `state_dir` | exists but is not a writable directory, or cannot be created |
| `daemon` | never fails; reports whether a daemon runs and whether its protocol is outdated |
| `omp_registry` | never fails. Warns about records in `<root>/omp/sessions/` whose process exited or whose PID was reused (`--prune` deletes them, their secrets, and failure logs or partial `.tmp` writes from exited processes; records whose process cannot be checked are kept and listed under `unknown`), and about running OMP sessions whose extension logged an endpoint failure in `<pid>.error.log` |
| `omp_extension` | never fails and never writes to the OMP directory. Ok when OMP is not installed. Warns when the extension is not installed or differs from the packaged copy (fix: `chm omp install`), and lists live OMP sessions whose record has an older or missing `extension_build` (fix: restart them with `omp --resume <id>`). Builds are the first 16 hex characters of the sha256 of `chm.ts` with CRLF normalized to LF; the extension computes its own at load |
| `claude_inbound` | Claude's `crossSessionInbound` is `refuse`. `hold` is a warning (messages wait for an approval prompt and are dropped after 5 minutes); `accept` or unset is ok. Managed settings win over user settings |

## Steering: policy

A recipient chooses whether it can be steered. Default is off, and a steer is then queued instead.

```sh
chm policy                                  # show
chm policy --steer allow                    # any sender
chm policy --steer allow --steer-from codex:THREAD_ID --steer-from claude:SESSION_ID
chm policy --steer off
chm enable --accept-steer                   # same as policy --steer allow, at enable time
```

`--steer-from` replaces the whole allow-list. You can only change your own actor's policy. Even when allowed, a steer needs a message under 60 seconds old, no steer from the same pair in the last 2 minutes, and a Codex app thread that is loaded, currently running a turn (not idle) and not waiting on approval. Otherwise it queues and the result says why (`steer_report`).

## retire and stop

- `chm retire --handled` retires the Codex queue copy of every message you handled whose retirement is not final. `--dry-run` lists them and writes nothing. It never ACKs, replies or sends a receipt. Exit code 3 means it finished but some rows errored. Rows with no stored queue identity are skipped and listed: run `chm status ID --reconcile` for them.
- `chm stop` asks the daemon to remove its own sockets and ownership record. Use it instead of `kill`. If cleanup stays pending, inspect the ledger's `ownership` table; do not kill an unverified pid.
- Before stopping a daemon that has `held`, `submitting` or `ambiguous` rows, read [bridge-daemon-migration.md](bridge-daemon-migration.md): callbacks for those rows are bound to the old daemon's pid and socket.

On Windows the per-session daemon uses a current-user authenticated named pipe for CLI control and runs detached from the caller's console. OMP and `claude:` delivery are both available; the Codex transport is POSIX-only (`_platform.py`). A `claude:` send writes to the recipient's `cc-msg` pipe after checking the pipe server's PID and start time against its registry record and the key file's owner and ACL; the result is `submitted`, because Claude sends no positive receipt. Replies and `held` statuses arrive on the daemon's own `cc-msg` pipe. The OMP endpoint has its own random secret in a separate private file and accepts a transfer as `submitted`; that is not proof the recipient handled it.

## chm mcp

`chm mcp` is a dependency-free stdio MCP server (`mcp.py`). It exposes `native_enable`, `native_list`, `native_send`, `native_reply`, `native_ack`, `native_status` and `native_inbox`, and calls the same code as the CLI in-process. Session identity comes only from the environment of the process that started it. Register it once per client:

```sh
claude mcp add chm -- chm mcp
codex mcp add chm -- chm mcp
```

## Upgrading

A running daemon keeps the old code until you stop it. After upgrading chm, follow [bridge-daemon-migration.md](bridge-daemon-migration.md).
