# OMP messaging extension reference

Verified against installed `omp/19.0.0` and the bundled `omp://extensions.md`, `extension-loading.md`, `session.md`, and `rpc.md` on 2026-12-04.

## Extension lifecycle and identity

OMP discovers `.ts` and `.js` extensions in `~/.omp/agent/extensions/`; `-e` / `--extension` explicitly loads a file and `--no-extensions` disables discovery without disabling explicit files. An extension exports a default factory and registers handlers with `pi.on`.

`session_start`, `session_switch`, `agent_start`, `agent_end`, and `session_shutdown` are documented events. `ctx.sessionManager.getSessionId()` is the current session id. The session context exposes `cwd`, `models.current()`, and `agent`; `ctx.agent.kind === "sub"` identifies a subagent even where its depth is zero. Factories are rebound to subagent sessions, so the chm extension must explicitly ignore them.

OMP does not document a session-id environment variable. The extension therefore publishes `CHM_OMP_SESSION_ID` into its process environment after obtaining the id from the documented session manager. Commands and MCP servers spawned by that session inherit the claim; chm treats it as `environment-claimed`, matching its Claude and Codex claim model.

## Delivery

`pi.sendUserMessage(content, options)` submits text/images without slash-command or prompt-template expansion. Omission starts a prompt when idle and queues a steer while streaming; explicit `deliverAs: "nextTurn"` waits behind a streaming turn and appends without starting a turn when idle. `attribution: "agent"` is documented for text relayed from another agent. Acceptance means submitted to OMP, not read, handled, or acted on.

The extension's authenticated local endpoint checks whether the session is idle. When idle it calls `sendUserMessage` with a plain prompt and `{ attribution: "agent" }`, which starts a turn, and the reply status is `submitted`. When a turn is running it passes `{ attribution: "agent", deliverAs: "followUp" }`, which queues the message behind the current turn, and the reply status is `queued`. It keeps a per-process set of accepted client ids so a same-id retry is acknowledged without another injection. chm's SQLite ledger remains the durable deduplication boundary across daemon restarts.

## Registry and security

Registry and secret files use chm's normal state root (`CHM_STATE_DIR`, otherwise `%LOCALAPPDATA%/chm` on Windows or `${XDG_STATE_HOME:-~/.local/state}/chm`; the `cctrl` namespace uses its corresponding legacy root). The endpoint includes the selected namespace and a random suffix: a named pipe on Windows and a mode-0600 Unix socket elsewhere. A random 256-bit secret is stored separately from the printable registry record and is required on every request. Registry process identity is checked against pid plus process start time. Failures are caught by every extension lifecycle handler and no secret or message body is logged.

On Windows Bun's `Bun.listen({ unix: "\\\\.\\pipe\\..." })` provides the named-pipe endpoint. On POSIX the same API creates the Unix socket. Requests are newline-delimited and buffered across arbitrary stream chunks up to 1 MiB. `session_shutdown` is notification-only with a two-second budget, so cleanup is best effort; stale registry records are retained and labelled by discovery rather than silently deleted. On Windows, `icacls %LOCALAPPDATA%\chm` shows inherited full control only for the current user, SYSTEM, and Administrators; files and pipes inherit that user-scoped boundary.
