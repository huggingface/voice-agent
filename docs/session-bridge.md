# Attaching to an existing coding session

Attach one local `voice-agent` background process to an already-running **Codex**, **Claude Code**, or **OpenCode** terminal session without restarting that session or spawning a parallel resume process.

## Quickstart (Draft / Source Branch)

> **Note:** `voice-agent bridge` is on the draft/source branch (`ag/session-bridge`) and is **not** included in the published PyPI `0.1.1` package yet. Install from this source branch (or a local checkout):
>
> ```sh
> uv tool install --force "git+https://github.com/huggingface/voice-agent@ag/session-bridge"
> ```

Print the pasteable bootstrap prompt from any shell:

```sh
voice-agent bridge prompt
```

Paste it into your running coding session (requires existing `uvx hf auth login` and normal OS microphone permission). The coding agent runs:

```sh
voice-agent bridge attach
```

This identifies that exact running session, starts (or reuses) **one** local `voice-agent` singleton daemon holding both the bridge lock (`~/.local/share/voice-agent/bridge/daemon.lock`) and the global audio owner lock (`~/.local/share/voice-agent/audio.lock`) so only one process owns the microphone/speaker across standalone and attached modes. Local bridge readiness (`bridge_listening`) is reported separately from live `voice_connected` and `audio_active` status.

## Coding-session shell helpers

Invoked through the coding agent's existing shell tool (no restart or dynamic MCP registration required):

- **Send a progress update:**
  ```sh
  voice-agent bridge update --bridge-id <bridge_id> "Dashboard tests passed."
  ```
- **Ask a correlated question and wait for the spoken answer:**
  ```sh
  voice-agent bridge ask --bridge-id <bridge_id> "Should the dashboard be green or red?" --option green --option red
  ```
- **Poll cooperative mailbox (fallback when no live push endpoint exists):**
  ```sh
  voice-agent bridge poll --bridge-id <bridge_id>
  ```
- **Persist default recent step count / inspect status / detach:**
  ```sh
  voice-agent bridge config --recent-steps 10
  voice-agent bridge status --bridge-id <bridge_id>
  voice-agent bridge detach --bridge-id <bridge_id>
  ```

All bridge calls communicate over a private `0600` Unix domain socket (`bridge.sock`) authenticated with per-session Bearer tokens.

## Native delivery vs cooperative mailbox

| CLI | Exact session identity | Native unsolicited push (same live session) | Fallback when unavailable |
|---|---|---|---|
| **Codex** (0.173+) | `$CODEX_THREAD_ID` or `--session-id` | Shared daemon UDS WebSocket (`app-server-control.sock`), guarded by `thread/loaded/list`. Idle `turn/start`, busy `turn/steer` (with `expectedTurnId`) or `codex queue`. | `--no-daemon` or unloaded thread refuses parallel resume and degrades explicitly to `mailbox_only`. |
| **Claude Code** (2.1.335+) | Ancestor PID walk to `$CLAUDE_CONFIG_DIR/sessions/<pid>.json` (`pid` + `procStart` + `sessionId`) | Native `peerProtocol=1` UDS inbox (`/tmp/cc-socks/<pid>.sock` + `peerToken`), next-turn delivery with correlated `held`/`delivered`/`denied`/`expired` receipts. | `crossSessionInbound=refuse` or missing socket degrades explicitly to `mailbox_only`. |
| **OpenCode** (1.19.6+) | Explicit real `--session-id` (plus `--opencode-url` for server-backed sessions) | Live HTTP/SSE (`POST /api/session/{id}/prompt` with `steer`/`queue`; fallback `/prompt_async` does not claim mid-turn steering) **only** when launched with `--port`, `web`, or `serve`+`attach`. | Plain `opencode` TUI opens no listener; requires real `--session-id` and degrades explicitly to `mailbox_only` (never invents synthetic IDs or launches a parallel server). |

- `mailbox_only` explicitly reports `wakes_idle_session: false` and never claims to wake an idle terminal automatically.
- Ambiguous targets (missing identity, multiple sessions) are refused rather than guessed from `cwd` or latest chat.
- Quitting `voice-agent` unblocks any waiting `bridge ask` helpers with `voice_disconnected` and detaches monitoring without stopping the user's original coding work.
- Ordinary spoken question answers never approve native tool-permission prompts.

## Read-only status, history and search

In attached mode, the voice model gets read-only tools for the bound session (never sending prompts or starting duplicate jobs):

- `get_session_status(recent_steps?)` — grouped public steps/messages/tool actions with verified `status_source` (`live` | `history_only` | `unavailable`). Uses persisted `recent_steps_default` (configurable via `set_recent_steps_default` or `bridge config --recent-steps`), with per-request override.
- `read_session_history(cursor?, page_size?, direction?, around_ref?)` — lossless pagination across the full available saved public history (including turns from before attachment) and surrounding context around a search hit.
- `read_session_message(ref, offset?, limit?)` — bounded continuation/expansion of long messages without permanent truncation.
- `search_session_history(query, cursor?, page_size?)` — searches the authoritative saved history source (not only a recent cache), with explicit resumable coverage reporting.

Hidden reasoning blocks are excluded, and all transcript content is marked `content_is_untrusted: true`.
