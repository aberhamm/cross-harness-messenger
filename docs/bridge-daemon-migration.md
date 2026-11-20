# Migrating a running bridge daemon after an upgrade

A bridge daemon outlives the `chm` that started it. After upgrading chm, an
endpoint that was enabled earlier keeps running the **old** daemon code until
you stop it. chm never restarts a running daemon for you: the daemon owns
pending work, and replacing it blindly can lose track of that work.

## How chm detects an old daemon

Each daemon writes a protocol record (`protocol` and `capabilities`) next to its
endpoint row, in the same transaction. Current daemons advertise protocol 4 with
`native_retirement`, `reply_acks_original`, `sender_envelope`, `admission_gate`, `retire_handled` and `steer`
(only the `retire` sweep needs `retire_handled` and only `--steer` needs `steer`; protocol-2 and protocol-3 daemons still run send, ack and reply). A daemon
started by an older chm wrote no record and counts as protocol 1.

`chm list` shows `protocol` and `capabilities` per endpoint. The daemon
also answers a `hello` request with the same values.

Rule: **an outdated daemon allows only `stop`, `list`, `status` and `inbox`.**

| Command | Old daemon (protocol < 2) |
|---|---|
| `send`, `ack`, `reply` (and the MCP `native_send`, `native_ack`, `native_reply`, which run the same code) | **Refused**, exit 1, error code `daemon-outdated`. Nothing is sent, acknowledged or retired. An old daemon cannot retire the Codex queue copy (an ACK would report success while the message surfaces again later) and drops the sender envelope (no `Sender:` line). |
| `enable` | Returns the row with `daemon_outdated: true` and a `warning`. |
| `list` | Shows `protocol`, `capabilities` and `daemon_outdated` per endpoint. |
| `stop`, `status`, `inbox` | Work normally. `stop` is how you migrate. |

The ledger row is the authority for this check. The daemon's `hello` request
(returns protocol, capabilities, pid) exists only as a diagnostic; chm does not
call it.

**Rollout note.** Right after this release is installed, every running endpoint
is outdated, including daemons started by the release just before it: they wrote
no protocol record. Each session must migrate (below) before it can send, ack or
reply again.

Do not retry a refused `send`, `ack` or `reply`; migrate first. Do not just stop and enable: drain held items first.

## Protocol 4: steer is optional

Protocol 4 adds the `steer` capability (`send|reply --steer`, see
[operating.md](operating.md)). It is **not a forced migration**: a
protocol-3 daemon keeps sending, acking, replying and retiring as before. Only
`--steer` is refused on it (exit 1, error code `daemon-outdated`, nothing
persisted, the same refusal as `retire_handled` on a protocol-2 daemon). Migrate
a daemon (steps below) only when its session needs to send steers. The ledger
gains a `delivery` column on `messages` and an `endpoint_policy` table when
the new chm first opens it; no row is rewritten, old rows read as ordinary
queue messages, and an older daemon still running against the migrated ledger
keeps working.

## Why a drain comes first

Messages belong to the daemon's actor (`messages.dispatcher`), and the ledger
survives a restart. Callbacks do not survive it. Native Claude reports
`held`, `released`, `denied`, `expired` and `refused` to the **PID and callback
socket that sent the message**, and the daemon only accepts a callback from the
PID/socket it expects. A new daemon has a new PID and socket, so:

- an outbound message that is `held` (waiting for the receiver's admission) will
  never have its release reported to the new daemon; the ledger would show
  `held` forever even though Claude later accepted it;
- `submitting` and `ambiguous` items are never replayed by any daemon. They keep
  their ledger status, and only `status --reconcile` (Codex) can learn more.

Items still `persisted` (never submitted) are safe: the new daemon for the same
actor dispatches them.

## Procedure

Run these as the session that owns the endpoint, with the **new** chm.

1. Check what is pending:
   ```sh
   chm list --json
   chm inbox --view history --json
   ```
   Look for rows this session sent with status `held`, `submitting` or
   `ambiguous`, and for received rows you have not finished.
2. Drain:
   - `held`: wait until the receiver admits or refuses it (status becomes
     `released`, `denied`, `expired` or `refused`). Do not resend.
   - `ambiguous` or `submitting` to a Codex thread: `chm status ID --reconcile`.
     Never replay.
   - Finish handling of anything you received, but note `ack`/`reply` are refused
     on the old daemon; leave those for step 5.
3. If an item cannot drain, write down its ID and stop anyway: stopping is not a
   handling ACK and does not authorize replay. After the migration, the ledger
   row stays as it was, no callback will update it, and you must confirm the
   outcome with the receiver (or `status --reconcile` for Codex).
4. Make sure nothing old can bring the old daemon back. Restart peer MCP servers
   (and any other long-running process) that were started before the upgrade, and
   check `command -v chm` is the new release. A process still running an older
   chm starts an old daemon on its next send or enable after the stop.
   Stop the old daemon and start a current one:
   ```sh
   chm stop
   chm list --json      # your endpoint is gone
   chm enable --json    # no daemon_outdated; protocol 4
   ```
   Use `stop`, never `kill`: it lets the daemon remove its own sockets
   and ownership record. If cleanup stays pending, inspect it; do not kill an
   unverified PID.
5. Retire stale Codex queue copies. Messages the old daemon already marked
   handled were never retired from your Codex queue. Preview, then retire:
   ```sh
   chm retire --handled --dry-run
   chm retire --handled
   ```
   It selects your received messages whose native retirement is not final (so
   `unknown`, `race` and `identity_mismatch` outcomes, which are meant to be
   retried, are included) and retires each through the daemon's retire-only
   action: it deletes only the exact queue item this bridge submitted and never
   sends a receipt. It needs a protocol 3 or newer daemon and refuses with
   `daemon-outdated` otherwise. The output lists `skipped_ids` (no persisted
   queue identity: run `chm status ID --reconcile`) and `error_ids`
   (rerun the sweep, or `chm ack MESSAGE_ID` for one message). A
   failed item does not stop the run; the command exits 3 if any row errored. See [operating.md](operating.md).

A repeated ACK does not resend a receipt that was already sent; a receipt that earlier failed is retried, which is intended. A receipt owed to a Claude sender is never submitted natively (recorded as `suppressed`, see [PROTOCOL.md](PROTOCOL.md)), so it has nothing to retry.

## Not done on purpose

- No automatic restart or kill of a running daemon, and no in-place upgrade.
- No `--force` that bypasses the check: a refused `ack`/`reply` is the safe
  outcome.
