# Interrogation room backend

This is the server half of the HF Space experiment. The approved scene is a separate frontend.
It imports only the existing Realtime client and tool registry; it never starts Claude Code,
Codex, OpenCode, Hermes, a desktop window, a microphone, or a speaker on the server.

The first case, **The Lark Job**, has one suspect, an initial alibi, and three evidence cards.
The suspect's backstory, true motive, recovery location and confession criteria live in the
server's instructions. The model judges the player's questioning; this is a role-playing puzzle,
not an adversarial anti-cheat system.

## Run

For an HF Docker Space, copy `src/voice_agent` and the room assets into the image, install only
`aiohttp>=3.9`, and set `PYTHONPATH` to the directory containing `voice_agent`. The desktop
package's larger dependency set is unnecessary. Store `HF_TOKEN` as a Space secret and optionally
set `HF_VOICE_URL`; its default is the same hosted endpoint as the desktop app.

```sh
python -m voice_agent.interrogation --static /app/room --port 7860
```

`GET /api/case` returns the public dossier. It contains no private backstory, confession rules,
or credential. `/` serves `index.html`, and `/static/` serves files from the chosen room folder.
Keep backend source outside that static folder. Without `--static`, only the API is served.

## Browser contract

Open `/ws` only after the player clicks Start. There is one player slot by default. Each socket
has a fresh game and voice session; closing the socket releases both. A round lasts at most
15 minutes. `create_app(max_players=..., max_seconds=...)` can adjust these limits.

Browser → server:

| Message | Fields |
| --- | --- |
| `text` | `text`: 1–4000 characters. Queued if the suspect is speaking. |
| `audio` | `audio`: base64 PCM16, mono, **24 kHz**, at most two seconds per message. |
| `truncate` | `item_id`, `content_index` (usually 0), `audio_end_ms`: rendered position for an interrupted item. |

Server → browser:

| Message | Fields / meaning |
| --- | --- |
| `status` | `state`: `connecting`, `ready`, `busy`, or `error`; optional `message`. |
| `game` | `case_id`, `won` (boolean), `stress` (0–3). Snapshot, including immediately on connection. |
| `voice` | `state`: `speaking` or `idle`. This is generation state, not the speaker's playback clock. |
| `said` | `text`: transcript delta; `response_id`: append into that reply. |
| `heard` | `text`: detective's speech transcript or typed text; `typed`: boolean. |
| `audio` | `audio`: base64 PCM16 mono 24 kHz; `item_id`, `content_index`: track rendered samples per item. |
| `barge_in` | Stop queued playback immediately; report each cut item's position with `truncate`. |
| `assistant_heard` | `response_id`, `text`: the server-corrected heard transcript of that reply. |
| `error` | `message`: invalid browser input; the socket remains open. |

Wait for `status: ready` before sending input. Start the browser audio context from the player's
click; use headphones initially. This backend does not supply browser echo cancellation.
On `barge_in`, discard queued audio and send the actual played positions; the backend forwards
the truncation and retrieves the corrected transcript. A second correction may arrive after
the first server estimate; identify transcript rows by `response_id`.

Only the model gets `admit()` and `sweat()`. `admit()` sets `won=true` and leaves the socket open;
the frontend should celebrate without disabling conversation. `sweat()` raises stress up to 3.
The browser cannot invoke tools, change the suspect instructions, submit tool outputs, or
receive the raw `session.updated` event containing the private instructions.

## Offline checks

```sh
uv run pytest -q tests/test_interrogation.py
```

These use a local fake voice service with real WebSockets. They check isolated game state,
winning without disconnecting, continuation after winning, hidden-prompt filtering, rejected
browser tool calls, and releasing the one-player slot on disconnect. They make no model calls.
