# Security

## Reporting a vulnerability

Please report security problems privately through GitHub: open the repository's **Security** tab and choose **Report a vulnerability**, or go straight to <https://github.com/aberhamm/cross-harness-messenger/security/advisories/new>. Don't open a public issue for a security problem.

Include what you found, how to reproduce it, the platform (Windows, macOS or Linux) and the versions of chm, Claude Code, Codex or OMP involved.

## Supported versions

chm is pre-release (0.x). Fixes go to the `main` branch only; there are no maintained release branches.

## Scope

chm runs entirely on the local machine. Relevant reports include anything that lets another local user or process:

- send messages as, or read messages meant for, a session it doesn't own (the per-session daemon endpoints, the Windows named pipes and their `.auth` keys, the OMP extension endpoint and its secret file);
- read or tamper with the state directory or the SQLite ledger;
- make chm deliver a message twice, or lose one without a recorded status.

The Claude Code and Codex wire protocols chm talks to are undocumented and version-pinned (see [docs/findings/](docs/findings/)). Problems in Claude Code, Codex or OMP themselves should go to their own maintainers.
