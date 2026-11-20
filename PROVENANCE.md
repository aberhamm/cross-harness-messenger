# Provenance

The native bridge code in this repository was imported from
https://github.com/aberhamm/cctrl at commit 39e5fe5 (MIT, same author).
History was not carried over; this repository starts with one import commit.

Source files (cctrl path at 39e5fe5 -> path here) are listed in the import commit
message and in `docs/findings/` provenance notes.

## File map (cctrl at 39e5fe5 -> here)

| cctrl | here | change |
|---|---|---|
| lib/native_bridge.py | src/cross_harness_messenger/native_bridge.py | package-relative imports; daemon spawned with `-m`; plan-number comments stripped. Split into ledger/daemon/cli is later work |
| lib/bridge_claude.py | src/cross_harness_messenger/transports/claude.py | unchanged |
| lib/bridge_codex.py | src/cross_harness_messenger/transports/codex.py | package-relative import |
| lib/codex_app_server.py | src/cross_harness_messenger/codex/app_server.py | lines 1-834 only (client and runtime discovery); launch/recover/CLI dropped |
| lib/codex_websocket.py | src/cross_harness_messenger/codex/websocket.py | unchanged |
| lib/peer_identity.py | src/cross_harness_messenger/identity.py | kept session_value, environment_identity, claude_ancestor_identity |
| tests/test_native_bridge.py | tests/test_native_bridge.py | imports and daemon path adapted |
| tests/test_bridge_codex.py | tests/test_bridge_codex.py | imports adapted |
| tests/test_bridge_claude.py | tests/test_bridge_claude.py | module path adapted |
| tests/test_codex_websocket.py | tests/test_codex_websocket.py | module path adapted |
| tests/test_codex_websocket_adapter.py | tests/test_codex_websocket_adapter.py | imports adapted |

| docs/findings/native-agent-messaging-{protocols,claude,codex,evidence}.md | docs/findings/ | cctrl-specific sections, private machine names and local thread ids removed; provenance header added |
| docs/bridge-daemon-migration.md | docs/bridge-daemon-migration.md | renamed commands from `cctrl bridge ...` to `chm ...` |

Not copied: lib/peer_mcp.py (cctrl CLI wrapper; native tools will be re-implemented), tests/no_real_tmux.py.
